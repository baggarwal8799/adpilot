"""Deterministic daily performance data for the demo brand, built around a few fixed, findable stories.

Three tables come out (schema.py): ad set x day, ad x day and ad set x day x breakdown value. Only the ad set rows
are drawn; the ad and breakdown rows are disaggregations of them (exact in counts and in paise), so every level of a
drill-down agrees with the level above it.

Ad set rows. Every ad set has a base ROAS and CTR (PROFILES). Each day's numbers are that base times a weekly
pattern and a small bounded noise term, so the healthy ad sets stay within a few percent of their own average.
The stories are layered on top, relative to `as_of` (offset d = as_of - date, in days; d = 1 is yesterday):

* culprit ad sets ran `prev_creative` at ROAS ~3.1 up to d = 3, switched to `creative` (WS-VID-07) on d = 2
  (ROAS ~1.6) and collapsed on d = 1 (ROAS ~0.70), while still spending their full budget;
* weak_stable ad sets sit ~25% below their campaign every single day, with no change yesterday (a distractor);
* a fatiguing ad set's ROAS and CTR decay linearly over the last FATIGUE_DAYS = 21 days (its lead ad tires);
* a capped ad set delivers ~99% of its budget every day (Profile.util) at a high ROAS: a budget-increase candidate;
* campaigns whose name mentions Wedding (or Diwali) deliver more each day as the sale nears (seasonal ramp, 80% -> 100%
  of budget over the last RAMP_DAYS = 30 days, flat 80% before that); the other campaigns deliver a flat ~92%.

The default history is DEFAULT_DAYS = 180 days (6,310 ad set rows). The ramp is anchored to the last 30 days (not to
the window length) and every random stream is private to one object and one date, so the last 30 days of every object
are identical whatever `days` is: a longer history only adds older rows. A campaign may start later (`start_offset`)
and carry harmless one-off dips (`events`, at offsets of 19 days or more: never yesterday or its 7-day baseline).

Funnel numbers are built backwards from revenue so they stay mutually consistent: purchases = revenue / AOV,
clicks = purchases / CVR, impressions = clicks / CTR. The random stream for each (object, date) is seeded from
(seed, platform, object id, date), so the output depends only on the catalog ids, `as_of` and `seed`.

Ad rows split each ad set row over its live ads (scenario "ads"): by default the primary ad takes about two thirds.
Breakdown rows split it over placement, age, gender, device and region for the last BREAKDOWN_DAYS = 35 days, with
the planted skews in BREAKDOWN_SKEWS and the ad set's targeting respected. Revenue is split by share x efficiency
and is not tied to integer purchases, so a slice's ROAS is smooth even when it has few sales.
"""
from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, NamedTuple

from adpilot.data.catalog import (
    AdSetExtras,
    AdSpec,
    Catalog,
    Role,
    ad_id_for,
    adset_extras,
    creative_format,
    creative_label,
)
from adpilot.data.schema import BREAKDOWN_VALUES, AdRow, BreakdownRow, Dimension, PerfRow

DEFAULT_SEED = 7

# Budget delivery.
MAX_BUDGET_MULTIPLE = 1.25  # spend never exceeds this multiple of the daily budget
FESTIVE_KEYWORDS = ("wedding", "year-end", "diwali")  # "diwali": catalogs seeded before the rename keep the same numbers
FESTIVE_UTIL_START, FESTIVE_UTIL_END = 0.80, 1.00
RAMP_DAYS = 30  # the festive ramp covers the last 30 days (the whole window when it is shorter)
DEFAULT_DAYS = 180  # days of history generate_rows (and scripts/load_data.py) produce by default
BREAKDOWN_DAYS = 35  # breakdowns cover only the recent past, as an analyst would pull them
ALWAYS_ON_UTIL = 0.92
META_SPEND_NOISE = 0.02  # +-2% day-to-day delivery noise

# ROAS shape: base x weekday factor (0.98-1.02) x noise (+-1.5%) => every day within [-3.5%, +3.5%] of base.
WEEKDAY_ROAS = (0.985, 0.98, 0.99, 1.0, 1.005, 1.02, 1.015)  # Mon..Sun: weekends convert a little better
ROAS_NOISE = 0.015

# The culprit story, by offset from as_of.
SWITCH_OFFSET = 2  # the day the new creative went live
SWITCH_DAY_ROAS = 1.60
POST_SWITCH_ROAS = 0.70
NEW_CREATIVE_CTR = 0.010

# The fatigue story: linear decay over the last 21 days, down to these floors yesterday.
FATIGUE_DAYS = 21
FATIGUE_ROAS_FLOOR = 0.55
FATIGUE_CTR_FLOOR = 0.65

# Funnel.
AOV_BASE, AOV_NOISE = 1350.0, 0.03
AOV_MIN, AOV_MAX = 1100.0, 1600.0
CVR_PER_ROAS = 0.008  # conversion rate rises with ROAS: ROAS 3.2 -> 2.6% of clicks
CVR_NOISE = 0.05
CVR_MIN, CVR_MAX = 0.011, 0.038
CTR_NOISE = 0.08


@dataclass(frozen=True)
class Profile:
    """Base behaviour of one ad set. For culprits, `roas` and `ctr` are before the creative switch.

    `util` pins the share of the daily budget delivered (a capped ad set spends all of it); None follows the
    campaign's delivery pattern.
    """

    roas: float
    ctr: float
    util: float | None = None


PROFILES: dict[str, Profile] = {
    # Meta, Wedding Season Sale (keys keep the ds_ prefix: they seed the scenario ids). Culprit bases stay <= 3.18 so
    # that +3.5% noise never crosses ROAS 3.3.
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
    # Meta, Hair Care Evergreen. hc_open is weak_stable: 1.9 is ~70% of the campaign's blended ~2.65.
    "hc_female": Profile(2.90, 0.012),
    "hc_male": Profile(2.60, 0.011),
    "hc_hairfall": Profile(2.80, 0.012),
    "hc_open": Profile(1.90, 0.010),
    "hc_scalp": Profile(2.70, 0.012),
    "hc_oil": Profile(2.75, 0.012),
    # Meta, Catalog Remarketing (dynamic product ads to warm audiences: high ROAS, high CTR).
    "cr_cart": Profile(5.20, 0.019),
    "cr_viewers": Profile(4.10, 0.016),
    "cr_past": Profile(3.60, 0.015),
    "cr_wish": Profile(4.40, 0.017),
    "cr_eng": Profile(3.40, 0.015),
    # Meta, Kumkumadi Serum Launch (a newer product, still finding its audience). ks_viewers' CTR is 0.014, not
    # 0.013, so that its fatigue floor (x0.65) with -8% noise stays above the 0.8% CTR every row keeps.
    "ks_skincare": Profile(2.50, 0.013),
    "ks_female": Profile(2.30, 0.012),
    "ks_collection": Profile(2.10, 0.011),
    "ks_viewers": Profile(3.00, 0.014),
    "ks_glow": Profile(2.40, 0.012),
    # Meta, South India Expansion.
    "si_tn": Profile(2.40, 0.011),
    "si_ka": Profile(2.60, 0.012),
    "si_kl": Profile(2.20, 0.011),
    "si_ap": Profile(2.30, 0.011),
    "si_tg": Profile(2.50, 0.012),
    # Meta, Winter Body Care (launched 75 days before as_of).
    "wb_dry": Profile(2.40, 0.012),
    "wb_moms": Profile(2.70, 0.013),
    "wb_open": Profile(2.10, 0.010),
    "wb_delhi": Profile(2.60, 0.012),
    "wb_lotion": Profile(2.60, 0.012),
    "wb_skin": Profile(2.20, 0.011),
    # Meta, Bestseller Combos. bc_past is the budget-capped winner.
    "bc_past": Profile(4.90, 0.016, util=0.99),
    "bc_combo": Profile(2.70, 0.012),
    "bc_hair": Profile(2.60, 0.012),
    "bc_value": Profile(2.30, 0.011),
    "bc_family": Profile(2.50, 0.012),
    "bc_tier2": Profile(2.00, 0.010),  # low but "healthy": as weak_stable it would dip below 0.65x its campaign
}

# Used for objects a seeded catalog may add that the scenario does not know.
ROLE_DEFAULTS: dict[Role, Profile] = {
    "healthy": Profile(3.0, 0.012),
    "culprit": Profile(3.1, 0.012),
    "weak_stable": Profile(2.2, 0.010),
    "fatiguing": Profile(3.0, 0.013),
    "capped": Profile(4.9, 0.016, util=0.99),
}


def _profile(key: str, role: Role) -> Profile:
    """The ad set's own profile, or its role's default for an ad set the scenario does not know."""
    return PROFILES.get(key) or ROLE_DEFAULTS[role]


def _rng(seed: int, platform: str, object_id: str, day: date) -> random.Random:
    """A random stream private to one object on one day (string seeds are hashed with SHA-512: stable)."""
    return random.Random(f"{seed}|{platform}|{object_id}|{day.isoformat()}")


def _jitter(rng: random.Random, spread: float) -> float:
    """A multiplier drawn uniformly from 1 +- spread."""
    return rng.uniform(1.0 - spread, 1.0 + spread)


def _utilisation(campaign_name: str, offset: int, days: int, profile: Profile) -> float:
    """Share of the daily budget delivered: pinned for a capped ad set, a seasonal ramp for festive campaigns.

    The ramp spans the last min(days, RAMP_DAYS) days and is flat at its start value before them, so a longer window
    only adds pre-season days in front and never changes the recent ones.
    """
    if profile.util is not None:
        return profile.util
    if not any(k in campaign_name.lower() for k in FESTIVE_KEYWORDS):
        return ALWAYS_ON_UTIL
    span = min(days, RAMP_DAYS)
    progress = 1.0 if span == 1 else max(0.0, (span - offset) / (span - 1))
    return FESTIVE_UTIL_START + (FESTIVE_UTIL_END - FESTIVE_UTIL_START) * progress


def _live(campaign: Mapping[str, Any], offset: int) -> bool:
    """Whether the campaign had started `offset` days before as_of (a newer campaign starts later)."""
    start = campaign.get("start_offset")
    return start is None or offset <= int(start)


def _event_factors(campaign: Mapping[str, Any], offset: int) -> tuple[float, float]:
    """(spend factor, ROAS factor) of the campaign's one-off events on this day; (1, 1) on a normal day."""
    spend_f = roas_f = 1.0
    for e in campaign.get("events") or ():
        if int(e["to_offset"]) <= offset <= int(e["from_offset"]):
            spend_f *= float(e.get("spend_factor", 1.0))
            roas_f *= float(e.get("roas_factor", 1.0))
    return spend_f, roas_f


def _culprit_state(profile: Profile, offset: int) -> tuple[float, float, bool]:
    """(base ROAS, CTR, running the new creative?) for a culprit ad set `offset` days before as_of."""
    if offset > SWITCH_OFFSET:
        return profile.roas, profile.ctr, False
    if offset == SWITCH_OFFSET:
        return SWITCH_DAY_ROAS, NEW_CREATIVE_CTR, True
    return POST_SWITCH_ROAS, NEW_CREATIVE_CTR, True


def _decay(offset: int, floor: float) -> float:
    """1 before the fatigue window, then linearly down to `floor` yesterday (d = 1)."""
    if offset > FATIGUE_DAYS:
        return 1.0
    return 1.0 - (1.0 - floor) * (FATIGUE_DAYS + 1 - offset) / FATIGUE_DAYS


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
    """The day's ROAS: base x weekday pattern x noise."""
    return base * WEEKDAY_ROAS[day.weekday()] * _jitter(rng, ROAS_NOISE)


def _adset_row(catalog: Catalog, campaign: Mapping[str, Any], adset: Mapping[str, Any], day: date, offset: int,
               days: int, seed: int) -> PerfRow:
    """One ad set's row for one day. The random draws happen in a fixed order, so existing rows never move."""
    adset_id = str(adset["id"])
    rng = _rng(seed, "meta", adset_id, day)
    profile = _profile(adset["key"], adset["role"])
    budget = adset["daily_budget_minor"] / 100
    spend_f, roas_f = _event_factors(campaign, offset)
    util = _utilisation(campaign["name"], offset, days, profile)
    spend = round(min(budget * util * _jitter(rng, META_SPEND_NOISE), budget * MAX_BUDGET_MULTIPLE) * spend_f, 2)
    creative = adset["creative"]
    base_roas, ctr = profile.roas, profile.ctr
    if adset["role"] == "culprit":
        base_roas, ctr, switched = _culprit_state(profile, offset)
        if not switched:
            creative = adset.get("prev_creative", creative)
    elif adset["role"] == "fatiguing":
        base_roas, ctr = base_roas * _decay(offset, FATIGUE_ROAS_FLOOR), ctr * _decay(offset, FATIGUE_CTR_FLOOR)
    impressions, clicks, purchases, revenue = _funnel(rng, spend, _daily_roas(rng, base_roas, day) * roas_f, ctr)
    return {
        "date": day.isoformat(), "platform": "meta", "account_id": str(catalog["meta"]["ad_account_id"]),
        "campaign_id": str(campaign["id"]), "campaign_name": campaign["name"],
        "adset_id": adset_id, "adset_name": adset["name"], "creative_id": creative,
        "spend": spend, "impressions": impressions, "clicks": clicks, "purchases": purchases,
        "revenue": revenue, "currency": catalog["currency"],
    }


def generate_rows(catalog: Catalog, as_of: date, days: int = DEFAULT_DAYS, seed: int = DEFAULT_SEED) -> list[PerfRow]:
    """Daily rows for every ad set, for the `days` complete IST days before `as_of`.

    Dates run from as_of - days to as_of - 1 (yesterday). `as_of` itself is still in progress, so it has no
    row. Rows are ordered by date, then catalog order. The result depends only on
    the catalog's ids/budgets/roles (and a campaign's start_offset / events), `as_of`, `days` and
    `seed`; the rows of the last min(days, 30) days do not depend on `days`.
    """
    if days < 1:
        raise ValueError("days must be at least 1")
    rows: list[PerfRow] = []
    for offset in range(days, 0, -1):
        day = as_of - timedelta(days=offset)
        for campaign in catalog["meta"]["campaigns"]:
            if _live(campaign, offset):
                rows.extend(_adset_row(catalog, campaign, a, day, offset, days, seed) for a in campaign["adsets"])
    return rows


# ---------------------------------------------------------------- exact splits


def _split(total: int, weights: Sequence[float], rng: random.Random) -> list[int]:
    """`total` split in proportion to `weights` as non-negative integers that sum to it exactly.

    Systematic rounding: one uniform offset, then cumulative floors. Each part is within 1 of its exact share and
    unbiased, and the parts always add up (the last one takes what is left).
    """
    scale = total / sum(weights)
    u = rng.random()
    parts: list[int] = []
    cum, done = 0.0, 0
    for w in weights[:-1]:
        cum += w * scale
        upto = min(total, max(done, math.floor(cum + u)))
        parts.append(upto - done)
        done = upto
    parts.append(total - done)
    return parts


def _split_money(amount: float, weights: Sequence[float], rng: random.Random) -> list[float]:
    """`amount` (INR) split in whole paise, so the parts sum to it exactly in paise."""
    return [p / 100 for p in _split(round(amount * 100), weights, rng)]


class _Slice(NamedTuple):
    """How one part of an ad set row is weighted: spend, impressions, clicks, revenue (and purchases)."""

    spend: float
    impressions: float
    clicks: float
    revenue: float


def _split_row(row: PerfRow, slices: Sequence[_Slice], rng: random.Random) -> list[dict[str, Any]]:
    """The ad set row's numbers split over `slices`, every column summing exactly to the row."""
    spend = _split_money(row["spend"], [s.spend for s in slices], rng)
    impressions = _split(row["impressions"], [s.impressions for s in slices], rng)
    clicks = _split(row["clicks"], [s.clicks for s in slices], rng)
    purchases = _split(row["purchases"], [s.revenue for s in slices], rng)
    revenue = _split_money(row["revenue"], [s.revenue for s in slices], rng)
    return [{"spend": spend[i], "impressions": impressions[i], "clicks": clicks[i], "purchases": purchases[i],
             "revenue": revenue[i]} for i in range(len(slices))]


_PARENT_KEYS = ("date", "account_id", "campaign_id", "campaign_name", "adset_id", "adset_name")


def _parent_fields(row: PerfRow) -> dict[str, Any]:
    """The ad set row's identifying columns, copied onto each of its ad and breakdown rows."""
    return {k: row[k] for k in _PARENT_KEYS}  # type: ignore[literal-required]


def _adsets_by_id(catalog: Catalog) -> dict[str, Mapping[str, Any]]:
    """Every catalog ad set by its id."""
    return {str(a["id"]): a for c in catalog["meta"]["campaigns"] for a in c["adsets"]}


def _offset(as_of: date, row: PerfRow) -> int:
    """Days from the row's date to as_of (1 = yesterday)."""
    return (as_of - date.fromisoformat(row["date"])).days


# ---------------------------------------------------------------- ads


AD_WEIGHTS: dict[int, tuple[float, ...]] = {1: (1.0,), 2: (0.68, 0.32), 3: (0.56, 0.27, 0.17),
                                            4: (0.48, 0.24, 0.16, 0.12)}
AD_EFFICIENCY = (1.0, 0.95, 0.92, 0.90)  # by position: the primary ad is the best one
AD_CTR = (1.0, 0.95, 0.90, 0.90)
AD_FREQUENCY = 1.35
AD_WEIGHT_JITTER, PLANTED_WEIGHT_JITTER, AD_EFF_JITTER, AD_FREQ_JITTER = 0.10, 0.05, 0.06, 0.08

# Culprits, by min(offset, 3): (weights, efficiency) of (previous creative, new creative, the other ad). Video 07
# takes ~70% of spend on its first day and ~85% yesterday, at a fraction of Video 04's return.
CULPRIT_ADS: dict[int, tuple[tuple[float, float, float], tuple[float, float, float]]] = {
    3: ((0.75, 0.0, 0.25), (1.0, 1.0, 0.95)),
    2: ((0.20, 0.70, 0.10), (2.0, 1.0, 1.9)),
    1: ((0.10, 0.85, 0.05), (6.0, 1.0, 5.5)),
}
# A fatiguing ad set's lead ad: its weight, and (start, end) of efficiency, CTR and frequency over d = 21..1.
FATIGUE_LEAD_WEIGHT = 0.80
FATIGUE_EFF, FATIGUE_CTR, FATIGUE_FREQ = (1.0, 0.45), (1.0, 0.55), (1.4, 4.2)


class _AdPlan(NamedTuple):
    """One ad's part of its ad set's day: spend weight, relative ROAS and CTR, and frequency."""

    creative: str
    weight: float
    efficiency: float
    ctr: float
    frequency: float


def _is_live(ad: AdSpec, offset: int) -> bool:
    """Whether the ad ran on the day `offset` days before as_of."""
    return ad.get("to_offset", 0) <= offset <= ad.get("from_offset", offset)


def _ramp(offset: int, start: float, end: float) -> float:
    """`start` before the fatigue window, then linearly to `end` at d = 1."""
    if offset > FATIGUE_DAYS:
        return start
    return start + (end - start) * (FATIGUE_DAYS - offset) / (FATIGUE_DAYS - 1)


def _default_plan(ads: list[AdSpec], rng: random.Random) -> list[_AdPlan]:
    """The usual split: the primary ad takes the largest share and is the most efficient."""
    weights = AD_WEIGHTS[min(len(ads), 4)]
    return [_AdPlan(a["creative"], weights[min(i, 3)] * _jitter(rng, AD_WEIGHT_JITTER),
                    AD_EFFICIENCY[min(i, 3)] * _jitter(rng, AD_EFF_JITTER), AD_CTR[min(i, 3)],
                    AD_FREQUENCY * _jitter(rng, AD_FREQ_JITTER)) for i, a in enumerate(ads)]


def _culprit_plan(adset: Mapping[str, Any], ads: list[AdSpec], offset: int, rng: random.Random) -> list[_AdPlan]:
    """The creative-collapse split: the new creative takes over the spend while returning far less (CULPRIT_ADS)."""
    weights, effs = CULPRIT_ADS[min(offset, 3)]
    others = [a for a in ads if a["creative"] not in (adset.get("prev_creative"), adset["creative"])]
    plan = []
    for a in ads:
        slot = 0 if a["creative"] == adset.get("prev_creative") else 1 if a["creative"] == adset["creative"] else 2
        share = weights[slot] / (len(others) if slot == 2 else 1)
        plan.append(_AdPlan(a["creative"], share * _jitter(rng, PLANTED_WEIGHT_JITTER),
                            effs[slot] * _jitter(rng, AD_EFF_JITTER), 1.0, AD_FREQUENCY * _jitter(rng, AD_FREQ_JITTER)))
    return plan


def _fatigue_plan(ads: list[AdSpec], offset: int, rng: random.Random) -> list[_AdPlan]:
    """The fatigue split: the lead ad keeps most of the spend while its frequency climbs and its CTR and ROAS fall."""
    lead = _AdPlan(ads[0]["creative"], FATIGUE_LEAD_WEIGHT * _jitter(rng, PLANTED_WEIGHT_JITTER),
                   _ramp(offset, *FATIGUE_EFF), _ramp(offset, *FATIGUE_CTR),
                   _ramp(offset, *FATIGUE_FREQ) * _jitter(rng, AD_FREQ_JITTER))
    rest = (1.0 - FATIGUE_LEAD_WEIGHT) / (len(ads) - 1)
    return [lead] + [_AdPlan(a["creative"], rest * _jitter(rng, PLANTED_WEIGHT_JITTER), 1.0, 1.0,
                             AD_FREQUENCY * _jitter(rng, AD_FREQ_JITTER)) for a in ads[1:]]


def _ad_plan(adset: Mapping[str, Any], ads: list[AdSpec], live: list[AdSpec], offset: int,
             rng: random.Random) -> list[_AdPlan]:
    """How the ad set's spend and results divide over its `live` ads that day.

    The culprit split applies only when the ad set's ads hold both its old and its new creative (the scenario's
    Wedding Season ad sets); anything else, such as a test catalog that marks another ad set culprit, splits by default.
    """
    creatives = {a["creative"] for a in ads}
    if adset["role"] == "culprit" and {adset.get("prev_creative"), adset["creative"]} <= creatives:
        return _culprit_plan(adset, live, offset, rng)
    if adset["role"] == "fatiguing" and len(live) > 1:
        return _fatigue_plan(live, offset, rng)
    return _default_plan(live, rng)


def _ad_rows_for(row: PerfRow, adset: Mapping[str, Any], extras: AdSetExtras | None, offset: int,
                 seed: int) -> list[AdRow]:
    """One ad set row split over its ads that were live that day."""
    ads: list[AdSpec] = extras["ads"] if extras else [{"creative": row["creative_id"] or adset["creative"]}]
    live = [a for a in ads if _is_live(a, offset)] or ads[:1]
    rng = random.Random(f"{seed}|meta-ad|{row['adset_id']}|{row['date']}")
    plan = _ad_plan(adset, ads, live, offset, rng)
    slices = [_Slice(p.weight, p.weight, p.weight * p.ctr, p.weight * p.efficiency) for p in plan]
    out: list[AdRow] = []
    for p, part in zip(plan, _split_row(row, slices, rng), strict=True):
        reach = min(part["impressions"], max(1, round(part["impressions"] / p.frequency))) if part["impressions"] else 0
        out.append({**_parent_fields(row), "ad_id": ad_id_for(adset["key"], p.creative),  # type: ignore[typeddict-item]
                    "ad_name": creative_label(p.creative), "creative_id": p.creative,
                    "format": creative_format(p.creative), "spend": part["spend"], "impressions": part["impressions"],
                    "reach": reach, "clicks": part["clicks"], "purchases": part["purchases"],
                    "revenue": part["revenue"], "currency": row["currency"]})
    return out


def generate_ad_rows(catalog: Catalog, adset_rows: list[PerfRow], as_of: date, seed: int = DEFAULT_SEED,
                     extras: Mapping[str, AdSetExtras] | None = None) -> list[AdRow]:
    """Ad x day rows that disaggregate `adset_rows` exactly (counts, and money in paise).

    `extras` defaults to the scenario's (adset_extras()); an ad set key it does not know runs one ad, its creative.
    An ad row depends only on its ad set row, the extras, the seed and the offset, never on the history length.
    """
    extras = adset_extras() if extras is None else extras
    by_id = _adsets_by_id(catalog)
    rows: list[AdRow] = []
    for r in adset_rows:
        adset = by_id[r["adset_id"]]
        rows.extend(_ad_rows_for(r, adset, extras.get(adset["key"]), _offset(as_of, r), seed))
    return rows


# ---------------------------------------------------------------- breakdowns


# (share of spend, efficiency = relative ROAS) of each value before skews and targeting.
BREAKDOWN_DEFAULTS: dict[Dimension, dict[str, tuple[float, float]]] = {
    "placement": {"feed": (0.45, 1.05), "reels": (0.22, 1.0), "stories": (0.20, 0.95), "marketplace": (0.08, 0.9),
                  "audience_network": (0.05, 0.8)},
    "age": {"18-24": (0.14, 0.85), "25-34": (0.34, 1.05), "35-44": (0.27, 1.05), "45-54": (0.14, 0.95),
            "55-64": (0.07, 0.9), "65+": (0.04, 0.85)},
    "gender": {"female": (0.58, 1.05), "male": (0.40, 0.93), "unknown": (0.02, 0.9)},
    "device": {"mobile_app": (0.78, 1.0), "mobile_web": (0.14, 0.9), "desktop": (0.08, 1.1)},
    "region": dict(zip(BREAKDOWN_VALUES["region"], zip(
        (0.17, 0.12, 0.11, 0.09, 0.08, 0.08, 0.07, 0.10, 0.05, 0.05, 0.08),
        (1.05, 1.0, 1.05, 1.0, 1.0, 0.95, 0.95, 0.9, 1.0, 0.95, 0.9), strict=True), strict=True)),
}
# Relative cost per impression: impressions weight = share / cpm (Audience Network is cheap, Feed is dear).
PLACEMENT_CPM: dict[str, float] = {"feed": 1.1, "reels": 0.85, "stories": 0.9, "marketplace": 1.0,
                                   "audience_network": 0.4}
SHARE_JITTER, EFF_JITTER = 0.05, 0.04

_AN_LEAK = {"placement": {"audience_network": (0.33, 0.25)}}  # a third of spend at a quarter of the return
_DEVICE_SKEW = {"device": {"desktop": (0.10, 2.0), "mobile_web": (0.20, 0.75)}}
_BC_SKEW = {**_DEVICE_SKEW, "region": {"Maharashtra": (0.20, 1.5), "Uttar Pradesh": (0.14, 0.4)}}
# The planted breakdown stories, by ad set key: these values get exactly this (share, efficiency).
BREAKDOWN_SKEWS: dict[str, dict[str, dict[str, tuple[float, float]]]] = {
    "wb_dry": _AN_LEAK, "wb_open": _AN_LEAK, "wb_skin": _AN_LEAK,
    "ao_adv": {"age": {"18-24": (0.10, 0.8), "25-34": (0.28, 1.35), "35-44": (0.24, 1.3), "45-54": (0.18, 0.5),
                       "55-64": (0.12, 0.35), "65+": (0.08, 0.3)}},
    "bc_combo": _BC_SKEW, "bc_hair": _BC_SKEW, "bc_value": _BC_SKEW, "bc_family": _BC_SKEW,
    "bc_tier2": _DEVICE_SKEW,
}


def _mix(dimension: Dimension, skews: Mapping[str, tuple[float, float]], allowed: Sequence[str] | None,
         rng: random.Random) -> dict[str, tuple[float, float]]:
    """{value: (share, efficiency)} for one ad set-day: jittered defaults, then skews pinned, then targeting.

    Pinned values keep their share; the others scale to fill the rest. Values outside the targeting are dropped
    and the remaining shares renormalised.
    """
    base = {v: (s * _jitter(rng, SHARE_JITTER), e * _jitter(rng, EFF_JITTER))
            for v, (s, e) in BREAKDOWN_DEFAULTS[dimension].items()}
    pinned = {v: (s * _jitter(rng, SHARE_JITTER), e * _jitter(rng, EFF_JITTER)) for v, (s, e) in skews.items()}
    free = sum(s for v, (s, _) in base.items() if v not in pinned)
    room = max(0.0, 1.0 - sum(s for s, _ in pinned.values()))
    mix = {v: pinned.get(v) or (s * room / free, e) for v, (s, e) in base.items()}
    mix = {v: se for v, se in mix.items() if allowed is None or v in allowed}
    total = sum(s for s, _ in mix.values())
    return {v: (s / total, e) for v, (s, e) in mix.items() if s > 0}


def _breakdown_rows_for(row: PerfRow, adset: Mapping[str, Any], extras: AdSetExtras | None,
                        seed: int) -> list[BreakdownRow]:
    """One ad set row split over the values of every dimension (each dimension sums to the row)."""
    targeting = (extras or {}).get("targeting", {})
    skews = BREAKDOWN_SKEWS.get(adset["key"], {})
    out: list[BreakdownRow] = []
    for dimension in BREAKDOWN_VALUES:
        rng = random.Random(f"{seed}|meta-bd|{row['adset_id']}|{dimension}|{row['date']}")
        mix = _mix(dimension, skews.get(dimension, {}), targeting.get(dimension), rng)
        cpm = PLACEMENT_CPM if dimension == "placement" else {}
        slices = [_Slice(s, s / cpm.get(v, 1.0), s / cpm.get(v, 1.0), s * e) for v, (s, e) in mix.items()]
        for value, part in zip(mix, _split_row(row, slices, rng), strict=True):
            out.append({**_parent_fields(row), "dimension": dimension, "value": value,  # type: ignore[typeddict-item]
                        **part, "currency": row["currency"]})
    return out


def generate_breakdown_rows(catalog: Catalog, adset_rows: list[PerfRow], as_of: date, seed: int = DEFAULT_SEED,
                            extras: Mapping[str, AdSetExtras] | None = None,
                            days: int = BREAKDOWN_DAYS) -> list[BreakdownRow]:
    """Ad set x day x dimension x value rows for the last `days` days, each dimension summing exactly to its row.

    Like the ad rows, a breakdown row depends only on its ad set row, the extras, the seed and the offset.
    """
    extras = adset_extras() if extras is None else extras
    by_id = _adsets_by_id(catalog)
    rows: list[BreakdownRow] = []
    for r in adset_rows:
        if _offset(as_of, r) <= days:
            adset = by_id[r["adset_id"]]
            rows.extend(_breakdown_rows_for(r, adset, extras.get(adset["key"]), seed))
    return rows


class Dataset(NamedTuple):
    """The three tables of one generated dataset."""

    adsets: list[PerfRow]
    ads: list[AdRow]
    breakdowns: list[BreakdownRow]


def generate_dataset(catalog: Catalog, as_of: date, days: int = DEFAULT_DAYS, seed: int = DEFAULT_SEED,
                     breakdown_days: int = BREAKDOWN_DAYS,
                     extras: Mapping[str, AdSetExtras] | None = None) -> Dataset:
    """Ad set rows (generate_rows) plus the ad and breakdown rows that disaggregate them."""
    extras = adset_extras() if extras is None else extras
    adsets = generate_rows(catalog, as_of, days=days, seed=seed)
    return Dataset(adsets, generate_ad_rows(catalog, adsets, as_of, seed=seed, extras=extras),
                   generate_breakdown_rows(catalog, adsets, as_of, seed=seed, extras=extras, days=breakdown_days))
