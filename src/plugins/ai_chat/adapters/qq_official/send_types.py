"""QQ attempt reservation context."""
from __future__ import annotations

from dataclasses import dataclass, field

from ...platform_delivery.lease import LeaseToken


@dataclass(frozen=True)
class OfficialAttemptContext:
    """Internal reservation data for DeliveryStore.begin_direct_attempt.

    This context is never a model tool schema; the store independently fences
    its token and checks the exact delivery namespace before creating a row.
    """
    token: LeaseToken = field(repr=False)
    expected_attempts: int
    fields: tuple[tuple[str, object], ...] = field(repr=False)
