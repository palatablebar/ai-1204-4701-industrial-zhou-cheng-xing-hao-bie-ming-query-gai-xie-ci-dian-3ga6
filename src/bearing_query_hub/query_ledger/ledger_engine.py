"""Tamper-evident receipt hashing and cross-module ledger consistency verification."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .contracts import LedgerVerification, PropagationAudit, RewriteReceipt


def compute_receipt_hash(
    receipt_id: str,
    query_id: str,
    tenant_id: str,
    edition_id: str,
    edition_fingerprint: str,
    config_hash: str,
    cache_status: str,
    decision: str,
    top_canonical: str,
    calibrated_confidence: float,
) -> str:
    """Compute deterministic SHA-256 digest sealing key fields of an execution receipt."""
    body = {
        "receipt_id": receipt_id,
        "query_id": query_id,
        "tenant_id": tenant_id,
        "edition_id": edition_id,
        "edition_fingerprint": edition_fingerprint,
        "config_hash": config_hash,
        "cache_status": cache_status,
        "decision": decision,
        "top_canonical": top_canonical,
        "calibrated_confidence": round(float(calibrated_confidence), 6),
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def build_receipt_id(
    query_id: str,
    tenant_id: str,
    edition_id: str,
    created_at: str,
    sequence_salt: int,
) -> str:
    """Generate a compact collision-resistant receipt identifier."""
    seed = f"{tenant_id}|{query_id}|{edition_id}|{created_at}|{sequence_salt}".encode("utf-8")
    return "rcpt-" + hashlib.sha256(seed).hexdigest()[:16]


def verify_receipt_integrity(row: dict[str, Any]) -> bool:
    """Recompute receipt digest from persisted columns and verify no field tampering occurred."""
    expected = compute_receipt_hash(
        receipt_id=str(row["receipt_id"]),
        query_id=str(row["query_id"]),
        tenant_id=str(row["tenant_id"]),
        edition_id=str(row["edition_id"]),
        edition_fingerprint=str(row["edition_fingerprint"]),
        config_hash=str(row["config_hash"]),
        cache_status=str(row["cache_status"]),
        decision=str(row["decision"]),
        top_canonical=str(row["top_canonical"]),
        calibrated_confidence=float(row["calibrated_confidence"]),
    )
    return expected == str(row["receipt_hash"])


def verify_ledger_state(
    receipt_rows: list[dict[str, Any]],
    editions: list[dict[str, Any]],
    cache_rows_by_edition: dict[str, list[dict[str, Any]]],
    current_config_hash: str,
    propagation_rows: list[dict[str, Any]],
    calibration_by_edition: dict[str, str] | None = None,
) -> LedgerVerification:
    """Verify receipt tamper digests, active edition cache alignment, and rollback cleanliness."""
    tampered: list[str] = []
    for row in receipt_rows:
        if not verify_receipt_integrity(row):
            tampered.append(str(row["receipt_id"]))

    stale_cache_editions: list[str] = []
    rolled_back_leaks: list[str] = []
    stale_calibration_editions: list[str] = []
    active_ids: list[str] = []
    canary_ids: list[str] = []
    calibration_by_edition = calibration_by_edition or {}

    for ed in editions:
        ed_id = str(ed["edition_id"])
        status = str(ed["status"])
        fp = str(ed["fingerprint"])
        cached = cache_rows_by_edition.get(ed_id, [])

        if status == "active":
            active_ids.append(ed_id)
        elif status == "canary":
            canary_ids.append(ed_id)

        if status == "rolled_back" and cached:
            rolled_back_leaks.append(ed_id)
        elif cached:
            for item in cached:
                if str(item.get("edition_fingerprint")) != fp or str(item.get("config_hash")) != current_config_hash:
                    stale_cache_editions.append(ed_id)
                    break

        expected_cal_fp = calibration_by_edition.get(ed_id)
        if expected_cal_fp is not None and cached:
            if any(str(item.get("calibration_fingerprint", "")) != expected_cal_fp for item in cached):
                stale_calibration_editions.append(ed_id)

    ok = (
        not tampered
        and not stale_cache_editions
        and not rolled_back_leaks
        and not stale_calibration_editions
    )
    return LedgerVerification(
        ok=ok,
        receipts_checked=len(receipt_rows),
        tampered_receipt_ids=tuple(sorted(tampered)),
        stale_cache_editions=tuple(sorted(set(stale_cache_editions))),
        rolled_back_cache_leaks=tuple(sorted(set(rolled_back_leaks))),
        propagation_event_count=len(propagation_rows),
        active_edition_ids=tuple(sorted(active_ids)),
        canary_edition_ids=tuple(sorted(canary_ids)),
        stale_calibration_editions=tuple(sorted(set(stale_calibration_editions))),
    )


def row_to_propagation_audit(row: dict[str, Any]) -> PropagationAudit:
    return PropagationAudit(
        event_id=int(row["event_id"]),
        action=str(row["action"]),
        source_edition_id=str(row["source_edition_id"]),
        target_edition_id=str(row["target_edition_id"]),
        invalidated_cache_rows=int(row["invalidated_cache_rows"]),
        reason=str(row["reason"]),
        created_at=str(row["created_at"]),
    )


def receipt_to_db_record(receipt: RewriteReceipt) -> dict[str, Any]:
    return {
        "receipt_id": receipt.receipt_id,
        "query_id": receipt.query_id,
        "tenant_id": receipt.tenant_id,
        "raw_query": receipt.raw_query,
        "edition_id": receipt.edition_id,
        "edition_fingerprint": receipt.edition_fingerprint,
        "config_hash": receipt.config_hash,
        "cache_status": receipt.cache_status,
        "decision": receipt.decision,
        "top_canonical": receipt.top_canonical,
        "calibrated_confidence": receipt.calibrated_confidence,
        "payload": receipt.to_dict(),
        "receipt_hash": receipt.receipt_hash,
        "created_at": receipt.created_at,
    }
