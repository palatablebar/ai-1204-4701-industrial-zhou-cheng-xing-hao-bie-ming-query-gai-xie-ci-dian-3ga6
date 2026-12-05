"""Service facade for cache invalidation interception and automated canary rollback."""

from __future__ import annotations

import time
from typing import Any

from bearing_query_hub.core.lexicon_db import LexiconDatabase
from bearing_query_hub.edition_gate.service import EditionGateService
from bearing_query_hub.intent_scorer.contracts import ScoringResult

from .cache_sentinel import (
    build_rewrite_cache_key,
    should_trigger_rollback,
    summarize_telemetry,
    validate_cache_record,
)
from .contracts import CacheLookupResult, RollbackDecision, TelemetrySnapshot


class RollbackGuardService:
    """Protects rewrite quality via version+config cache validation and canary rollback."""

    def __init__(
        self,
        db: LexiconDatabase,
        edition_gate: EditionGateService,
        guard_policy: dict[str, Any] | None = None,
    ) -> None:
        self._db = db
        self._edition_gate = edition_gate
        policy = guard_policy or {}
        self.max_ood_rate = float(policy.get("max_ood_rate", 0.35))
        self.max_error_rate = float(policy.get("max_error_rate", 0.12))
        self.min_sample_window = int(policy.get("min_sample_window", 4))
        self.cache_ttl_seconds = int(policy.get("cache_ttl_seconds", 3600))

    def lookup_cache(
        self,
        normalized_query: str,
        edition_id: str,
        edition_fingerprint: str,
        config_hash: str,
        now_epoch: int | None = None,
        calibration_fingerprint: str | None = None,
    ) -> CacheLookupResult:
        """Fetch rewrite cache entry and immediately evict it if version, config, or calibration is stale."""
        cache_key = build_rewrite_cache_key(normalized_query, edition_id)
        record = self._db.get_cache_entry(cache_key)
        verdict = validate_cache_record(
            cache_key=cache_key,
            record=record,
            expected_fingerprint=edition_fingerprint,
            expected_config_hash=config_hash,
            now_epoch=now_epoch,
            expected_calibration_fingerprint=calibration_fingerprint,
        )
        if not verdict.hit and record is not None:
            self._db.invalidate_mismatched_cache(
                edition_id=edition_id,
                active_fingerprint=edition_fingerprint,
                active_config_hash=config_hash,
                active_calibration_fingerprint=calibration_fingerprint,
            )
        return verdict

    def store_cache(
        self,
        normalized_query: str,
        edition_id: str,
        edition_fingerprint: str,
        config_hash: str,
        payload: dict[str, Any],
        now_epoch: int | None = None,
        calibration_fingerprint: str = "",
    ) -> str:
        """Persist a rewrite plan bound to exact edition fingerprint, config hash, and calibration (TRAP-61)."""
        cache_key = build_rewrite_cache_key(normalized_query, edition_id)
        now_ts = int(time.time()) if now_epoch is None else int(now_epoch)
        self._db.put_cache_entry(
            cache_key=cache_key,
            normalized_query=normalized_query,
            edition_id=edition_id,
            edition_fingerprint=edition_fingerprint,
            config_hash=config_hash,
            payload=payload,
            expires_at=now_ts + self.cache_ttl_seconds,
            calibration_fingerprint=calibration_fingerprint,
        )
        return cache_key

    def invalidate_cache_for_calibration(
        self,
        edition_id: str,
        calibration_fingerprint: str,
        reason: str = "calibration_refit",
    ) -> int:
        """Purge cached rewrites whose per-edition calibration fingerprint is stale and audit the purge."""
        invalidated = self._db.invalidate_cache_for_calibration(edition_id, calibration_fingerprint)
        if invalidated:
            self._db.record_propagation_event(
                action="calibration_refit_invalidate",
                source_edition_id=edition_id,
                target_edition_id=edition_id,
                invalidated_cache_rows=invalidated,
                reason=reason,
            )
        return invalidated

    def record_scoring_outcome(
        self,
        edition_id: str,
        query_id: str,
        scoring: ScoringResult,
        has_error: bool = False,
    ) -> None:
        """Append a live query scoring observation to SQLite telemetry for canary guardrails."""
        conf = scoring.top_candidate.calibrated_prob if scoring.top_candidate else 0.0
        self._db.record_telemetry(
            edition_id=edition_id,
            query_id=query_id,
            is_ood=scoring.is_ood,
            has_error=has_error,
            calibrated_confidence=conf,
        )

    def inspect_telemetry(self, edition_id: str, limit: int = 100) -> TelemetrySnapshot:
        events = self._db.list_telemetry(edition_id=edition_id, limit=limit)
        return summarize_telemetry(edition_id, events)

    def evaluate_canary_health(self, edition_id: str) -> RollbackDecision:
        """Check canary telemetry against guardrails and automatically roll back on breach."""
        edition = self._edition_gate.get_edition(edition_id)
        if edition is None:
            raise KeyError(f"Edition not found: {edition_id}")
        snapshot = self.inspect_telemetry(edition_id)
        if edition.status != "canary":
            return RollbackDecision(
                triggered=False,
                edition_id=edition_id,
                new_status=edition.status,
                fallback_edition_id=None,
                invalidated_cache_rows=0,
                reason=f"edition_not_canary_{edition.status}",
                telemetry=snapshot,
            )

        breached, reason = should_trigger_rollback(
            snapshot=snapshot,
            min_sample_window=self.min_sample_window,
            max_ood_rate=self.max_ood_rate,
            max_error_rate=self.max_error_rate,
        )
        if not breached:
            return RollbackDecision(
                triggered=False,
                edition_id=edition_id,
                new_status=edition.status,
                fallback_edition_id=None,
                invalidated_cache_rows=0,
                reason=reason,
                telemetry=snapshot,
            )

        return self.rollback_edition(
            edition_id=edition_id,
            expected_lock_version=edition.lock_version,
            reason=f"auto_rollback:{reason}",
            telemetry=snapshot,
        )

    def rollback_edition(
        self,
        edition_id: str,
        expected_lock_version: int,
        reason: str = "manual_rollback",
        telemetry: TelemetrySnapshot | None = None,
    ) -> RollbackDecision:
        """Roll back an edition under optimistic locking, evict its cache, and log fallback target."""
        updated = self._edition_gate.transition_status(
            edition_id=edition_id,
            new_status="rolled_back",
            expected_lock_version=expected_lock_version,
            canary_ratio=0.0,
            notes=reason,
        )
        invalidated = self._db.invalidate_cache_for_edition(edition_id)
        active_editions = self._edition_gate.list_editions(statuses=("active",))
        fallback_id = active_editions[-1].edition_id if active_editions else None
        self._db.record_propagation_event(
            action="rollback_propagate",
            source_edition_id=edition_id,
            target_edition_id=fallback_id or "none",
            invalidated_cache_rows=invalidated,
            reason=reason,
        )
        return RollbackDecision(
            triggered=True,
            edition_id=updated.edition_id,
            new_status=updated.status,
            fallback_edition_id=fallback_id,
            invalidated_cache_rows=invalidated,
            reason=reason,
            telemetry=telemetry,
        )
