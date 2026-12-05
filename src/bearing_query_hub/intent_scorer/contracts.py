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


@dataclass(frozen=True)
class OodBoundaryFit:
    """Per-edition OOD rejection thresholds fitted jointly on in-domain and out-of-domain samples."""

    min_confidence: float
    max_entropy: float
    min_margin: float
    in_domain_samples: int
    out_of_domain_samples: int
    fit_status: str  # "fitted" | "shrunk_to_prior" | "prior_only"

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_confidence": round(self.min_confidence, 6),
            "max_entropy": round(self.max_entropy, 6),
            "min_margin": round(self.min_margin, 6),
            "in_domain_samples": self.in_domain_samples,
            "out_of_domain_samples": self.out_of_domain_samples,
            "fit_status": self.fit_status,
        }


@dataclass(frozen=True)
class EditionCalibration:
    """Independent, persistable calibration parameters owned by a single lexicon edition (TRAP-61)."""

    edition_id: str
    edition_fingerprint: str
    temperature: float
    ood_min_confidence: float
    ood_max_entropy: float
    ood_min_margin: float
    calibration_fingerprint: str
    fit_status: str
    id_sample_count: int
    ood_sample_count: int
    nll_before: float
    nll_after: float
    ece_before: float
    ece_after: float
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_fingerprint": self.edition_fingerprint,
            "temperature": round(self.temperature, 6),
            "ood_min_confidence": round(self.ood_min_confidence, 6),
            "ood_max_entropy": round(self.ood_max_entropy, 6),
            "ood_min_margin": round(self.ood_min_margin, 6),
            "calibration_fingerprint": self.calibration_fingerprint,
            "fit_status": self.fit_status,
            "id_sample_count": self.id_sample_count,
            "ood_sample_count": self.ood_sample_count,
            "nll_before": round(self.nll_before, 6),
            "nll_after": round(self.nll_after, 6),
            "ece_before": round(self.ece_before, 6),
            "ece_after": round(self.ece_after, 6),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EditionCalibrationReport:
    """Full fit outcome: persisted per-edition calibration plus the underlying quality metrics."""

    calibration: EditionCalibration
    temperature_report: CalibrationReport
    ood_boundary: OodBoundaryFit
    invalidated_cache_rows: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibration": self.calibration.to_dict(),
            "temperature_report": self.temperature_report.to_dict(),
            "ood_boundary": self.ood_boundary.to_dict(),
            "invalidated_cache_rows": self.invalidated_cache_rows,
        }
