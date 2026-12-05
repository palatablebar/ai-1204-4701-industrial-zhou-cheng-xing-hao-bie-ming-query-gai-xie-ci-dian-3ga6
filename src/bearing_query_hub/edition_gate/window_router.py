"""Half-open effective-window validation, overlap rejection (TRAP-25), and canary bucketing."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from .contracts import (
    EditionRecord,
    EditionValidationError,
    EffectiveWindow,
    RouteDecision,
    WindowOverlapError,
)

VALID_STATUSES = frozenset({"draft", "canary", "active", "rolled_back", "archived"})
EXCLUSIVE_WINDOW_TIERS = frozenset({"active", "canary"})


def parse_utc_timestamp(raw_ts: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not raw_ts or not isinstance(raw_ts, str):
        raise EditionValidationError("Timestamp must be a non-empty ISO-8601 string")
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise EditionValidationError(f"Malformed ISO-8601 timestamp: {raw_ts}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def build_effective_window(effective_start: str, effective_end: str) -> EffectiveWindow:
    """Construct and validate a non-empty half-open [start, end) effective window."""
    start_dt = parse_utc_timestamp(effective_start)
    end_dt = parse_utc_timestamp(effective_end)
    if start_dt >= end_dt:
        raise EditionValidationError(
            f"Half-open window requires effective_start < effective_end; got [{effective_start}, {effective_end})"
        )
    return EffectiveWindow(
        start_iso=start_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        end_iso=end_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        start_dt=start_dt,
        end_dt=end_dt,
    )


def validate_edition_parameters(
    edition_id: str,
    status: str,
    effective_start: str,
    effective_end: str,
    canary_ratio: float,
) -> EffectiveWindow:
    """Validate edition identifier, lifecycle status, canary ratio, and half-open window."""
    if not edition_id or not edition_id.strip():
        raise EditionValidationError("edition_id must be non-empty")
    if status not in VALID_STATUSES:
        raise EditionValidationError(f"Unsupported edition status: {status}")
    ratio = float(canary_ratio)
    if not (0.0 <= ratio <= 1.0):
        raise EditionValidationError(f"canary_ratio must lie in [0.0, 1.0]; got {ratio}")
    if status == "active" and ratio == 0.0:
        raise EditionValidationError("active edition cannot have canary_ratio == 0.0")
    return build_effective_window(effective_start, effective_end)


def row_to_edition_record(row: dict[str, Any]) -> EditionRecord:
    """Convert a SQLite edition dictionary into a validated EditionRecord."""
    window = build_effective_window(str(row["effective_start"]), str(row["effective_end"]))
    return EditionRecord(
        edition_id=str(row["edition_id"]),
        status=str(row["status"]),
        window=window,
        canary_ratio=float(row["canary_ratio"]),
        lock_version=int(row["lock_version"]),
        fingerprint=str(row["fingerprint"]),
        notes=str(row.get("notes", "")),
        alias_count=len(row.get("aliases", [])),
    )


def assert_no_window_overlap(
    candidate_id: str,
    candidate_status: str,
    candidate_window: EffectiveWindow,
    existing_editions: list[EditionRecord],
) -> None:
    """Reject overlapping half-open windows within the same live tier (active or canary)."""
    if candidate_status not in EXCLUSIVE_WINDOW_TIERS:
        return
    for existing in existing_editions:
        if existing.edition_id == candidate_id:
            continue
        if existing.status != candidate_status:
            continue
        if candidate_window.overlaps(existing.window):
            raise WindowOverlapError(
                f"Edition {candidate_id} ({candidate_status}) window "
                f"[{candidate_window.start_iso}, {candidate_window.end_iso}) overlaps "
                f"{existing.edition_id} [{existing.window.start_iso}, {existing.window.end_iso})"
            )


def deterministic_canary_bucket(tenant_id: str, query_id: str, canary_edition_id: str) -> float:
    """Map (tenant_id, query_id, canary_edition_id) uniformly into [0.0, 1.0)."""
    seed = f"{tenant_id.strip()}|{query_id.strip()}|{canary_edition_id.strip()}".encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    raw_int = int.from_bytes(digest[:8], "big")
    return raw_int / float(1 << 64)


def select_edition_for_request(
    editions: list[EditionRecord],
    tenant_id: str,
    query_id: str,
    evaluated_at_iso: str,
    force_edition_id: str | None = None,
) -> RouteDecision:
    """Select active or canary edition honoring half-open windows and canary traffic ratio."""
    moment = parse_utc_timestamp(evaluated_at_iso)
    normalized_ts = moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    if force_edition_id:
        for ed in editions:
            if ed.edition_id == force_edition_id:
                if ed.status == "rolled_back":
                    raise EditionValidationError(f"Forced edition {force_edition_id} is rolled_back")
                return RouteDecision(
                    selected_edition=ed,
                    fallback_edition_id=None,
                    lane=f"forced_{ed.status}",
                    bucket_value=0.0,
                    evaluated_at=normalized_ts,
                    reason="explicit_edition_override",
                )
        raise KeyError(f"Forced edition {force_edition_id} not found")

    active_matches = [ed for ed in editions if ed.status == "active" and ed.window.contains(moment)]
    canary_matches = [ed for ed in editions if ed.status == "canary" and ed.window.contains(moment)]

    active_matches.sort(key=lambda e: (e.window.start_dt, e.edition_id))
    canary_matches.sort(key=lambda e: (e.window.start_dt, e.edition_id))

    baseline = active_matches[-1] if active_matches else None
    canary = canary_matches[-1] if canary_matches else None

    if canary is not None:
        bucket = deterministic_canary_bucket(tenant_id, query_id, canary.edition_id)
        if bucket < canary.canary_ratio:
            return RouteDecision(
                selected_edition=canary,
                fallback_edition_id=baseline.edition_id if baseline else None,
                lane="canary",
                bucket_value=bucket,
                evaluated_at=normalized_ts,
                reason=f"bucket_{bucket:.4f}_lt_ratio_{canary.canary_ratio:.2f}",
            )
        if baseline is not None:
            return RouteDecision(
                selected_edition=baseline,
                fallback_edition_id=None,
                lane="active_control",
                bucket_value=bucket,
                evaluated_at=normalized_ts,
                reason=f"bucket_{bucket:.4f}_gte_ratio_{canary.canary_ratio:.2f}",
            )

    if baseline is not None:
        return RouteDecision(
            selected_edition=baseline,
            fallback_edition_id=None,
            lane="active",
            bucket_value=1.0,
            evaluated_at=normalized_ts,
            reason="active_window_match",
        )

    raise EditionValidationError(f"No active or canary lexicon edition effective at {normalized_ts}")
