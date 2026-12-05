"""Public data contracts for the ISO bearing query parser module."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CharSpan:
    """Half-open character span [start, end) referencing either clean or raw text."""

    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError(f"Invalid CharSpan([{self.start}, {self.end}))")

    @property
    def length(self) -> int:
        return self.end - self.start

    def slice_from(self, text: str) -> str:
        return text[self.start : self.end]

    def to_dict(self) -> dict[str, int]:
        return {"start": self.start, "end": self.end}


@dataclass(frozen=True)
class BearingStructure:
    """Decomposed ISO/GB structural attributes of a candidate bearing designation."""

    normalized_code: str
    series_type: str
    base_code: str
    bore_code: str
    inner_mm: int | None
    outer_series: str
    seal_code: str
    clearance_code: str
    cage_or_precision: str
    is_legacy_gb: bool
    is_structural_bearing: bool
    structural_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "normalized_code": self.normalized_code,
            "series_type": self.series_type,
            "base_code": self.base_code,
            "bore_code": self.bore_code,
            "inner_mm": self.inner_mm,
            "outer_series": self.outer_series,
            "seal_code": self.seal_code,
            "clearance_code": self.clearance_code,
            "cage_or_precision": self.cage_or_precision,
            "is_legacy_gb": self.is_legacy_gb,
            "is_structural_bearing": self.is_structural_bearing,
            "structural_score": round(self.structural_score, 4),
        }


@dataclass(frozen=True)
class ParsedToken:
    """Extracted bearing candidate token with both clean and raw character spans."""

    text: str
    clean_span: CharSpan
    raw_span: CharSpan
    raw_excerpt: str
    structure: BearingStructure

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "clean_span": self.clean_span.to_dict(),
            "raw_span": self.raw_span.to_dict(),
            "raw_excerpt": self.raw_excerpt,
            "structure": self.structure.to_dict(),
        }


@dataclass(frozen=True)
class ParsedQuery:
    """Normalized bearing procurement query with char-level offset mapping and tokens."""

    raw_query: str
    normalized_text: str
    offset_map: tuple[tuple[int, int], ...]
    brand_hints: tuple[str, ...]
    tokens: tuple[ParsedToken, ...]
    degraded: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def primary_token(self) -> ParsedToken | None:
        if not self.tokens:
            return None
        return max(self.tokens, key=lambda tok: (tok.structure.structural_score, len(tok.text)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_text": self.normalized_text,
            "brand_hints": list(self.brand_hints),
            "tokens": [tok.to_dict() for tok in self.tokens],
            "degraded": self.degraded,
            "warnings": list(self.warnings),
            "offset_count": len(self.offset_map),
        }
