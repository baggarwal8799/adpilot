"""The catalog: which campaigns and ad sets exist on Meta, with their real (or mock) ids.

`scripts/seed_platforms.py` creates the objects on Meta and writes the catalog to
`Settings.catalog_path`. When no seed has run (tests, offline demos), `catalog_from_scenario` builds a catalog of
the same shape from `scenario.json`, with deterministic fake numeric ids.

`with_reporting_only` adds the scenario's reporting-only campaigns (background data that is never created on Meta)
to any catalog, seeded or not, marked `reporting_only: true`, with placeholder ids.

Ads and targeting are data only (a sandbox ad account cannot create ads without a Page), so they never enter the
catalog: `adset_extras` reads them from scenario.json by ad set key, which works for seeded catalogs too.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from adpilot.config import IST
from adpilot.data.schema import BREAKDOWN_VALUES, AdFormat, Dimension

SCENARIO_PATH = Path(__file__).resolve().parent / "scenario.json"
DEFAULT_META_AD_ACCOUNT_ID = "act_1000000000000001"
# Fake ids look like Meta's: "120" followed by 15 digits (18 in all).
FAKE_ID_PREFIX = "120"
FAKE_ID_DIGITS = 15

Role = Literal["culprit", "healthy", "weak_stable", "fatiguing", "capped"]


class CampaignEvent(TypedDict):
    """A one-off dip of a reporting-only campaign, on days as_of - from_offset .. as_of - to_offset."""

    from_offset: int
    to_offset: int
    roas_factor: NotRequired[float]  # multiplies the day's ROAS (default 1)
    spend_factor: NotRequired[float]  # multiplies the day's spend (default 1)
    note: NotRequired[str]


class MetaAdSet(TypedDict):
    """An ad set as the catalog lists it: scenario key, Meta id and name, budget, creative and story role."""

    key: str
    id: str
    name: str
    daily_budget_minor: int
    creative: str
    prev_creative: NotRequired[str]
    role: Role
    reporting_only: NotRequired[bool]


class MetaCampaign(TypedDict):
    """A campaign and its ad sets."""

    key: str
    id: str
    name: str
    aliases: NotRequired[list[str]]  # older names a buyer may still say (resolve to `name`)
    adsets: list[MetaAdSet]
    reporting_only: NotRequired[bool]  # in the performance data only; never created on the platform
    start_offset: NotRequired[int]  # first day with data, in days before as_of (default: the whole history)
    events: NotRequired[list[CampaignEvent]]


class MetaSection(TypedDict):
    """The Meta ad account and its campaigns."""

    ad_account_id: str
    campaigns: list[MetaCampaign]


class Catalog(TypedDict):
    """The whole catalog file (var/catalog.json)."""

    generated_at: str
    currency: str
    brand: str
    meta: MetaSection


class CatalogError(ValueError):
    """The catalog file is missing a required field or has the wrong shape."""


def _fake_id(prefix: str, key: str, digits: int) -> str:
    """A stable numeric id for `key`: `prefix` followed by digits derived from a SHA-256 of the key."""
    n = int(hashlib.sha256(f"{prefix}:{key}".encode()).hexdigest(), 16) % 10**digits
    return f"{prefix}{n:0{digits}d}"


def _meta_id(key: str) -> str:
    """The deterministic fake Meta id of a scenario key."""
    return _fake_id(FAKE_ID_PREFIX, key, FAKE_ID_DIGITS)


def catalog_from_scenario(
    scenario_path: str | Path = SCENARIO_PATH,
    *,
    meta_ad_account_id: str = DEFAULT_META_AD_ACCOUNT_ID,
) -> Catalog:
    """Build a catalog from scenario.json, with deterministic fake 18-digit Meta ids.

    The ids depend only on each object's scenario key, so the same scenario always yields the same ids.
    """
    scenario = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    meta_campaigns = [_meta_campaign(c) for c in scenario["meta"]["campaigns"]]
    return {
        "generated_at": datetime.now(IST).isoformat(timespec="seconds"),
        "currency": scenario["currency"],
        "brand": scenario["brand"],
        "meta": {"ad_account_id": meta_ad_account_id, "campaigns": meta_campaigns},
    }


def _meta_campaign(c: dict) -> MetaCampaign:
    """One scenario campaign as a catalog campaign, with fake ids derived from its keys."""
    adsets: list[MetaAdSet] = []
    for a in c["adsets"]:
        adset: MetaAdSet = {
            "key": a["key"],
            "id": _meta_id(a["key"]),
            "name": a["name"],
            "daily_budget_minor": round(a["daily_budget_inr"] * 100),
            "creative": a["creative"],
            "role": a["role"],
        }
        if a.get("prev_creative"):
            adset["prev_creative"] = a["prev_creative"]
        adsets.append(adset)
    camp: MetaCampaign = {"key": c["key"], "id": _meta_id(c["key"]), "name": c["name"], "adsets": adsets}
    if c.get("aliases"):
        camp["aliases"] = list(c["aliases"])
    if "start_offset" in c:  # a newer campaign: no data before this many days ago
        camp["start_offset"] = int(c["start_offset"])
    if c.get("events"):  # harmless one-off dips long ago (simulate.py)
        camp["events"] = [dict(e) for e in c["events"]]
    return camp


def _mark_reporting_only(camp: dict, spec: dict) -> dict:
    """Flag a campaign and its ad sets as data-only, copying its history window and events from the scenario."""
    camp["reporting_only"] = True
    for adset in camp["adsets"]:
        adset["reporting_only"] = True
    if "start_offset" in spec:
        camp["start_offset"] = int(spec["start_offset"])
    if spec.get("events"):
        camp["events"] = [dict(e) for e in spec["events"]]
    return camp


def with_reporting_only(catalog: Catalog, scenario_path: str | Path = SCENARIO_PATH) -> Catalog:
    """A copy of `catalog` with the scenario's reporting-only campaigns appended after its own campaigns.

    These campaigns exist only in the performance data: seed_platforms.py never creates them, so they carry
    placeholder ids (derived from their keys, like catalog_from_scenario's) and `reporting_only: true` on the
    campaign and on each ad set. A campaign whose key the catalog already has is skipped, so calling
    this twice changes nothing. A scenario without a reporting_only section returns an unchanged copy.
    """
    out = copy.deepcopy(catalog)
    try:
        scenario = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    extra = scenario.get("reporting_only") or {}
    meta = out["meta"]
    have = {c["key"] for c in meta["campaigns"]}
    for c in (extra.get("meta") or {}).get("campaigns", []):
        if c["key"] not in have:
            meta["campaigns"].append(_mark_reporting_only(dict(_meta_campaign(c)), c))  # type: ignore[arg-type]
    return out


def scenario_aliases(scenario_path: str | Path = SCENARIO_PATH) -> dict[str, list[str]]:
    """{campaign key: aliases} from scenario.json.

    A catalog written by an older seed run has no aliases; the tools fall back to these, matched by key.
    """
    try:
        scenario = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {c["key"]: list(c["aliases"]) for c in (scenario.get("meta") or {}).get("campaigns", []) if c.get("aliases")}


def _require(obj: dict, keys: tuple[str, ...], where: str) -> None:
    """Raise CatalogError naming the keys `obj` lacks."""
    missing = [k for k in keys if k not in obj]
    if missing:
        raise CatalogError(f"catalog {where} is missing {', '.join(missing)}")


def load_catalog(path: str | Path) -> Catalog:
    """Read and validate a catalog JSON file written by the seed script.

    Raises FileNotFoundError when the file does not exist and CatalogError when a required field is missing.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    _require(data, ("currency", "brand", "meta"), "root")
    _require(data["meta"], ("ad_account_id", "campaigns"), "meta")
    for c in data["meta"]["campaigns"]:
        _require(c, ("key", "id", "name", "adsets"), f"meta campaign {c.get('key', '?')}")
        for a in c["adsets"]:
            _require(a, ("key", "id", "name", "daily_budget_minor", "creative", "role"), f"meta ad set {a.get('key', '?')}")
    data.setdefault("generated_at", "")
    return data


# ---------------------------------------------------------------- ads and targeting (data only)


class AdSpec(TypedDict):
    """One ad of an ad set: its creative, live on offsets to_offset..from_offset (a missing bound is open)."""

    creative: str
    from_offset: NotRequired[int]
    to_offset: NotRequired[int]


class AdSetExtras(TypedDict):
    """What the data knows about an ad set beyond the catalog: its ads (primary first) and its targeting."""

    ads: list[AdSpec]
    targeting: dict[Dimension, list[str]]  # breakdown values outside these get no delivery


_CREATIVE_KINDS: dict[str, tuple[str, AdFormat]] = {
    "VID": ("Video", "video"), "UGC": ("UGC", "video"), "REL": ("Reel", "video"), "CRT": ("Creator video", "video"),
    "STA": ("Static", "image"), "IMG": ("Image", "image"), "CAR": ("Carousel", "carousel"),
    "DPA": ("Catalog ad", "catalog"), "COL": ("Collection", "collection"),
}


def _creative_kind(creative_id: str) -> tuple[str, str] | None:
    """(kind code, number) of an id like 'WS-VID-07', or None when it does not follow that pattern."""
    parts = str(creative_id).split("-")
    if len(parts) >= 3 and parts[-2] in _CREATIVE_KINDS:
        return parts[-2], parts[-1]
    return None


def creative_label(creative_id: str) -> str:
    """'WS-VID-07' -> 'Video 07': how a buyer says an ad (ids are never read aloud). It is also the ad's name."""
    kind = _creative_kind(creative_id)
    return f"{_CREATIVE_KINDS[kind[0]][0]} {kind[1]}" if kind else str(creative_id)


def creative_format(creative_id: str) -> AdFormat:
    """The ad format of a creative id ('WS-VID-07' -> 'video'); an id of unknown shape counts as an image."""
    kind = _creative_kind(creative_id)
    return _CREATIVE_KINDS[kind[0]][1] if kind else "image"


def ad_id_for(adset_key: str, creative: str) -> str:
    """The ad's stable id. It hangs off the ad set KEY, so scenario and seeded catalogs give the same ad ids."""
    return _meta_id(f"{adset_key}/{creative}")


def _extras(spec: dict) -> AdSetExtras:
    """An ad set's ads and validated targeting from its scenario entry."""
    ads: list[AdSpec] = [dict(a) for a in spec.get("ads") or [{"creative": spec["creative"]}]]  # type: ignore[misc]
    targeting = {dim: list(values) for dim, values in (spec.get("targeting") or {}).items()}
    for dim, values in targeting.items():
        unknown = set(values) - set(BREAKDOWN_VALUES.get(dim, ()))
        if unknown:
            raise CatalogError(f"ad set {spec['key']}: unknown {dim} targeting {sorted(unknown)}")
    return {"ads": ads, "targeting": targeting}  # type: ignore[typeddict-item]


def adset_extras(scenario_path: str | Path = SCENARIO_PATH) -> dict[str, AdSetExtras]:
    """{ad set key: its ads and targeting} for every scenario ad set, seeded or reporting-only.

    An ad set without an "ads" list gets one ad equal to its creative. The simulator treats a key missing here the
    same way, with no targeting, so a catalog object the scenario does not know still gets data.
    """
    scenario = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    sections = [scenario.get("meta") or {}, (scenario.get("reporting_only") or {}).get("meta") or {}]
    return {a["key"]: _extras(a) for section in sections for c in section.get("campaigns", []) for a in c["adsets"]}
