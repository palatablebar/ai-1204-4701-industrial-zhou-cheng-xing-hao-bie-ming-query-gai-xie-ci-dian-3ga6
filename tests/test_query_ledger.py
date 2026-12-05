"""Unit tests for M7 query_ledger (audit receipts, tamper verification, cross-module propagation)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bearing_query_hub.query_ledger.service import QueryLedgerService


class TestQueryLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(__file__).resolve().parents[1]
        self.sample_base = root / "sample_data" / "bearing_editions.json"
        self.policy_path = root / "configs" / "lexicon_policy.json"
        self.svc = QueryLedgerService(
            db_path=Path(self._tmp.name) / "ledger.sqlite3",
            policy_path=self.policy_path,
        )
        self.svc.seed_editions(self.sample_base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rewrite_generates_verifiable_receipt_and_cache_hit_on_repeat(self) -> None:
        first = self.svc.execute_rewrite(
            raw_query="采购 SKF 6205-2RSH 深沟球轴承",
            tenant_id="plant-a",
            query_id="q-1",
            timestamp="2026-03-15T09:00:00Z",
            now_epoch=5000,
        )
        self.assertEqual(first.decision, "ACCEPT")
        self.assertEqual(first.top_canonical, "6205-2RS")
        self.assertEqual(first.cache_status, "MISS")

        second = self.svc.execute_rewrite(
            raw_query="采购 SKF 6205-2RSH 深沟球轴承",
            tenant_id="plant-a",
            query_id="q-2",
            timestamp="2026-03-15T09:01:00Z",
            now_epoch=5060,
        )
        self.assertEqual(second.cache_status, "HIT")
        self.assertEqual(second.top_canonical, "6205-2RS")

        verdict = self.svc.verify_ledger()
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.receipts_checked, 2)

    def test_tampered_audit_receipt_detected_by_verify_ledger(self) -> None:
        rcpt = self.svc.execute_rewrite(
            raw_query="180205 电机轴承",
            tenant_id="plant-a",
            query_id="q-tamper",
            timestamp="2026-03-15T09:00:00Z",
        )
        with self.svc.db.transaction() as conn:
            conn.execute(
                "UPDATE audit_receipts SET top_canonical = '6309-2RS' WHERE receipt_id = ?",
                (rcpt.receipt_id,),
            )
        verdict = self.svc.verify_ledger()
        self.assertFalse(verdict.ok)
        self.assertIn(rcpt.receipt_id, verdict.tampered_receipt_ids)

    def test_policy_update_invalidates_cached_rewrite_and_recomputes(self) -> None:
        first = self.svc.execute_rewrite(
            raw_query="NSK 6204ZZ 轴承",
            tenant_id="plant-b",
            query_id="q-pol-1",
            timestamp="2026-03-15T09:00:00Z",
            now_epoch=6000,
        )
        self.assertEqual(first.cache_status, "MISS")
        old_hash = self.svc.config_hash

        new_policy = dict(self.svc.policy)
        new_scorer = dict(new_policy["scorer"])
        new_scorer["temperature"] = 2.1
        new_policy["scorer"] = new_scorer
        new_hash = self.svc.update_policy(new_policy)
        self.assertNotEqual(old_hash, new_hash)

        second = self.svc.execute_rewrite(
            raw_query="NSK 6204ZZ 轴承",
            tenant_id="plant-b",
            query_id="q-pol-2",
            timestamp="2026-03-15T09:02:00Z",
            now_epoch=6060,
        )
        self.assertEqual(second.cache_status, "STALE_CONFIG_HASH")
        self.assertEqual(second.config_hash, new_hash)
        self.assertLess(second.calibrated_confidence, first.calibrated_confidence)

    def test_edition_update_propagates_to_downstream_rewrite_results(self) -> None:
        before = self.svc.execute_rewrite(
            raw_query="180205 轴承",
            tenant_id="plant-c",
            query_id="q-prop-1",
            timestamp="2026-03-15T09:00:00Z",
        )
        self.assertEqual(before.top_canonical, "6205-2RS")

        ed = self.svc.edition_gate.get_edition("ed-2026-01-base")
        assert ed is not None
        updated = self.svc.publish_edition(
            edition_id="ed-2026-01-base",
            status="active",
            effective_start=ed.window.start_iso,
            effective_end=ed.window.end_iso,
            canary_ratio=1.0,
            aliases=[{"alias_code": "180205", "target_code": "6205-2RS-C3", "brand": "GB_OLD", "weight": 0.99}],
            notes="upgrade_motor_clearance",
            expected_lock_version=ed.lock_version,
        )
        self.assertNotEqual(updated.fingerprint, ed.fingerprint)

        after = self.svc.execute_rewrite(
            raw_query="180205 轴承",
            tenant_id="plant-c",
            query_id="q-prop-2",
            timestamp="2026-03-15T09:05:00Z",
        )
        self.assertEqual(after.cache_status, "MISS")
        self.assertEqual(after.edition_fingerprint, updated.fingerprint)
        self.assertEqual(after.top_canonical, "6205-2RS-C3")

    def test_propagation_audit_events_recorded_for_publish_and_rollback(self) -> None:
        canary = self.svc.publish_edition(
            edition_id="ed-can-audit",
            status="canary",
            effective_start="2026-03-01T00:00:00Z",
            effective_end="2026-04-01T00:00:00Z",
            canary_ratio=0.5,
            aliases=[{"alias_code": "180205", "target_code": "6205-2RS-C3", "brand": "GB_OLD", "weight": 0.98}],
            expected_lock_version=0,
        )
        self.svc.rollback_edition(canary.edition_id, canary.lock_version, reason="audit_test")
        events = self.svc.list_propagation_events(limit=10)
        actions = [e.action for e in events]
        self.assertIn("publish_canary", actions)
        self.assertIn("rollback_propagate", actions)

    def test_list_receipts_returns_latest_first(self) -> None:
        self.svc.execute_rewrite("6205-2RSH", "t1", "q-a", timestamp="2026-03-15T09:00:00Z")
        self.svc.execute_rewrite("6204ZZ", "t1", "q-b", timestamp="2026-03-15T09:05:00Z")
        receipts = self.svc.list_receipts(limit=5)
        self.assertEqual(len(receipts), 2)
        self.assertEqual({r["query_id"] for r in receipts}, {"q-a", "q-b"})


if __name__ == "__main__":
    unittest.main()
