"""Public data contracts for the bearing specification rewrite expander module."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RewriteStep:
    """Single directed transformation edge in a bearing rewrite path."""

    source_code: str
    target_code: str
    rule_type: str
    brand: str
    step_log_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_code": self.source_code,
            "target_code": self.target_code,
            "rule_type": self.rule_type,
            "brand": self.brand,
            "step_log_score": round(self.step_log_score, 4),
        }


@dataclass(frozen=True)
class RewriteCandidate:
    """Beam search rewrite hypothesis with raw and length-normalized scores."""

    source_token: str
    rewritten_code: str
    canonical_code: str
    path: tuple[RewriteStep, ...]
    hop_count: int
    raw_log_score: float
    length_normalized_score: float
    matched_lexicon: bool
    structural_match: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_token": self.source_token,
            "rewritten_code": self.rewritten_code,
            "canonical_code": self.canonical_code,
            "hop_count": self.hop_count,
            "raw_log_score": round(self.raw_log_score, 4),
            "length_normalized_score": round(self.length_normalized_score, 4),
            "matched_lexicon": self.matched_lexicon,
            "structural_match": self.structural_match,
            "path": [step.to_dict() for step in self.path],
        }


@dataclass(frozen=True)
class ExpansionPlan:
    """Complete rewrite candidate set bound to a specific lexicon edition fingerprint."""

    edition_id: str
    edition_fingerprint: str
    source_code: str
    candidates: tuple[RewriteCandidate, ...]
    cycles_blocked: int
    duplicates_pruned: int
    beam_width: int
    max_depth: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_fingerprint": self.edition_fingerprint,
            "source_code": self.source_code,
            "candidate_count": len(self.candidates),
            "cycles_blocked": self.cycles_blocked,
            "duplicates_pruned": self.duplicates_pruned,
            "beam_width": self.beam_width,
            "max_depth": self.max_depth,
            "candidates": [cand.to_dict() for cand in self.candidates],
        }
