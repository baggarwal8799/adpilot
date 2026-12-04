"""Platform-neutral types shared by the Meta and Google Ads clients."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

Platform = Literal["meta", "google_ads"]
Status = Literal["ACTIVE", "PAUSED", "OTHER"]
ErrorKind = Literal["auth", "permission", "not_found", "rate_limit", "invalid", "server", "network", "unsupported", "unknown"]


@dataclass
class AdObject:
    """A Meta ad set or a Google Ads ad group, normalised.

    status: ACTIVE / PAUSED / OTHER (Google ENABLED -> ACTIVE; DELETED, ARCHIVED, REMOVED -> OTHER).
    daily_budget_minor: budget in minor units (paise), None when the object has no own budget.
    """
    platform: Platform
    id: str
    name: str
    status: Status
    campaign_id: str
    daily_budget_minor: int | None = None
    raw_status: str = ""
    effective_status: str = ""


@dataclass
class PlatformError(Exception):
    platform: Platform
    kind: ErrorKind
    message: str
    http_status: int | None = None
    code: int | str | None = None
    subcode: int | None = None
    transient: bool = False
    # True when a WRITE may or may not have been applied (timeout / connection drop after sending).
    outcome_unknown: bool = False
    trace_id: str | None = None
    details: dict = field(default_factory=dict)

    def __str__(self) -> str:  # short, safe to speak / show (never includes tokens)
        c = f" code {self.code}" if self.code is not None else ""
        return f"{self.platform} {self.kind} error{c}: {self.message}"


class AdPlatform(Protocol):
    platform: Platform

    async def list_ad_sets(self) -> list[AdObject]: ...
    async def get_ad_set(self, object_id: str) -> AdObject: ...
    async def set_status(self, object_id: str, status: Literal["ACTIVE", "PAUSED"]) -> None: ...
    async def set_daily_budget(self, object_id: str, daily_budget_minor: int) -> None: ...
    async def aclose(self) -> None: ...
