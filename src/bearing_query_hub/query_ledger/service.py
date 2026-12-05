"""End-to-end orchestrator and audit ledger service coordinating all seven bearing hub modules."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bearing_query_hub.alias_lexicon.service import AliasLexiconService
from bearing_query_hub.core.lexicon_db import (
    LexiconDatabase,
    compute_config_hash,
    load_policy_config,
    utc_now_iso,
)
from bearing_query_hub.edition_gate.contracts import EditionRecord
from bearing_query_hub.edition_gate.service import EditionGateService
from bearing_query_hub.intent_scorer.contracts import EditionCalibration, EditionCalibrationReport
from bearing_query_hub.intent_scorer.service import IntentScorerService
from bearing_query_hub.iso_parser.service import IsoParserService
from bearing_query_hub.rollback_guard.contracts import RollbackDecision
from bearing_query_hub.rollback_guard.service import RollbackGuardService
from bearing_query_hub.spec_expander.service import SpecExpanderService

from .contracts import LedgerVerification, PropagationAudit, RewriteReceipt
from .ledger_engine import (
    build_receipt_id,
    compute_receipt_hash,
    receipt_to_db_record,
    row_to_propagation_audit,
    verify_ledger_state,
)


def _row_to_edition_calibration(row: dict[str, Any]) -> EditionCalibration:
    """Map a persisted edition_calibration SQLite row back onto the M5 immutable contract."""
    return EditionCalibration(
        edition_id=str(row["edition_id"]),
        edition_fingerprint=str(row["edition_fingerprint"]),
        temperature=float(row["temperature"]),
        ood_min_confidence=float(row["ood_min_confidence"]),
        ood_max_entropy=float(row["ood_max_entropy"]),
        ood_min_margin=float(row["ood_min_margin"]),
        calibration_fingerprint=str(row["calibration_fingerprint"]),
        fit_status=str(row["fit_status"]),
        id_sample_count=int(row["id_sample_count"]),
        ood_sample_count=int(row["ood_sample_count"]),
        nll_before=float(row["nll_before"]),
        nll_after=float(row["nll_after"]),
        ece_before=float(row["ece_before"]),
        ece_after=float(row["ece_after"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class QueryLedgerService:
    """Orchestrates parsing, routing, expansion, calibrated scoring, caching, and audit receipts."""

    def __init__(
        self,
        db_path: str | Path,
        policy: dict[str, Any] | None = None,
        policy_path: str | Path | None = None,
    ) -> None:
        self.db = LexiconDatabase(db_path)
        self.policy = policy if policy is not None else load_policy_config(policy_path)
        self.config_hash = compute_config_hash(self.policy)
        self._sequence = 0
        self._build_services()

    def _build_services(self) -> None:
        self.parser = IsoParserService(self.policy.get("parser"))
        self.lexicon = AliasLexiconService(self.db)
        self.edition_gate = EditionGateService(self.db)
        self.expander = SpecExpanderService(self.policy.get("expander"))
        self.scorer = IntentScorerService(self.policy.get("scorer"))
        self.rollback_guard = RollbackGuardService(
            db=self.db,
            edition_gate=self.edition_gate,
            guard_policy=self.policy.get("rollback_guard"),
        )

    def update_policy(self, new_policy: dict[str, Any]) -> str:
        """Apply updated runtime policy, recomputing config_hash so stale caches auto-invalidate."""
        self.policy = dict(new_policy)
        self.config_hash = compute_config_hash(self.policy)
        self._build_services()
        return self.config_hash

    def seed_editions(self, sample_json_path: str | Path) -> list[str]:
        return self.db.seed_from_json(sample_json_path)

    def publish_edition(
        self,
        edition_id: str,
        status: str,
        effective_start: str,
        effective_end: str,
        canary_ratio: float,
        aliases: list[dict[str, Any]],
        notes: str = "",
        expected_lock_version: int | None = None,
    ) -> EditionRecord:
        """Publish or update a lexicon edition and propagate invalidation to downstream cache."""
        return self.edition_gate.publish_edition(
            edition_id=edition_id,
            status=status,
            effective_start=effective_start,
            effective_end=effective_end,
            canary_ratio=canary_ratio,
            aliases=aliases,
            notes=notes,
            expected_lock_version=expected_lock_version,
        )

    def rollback_edition(
        self,
        edition_id: str,
        expected_lock_version: int,
        reason: str = "manual_rollback",
    ) -> RollbackDecision:
        """Roll back a faulty edition and propagate cache purge and baseline fallback."""
        return self.rollback_guard.rollback_edition(
            edition_id=edition_id,
            expected_lock_version=expected_lock_version,
            reason=reason,
        )

    def evaluate_canary(self, edition_id: str) -> RollbackDecision:
        """Evaluate canary telemetry guardrails and automatically roll back if breached."""
        return self.rollback_guard.evaluate_canary_health(edition_id)

    def get_edition_calibration(self, edition_id: str) -> EditionCalibration | None:
        """Return the persisted independent calibration parameters of an edition, if any."""
        row = self.db.get_edition_calibration(edition_id)
        return _row_to_edition_calibration(row) if row is not None else None

    def list_edition_calibrations(self) -> list[EditionCalibration]:
        return [_row_to_edition_calibration(row) for row in self.db.list_edition_calibrations()]

    def calibrate_edition(
        self,
        edition_id: str,
        eval_samples: list[dict[str, Any]],
    ) -> EditionCalibrationReport:
        """Refit one edition's independent calibration, persist it, and purge its stale cache (TRAP-61).

        Temperature scaling learns from in-domain samples while OOD rejection thresholds learn
        jointly from ID and out-of-domain samples. Cold-start evidence is shrunk toward the
        static policy prior. Any parameter change produces a new calibration fingerprint, which
        invalidates cached rewrites so subsequent requests recompute under the new calibration.
        """
        edition = self.edition_gate.get_edition(edition_id)
        if edition is None:
            raise KeyError(f"Edition not found: {edition_id}")
        now_iso = utc_now_iso()
        calibration, temperature_report, ood_boundary = self.scorer.fit_edition_calibration(
            edition_id=edition.edition_id,
            edition_fingerprint=edition.fingerprint,
            eval_samples=eval_samples,
            created_at=now_iso,
            updated_at=now_iso,
        )
        self.db.put_edition_calibration(calibration.to_dict())
        invalidated = self.rollback_guard.invalidate_cache_for_calibration(
            edition_id=edition.edition_id,
            calibration_fingerprint=calibration.calibration_fingerprint,
            reason=f"calibration_refit:{calibration.fit_status}",
        )
        return EditionCalibrationReport(
            calibration=calibration,
            temperature_report=temperature_report,
            ood_boundary=ood_boundary,
            invalidated_cache_rows=invalidated,
        )

    def execute_rewrite(
        self,
        raw_query: str | None,
        tenant_id: str = "default-tenant",
        query_id: str = "q-anon",
        timestamp: str | None = None,
        force_edition_id: str | None = None,
        now_epoch: int | None = None,
    ) -> RewriteReceipt:
        """Execute full 7-module rewrite pipeline and persist an auditable receipt."""
        route = self.edition_gate.route_query(
            tenant_id=tenant_id,
            query_id=query_id,
            evaluated_at=timestamp,
            force_edition_id=force_edition_id,
        )
        edition = route.selected_edition
        parsed = self.parser.parse(raw_query)
        raw_highlights = tuple(self.parser.highlight_raw_tokens(parsed))
        non_bearing_warn = "non_bearing_hardware_keyword_detected" in parsed.warnings
        edition_calibration = self.get_edition_calibration(edition.edition_id)
        calibration_fingerprint = (
            edition_calibration.calibration_fingerprint if edition_calibration is not None else ""
        )

        cache_lookup = self.rollback_guard.lookup_cache(
            normalized_query=parsed.normalized_text or "__EMPTY__",
            edition_id=edition.edition_id,
            edition_fingerprint=edition.fingerprint,
            config_hash=self.config_hash,
            now_epoch=now_epoch,
            calibration_fingerprint=calibration_fingerprint or None,
        )

        if cache_lookup.hit and cache_lookup.payload is not None:
            cached = cache_lookup.payload
            decision = str(cached["decision"])
            top_canonical = str(cached["top_canonical"])
            top_rewritten = str(cached["top_rewritten"])
            calibrated_confidence = float(cached["calibrated_confidence"])
            ood_reason = str(cached["ood_reason"])
            candidates = tuple(cached["candidates"])
            is_ood = bool(cached["is_ood"])
            self.db.record_telemetry(
                edition_id=edition.edition_id,
                query_id=query_id,
                is_ood=is_ood,
                has_error=False,
                calibrated_confidence=calibrated_confidence,
            )
        else:
            snapshot = self.lexicon.load_edition_snapshot(edition.edition_id)
            plan = self.expander.expand(parsed, snapshot, route_decision=route)
            scoring = self.scorer.score_plan(
                plan,
                non_bearing_warning=non_bearing_warn,
                calibration=edition_calibration,
            )
            self.rollback_guard.record_scoring_outcome(
                edition_id=edition.edition_id,
                query_id=query_id,
                scoring=scoring,
                has_error=False,
            )
            decision = scoring.decision
            top_cand = scoring.top_candidate
            top_canonical = top_cand.canonical_code if (top_cand and not scoring.is_ood) else ""
            top_rewritten = top_cand.rewritten_code if (top_cand and not scoring.is_ood) else ""
            calibrated_confidence = top_cand.calibrated_prob if top_cand else 0.0
            ood_reason = scoring.ood_reason
            candidates = tuple(c.to_dict() for c in scoring.candidates)

            cache_payload = {
                "decision": decision,
                "is_ood": scoring.is_ood,
                "top_canonical": top_canonical,
                "top_rewritten": top_rewritten,
                "calibrated_confidence": calibrated_confidence,
                "ood_reason": ood_reason,
                "candidates": list(candidates),
            }
            self.rollback_guard.store_cache(
                normalized_query=parsed.normalized_text or "__EMPTY__",
                edition_id=edition.edition_id,
                edition_fingerprint=edition.fingerprint,
                config_hash=self.config_hash,
                payload=cache_payload,
                now_epoch=now_epoch,
                calibration_fingerprint=calibration_fingerprint,
            )

        self._sequence += 1
        created_at = utc_now_iso()
        receipt_id = build_receipt_id(
            query_id=query_id,
            tenant_id=tenant_id,
            edition_id=edition.edition_id,
            created_at=created_at,
            sequence_salt=self._sequence,
        )
        receipt_hash = compute_receipt_hash(
            receipt_id=receipt_id,
            query_id=query_id,
            tenant_id=tenant_id,
            edition_id=edition.edition_id,
            edition_fingerprint=edition.fingerprint,
            config_hash=self.config_hash,
            cache_status=cache_lookup.status,
            decision=decision,
            top_canonical=top_canonical,
            calibrated_confidence=calibrated_confidence,
        )
        receipt = RewriteReceipt(
            receipt_id=receipt_id,
            query_id=query_id,
            tenant_id=tenant_id,
            raw_query=parsed.raw_query,
            normalized_query=parsed.normalized_text,
            edition_id=edition.edition_id,
            edition_fingerprint=edition.fingerprint,
            config_hash=self.config_hash,
            route_lane=route.lane,
            cache_status=cache_lookup.status,
            decision=decision,
            top_canonical=top_canonical,
            top_rewritten=top_rewritten,
            calibrated_confidence=calibrated_confidence,
            ood_reason=ood_reason,
            raw_highlights=raw_highlights,
            candidates=candidates,
            receipt_hash=receipt_hash,
            created_at=created_at,
        )
        self.db.write_audit_receipt(receipt_to_db_record(receipt))
        return receipt

    def list_receipts(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.db.list_audit_receipts(limit=limit)

    def list_propagation_events(self, limit: int = 50) -> list[PropagationAudit]:
        return [row_to_propagation_audit(row) for row in self.db.list_propagation_events(limit=limit)]

    def verify_ledger(self) -> LedgerVerification:
        """Verify receipt digests, cache alignment with active fingerprints, and rollback isolation."""
        receipts = self.db.list_audit_receipts(limit=500)
        editions = self.db.list_editions()
        propagation = self.db.list_propagation_events(limit=200)
        cache_by_ed: dict[str, list[dict[str, Any]]] = {}
        with self.db.readonly() as conn:
            for row in conn.execute("SELECT * FROM rewrite_cache").fetchall():
                item = dict(row)
                cache_by_ed.setdefault(str(item["edition_id"]), []).append(item)
        calibration_by_edition = {
            str(row["edition_id"]): str(row["calibration_fingerprint"])
            for row in self.db.list_edition_calibrations()
        }
        return verify_ledger_state(
            receipt_rows=receipts,
            editions=editions,
            cache_rows_by_edition=cache_by_ed,
            current_config_hash=self.config_hash,
            propagation_rows=propagation,
            calibration_by_edition=calibration_by_edition,
        )
