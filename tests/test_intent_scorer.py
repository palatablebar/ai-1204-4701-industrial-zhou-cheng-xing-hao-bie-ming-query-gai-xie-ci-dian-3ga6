"""Unit tests for M5 intent_scorer (stable Softmax/LogSumExp, temperature scaling, OOD rejection)."""

from __future__ import annotations

import json
import math
import unittest
from pathlib import Path

from bearing_query_hub.intent_scorer.service import IntentScorerService
from bearing_query_hub.spec_expander.contracts import ExpansionPlan, RewriteCandidate


class TestIntentScorer(unittest.TestCase):
    def setUp(self) -> None:
        self.scorer = IntentScorerService(
            {
                "temperature": 1.65,
                "ood_min_confidence": 0.42,
                "ood_max_entropy": 1.55,
                "ood_min_margin": 0.08,
                "logit_clamp_guard": 500.0,
            }
        )

    def test_extreme_logits_numerical_stability_trap_31(self) -> None:
        """TRAP-31: Softmax and LogSumExp stay finite and normalized under +/-300 extreme logits."""
        pos_extreme = [320.0, 319.0, -320.0]
        neg_extreme = [-320.0, -318.0, -350.0]

        probs_pos = self.scorer.softmax(pos_extreme, temperature=1.0)
        probs_neg = self.scorer.softmax(neg_extreme, temperature=1.0)
        lse_pos = self.scorer.logsumexp(pos_extreme)
        lse_neg = self.scorer.logsumexp(neg_extreme)

        for vec in (probs_pos, probs_neg):
            self.assertTrue(all(math.isfinite(p) for p in vec))
            self.assertAlmostEqual(sum(vec), 1.0, places=9)
        self.assertTrue(math.isfinite(lse_pos))
        self.assertTrue(math.isfinite(lse_neg))
        self.assertGreater(probs_pos[0], probs_pos[1])
        self.assertGreater(probs_neg[1], probs_neg[0])

    def test_nan_inf_and_invalid_temperature_guards_trap_31(self) -> None:
        """TRAP-31: NaN/Inf logits are sanitized and non-positive temperature is rejected."""
        probs = self.scorer.softmax([float("nan"), 10.0, float("-inf")], temperature=1.5)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertGreater(probs[1], 0.99)
        with self.assertRaises(ValueError):
            self.scorer.softmax([1.0, 2.0], temperature=0.0)

    def test_temperature_scaling_calibrates_overconfident_logits_trap_44(self) -> None:
        """TRAP-44: fitted temperature scaling improves NLL/ECE over uncalibrated T=1.0 logits."""
        eval_path = Path(__file__).resolve().parents[1] / "sample_data" / "calibration_eval_set.json"
        samples = json.loads(eval_path.read_text(encoding="utf-8"))["samples"]
        report = self.scorer.calibrate_temperature(samples)
        self.assertGreater(report.sample_count, 5)
        self.assertGreater(report.fitted_temperature, 1.0)
        self.assertLessEqual(report.nll_after, report.nll_before)
        self.assertLessEqual(report.ece_after, report.ece_before + 1e-6)

    def test_ood_rejects_unknown_non_bearing_candidate_trap_44(self) -> None:
        """TRAP-44: single unknown non-bearing candidate is rejected instead of getting fake 1.0 prob."""
        unknown_plan = ExpansionPlan(
            edition_id="ed-1",
            edition_fingerprint="fp-1",
            source_code="999999",
            candidates=(
                RewriteCandidate(
                    source_token="999999",
                    rewritten_code="999999",
                    canonical_code="999999",
                    path=(),
                    hop_count=0,
                    raw_log_score=0.04,
                    length_normalized_score=0.04,
                    matched_lexicon=False,
                    structural_match=False,
                ),
            ),
            cycles_blocked=0,
            duplicates_pruned=0,
            beam_width=6,
            max_depth=4,
        )
        result = self.scorer.score_plan(unknown_plan)
        self.assertTrue(result.is_ood)
        self.assertEqual(result.decision, "OOD_REJECT")
        self.assertGreater(result.abstain_prob, 0.5)
        self.assertLess(result.top_candidate.calibrated_prob, 0.42)  # type: ignore[union-attr]

    def test_in_distribution_bearing_candidate_accepted_with_calibration(self) -> None:
        plan = ExpansionPlan(
            edition_id="ed-1",
            edition_fingerprint="fp-1",
            source_code="6205-2RSH",
            candidates=(
                RewriteCandidate(
                    source_token="6205-2RSH",
                    rewritten_code="6205-2RS",
                    canonical_code="6205-2RS",
                    path=(),
                    hop_count=1,
                    raw_log_score=0.88,
                    length_normalized_score=0.81,
                    matched_lexicon=True,
                    structural_match=True,
                ),
                RewriteCandidate(
                    source_token="6205-2RSH",
                    rewritten_code="6205-2RSH",
                    canonical_code="6205-2RS",
                    path=(),
                    hop_count=0,
                    raw_log_score=0.22,
                    length_normalized_score=0.22,
                    matched_lexicon=True,
                    structural_match=True,
                ),
            ),
            cycles_blocked=1,
            duplicates_pruned=0,
            beam_width=6,
            max_depth=4,
        )
        result = self.scorer.score_plan(plan)
        self.assertFalse(result.is_ood)
        self.assertEqual(result.decision, "ACCEPT")
        assert result.top_candidate is not None
        self.assertEqual(result.top_candidate.rewritten_code, "6205-2RS")
        # Temperature > 1.0 softens overconfident uncalibrated probability
        self.assertLess(result.top_candidate.calibrated_prob, result.top_candidate.uncalibrated_prob)

    def test_empty_expansion_plan_triggers_ood_reject(self) -> None:
        empty = ExpansionPlan(
            edition_id="ed-1",
            edition_fingerprint="fp-1",
            source_code="",
            candidates=(),
            cycles_blocked=0,
            duplicates_pruned=0,
            beam_width=6,
            max_depth=4,
        )
        res = self.scorer.score_plan(empty)
        self.assertTrue(res.is_ood)
        self.assertEqual(res.ood_reason, "empty_candidate_plan")
        self.assertEqual(res.abstain_prob, 1.0)


if __name__ == "__main__":
    unittest.main()
