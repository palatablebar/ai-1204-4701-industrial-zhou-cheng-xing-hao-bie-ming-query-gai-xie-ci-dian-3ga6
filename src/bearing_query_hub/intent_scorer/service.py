"""Service facade for calibrated rewrite scoring and OOD unknown-model rejection."""

from __future__ import annotations

from typing import Any, Sequence

from bearing_query_hub.spec_expander.contracts import ExpansionPlan

from .calibration_scorer import (
    fit_temperature_scaling,
    score_expansion_plan,
    stable_logsumexp,
    stable_softmax,
)
from .contracts import CalibrationReport, ScoringResult


class IntentScorerService:
    """Scores rewrite plans using numerically stable Softmax, temperature scaling, and OOD gates."""

    def __init__(self, scorer_policy: dict[str, Any] | None = None) -> None:
        policy = scorer_policy or {}
        self.temperature = float(policy.get("temperature", 1.65))
        self.ood_min_confidence = float(policy.get("ood_min_confidence", 0.42))
        self.ood_max_entropy = float(policy.get("ood_max_entropy", 1.55))
        self.ood_min_margin = float(policy.get("ood_min_margin", 0.08))
        self.logit_clamp_guard = float(policy.get("logit_clamp_guard", 500.0))

    def score_plan(
        self,
        plan: ExpansionPlan,
        non_bearing_warning: bool = False,
        temperature_override: float | None = None,
    ) -> ScoringResult:
        """Rank candidates and emit ACCEPT or OOD_REJECT using calibrated probabilities."""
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
