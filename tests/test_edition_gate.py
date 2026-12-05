"""Unit tests for M3 edition_gate (half-open windows, overlap rejection, optimistic locking)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bearing_query_hub.core.lexicon_db import LexiconDatabase, OptimisticLockError
from bearing_query_hub.edition_gate.contracts import EditionValidationError, WindowOverlapError
from bearing_query_hub.edition_gate.service import EditionGateService


class TestEditionGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = LexiconDatabase(Path(self._tmp.name) / "gate.sqlite3")
        self.gate = EditionGateService(self.db)
        self.base_aliases = [{"alias_code": "180205", "target_code": "6205-2RS", "brand": "GB_OLD", "weight": 0.96}]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_half_open_window_boundary_and_overlap_rejection_trap_25(self) -> None:
        """TRAP-25: contiguous half-open [t0, t1) & [t1, t2) are valid; overlapping windows are rejected."""
        ed1 = self.gate.publish_edition(
            edition_id="ed-h1",
            status="active",
            effective_start="2026-01-01T00:00:00Z",
            effective_end="2026-07-01T00:00:00Z",
            canary_ratio=1.0,
            aliases=self.base_aliases,
            expected_lock_version=0,
        )
        # Contiguous window starting exactly at ed1.end must succeed
        ed2 = self.gate.publish_edition(
            edition_id="ed-h2",
            status="active",
            effective_start="2026-07-01T00:00:00Z",
            effective_end="2027-01-01T00:00:00Z",
            canary_ratio=1.0,
            aliases=self.base_aliases,
            expected_lock_version=0,
        )
        self.assertEqual(ed1.edition_id, "ed-h1")
        self.assertEqual(ed2.edition_id, "ed-h2")

        # Exact boundary 2026-07-01T00:00:00Z belongs to ed-h2, NOT ed-h1 (right endpoint excluded)
        route_at_boundary = self.gate.route_query("t1", "q1", evaluated_at="2026-07-01T00:00:00Z")
        self.assertEqual(route_at_boundary.selected_edition.edition_id, "ed-h2")

        # Overlapping active edition must raise WindowOverlapError
        with self.assertRaises(WindowOverlapError):
            self.gate.publish_edition(
                edition_id="ed-overlap",
                status="active",
                effective_start="2026-06-15T00:00:00Z",
                effective_end="2026-08-01T00:00:00Z",
                canary_ratio=1.0,
                aliases=self.base_aliases,
                expected_lock_version=0,
            )

    def test_optimistic_lock_rejects_stale_version_trap_26(self) -> None:
        """TRAP-26: concurrent/stale updates using outdated lock_version are rejected."""
        created = self.gate.publish_edition(
            edition_id="ed-lock",
            status="draft",
            effective_start="2026-01-01T00:00:00Z",
            effective_end="2026-06-01T00:00:00Z",
            canary_ratio=0.2,
            aliases=self.base_aliases,
            expected_lock_version=0,
        )
        self.assertEqual(created.lock_version, 1)

        # Valid update bumps lock_version to 2
        updated = self.gate.transition_status(
            edition_id="ed-lock",
            new_status="canary",
            expected_lock_version=1,
            canary_ratio=0.5,
        )
        self.assertEqual(updated.lock_version, 2)

        # Stale edit with lock_version=1 must fail with OptimisticLockError
        with self.assertRaises(OptimisticLockError):
            self.gate.publish_edition(
                edition_id="ed-lock",
                status="canary",
                effective_start="2026-01-01T00:00:00Z",
                effective_end="2026-06-01T00:00:00Z",
                canary_ratio=0.8,
                aliases=self.base_aliases,
                expected_lock_version=1,
            )

        with self.assertRaises(OptimisticLockError):
            self.gate.transition_status("ed-lock", "rolled_back", expected_lock_version=1)

    def test_canary_ratio_deterministic_bucketing(self) -> None:
        self.gate.publish_edition(
            edition_id="ed-base",
            status="active",
            effective_start="2026-01-01T00:00:00Z",
            effective_end="2026-12-31T00:00:00Z",
            canary_ratio=1.0,
            aliases=self.base_aliases,
            expected_lock_version=0,
        )
        self.gate.publish_edition(
            edition_id="ed-canary",
            status="canary",
            effective_start="2026-03-01T00:00:00Z",
            effective_end="2026-04-01T00:00:00Z",
            canary_ratio=0.5,
            aliases=self.base_aliases,
            expected_lock_version=0,
        )
        canary_hits = 0
        for idx in range(60):
            r1 = self.gate.route_query("plant-a", f"q-{idx}", evaluated_at="2026-03-15T12:00:00Z")
            r2 = self.gate.route_query("plant-a", f"q-{idx}", evaluated_at="2026-03-15T12:00:00Z")
            self.assertEqual(r1.selected_edition.edition_id, r2.selected_edition.edition_id)
            if r1.lane == "canary":
                canary_hits += 1
        self.assertGreater(canary_hits, 10)
        self.assertLess(canary_hits, 50)

    def test_rejects_inverted_window_and_invalid_ratio(self) -> None:
        with self.assertRaises(EditionValidationError):
            self.gate.publish_edition(
                edition_id="ed-bad-win",
                status="draft",
                effective_start="2026-05-01T00:00:00Z",
                effective_end="2026-05-01T00:00:00Z",
                canary_ratio=0.5,
                aliases=[],
                expected_lock_version=0,
            )
        with self.assertRaises(EditionValidationError):
            self.gate.publish_edition(
                edition_id="ed-bad-ratio",
                status="canary",
                effective_start="2026-05-01T00:00:00Z",
                effective_end="2026-06-01T00:00:00Z",
                canary_ratio=1.5,
                aliases=[],
                expected_lock_version=0,
            )

    def test_canary_overlap_with_another_canary_rejected(self) -> None:
        self.gate.publish_edition(
            edition_id="ed-can-a",
            status="canary",
            effective_start="2026-03-01T00:00:00Z",
            effective_end="2026-04-01T00:00:00Z",
            canary_ratio=0.3,
            aliases=self.base_aliases,
            expected_lock_version=0,
        )
        with self.assertRaises(WindowOverlapError):
            self.gate.publish_edition(
                edition_id="ed-can-b",
                status="canary",
                effective_start="2026-03-15T00:00:00Z",
                effective_end="2026-04-15T00:00:00Z",
                canary_ratio=0.3,
                aliases=self.base_aliases,
                expected_lock_version=0,
            )

    def test_route_rejects_when_no_edition_effective(self) -> None:
        self.gate.publish_edition(
            edition_id="ed-only-q1",
            status="active",
            effective_start="2026-01-01T00:00:00Z",
            effective_end="2026-04-01T00:00:00Z",
            canary_ratio=1.0,
            aliases=self.base_aliases,
            expected_lock_version=0,
        )
        with self.assertRaises(EditionValidationError):
            self.gate.route_query("t1", "q-late", evaluated_at="2026-04-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
