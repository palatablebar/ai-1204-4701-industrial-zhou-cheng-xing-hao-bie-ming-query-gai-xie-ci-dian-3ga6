"""End-to-end tests covering CLI, HTTP dispatch, dirty data degradation, and anti-naive counterexamples."""

from __future__ import annotations

import contextlib
import io
import json
import math
import tempfile
import unittest
from pathlib import Path

from bearing_query_hub import cli
from bearing_query_hub.query_ledger.service import QueryLedgerService
from bearing_query_hub.server import dispatch_request


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(__file__).resolve().parents[1]
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.policy_path = self.root / "configs" / "lexicon_policy.json"
        self.seed_path = self.root / "sample_data" / "bearing_editions.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, dict]:
        buf_out = io.StringIO()
        buf_err = io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            code = cli.main(argv)
        raw = buf_out.getvalue().strip() or buf_err.getvalue().strip()
        return code, json.loads(raw)

    def test_cli_demo_pipeline_and_automated_canary_rollback(self) -> None:
        code, payload = self._run_cli(["--db", str(self.db_path), "demo"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["mode"], "demo")
        self.assertTrue(payload["rollback_decision"]["triggered"])
        self.assertEqual(payload["rollback_decision"]["new_status"], "rolled_back")
        self.assertEqual(payload["post_rollback_receipt"]["edition_id"], "ed-2026-01-base")
        self.assertTrue(payload["ledger_verification"]["ok"])

    def test_cli_degraded_dirty_queries_and_offset_preservation(self) -> None:
        code, payload = self._run_cli(["--db", str(self.db_path), "degraded"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["processed_count"], 7)
        self.assertGreaterEqual(payload["ood_rejected_count"], 3)
        self.assertGreaterEqual(payload["accepted_count"], 3)
        by_id = {item["query_id"]: item for item in payload["outcomes"]}
        self.assertEqual(by_id["dirty-01"]["decision"], "ACCEPT")
        self.assertEqual(by_id["dirty-01"]["raw_highlights"][0]["raw_excerpt"], "６２０５－２ＲＳＨ／Ｃ３")
        self.assertEqual(by_id["dirty-02"]["top_canonical"], "6205-2RS")
        self.assertEqual(by_id["dirty-04"]["decision"], "OOD_REJECT")
        self.assertEqual(by_id["dirty-07"]["decision"], "OOD_REJECT")
        self.assertTrue(payload["ledger_verification"]["ok"])

    def test_cli_publish_rewrite_and_rollback_subcommands(self) -> None:
        pub_code, pub_res = self._run_cli(
            [
                "--db",
                str(self.db_path),
                "publish",
                "--edition-id",
                "ed-cli-active",
                "--status",
                "active",
                "--start",
                "2026-01-01T00:00:00Z",
                "--end",
                "2026-12-31T00:00:00Z",
                "--canary-ratio",
                "1.0",
                "--lock-version",
                "0",
            ]
        )
        self.assertEqual(pub_code, 0)
        self.assertEqual(pub_res["edition"]["lock_version"], 1)

        rw_code, rw_res = self._run_cli(
            [
                "--db",
                str(self.db_path),
                "rewrite",
                "--query",
                "SKF 6205-2RSH",
                "--timestamp",
                "2026-03-15T10:00:00Z",
            ]
        )
        self.assertEqual(rw_code, 0)
        self.assertEqual(rw_res["receipt"]["edition_id"], "ed-cli-active")

        rb_code, rb_res = self._run_cli(
            [
                "--db",
                str(self.db_path),
                "rollback",
                "--edition-id",
                "ed-cli-active",
                "--lock-version",
                "1",
                "--reason",
                "cli_e2e_test",
            ]
        )
        self.assertEqual(rb_code, 0)
        self.assertTrue(rb_res["rollback"]["triggered"])

    def test_http_dispatch_routes_rewrite_publish_conflict_and_rollback(self) -> None:
        svc = QueryLedgerService(db_path=self.db_path, policy_path=self.policy_path)
        svc.seed_editions(self.seed_path)

        status, health = dispatch_request(svc, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        status, routes = dispatch_request(svc, "GET", "/routes")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(routes["routes"]), 8)

        status, rw = dispatch_request(
            svc,
            "POST",
            "/api/rewrite",
            body={
                "raw_query": "采购 进口NSK 6205DDU 轴承",
                "tenant_id": "http-plant",
                "query_id": "http-q1",
                "timestamp": "2026-03-15T09:00:00Z",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(rw["receipt"]["top_canonical"], "6205-2RS")

        # Overlapping active edition returns 409 WindowOverlapError
        conflict_status, conflict_body = dispatch_request(
            svc,
            "POST",
            "/api/editions/publish",
            body={
                "edition_id": "ed-http-overlap",
                "status": "active",
                "effective_start": "2026-03-01T00:00:00Z",
                "effective_end": "2026-09-01T00:00:00Z",
                "canary_ratio": 1.0,
                "expected_lock_version": 0,
                "aliases": [],
            },
        )
        self.assertEqual(conflict_status, 409)
        self.assertEqual(conflict_body["error"], "WindowOverlapError")

        # Stale optimistic lock returns 409 OptimisticLockError
        stale_status, stale_body = dispatch_request(
            svc,
            "POST",
            "/api/editions/rollback",
            body={
                "edition_id": "ed-2026-01-base",
                "expected_lock_version": 99,
            },
        )
        self.assertEqual(stale_status, 409)
        self.assertEqual(stale_body["error"], "OptimisticLockError")

        # Ledger verify passes
        v_status, v_body = dispatch_request(svc, "GET", "/api/ledger/verify")
        self.assertEqual(v_status, 200)
        self.assertTrue(v_body["ok"])

    def test_cross_module_version_propagation_from_canary_to_rollback(self) -> None:
        svc = QueryLedgerService(db_path=self.db_path, policy_path=self.policy_path)
        svc.seed_editions(self.seed_path)

        # Warm baseline cache
        base_rcpt = svc.execute_rewrite("180205", "t-prop", "q-1", timestamp="2026-03-15T09:00:00Z")
        self.assertEqual(base_rcpt.top_canonical, "6205-2RS")

        # Publish canary edition with 100% canary_ratio mapping 180205 -> 6205-2RS-C3
        canary = svc.publish_edition(
            edition_id="ed-prop-canary",
            status="canary",
            effective_start="2026-03-01T00:00:00Z",
            effective_end="2026-04-01T00:00:00Z",
            canary_ratio=1.0,
            aliases=[{"alias_code": "180205", "target_code": "6205-2RS-C3", "brand": "GB_OLD", "weight": 0.98}],
            expected_lock_version=0,
        )
        canary_rcpt = svc.execute_rewrite("180205", "t-prop", "q-2", timestamp="2026-03-15T09:05:00Z")
        self.assertEqual(canary_rcpt.edition_id, canary.edition_id)
        self.assertEqual(canary_rcpt.top_canonical, "6205-2RS-C3")

        # Roll back canary -> immediately falls back to baseline and purges canary cache
        svc.rollback_edition(canary.edition_id, canary.lock_version, reason="regression_detected")
        self.assertEqual(svc.db.count_cache_entries(canary.edition_id), 0)
        restored = svc.execute_rewrite("180205", "t-prop", "q-3", timestamp="2026-03-15T09:10:00Z")
        self.assertEqual(restored.edition_id, "ed-2026-01-base")
        self.assertEqual(restored.top_canonical, "6205-2RS")
        self.assertTrue(svc.verify_ledger().ok)

    def test_anti_naive_counterexamples_overflow_and_single_candidate_ood(self) -> None:
        svc = QueryLedgerService(db_path=self.db_path, policy_path=self.policy_path)
        svc.seed_editions(self.seed_path)

        # Counterexample 1: naive math.exp(750) overflows; stable_softmax handles extreme logits cleanly
        with self.assertRaises(OverflowError):
            math.exp(750.0)
        stable_probs = svc.scorer.softmax([350.0, 349.0, -350.0], temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in stable_probs))
        self.assertAlmostEqual(sum(stable_probs), 1.0, places=9)

        # Counterexample 2: naive single-candidate softmax assigns 1.0 confidence to non-bearing OOD query
        ood_receipt = svc.execute_rewrite(
            raw_query="XYZ-999999-UNKNOWN-Q7 神秘配件",
            tenant_id="t-ood",
            query_id="q-ood-ce",
            timestamp="2026-03-15T09:00:00Z",
        )
        self.assertEqual(ood_receipt.decision, "OOD_REJECT")
        self.assertEqual(ood_receipt.top_canonical, "")
        self.assertLess(ood_receipt.calibrated_confidence, 0.42)


if __name__ == "__main__":
    unittest.main()
