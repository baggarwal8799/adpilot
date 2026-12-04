"""Deterministic daily performance data for the demo brand, built around one fixed story (PLAN.md section 3).

Every ad set / ad group has a base ROAS and CTR (PROFILES). Each day's numbers are that base times a weekly
pattern and a small bounded noise term, so the healthy objects stay within a few percent of their own average.
The story is layered on top, relative to `as_of` (offset d = as_of - date, in days; d = 1 is yesterday):

* culprit ad sets ran `prev_creative` at ROAS ~3.1 up to d = 3, switched to `creative` (WS-VID-07) on d = 2
  (ROAS ~1.6) and collapsed on d = 1 (ROAS ~0.70), while still spending their full budget;
* weak_stable objects sit ~25% below their campaign every single day, with no change yesterday (a distractor);
* campaigns whose name mentions Wedding (or Diwali) deliver more each day as the sale nears (seasonal ramp, 80% -> 100% of
  budget over the window); the other campaigns deliver a flat ~92% of budget.

Funnel numbers are built backwards from revenue so they stay mutually consistent: purchases = revenue / AOV,
clicks = purchases / CVR, impressions = clicks / CTR. The random stream for each (object, date) is seeded from
(seed, platform, object id, date), so the output depends only on the catalog ids, `as_of` and `seed`.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, timedelta

from adpilot.data.catalog import Catalog, Role
from adpilot.data.schema import PerfRow

# Budget delivery.
MAX_BUDGET_MULTIPLE = 1.25  # spend never exceeds this multiple of the daily budget
FESTIVE_KEYWORDS = ("wedding", "year-end", "diwali")  # "diwali": catalogs seeded before the rename keep the same numbers
FESTIVE_UTIL_START, FESTIVE_UTIL_END = 0.80, 1.00
ALWAYS_ON_UTIL = 0.92
META_SPEND_NOISE = 0.02  # +-2% day-to-day delivery noise on Meta
GOOGLE_SPEND_NOISE = 0.03  # +-3% on a Google campaign's spend
GOOGLE_SHARE_NOISE = 0.05  # +-5% on each ad group's share of its campaign's spend

# ROAS shape: base x weekday factor (0.98-1.02) x noise (+-1.5%) => every day within [-3.5%, +3.5%] of base.
WEEKDAY_ROAS = (0.985, 0.98, 0.99, 1.0, 1.005, 1.02, 1.015)  # Mon..Sun: weekends convert a little better
WEEKDAY_SEARCH = (1.03, 1.02, 1.0, 0.99, 0.98, 0.96, 0.97)  # Mon..Sun: search volume dips at the weekend
ROAS_NOISE = 0.015

# The culprit story, by offset from as_of.
SWITCH_OFFSET = 2  # the day the new creative went live
SWITCH_DAY_ROAS = 1.60
POST_SWITCH_ROAS = 0.70
NEW_CREATIVE_CTR = 0.010

# Funnel.
AOV_BASE, AOV_NOISE = 1350.0, 0.03
AOV_MIN, AOV_MAX = 1100.0, 1600.0
CVR_PER_ROAS = 0.008  # conversion rate rises with ROAS: ROAS 3.2 -> 2.6% of clicks
CVR_NOISE = 0.05
CVR_MIN, CVR_MAX = 0.011, 0.038
CTR_NOISE = 0.08


@dataclass(frozen=True)
class Profile:
    """Base behaviour of one ad set / ad group. For culprits, `roas` and `ctr` are before the creative switch."""

    roas: float
    ctr: float
    share: float = 1.0  # Google ad groups: relative share of the campaign's daily spend


PROFILES: dict[str, Profile] = {
    # Meta, Wedding Season Sale (keys keep the ds_ prefix: they seed the scenario ids). Culprit bases stay <= 3.18 so that +3.5% noise never crosses ROAS 3.3.
    "ds_w": Profile(3.18, 0.013),
    "ds_m": Profile(3.10, 0.013),
    "ds_lal": Profile(3.14, 0.012),
    "ds_rt": Profile(3.75, 0.018),
    "ds_broad": Profile(3.00, 0.011),
    "ds_gift": Profile(3.30, 0.012),
    # Meta, Always-on Prospecting. ao_adv is weak_stable: 1.85 is ~75% of the campaign's blended ROAS (~2.48).
    "ao_ayur": Profile(3.00, 0.012),
    "ao_yoga": Profile(2.80, 0.011),
    "ao_adv": Profile(1.85, 0.010),
    # Google Ads, Search - Brand.
    "g_brand_exact": Profile(6.50, 0.021, share=0.65),
    "g_brand_phrase": Profile(5.00, 0.019, share=0.35),
    # Google Ads, Search - Wedding Gifting. g_gift_ayur is weak_stable: 2.2 is ~75% of the blended ~2.92.
    "g_gift_hamper": Profile(3.40, 0.020, share=0.60),
    "g_gift_ayur": Profile(2.20, 0.018, share=0.40),
}

# Used for objects a seeded catalog may add that the scenario does not know.
ROLE_DEFAULTS: dict[Role, Profile] = {
    "healthy": Profile(3.0, 0.012),
    "culprit": Profile(3.1, 0.012),
    "weak_stable": Profile(2.2, 0.010),
}


def _profile(key: str, role: Role) -> Profile:
    return PROFILES.get(key) or ROLE_DEFAULTS[role]


def _rng(seed: int, platform: str, object_id: str, day: date) -> random.Random:
    """A random stream private to one object on one day (string seeds are hashed with SHA-512: stable)."""
    return random.Random(f"{seed}|{platform}|{object_id}|{day.isoformat()}")


def _jitter(rng: random.Random, spread: float) -> float:
    return rng.uniform(1.0 - spread, 1.0 + spread)


def _utilisation(campaign_name: str, offset: int, days: int) -> float:
    """Share of the daily budget delivered: a linear seasonal ramp for festive-season campaigns, flat otherwise."""
    if not any(k in campaign_name.lower() for k in FESTIVE_KEYWORDS):
        return ALWAYS_ON_UTIL
    progress = 1.0 if days == 1 else (days - offset) / (days - 1)
    return FESTIVE_UTIL_START + (FESTIVE_UTIL_END - FESTIVE_UTIL_START) * progress


def _culprit_state(profile: Profile, offset: int) -> tuple[float, float, bool]:
    """(base ROAS, CTR, running the new creative?) for a culprit ad set `offset` days before as_of."""
    if offset > SWITCH_OFFSET:
        return profile.roas, profile.ctr, False
    if offset == SWITCH_OFFSET:
        return SWITCH_DAY_ROAS, NEW_CREATIVE_CTR, True
    return POST_SWITCH_ROAS, NEW_CREATIVE_CTR, True


def _funnel(rng: random.Random, spend: float, roas: float, ctr: float) -> tuple[int, int, int, float]:
    """(impressions, clicks, purchases, revenue) consistent with `spend` at `roas`, built backwards from revenue.

    AOV is drawn around Rs 1,350 and then set to revenue / purchases, so revenue = purchases x AOV exactly; it is
    clamped to Rs 1,100-1,600 (the clamp never binds at the scenario's volumes, >= 4 purchases a day).
    """
    target_revenue = spend * roas
    purchases = max(1, round(target_revenue / (AOV_BASE * _jitter(rng, AOV_NOISE))))
    aov = min(max(target_revenue / purchases, AOV_MIN), AOV_MAX)
    cvr = min(max(CVR_PER_ROAS * roas * _jitter(rng, CVR_NOISE), CVR_MIN), CVR_MAX)
    clicks = max(purchases, round(purchases / cvr))
    impressions = round(clicks / (ctr * _jitter(rng, CTR_NOISE)))
    return impressions, clicks, purchases, round(purchases * aov, 2)


def _daily_roas(rng: random.Random, base: float, day: date) -> float:
    return base * WEEKDAY_ROAS[day.weekday()] * _jitter(rng, ROAS_NOISE)


def _meta_rows(catalog: Catalog, day: date, offset: int, days: int, seed: int) -> list[PerfRow]:
    rows: list[PerfRow] = []
    account_id = str(catalog["meta"]["ad_account_id"])
    for campaign in catalog["meta"]["campaigns"]:
        util = _utilisation(campaign["name"], offset, days)
        for adset in campaign["adsets"]:
            adset_id = str(adset["id"])
            rng = _rng(seed, "meta", adset_id, day)
            budget = adset["daily_budget_minor"] / 100
            spend = round(min(budget * util * _jitter(rng, META_SPEND_NOISE), budget * MAX_BUDGET_MULTIPLE), 2)
            profile = _profile(adset["key"], adset["role"])
            creative = adset["creative"]
            base_roas, ctr = profile.roas, profile.ctr
            if adset["role"] == "culprit":
                base_roas, ctr, switched = _culprit_state(profile, offset)
                if not switched:
                    creative = adset.get("prev_creative", creative)
            impressions, clicks, purchases, revenue = _funnel(rng, spend, _daily_roas(rng, base_roas, day), ctr)
            rows.append({
                "date": day.isoformat(), "platform": "meta", "account_id": account_id,
                "campaign_id": str(campaign["id"]), "campaign_name": campaign["name"],
                "adset_id": adset_id, "adset_name": adset["name"], "creative_id": creative,
                "spend": spend, "impressions": impressions, "clicks": clicks, "purchases": purchases,
                "revenue": revenue, "currency": catalog["currency"],
            })
    return rows


def _google_rows(catalog: Catalog, day: date, offset: int, days: int, seed: int) -> list[PerfRow]:
    rows: list[PerfRow] = []
    account_id = str(catalog["google_ads"]["customer_id"])
    for campaign in catalog["google_ads"]["campaigns"]:
        campaign_id = str(campaign["id"])
        budget = campaign["daily_budget_minor"] / 100
        crng = _rng(seed, "google_ads", campaign_id, day)
        util = _utilisation(campaign["name"], offset, days)
        campaign_spend = min(
            budget * util * WEEKDAY_SEARCH[day.weekday()] * _jitter(crng, GOOGLE_SPEND_NOISE),
            budget * MAX_BUDGET_MULTIPLE,
        )
        groups = campaign["ad_groups"]
        rngs = [_rng(seed, "google_ads", str(g["id"]), day) for g in groups]
        profiles = [_profile(g["key"], g["role"]) for g in groups]
        weights = [p.share * _jitter(r, GOOGLE_SHARE_NOISE) for p, r in zip(profiles, rngs)]
        total_weight = sum(weights)
        for group, profile, rng, weight in zip(groups, profiles, rngs, weights):
            # Floor to the paisa so the ad groups never add up to more than the capped campaign spend.
            spend = int(campaign_spend * weight / total_weight * 100) / 100
            impressions, clicks, purchases, revenue = _funnel(
                rng, spend, _daily_roas(rng, profile.roas, day), profile.ctr
            )
            rows.append({
                "date": day.isoformat(), "platform": "google_ads", "account_id": account_id,
                "campaign_id": campaign_id, "campaign_name": campaign["name"],
                "adset_id": str(group["id"]), "adset_name": group["name"], "creative_id": None,
                "spend": spend, "impressions": impressions, "clicks": clicks, "purchases": purchases,
                "revenue": revenue, "currency": catalog["currency"],
            })
    return rows


def generate_rows(catalog: Catalog, as_of: date, days: int = 30, seed: int = 7) -> list[PerfRow]:
    """Daily rows for every ad set / ad group, for the `days` complete IST days before `as_of`.

    Dates run from as_of - days to as_of - 1 (yesterday). `as_of` itself is still in progress, so it has no
    row. Rows are ordered by date, then platform (Meta first), then catalog order. The result depends only on
    the catalog's ids/budgets/roles, `as_of`, `days` and `seed`.
    """
    if days < 1:
        raise ValueError("days must be at least 1")
    rows: list[PerfRow] = []
    for offset in range(days, 0, -1):
        day = as_of - timedelta(days=offset)
        rows.extend(_meta_rows(catalog, day, offset, days, seed))
        rows.extend(_google_rows(catalog, day, offset, days, seed))
    return rows
