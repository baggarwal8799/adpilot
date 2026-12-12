"""The v2 analytics (drill-down, breakdowns, fatigue, capped winners, findings, fix plan, brief) on hand-built rows,
so every expected number below can be checked with a pencil."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from adpilot import analytics as an

END = date(2026, 12, 3)


def day(offset: int) -> str:
    """END - offset as an ISO date (offset 0 = END, the 'yesterday' of these tests)."""
    return (END - timedelta(days=offset)).isoformat()


def adset_row(offset: int, adset: str, spend: float, revenue: float, *, campaign: str = "c1",
              campaign_name: str = "Camp One", creative: str = "XX-VID-01", impressions: int = 10_000,
              clicks: int = 100, purchases: int = 10) -> dict:
    return {"date": day(offset), "platform": "meta", "account_id": "act_1", "campaign_id": campaign,
            "campaign_name": campaign_name, "adset_id": adset, "adset_name": f"AS {adset}", "creative_id": creative,
            "spend": spend, "impressions": impressions, "clicks": clicks, "purchases": purchases, "revenue": revenue,
            "currency": "INR"}


def ad_row(offset: int, ad: str, spend: float, revenue: float, *, adset: str = "a1", impressions: int = 10_000,
           reach: int = 8_000, clicks: int = 100, creative: str | None = None, campaign: str = "c1") -> dict:
    creative = creative or f"XX-VID-{ad}"
    return {"date": day(offset), "account_id": "act_1", "campaign_id": campaign, "campaign_name": "Camp One",
            "adset_id": adset, "adset_name": f"AS {adset}", "ad_id": f"ad-{adset}-{ad}", "ad_name": f"Video {ad}",
            "creative_id": creative, "format": "video", "spend": spend, "impressions": impressions, "reach": reach,
            "clicks": clicks, "purchases": 1, "revenue": revenue, "currency": "INR"}


def bd_row(offset: int, adset: str, dimension: str, value: str, spend: float, revenue: float, *,
           campaign: str = "c1") -> dict:
    return {"date": day(offset), "account_id": "act_1", "campaign_id": campaign, "campaign_name": "Camp One",
            "adset_id": adset, "adset_name": f"AS {adset}", "dimension": dimension, "value": value, "spend": spend,
            "impressions": 1000, "clicks": 10, "purchases": 1, "revenue": revenue, "currency": "INR"}


# ---------------------------------------------------------------- periods and drill-down

def test_previous_period_is_the_same_length_just_before():
    assert an.previous_period(date(2026, 12, 1), date(2026, 12, 7)) == (date(2026, 11, 24), date(2026, 11, 30))
    assert an.previous_period(END, END) == (END - timedelta(days=1), END - timedelta(days=1))


def test_compare_periods_by_ad_set_sorts_by_spend_and_computes_changes():
    rows = [adset_row(0, "a1", 1000, 3000, creative="XX-VID-02"), adset_row(1, "a1", 1000, 1000),
            adset_row(0, "a2", 3000, 3000), adset_row(1, "a2", 1500, 3000),
            adset_row(5, "a2", 999, 999)]  # outside both periods: ignored
    cur, prev = (END, END), (END - timedelta(days=1),) * 2
    lines = an.compare_periods(rows, "adset", cur, prev)
    assert [x["id"] for x in lines] == ["a2", "a1"]
    a2, a1 = lines
    assert a2["now"]["spend"] == 3000 and a2["before"]["spend"] == 1500
    assert a2["roas_change_pct"] == -50.0 and a2["spend_change_pct"] == 100.0 and a2["share_of_spend_pct"] == 75.0
    assert a1["roas_change_pct"] == 200.0 and a1["creative_id"] == "XX-VID-02" and a1["parent"] == "Camp One"
    assert a1["frequency"] is None  # only ads have a frequency


def test_compare_periods_by_ad_gives_frequency_from_reach():
    rows = [ad_row(0, "07", 800, 400, impressions=9000, reach=3000), ad_row(1, "07", 800, 1600, impressions=4000,
                                                                              reach=2000)]
    (line,) = an.compare_periods(rows, "ad", (END, END), (END - timedelta(days=1),) * 2)
    assert (line["name"], line["parent"], line["format"]) == ("Video 07", "AS a1", "video")
    assert (line["frequency"], line["frequency_before"]) == (3.0, 2.0)
    assert line["now"]["roas"] == 0.5 and line["before"]["roas"] == 2.0


# ---------------------------------------------------------------- breakdowns

def _slices(spec: dict[str, tuple[float, float]], days: int = 14, adset: str = "a1", dimension: str = "placement"):
    """Daily rows for `days` days: value -> (spend per day, ROAS)."""
    return [bd_row(d, adset, dimension, v, s, s * roas) for d in range(days) for v, (s, roas) in spec.items()]


def test_a_leak_is_big_and_far_below_the_rest():
    rows = _slices({"feed": (5000, 3.0), "reels": (2000, 3.0), "audience_network": (3000, 0.75)})
    r = an.breakdown_skew(rows, "placement", END - timedelta(days=13), END)
    assert r["leaks"] == ["audience_network"] and r["strong"] == [] and not r["concentrated"]
    an_line = next(v for v in r["values"] if v["value"] == "audience_network")
    assert an_line["label"] == "Audience Network" and an_line["share_of_spend_pct"] == 30.0
    assert (an_line["roas"], an_line["rest_roas"], an_line["roas_vs_rest"]) == (0.75, 3.0, 0.25)
    # per day: 3,000 x 3.0 x 0.7 - 2,250 = 4,050
    assert an_line["impact_inr_per_day"] == 4050.0 and an_line["flag"] == "leak"
    assert [v["value"] for v in r["values"]] == ["feed", "audience_network", "reels"]  # spend desc


def test_strong_is_judged_against_the_rest_without_the_leaks():
    # B vs A alone is 1.3x (not strong); B vs A + the leak would be 1.8x (strong if the leak were counted).
    rows = _slices({"25-34": (5000, 2.0), "35-44": (2000, 2.6), "45-54": (3000, 0.5)}, dimension="age")
    r = an.breakdown_skew(rows, "age", END - timedelta(days=13), END)
    assert r["leaks"] == ["45-54"] and r["strong"] == []
    b = next(v for v in r["values"] if v["value"] == "35-44")
    assert (b["rest_roas"], b["roas_vs_rest"], b["flag"]) == (2.0, 1.3, None)


def test_strong_slice_and_spend_floor():
    rows = _slices({"mobile_app": (6000, 2.0), "desktop": (1000, 3.2), "mobile_web": (450, 0.2)}, dimension="device")
    r = an.breakdown_skew(rows, "device", END - timedelta(days=13), END)
    # mobile_web is 6% of spend and under ₹500 a day: never a leak however bad
    assert r["leaks"] == [] and r["strong"] == ["desktop"]
    desk = next(v for v in r["values"] if v["value"] == "desktop")
    assert desk["flag"] == "strong" and desk["impact_inr_per_day"] is None


def test_concentrated_spend_flags_nothing():
    rows = _slices({"Delhi": (9700, 3.0), "Kerala": (300, 0.1)}, dimension="region")
    r = an.breakdown_skew(rows, "region", END - timedelta(days=13), END)
    assert r["concentrated"] and r["leaks"] == [] and r["strong"] == []


# ---------------------------------------------------------------- fatigue

def _fatigue_rows(ad: str, *, tired: bool) -> list[dict]:
    rows = []
    for d in range(21):  # d = 20 is the first day of the window, d = 0 the last
        t = (20 - d) / 20 if tired else 0.0
        reach = 2000
        impressions = int(reach * (1.4 + 2.8 * t))  # frequency 1.4 -> 4.2
        clicks = int(impressions * 0.02 * (1 - 0.45 * t))
        rows.append(ad_row(d, ad, 3000, 3000 * 3.0 * (1 - 0.55 * t), impressions=impressions, reach=reach,
                           clicks=clicks))
    return rows


def test_creative_fatigue_finds_the_tired_ad_only_with_its_impact():
    rows = _fatigue_rows("41", tired=True) + _fatigue_rows("42", tired=False)
    (f,) = an.creative_fatigue(rows, END)
    assert f["ad_name"] == "Video 41" and f["adset_name"] == "AS a1"
    first, last = f["first_week"]["roas"], f["last_week"]["roas"]
    assert first > last and f["last_week"]["frequency"] >= 2.0
    assert f["frequency_change_pct"] > 40 and f["ctr_change_pct"] < -20 and f["roas_change_pct"] < -20
    # impact = last-week daily spend x (first-week ROAS x 0.7 - last-week ROAS), from the unrounded week sums
    def week(ds):
        return sum(3000 * 3.0 * (1 - 0.55 * (20 - d) / 20) for d in ds) / (3000 * 7)

    expected = 3000 * (week(range(14, 21)) * 0.7 - week(range(7)))
    assert f["impact_inr_per_day"] == pytest.approx(expected, abs=0.01)
    assert f["impact_formula"].startswith("last-week daily spend x (first-week ROAS x 0.7 - last-week ROAS) = ₹3,000")


def test_fatigue_needs_enough_days_and_spend():
    rows = [r for r in _fatigue_rows("41", tired=True) if date.fromisoformat(r["date"]) > END - timedelta(days=13)]
    assert an.creative_fatigue(rows, END) == []  # only 13 days of spend
    small = [{**r, "spend": 400.0, "revenue": r["revenue"] * 400 / 3000} for r in _fatigue_rows("41", tired=True)]
    assert an.creative_fatigue(small, END) == []


# ---------------------------------------------------------------- capped winners

def test_budget_capped_winner_needs_full_spend_every_day_and_a_high_roas():
    rows = []
    for d in range(7):
        rows += [adset_row(d, "win", 7920, 7920 * 4.9), adset_row(d, "big", 20000, 20000),
                 adset_row(d, "dip", 2000 if d else 1700, 10000)]  # one day at 85%
    rows.append(adset_row(0, "short", 5000, 30000))  # one day only
    budgets = {"win": 8000.0, "big": 40000.0, "dip": 2000.0, "short": 5000.0}
    (w,) = an.budget_capped_winners(rows, budgets, END)
    assert w["adset_id"] == "win" and w["utilisation_pct"] == 99.0 and w["min_utilisation_pct"] == 99.0
    assert w["roas"] == 4.9 and w["daily_budget"] == 8000.0 and w["avg_daily_spend"] == 7920.0


def test_no_winner_when_roas_is_not_far_above_the_account():
    rows = [adset_row(d, "win", 7920, 7920 * 2.9) for d in range(7)]
    assert an.budget_capped_winners(rows, {"win": 8000.0}, END) == []  # below the 3.0 floor


# ---------------------------------------------------------------- findings, plan, brief

def test_breakdown_leaks_merge_per_campaign_dimension_and_flag():
    leak = {"feed": (5000, 3.0), "reels": (2000, 3.0), "audience_network": (3000, 0.75)}
    rows = _slices(leak, adset="a1") + _slices(leak, adset="a2")
    found = an.collect_findings(adset_rows=[], ad_rows=[], breakdown_rows={"placement": rows}, budgets_inr={},
                                statuses={}, end=END)
    (f,) = found
    assert f["kind"] == "placement_leak" and f["severity"] == "issue" and f["adset_ids"] == ["a1", "a2"]
    assert f["impact_inr_per_day"] == 8100.0  # 4,050 per ad set
    # "of the spend in the 2 ad sets where it leaks": the share is of those ad sets only, not of the campaign
    assert f["headline"] == ("Camp One: Audience Network took 30% of the spend in the 2 ad sets where it leaks, at ROAS "
                             "0.75 vs 3.00 for the rest")
    assert f["evidence"]["labels"] == ["Audience Network"]


def _finding(kind: str, impact: float | None, *, adsets: list[str], campaign: str = "Camp One",
             evidence: dict | None = None) -> an.Finding:
    sev = "opportunity" if kind in ("capped_winner", "strong_segment") else "issue"
    return {"kind": kind, "severity": sev, "campaign_id": campaign, "campaign_name": campaign, "adset_ids": adsets,
            "adset_names": [f"AS {a}" for a in adsets], "headline": f"{kind} in {campaign}",
            "impact_inr_per_day": impact, "impact_formula": None if impact is None else "f", "evidence": evidence or {}}


def _rows_7d(roas: dict[str, float]) -> list[dict]:
    return [adset_row(d, a, 1000, 1000 * r) for d in range(7) for a, r in roas.items()]


def _winner(budget: float = 8000.0, roas: float = 4.9) -> an.Finding:
    return _finding("capped_winner", 100.0, adsets=["win"], campaign="BC",
                    evidence={"roas": roas, "daily_budget": budget})


def test_shift_takes_from_a_skewed_ad_set_before_a_lower_roas_one():
    statuses = {a: "ACTIVE" for a in ("win", "skewed", "worst", "cause", "tired", "off")} | {"off": "PAUSED"}
    budgets = {"win": 8000.0, "skewed": 11000.0, "worst": 9000.0, "cause": 9000.0, "tired": 9000.0, "off": 9000.0}
    roas = {"win": 4.9, "skewed": 1.85, "worst": 1.2, "cause": 0.5, "tired": 0.9, "off": 0.1}
    findings = [_winner(), _finding("audience_skew", 50.0, adsets=["skewed"], evidence={"labels": ["45-54"]}),
                _finding("creative_collapse", 900.0, adsets=["cause"],
                         evidence={"cause_money": {"cause": [1000.0, 400.0]}, "creative_label": "Video 07"}),
                _finding("creative_fatigue", 60.0, adsets=["tired"], evidence={"ad_name": "Creator 41"})]
    plan = an.plan_fixes(findings, _rows_7d(roas), budgets, statuses)
    shift = next(x for x in plan if x["kind"] == "shift_budget")
    # min(8,000 x 30%, 11,000 x 30%, 11,000 - 500) = 2,400
    assert shift["action"] == {"action": "SHIFT_BUDGET", "from_ad_set_id": "skewed", "to_ad_set_id": "win",
                               "amount_inr": 2400.0}
    assert shift["impact_inr_per_day"] == round(2400 * (4.9 * 0.7 - 1.85), 2) == 3792.0
    assert shift["impact_formula"].endswith("= ₹2,400 x (4.90 x 0.7 - 1.85)")
    assert shift["title"] == "Move ₹2,400 a day from AS skewed to AS win" and shift["status"] == "open"
    without_skew = an.plan_fixes([findings[0], findings[2], findings[3]], _rows_7d(roas), budgets, statuses)
    assert next(x for x in without_skew if x["kind"] == "shift_budget")["action"]["from_ad_set_id"] == "worst"


def test_shift_amount_respects_the_donor_floor_and_falls_back_to_a_raise():
    statuses, roas = {"win": "ACTIVE", "small": "ACTIVE"}, {"win": 4.9, "small": 1.0}
    (shift,) = an.plan_fixes([_winner()], _rows_7d(roas), {"win": 8000.0, "small": 700.0}, statuses)
    assert shift["action"]["amount_inr"] == 200.0  # min(2,400, 210, 700 - 500 = 200), whole hundreds
    (raise_,) = an.plan_fixes([_winner()], _rows_7d(roas), {"win": 8000.0, "small": 550.0}, statuses)
    assert raise_["kind"] == "raise_budget"
    assert raise_["action"] == {"action": "SET_BUDGET", "ad_set_ids": ["win"], "budget_change_pct": 30.0}
    assert raise_["impact_inr_per_day"] == round(2400 * (4.9 * 0.7 - 1), 2)
    (no_donor,) = an.plan_fixes([_winner()], _rows_7d({"win": 4.9, "ok": 4.0}), {"win": 8000.0, "ok": 9000.0},
                                {"win": "ACTIVE", "ok": "ACTIVE"})
    assert no_donor["kind"] == "raise_budget"  # 4.0 is not below 4.9 x 0.7


def test_pause_fix_only_for_active_causes_and_advice_is_honest():
    money = {"c1": [1000.0, 300.0], "c2": [2000.0, 500.0]}
    collapse = _finding("creative_collapse", 2200.0, adsets=["c1", "c2"],
                        evidence={"cause_money": money, "creative_label": "Video 07"})
    (pause,) = an.plan_fixes([collapse], [], {}, {"c1": "ACTIVE", "c2": "PAUSED"})
    assert pause["action"] == {"action": "PAUSE", "ad_set_ids": ["c1"]} and pause["impact_inr_per_day"] == 700.0
    assert pause["title"] == "Pause the 1 Camp One ad set running Video 07"
    assert an.plan_fixes([collapse], [], {}, {"c1": "PAUSED", "c2": "PAUSED"}) == []
    assert an.plan_fixes([collapse], [], {}, {}) == []  # live status unknown: nothing counts as ACTIVE
    leak = _finding("placement_leak", 6700.0, adsets=["a1"], evidence={"labels": ["Audience Network"]})
    (advice,) = an.plan_fixes([leak], [], {}, {})
    assert advice["kind"] == "advice" and not advice["actionable"] and advice["status"] == "advice"
    assert advice["advice"] == ("Exclude Audience Network in Ads Manager (placements). AdPilot changes only ad set "
                                "status and budgets.")


def test_plan_ranks_by_impact_then_kind_and_keeps_eight():
    findings = [_finding("strong_segment", None, adsets=["s"], evidence={"labels": ["desktop"]}),
                _finding("region_skew", 500.0, adsets=["r"], evidence={"labels": ["Uttar Pradesh"]}),
                _finding("placement_leak", 500.0, adsets=["p"], evidence={"labels": ["Audience Network"]})]
    findings += [_finding("audience_skew", 10.0 * i, adsets=[f"x{i}"], campaign=f"C{i}", evidence={"labels": ["65+"]})
                 for i in range(1, 8)]
    plan = an.plan_fixes(findings, [], {}, {})
    assert len(plan) == 8 and [x["fix_id"] for x in plan] == [f"F{i}" for i in range(1, 9)]
    assert [x["rank"] for x in plan] == list(range(1, 9))
    assert plan[0]["title"] == "Cut Audience Network in Camp One"  # 500 tie: placement before region
    assert plan[1]["title"] == "Lower bids for Uttar Pradesh in Camp One"
    assert all(x["impact_inr_per_day"] is not None for x in plan)  # the unestimated strong slice fell off the end


def test_morning_brief_lists_issues_opportunities_and_healthy_campaigns():
    rows = []
    for d in range(8):
        rows += [adset_row(d, "a1", 1000, 3000), adset_row(d, "b1", 1000, 2000, campaign="c2", campaign_name="Quiet")]
    findings = [_finding("placement_leak", 700.0, adsets=["a1"], evidence={"labels": ["Audience Network"]}),
                _winner()]
    fixes = an.plan_fixes(findings, rows, {}, {})
    b = an.morning_brief(findings, fixes, rows, END)
    assert b["day"] == END.isoformat() and b["baseline_start"] == day(7) and b["baseline_end"] == day(1)
    assert b["account"]["spend"] == 2000.0 and b["account"]["roas"] == 2.5 and b["account"]["roas_change_pct"] == 0.0
    # the plan ranks the raise (₹5,832 a day) above the leak (₹700), so the leak's fix is F2
    assert [i["kind"] for i in b["issues"]] == ["placement_leak"] and b["issues"][0]["fix_id"] == "F2"
    assert b["issues"][0]["rank"] == 1 and [o["kind"] for o in b["opportunities"]] == ["capped_winner"]
    assert b["opportunities"][0]["fix_id"] == "F1"
    assert b["healthy_campaigns"] == ["Quiet"]
    assert "Top issue: placement_leak in Camp One (about ₹700 a day, estimate)." in b["message"]
    assert b["message"].endswith("Nothing to fix in Quiet.")


def test_creative_split_shows_which_ad_took_the_money():
    rows = [ad_row(0, "04", 1000, 2400, creative="WS-VID-04"), ad_row(0, "07", 8500, 3400, creative="WS-VID-07"),
            ad_row(0, "07", 500, 100, creative="WS-VID-07", adset="other"), ad_row(1, "07", 99, 1, creative="WS-VID-07")]
    split = an.creative_split(rows, ["a1"], END)
    assert [(s["creative_id"], s["ad_label"], s["share_of_spend_pct"], s["roas"]) for s in split] == [
        ("WS-VID-07", "Video 07", 89.5, 0.4), ("WS-VID-04", "Video 04", 10.5, 2.4)]


# ---------------------------------------------------------------- review fixes, 12 Dec

def test_a_slice_with_spend_and_no_revenue_at_all_is_a_leak():
    """R2: its ratio to the rest is 0.0, which `or 1.0` read as 'no ratio' and so never flagged."""
    rows = _slices({"feed": (5000, 3.0), "reels": (2000, 3.0), "audience_network": (3000, 0.0)})
    r = an.breakdown_skew(rows, "placement", END - timedelta(days=13), END)
    an_line = next(v for v in r["values"] if v["value"] == "audience_network")
    assert r["leaks"] == ["audience_network"] and an_line["flag"] == "leak" and an_line["roas_vs_rest"] == 0.0
    assert an_line["impact_inr_per_day"] == 3000 * 3.0 * 0.7  # all of what it could earn elsewhere


def test_a_strong_slice_headline_compares_with_the_rest_without_the_leaks():
    """R8: the brief said 'vs <rest incl. the leak>', the breakdown flags it against the rest without the leaks."""
    rows = _slices({"feed": (5000, 2.0), "desktop_x": (1000, 4.0), "audience_network": (3000, 0.5)})
    r = an.breakdown_skew(rows, "placement", END - timedelta(days=13), END)
    assert r["strong"] == ["desktop_x"] and r["leaks"] == ["audience_network"]
    found = an.collect_findings(adset_rows=[], ad_rows=[], breakdown_rows={"placement": rows}, budgets_inr={},
                                statuses={}, end=END)
    strong = next(f for f in found if f["kind"] == "strong_segment")
    line = next(v for v in r["values"] if v["value"] == "desktop_x")
    assert strong["evidence"]["rest_roas"] == line["rest_roas"] == 2.0  # feed only, not feed + audience network
    assert "vs 2.00 for the rest" in strong["headline"] and "in the one ad set where it stands out" in strong["headline"]


def test_a_campaign_plan_uses_the_account_wide_donor_rules():
    """R4: planning only the winner's campaign forgot that another campaign's tired ad set is being refreshed, and took
    the money from it."""
    statuses = {a: "ACTIVE" for a in ("win", "tired", "other")}
    budgets = {"win": 8000.0, "tired": 9000.0, "other": 9000.0}
    roas = {"win": 4.9, "tired": 0.9, "other": 1.5}
    tired = _finding("creative_fatigue", 60.0, adsets=["tired"], campaign="OTHER", evidence={"ad_name": "Creator 41"})
    tired["campaign_id"] = "OTHER"
    findings = [_winner(), tired]
    (shift,) = an.plan_fixes(findings, _rows_7d(roas), budgets, statuses, campaign_ids=["BC"])
    assert shift["fix_id"] == "F1" and shift["action"]["from_ad_set_id"] == "other"
    account = an.plan_fixes(findings, _rows_7d(roas), budgets, statuses)
    assert next(x for x in account if x["kind"] == "shift_budget")["action"] == shift["action"]


def test_brief_quotes_the_fix_impact_and_formula_when_the_item_has_a_fix():
    """R1: the brief said about ₹5,815 a day for the capped winner (a 30% raise) while the plan's F3 moves ₹2,400
    for about ₹3,743: one change, two prices."""
    statuses = {"win": "ACTIVE", "donor": "ACTIVE"}
    findings = [_winner()]
    fixes = an.plan_fixes(findings, _rows_7d({"win": 4.9, "donor": 1.85}), {"win": 8000.0, "donor": 11000.0}, statuses)
    b = an.morning_brief(findings, fixes, [], END)
    (item,) = b["opportunities"]
    assert fixes[0]["kind"] == "shift_budget" and findings[0]["impact_inr_per_day"] != fixes[0]["impact_inr_per_day"]
    assert (item["impact_inr_per_day"], item["impact_formula"]) == (fixes[0]["impact_inr_per_day"],
                                                                    fixes[0]["impact_formula"])


def test_plan_takes_the_step_limit_and_floor_it_is_given():
    """R7: the plan used the 30% / ₹500 constants whatever the deployment's settings said."""
    statuses = {"win": "ACTIVE", "donor": "ACTIVE"}
    (shift,) = an.plan_fixes([_winner()], _rows_7d({"win": 4.9, "donor": 1.85}), {"win": 8000.0, "donor": 11000.0},
                             statuses, max_step_pct=20.0, floor_inr=1000.0)
    assert shift["action"]["amount_inr"] == 1600.0  # min(8,000 x 20%, 11,000 x 20%, 11,000 - 1,000)


@pytest.mark.parametrize("words", ["next week", "tomorrow", "agle hafte", "next 7 days", "next month"])
def test_future_periods_say_so(words):
    """Q5: 'next week' must reach the tool unchanged and be answered as the future, not as 'this week'."""
    with pytest.raises(an.PeriodError, match="in the future"):
        an.resolve_period(words, date(2026, 12, 4))
