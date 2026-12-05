"""Tests for TRAP-61: per-edition persisted calibration, cold-start shrinkage, and OOD-linked boundaries."""

from __future__ import annotations

import contextlib
import io
import json
import math
import tempfile
import unittest
from pathlib import Path

from bearing_query_hub.core.lexicon_db import LexiconDatabase
from bearing_query_hub.intent_scorer.calibration_scorer import (
    compute_calibration_fingerprint,
    fit_ood_boundaries,
    fit_temperature_with_prior_shrink,
)
from bearing_query_hub.intent_scorer.contracts import EditionCalibration
from bearing_query_hub.intent_scorer.service import IntentScorerService
from bearing_query_hub.query_ledger.service import QueryLedgerService
from bearing_query_hub.server import dispatch_request
from bearing_query_hub import cli

ROOT = Path(__file__).resolve().parents[1]

PRIOR_TEMP = 1.65
PRIOR_CONF = 0.42
PRIOR_ENTROPY = 1.55
PRIOR_MARGIN = 0.08

ID_SAMPLE = {"raw_logits": [7.0, 1.1, 0.2], "true_index": 0, "is_ood": False}
OOD_SAMPLE = {"raw_logits": [0.6, 0.5, 0.45], "true_index": -1, "is_ood": True}


def _id_samples(count: int) -> list[dict[str, object]]:
    pool = [
        {"raw_logits": [7.2, 1.1, 0.2], "true_index": 0, "is_ood": False},
        {"raw_logits": [6.8, 1.4, 0.3], "true_index": 0, "is_ood": False},
        {"raw_logits": [6.1, 1.6, 0.5], "true_index": 0, "is_ood": False},
        {"raw_logits": [5.8, 2.2, 0.6], "true_index": 1, "is_ood": False},
        {"raw_logits": [5.5, 1.9, 0.8], "true_index": 0, "is_ood": False},
        {"raw_logits": [5.2, 2.1, 0.7], "true_index": 1, "is_ood": False},
        {"raw_logits": [6.4, 1.2, 0.4], "true_index": 0, "is_ood": False},
        {"raw_logits": [5.9, 2.0, 0.9], "true_index": 1, "is_ood": False},
    ]
    return [dict(pool[i % len(pool)]) for i in range(count)]


def _ood_samples(count: int) -> list[dict[str, object]]:
    pool = [
        {"raw_logits": [0.6, 0.5, 0.45], "true_index": -1, "is_ood": True},
        {"raw_logits": [0.2, 0.15, 0.1], "true_index": -1, "is_ood": True},
        {"raw_logits": [0.9, 0.7, 0.5], "true_index": -1, "is_ood": True},
        {"raw_logits": [1.1, 0.8, 0.6], "true_index": -1, "is_ood": True},
    ]
    return [dict(pool[i % len(pool)]) for i in range(count)]


class TestCalibrationFitPrimitives(unittest.TestCase):
    def setUp(self) -> None:
        self.scorer = IntentScorerService(
            {
                "temperature": PRIOR_TEMP,
                "ood_min_confidence": PRIOR_CONF,
                "ood_max_entropy": PRIOR_ENTROPY,
                "ood_min_margin": PRIOR_MARGIN,
                "calibration": {"min_id_samples": 6, "min_ood_samples": 3, "shrink_strength": 8.0},
            }
        )

    def test_ood_samples_are_not_skipped_when_fitting_boundaries(self) -> None:
        """OOD eval samples actively shape the rejection frontier instead of being filtered out."""
        boundary = fit_ood_boundaries(
            samples=_id_samples(6) + _ood_samples(4),
            temperature=PRIOR_TEMP,
            prior_min_confidence=PRIOR_CONF,
            prior_max_entropy=PRIOR_ENTROPY,
            prior_min_margin=PRIOR_MARGIN,
        )
        self.assertEqual(boundary.out_of_domain_samples, 4)
        self.assertEqual(boundary.in_domain_samples, 6)
        self.assertEqual(boundary.fit_status, "fitted")
        # Separable ID/OOD features move the confidence boundary away from the static prior.
        self.assertNotAlmostEqual(boundary.min_confidence, PRIOR_CONF, places=4)
        self.assertGreater(boundary.min_confidence, 0.1)

    def test_zero_ood_evidence_returns_prior_boundary_verbatim(self) -> None:
        boundary = fit_ood_boundaries(
            samples=_id_samples(6),
            temperature=PRIOR_TEMP,
            prior_min_confidence=PRIOR_CONF,
            prior_max_entropy=PRIOR_ENTROPY,
            prior_min_margin=PRIOR_MARGIN,
        )
        self.assertEqual(boundary.fit_status, "prior_only")
        self.assertEqual(boundary.min_confidence, PRIOR_CONF)
        self.assertEqual(boundary.max_entropy, PRIOR_ENTROPY)
        self.assertEqual(boundary.min_margin, PRIOR_MARGIN)
        self.assertEqual(boundary.out_of_domain_samples, 0)

    def test_scarce_ood_evidence_shrinks_boundary_toward_prior(self) -> None:
        fitted_boundary = fit_ood_boundaries(
            samples=_id_samples(6) + _ood_samples(4),
            temperature=PRIOR_TEMP,
            prior_min_confidence=PRIOR_CONF,
            prior_max_entropy=PRIOR_ENTROPY,
            prior_min_margin=PRIOR_MARGIN,
            min_ood_samples=3,
        )
        cold_boundary = fit_ood_boundaries(
            samples=_id_samples(3) + _ood_samples(1),
            temperature=PRIOR_TEMP,
            prior_min_confidence=PRIOR_CONF,
            prior_max_entropy=PRIOR_ENTROPY,
            prior_min_margin=PRIOR_MARGIN,
            min_ood_samples=3,
            shrink_strength=8.0,
        )
        self.assertEqual(cold_boundary.fit_status, "shrunk_to_prior")
        # Shrunk threshold must lie strictly between prior and the data-only fitted threshold.
        lo, hi = sorted((PRIOR_CONF, fitted_boundary.min_confidence))
        self.assertGreaterEqual(cold_boundary.min_confidence, lo - 1e-9)
        self.assertLessEqual(cold_boundary.min_confidence, hi + 1e-9)
        self.assertNotAlmostEqual(cold_boundary.min_confidence, fitted_boundary.min_confidence, places=6)

    def test_temperature_shrink_pulls_cold_start_fit_toward_prior(self) -> None:
        report, status = fit_temperature_with_prior_shrink(
            samples=_id_samples(2),
            prior_temperature=PRIOR_TEMP,
            min_id_samples=6,
            shrink_strength=8.0,
        )
        self.assertEqual(status, "shrunk_to_prior")
        self.assertGreater(report.sample_count, 0)
        # Convex shrinkage guarantees the result stays between the prior and the raw fit.
        raw_report = self.scorer.calibrate_temperature(_id_samples(2))
        lo, hi = sorted((PRIOR_TEMP, raw_report.fitted_temperature))
        self.assertGreaterEqual(report.fitted_temperature, lo - 1e-9)
        self.assertLessEqual(report.fitted_temperature, hi + 1e-9)

    def test_no_id_samples_falls_back_to_prior_temperature(self) -> None:
        report, status = fit_temperature_with_prior_shrink(
            samples=_ood_samples(3),
            prior_temperature=PRIOR_TEMP,
        )
        self.assertEqual(status, "prior_only")
        self.assertEqual(report.fitted_temperature, PRIOR_TEMP)
        self.assertEqual(report.sample_count, 0)

    def test_calibration_fingerprint_changes_with_parameters_and_is_deterministic(self) -> None:
        fp_a = compute_calibration_fingerprint("ed-x", "fp-x", 1.65, 0.42, 1.55, 0.08)
        fp_b = compute_calibration_fingerprint("ed-x", "fp-x", 2.10, 0.42, 1.55, 0.08)
        fp_a_again = compute_calibration_fingerprint("ed-x", "fp-x", 1.65, 0.42, 1.55, 0.08)
        fp_other_edition = compute_calibration_fingerprint("ed-y", "fp-x", 1.65, 0.42, 1.55, 0.08)
        self.assertEqual(fp_a, fp_a_again)
        self.assertNotEqual(fp_a, fp_b)
        self.assertNotEqual(fp_a, fp_other_edition)
        self.assertEqual(len(fp_a), 24)


class TestPerEditionCalibrationService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "edition_cal.sqlite3"
        self.policy_path = ROOT / "configs" / "lexicon_policy.json"
        self.seed_path = ROOT / "sample_data" / "bearing_editions.json"
        self.base_eval_path = ROOT / "sample_data" / "calibration_eval_base_edition.json"
        self.cold_eval_path = ROOT / "sample_data" / "calibration_eval_next_edition_coldstart.json"
        self.svc = QueryLedgerService(db_path=self.db_path, policy_path=self.policy_path)
        self.svc.seed_editions(self.seed_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _samples(self, path: Path) -> list[dict[str, object]]:
        return list(json.loads(path.read_text(encoding="utf-8"))["samples"])

    def test_each_edition_persists_independent_calibration_parameters(self) -> None:
        base_report = self.svc.calibrate_edition(
            "ed-2026-01-base", self._samples(self.base_eval_path)
        )
        cold_report = self.svc.calibrate_edition(
            "ed-2026-07-next", self._samples(self.cold_eval_path)
        )
        base_cal = base_report.calibration
        next_cal = cold_report.calibration

        self.assertEqual(base_cal.edition_id, "ed-2026-01-base")
        self.assertEqual(next_cal.edition_id, "ed-2026-07-next")
        self.assertEqual(base_cal.fit_status, "fitted")
        self.assertIn(next_cal.fit_status, ("shrunk_to_prior", "prior_only"))
        self.assertNotEqual(
            base_cal.calibration_fingerprint, next_cal.calibration_fingerprint
        )
        # Independent parameters: the two editions must not share a single global temperature.
        self.assertNotAlmostEqual(base_cal.temperature, next_cal.temperature, places=6)
        self.assertEqual(base_cal.ood_sample_count, 4)
        self.assertEqual(next_cal.ood_sample_count, 1)

        stored = {row["edition_id"]: row for row in self.svc.db.list_edition_calibrations()}
        self.assertEqual(
            float(stored["ed-2026-01-base"]["temperature"]), base_cal.temperature
        )
        self.assertEqual(
            stored["ed-2026-07-next"]["calibration_fingerprint"],
            next_cal.calibration_fingerprint,
        )

    def test_calibration_survives_service_restart_and_drives_consistent_scoring(self) -> None:
        report = self.svc.calibrate_edition(
            "ed-2026-01-base", self._samples(self.base_eval_path)
        )
        expected_temp = report.calibration.temperature
        expected_fp = report.calibration.calibration_fingerprint

        # Simulate process restart / breakpoint recompute: brand new service over the same DB file.
        restarted = QueryLedgerService(db_path=self.db_path, policy_path=self.policy_path)
        reloaded = restarted.get_edition_calibration("ed-2026-01-base")
        assert reloaded is not None
        self.assertEqual(reloaded.temperature, expected_temp)
        self.assertEqual(reloaded.calibration_fingerprint, expected_fp)
        self.assertEqual(reloaded.ood_min_confidence, report.calibration.ood_min_confidence)

        first = self.svc.execute_rewrite(
            raw_query="采购 SKF 6205-2RSH 深沟球轴承",
            tenant_id="plant-a",
            query_id="q-before-restart",
            timestamp="2026-03-15T09:00:00Z",
        )
        second = restarted.execute_rewrite(
            raw_query="采购 SKF 6205-2RSH 深沟球轴承",
            tenant_id="plant-a",
            query_id="q-after-restart",
            timestamp="2026-03-15T09:05:00Z",
        )
        self.assertEqual(second.cache_status, "HIT")
        self.assertEqual(first.calibrated_confidence, second.calibrated_confidence)
        self.assertEqual(first.ood_reason, second.ood_reason)
        self.assertTrue(restarted.verify_ledger().ok)

    def test_refit_invalidates_rewrite_cache_and_ledger_catches_stale_rows(self) -> None:
        report = self.svc.calibrate_edition(
            "ed-2026-01-base", self._samples(self.base_eval_path)
        )
        receipt = self.svc.execute_rewrite(
            raw_query="老型号 180205 替代件",
            tenant_id="plant-b",
            query_id="q-cache-1",
            timestamp="2026-03-15T09:00:00Z",
            now_epoch=7000,
        )
        self.assertEqual(receipt.decision, "ACCEPT")
        self.assertGreater(self.svc.db.count_cache_entries("ed-2026-01-base"), 0)

        # Tamper one cache row to simulate a stale calibration fingerprint surviving a refit.
        with self.svc.db.transaction() as conn:
            conn.execute(
                "UPDATE rewrite_cache SET calibration_fingerprint = ? WHERE edition_id = ?",
                ("stale-cal-fp", "ed-2026-01-base"),
            )
        verification = self.svc.verify_ledger()
        self.assertFalse(verification.ok)
        self.assertIn("ed-2026-01-base", verification.stale_calibration_editions)

        # A genuine refit purges every row bound to the previous calibration and re-verifies clean.
        refit = self.svc.calibrate_edition(
            "ed-2026-01-base", self._samples(self.base_eval_path)
        )
        self.assertEqual(
            refit.calibration.calibration_fingerprint,
            report.calibration.calibration_fingerprint,
        )
        self.assertEqual(self.svc.db.count_cache_entries("ed-2026-01-base"), 0)
        self.assertGreaterEqual(refit.invalidated_cache_rows, 1)
        events = self.svc.db.list_propagation_events(limit=20)
        self.assertTrue(any(e["action"] == "calibration_refit_invalidate" for e in events))
        self.assertTrue(self.svc.verify_ledger().ok)

        # The next request recomputes under the new calibration and is re-cached with its fingerprint.
        recomputed = self.svc.execute_rewrite(
            raw_query="老型号 180205 替代件",
            tenant_id="plant-b",
            query_id="q-cache-2",
            timestamp="2026-03-15T09:10:00Z",
            now_epoch=7100,
        )
        self.assertEqual(recomputed.cache_status, "MISS")
        with self.svc.db.readonly() as conn:
            row = conn.execute(
                "SELECT calibration_fingerprint FROM rewrite_cache WHERE edition_id = ?",
                ("ed-2026-01-base",),
            ).fetchone()
        self.assertEqual(row["calibration_fingerprint"], refit.calibration.calibration_fingerprint)

    def test_calibration_change_is_detected_as_stale_calibration_on_lookup(self) -> None:
        first_report = self.svc.calibrate_edition(
            "ed-2026-01-base", self._samples(self.base_eval_path)
        )
        edition = self.svc.edition_gate.get_edition("ed-2026-01-base")
        assert edition is not None
        parsed = self.svc.parser.parse("NSK 6204ZZ 轴承")
        normalized = parsed.normalized_text or "__EMPTY__"

        # New evidence shifts the fitted temperature -> new calibration fingerprint.
        shifted_samples = self._samples(self.base_eval_path)
        for sample in shifted_samples:
            if not sample.get("is_ood"):
                sample["raw_logits"] = [v * 0.55 for v in sample["raw_logits"]]  # type: ignore[arg-type]
        second_report = self.svc.calibrate_edition("ed-2026-01-base", shifted_samples)
        self.assertNotEqual(
            first_report.calibration.calibration_fingerprint,
            second_report.calibration.calibration_fingerprint,
        )

        # Simulate a leftover cache row still bound to the previous calibration fingerprint.
        self.svc.rollback_guard.store_cache(
            normalized_query=normalized,
            edition_id=edition.edition_id,
            edition_fingerprint=edition.fingerprint,
            config_hash=self.svc.config_hash,
            payload={"decision": "ACCEPT", "top_canonical": "6204-2Z"},
            now_epoch=8000,
            calibration_fingerprint=first_report.calibration.calibration_fingerprint,
        )

        lookup = self.svc.rollback_guard.lookup_cache(
            normalized_query=normalized,
            edition_id=edition.edition_id,
            edition_fingerprint=edition.fingerprint,
            config_hash=self.svc.config_hash,
            now_epoch=8050,
            calibration_fingerprint=second_report.calibration.calibration_fingerprint,
        )
        self.assertFalse(lookup.hit)
        self.assertEqual(lookup.status, "STALE_CALIBRATION_FINGERPRINT")
        self.assertEqual(self.svc.db.count_cache_entries(edition.edition_id), 0)

    def test_ood_boundary_moves_with_new_edition_and_rejects_previously_accepted_input(self) -> None:
        loose_calibration = EditionCalibration(
            edition_id="ed-loose",
            edition_fingerprint="fp-loose",
            temperature=PRIOR_TEMP,
            ood_min_confidence=0.05,
            ood_max_entropy=2.5,
            ood_min_margin=0.0,
            calibration_fingerprint="fp-cal-loose",
            fit_status="fitted",
            id_sample_count=8,
            ood_sample_count=4,
            nll_before=1.0,
            nll_after=0.8,
            ece_before=0.2,
            ece_after=0.1,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        tight_calibration = EditionCalibration(
            edition_id="ed-tight",
            edition_fingerprint="fp-tight",
            temperature=PRIOR_TEMP,
            ood_min_confidence=0.95,
            ood_max_entropy=0.2,
            ood_min_margin=0.9,
            calibration_fingerprint="fp-cal-tight",
            fit_status="fitted",
            id_sample_count=8,
            ood_sample_count=4,
            nll_before=1.0,
            nll_after=0.8,
            ece_before=0.2,
            ece_after=0.1,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
        from bearing_query_hub.spec_expander.contracts import ExpansionPlan, RewriteCandidate

        plan = ExpansionPlan(
            edition_id="ed-x",
            edition_fingerprint="fp-x",
            source_code="6205-2RSH",
            candidates=(
                RewriteCandidate(
                    source_token="6205-2RSH",
                    rewritten_code="6205-2RS",
                    canonical_code="6205-2RS",
                    path=(),
                    hop_count=1,
                    raw_log_score=0.5,
                    length_normalized_score=0.5,
                    matched_lexicon=True,
                    structural_match=True,
                ),
                RewriteCandidate(
                    source_token="6205-2RSH",
                    rewritten_code="6205-2RSH",
                    canonical_code="6205-2RS",
                    path=(),
                    hop_count=0,
                    raw_log_score=0.3,
                    length_normalized_score=0.3,
                    matched_lexicon=True,
                    structural_match=True,
                ),
            ),
            cycles_blocked=0,
            duplicates_pruned=0,
            beam_width=6,
            max_depth=4,
        )
        scorer = self.svc.scorer
        loose_result = scorer.score_plan(plan, calibration=loose_calibration)
        tight_result = scorer.score_plan(plan, calibration=tight_calibration)
        self.assertFalse(loose_result.is_ood)
        self.assertTrue(tight_result.is_ood)

    def test_http_calibrate_endpoint_persists_and_cache_inspect_reports_calibration(self) -> None:
        samples = self._samples(self.base_eval_path)
        status, body = dispatch_request(
            self.svc,
            "POST",
            "/api/editions/calibrate",
            body={"edition_id": "ed-2026-01-base", "samples": samples},
        )
        self.assertEqual(status, 200)
        report = body["calibration_report"]
        self.assertEqual(report["calibration"]["edition_id"], "ed-2026-01-base")
        self.assertIn("calibration_fingerprint", report["calibration"])

        status, listing = dispatch_request(self.svc, "GET", "/api/editions/calibration")
        self.assertEqual(status, 200)
        self.assertEqual(listing["count"], 1)

        status, missing = dispatch_request(
            self.svc,
            "POST",
            "/api/editions/calibrate",
            body={"edition_id": "ed-does-not-exist", "samples": samples},
        )
        self.assertEqual(status, 400)

        inspect_status, inspect_body = dispatch_request(
            self.svc,
            "POST",
            "/api/cache/inspect",
            body={"edition_id": "ed-2026-01-base", "raw_query": "180205"},
        )
        self.assertEqual(inspect_status, 200)
        self.assertEqual(
            inspect_body["cache_lookup"]["expected_calibration_fingerprint"],
            report["calibration"]["calibration_fingerprint"],
        )

    def test_cli_calibrate_subcommand_persists_per_edition_parameters(self) -> None:
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            code = cli.main(
                [
                    "--db",
                    str(self.db_path),
                    "calibrate",
                    "--edition-id",
                    "ed-2026-01-base",
                    "--eval-file",
                    str(self.base_eval_path),
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(buf_out.getvalue().strip())
        self.assertEqual(payload["action"], "calibrate")
        self.assertEqual(
            payload["calibration_report"]["calibration"]["edition_id"], "ed-2026-01-base"
        )
        # A second process invocation sees the persisted calibration (restart consistency).
        restarted = QueryLedgerService(db_path=self.db_path, policy_path=self.policy_path)
        self.assertIsNotNone(restarted.get_edition_calibration("ed-2026-01-base"))

    def test_uncalibrated_edition_keeps_legacy_policy_prior_behavior(self) -> None:
        # Edition with no persisted calibration must still score exactly as before (backward compat).
        receipt = self.svc.execute_rewrite(
            raw_query="采购 SKF 6205-2RSH 深沟球轴承",
            tenant_id="plant-legacy",
            query_id="q-legacy",
            timestamp="2026-03-15T09:00:00Z",
        )
        self.assertEqual(receipt.decision, "ACCEPT")
        self.assertIsNone(self.svc.get_edition_calibration("ed-2026-01-base"))
        with self.svc.db.readonly() as conn:
            row = conn.execute(
                "SELECT calibration_fingerprint FROM rewrite_cache LIMIT 1"
            ).fetchone()
        self.assertEqual(row["calibration_fingerprint"], "")
        self.assertTrue(self.svc.verify_ledger().ok)

    def test_legacy_database_migrates_cache_table_without_losing_rows(self) -> None:
        legacy_path = Path(self._tmp.name) / "legacy.sqlite3"
        import sqlite3

        conn = sqlite3.connect(str(legacy_path))
        conn.executescript(
            """
            CREATE TABLE rewrite_cache (
                cache_key TEXT PRIMARY KEY,
                normalized_query TEXT NOT NULL,
                edition_id TEXT NOT NULL,
                edition_fingerprint TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            INSERT INTO rewrite_cache VALUES (
                'k1', '180205', 'ed-legacy', 'fp1', 'cfg1', '{}', '2026-01-01T00:00:00Z', 9999999999
            );
            """
        )
        conn.commit()
        conn.close()

        migrated_db = LexiconDatabase(legacy_path)
        with migrated_db.readonly() as ro:
            cols = {r["name"] for r in ro.execute("PRAGMA table_info(rewrite_cache)").fetchall()}
            row = ro.execute("SELECT * FROM rewrite_cache WHERE cache_key = 'k1'").fetchone()
        self.assertIn("calibration_fingerprint", cols)
        self.assertEqual(row["calibration_fingerprint"], "")
        self.assertEqual(row["edition_id"], "ed-legacy")


if __name__ == "__main__":
    unittest.main()
