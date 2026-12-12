"""The enlarged dataset: 180 days of history and background campaigns, realistic and harmless.

The story itself is pinned by test_dataset_invariants.py; this file checks the rows (size, plausibility, the
planned dip, a later launch), the reporting-only catalog merge, and that the tools never try to change a
reporting-only object on Meta.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.catalog import SCENARIO_PATH, Catalog, catalog_from_scenario, load_catalog, with_reporting_only
from adpilot.data.schema import PERF_TABLE
from adpilot.data.simulate import DEFAULT_DAYS, RAMP_DAYS, generate_dataset, generate_rows
from adpilot.data.store import PerformanceStore, load_sqlite
from adpilot.gate import ActionGate
from adpilot.tools import NOT_CONNECTED, AgentTools
from tests.fakes import FakePlatform, adset

AS_OF = date(2026, 12, 4)
SCENARIO = json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))
STORY = {"ds", "ao"}  # the demo's own campaigns; the others are stable background
# A reporting-only campaign (performance data only, never on Meta), added to a copy of the scenario.
BACKGROUND = {"key": "bg", "name": "Herbal Tea Evergreen", "objective": "OUTCOME_SALES", "adsets": [
    {"key": "bg_broad", "name": "HT | Broad 25-54 | Image 31", "daily_budget_inr": 3000, "creative": "HT-IMG-31",
     "role": "healthy"},
    {"key": "bg_lal", "name": "HT | Lookalike Tea Buyers | Reels 32", "daily_budget_inr": 2500, "creative": "HT-REL-32",
     "role": "healthy"}]}


@pytest.fixture(scope="module")
def full() -> Catalog:
    return with_reporting_only(catalog_from_scenario())


@pytest.fixture(scope="module")
def rows(full) -> list[dict]:
    return generate_rows(full, AS_OF)


@pytest.fixture
def bg_scenario(tmp_path) -> Path:
    """scenario.json plus one reporting-only background campaign."""
    scenario = copy.deepcopy(SCENARIO)
    scenario["reporting_only"] = {"meta": {"campaigns": [BACKGROUND]}}
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario), encoding="utf-8")
    return path


@pytest.fixture
def with_bg(bg_scenario) -> Catalog:
    return with_reporting_only(catalog_from_scenario(), bg_scenario)


def _roas(rs: list[dict]) -> float:
    return sum(r["revenue"] for r in rs) / sum(r["spend"] for r in rs)


def _offset(r: dict) -> int:
    return (AS_OF - date.fromisoformat(r["date"])).days


def _event_offsets(c: dict) -> set[int]:
    return {o for e in c.get("events", []) for o in range(e["to_offset"], e["from_offset"] + 1)}


# ---------------------------------------------------------------- size and shape


def test_dataset_is_6310_rows_over_180_days(full, rows):
    assert DEFAULT_DAYS == 180
    expected = sum(min(DEFAULT_DAYS, c.get("start_offset", DEFAULT_DAYS)) * len(c["adsets"])
                   for c in full["meta"]["campaigns"])
    assert len(rows) == expected == 6310
    assert {r["date"] for r in rows} == {(AS_OF - timedelta(days=k)).isoformat() for k in range(1, 181)}
    keys = [(r["date"], r["adset_id"]) for r in rows]
    assert len(keys) == len(set(keys))
    assert {r["platform"] for r in rows} == {"meta"}
    assert len(full["meta"]["campaigns"]) == 8 and len({r["campaign_id"] for r in rows}) == 8


def test_the_ad_and_breakdown_tables_have_their_expected_size(full):
    data = generate_dataset(full, AS_OF)
    assert len(data.adsets) == 6310
    assert 15_000 <= len(data.ads) <= 16_000
    assert len({r["ad_id"] for r in data.ads}) == 108
    per_day = len(data.breakdowns) / 35
    assert 1_000 <= per_day <= 1_100 and len(data.breakdowns) % 35 == 0


def test_every_row_is_plausible(full, rows):
    budget = {a["id"]: a["daily_budget_minor"] / 100 for c in full["meta"]["campaigns"] for a in c["adsets"]}
    for r in rows:
        assert tuple(r) == PERF_TABLE.column_names and r["currency"] == "INR"
        assert r["spend"] > 0 and r["impressions"] > r["clicks"] > r["purchases"] > 0
        assert 0.008 <= r["clicks"] / r["impressions"] <= 0.025, r
        assert 0.01 <= r["purchases"] / r["clicks"] <= 0.04, r
        assert 1100 <= r["revenue"] / r["purchases"] <= 1600, r
        assert r["spend"] <= 1.25 * budget[r["adset_id"]]


def test_background_objects_are_stable_outside_their_planned_dips(full, rows):
    for c in full["meta"]["campaigns"]:
        if c["key"] in STORY:
            continue
        dips = _event_offsets(c)
        normal = [r for r in rows if r["campaign_id"] == c["id"] and _offset(r) not in dips]
        for child in c["adsets"]:
            if child["role"] == "fatiguing":
                continue  # its decay is the story (test_dataset_ads, test_simulate)
            own = [r for r in normal if r["adset_id"] == child["id"]]
            overall = _roas(own)
            for r in own:
                assert abs(r["revenue"] / r["spend"] / overall - 1) <= 0.12, (child["name"], r)
            if child["role"] == "weak_stable":
                ratio = overall / _roas(normal)
                assert 0.6 <= ratio <= 0.85, (child["name"], ratio)


def test_planned_dips_happen_where_scenario_says_and_never_near_yesterday(full, rows):
    seen = 0
    for c in full["meta"]["campaigns"]:
        for e in c.get("events", []):
            seen += 1
            assert e["to_offset"] >= 9, c["name"]  # never yesterday, its 7-day baseline, or "last 7 days"
            own = [r for r in rows if r["campaign_id"] == c["id"]]
            dip = [r for r in own if e["to_offset"] <= _offset(r) <= e["from_offset"]]
            before = [r for r in own if e["from_offset"] < _offset(r) <= e["from_offset"] + 7]
            if "roas_factor" in e:
                assert _roas(dip) / _roas(before) == pytest.approx(e["roas_factor"], abs=0.08), c["name"]
            if "spend_factor" in e:
                ratio = (sum(r["spend"] for r in dip) / len({r["date"] for r in dip})) / (
                    sum(r["spend"] for r in before) / len({r["date"] for r in before}))
                assert ratio == pytest.approx(e["spend_factor"], abs=0.08), c["name"]
    assert seen == 1


@pytest.mark.parametrize("key, start", [("ks", 56), ("wb", 75)])
def test_a_later_launch_has_no_rows_before_it_started(full, rows, key, start):
    camp = next(c for c in full["meta"]["campaigns"] if c["key"] == key)
    offsets = {_offset(r) for r in rows if r["campaign_id"] == camp["id"]}
    assert camp["start_offset"] == start and offsets == set(range(1, start + 1))


@pytest.mark.parametrize("days", [31, 45, 90, 120])
def test_longer_history_only_adds_older_rows(full, days):
    recent = generate_rows(full, AS_OF, days=RAMP_DAYS)
    longer = generate_rows(full, AS_OF, days=days)
    start = (AS_OF - timedelta(days=RAMP_DAYS)).isoformat()
    assert [r for r in longer if r["date"] >= start] == recent


def test_festive_campaign_is_flat_before_the_ramp(full, rows):
    ws = [r for r in rows if r["campaign_name"] == "Wedding Season Sale" and "Video 07" not in r["adset_name"]]
    def spend(k: int) -> float:
        return sum(r["spend"] for r in ws if _offset(r) == k)
    early = [spend(k) for k in range(RAMP_DAYS + 1, DEFAULT_DAYS + 1)]
    assert max(early) / min(early) < 1.06  # pre-season: flat 80% of budget, only delivery noise
    assert spend(1) > 1.15 * (sum(early) / len(early))


# ---------------------------------------------------------------- the catalog merge


def test_the_shipped_scenario_has_no_reporting_only_campaigns(full):
    assert full == {**catalog_from_scenario(), "generated_at": full["generated_at"]}
    assert not any(c.get("reporting_only") for c in full["meta"]["campaigns"])


def test_with_reporting_only_appends_marked_campaigns_with_unique_placeholder_ids(bg_scenario):
    core = catalog_from_scenario()
    full = with_reporting_only(core, bg_scenario)
    assert core == catalog_from_scenario()  # the input is not modified
    n_meta = len(core["meta"]["campaigns"])
    assert full["meta"]["campaigns"][:n_meta] == core["meta"]["campaigns"]
    extra = full["meta"]["campaigns"][n_meta:]
    assert [c["key"] for c in extra] == ["bg"]
    for c in extra:
        assert c["reporting_only"] is True
        assert all(o["reporting_only"] is True for o in c["adsets"])
    camps = full["meta"]["campaigns"]
    ids = [c["id"] for c in camps] + [a["id"] for c in camps for a in c["adsets"]]
    assert len(ids) == len(set(ids)) and all(i.isdigit() for i in ids)
    assert with_reporting_only(full, bg_scenario) == full  # idempotent


def test_with_reporting_only_works_on_a_seeded_catalog_file(tmp_path, bg_scenario):
    seeded = catalog_from_scenario()
    seeded["meta"]["campaigns"][0]["id"] = "238500000000001"
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(seeded))
    full = with_reporting_only(load_catalog(path), bg_scenario)
    assert full["meta"]["campaigns"][0]["id"] == "238500000000001"
    assert sum(1 for c in full["meta"]["campaigns"] if c.get("reporting_only")) == 1
    path.write_text(json.dumps(full))
    assert load_catalog(path) == full  # the merged catalog still validates


def test_without_a_reporting_only_section_nothing_is_added(tmp_path):
    scenario = dict(SCENARIO)
    scenario.pop("reporting_only")
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario))
    core = catalog_from_scenario()
    assert with_reporting_only(core, path) == core
    assert with_reporting_only(core, tmp_path / "missing.json") == core


# ---------------------------------------------------------------- the tools never touch the platforms for them


async def _no_sleep(_):
    return None


def _tools(tmp_path, monkeypatch, cat: Catalog) -> tuple[AgentTools, FakePlatform]:
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    s = Settings()
    data = generate_dataset(cat, AS_OF)
    load_sqlite(data.adsets, s.sqlite_path, data.ads, data.breakdowns)
    seeded = catalog_from_scenario()
    meta = FakePlatform("meta", [adset(a["id"], a["name"], budget=a["daily_budget_minor"], campaign=c["id"])
                                 for c in seeded["meta"]["campaigns"] for a in c["adsets"]])
    plats = {"meta": meta}
    return AgentTools(s, PerformanceStore(s), plats, ActionGate(plats, AuditLog(s), s, sleep=_no_sleep), cat), meta


async def test_list_campaigns_marks_reporting_only(tmp_path, monkeypatch, with_bg):
    t, _ = _tools(tmp_path, monkeypatch, with_bg)
    r = await t.dispatch("list_campaigns", {})
    flagged = [c["name"] for c in r["campaigns"] if c.get("reporting_only")]
    assert flagged == ["Herbal Tea Evergreen"]
    assert [c["name"] for c in r["campaigns"][:4]] == ["Wedding Season Sale", "Always-on Prospecting", "Hair Care Evergreen",
                                                       "Catalog Remarketing"]
    assert r["campaigns"][-1]["name"] == "Herbal Tea Evergreen"  # reporting-only campaigns come last
    assert "reporting_only" in r["note"]


async def test_reporting_only_objects_are_never_sent_to_meta(tmp_path, monkeypatch, with_bg):
    t, meta = _tools(tmp_path, monkeypatch, with_bg)
    broad, lal = (a["name"] for a in BACKGROUND["adsets"])
    r = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [broad], "reason": "x"})
    assert not r["ok"] and "reporting data only" in r["error"] and broad in r["error"]
    r = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [lal], "reason": "x",
                                            "budget_change_pct": -10})
    assert not r["ok"] and "reporting data only" in r["error"]
    assert meta.calls == []
    # mixed with a seeded ad set: the seeded one is proposed, the other is listed as ignored
    r = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": ["Retargeting", broad], "reason": "x"})
    assert r["ok"] and [i["name"] for i in r["items"]] == ["WS | Retargeting 30d | Carousel 03"]
    assert any(broad in n for n in r["notes"])
    assert {c[1] for c in meta.calls} <= {a["id"] for c in catalog_from_scenario()["meta"]["campaigns"] for a in c["adsets"]}
    s = await t.dispatch("get_ad_set_status", {"ad_set_ids": [lal, "Retargeting"]})
    assert [(a["name"], a["status"]) for a in s["ad_sets"]] == [(lal, NOT_CONNECTED),
                                                               ("WS | Retargeting 30d | Carousel 03", "ACTIVE")]
    assert "not an error" in s["note"]


async def test_a_dip_day_diagnosis_is_harmless(tmp_path, monkeypatch, full):
    t, meta = _tools(tmp_path, monkeypatch, full)
    day = (AS_OF - timedelta(days=26)).isoformat()
    r = await t.dispatch("diagnose_roas_change", {"campaign": "Hair Care Evergreen", "day": day})
    assert r["ok"] and r["pattern"] == "market_wide", r
    assert r["recommended_actions"] == [] and "proposal" not in r
    assert meta.calls == []


async def test_a_reporting_only_culprit_is_explained_but_never_proposed(tmp_path, monkeypatch, full):
    """Not in the scenario (every reporting-only object is healthy yesterday), but if one ever dropped, the
    diagnosis must say it cannot be changed instead of reporting a platform error or creating a proposal."""
    cat = copy.deepcopy(full)
    hc = next(c for c in cat["meta"]["campaigns"] if c["key"] == "hc")
    hc["adsets"][0].update(role="culprit", prev_creative="HC-REL-20")
    hc["reporting_only"] = True  # Hair Care is seeded on Meta: mark it data-only here to cover the case
    for a in hc["adsets"]:
        a["reporting_only"] = True
    t, meta = _tools(tmp_path, monkeypatch, cat)
    r = await t.dispatch("diagnose_roas_change", {"campaign": "Hair Care Evergreen"})
    assert r["ok"] and r["pattern"] == "isolated"
    assert [a["current_status"] for a in r["recommended_actions"]] == [NOT_CONNECTED]
    assert "proposal" not in r and "reporting data only" in r["next_step"] and "live_status_error" not in r
    assert meta.calls == []


# ---------------------------------------------------------------- load_data


def test_load_data_builds_the_full_dataset_and_can_rebuild_the_original(tmp_path, monkeypatch):
    from scripts import load_data

    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    monkeypatch.setenv("CATALOG_PATH", str(tmp_path / "no-catalog.json"))
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "a.db"))
    assert load_data.main(["--out-dir", str(tmp_path)]) == 0
    sizes = {t: len((tmp_path / f"{t}.jsonl").read_text(encoding="utf-8").splitlines())
             for t in ("ad_performance_daily", "ad_daily", "breakdown_daily")}
    assert sizes["ad_performance_daily"] == 6310 and sizes["ad_daily"] > 15_000 and sizes["breakdown_daily"] > 35_000
    for t in sizes:
        assert json.loads((tmp_path / f"bq_schema_{t}.json").read_text())[0] == {"name": "date", "type": "DATE",
                                                                              "mode": "REQUIRED"}
    assert load_data.main(["--out-dir", str(tmp_path), "--days", "30", "--core-only"]) == 0
    original = [json.loads(x) for x in (tmp_path / "ad_performance_daily.jsonl").read_text(encoding="utf-8").splitlines()]
    newer = {"Hair Care Evergreen", "Catalog Remarketing", "Kumkumadi Serum Launch", "South India Expansion",
             "Winter Body Care", "Bestseller Combos"}
    original = [r for r in original if r["campaign_name"] not in newer]  # seeded on Meta since 5 Dec
    assert len(original) == 270
    # the exact rows of the dataset before it was enlarged (see test_dataset_invariants.CORE30_SHA)
    assert hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest() == (
        "fcb9ca81c05b178ad8b0245ee8866190c4e513a9cd9c558337449056edf67daa")


async def test_voice_e2e_platform_reset_skips_reporting_only(tmp_path, monkeypatch, bg_scenario):
    """scripts/voice_e2e.py resets every catalog object to ACTIVE between runs; it must not look up the
    reporting-only ones (they do not exist on the platform, the lookup would fail the whole reset)."""
    from adpilot import tools
    from adpilot.platforms import factory
    from scripts import voice_e2e

    monkeypatch.setattr(tools, "SCENARIO", bg_scenario)  # the catalog then lists a reporting-only campaign too

    seeded = catalog_from_scenario()
    meta = FakePlatform("meta", [adset(a["id"], a["name"], status="PAUSED", budget=a["daily_budget_minor"],
                                       campaign=c["id"]) for c in seeded["meta"]["campaigns"] for a in c["adsets"]])
    monkeypatch.setattr(factory, "make_platforms", lambda s: {"meta": meta})
    monkeypatch.setenv("CATALOG_PATH", str(tmp_path / "no-catalog.json"))
    monkeypatch.delenv("CATALOG_JSON", raising=False)
    await voice_e2e.reset_platforms()
    assert all(o.status == "ACTIVE" for o in meta.objects.values())
    touched = {c[1] for c in meta.calls}
    assert touched and touched <= set(meta.objects)
