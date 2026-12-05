"""Service facade for compiling and querying order-invariant bearing alias lexicons."""

from __future__ import annotations

from typing import Any

from bearing_query_hub.core.lexicon_db import LexiconDatabase, compute_edition_fingerprint

from .contracts import AliasRule, EquivalenceCluster, LexiconSnapshot
from .equivalence_graph import build_equivalence_snapshot


class AliasLexiconService:
    """Loads lexicon editions from SQLite or raw rule lists and resolves equivalence classes."""

    def __init__(self, db: LexiconDatabase | None = None) -> None:
        self._db = db

    def compile_rules(
        self,
        edition_id: str,
        rules: list[AliasRule | dict[str, Any]],
        edition_fingerprint: str | None = None,
    ) -> LexiconSnapshot:
        """Compile raw alias rule definitions into a deterministic equivalence snapshot."""
        parsed_rules: list[AliasRule] = []
        raw_dicts: list[dict[str, Any]] = []
        for item in rules:
            if isinstance(item, AliasRule):
                norm = item.normalized()
                parsed_rules.append(norm)
                raw_dicts.append(norm.to_dict())
            else:
                norm = AliasRule(
                    alias_code=str(item["alias_code"]),
                    target_code=str(item["target_code"]),
                    brand=str(item.get("brand", "ISO")),
                    weight=float(item.get("weight", 0.95)),
                    rule_type=str(item.get("rule_type", "alias")),
                ).normalized()
                parsed_rules.append(norm)
                raw_dicts.append(norm.to_dict())

        fp = edition_fingerprint or compute_edition_fingerprint(
            edition_id=edition_id,
            status="active",
            effective_start="1970-01-01T00:00:00Z",
            effective_end="2099-01-01T00:00:00Z",
            canary_ratio=1.0,
            lock_version=1,
            aliases=raw_dicts,
        )
        return build_equivalence_snapshot(edition_id, fp, parsed_rules)

    def load_edition_snapshot(self, edition_id: str) -> LexiconSnapshot:
        """Fetch an edition from SQLite WAL storage and compile its equivalence graph."""
        if self._db is None:
            raise RuntimeError("LexiconDatabase is required to load persisted editions")
        edition = self._db.get_edition(edition_id)
        if edition is None:
            raise KeyError(f"Lexicon edition not found: {edition_id}")
        return self.compile_rules(
            edition_id=edition["edition_id"],
            rules=edition["aliases"],
            edition_fingerprint=edition["fingerprint"],
        )

    def resolve_canonical(self, snapshot: LexiconSnapshot, code: str) -> str | None:
        """Return the fixed canonical ISO representative for any member code in the cluster."""
        return snapshot.lookup_canonical(code)

    def find_cluster(self, snapshot: LexiconSnapshot, code: str) -> EquivalenceCluster | None:
        """Return the full equivalence class containing the requested bearing code."""
        canonical = snapshot.lookup_canonical(code)
        if canonical is None:
            return None
        for cluster in snapshot.clusters:
            if cluster.canonical_code == canonical:
                return cluster
        return None
