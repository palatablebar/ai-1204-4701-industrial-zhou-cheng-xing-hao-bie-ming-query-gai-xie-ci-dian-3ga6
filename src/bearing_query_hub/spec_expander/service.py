"""Service facade for version-bound bearing specification expansion."""

from __future__ import annotations

from typing import Any

from bearing_query_hub.alias_lexicon.contracts import LexiconSnapshot
from bearing_query_hub.edition_gate.contracts import RouteDecision
from bearing_query_hub.iso_parser.contracts import ParsedQuery

from .beam_graph import length_normalized_score, run_controlled_beam_search
from .contracts import ExpansionPlan


class SpecExpanderService:
    """Expands parsed bearing queries against the routed lexicon snapshot via beam search."""

    def __init__(self, expander_policy: dict[str, Any] | None = None) -> None:
        policy = expander_policy or {}
        self.beam_width = int(policy.get("beam_width", 6))
        self.max_depth = int(policy.get("max_depth", 4))
        self.length_penalty_alpha = float(policy.get("length_penalty_alpha", 0.72))
        self.min_step_gain = float(policy.get("min_step_gain", -1.8))
        self.allow_cross_brand_hop = bool(policy.get("allow_cross_brand_hop", True))
        self.max_candidates = int(policy.get("max_candidates", 8))

    def expand(
        self,
        parsed_query: ParsedQuery,
        snapshot: LexiconSnapshot,
        route_decision: RouteDecision | None = None,
    ) -> ExpansionPlan:
        """Build a controlled beam-search rewrite plan bound to the active lexicon fingerprint."""
        if route_decision is not None:
            expected_id = route_decision.selected_edition.edition_id
            expected_fp = route_decision.selected_edition.fingerprint
            if snapshot.edition_id != expected_id or snapshot.edition_fingerprint != expected_fp:
                raise ValueError(
                    f"Lexicon snapshot mismatch: snapshot=({snapshot.edition_id}, {snapshot.edition_fingerprint}) "
                    f"vs route=({expected_id}, {expected_fp})"
                )

        token = parsed_query.primary_token
        if token is None:
            return ExpansionPlan(
                edition_id=snapshot.edition_id,
                edition_fingerprint=snapshot.edition_fingerprint,
                source_code="",
                candidates=(),
                cycles_blocked=0,
                duplicates_pruned=0,
                beam_width=self.beam_width,
                max_depth=self.max_depth,
            )

        return run_controlled_beam_search(
            token=token,
            snapshot=snapshot,
            brand_hints=parsed_query.brand_hints,
            beam_width=self.beam_width,
            max_depth=self.max_depth,
            length_penalty_alpha=self.length_penalty_alpha,
            min_step_gain=self.min_step_gain,
            allow_cross_brand_hop=self.allow_cross_brand_hop,
            max_candidates=self.max_candidates,
        )

    def score_path_length_normalized(self, raw_log_score: float, hop_count: int) -> float:
        """Expose length-normalized beam score calculation for diagnostics and evaluation."""
        return length_normalized_score(raw_log_score, hop_count, self.length_penalty_alpha)
