"""Build the platform clients from settings. Which endpoints they reach (mock or real) is decided by .env alone."""
from __future__ import annotations

from adpilot.config import Settings

from .base import AdPlatform
from .meta import MetaClient
from .snapshot import SnapshotPlatform


def make_platforms(settings: Settings) -> dict[str, AdPlatform]:
    """{"meta": MetaClient}, keyed by platform name as the gate and audit records expect. Close with aclose()."""
    meta: AdPlatform = MetaClient(settings)
    if settings.platform_read_cache_s > 0:  # one shared list read instead of a read per object (rate limits)
        meta = SnapshotPlatform(meta, ttl_s=settings.platform_read_cache_s)
    return {"meta": meta}
