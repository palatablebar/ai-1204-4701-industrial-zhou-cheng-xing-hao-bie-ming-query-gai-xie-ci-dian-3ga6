"""Public data contracts for the bearing rewrite intent scorer and calibrator."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ScoredCandidate:
    """Single rewrite candidate augmented with raw and temperature-calibrated probabilities."""

    rewritten_code: str
    canonical_code: str
    hop_count: int
    raw_logit: float
    uncalibrated_prob: float
    calibrated_prob: float
    matched_lexicon: bool
    structural_match: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "rewritten_code": self.rewritten_code,
            "canonical_code": self.canonical_code,
            "hop_count": self.hop_count,
            "raw_logit": round(self.raw_logit, 4),
            "uncalibrated_prob": round(self.uncalibrated_prob, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "matched_lexicon": self.matched_lexicon,
            "structural_match": self.structural_match,
        }


@dataclass(frozen=True)
class ScoringResult:
    """Calibrated ranking output with explicit OOD abstention decision."""

    edition_id: str
    edition_fingerprint: str
    decision: str
    is_ood: bool
    ood_reason: str
    temperature: float
    abstain_prob: float
    entropy: float
    top_margin: float
    top_candidate: ScoredCandidate | None
    candidates: tuple[ScoredCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_fingerprint": self.edition_fingerprint,
            "decision": self.decision,
            "is_ood": self.is_ood,
            "ood_reason": self.ood_reason,
            "temperature": round(self.temperature, 4),
            "abstain_prob": round(self.abstain_prob, 6),
            "entropy": round(self.entropy, 6),
            "top_margin": round(self.top_margin, 6),
            "top_candidate": self.top_candidate.to_dict() if self.top_candidate else None,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True)
class CalibrationReport:
    """Before/after temperature-scaling calibration metrics on a validation set."""

    fitted_temperature: float
    nll_before: float
    nll_after: float
    ece_before: float
    ece_after: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fitted_temperature": round(self.fitted_temperature, 4),
            "nll_before": round(self.nll_before, 6),
            "nll_after": round(self.nll_after, 6),
            "ece_before": round(self.ece_before, 6),
            "ece_after": round(self.ece_after, 6),
            "sample_count": self.sample_count,
        }
