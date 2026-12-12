"""The simulator must reproduce the demo story exactly, for any AS_OF, and stay plausible everywhere else."""
from __future__ import annotations

import copy
import json
from collections import defaultdict
from datetime import date, timedelta

import pytest

from adpilot.data.catalog import Catalog, CatalogError, catalog_from_scenario, load_catalog
from adpilot.data.schema import PERF_TABLE
from adpilot.data.simulate import generate_rows

# Demo day; a window that ends on a month boundary (yesterday = 30 Nov); a window that crosses New Year.
AS_OFS = [date(2026, 12, 6), date(2026, 12, 1), date(2027, 1, 3)]
DAYS = 30


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return catalog_from_scenario()


def _roles(catalog: Catalog) -> dict[str, str]:
    return {a["id"]: a["role"] for c in catalog["meta"]["campaigns"] for a in c["adsets"]}


def _culprits(catalog: Catalog) -> list[dict]:
    return [a for c in catalog["meta"]["campaigns"] for a in c["adsets"] if a["role"] == "culprit"]


def _sum_roas(rows: list[dict]) -> float:
    return sum(r["revenue"] for r in rows) / sum(r["spend"] for r in rows)


def _on(rows: list[dict], day: date) -> list[dict]:
    return [r for r in rows if r["date"] == day.isoformat()]


@pytest.fixture(scope="module", params=AS_OFS, ids=[d.isoformat() for d in AS_OFS])
def generated(request, catalog) -> tuple[date, list[dict]]:
    return request.param, generate_rows(catalog, request.param, days=DAYS, seed=7)


# ---------------------------------------------------------------- shape


def test_dates_cover_window_and_never_include_as_of(generated, catalog):
    as_of, rows = generated
    expected = {(as_of - timedelta(days=k)).isoformat() for k in range(1, DAYS + 1)}
    assert {r["date"] for r in rows} == expected
    assert as_of.isoformat() not in {r["date"] for r in rows}
    assert len(rows) == DAYS * len(_roles(catalog))


def test_rows_match_the_table_schema(generated):
    _, rows = generated
    for r in rows:
        assert tuple(r) == PERF_TABLE.column_names
        assert r["currency"] == "INR"
        assert isinstance(r["impressions"], int) and isinstance(r["clicks"], int) and isinstance(r["purchases"], int)
        assert round(r["spend"], 2) == r["spend"] and round(r["revenue"], 2) == r["revenue"]
        assert r["platform"] == "meta" and r["creative_id"]


def test_one_row_per_object_per_day(generated):
    _, rows = generated
    keys = [(r["date"], r["platform"], r["adset_id"]) for r in rows]
    assert len(keys) == len(set(keys))


# ---------------------------------------------------------------- the story


def test_culprits_before_on_and_after_the_switch(generated, catalog):
    as_of, rows = generated
    for adset in _culprits(catalog):
        own = {r["date"]: r for r in rows if r["adset_id"] == adset["id"]}
        for offset in range(3, DAYS + 1):
            r = own[(as_of - timedelta(days=offset)).isoformat()]
            assert r["creative_id"] == adset["prev_creative"] == "WS-VID-04"
            assert 2.9 <= r["revenue"] / r["spend"] <= 3.3, (offset, r)
        switch_day = own[(as_of - timedelta(days=2)).isoformat()]
        assert switch_day["creative_id"] == "WS-VID-07"
        assert 1.4 <= switch_day["revenue"] / switch_day["spend"] <= 1.8
        yesterday = own[(as_of - timedelta(days=1)).isoformat()]
        assert yesterday["creative_id"] == "WS-VID-07"
        assert 0.65 <= yesterday["revenue"] / yesterday["spend"] <= 0.75


def test_culprits_yesterday_combined(generated, catalog):
    as_of, rows = generated
    ids = {a["id"] for a in _culprits(catalog)}
    assert len(ids) == 3
    yesterday = [r for r in _on(rows, as_of - timedelta(days=1)) if r["adset_id"] in ids]
    assert 46_000 <= sum(r["spend"] for r in yesterday) <= 50_000
    assert 0.65 <= _sum_roas(yesterday) <= 0.75


def test_year_end_sale_campaign_roas(generated):
    as_of, rows = generated
    ds = [r for r in rows if r["campaign_name"] == "Wedding Season Sale"]
    assert 1.5 <= _sum_roas(_on(ds, as_of - timedelta(days=1))) <= 1.9
    baseline = [r for k in range(2, 9) for r in _on(ds, as_of - timedelta(days=k))]  # as_of-8 .. as_of-2
    assert 2.9 <= _sum_roas(baseline) <= 3.3


def test_healthy_objects_are_stable(generated, catalog):
    as_of, rows = generated
    roles = _roles(catalog)
    by_obj: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_obj[r["adset_id"]].append(r)
    healthy = [i for i, role in roles.items() if role == "healthy"]
    assert len(healthy) == 35  # 5 in the first two campaigns + 30 in the six joined since (2 added on 12 Dec)
    dips = {str(c["id"]): [(int(e["to_offset"]), int(e["from_offset"])) for e in c.get("events") or ()]
            for c in catalog["meta"]["campaigns"]}  # Hair Care's one-off pixel outage, 26-27 days ago
    for obj_id in healthy:
        own = [r for r in by_obj[obj_id]
               if not any(lo <= (as_of - date.fromisoformat(r["date"])).days <= hi for lo, hi in dips.get(r["campaign_id"], []))]
        overall = _sum_roas(own)
        for r in own:
            assert abs(r["revenue"] / r["spend"] / overall - 1) <= 0.10, r
        baseline = [r for r in own if as_of - timedelta(days=8) <= date.fromisoformat(r["date"]) <= as_of - timedelta(days=2)]
        yesterday = _on(own, as_of - timedelta(days=1))
        assert abs(_sum_roas(yesterday) / _sum_roas(baseline) - 1) <= 0.10


def test_weak_stable_is_consistently_below_its_campaign_and_did_not_drop(generated, catalog):
    as_of, rows = generated
    weak = [i for i, role in _roles(catalog).items() if role == "weak_stable"]
    assert len(weak) == 2  # ao_adv, hc_open (bc_tier2 is low but healthy: it sits too close to the 0.65 floor)
    for obj_id in weak:
        own = [r for r in rows if r["adset_id"] == obj_id]
        campaign = [r for r in rows if r["campaign_id"] == own[0]["campaign_id"]]
        for k in range(1, DAYS + 1):
            day = as_of - timedelta(days=k)
            ratio = _sum_roas(_on(own, day)) / _sum_roas(_on(campaign, day))
            assert 0.65 <= ratio <= 0.85, (obj_id, day, ratio)
        baseline = [r for r in own if as_of - timedelta(days=8) <= date.fromisoformat(r["date"]) <= as_of - timedelta(days=2)]
        assert abs(_sum_roas(_on(own, as_of - timedelta(days=1))) / _sum_roas(baseline) - 1) <= 0.10


def test_festive_ramp_lifts_year_end_delivery(generated):
    as_of, rows = generated
    ds = [r for r in rows if r["campaign_name"] == "Wedding Season Sale" and "Video 07" not in r["adset_name"]]
    first_week = sum(r["spend"] for k in range(DAYS - 6, DAYS + 1) for r in _on(ds, as_of - timedelta(days=k)))
    last_week = sum(r["spend"] for k in range(1, 8) for r in _on(ds, as_of - timedelta(days=k)))
    assert last_week > first_week * 1.1


# ---------------------------------------------------------------- plausibility


def test_spend_never_exceeds_125_percent_of_budget(generated, catalog):
    _, rows = generated
    budget = {a["id"]: a["daily_budget_minor"] / 100 for c in catalog["meta"]["campaigns"] for a in c["adsets"]}
    for r in rows:
        assert 0 < r["spend"] <= 1.25 * budget[r["adset_id"]]


def test_funnel_ratios_are_plausible(generated):
    _, rows = generated
    for r in rows:
        assert r["impressions"] > r["clicks"] > r["purchases"] > 0
        assert 0.008 <= r["clicks"] / r["impressions"] <= 0.025, r
        assert 0.01 <= r["purchases"] / r["clicks"] <= 0.04, r
        assert 1100 <= r["revenue"] / r["purchases"] <= 1600, r


# ---------------------------------------------------------------- determinism


def test_same_inputs_same_rows(catalog):
    a = generate_rows(catalog, AS_OFS[0])
    b = generate_rows(copy.deepcopy(catalog), AS_OFS[0])
    assert a == b


def test_seed_and_ids_change_the_numbers(catalog):
    base = generate_rows(catalog, AS_OFS[0], seed=7)
    assert generate_rows(catalog, AS_OFS[0], seed=8) != base
    renamed = copy.deepcopy(catalog)
    renamed["meta"]["campaigns"][0]["adsets"][3]["id"] = "999"
    changed = generate_rows(renamed, AS_OFS[0], seed=7)
    assert [r["spend"] for r in changed if r["adset_id"] == "999"] != [
        r["spend"] for r in base if r["adset_name"] == "WS | Retargeting 30d | Carousel 03"
    ]


def test_story_holds_for_a_seeded_catalog_with_other_ids(tmp_path, catalog):
    seeded = copy.deepcopy(catalog)
    for i, c in enumerate(seeded["meta"]["campaigns"]):
        c["id"] = f"23850000000000{i}"
        for j, a in enumerate(c["adsets"]):
            a["id"] = f"2385000000001{i}{j}"
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(seeded))
    as_of = AS_OFS[0]
    rows = generate_rows(load_catalog(path), as_of)
    ds = [r for r in rows if r["campaign_name"] == "Wedding Season Sale"]
    assert 1.5 <= _sum_roas(_on(ds, as_of - timedelta(days=1))) <= 1.9


def test_days_must_be_positive(catalog):
    with pytest.raises(ValueError):
        generate_rows(catalog, AS_OFS[0], days=0)


# ---------------------------------------------------------------- catalog


def test_scenario_catalog_has_stable_unique_numeric_ids(catalog):
    again = catalog_from_scenario()
    ids = [a["id"] for c in catalog["meta"]["campaigns"] for a in c["adsets"]]
    ids += [c["id"] for c in catalog["meta"]["campaigns"]]
    assert len(ids) == len(set(ids)) == 50  # 42 ad sets + 8 campaigns
    assert all(i.isdigit() for i in ids)
    assert again["meta"] == catalog["meta"]
    ds_w = catalog["meta"]["campaigns"][0]["adsets"][0]
    assert ds_w["daily_budget_minor"] == 1_600_000 and ds_w["prev_creative"] == "WS-VID-04"
    assert "prev_creative" not in catalog["meta"]["campaigns"][0]["adsets"][3]


def test_load_catalog_rejects_missing_fields(tmp_path, catalog):
    broken = copy.deepcopy(catalog)
    del broken["meta"]["campaigns"][0]["adsets"][0]["daily_budget_minor"]
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(broken))
    with pytest.raises(CatalogError, match="daily_budget_minor"):
        load_catalog(path)
    with pytest.raises(FileNotFoundError):
        load_catalog(tmp_path / "missing.json")


def test_rename_from_diwali_keeps_every_number(catalog):
    """The Diwali Sale -> Wedding Season Sale rename changed names only: a catalog still carrying the old names (one
    seeded before the rename) simulates exactly the same numbers."""
    old = copy.deepcopy(catalog)
    old_names = {"Wedding Season Sale": "Diwali Sale"}
    for c in old["meta"]["campaigns"]:
        c["name"] = old_names.get(c["name"], c["name"])
        for a in c["adsets"]:
            a["name"] = a["name"].replace("WS | ", "DS | ")
            for k in ("creative", "prev_creative"):
                if k in a:
                    a[k] = a[k].replace("YE-", "DIW-")
    numbers = ("spend", "revenue", "impressions", "clicks", "purchases")
    for as_of in AS_OFS:
        new_rows, old_rows = generate_rows(catalog, as_of), generate_rows(old, as_of)
        assert [[r[k] for k in numbers] for r in new_rows] == [[r[k] for k in numbers] for r in old_rows]


# ---------------------------------------------------------------- the newer roles


def _by_key(catalog: Catalog, key: str) -> dict:
    return next(a for c in catalog["meta"]["campaigns"] for a in c["adsets"] if a["key"] == key)


def test_fatiguing_ad_set_decays_over_the_last_three_weeks_only(generated, catalog):
    as_of, rows = generated
    ks = _by_key(catalog, "ks_viewers")
    assert ks["role"] == "fatiguing"
    own = {(as_of - date.fromisoformat(r["date"])).days: r for r in rows if r["adset_id"] == ks["id"]}
    def roas(lo: int, hi: int) -> float:
        return _sum_roas([own[k] for k in range(lo, hi + 1)])
    def ctr(lo: int, hi: int) -> float:
        return sum(own[k]["clicks"] for k in range(lo, hi + 1)) / sum(own[k]["impressions"] for k in range(lo, hi + 1))
    assert abs(roas(22, 30) / 3.0 - 1) <= 0.04  # before the window: its base ROAS
    assert 0.5 <= own[1]["revenue"] / own[1]["spend"] / 3.0 <= 0.6  # x0.55 yesterday
    assert roas(1, 7) / roas(15, 21) <= 0.75 and ctr(1, 7) / ctr(15, 21) <= 0.82


def test_capped_ad_set_spends_its_whole_budget_with_no_festive_ramp(generated, catalog):
    _, rows = generated
    bc = _by_key(catalog, "bc_past")
    assert bc["role"] == "capped"
    budget = bc["daily_budget_minor"] / 100
    own = [r for r in rows if r["adset_id"] == bc["id"]]
    assert all(0.97 <= r["spend"] / budget <= 1.01 for r in own)
    assert 4.6 <= _sum_roas(own) <= 5.2
