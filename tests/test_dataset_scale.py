"""The enlarged dataset: 151 days of history plus reporting-only background campaigns, realistic and harmless.

The story itself is pinned by test_dataset_invariants.py; this file checks the new rows (size, plausibility,
the planned dips, a later launch), the reporting-only catalog merge, and that the tools never try to change a
reporting-only object on a platform.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections import defaultdict
from datetime import date, timedelta

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.catalog import SCENARIO_PATH, Catalog, catalog_from_scenario, load_catalog, with_reporting_only
from adpilot.data.schema import COLUMN_NAMES
from adpilot.data.simulate import DEFAULT_DAYS, RAMP_DAYS, generate_rows
from adpilot.data.store import PerformanceStore, load_sqlite
from adpilot.gate import ActionGate
from adpilot.tools import NOT_CONNECTED, AgentTools
from tests.fakes import FakePlatform, adset

AS_OF = date(2026, 12, 4)
SCENARIO = json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def full() -> Catalog:
    return with_reporting_only(catalog_from_scenario())


@pytest.fixture(scope="module")
def rows(full) -> list[dict]:
    return generate_rows(full, AS_OF)


def _campaigns(cat: Catalog) -> list[tuple[str, dict]]:
    return [(p, c) for p in ("meta", "google_ads") for c in cat[p]["campaigns"]]


def _children(platform: str, c: dict) -> list[dict]:
    return c["adsets"] if platform == "meta" else c["ad_groups"]


def _roas(rs: list[dict]) -> float:
    return sum(r["revenue"] for r in rs) / sum(r["spend"] for r in rs)


def _offset(r: dict) -> int:
    return (AS_OF - date.fromisoformat(r["date"])).days


def _event_offsets(c: dict) -> set[int]:
    return {o for e in c.get("events", []) for o in range(e["to_offset"], e["from_offset"] + 1)}


# ---------------------------------------------------------------- size and shape


def test_dataset_is_5000_rows_over_151_days(full, rows):
    assert DEFAULT_DAYS == 151
    expected = sum(min(DEFAULT_DAYS, c.get("start_offset", DEFAULT_DAYS)) * len(_children(p, c))
                   for p, c in _campaigns(full))
    assert len(rows) == expected == 5000
    assert {r["date"] for r in rows} == {(AS_OF - timedelta(days=k)).isoformat() for k in range(1, 152)}
    keys = [(r["date"], r["platform"], r["adset_id"]) for r in rows]
    assert len(keys) == len(set(keys))
    assert len(_campaigns(full)) == 12 and len({r["campaign_id"] for r in rows}) == 12


def test_every_row_is_plausible(full, rows):
    meta_budget = {a["id"]: a["daily_budget_minor"] / 100 for c in full["meta"]["campaigns"] for a in c["adsets"]}
    google_budget = {c["id"]: c["daily_budget_minor"] / 100 for c in full["google_ads"]["campaigns"]}
    google_spend: dict[tuple[str, str], float] = defaultdict(float)
    for r in rows:
        assert tuple(r) == COLUMN_NAMES and r["currency"] == "INR"
        assert r["spend"] > 0 and r["impressions"] > r["clicks"] > r["purchases"] > 0
        assert 0.008 <= r["clicks"] / r["impressions"] <= 0.025, r
        assert 0.01 <= r["purchases"] / r["clicks"] <= 0.04, r
        assert 1100 <= r["revenue"] / r["purchases"] <= 1600, r
        if r["platform"] == "meta":
            assert r["spend"] <= 1.25 * meta_budget[r["adset_id"]]
        else:
            google_spend[(r["date"], r["campaign_id"])] += r["spend"]
    assert all(s <= 1.25 * google_budget[cid] for (_, cid), s in google_spend.items())


def test_reporting_only_objects_are_stable_outside_their_planned_dips(full, rows):
    for p, c in _campaigns(full):
        if not c.get("reporting_only"):
            continue
        dips = _event_offsets(c)
        normal = [r for r in rows if r["campaign_id"] == c["id"] and _offset(r) not in dips]
        for child in _children(p, c):
            own = [r for r in normal if r["adset_id"] == child["id"]]
            overall = _roas(own)
            for r in own:
                assert abs(r["revenue"] / r["spend"] / overall - 1) <= 0.12, (child["name"], r)
            if child["role"] == "weak_stable":
                ratio = overall / _roas(normal)
                assert 0.6 <= ratio <= 0.85, (child["name"], ratio)


def test_planned_dips_happen_where_scenario_says_and_never_near_yesterday(full, rows):
    seen = 0
    for p, c in _campaigns(full):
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
    assert seen == 3


def test_a_later_launch_has_no_rows_before_it_started(full, rows):
    ks = next(c for c in full["meta"]["campaigns"] if c["key"] == "ks")
    offsets = {_offset(r) for r in rows if r["campaign_id"] == ks["id"]}
    assert offsets == set(range(1, ks["start_offset"] + 1))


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


def test_with_reporting_only_appends_marked_campaigns_with_unique_placeholder_ids():
    core = catalog_from_scenario()
    full = with_reporting_only(core)
    assert core == catalog_from_scenario()  # the input is not modified
    n_meta, n_google = len(core["meta"]["campaigns"]), len(core["google_ads"]["campaigns"])
    assert full["meta"]["campaigns"][:n_meta] == core["meta"]["campaigns"]
    assert full["google_ads"]["campaigns"][:n_google] == core["google_ads"]["campaigns"]
    extra = full["meta"]["campaigns"][n_meta:] + full["google_ads"]["campaigns"][n_google:]
    assert [c["key"] for c in extra] == [c["key"] for p in ("meta", "google_ads")
                                         for c in SCENARIO["reporting_only"].get(p, {}).get("campaigns", [])]
    for c in extra:
        assert c["reporting_only"] is True
        assert all(o["reporting_only"] is True for o in c.get("adsets", []) + c.get("ad_groups", []))
    ids = [c["id"] for _, c in _campaigns(full)] + [o["id"] for p, c in _campaigns(full) for o in _children(p, c)]
    assert len(ids) == len(set(ids)) and all(i.isdigit() for i in ids)
    assert with_reporting_only(full) == full  # idempotent


def test_with_reporting_only_works_on_a_seeded_catalog_file(tmp_path):
    seeded = catalog_from_scenario()
    seeded["meta"]["campaigns"][0]["id"] = "238500000000001"
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(seeded))
    full = with_reporting_only(load_catalog(path))
    assert full["meta"]["campaigns"][0]["id"] == "238500000000001"
    assert sum(1 for _, c in _campaigns(full) if c.get("reporting_only")) == 4  # the Google Ads ones (the Meta four were seeded on 5 Dec)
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


def _tools(tmp_path, monkeypatch, cat: Catalog) -> tuple[AgentTools, FakePlatform, FakePlatform]:
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    s = Settings()
    load_sqlite(generate_rows(cat, AS_OF), s.sqlite_path)
    seeded = catalog_from_scenario()
    meta = FakePlatform("meta", [adset(a["id"], a["name"], budget=a["daily_budget_minor"], campaign=c["id"])
                                 for c in seeded["meta"]["campaigns"] for a in c["adsets"]])
    gads = FakePlatform("google_ads", [adset(g["id"], g["name"], budget=None, campaign=c["id"], platform="google_ads")
                                       for c in seeded["google_ads"]["campaigns"] for g in c["ad_groups"]])
    plats = {"meta": meta, "google_ads": gads}
    return AgentTools(s, PerformanceStore(s), plats, ActionGate(plats, AuditLog(s), s, sleep=_no_sleep), cat), meta, gads


async def test_list_campaigns_marks_reporting_only(tmp_path, monkeypatch, full):
    t, *_ = _tools(tmp_path, monkeypatch, full)
    r = await t.dispatch("list_campaigns", {})
    flagged = [c["name"] for c in r["campaigns"] if c.get("reporting_only")]
    assert flagged == ["Shopping - Bestsellers", "Search - Generic Skincare", "Search - Competitors",
                       "Performance Max - Core Range"]
    assert [c["name"] for c in r["campaigns"][:4]] == ["Wedding Season Sale", "Always-on Prospecting", "Hair Care Evergreen",
                                                       "Catalog Remarketing"]
    assert "reporting_only" in r["note"]


async def test_reporting_only_objects_are_never_sent_to_a_platform(tmp_path, monkeypatch, full):
    t, meta, gads = _tools(tmp_path, monkeypatch, full)
    r = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": ["Competitor Terms"], "reason": "x"})
    assert not r["ok"] and "reporting data only" in r["error"] and "Competitor Terms" in r["error"]
    r = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": ["Face Serum"], "reason": "x",
                                            "budget_change_pct": -10})
    assert not r["ok"] and "reporting data only" in r["error"]
    assert meta.calls == [] and gads.calls == []
    # mixed with a seeded ad set: the seeded one is proposed, the other is listed as ignored
    r = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": ["Retargeting", "Competitor Terms"],
                                            "reason": "x"})
    assert r["ok"] and [i["name"] for i in r["items"]] == ["WS | Retargeting 30d | Carousel 03"]
    assert any("Competitor Terms" in n for n in r["notes"])
    assert {c[1] for c in meta.calls} <= {a["id"] for c in catalog_from_scenario()["meta"]["campaigns"] for a in c["adsets"]}
    s = await t.dispatch("get_ad_set_status", {"ad_set_ids": ["Hero SKUs", "Retargeting"]})
    assert [(a["name"], a["status"]) for a in s["ad_sets"]] == [("Hero SKUs", NOT_CONNECTED),
                                                               ("WS | Retargeting 30d | Carousel 03", "ACTIVE")]


async def test_a_dip_day_diagnosis_is_harmless(tmp_path, monkeypatch, full):
    t, meta, gads = _tools(tmp_path, monkeypatch, full)
    for name, offset in (("Hair Care Evergreen", 26), ("Search - Generic Skincare", 19)):
        day = (AS_OF - timedelta(days=offset)).isoformat()
        r = await t.dispatch("diagnose_roas_change", {"campaign": name, "day": day})
        assert r["ok"] and r["pattern"] == "market_wide", (name, r)
        assert r["recommended_actions"] == [] and "proposal" not in r
    assert meta.calls == [] and gads.calls == []


async def test_a_reporting_only_culprit_is_explained_but_never_proposed(tmp_path, monkeypatch, full):
    """Not in the scenario (every reporting-only object is healthy yesterday), but if one ever dropped, the
    diagnosis must say it cannot be changed instead of reporting a platform error or creating a proposal."""
    cat = copy.deepcopy(full)
    hc = next(c for c in cat["meta"]["campaigns"] if c["key"] == "hc")
    hc["adsets"][0].update(role="culprit", prev_creative="HC-REL-20")
    hc["reporting_only"] = True  # since 5 Dec Hair Care is on Meta: mark it data-only here to keep the case covered
    for a in hc["adsets"]:
        a["reporting_only"] = True
    t, meta, _ = _tools(tmp_path, monkeypatch, cat)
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
    lines = (tmp_path / "ad_performance_daily.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5000
    assert load_data.main(["--out-dir", str(tmp_path), "--days", "30", "--core-only"]) == 0
    original = [json.loads(x) for x in (tmp_path / "ad_performance_daily.jsonl").read_text(encoding="utf-8").splitlines()]
    newer = {"Hair Care Evergreen", "Catalog Remarketing", "Kumkumadi Serum Launch", "South India Expansion"}
    original = [r for r in original if r["campaign_name"] not in newer]  # seeded on Meta since 5 Dec
    assert len(original) == 390
    # the exact rows of the dataset before it was enlarged (see test_dataset_invariants.CORE30_SHA)
    assert hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest() == (
        "7c8e6843e45252b417d8ab771ce494aa4c220a0687d706711042711ac5b17b6a")
    assert json.loads((tmp_path / "bq_schema.json").read_text())[0] == {"name": "date", "type": "DATE",
                                                                        "mode": "REQUIRED"}


async def test_voice_e2e_platform_reset_skips_reporting_only(tmp_path, monkeypatch):
    """scripts/voice_e2e.py resets every catalog object to ACTIVE between runs; it must not look up the
    reporting-only ones (they do not exist on the platform, the lookup would fail the whole reset)."""
    import adpilot.platforms.factory as factory
    from scripts import voice_e2e

    seeded = catalog_from_scenario()
    meta = FakePlatform("meta", [adset(a["id"], a["name"], status="PAUSED", budget=a["daily_budget_minor"],
                                       campaign=c["id"]) for c in seeded["meta"]["campaigns"] for a in c["adsets"]])
    gads = FakePlatform("google_ads", [adset(g["id"], g["name"], budget=None, campaign=c["id"], platform="google_ads")
                                       for c in seeded["google_ads"]["campaigns"] for g in c["ad_groups"]])
    monkeypatch.setattr(factory, "make_platforms", lambda s: {"meta": meta, "google_ads": gads})
    monkeypatch.setenv("CATALOG_PATH", str(tmp_path / "no-catalog.json"))
    monkeypatch.delenv("CATALOG_JSON", raising=False)
    await voice_e2e.reset_platforms()
    assert all(o.status == "ACTIVE" for o in meta.objects.values())
    touched = {c[1] for c in meta.calls + gads.calls}
    assert touched and touched <= set(meta.objects) | set(gads.objects)
