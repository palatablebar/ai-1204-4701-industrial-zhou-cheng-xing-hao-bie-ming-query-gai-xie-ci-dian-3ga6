"""Public data contracts and errors for the lexicon edition gate module."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


class EditionValidationError(ValueError):
    """Raised when an edition payload violates window, status, or canary ratio invariants."""


class WindowOverlapError(EditionValidationError):
    """Raised when two editions of the same tier overlap in half-open [start, end) time."""


@dataclass(frozen=True)
class EffectiveWindow:
    """Half-open UTC effective time window [start, end)."""

    start_iso: str
    end_iso: str
    start_dt: datetime
    end_dt: datetime

    def contains(self, moment: datetime) -> bool:
        """Return True iff start_dt <= moment < end_dt (right endpoint excluded)."""
        return self.start_dt <= moment < self.end_dt

    def overlaps(self, other: "EffectiveWindow") -> bool:
        """Return True iff [start, end) intersects other [start, end) with positive measure."""
        return self.start_dt < other.end_dt and other.start_dt < self.end_dt

    def to_dict(self) -> dict[str, str]:
        return {"effective_start": self.start_iso, "effective_end": self.end_iso}


@dataclass(frozen=True)
class EditionRecord:
    """Immutable view of a persisted lexicon edition and its optimistic lock state."""

    edition_id: str
    status: str
    window: EffectiveWindow
    canary_ratio: float
    lock_version: int
    fingerprint: str
    notes: str
    alias_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "status": self.status,
            "effective_start": self.window.start_iso,
            "effective_end": self.window.end_iso,
            "canary_ratio": round(self.canary_ratio, 4),
            "lock_version": self.lock_version,
            "fingerprint": self.fingerprint,
            "notes": self.notes,
            "alias_count": self.alias_count,
        }


@dataclass(frozen=True)
class RouteDecision:
    """Deterministic traffic routing verdict selecting an active or canary lexicon edition."""

    selected_edition: EditionRecord
    fallback_edition_id: str | None
    lane: str
    bucket_value: float
    evaluated_at: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.selected_edition.edition_id,
            "edition_status": self.selected_edition.status,
            "edition_fingerprint": self.selected_edition.fingerprint,
            "lock_version": self.selected_edition.lock_version,
            "fallback_edition_id": self.fallback_edition_id,
            "lane": self.lane,
            "bucket_value": round(self.bucket_value, 6),
            "evaluated_at": self.evaluated_at,
            "reason": self.reason,
        }
