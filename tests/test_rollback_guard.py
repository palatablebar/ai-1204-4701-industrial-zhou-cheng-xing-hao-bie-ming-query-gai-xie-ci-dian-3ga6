"""Unit tests for M6 rollback_guard (version+config hash cache invalidation & canary rollback)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bearing_query_hub.core.lexicon_db import LexiconDatabase
from bearing_query_hub.edition_gate.service import EditionGateService
from bearing_query_hub.intent_scorer.contracts import ScoredCandidate, ScoringResult
from bearing_query_hub.rollback_guard.service import RollbackGuardService


class TestRollbackGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = LexiconDatabase(Path(self._tmp.name) / "guard.sqlite3")
        self.gate = EditionGateService(self.db)
        self.guard = RollbackGuardService(
            db=self.db,
            edition_gate=self.gate,
            guard_policy={
                "max_ood_rate": 0.35,
                "max_error_rate": 0.12,
                "min_sample_window": 4,
                "cache_ttl_seconds": 300,
            },
        )
        self.base_ed = self.gate.publish_edition(
            edition_id="ed-base",
            status="active",
            effective_start="2026-01-01T00:00:00Z",
            effective_end="2026-12-31T00:00:00Z",
            canary_ratio=1.0,
            aliases=[{"alias_code": "180205", "target_code": "6205-2RS", "brand": "GB_OLD", "weight": 0.96}],
            expected_lock_version=0,
        )
        self.canary_ed = self.gate.publish_edition(
            edition_id="ed-canary",
            status="canary",
            effective_start="2026-03-01T00:00:00Z",
            effective_end="2026-04-01T00:00:00Z",
            canary_ratio=0.5,
            aliases=[{"alias_code": "180205", "target_code": "6205-2RS-C3", "brand": "GB_OLD", "weight": 0.97}],
            expected_lock_version=0,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stale_cache_invalidated_on_edition_or_config_hash_change_trap_54(self) -> None:
        """TRAP-54: changing edition fingerprint or config hash immediately rejects and evicts stale cache."""
        self.guard.store_cache(
            normalized_query="180205",
            edition_id=self.base_ed.edition_id,
            edition_fingerprint=self.base_ed.fingerprint,
            config_hash="cfg-hash-v1",
            payload={"top_canonical": "6205-2RS", "decision": "ACCEPT"},
            now_epoch=1000,
        )
        hit = self.guard.lookup_cache(
            normalized_query="180205",
            edition_id=self.base_ed.edition_id,
            edition_fingerprint=self.base_ed.fingerprint,
            config_hash="cfg-hash-v1",
            now_epoch=1050,
        )
        self.assertTrue(hit.hit)
        self.assertEqual(hit.status, "HIT")

        # Config hash changes -> STALE_CONFIG_HASH and row evicted from SQLite
        stale_cfg = self.guard.lookup_cache(
            normalized_query="180205",
            edition_id=self.base_ed.edition_id,
            edition_fingerprint=self.base_ed.fingerprint,
            config_hash="cfg-hash-v2",
            now_epoch=1060,
        )
        self.assertFalse(stale_cfg.hit)
        self.assertEqual(stale_cfg.status, "STALE_CONFIG_HASH")
        self.assertEqual(self.db.count_cache_entries(self.base_ed.edition_id), 0)

        # Re-store and test edition fingerprint change -> STALE_EDITION_FINGERPRINT
        self.guard.store_cache(
            normalized_query="180205",
            edition_id=self.base_ed.edition_id,
            edition_fingerprint=self.base_ed.fingerprint,
            config_hash="cfg-hash-v2",
            payload={"top_canonical": "6205-2RS", "decision": "ACCEPT"},
            now_epoch=1070,
        )
        stale_fp = self.guard.lookup_cache(
            normalized_query="180205",
            edition_id=self.base_ed.edition_id,
            edition_fingerprint="new-edition-fp-999",
            config_hash="cfg-hash-v2",
            now_epoch=1080,
        )
        self.assertFalse(stale_fp.hit)
        self.assertEqual(stale_fp.status, "STALE_EDITION_FINGERPRINT")
        self.assertEqual(self.db.count_cache_entries(self.base_ed.edition_id), 0)

    def test_cache_ttl_expiration_rejects_expired_entry(self) -> None:
        self.guard.store_cache(
            normalized_query="6204ZZ",
            edition_id=self.base_ed.edition_id,
            edition_fingerprint=self.base_ed.fingerprint,
            config_hash="cfg-1",
            payload={"top_canonical": "6204-2Z"},
            now_epoch=2000,
        )
        expired = self.guard.lookup_cache(
            normalized_query="6204ZZ",
            edition_id=self.base_ed.edition_id,
            edition_fingerprint=self.base_ed.fingerprint,
            config_hash="cfg-1",
            now_epoch=2301,
        )
        self.assertFalse(expired.hit)
        self.assertEqual(expired.status, "EXPIRED")

    def test_canary_auto_rollback_on_ood_spike_purges_cache(self) -> None:
        self.guard.store_cache(
            normalized_query="180205",
            edition_id=self.canary_ed.edition_id,
            edition_fingerprint=self.canary_ed.fingerprint,
            config_hash="cfg-1",
            payload={"top_canonical": "6205-2RS-C3"},
            now_epoch=1000,
        )
        for idx, is_ood in enumerate((True, True, False, True, True)):
            self.db.record_telemetry(
                edition_id=self.canary_ed.edition_id,
                query_id=f"q-{idx}",
                is_ood=is_ood,
                has_error=False,
                calibrated_confidence=0.22 if is_ood else 0.76,
            )
        verdict = self.guard.evaluate_canary_health(self.canary_ed.edition_id)
        self.assertTrue(verdict.triggered)
        self.assertEqual(verdict.new_status, "rolled_back")
        self.assertEqual(verdict.fallback_edition_id, self.base_ed.edition_id)
        self.assertEqual(self.db.count_cache_entries(self.canary_ed.edition_id), 0)

    def test_healthy_canary_remains_active_below_thresholds(self) -> None:
        for idx in range(5):
            scoring = ScoringResult(
                edition_id=self.canary_ed.edition_id,
                edition_fingerprint=self.canary_ed.fingerprint,
                decision="ACCEPT",
                is_ood=False,
                ood_reason="ok",
                temperature=1.65,
                abstain_prob=0.1,
                entropy=0.4,
                top_margin=0.5,
                top_candidate=ScoredCandidate("6205-2RS-C3", "6205-2RS-C3", 1, 3.0, 0.9, 0.8, True, True),
                candidates=(),
            )
            self.guard.record_scoring_outcome(self.canary_ed.edition_id, f"ok-{idx}", scoring)
        verdict = self.guard.evaluate_canary_health(self.canary_ed.edition_id)
        self.assertFalse(verdict.triggered)
        self.assertEqual(verdict.new_status, "canary")

    def test_insufficient_telemetry_window_defers_rollback(self) -> None:
        for idx in range(2):
            self.db.record_telemetry(self.canary_ed.edition_id, f"few-{idx}", True, True, 0.1)
        verdict = self.guard.evaluate_canary_health(self.canary_ed.edition_id)
        self.assertFalse(verdict.triggered)
        self.assertIn("insufficient_samples", verdict.reason)

    def test_manual_rollback_records_propagation_event(self) -> None:
        verdict = self.guard.rollback_edition(
            edition_id=self.canary_ed.edition_id,
            expected_lock_version=self.canary_ed.lock_version,
            reason="operator_abort",
        )
        self.assertTrue(verdict.triggered)
        events = self.db.list_propagation_events(limit=10)
        self.assertTrue(any(e["action"] == "rollback_propagate" for e in events))


if __name__ == "__main__":
    unittest.main()
