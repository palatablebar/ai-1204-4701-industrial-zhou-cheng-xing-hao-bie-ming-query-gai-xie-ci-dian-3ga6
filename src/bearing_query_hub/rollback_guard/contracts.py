"""Public data contracts for the canary rollback guard and cache sentinel module."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CacheLookupResult:
    """Outcome of checking rewrite cache against active edition fingerprint and config hash."""

    hit: bool
    status: str
    cache_key: str
    expected_fingerprint: str
    expected_config_hash: str
    stored_fingerprint: str | None = None
    stored_config_hash: str | None = None
    expected_calibration_fingerprint: str | None = None
    stored_calibration_fingerprint: str | None = None
    payload: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hit": self.hit,
            "status": self.status,
            "cache_key": self.cache_key,
            "expected_fingerprint": self.expected_fingerprint,
            "expected_config_hash": self.expected_config_hash,
            "stored_fingerprint": self.stored_fingerprint,
            "stored_config_hash": self.stored_config_hash,
            "expected_calibration_fingerprint": self.expected_calibration_fingerprint,
            "stored_calibration_fingerprint": self.stored_calibration_fingerprint,
        }


@dataclass(frozen=True)
class TelemetrySnapshot:
    """Aggregated OOD and error telemetry metrics for a canary lexicon edition."""

    edition_id: str
    sample_count: int
    ood_count: int
    error_count: int
    ood_rate: float
    error_rate: float
    avg_confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "sample_count": self.sample_count,
            "ood_count": self.ood_count,
            "error_count": self.error_count,
            "ood_rate": round(self.ood_rate, 4),
            "error_rate": round(self.error_rate, 4),
            "avg_confidence": round(self.avg_confidence, 4),
        }


@dataclass(frozen=True)
class RollbackDecision:
    """Result of canary health check or explicit edition rollback propagation."""

    triggered: bool
    edition_id: str
    new_status: str
    fallback_edition_id: str | None
    invalidated_cache_rows: int
    reason: str
    telemetry: TelemetrySnapshot | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered,
            "edition_id": self.edition_id,
            "new_status": self.new_status,
            "fallback_edition_id": self.fallback_edition_id,
            "invalidated_cache_rows": self.invalidated_cache_rows,
            "reason": self.reason,
            "telemetry": self.telemetry.to_dict() if self.telemetry else None,
        }
