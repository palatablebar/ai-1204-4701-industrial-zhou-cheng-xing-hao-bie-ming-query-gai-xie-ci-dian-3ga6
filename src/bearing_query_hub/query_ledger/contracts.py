"""Public data contracts for the bearing rewrite execution ledger and propagation audit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RewriteReceipt:
    """Auditable execution receipt linking a bearing query to its active lexicon edition."""

    receipt_id: str
    query_id: str
    tenant_id: str
    raw_query: str
    normalized_query: str
    edition_id: str
    edition_fingerprint: str
    config_hash: str
    route_lane: str
    cache_status: str
    decision: str
    top_canonical: str
    top_rewritten: str
    calibrated_confidence: float
    ood_reason: str
    raw_highlights: tuple[dict[str, Any], ...]
    candidates: tuple[dict[str, Any], ...]
    receipt_hash: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "query_id": self.query_id,
            "tenant_id": self.tenant_id,
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "edition_id": self.edition_id,
            "edition_fingerprint": self.edition_fingerprint,
            "config_hash": self.config_hash,
            "route_lane": self.route_lane,
            "cache_status": self.cache_status,
            "decision": self.decision,
            "top_canonical": self.top_canonical,
            "top_rewritten": self.top_rewritten,
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "ood_reason": self.ood_reason,
            "raw_highlights": list(self.raw_highlights),
            "candidates": list(self.candidates),
            "receipt_hash": self.receipt_hash,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PropagationAudit:
    """Record of cross-module lexicon edition publish, transition, or rollback propagation."""

    event_id: int
    action: str
    source_edition_id: str
    target_edition_id: str
    invalidated_cache_rows: int
    reason: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "action": self.action,
            "source_edition_id": self.source_edition_id,
            "target_edition_id": self.target_edition_id,
            "invalidated_cache_rows": self.invalidated_cache_rows,
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class LedgerVerification:
    """Integrity and cross-module consistency check across receipts, editions, and cache."""

    ok: bool
    receipts_checked: int
    tampered_receipt_ids: tuple[str, ...]
    stale_cache_editions: tuple[str, ...]
    rolled_back_cache_leaks: tuple[str, ...]
    propagation_event_count: int
    active_edition_ids: tuple[str, ...]
    canary_edition_ids: tuple[str, ...]
    stale_calibration_editions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "receipts_checked": self.receipts_checked,
            "tampered_receipt_ids": list(self.tampered_receipt_ids),
            "stale_cache_editions": list(self.stale_cache_editions),
            "rolled_back_cache_leaks": list(self.rolled_back_cache_leaks),
            "propagation_event_count": self.propagation_event_count,
            "active_edition_ids": list(self.active_edition_ids),
            "canary_edition_ids": list(self.canary_edition_ids),
            "stale_calibration_editions": list(self.stale_calibration_editions),
        }
