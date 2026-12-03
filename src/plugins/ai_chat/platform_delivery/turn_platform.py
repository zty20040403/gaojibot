"""Shared turn readiness values and fixed boundary diagnostic."""
from dataclasses import dataclass, field

from ..platform_types import AccountKey


class PlatformBoundaryError(RuntimeError):
    """Fixed safe diagnostic only; external exceptions are never interpolated."""


@dataclass(frozen=True)
class TransportState:
    account: AccountKey = field(repr=False)
    credentials_ready: bool
    authenticated: bool


@dataclass(frozen=True)
class TurnReadiness:
    blocker: str | None
    delivery_condition: str = "not_checked"
