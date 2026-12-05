"""Service facade for ISO/GB industrial bearing query parsing."""

from __future__ import annotations

from typing import Any

from .contracts import BearingStructure, CharSpan, ParsedQuery
from .parser_engine import (
    decompose_bearing_code,
    map_clean_span_to_raw,
    parse_bearing_query,
)


class IsoParserService:
    """Stateless service entrypoint for character-offset-preserving bearing query parsing."""

    def __init__(self, parser_policy: dict[str, Any] | None = None) -> None:
        policy = parser_policy or {}
        self.max_query_chars = int(policy.get("max_query_chars", 256))
        self.strip_emoji = bool(policy.get("strip_emoji_and_controls", True))
        self.default_clearance = str(policy.get("default_clearance", "CN"))

    def parse(self, raw_query: str | None) -> ParsedQuery:
        """Parse a single raw procurement query with offset map preservation."""
        return parse_bearing_query(
            raw_query=raw_query,
            max_chars=self.max_query_chars,
            strip_emoji=self.strip_emoji,
            default_clearance=self.default_clearance,
        )

    def parse_batch(self, raw_queries: list[str | None]) -> list[ParsedQuery]:
        """Parse multiple queries in order, preserving degraded flags per record."""
        return [self.parse(query) for query in raw_queries]

    def inspect_code(self, code: str) -> BearingStructure:
        """Decompose an already-isolated bearing model code into ISO/GB components."""
        return decompose_bearing_code(code, default_clearance=self.default_clearance)

    def locate_raw_span(self, parsed: ParsedQuery, clean_start: int, clean_end: int) -> CharSpan:
        """Project a clean substring range back onto original raw query character coordinates."""
        return map_clean_span_to_raw(clean_start, clean_end, parsed.offset_map)

    def highlight_raw_tokens(self, parsed: ParsedQuery) -> list[dict[str, Any]]:
        """Return raw-coordinate highlight annotations for downstream search UIs or audit logs."""
        highlights: list[dict[str, Any]] = []
        for token in parsed.tokens:
            highlights.append(
                {
                    "normalized_code": token.text,
                    "raw_start": token.raw_span.start,
                    "raw_end": token.raw_span.end,
                    "raw_excerpt": token.raw_excerpt,
                    "series_type": token.structure.series_type,
                    "inner_mm": token.structure.inner_mm,
                    "seal_code": token.structure.seal_code,
                    "clearance_code": token.structure.clearance_code,
                }
            )
        return highlights
