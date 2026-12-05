"""Build the platform clients from settings. Which endpoints they reach (mock or real) is decided by .env alone."""
from __future__ import annotations

from adpilot.config import Settings

from .base import AdPlatform
from .google_ads import GoogleAdsClient
from .meta import MetaClient
from .snapshot import SnapshotPlatform


def make_platforms(settings: Settings) -> dict[str, AdPlatform]:
    """{"meta": MetaClient, "google_ads": GoogleAdsClient (only when GOOGLE_ADS_ENABLED)}. Close each with aclose()."""
    platforms: dict[str, AdPlatform] = {"meta": MetaClient(settings)}
    if settings.google_ads_enabled:
        platforms["google_ads"] = GoogleAdsClient(settings)
    if settings.platform_read_cache_s > 0:  # one shared list read instead of a read per object (rate limits)
        platforms = {k: SnapshotPlatform(v, ttl_s=settings.platform_read_cache_s) for k, v in platforms.items()}
    return platforms
