"""Numerically stable Softmax/LogSumExp (TRAP-31) and temperature-scaled OOD scorer (TRAP-44).

TRAP-61 adds per-edition calibration fitting:
  * temperature scaling still learns from in-domain (ID) labeled samples;
  * OOD rejection boundaries are learned jointly from ID *and* out-of-domain samples so the
    abstention frontier moves together with each new lexicon edition;
  * cold-start shrinkage pulls under-determined fits toward the configured static prior instead
    of emitting distorted parameters from a handful of observations.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Sequence

from bearing_query_hub.spec_expander.contracts import ExpansionPlan, RewriteCandidate

from .contracts import CalibrationReport, OodBoundaryFit, ScoredCandidate, ScoringResult


def sanitize_logits(logits: Sequence[float], clamp_limit: float = 500.0) -> list[float]:
    """Guard against NaN/Inf inputs while preserving large finite magnitudes such as +/-300."""
    limit = max(10.0, float(clamp_limit))
    cleaned: list[float] = []
    for raw in logits:
        val = float(raw)
        if math.isnan(val):
            cleaned.append(-limit)
        elif math.isinf(val):
            cleaned.append(limit if val > 0 else -limit)
        else:
            cleaned.append(max(-limit, min(limit, val)))
    return cleaned


def stable_logsumexp(logits: Sequence[float], clamp_limit: float = 500.0) -> float:
    """Compute log(sum(exp(x_i))) using max-shift without overflow or underflow (TRAP-31)."""
    if not logits:
        raise ValueError("logits sequence must not be empty")
    values = sanitize_logits(logits, clamp_limit=clamp_limit)
    max_val = max(values)
    sum_exp = 0.0
    for val in values:
        diff = val - max_val
        if diff > -745.0:
            sum_exp += math.exp(diff)
    return max_val + math.log(max(sum_exp, 1e-300))


def stable_softmax(
    logits: Sequence[float],
    temperature: float = 1.0,
    clamp_limit: float = 500.0,
) -> list[float]:
    """Compute numerically stable temperature-scaled Softmax over arbitrary logits (TRAP-31)."""
    if temperature <= 0.0 or math.isnan(temperature) or math.isinf(temperature):
        raise ValueError(f"temperature must be finite and > 0; got {temperature}")
    if not logits:
        return []
    safe = sanitize_logits(logits, clamp_limit=clamp_limit)
    scaled = [val / float(temperature) for val in safe]
    lse = stable_logsumexp(scaled, clamp_limit=max(clamp_limit, abs(max(scaled)) + 1.0))
    probs: list[float] = []
    for val in scaled:
        log_p = val - lse
        probs.append(math.exp(log_p) if log_p > -745.0 else 0.0)
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        uniform = 1.0 / len(probs)
        return [uniform for _ in probs]
    return [p / total for p in probs]


def shannon_entropy(probs: Sequence[float]) -> float:
    """Compute natural-log Shannon entropy H(p) safely avoiding log(0)."""
    entropy = 0.0
    for p in probs:
        if p > 1e-15:
            entropy -= p * math.log(p)
    return max(0.0, entropy)


def _candidate_raw_logit(candidate: RewriteCandidate, non_bearing_warning: bool) -> float:
    """Project a rewrite candidate's beam score and lexicon/structural signals to a raw logit."""
    logit = candidate.length_normalized_score * 2.8
    if candidate.matched_lexicon:
        logit += 1.65
    if candidate.structural_match:
        logit += 0.95
    if candidate.rewritten_code == candidate.canonical_code and candidate.matched_lexicon:
        logit += 1.95
    elif candidate.hop_count > 1 and candidate.rewritten_code != candidate.canonical_code:
        logit -= 0.75
    if candidate.hop_count > 0 and candidate.matched_lexicon:
        logit += 0.35
    if non_bearing_warning:
        logit -= 2.4
    return logit


def _compute_abstain_logit(candidates: Sequence[RewriteCandidate], non_bearing_warning: bool) -> float:
    """Compute the synthetic OOD abstention logit so unknown inputs never get 1.0 confidence."""
    has_lexicon = any(c.matched_lexicon for c in candidates)
    has_structural = any(c.structural_match for c in candidates)
    if non_bearing_warning:
        return 3.2
    if not has_lexicon and not has_structural:
        return 2.8
    if not has_lexicon and has_structural:
        return 1.65
    return 0.55


def score_expansion_plan(
    plan: ExpansionPlan,
    temperature: float = 1.65,
    ood_min_confidence: float = 0.42,
    ood_max_entropy: float = 1.55,
    ood_min_margin: float = 0.08,
    logit_clamp_guard: float = 500.0,
    non_bearing_warning: bool = False,
) -> ScoringResult:
    """Calibrate candidate probabilities with temperature scaling and reject OOD queries (TRAP-44)."""
    if not plan.candidates:
        return ScoringResult(
            edition_id=plan.edition_id,
            edition_fingerprint=plan.edition_fingerprint,
            decision="OOD_REJECT",
            is_ood=True,
            ood_reason="empty_candidate_plan",
            temperature=temperature,
            abstain_prob=1.0,
            entropy=0.0,
            top_margin=0.0,
            top_candidate=None,
            candidates=(),
        )

    cand_logits = [_candidate_raw_logit(c, non_bearing_warning) for c in plan.candidates]
    abstain_logit = _compute_abstain_logit(plan.candidates, non_bearing_warning)
    joint_logits = cand_logits + [abstain_logit]

    uncal_probs = stable_softmax(joint_logits, temperature=1.0, clamp_limit=logit_clamp_guard)
    cal_probs = stable_softmax(joint_logits, temperature=temperature, clamp_limit=logit_clamp_guard)

    scored: list[ScoredCandidate] = []
    for idx, cand in enumerate(plan.candidates):
        scored.append(
            ScoredCandidate(
                rewritten_code=cand.rewritten_code,
                canonical_code=cand.canonical_code,
                hop_count=cand.hop_count,
                raw_logit=cand_logits[idx],
                uncalibrated_prob=uncal_probs[idx],
                calibrated_prob=cal_probs[idx],
                matched_lexicon=cand.matched_lexicon,
                structural_match=cand.structural_match,
            )
        )

    scored.sort(key=lambda s: (-s.calibrated_prob, -s.raw_logit, s.hop_count, s.rewritten_code))
    abstain_prob = cal_probs[-1]
    entropy = shannon_entropy(cal_probs)
    top_cand = scored[0]
    second_prob = scored[1].calibrated_prob if len(scored) > 1 else abstain_prob
    top_margin = max(0.0, top_cand.calibrated_prob - second_prob)

    ood_reason = ""
    if non_bearing_warning:
        ood_reason = "non_bearing_hardware_query"
    elif not top_cand.matched_lexicon and not top_cand.structural_match:
        ood_reason = "unknown_non_bearing_designation"
    elif abstain_prob >= top_cand.calibrated_prob:
        ood_reason = "abstain_mass_dominates_top_candidate"
    elif top_cand.calibrated_prob < ood_min_confidence:
        ood_reason = f"calibrated_confidence_{top_cand.calibrated_prob:.3f}_below_{ood_min_confidence:.2f}"
    elif entropy > ood_max_entropy and not top_cand.matched_lexicon:
        ood_reason = f"predictive_entropy_{entropy:.3f}_exceeds_{ood_max_entropy:.2f}"
    elif len(scored) > 1 and top_margin < ood_min_margin and not top_cand.matched_lexicon:
        ood_reason = f"top_margin_{top_margin:.3f}_below_{ood_min_margin:.2f}"

    is_ood = bool(ood_reason)
    decision = "OOD_REJECT" if is_ood else "ACCEPT"

    return ScoringResult(
        edition_id=plan.edition_id,
        edition_fingerprint=plan.edition_fingerprint,
        decision=decision,
        is_ood=is_ood,
        ood_reason=ood_reason or "in_distribution_bearing_match",
        temperature=temperature,
        abstain_prob=abstain_prob,
        entropy=entropy,
        top_margin=top_margin,
        top_candidate=top_cand,
        candidates=tuple(scored),
    )


def compute_nll_and_ece(
    samples: Sequence[dict[str, object]],
    temperature: float,
    num_bins: int = 5,
) -> tuple[float, float]:
    """Compute Negative Log-Likelihood and Expected Calibration Error on in-distribution samples."""
    id_samples = [s for s in samples if not s.get("is_ood", False) and int(s.get("true_index", -1)) >= 0]
    if not id_samples:
        return 0.0, 0.0

    total_nll = 0.0
    bin_conf = [0.0] * num_bins
    bin_acc = [0.0] * num_bins
    bin_cnt = [0] * num_bins

    for sample in id_samples:
        logits = [float(x) for x in sample["raw_logits"]]  # type: ignore[index]
        target = int(sample["true_index"])
        probs = stable_softmax(logits, temperature=temperature)
        p_true = max(1e-12, probs[target])
        total_nll -= math.log(p_true)

        pred = max(range(len(probs)), key=lambda i: probs[i])
        conf = probs[pred]
        acc = 1.0 if pred == target else 0.0
        b_idx = min(num_bins - 1, int(conf * num_bins))
        bin_conf[b_idx] += conf
        bin_acc[b_idx] += acc
        bin_cnt[b_idx] += 1

    n = len(id_samples)
    ece = 0.0
    for idx in range(num_bins):
        if bin_cnt[idx] > 0:
            avg_conf = bin_conf[idx] / bin_cnt[idx]
            avg_acc = bin_acc[idx] / bin_cnt[idx]
            ece += (bin_cnt[idx] / n) * abs(avg_conf - avg_acc)

    return total_nll / n, ece


def fit_temperature_scaling(samples: Sequence[dict[str, object]]) -> CalibrationReport:
    """Fit post-hoc temperature scalar T > 0 minimizing validation NLL via deterministic search."""
    id_samples = [s for s in samples if not s.get("is_ood", False) and int(s.get("true_index", -1)) >= 0]
    nll_before, ece_before = compute_nll_and_ece(id_samples, temperature=1.0)
    if not id_samples:
        return CalibrationReport(
            fitted_temperature=1.0,
            nll_before=0.0,
            nll_after=0.0,
            ece_before=0.0,
            ece_after=0.0,
            sample_count=0,
        )

    best_t = 1.0
    best_nll = nll_before
    # Coarse-to-fine deterministic search over [0.4, 5.0]
    for step in range(4, 51):
        cand_t = step * 0.1
        cand_nll, _ = compute_nll_and_ece(id_samples, temperature=cand_t)
        if cand_nll < best_nll:
            best_nll = cand_nll
            best_t = cand_t

    low = max(0.2, best_t - 0.12)
    high = best_t + 0.12
    for step in range(25):
        cand_t = low + (high - low) * (step / 24.0)
        cand_nll, _ = compute_nll_and_ece(id_samples, temperature=cand_t)
        if cand_nll < best_nll:
            best_nll = cand_nll
            best_t = cand_t

    nll_after, ece_after = compute_nll_and_ece(id_samples, temperature=best_t)
    return CalibrationReport(
        fitted_temperature=best_t,
        nll_before=nll_before,
        nll_after=nll_after,
        ece_before=ece_before,
        ece_after=ece_after,
        sample_count=len(id_samples),
    )


# ---------------------------------------------------------------------------
# TRAP-61: per-edition OOD boundary fitting with cold-start prior shrinkage
# ---------------------------------------------------------------------------


def _sample_calibrated_features(
    raw_logits: Sequence[float],
    temperature: float,
    num_bins_for_clamp: float = 500.0,
) -> tuple[float, float, float]:
    """Project stored raw candidate logits to the three OOD-gate features under a fixed T.

    Returns ``(top_confidence, entropy, top_margin)`` computed over the candidate-only
    distribution, matching the scalar gate features consumed by ``score_expansion_plan``.
    """
    probs = stable_softmax(list(raw_logits), temperature=temperature, clamp_limit=num_bins_for_clamp)
    ordered = sorted(probs, reverse=True)
    top_conf = ordered[0]
    margin = (ordered[0] - ordered[1]) if len(ordered) > 1 else 1.0
    entropy = shannon_entropy(probs)
    return top_conf, entropy, max(0.0, margin)


def _shrink_toward_prior(fitted: float, prior: float, effective: float, strength: float) -> float:
    """Convex shrinkage: fully prior at zero evidence, asymptotically the fit as evidence grows."""
    weight = max(0.0, effective) / (max(0.0, effective) + max(1e-9, float(strength)))
    return prior * (1.0 - weight) + fitted * weight


def _best_scalar_threshold(
    id_values: Sequence[float],
    ood_values: Sequence[float],
    prior: float,
    grid: Sequence[float],
    reject_when_below: bool,
) -> tuple[float, int]:
    """Deterministically pick the grid threshold minimizing total OOD-gate misclassifications.

    A confidence/margin gate rejects when the feature is below the threshold; an entropy gate
    rejects when the feature is above it. Ties resolve toward the configured prior so a weak
    signal cannot drift the boundary arbitrarily far from the static safe default.
    """
    best_threshold = float(prior)
    best_loss: int | None = None
    for candidate in grid:
        if reject_when_below:
            false_reject = sum(1 for value in id_values if value < candidate)
            false_accept = sum(1 for value in ood_values if value >= candidate)
        else:
            false_reject = sum(1 for value in id_values if value > candidate)
            false_accept = sum(1 for value in ood_values if value <= candidate)
        loss = false_reject + false_accept
        if best_loss is None or loss < best_loss or (
            loss == best_loss and abs(candidate - prior) < abs(best_threshold - prior)
        ):
            best_loss = loss
            best_threshold = candidate
    return best_threshold, int(best_loss or 0)


def _threshold_grid(start: float, stop: float, steps: int) -> tuple[float, ...]:
    if steps <= 0:
        return (float(start),)
    span = stop - start
    return tuple(start + span * (idx / steps) for idx in range(steps + 1))


def fit_ood_boundaries(
    samples: Sequence[dict[str, object]],
    temperature: float,
    prior_min_confidence: float,
    prior_max_entropy: float,
    prior_min_margin: float,
    min_ood_samples: int = 3,
    shrink_strength: float = 8.0,
) -> OodBoundaryFit:
    """Fit per-edition OOD rejection thresholds using both ID and OOD eval samples (TRAP-61).

    OOD samples are first-class evidence here (never skipped). When fewer than
    ``min_ood_samples`` OOD observations exist, each fitted threshold is convex-shrunk toward
    the static prior; with no OOD evidence at all the prior is returned verbatim.
    """
    id_samples = [s for s in samples if not s.get("is_ood", False) and int(s.get("true_index", -1)) >= 0]
    ood_samples = [s for s in samples if bool(s.get("is_ood", False))]
    id_count, ood_count = len(id_samples), len(ood_samples)

    if ood_count == 0:
        return OodBoundaryFit(
            min_confidence=float(prior_min_confidence),
            max_entropy=float(prior_max_entropy),
            min_margin=float(prior_min_margin),
            in_domain_samples=id_count,
            out_of_domain_samples=0,
            fit_status="prior_only",
        )

    id_conf, id_entropy, id_margin = [], [], []
    for sample in id_samples:
        conf, entropy, margin = _sample_calibrated_features(
            [float(x) for x in sample["raw_logits"]],  # type: ignore[index]
            temperature=temperature,
        )
        id_conf.append(conf)
        id_entropy.append(entropy)
        id_margin.append(margin)

    ood_conf, ood_entropy, ood_margin = [], [], []
    for sample in ood_samples:
        conf, entropy, margin = _sample_calibrated_features(
            [float(x) for x in sample["raw_logits"]],  # type: ignore[index]
            temperature=temperature,
        )
        ood_conf.append(conf)
        ood_entropy.append(entropy)
        ood_margin.append(margin)

    conf_fit, _ = _best_scalar_threshold(
        id_conf, ood_conf, prior_min_confidence, _threshold_grid(0.05, 0.95, 36), reject_when_below=True
    )
    entropy_fit, _ = _best_scalar_threshold(
        id_entropy, ood_entropy, prior_max_entropy, _threshold_grid(0.0, 2.6, 39), reject_when_below=False
    )
    margin_fit, _ = _best_scalar_threshold(
        id_margin, ood_margin, prior_min_margin, _threshold_grid(0.0, 0.95, 38), reject_when_below=True
    )

    effective = float(ood_count + min(ood_count, id_count))
    if ood_count < min_ood_samples:
        return OodBoundaryFit(
            min_confidence=_shrink_toward_prior(conf_fit, prior_min_confidence, effective, shrink_strength),
            max_entropy=_shrink_toward_prior(entropy_fit, prior_max_entropy, effective, shrink_strength),
            min_margin=_shrink_toward_prior(margin_fit, prior_min_margin, effective, shrink_strength),
            in_domain_samples=id_count,
            out_of_domain_samples=ood_count,
            fit_status="shrunk_to_prior",
        )

    return OodBoundaryFit(
        min_confidence=conf_fit,
        max_entropy=entropy_fit,
        min_margin=margin_fit,
        in_domain_samples=id_count,
        out_of_domain_samples=ood_count,
        fit_status="fitted",
    )


def fit_temperature_with_prior_shrink(
    samples: Sequence[dict[str, object]],
    prior_temperature: float,
    min_id_samples: int = 6,
    shrink_strength: float = 8.0,
) -> tuple[CalibrationReport, str]:
    """Fit temperature on ID samples and shrink toward the static prior on a cold-start edition."""
    report = fit_temperature_scaling(samples)
    if report.sample_count == 0:
        return (
            CalibrationReport(
                fitted_temperature=float(prior_temperature),
                nll_before=0.0,
                nll_after=0.0,
                ece_before=0.0,
                ece_after=0.0,
                sample_count=0,
            ),
            "prior_only",
        )
    if report.sample_count < min_id_samples:
        shrunk = _shrink_toward_prior(
            fitted=report.fitted_temperature,
            prior=prior_temperature,
            effective=float(report.sample_count),
            strength=shrink_strength,
        )
        return (
            CalibrationReport(
                fitted_temperature=shrunk,
                nll_before=report.nll_before,
                nll_after=report.nll_after,
                ece_before=report.ece_before,
                ece_after=report.ece_after,
                sample_count=report.sample_count,
            ),
            "shrunk_to_prior",
        )
    return report, "fitted"


def compute_calibration_fingerprint(
    edition_id: str,
    edition_fingerprint: str,
    temperature: float,
    ood_min_confidence: float,
    ood_max_entropy: float,
    ood_min_margin: float,
) -> str:
    """Stable 24-char SHA-256 digest sealing every scoring-affecting calibration parameter (TRAP-61)."""
    payload = {
        "edition_id": edition_id,
        "edition_fingerprint": edition_fingerprint,
        "temperature": round(float(temperature), 9),
        "ood_min_confidence": round(float(ood_min_confidence), 9),
        "ood_max_entropy": round(float(ood_max_entropy), 9),
        "ood_min_margin": round(float(ood_min_margin), 9),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
