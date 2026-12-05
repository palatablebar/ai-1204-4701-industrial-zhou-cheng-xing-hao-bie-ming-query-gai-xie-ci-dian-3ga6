"""Service facade for calibrated rewrite scoring and OOD unknown-model rejection."""

from __future__ import annotations

from typing import Any, Sequence

from bearing_query_hub.spec_expander.contracts import ExpansionPlan

from .calibration_scorer import (
    compute_calibration_fingerprint,
    fit_ood_boundaries,
    fit_temperature_scaling,
    fit_temperature_with_prior_shrink,
    score_expansion_plan,
    stable_logsumexp,
    stable_softmax,
)
from .contracts import (
    CalibrationReport,
    EditionCalibration,
    OodBoundaryFit,
    ScoringResult,
)


class IntentScorerService:
    """Scores rewrite plans using numerically stable Softmax, temperature scaling, and OOD gates.

    The policy-scoped values act as the static *prior*; once a lexicon edition owns a persisted
    :class:`EditionCalibration`, its independent temperature and OOD boundaries take precedence
    so a new edition is never pulled toward the previous edition's global temperature (TRAP-61).
    """

    def __init__(self, scorer_policy: dict[str, Any] | None = None) -> None:
        policy = scorer_policy or {}
        self.temperature = float(policy.get("temperature", 1.65))
        self.ood_min_confidence = float(policy.get("ood_min_confidence", 0.42))
        self.ood_max_entropy = float(policy.get("ood_max_entropy", 1.55))
        self.ood_min_margin = float(policy.get("ood_min_margin", 0.08))
        self.logit_clamp_guard = float(policy.get("logit_clamp_guard", 500.0))
        calibration_policy = policy.get("calibration") or {}
        self.min_id_samples = int(calibration_policy.get("min_id_samples", 6))
        self.min_ood_samples = int(calibration_policy.get("min_ood_samples", 3))
        self.shrink_strength = float(calibration_policy.get("shrink_strength", 8.0))

    def score_plan(
        self,
        plan: ExpansionPlan,
        non_bearing_warning: bool = False,
        temperature_override: float | None = None,
        calibration: EditionCalibration | None = None,
    ) -> ScoringResult:
        """Rank candidates and emit ACCEPT or OOD_REJECT using calibrated probabilities.

        When ``calibration`` is supplied (the persisted parameters of the routed edition), its
        temperature and OOD boundaries fully replace the static policy prior for this call.
        """
        if calibration is not None:
            return score_expansion_plan(
                plan=plan,
                temperature=calibration.temperature,
                ood_min_confidence=calibration.ood_min_confidence,
                ood_max_entropy=calibration.ood_max_entropy,
                ood_min_margin=calibration.ood_min_margin,
                logit_clamp_guard=self.logit_clamp_guard,
                non_bearing_warning=non_bearing_warning,
            )
        temp = self.temperature if temperature_override is None else float(temperature_override)
        return score_expansion_plan(
            plan=plan,
            temperature=temp,
            ood_min_confidence=self.ood_min_confidence,
            ood_max_entropy=self.ood_max_entropy,
            ood_min_margin=self.ood_min_margin,
            logit_clamp_guard=self.logit_clamp_guard,
            non_bearing_warning=non_bearing_warning,
        )

    def softmax(self, logits: Sequence[float], temperature: float | None = None) -> list[float]:
        """Compute stable temperature-scaled probabilities directly from raw logits."""
        temp = self.temperature if temperature is None else float(temperature)
        return stable_softmax(logits, temperature=temp, clamp_limit=self.logit_clamp_guard)

    def logsumexp(self, logits: Sequence[float]) -> float:
        """Compute numerically stable LogSumExp for arbitrary finite logits."""
        return stable_logsumexp(logits, clamp_limit=self.logit_clamp_guard)

    def calibrate_temperature(self, eval_samples: Sequence[dict[str, Any]]) -> CalibrationReport:
        """Fit optimal post-hoc temperature on labeled validation samples."""
        return fit_temperature_scaling(eval_samples)

    def fit_edition_calibration(
        self,
        edition_id: str,
        edition_fingerprint: str,
        eval_samples: Sequence[dict[str, Any]],
        created_at: str,
        updated_at: str,
    ) -> tuple[EditionCalibration, CalibrationReport, OodBoundaryFit]:
        """Fit the full independent calibration parameter set for one lexicon edition (TRAP-61).

        Temperature scaling consumes only in-domain labeled samples; OOD rejection boundaries
        consume both ID and OOD samples. Cold-start evidence is shrunk toward this service's
        static policy prior instead of producing distorted parameters from scarce data.
        """
        temperature_report, temp_status = fit_temperature_with_prior_shrink(
            samples=eval_samples,
            prior_temperature=self.temperature,
            min_id_samples=self.min_id_samples,
            shrink_strength=self.shrink_strength,
        )
        boundary = fit_ood_boundaries(
            samples=eval_samples,
            temperature=temperature_report.fitted_temperature,
            prior_min_confidence=self.ood_min_confidence,
            prior_max_entropy=self.ood_max_entropy,
            prior_min_margin=self.ood_min_margin,
            min_ood_samples=self.min_ood_samples,
            shrink_strength=self.shrink_strength,
        )
        fit_status = "fitted"
        if "prior_only" in (temp_status, boundary.fit_status):
            fit_status = "prior_only"
        elif "shrunk_to_prior" in (temp_status, boundary.fit_status):
            fit_status = "shrunk_to_prior"

        fingerprint = compute_calibration_fingerprint(
            edition_id=edition_id,
            edition_fingerprint=edition_fingerprint,
            temperature=temperature_report.fitted_temperature,
            ood_min_confidence=boundary.min_confidence,
            ood_max_entropy=boundary.max_entropy,
            ood_min_margin=boundary.min_margin,
        )
        calibration = EditionCalibration(
            edition_id=edition_id,
            edition_fingerprint=edition_fingerprint,
            temperature=temperature_report.fitted_temperature,
            ood_min_confidence=boundary.min_confidence,
            ood_max_entropy=boundary.max_entropy,
            ood_min_margin=boundary.min_margin,
            calibration_fingerprint=fingerprint,
            fit_status=fit_status,
            id_sample_count=temperature_report.sample_count,
            ood_sample_count=boundary.out_of_domain_samples,
            nll_before=temperature_report.nll_before,
            nll_after=temperature_report.nll_after,
            ece_before=temperature_report.ece_before,
            ece_after=temperature_report.ece_after,
            created_at=created_at,
            updated_at=updated_at,
        )
        return calibration, temperature_report, boundary
