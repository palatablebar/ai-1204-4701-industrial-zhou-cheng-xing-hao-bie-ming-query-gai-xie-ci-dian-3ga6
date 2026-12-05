"""Public data contracts for the bearing alias equivalence lexicon module."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AliasRule:
    """Single directional alias-to-target rule belonging to a lexicon edition."""

    alias_code: str
    target_code: str
    brand: str = "ISO"
    weight: float = 0.95
    rule_type: str = "alias"

    def normalized(self) -> "AliasRule":
        return AliasRule(
            alias_code=self.alias_code.strip().upper(),
            target_code=self.target_code.strip().upper(),
            brand=self.brand.strip().upper() or "ISO",
            weight=max(0.05, min(1.0, float(self.weight))),
            rule_type=self.rule_type.strip().lower() or "alias",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias_code": self.alias_code,
            "target_code": self.target_code,
            "brand": self.brand,
            "weight": round(self.weight, 4),
            "rule_type": self.rule_type,
        }


@dataclass(frozen=True)
class EquivalenceCluster:
    """Order-invariant equivalence class of interchangeable bearing designations."""

    canonical_code: str
    members: tuple[str, ...]
    brand_map: tuple[tuple[str, str], ...]
    edge_count: int

    def contains(self, code: str) -> bool:
        return code.strip().upper() in self.members

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_code": self.canonical_code,
            "members": list(self.members),
            "brands": {code: brand for code, brand in self.brand_map},
            "edge_count": self.edge_count,
        }


@dataclass(frozen=True)
class LexiconSnapshot:
    """Immutable compiled snapshot of equivalence classes and rewrite edges for one edition."""

    edition_id: str
    edition_fingerprint: str
    clusters: tuple[EquivalenceCluster, ...]
    code_to_canonical: dict[str, str]
    adjacency: dict[str, tuple[tuple[str, float, str, str], ...]]
    snapshot_digest: str

    def lookup_canonical(self, code: str) -> str | None:
        return self.code_to_canonical.get(code.strip().upper())

    def neighbors_of(self, code: str) -> tuple[tuple[str, float, str, str], ...]:
        return self.adjacency.get(code.strip().upper(), ())

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_fingerprint": self.edition_fingerprint,
            "cluster_count": len(self.clusters),
            "known_code_count": len(self.code_to_canonical),
            "snapshot_digest": self.snapshot_digest,
            "clusters": [c.to_dict() for c in self.clusters],
        }
