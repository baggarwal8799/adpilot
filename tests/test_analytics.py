"""Analytics: exact numbers, the diagnosis on the demo story, every edge case, names, periods and money."""
from __future__ import annotations

import copy
from datetime import date, timedelta

import pytest

from adpilot.analytics import (
    PeriodError, account_overview, diagnose_roas_change, format_inr, pct, resolve_campaign, resolve_period,
    summarize,
)
from adpilot.data.catalog import Catalog, catalog_from_scenario
from adpilot.data.simulate import generate_rows

AS_OFS = [date(2026, 12, 6), date(2026, 12, 1), date(2027, 1, 3)]


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return catalog_from_scenario()


def _ids(catalog: Catalog, role: str) -> set[str]:
    out = {a["id"] for c in catalog["meta"]["campaigns"] for a in c["adsets"] if a["role"] == role}
    return out | {g["id"] for c in catalog["google_ads"]["campaigns"] for g in c["ad_groups"] if g["role"] == role}


def _campaign_id(catalog: Catalog, name: str) -> str:
    return next(c["id"] for p in ("meta", "google_ads") for c in catalog[p]["campaigns"] if c["name"] == name)


def _campaign_refs(catalog: Catalog) -> list[dict]:
    return [{"id": c["id"], "name": c["name"], "platform": p, **({"aliases": c["aliases"]} if c.get("aliases") else {})}
            for p in ("meta", "google_ads") for c in catalog[p]["campaigns"]]


# ---------------------------------------------------------------- money and percentages


@pytest.mark.parametrize("amount, expected", [
    (0, "₹0"),
    (-1500, "-₹1,500"),
    (-0.4, "₹0"),
    (0.5, "₹1"),
    (2.5, "₹3"),
    (999, "₹999"),
    (1000, "₹1,000"),
    (48000, "₹48,000"),
    (99999, "₹99,999"),
    (100000, "₹1,00,000"),
    (123456, "₹1,23,456"),
    (12345678.9, "₹1,23,45,679"),
])
def test_format_inr(amount, expected):
    assert format_inr(amount) == expected


@pytest.mark.parametrize("amount, expected", [
    (0, "₹0"),
    (999, "₹999"),
    (48000, "₹48,000"),
    (99999, "₹99,999"),
    (100000, "₹1 lakh"),
    (123456, "₹1.2 lakh"),
    (-150000, "-₹1.5 lakh"),
    (9999999, "₹1 crore"),
    (12345678.9, "₹1.2 crore"),
    (123456789012, "₹12,345.7 crore"),
])
def test_format_inr_spoken(amount, expected):
    assert format_inr(amount, spoken=True) == expected


def test_format_inr_with_paise():
    assert format_inr(12345678.9, decimals=2) == "₹1,23,45,678.90"
    assert format_inr(-0.005, decimals=2) == "-₹0.01"


@pytest.mark.parametrize("value, kwargs, expected", [
    (0.4567, {}, "45.7%"),
    (-0.12, {}, "-12.0%"),
    (None, {}, "n/a"),
    (0.05, {"signed": True}, "+5.0%"),
    (-0.0001, {}, "0.0%"),
    (1.0, {"digits": 0}, "100%"),
])
def test_pct(value, kwargs, expected):
    assert pct(value, **kwargs) == expected


# ---------------------------------------------------------------- campaign names


@pytest.mark.parametrize("query", [
    "Wedding Season Sale", "year end sale", "YEAR END SALE", "year-end", "year end", "yearend sale", "Year End Sale ka",
    "year end wala campaign", "the Wedding Season Sale campaign", "ईयर एंड सेल", "ईयर एंड",
])
def test_resolve_year_end_sale(catalog, query):
    result = resolve_campaign(query, _campaign_refs(catalog))
    assert result["match"] is not None, result
    assert result["match"]["name"] == "Wedding Season Sale" and result["match"]["platform"] == "meta"
    assert result["ambiguous"] is False


# Recorded voice clips (and buyers) still say the campaign's old name; the alias must find it under its new one.
@pytest.mark.parametrize("query", [
    "Diwali Sale", "diwali sale", "DIWALI SALE", "diwali", "Diwāli Sale", "दिवाली", "दिवाली सेल",
    "deewali sale", "Diwali Sale ka", "diwali wala campaign", "the Diwali Sale campaign", "diwaali sale",
])
def test_old_diwali_name_resolves_to_year_end_sale(catalog, query):
    result = resolve_campaign(query, _campaign_refs(catalog))
    assert result["match"] is not None, result
    assert result["match"]["name"] == "Wedding Season Sale" and result["match"]["platform"] == "meta"
    assert result["ambiguous"] is False


def test_alias_needs_to_be_declared():
    """Without an alias the old name finds nothing: the match comes from the alias, not from fuzzy matching."""
    refs = [{"id": "1", "name": "Wedding Season Sale", "platform": "meta"}]
    assert resolve_campaign("Diwali Sale", refs)["match"] is None
    refs[0]["aliases"] = ["Diwali Sale"]
    match = resolve_campaign("Diwali Sale", refs)["match"]
    assert match == {"id": "1", "name": "Wedding Season Sale", "platform": "meta", "score": 1.0}


@pytest.mark.parametrize("query, name", [
    ("gifting", "Search - Wedding Gifting"),
    ("wedding gifting", "Search - Wedding Gifting"),
    ("diwali gifting", "Search - Wedding Gifting"),
    ("Search Diwali Gifting", "Search - Wedding Gifting"),
    ("गिफ्टिंग", "Search - Wedding Gifting"),
    ("brand", "Search - Brand"),
    ("brand search", "Search - Brand"),
    ("always on", "Always-on Prospecting"),
    ("prospecting", "Always-on Prospecting"),
])
def test_resolve_other_campaigns(catalog, query, name):
    assert resolve_campaign(query, _campaign_refs(catalog))["match"]["name"] == name


@pytest.mark.parametrize("query", ["wedding", "year end", "diwali"])
def test_year_end_lists_the_other_year_end_campaign_as_a_candidate(catalog, query):
    result = resolve_campaign(query, _campaign_refs(catalog))
    assert [c["name"] for c in result["candidates"]] == ["Wedding Season Sale", "Search - Wedding Gifting"]
    assert result["match"]["name"] == "Wedding Season Sale"


def test_ambiguous_names_return_no_match(catalog):
    result = resolve_campaign("search", _campaign_refs(catalog))
    assert result["match"] is None and result["ambiguous"] is True
    assert {c["name"] for c in result["candidates"]} == {"Search - Brand", "Search - Wedding Gifting"}

    twins = [{"id": "1", "name": "Wedding Season Sale", "platform": "meta"},
             {"id": "2", "name": "Wedding Season Sale", "platform": "google_ads"}]
    result = resolve_campaign("wedding season sale", twins)
    assert result["match"] is None and result["ambiguous"] is True and len(result["candidates"]) == 2


@pytest.mark.parametrize("query", ["black friday", "", "   ", "campaign", "xyz123"])
def test_unknown_names_match_nothing(catalog, query):
    assert resolve_campaign(query, _campaign_refs(catalog)) == {"match": None, "candidates": [], "ambiguous": False}


def test_exact_campaign_id_matches(catalog):
    cid = _campaign_id(catalog, "Search - Brand")
    assert resolve_campaign(cid, _campaign_refs(catalog))["match"]["id"] == cid


# ---------------------------------------------------------------- periods

SUNDAY = date(2026, 12, 6)


@pytest.mark.parametrize("text, start, end", [
    ("yesterday", date(2026, 12, 5), date(2026, 12, 5)),
    ("kal", date(2026, 12, 5), date(2026, 12, 5)),
    ("कल", date(2026, 12, 5), date(2026, 12, 5)),
    ("Wedding Season Sale ka ROAS kal kyun gira?", date(2026, 12, 5), date(2026, 12, 5)),
    ("Diwali Sale ka ROAS kal kyun gira?", date(2026, 12, 5), date(2026, 12, 5)),
    ("day before yesterday", date(2026, 12, 4), date(2026, 12, 4)),
    ("parso", date(2026, 12, 4), date(2026, 12, 4)),
    ("last 7 days", date(2026, 11, 29), date(2026, 12, 5)),
    ("last_7_days", date(2026, 11, 29), date(2026, 12, 5)),
    ("past seven days", date(2026, 11, 29), date(2026, 12, 5)),
    ("pichle hafte", date(2026, 11, 29), date(2026, 12, 5)),
    ("पिछले हफ़्ते", date(2026, 11, 29), date(2026, 12, 5)),
    ("pichle 7 din", date(2026, 11, 29), date(2026, 12, 5)),
    ("last week", date(2026, 11, 23), date(2026, 11, 29)),
    ("this week", date(2026, 11, 30), date(2026, 12, 5)),
    ("last 30 days", date(2026, 11, 6), date(2026, 12, 5)),
    ("pichle 30 din", date(2026, 11, 6), date(2026, 12, 5)),
    ("2026-12-01", date(2026, 12, 1), date(2026, 12, 1)),
    ("from 2026-11-01 to 2026-11-07", date(2026, 11, 1), date(2026, 11, 7)),
])
def test_resolve_period(text, start, end):
    period = resolve_period(text, SUNDAY)
    assert (period.start, period.end) == (start, end)
    assert period.note is None


def test_period_labels_are_readable():
    assert resolve_period("yesterday", SUNDAY).label == "yesterday, 5 Dec 2026"
    assert resolve_period("last 7 days", SUNDAY).label == "last 7 days, 29 Nov to 5 Dec 2026"
    assert resolve_period("last week", date(2027, 1, 3)).label == "last week, 21 Dec to 27 Dec 2026"
    assert resolve_period("last 7 days", date(2027, 1, 3)).label == "last 7 days, 27 Dec 2026 to 2 Jan 2027"


@pytest.mark.parametrize("text", ["today", "aaj", "आज", "2026-12-06"])
def test_today_is_incomplete_so_yesterday_is_used(text):
    period = resolve_period(text, SUNDAY)
    assert (period.start, period.end) == (date(2026, 12, 5), date(2026, 12, 5))
    assert period.note and "not complete" in period.note


def test_this_week_on_a_monday_has_no_complete_day():
    period = resolve_period("this week", date(2026, 12, 7))
    assert (period.start, period.end) == (date(2026, 12, 6), date(2026, 12, 6)) and period.note


def test_range_ending_today_is_clipped_to_yesterday():
    period = resolve_period("2026-12-01 to 2026-12-06", SUNDAY)
    assert (period.start, period.end) == (date(2026, 12, 1), date(2026, 12, 5)) and period.note


def test_month_and_year_boundaries():
    assert resolve_period("yesterday", date(2026, 12, 1))[:2] == (date(2026, 11, 30), date(2026, 11, 30))
    assert resolve_period("yesterday", date(2027, 1, 1))[:2] == (date(2026, 12, 31), date(2026, 12, 31))
    start, end, _, _ = resolve_period("last 7 days", date(2027, 1, 3))
    assert (start, end) == (date(2026, 12, 27), date(2027, 1, 2))


@pytest.mark.parametrize("text, message", [
    ("2026-12-07", "future"),
    ("2026-12-01 to 2027-01-01", "future"),
    ("2026-12-05 to 2026-12-01", "after"),
    ("2026-13-01", "valid date"),
    ("2026-11-01 2026-11-02 2026-11-03", "one date"),
    ("last 0 days", "between"),
    ("next quarter", "could not understand"),
    ("", "could not understand"),
])
def test_bad_periods_are_rejected_clearly(text, message):
    with pytest.raises(PeriodError, match=message):
        resolve_period(text, SUNDAY)


# ---------------------------------------------------------------- summaries


def _row(day: date, adset: str, spend: float, revenue: float, *, campaign: str = "c1", creative: str | None = "CR-1",
         purchases: int | None = None, platform: str = "meta") -> dict:
    p = purchases if purchases is not None else round(revenue / 1300)
    clicks = max(p * 40, 0)
    return {
        "date": day.isoformat(), "platform": platform, "account_id": "act_1", "campaign_id": campaign,
        "campaign_name": f"Campaign {campaign}", "adset_id": adset, "adset_name": f"Ad set {adset}",
        "creative_id": creative, "spend": spend, "impressions": clicks * 80, "clicks": clicks, "purchases": p,
        "revenue": revenue, "currency": "INR",
    }


def test_summarize_is_exact_and_ignores_rows_outside_the_range():
    d = date(2026, 12, 5)
    rows = [_row(d, "a", 1000.10, 2600.00), _row(d, "b", 500.20, 1300.30),
            _row(d - timedelta(days=1), "a", 99999, 0)]
    s = summarize(rows, d, d)
    assert s["spend"] == 1500.30 and s["revenue"] == 3900.30
    assert s["roas"] == 2.6 and s["roas_label"] == "2.60"
    assert s["purchases"] == 3 and s["cpa"] == 500.10 and s["aov"] == 1300.10
    assert s["ctr_pct"] == 1.3 and s["cvr_pct"] == 2.5  # 1.25% rounds half up
    assert s["days"] == 1 and s["days_with_data"] == 1


def test_summarize_zero_spend_and_no_rows():
    d = date(2026, 12, 5)
    s = summarize([_row(d, "a", 0, 0, purchases=0)], d, d)
    assert s["roas"] is None and s["roas_label"] == "no spend"
    assert s["cpa"] is None and s["aov"] is None and s["cvr_pct"] is None and s["ctr_pct"] is None
    empty = summarize([], d - timedelta(days=6), d)
    assert empty["spend"] == 0 and empty["roas"] is None and empty["days"] == 7 and empty["days_with_data"] == 0


def test_summarize_zero_revenue_is_roas_zero_not_none():
    d = date(2026, 12, 5)
    s = summarize([_row(d, "a", 500, 0, purchases=0)], d, d)
    assert s["roas"] == 0.0 and s["roas_label"] == "0.00"


def test_account_overview_sorted_and_consistent(catalog):
    as_of = AS_OFS[0]
    rows = generate_rows(catalog, as_of)
    start, end = as_of - timedelta(days=7), as_of - timedelta(days=1)
    ov = account_overview(rows, start, end)
    assert [p["platform"] for p in ov["platforms"]] == ["meta", "google_ads"]
    spends = [c["spend"] for c in ov["campaigns"]]
    assert spends == sorted(spends, reverse=True) and len(spends) == 8  # 6 Meta + 2 Google
    assert ov["campaigns"][0]["campaign_name"] == "Wedding Season Sale"
    assert abs(sum(p["spend"] for p in ov["platforms"]) - ov["total"]["spend"]) < 0.011
    assert abs(sum(c["revenue"] for c in ov["campaigns"]) - ov["total"]["revenue"]) < 0.03
    assert ov["total"]["days_with_data"] == 7


# ---------------------------------------------------------------- diagnosis on the demo data


@pytest.fixture(scope="module", params=AS_OFS, ids=[d.isoformat() for d in AS_OFS])
def demo(request, catalog):
    as_of = request.param
    rows = generate_rows(catalog, as_of)
    yesterday = as_of - timedelta(days=1)
    return as_of, rows, diagnose_roas_change(rows, _campaign_id(catalog, "Wedding Season Sale"), yesterday)


def test_diagnosis_names_exactly_the_three_culprits(demo, catalog):
    _, _, d = demo
    culprits = _ids(catalog, "culprit")
    assert d["status"] == "ok" and d["pattern"] == "isolated" and d["confidence"] == "high"
    assert set(d["causes"]) == culprits
    assert [a["adset_id"] for a in d["ad_sets"][:3]] == d["causes"]  # ranked first, by shortfall
    assert {a["object_id"] for a in d["recommended_actions"]} == culprits
    assert all(a["action"] == "PAUSE" and a["platform"] == "meta" for a in d["recommended_actions"])
    assert set(d["not_the_cause"]) == {a["id"] for a in catalog["meta"]["campaigns"][0]["adsets"]} - culprits


def test_diagnosis_finds_the_shared_creative_and_switch_day(demo, catalog):
    as_of, _, d = demo
    shared = d["shared_creative"]
    assert shared["creative_id"] == "WS-VID-07"
    assert shared["switched_on"] == (as_of - timedelta(days=2)).isoformat()
    assert shared["all_switched_same_day"] is True
    assert shared["previous_creative_ids"] == ["WS-VID-04"]
    assert set(shared["adset_ids"]) == _ids(catalog, "culprit")
    assert shared["also_used_by_unaffected"] == []
    assert any("WS-VID-07" in line for line in d["explanation"])


def test_diagnosis_numbers(demo):
    _, _, d = demo
    assert 1.5 <= d["roas"] <= 1.9 and 2.9 <= d["baseline_roas"] <= 3.3
    assert d["roas_change_pct"] == pytest.approx((d["roas"] / d["baseline_roas"] - 1) * 100, abs=0.6)
    impact = d["cause_impact"]
    assert 46_000 <= impact["spend"] <= 50_000 and 0.65 <= impact["roas"] <= 0.75
    assert impact["net_loss"] == pytest.approx(impact["spend"] - impact["revenue"], abs=0.01)
    causes = [a for a in d["ad_sets"] if a["is_cause"]]
    assert impact["spend"] == pytest.approx(sum(a["spend"] for a in causes), abs=0.02)
    # Projected waste re-derived from the per-ad-set numbers (rounded inputs => small tolerance).
    waste = sum(a["spend"] * (1 - a["roas"] / a["baseline_roas"]) for a in causes)
    assert impact["projected_daily_waste"] == pytest.approx(waste, rel=0.01)
    assert sum(a["share_of_shortfall_pct"] for a in causes) >= 95
    assert d["rest_of_account"]["roas_change_pct"] > -10
    assert d["revenue_up_roas_down"] is False


def test_no_other_campaign_gets_a_recommendation(demo, catalog):
    as_of, rows, _ = demo
    for ref in _campaign_refs(catalog):
        if ref["name"] == "Wedding Season Sale":
            continue
        d = diagnose_roas_change(rows, ref["id"], as_of - timedelta(days=1))
        assert d["status"] == "ok" and d["pattern"] == "no_significant_drop"
        assert d["recommended_actions"] == [] and d["causes"] == []


def test_weak_stable_is_never_blamed_even_inside_the_dropping_campaign(catalog):
    moved = copy.deepcopy(catalog)
    weak = moved["meta"]["campaigns"][1]["adsets"].pop()
    assert weak["role"] == "weak_stable"
    moved["meta"]["campaigns"][0]["adsets"].append(weak)
    as_of = AS_OFS[0]
    d = diagnose_roas_change(generate_rows(moved, as_of), moved["meta"]["campaigns"][0]["id"], as_of - timedelta(days=1))
    finding = next(a for a in d["ad_sets"] if a["adset_id"] == weak["id"])
    assert finding["status"] == "stable" and finding["is_cause"] is False
    assert weak["id"] not in {a["object_id"] for a in d["recommended_actions"]}
    assert weak["id"] in d["not_the_cause"]
    assert set(d["causes"]) == _ids(catalog, "culprit")


# ---------------------------------------------------------------- diagnosis edge cases (hand-built rows)

TARGET = date(2026, 12, 5)


def _history(adsets: dict[str, tuple[float, float]], days: int = 7, campaign: str = "c1") -> list[dict]:
    """Baseline days where each ad set spends `spend` at `roas` every day."""
    return [_row(TARGET - timedelta(days=k), a, spend, round(spend * roas, 2), campaign=campaign)
            for k in range(1, days + 1) for a, (spend, roas) in adsets.items()]


def _control(campaign: str = "other", roas: float = 3.0) -> list[dict]:
    return [_row(TARGET - timedelta(days=k), "z", 1000, 1000 * roas, campaign=campaign) for k in range(0, 8)]


def test_unknown_campaign_and_no_data_for_the_day():
    rows = _history({"a": (1000, 3.0)})
    assert diagnose_roas_change(rows, "missing", TARGET)["status"] == "unknown_campaign"
    d = diagnose_roas_change(rows, "c1", TARGET)
    assert d["status"] == "no_data" and "4 Dec 2026" in d["message"]
    assert "pattern" not in d


def test_campaign_with_no_spend_on_the_day():
    rows = _history({"a": (1000, 3.0)}) + [_row(TARGET, "a", 0, 0, purchases=0)]
    d = diagnose_roas_change(rows, "c1", TARGET)
    assert d["status"] == "no_spend" and "spent nothing" in d["message"]


def test_campaign_with_no_baseline():
    d = diagnose_roas_change([_row(TARGET, "a", 1000, 3000)], "c1", TARGET)
    assert d["status"] == "no_baseline"


def test_single_ad_set_blamed_only_when_the_rest_of_the_account_held():
    rows = _history({"a": (1000, 3.0)}) + [_row(TARGET, "a", 1000, 900)]
    alone = diagnose_roas_change(rows, "c1", TARGET)
    assert alone["pattern"] == "single_ad_set" and alone["recommended_actions"] == []
    assert alone["confidence"] == "low"
    with_control = diagnose_roas_change(rows + _control(), "c1", TARGET)
    assert with_control["pattern"] == "single_ad_set" and with_control["causes"] == ["a"]
    assert with_control["confidence"] == "medium"
    assert [a["object_id"] for a in with_control["recommended_actions"]] == ["a"]


def test_all_ad_sets_dropped_equally_is_market_wide():
    rows = _history({"a": (1000, 3.0), "b": (1000, 3.0), "c": (1000, 3.0)})
    rows += [_row(TARGET, x, 1000, 1500) for x in "abc"]
    rows += _control(roas=3.0)[:-1] + [_row(TARGET, "z", 1000, 1500, campaign="other")]
    d = diagnose_roas_change(rows, "c1", TARGET)
    assert d["pattern"] == "market_wide"
    assert d["recommended_actions"] == [] and d["causes"] == [] and d["confidence"] is None
    assert d["roas_change_pct"] == -50.0
    assert any("rest of the account fell too" in line for line in d["explanation"])


def test_revenue_up_but_roas_down_because_spend_scaled():
    rows = _history({"a": (1000, 3.0), "b": (1000, 3.0)})
    rows += [_row(TARGET, "a", 2000, 4200), _row(TARGET, "b", 2000, 4200)]
    d = diagnose_roas_change(rows, "c1", TARGET)
    assert d["pattern"] == "spend_scaled" and d["recommended_actions"] == []
    assert d["revenue_up_roas_down"] is True
    assert d["spend_change_pct"] == 100.0 and d["revenue_change_pct"] == 40.0 and d["roas_change_pct"] == -30.0
    assert any("each rupee returned less" in line for line in d["explanation"])


def test_spend_shift_to_weaker_ad_sets_is_not_blamed_on_one():
    rows = _history({"strong": (1000, 4.0), "weak": (1000, 2.0)})
    rows += [_row(TARGET, "strong", 300, 1200), _row(TARGET, "weak", 1700, 3400)]
    d = diagnose_roas_change(rows, "c1", TARGET)
    assert d["roas"] == 2.3 and d["baseline_roas"] == 3.0
    assert d["pattern"] == "no_single_cause" and d["recommended_actions"] == []
    assert {a["status"] for a in d["ad_sets"]} == {"stable"}


def test_isolated_drop_without_shared_creative_and_a_paused_ad_set():
    rows = _history({"a": (1000, 3.0), "b": (1000, 3.0), "c": (1000, 3.0)})
    rows += [_row(TARGET, "a", 1000, 600, creative="CR-9"), _row(TARGET, "b", 1000, 3050),
             _row(TARGET, "c", 0, 0, purchases=0)]
    d = diagnose_roas_change(rows + _control(), "c1", TARGET)
    assert d["pattern"] == "isolated" and d["causes"] == ["a"]
    assert d["shared_creative"] is None  # one cause: nothing to group
    statuses = {a["adset_id"]: a["status"] for a in d["ad_sets"]}
    assert statuses == {"a": "dropped", "b": "stable", "c": "no_spend"}
    a = next(x for x in d["ad_sets"] if x["adset_id"] == "a")
    assert a["creative_switched_on"] == TARGET.isoformat() and a["baseline_creative_id"] == "CR-1"
    assert d["cause_impact"]["projected_daily_waste"] == 800.0  # 1000 x (1 - 0.6 / 3.0)
    assert d["cause_impact"]["revenue_shortfall"] == 2400.0
    assert d["confidence"] == "high"


def test_new_ad_set_is_not_blamed():
    rows = _history({"a": (1000, 3.0)}) + [_row(TARGET, "a", 1000, 3000), _row(TARGET, "new", 1000, 500)]
    d = diagnose_roas_change(rows, "c1", TARGET)
    new = next(x for x in d["ad_sets"] if x["adset_id"] == "new")
    assert new["status"] == "new" and new["baseline_roas"] is None and "new" not in d["causes"]


def test_roas_up_is_not_a_drop():
    rows = _history({"a": (1000, 3.0)}) + [_row(TARGET, "a", 1000, 4000)]
    d = diagnose_roas_change(rows, "c1", TARGET)
    assert d["pattern"] == "no_significant_drop" and d["roas_change_pct"] == 33.3
    assert "up 33.3%" in d["explanation"][0]


def test_baseline_days_must_be_positive():
    with pytest.raises(ValueError):
        diagnose_roas_change([], "c1", TARGET, baseline_days=0)
