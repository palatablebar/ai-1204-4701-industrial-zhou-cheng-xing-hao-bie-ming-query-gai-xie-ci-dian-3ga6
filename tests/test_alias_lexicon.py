"""Unit tests for M2 alias_lexicon (order-invariant equivalence class merging)."""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from bearing_query_hub.alias_lexicon.contracts import AliasRule
from bearing_query_hub.alias_lexicon.service import AliasLexiconService
from bearing_query_hub.core.lexicon_db import LexiconDatabase


class TestAliasLexicon(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = AliasLexiconService()
        self.base_rules = [
            AliasRule("180205", "6205-2RS", "GB_OLD", 0.96, "legacy_gb"),
            AliasRule("6205DDU", "6205-2RS", "NSK", 0.98, "brand_seal"),
            AliasRule("6205-2RSH", "6205-2RS", "SKF", 0.99, "brand_seal"),
            AliasRule("6205-2RSR", "6205DDU", "FAG", 0.95, "cross_brand"),
            AliasRule("6205LLU", "180205", "NTN", 0.94, "cross_brand"),
            AliasRule("80204", "6204-2Z", "GB_OLD", 0.96, "legacy_gb"),
            AliasRule("6204ZZ", "6204-2Z", "NSK", 0.98, "brand_seal"),
        ]

    def test_order_invariant_equivalence_merging_trap_22(self) -> None:
        """TRAP-22: canonical representative and cluster digest are invariant across shuffled rule orders."""
        baseline = self.svc.compile_rules("ed-order-test", self.base_rules)
        rng = random.Random(20261204)
        for trial in range(12):
            shuffled = list(self.base_rules)
            rng.shuffle(shuffled)
            snap = self.svc.compile_rules("ed-order-test", shuffled)
            self.assertEqual(snap.snapshot_digest, baseline.snapshot_digest, f"Mismatch on shuffle {trial}")
            self.assertEqual(snap.code_to_canonical, baseline.code_to_canonical)
            self.assertEqual(snap.edition_fingerprint, baseline.edition_fingerprint)
            self.assertEqual(snap.lookup_canonical("6205LLU"), "6205-2RS")
            self.assertEqual(snap.lookup_canonical("6205-2RSR"), "6205-2RS")

    def test_canonical_prefers_iso_standard_over_legacy_or_proprietary(self) -> None:
        rules = [
            AliasRule("6205-2RSH", "180205", "SKF", 0.95, "cross_brand"),
            AliasRule("180205", "6205-2RS", "GB_OLD", 0.96, "legacy_gb"),
            AliasRule("6205DDU", "6205-2RSH", "NSK", 0.97, "cross_brand"),
        ]
        snap = self.svc.compile_rules("ed-iso-pref", rules)
        for code in ("6205-2RSH", "180205", "6205DDU", "6205-2RS"):
            self.assertEqual(self.svc.resolve_canonical(snap, code), "6205-2RS")

    def test_transitive_cluster_membership_and_brand_map(self) -> None:
        snap = self.svc.compile_rules("ed-trans", self.base_rules)
        cluster = self.svc.find_cluster(snap, "6205LLU")
        self.assertIsNotNone(cluster)
        assert cluster is not None
        self.assertEqual(cluster.canonical_code, "6205-2RS")
        self.assertTrue(cluster.contains("180205"))
        self.assertTrue(cluster.contains("6205-2RSR"))
        self.assertEqual(len(cluster.members), 6)

    def test_bidirectional_adjacency_weights_and_sorting(self) -> None:
        snap = self.svc.compile_rules("ed-adj", self.base_rules)
        fwd_neighbors = snap.neighbors_of("6205-2RSH")
        self.assertTrue(any(dst == "6205-2RS" and abs(w - 0.99) < 1e-6 for dst, w, _, _ in fwd_neighbors))
        rev_neighbors = snap.neighbors_of("6205-2RS")
        self.assertTrue(any(dst == "6205-2RSH" and w < 0.99 for dst, w, _, _ in rev_neighbors))

    def test_case_and_whitespace_normalization_on_lookup(self) -> None:
        snap = self.svc.compile_rules("ed-case", self.base_rules)
        self.assertEqual(self.svc.resolve_canonical(snap, "  6205ddu "), "6205-2RS")
        self.assertIsNone(self.svc.resolve_canonical(snap, "UNKNOWN-999"))

    def test_load_persisted_edition_snapshot_from_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = LexiconDatabase(Path(tmp) / "lex.sqlite3")
            db.upsert_edition(
                edition_id="ed-db-1",
                status="active",
                effective_start="2026-01-01T00:00:00Z",
                effective_end="2026-12-31T00:00:00Z",
                canary_ratio=1.0,
                aliases=[r.to_dict() for r in self.base_rules],
                expected_lock_version=0,
            )
            svc = AliasLexiconService(db)
            snap = svc.load_edition_snapshot("ed-db-1")
            self.assertEqual(snap.edition_id, "ed-db-1")
            self.assertEqual(snap.lookup_canonical("80204"), "6204-2Z")


if __name__ == "__main__":
    unittest.main()
