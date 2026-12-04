"""The catalog: which campaigns and ad sets exist on each platform, with their real (or mock) ids.

`scripts/seed_platforms.py` creates the objects on Meta and Google Ads and writes the catalog to
`Settings.catalog_path`. When no seed has run (tests, offline demos), `catalog_from_scenario` builds a catalog of
the same shape from `scenario.json`, with deterministic fake numeric ids.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from adpilot.config import IST

SCENARIO_PATH = Path(__file__).resolve().parent / "scenario.json"
DEFAULT_META_AD_ACCOUNT_ID = "act_1000000000000001"
DEFAULT_GOOGLE_CUSTOMER_ID = "1234567890"

Role = Literal["culprit", "healthy", "weak_stable"]


class MetaAdSet(TypedDict):
    key: str
    id: str
    name: str
    daily_budget_minor: int
    creative: str
    prev_creative: NotRequired[str]
    role: Role


class MetaCampaign(TypedDict):
    key: str
    id: str
    name: str
    aliases: NotRequired[list[str]]  # older names a buyer may still say (resolve to `name`)
    adsets: list[MetaAdSet]


class MetaSection(TypedDict):
    ad_account_id: str
    campaigns: list[MetaCampaign]


class GoogleAdGroup(TypedDict):
    key: str
    id: str
    name: str
    role: Role


class GoogleCampaign(TypedDict):
    key: str
    id: str
    name: str
    aliases: NotRequired[list[str]]
    daily_budget_minor: int
    ad_groups: list[GoogleAdGroup]


class GoogleSection(TypedDict):
    customer_id: str
    campaigns: list[GoogleCampaign]


class Catalog(TypedDict):
    generated_at: str
    currency: str
    brand: str
    meta: MetaSection
    google_ads: GoogleSection


class CatalogError(ValueError):
    """The catalog file is missing a required field or has the wrong shape."""


def _fake_id(prefix: str, key: str, digits: int) -> str:
    """A stable numeric id for `key`: `prefix` followed by digits derived from a SHA-256 of the key."""
    n = int(hashlib.sha256(f"{prefix}:{key}".encode()).hexdigest(), 16) % 10**digits
    return f"{prefix}{n:0{digits}d}"


def catalog_from_scenario(
    scenario_path: str | Path = SCENARIO_PATH,
    *,
    meta_ad_account_id: str = DEFAULT_META_AD_ACCOUNT_ID,
    google_customer_id: str = DEFAULT_GOOGLE_CUSTOMER_ID,
) -> Catalog:
    """Build a catalog from scenario.json, with deterministic fake ids (Meta 18 digits, Google 11/12 digits).

    The ids depend only on each object's scenario key, so the same scenario always yields the same ids.
    """
    scenario = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    meta_campaigns: list[MetaCampaign] = []
    for c in scenario["meta"]["campaigns"]:
        adsets: list[MetaAdSet] = []
        for a in c["adsets"]:
            adset: MetaAdSet = {
                "key": a["key"],
                "id": _fake_id("120", a["key"], 15),
                "name": a["name"],
                "daily_budget_minor": int(round(a["daily_budget_inr"] * 100)),
                "creative": a["creative"],
                "role": a["role"],
            }
            if a.get("prev_creative"):
                adset["prev_creative"] = a["prev_creative"]
            adsets.append(adset)
        camp: MetaCampaign = {"key": c["key"], "id": _fake_id("120", c["key"], 15), "name": c["name"], "adsets": adsets}
        if c.get("aliases"):
            camp["aliases"] = list(c["aliases"])
        meta_campaigns.append(camp)

    google_campaigns: list[GoogleCampaign] = [
        {
            "key": c["key"],
            "id": _fake_id("2", c["key"], 10),
            "name": c["name"],
            **({"aliases": list(c["aliases"])} if c.get("aliases") else {}),
            "daily_budget_minor": int(round(c["daily_budget_inr"] * 100)),
            "ad_groups": [
                {"key": g["key"], "id": _fake_id("1", g["key"], 11), "name": g["name"], "role": g["role"]}
                for g in c["ad_groups"]
            ],
        }
        for c in scenario["google_ads"]["campaigns"]
    ]
    return {
        "generated_at": datetime.now(IST).isoformat(timespec="seconds"),
        "currency": scenario["currency"],
        "brand": scenario["brand"],
        "meta": {"ad_account_id": meta_ad_account_id, "campaigns": meta_campaigns},
        "google_ads": {"customer_id": google_customer_id, "campaigns": google_campaigns},
    }


def scenario_aliases(scenario_path: str | Path = SCENARIO_PATH) -> dict[tuple[str, str], list[str]]:
    """{(platform, campaign key): aliases} from scenario.json.

    A catalog written by an older seed run has no aliases; the tools fall back to these, matched by key.
    """
    try:
        scenario = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[tuple[str, str], list[str]] = {}
    for platform in ("meta", "google_ads"):
        for c in (scenario.get(platform) or {}).get("campaigns", []):
            if c.get("aliases"):
                out[(platform, c["key"])] = list(c["aliases"])
    return out


def _require(obj: dict, keys: tuple[str, ...], where: str) -> None:
    missing = [k for k in keys if k not in obj]
    if missing:
        raise CatalogError(f"catalog {where} is missing {', '.join(missing)}")


def load_catalog(path: str | Path) -> Catalog:
    """Read and validate a catalog JSON file written by the seed script.

    Raises FileNotFoundError when the file does not exist and CatalogError when a required field is missing.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    _require(data, ("currency", "brand", "meta", "google_ads"), "root")
    _require(data["meta"], ("ad_account_id", "campaigns"), "meta")
    _require(data["google_ads"], ("customer_id", "campaigns"), "google_ads")
    for c in data["meta"]["campaigns"]:
        _require(c, ("key", "id", "name", "adsets"), f"meta campaign {c.get('key', '?')}")
        for a in c["adsets"]:
            _require(a, ("key", "id", "name", "daily_budget_minor", "creative", "role"), f"meta ad set {a.get('key', '?')}")
    for c in data["google_ads"]["campaigns"]:
        _require(c, ("key", "id", "name", "daily_budget_minor", "ad_groups"), f"google campaign {c.get('key', '?')}")
        for g in c["ad_groups"]:
            _require(g, ("key", "id", "name", "role"), f"google ad group {g.get('key', '?')}")
    data.setdefault("generated_at", "")
    return data
