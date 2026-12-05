"""Order-independent Union-Find equivalence graph for industrial bearing aliases (TRAP-22)."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict

from .contracts import AliasRule, EquivalenceCluster, LexiconSnapshot

LEGACY_CODE_RE = re.compile(r"^(?:180\d{3}|80\d{3}|60\d{3}|305\d{4}|46\d{3}|53\d{3}|2\d{2}|3\d{2})$")
BRAND_PROPRIETARY_RE = re.compile(r"(?:DDU|LLU|2RSH|2RSR|2RS1|ZZ|2ZR|EAKE4|J2/Q|BEP|ECP|VA201)$|^HR\d")
ISO_CANONICAL_RE = re.compile(r"^(?:(?:NU|NJ|NUP)\d{3,4}|\d{4,5})(?:E|EK|AC|B)?(?:-(?:2RS|2Z|RS|Z))?(?:-C[2-5]|-HT)?$")


class DisjointSetUnion:
    """Deterministic Union-Find with path compression and lexicographical root union."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def add(self, item: str) -> None:
        if item not in self._parent:
            self._parent[item] = item

    def find(self, item: str) -> str:
        self.add(item)
        root = item
        while self._parent[root] != root:
            root = self._parent[root]
        curr = item
        while self._parent[curr] != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def union(self, a: str, b: str) -> str:
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return ra
        # Lexicographical root tie-break ensures union tree root is order-independent
        if ra < rb:
            self._parent[rb] = ra
            return ra
        self._parent[ra] = rb
        return rb

    def components(self) -> list[list[str]]:
        groups: dict[str, list[str]] = defaultdict(list)
        for node in sorted(self._parent):
            groups[self.find(node)].append(node)
        return [sorted(members) for _, members in sorted(groups.items(), key=lambda kv: kv[1][0])]


def _canonical_priority_key(
    code: str,
    inbound_target_count: dict[str, int],
    brand_by_code: dict[str, str],
) -> tuple[int, int, int, int, str]:
    """Total-order ranking key for deterministic canonical representative selection.

    Lower tuple wins:
    1. Prefer pure ISO canonical format over brand-proprietary or legacy GB codes.
    2. Penalize legacy GB codes and brand-specific suffixes.
    3. Prefer codes that appear more frequently as explicit rule targets.
    4. Prefer concise standard codes (shorter length).
    5. Strict lexicographical tie-breaker on code string.
    """
    is_legacy = 1 if LEGACY_CODE_RE.match(code) else 0
    is_proprietary = 1 if BRAND_PROPRIETARY_RE.search(code) else 0
    is_iso_clean = 0 if (ISO_CANONICAL_RE.match(code) and not is_legacy and not is_proprietary) else 1
    non_iso_brand = 0 if brand_by_code.get(code, "ISO") == "ISO" else 1
    inbound = inbound_target_count.get(code, 0)
    return (
        is_iso_clean,
        is_legacy + is_proprietary,
        -inbound,
        non_iso_brand * 10 + len(code),
        code,
    )


def build_equivalence_snapshot(
    edition_id: str,
    edition_fingerprint: str,
    rules: list[AliasRule],
) -> LexiconSnapshot:
    """Compile alias rules into order-invariant equivalence clusters and bidirectional graph."""
    normalized_rules = sorted(
        (r.normalized() for r in rules if r.alias_code.strip() and r.target_code.strip()),
        key=lambda r: (r.alias_code, r.target_code, r.brand, r.rule_type, round(r.weight, 6)),
    )

    dsu = DisjointSetUnion()
    inbound_targets: dict[str, int] = defaultdict(int)
    brand_candidates: dict[str, list[str]] = defaultdict(list)
    raw_edges: dict[str, dict[tuple[str, str, str], float]] = defaultdict(dict)
    edge_pairs_by_node: dict[str, int] = defaultdict(int)

    for rule in normalized_rules:
        src = rule.alias_code
        dst = rule.target_code
        dsu.union(src, dst)
        inbound_targets[dst] += 1
        brand_candidates[src].append(rule.brand)
        brand_candidates.setdefault(dst, []).append("ISO" if rule.rule_type != "brand_variant" else rule.brand)

        # Forward edge (alias -> target) keeps full rule weight
        fwd_key = (dst, rule.brand, rule.rule_type)
        raw_edges[src][fwd_key] = max(raw_edges[src].get(fwd_key, 0.0), rule.weight)

        # Reverse edge (target -> alias) gets slight damping for controlled cross-brand recall
        rev_weight = round(max(0.1, rule.weight * 0.90), 6)
        rev_key = (src, rule.brand, f"rev_{rule.rule_type}")
        raw_edges[dst][rev_key] = max(raw_edges[dst].get(rev_key, 0.0), rev_weight)
        edge_pairs_by_node[src] += 1

    brand_by_code: dict[str, str] = {}
    for code, brands in brand_candidates.items():
        if "ISO" in brands:
            brand_by_code[code] = "ISO"
        else:
            brand_by_code[code] = sorted(brands)[0]

    clusters: list[EquivalenceCluster] = []
    code_to_canonical: dict[str, str] = {}

    for members in dsu.components():
        canonical = min(
            members,
            key=lambda code: _canonical_priority_key(code, inbound_targets, brand_by_code),
        )
        brand_pairs = tuple((code, brand_by_code.get(code, "ISO")) for code in members)
        edge_count = sum(edge_pairs_by_node.get(code, 0) for code in members)
        cluster = EquivalenceCluster(
            canonical_code=canonical,
            members=tuple(members),
            brand_map=brand_pairs,
            edge_count=edge_count,
        )
        clusters.append(cluster)
        for member in members:
            code_to_canonical[member] = canonical

    clusters.sort(key=lambda c: c.canonical_code)

    adjacency: dict[str, tuple[tuple[str, float, str, str], ...]] = {}
    for node in sorted(raw_edges):
        neighbors = sorted(
            (
                (dst, weight, brand, rtype)
                for (dst, brand, rtype), weight in raw_edges[node].items()
            ),
            key=lambda item: (-item[1], item[0], item[2], item[3]),
        )
        adjacency[node] = tuple(neighbors)

    digest_payload = {
        "edition_id": edition_id,
        "clusters": [
            {"canonical": c.canonical_code, "members": list(c.members)}
            for c in clusters
        ],
    }
    snapshot_digest = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:20]

    return LexiconSnapshot(
        edition_id=edition_id,
        edition_fingerprint=edition_fingerprint,
        clusters=tuple(clusters),
        code_to_canonical=code_to_canonical,
        adjacency=adjacency,
        snapshot_digest=snapshot_digest,
    )
