"""Version+config hash cache sentinel (TRAP-54) and canary anomaly rollback logic."""

from __future__ import annotations

import hashlib
import time
from typing import Any

from .contracts import CacheLookupResult, TelemetrySnapshot


def build_rewrite_cache_key(normalized_query: str, edition_id: str) -> str:
    """Build deterministic primary key for rewrite cache scoped to query and edition slot."""
    raw = f"{edition_id.strip()}::{normalized_query.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def validate_cache_record(
    cache_key: str,
    record: dict[str, Any] | None,
    expected_fingerprint: str,
    expected_config_hash: str,
    now_epoch: int | None = None,
    expected_calibration_fingerprint: str | None = None,
) -> CacheLookupResult:
    """Validate cached rewrite entry against active edition fingerprint, config hash, calibration, TTL (TRAP-54/TRAP-61)."""
    if record is None:
        return CacheLookupResult(
            hit=False,
            status="MISS",
            cache_key=cache_key,
            expected_fingerprint=expected_fingerprint,
            expected_config_hash=expected_config_hash,
            expected_calibration_fingerprint=expected_calibration_fingerprint,
        )

    stored_fp = str(record.get("edition_fingerprint", ""))
    stored_cfg = str(record.get("config_hash", ""))
    stored_cal = str(record.get("calibration_fingerprint", ""))
    expires_at = int(record.get("expires_at", 0))
    now_ts = int(time.time()) if now_epoch is None else int(now_epoch)

    if stored_fp != expected_fingerprint:
        return CacheLookupResult(
            hit=False,
            status="STALE_EDITION_FINGERPRINT",
            cache_key=cache_key,
            expected_fingerprint=expected_fingerprint,
            expected_config_hash=expected_config_hash,
            stored_fingerprint=stored_fp,
            stored_config_hash=stored_cfg,
            expected_calibration_fingerprint=expected_calibration_fingerprint,
            stored_calibration_fingerprint=stored_cal,
        )

    if stored_cfg != expected_config_hash:
        return CacheLookupResult(
            hit=False,
            status="STALE_CONFIG_HASH",
            cache_key=cache_key,
            expected_fingerprint=expected_fingerprint,
            expected_config_hash=expected_config_hash,
            stored_fingerprint=stored_fp,
            stored_config_hash=stored_cfg,
            expected_calibration_fingerprint=expected_calibration_fingerprint,
            stored_calibration_fingerprint=stored_cal,
        )

    if expected_calibration_fingerprint is not None and stored_cal != expected_calibration_fingerprint:
        return CacheLookupResult(
            hit=False,
            status="STALE_CALIBRATION_FINGERPRINT",
            cache_key=cache_key,
            expected_fingerprint=expected_fingerprint,
            expected_config_hash=expected_config_hash,
            stored_fingerprint=stored_fp,
            stored_config_hash=stored_cfg,
            expected_calibration_fingerprint=expected_calibration_fingerprint,
            stored_calibration_fingerprint=stored_cal,
        )

    if now_ts >= expires_at:
        return CacheLookupResult(
            hit=False,
            status="EXPIRED",
            cache_key=cache_key,
            expected_fingerprint=expected_fingerprint,
            expected_config_hash=expected_config_hash,
            stored_fingerprint=stored_fp,
            stored_config_hash=stored_cfg,
            expected_calibration_fingerprint=expected_calibration_fingerprint,
            stored_calibration_fingerprint=stored_cal,
        )

    return CacheLookupResult(
        hit=True,
        status="HIT",
        cache_key=cache_key,
        expected_fingerprint=expected_fingerprint,
        expected_config_hash=expected_config_hash,
        stored_fingerprint=stored_fp,
        stored_config_hash=stored_cfg,
        expected_calibration_fingerprint=expected_calibration_fingerprint,
        stored_calibration_fingerprint=stored_cal,
        payload=dict(record.get("payload", {})),
    )


def summarize_telemetry(edition_id: str, events: list[dict[str, Any]]) -> TelemetrySnapshot:
    """Aggregate recent telemetry records for canary rollback threshold evaluation."""
    total = len(events)
    if total == 0:
        return TelemetrySnapshot(
            edition_id=edition_id,
            sample_count=0,
            ood_count=0,
            error_count=0,
            ood_rate=0.0,
            error_rate=0.0,
            avg_confidence=0.0,
        )
    ood_count = sum(1 for e in events if bool(e.get("is_ood")))
    error_count = sum(1 for e in events if bool(e.get("has_error")))
    avg_conf = sum(float(e.get("calibrated_confidence", 0.0)) for e in events) / total
    return TelemetrySnapshot(
        edition_id=edition_id,
        sample_count=total,
        ood_count=ood_count,
        error_count=error_count,
        ood_rate=ood_count / total,
        error_rate=error_count / total,
        avg_confidence=avg_conf,
    )


def should_trigger_rollback(
    snapshot: TelemetrySnapshot,
    min_sample_window: int,
    max_ood_rate: float,
    max_error_rate: float,
) -> tuple[bool, str]:
    """Decide whether a canary edition breached OOD or error budget thresholds."""
    if snapshot.sample_count < min_sample_window:
        return False, f"insufficient_samples_{snapshot.sample_count}_lt_{min_sample_window}"
    reasons: list[str] = []
    if snapshot.ood_rate > max_ood_rate:
        reasons.append(f"ood_rate_{snapshot.ood_rate:.2f}_gt_{max_ood_rate:.2f}")
    if snapshot.error_rate > max_error_rate:
        reasons.append(f"error_rate_{snapshot.error_rate:.2f}_gt_{max_error_rate:.2f}")
    if reasons:
        return True, ";".join(reasons)
    return False, "healthy_within_guardrails"
