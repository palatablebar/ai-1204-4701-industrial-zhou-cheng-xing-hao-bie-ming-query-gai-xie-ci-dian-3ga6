"""Unit tests for M4 spec_expander (controlled beam search, length normalization, cycle blocking)."""

from __future__ import annotations

import unittest

from bearing_query_hub.alias_lexicon.contracts import AliasRule
from bearing_query_hub.alias_lexicon.service import AliasLexiconService
from bearing_query_hub.edition_gate.contracts import EditionRecord, EffectiveWindow, RouteDecision
from bearing_query_hub.edition_gate.window_router import build_effective_window
from bearing_query_hub.iso_parser.service import IsoParserService
from bearing_query_hub.spec_expander.service import SpecExpanderService


class TestSpecExpander(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = IsoParserService()
        self.lexicon = AliasLexiconService()
        self.expander = SpecExpanderService(
            {
                "beam_width": 5,
                "max_depth": 4,
                "length_penalty_alpha": 0.72,
                "max_candidates": 6,
            }
        )
        self.rules = [
            AliasRule("180205", "6205-2RS", "GB_OLD", 0.96, "legacy_gb"),
            AliasRule("6205DDU", "6205-2RS", "NSK", 0.98, "brand_seal"),
            AliasRule("6205-2RSH", "6205-2RS", "SKF", 0.99, "brand_seal"),
            AliasRule("6205-2RS", "180205", "GB_OLD", 0.95, "cycle_back"),
            AliasRule("6205-2RS", "6205DDU", "NSK", 0.95, "cycle_back"),
            AliasRule("6205LLU", "6205DDU", "NTN", 0.97, "brand_seal"),
        ]
        self.snapshot = self.lexicon.compile_rules("ed-exp-1", self.rules)

    def test_beam_search_blocks_cycles_and_deduplicates_paths_trap_49(self) -> None:
        """TRAP-49: cyclic alias graphs do not loop or emit duplicate rewritten codes."""
        parsed = self.parser.parse("采购 NTN 6205LLU 双面密封轴承")
        plan = self.expander.expand(parsed, self.snapshot)
        self.assertGreater(plan.cycles_blocked, 0)
        rewritten_codes = [c.rewritten_code for c in plan.candidates]
        # Zero duplicate target codes in final candidates
        self.assertEqual(len(rewritten_codes), len(set(rewritten_codes)))
        # Every path must have unique visited nodes (no repeated source/target cycles)
        for cand in plan.candidates:
            visited = [cand.source_token] + [step.target_code for step in cand.path]
            self.assertEqual(len(visited), len(set(visited)))
        self.assertEqual(plan.candidates[0].rewritten_code, "6205-2RS")

    def test_length_normalization_counteracts_raw_sum_bias_trap_49(self) -> None:
        """TRAP-49: length normalization dampens positive multi-hop inflation and balances scores."""
        short_norm = self.expander.score_path_length_normalized(1.2, hop_count=0)
        long_norm = self.expander.score_path_length_normalized(1.2, hop_count=3)
        self.assertGreater(short_norm, long_norm)
        # Negative log-score gets penalized further for excessive hops
        neg_short = self.expander.score_path_length_normalized(-0.5, hop_count=1)
        neg_long = self.expander.score_path_length_normalized(-0.5, hop_count=4)
        self.assertGreater(neg_short, neg_long)

    def test_edition_fingerprint_mismatch_guard(self) -> None:
        parsed = self.parser.parse("SKF 6205-2RSH")
        window: EffectiveWindow = build_effective_window("2026-01-01T00:00:00Z", "2026-12-31T00:00:00Z")
        mismatched_route = RouteDecision(
            selected_edition=EditionRecord(
                edition_id="ed-exp-1",
                status="active",
                window=window,
                canary_ratio=1.0,
                lock_version=2,
                fingerprint="wrong-fingerprint-000",
                notes="",
                alias_count=len(self.rules),
            ),
            fallback_edition_id=None,
            lane="active",
            bucket_value=0.1,
            evaluated_at="2026-03-01T00:00:00Z",
            reason="test",
        )
        with self.assertRaises(ValueError):
            self.expander.expand(parsed, self.snapshot, route_decision=mismatched_route)

    def test_structural_fallback_for_unlisted_bearing_code(self) -> None:
        parsed = self.parser.parse("进口 6207-2RSH/C3 轴承")
        plan = self.expander.expand(parsed, self.snapshot)
        codes = [c.rewritten_code for c in plan.candidates]
        self.assertIn("6207-2RS-C3", codes)
        self.assertIn("6207-2RS", codes)

    def test_empty_query_returns_empty_plan_bound_to_edition(self) -> None:
        parsed = self.parser.parse("   ")
        plan = self.expander.expand(parsed, self.snapshot)
        self.assertEqual(plan.edition_id, self.snapshot.edition_id)
        self.assertEqual(plan.edition_fingerprint, self.snapshot.edition_fingerprint)
        self.assertEqual(len(plan.candidates), 0)

    def test_brand_hint_boosts_matching_brand_transition(self) -> None:
        parsed = self.parser.parse("NSK 6205DDU 采购")
        plan = self.expander.expand(parsed, self.snapshot)
        self.assertGreaterEqual(len(plan.candidates), 2)
        self.assertEqual(plan.candidates[0].canonical_code, "6205-2RS")
        self.assertTrue(plan.candidates[0].matched_lexicon)


if __name__ == "__main__":
    unittest.main()
