"""breakdown_daily: exact disaggregation of the ad set rows, targeting respected, and only the planted stories.

The leak / strong-slice and capped-winner rules of DESIGN §4 are re-implemented here on purpose (not imported from
analytics.py), so the data is checked against the contract on its own: the planted skews must be found, and nothing
else in the account may look like a finding.
"""
from __future__ import annotations

import copy
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, timedelta

import pytest

from adpilot.data.catalog import Catalog, adset_extras, catalog_from_scenario
from adpilot.data.schema import BREAKDOWN_TABLE, BREAKDOWN_VALUES
from adpilot.data.simulate import BREAKDOWN_DAYS, Dataset, generate_dataset

AS_OFS = [date(2026, 12, 1), date(2026, 12, 4), date(2026, 12, 5), date(2026, 12, 6), date(2027, 1, 3)]
WINDOW = 14  # the analyst's breakdown window

# The §4 rules.
LEAK_MIN_SHARE, LEAK_MAX_RATIO = 0.10, 0.60
STRONG_MIN_SHARE, STRONG_MIN_RATIO = 0.05, 1.40
MIN_SLICE_SPEND_PER_DAY, CONCENTRATED_SHARE = 500.0, 0.95
UTIL_AVG, UTIL_MIN, ROAS_X_ACCOUNT, ROAS_FLOOR = 0.95, 0.90, 1.5, 3.0

BC4 = ("bc_combo", "bc_hair", "bc_value", "bc_family")
WB_LEAK = ("wb_dry", "wb_open", "wb_skin")
# Every (ad set key, dimension, flag, value) the stories plant; the rule must find exactly these. Desktop (10% of
# spend) clears the Rs 500/day slice floor only in the two biggest bc ad sets; the campaign-level finding, which
# merges ad sets, still names it once.
EXPECTED_FLAGS = {
    *((k, "placement", "leak", "audience_network") for k in WB_LEAK),
    ("ao_adv", "age", "leak", "45-54"), ("ao_adv", "age", "leak", "55-64"),
    ("bc_combo", "device", "strong", "desktop"), ("bc_hair", "device", "strong", "desktop"),
    *((k, "region", "strong", "Maharashtra") for k in BC4),
    *((k, "region", "leak", "Uttar Pradesh") for k in BC4),
}


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return catalog_from_scenario()


@pytest.fixture(scope="module")
def keys(catalog) -> dict[str, str]:
    return {a["id"]: a["key"] for c in catalog["meta"]["campaigns"] for a in c["adsets"]}


@pytest.fixture(scope="module", params=AS_OFS, ids=[d.isoformat() for d in AS_OFS])
def generated(request, catalog) -> tuple[date, Dataset]:
    return request.param, generate_dataset(catalog, request.param)


def _offset(as_of: date, r: dict) -> int:
    return (as_of - date.fromisoformat(r["date"])).days


def _roas(rows: Iterable[dict]) -> float:
    rows = list(rows)
    return sum(r["revenue"] for r in rows) / sum(r["spend"] for r in rows)


def _spend(rows: Iterable[dict]) -> float:
    return sum(r["spend"] for r in rows)


def _slice(rows: list[dict], keys: dict[str, str], adsets: Iterable[str], dimension: str) -> list[dict]:
    want = set(adsets)
    return [r for r in rows if keys[r["adset_id"]] in want and r["dimension"] == dimension]


def _share_and_ratio(rows: list[dict], values: set[str]) -> tuple[float, float]:
    """(share of spend, ROAS vs the rest) of `values` among `rows`."""
    inside = [r for r in rows if r["value"] in values]
    rest = [r for r in rows if r["value"] not in values]
    return _spend(inside) / _spend(rows), _roas(inside) / _roas(rest)


def _flags(rows: list[dict], days: int) -> set[tuple[str, str]]:
    """The §4 rule on one ad set x dimension: {(flag, value)}."""
    by_value: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_value[r["value"]].append(r)
    total = _spend(rows)
    share = {v: _spend(rs) / total for v, rs in by_value.items()}
    if max(share.values()) >= CONCENTRATED_SHARE:
        return set()
    big = {v for v, rs in by_value.items() if _spend(rs) / days >= MIN_SLICE_SPEND_PER_DAY}

    def vs_rest(v: str, excluded: set[str]) -> float:
        return _roas(by_value[v]) / _roas(r for u, rs in by_value.items() if u != v and u not in excluded for r in rs)

    leaks = {v for v in big if share[v] >= LEAK_MIN_SHARE and vs_rest(v, set()) <= LEAK_MAX_RATIO}
    strong = {v for v in big - leaks if share[v] >= STRONG_MIN_SHARE and vs_rest(v, leaks) >= STRONG_MIN_RATIO}
    return {("leak", v) for v in leaks} | {("strong", v) for v in strong}


# ---------------------------------------------------------------- shape and exact sums


def test_rows_have_the_table_columns_and_known_values(generated):
    _, data = generated
    for r in data.breakdowns:
        assert tuple(r) == BREAKDOWN_TABLE.column_names
        assert r["value"] in BREAKDOWN_VALUES[r["dimension"]]
        assert r["spend"] >= 0 and r["impressions"] >= r["clicks"] >= 0 and r["purchases"] >= 0
    keys = [(r["date"], r["adset_id"], r["dimension"], r["value"]) for r in data.breakdowns]
    assert len(keys) == len(set(keys))


def test_each_dimension_sums_exactly_to_the_ad_set_row(generated):
    _, data = generated
    sums: dict[tuple, list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0])
    for r in data.breakdowns:
        s = sums[(r["date"], r["adset_id"], r["dimension"])]
        for i, col in enumerate(("impressions", "clicks", "purchases")):
            s[i] += r[col]
        s[3] += round(r["spend"] * 100)
        s[4] += round(r["revenue"] * 100)
    parents = {(r["date"], r["adset_id"]): r for r in data.adsets}
    assert len(sums) == len({(d, a) for d, a, _ in sums}) * len(BREAKDOWN_VALUES)  # all five, every ad set-day
    for (day, adset_id, _), s in sums.items():
        p = parents[(day, adset_id)]
        assert s == [p["impressions"], p["clicks"], p["purchases"], round(p["spend"] * 100), round(p["revenue"] * 100)]


def test_breakdowns_cover_only_the_last_35_days(generated):
    as_of, data = generated
    assert BREAKDOWN_DAYS == 35
    assert {_offset(as_of, r) for r in data.breakdowns} == set(range(1, 36))
    recent = {(r["date"], r["adset_id"]) for r in data.adsets if _offset(as_of, r) <= 35}
    assert {(r["date"], r["adset_id"]) for r in data.breakdowns} == recent


def test_targeting_is_respected(generated, keys):
    _, data = generated
    extras = adset_extras()
    seen: dict[tuple[str, str], set[str]] = defaultdict(set)
    for r in data.breakdowns:
        seen[(keys[r["adset_id"]], r["dimension"])].add(r["value"])
    targeted = 0
    for (key, dimension), values in seen.items():
        allowed = extras[key]["targeting"].get(dimension)
        assert values == set(allowed or BREAKDOWN_VALUES[dimension]), (key, dimension)
        targeted += allowed is not None
    assert targeted == 22  # the targeting lists in scenario.json, over 14 ad sets


def test_breakdown_rows_do_not_depend_on_the_history_length(catalog):
    as_of = AS_OFS[1]
    short, full = generate_dataset(catalog, as_of, days=40), generate_dataset(catalog, as_of)
    assert short.breakdowns == full.breakdowns


# ---------------------------------------------------------------- the planted stories (14 days)


def test_winter_body_care_audience_network_leak(generated, keys):
    as_of, data = generated
    rows = [r for r in _slice(data.breakdowns, keys, WB_LEAK, "placement") if _offset(as_of, r) <= WINDOW]
    share, ratio = _share_and_ratio(rows, {"audience_network"})
    assert 0.28 <= share <= 0.38 and ratio <= 0.35, (share, ratio)


def test_advantage_audience_older_ages_convert_far_worse(generated, keys):
    as_of, data = generated
    rows = [r for r in _slice(data.breakdowns, keys, ["ao_adv"], "age") if _offset(as_of, r) <= WINDOW]
    share, ratio = _share_and_ratio(rows, {"45-54", "55-64"})
    assert 0.25 <= share <= 0.35 and ratio <= 0.6, (share, ratio)


def test_bestseller_combos_device_and_region(generated, keys):
    as_of, data = generated
    device = [r for r in _slice(data.breakdowns, keys, BC4, "device") if _offset(as_of, r) <= WINDOW]
    region = [r for r in _slice(data.breakdowns, keys, BC4, "region") if _offset(as_of, r) <= WINDOW]
    assert _share_and_ratio(device, {"desktop"})[1] >= 1.6
    assert _share_and_ratio(region, {"Maharashtra"})[1] >= 1.4
    assert _share_and_ratio(region, {"Uttar Pradesh"})[1] <= 0.6


def test_the_leak_and_strong_rule_finds_the_stories_and_nothing_else(generated, keys):
    as_of, data = generated
    by_group: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in data.breakdowns:
        if _offset(as_of, r) <= WINDOW:
            by_group[(keys[r["adset_id"]], r["dimension"])].append(r)
    found = {(key, dim, flag, value) for (key, dim), rows in by_group.items() for flag, value in _flags(rows, WINDOW)}
    assert found == EXPECTED_FLAGS
    assert not {k for k, *_ in found} & {k for k in keys.values() if k[:2] in {"cr", "hc", "si", "ds", "ks"}}


# ---------------------------------------------------------------- the budget-capped winner


def _budgets(catalog: Catalog) -> dict[str, float]:
    return {a["id"]: a["daily_budget_minor"] / 100 for c in catalog["meta"]["campaigns"] for a in c["adsets"]}


def test_bc_past_spends_its_whole_budget_every_day(generated, catalog, keys):
    as_of, data = generated
    budget = _budgets(catalog)
    own = [r for r in data.adsets if keys[r["adset_id"]] == "bc_past"]
    for r in own:
        if _offset(as_of, r) <= 30:
            assert 0.97 <= r["spend"] / budget[r["adset_id"]] <= 1.01, r
    assert _roas(r for r in own if _offset(as_of, r) <= 7) >= 4.5


def test_only_bc_past_is_a_capped_winner(generated, catalog, keys):
    as_of, data = generated
    budget = _budgets(catalog)
    week = [r for r in data.adsets if _offset(as_of, r) <= 7]
    floor = max(ROAS_X_ACCOUNT * _roas(week), ROAS_FLOOR)
    winners = set()
    for adset_id in {r["adset_id"] for r in week}:
        own = [r for r in week if r["adset_id"] == adset_id]
        util = [r["spend"] / budget[adset_id] for r in own]
        if len(own) == 7 and sum(util) / 7 >= UTIL_AVG and min(util) >= UTIL_MIN and _roas(own) >= floor:
            winners.add(keys[adset_id])
    assert winners == {"bc_past"}


def test_a_seeded_catalog_with_other_ids_keeps_the_breakdown_stories(catalog):
    seeded = copy.deepcopy(catalog)
    for i, c in enumerate(seeded["meta"]["campaigns"]):
        c["id"] = f"23850000000000{i}"
        for j, a in enumerate(c["adsets"]):
            a["id"] = f"2385000000001{i:02d}{j}"
    as_of = AS_OFS[1]
    data = generate_dataset(seeded, as_of)
    keys = {a["id"]: a["key"] for c in seeded["meta"]["campaigns"] for a in c["adsets"]}
    rows = [r for r in _slice(data.breakdowns, keys, WB_LEAK, "placement") if _offset(as_of, r) <= WINDOW]
    share, ratio = _share_and_ratio(rows, {"audience_network"})
    assert 0.28 <= share <= 0.38 and ratio <= 0.35
    assert {(r["date"], r["adset_id"]) for r in data.breakdowns} == {
        (r["date"], r["adset_id"]) for r in data.adsets if (as_of - timedelta(days=36)).isoformat() < r["date"]}
