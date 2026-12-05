"""Lexicon edition effective-window validator, canary router, and optimistic lock gate."""

from .contracts import (
    EditionRecord,
    EditionValidationError,
    EffectiveWindow,
    RouteDecision,
    WindowOverlapError,
)
from .service import EditionGateService

__all__ = [
    "EditionGateService",
    "EditionRecord",
    "EditionValidationError",
    "EffectiveWindow",
    "RouteDecision",
    "WindowOverlapError",
]
