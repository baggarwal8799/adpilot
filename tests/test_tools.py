"""AgentTools over real generated data (SQLite) and fake platforms built from the same catalog."""
from datetime import date, timedelta

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.catalog import catalog_from_scenario
from adpilot.data.simulate import generate_rows
from adpilot.data.store import PerformanceStore, load_sqlite
from adpilot.gate import ActionGate
from adpilot.tools import SCENARIO, AgentTools, _whole_rupees_toward
from tests.fakes import FakePlatform, adset, say

AS_OF = date(2026, 12, 6)
CULPRITS = {"WS | Women 25-44 | Metros | Video 07", "WS | Men 25-44 | Metros | Video 07", "WS | Lookalike 1% Buyers | Video 07"}


async def no_sleep(_):
    return None


class Hooks:
    def __init__(self):
        self.events = []

    async def on_findings(self, d):
        self.events.append(("findings", d))

    async def on_proposal(self, p):
        self.events.append(("proposal", p))

    async def on_executed(self, p, a, v):
        self.events.append(("executed", p, a, v))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    s = Settings()
    cat = catalog_from_scenario(SCENARIO)
    load_sqlite(generate_rows(cat, AS_OF), s.sqlite_path)
    meta = FakePlatform("meta", [adset(a["id"], a["name"], budget=a["daily_budget_minor"], campaign=c["id"])
                                 for c in cat["meta"]["campaigns"] for a in c["adsets"]])
    gads = FakePlatform("google_ads", [adset(g["id"], g["name"], budget=None, campaign=c["id"], platform="google_ads")
                                       for c in cat["google_ads"]["campaigns"] for g in c["ad_groups"]])
    plats = {"meta": meta, "google_ads": gads}
    gate = ActionGate(plats, AuditLog(s), s, sleep=no_sleep)
    hooks = Hooks()
    t = AgentTools(s, PerformanceStore(s), plats, gate, cat, hooks={"session": hooks})
    return t, meta, hooks


async def test_declarations_match_dispatch(env):
    t, *_ = env
    names = {d.name for d in t.declarations()}
    assert names == {"list_campaigns", "get_performance", "diagnose_roas_change", "get_ad_set_status",
                     "propose_action", "execute_approved_action", "propose_undo", "recent_changes"}


async def test_diagnose_names_culprits_and_hooks_ui(env):
    t, meta, hooks = env
    r = await t.dispatch("diagnose_roas_change", {"campaign": "diwali sale", "day": "yesterday"})
    assert r["ok"], r
    names = {a["name"] for a in r["recommended_actions"]}
    assert names == CULPRITS
    assert all(a["current_status"] == "ACTIVE" for a in r["recommended_actions"])
    assert r["shared_creative"]["creative_id"] == "WS-VID-07"
    assert "spend_spoken" in r["cause_impact"]
    assert "ad_sets" not in r  # the big table goes to the UI only
    assert hooks.events[0][0] == "findings" and hooks.events[0][1]["ad_sets"]


async def test_diagnose_hinglish_kal_and_devanagari(env):
    t, *_ = env
    for camp, day in [("Wedding Season Sale", "kal"), ("दिवाली सेल", "yesterday"), ("ईयर एंड सेल", "kal")]:
        r = await t.dispatch("diagnose_roas_change", {"campaign": camp, "day": day})
        assert r["ok"], (camp, day, r)


@pytest.mark.parametrize("old_name", ["Diwali Sale", "diwali", "Diwali"])
async def test_old_campaign_name_answers_with_the_new_one(env, old_name):
    """Recorded clips say "Why did the Diwali Sale ROAS drop yesterday?": the alias finds the Wedding Season Sale."""
    t, *_ = env
    r = await t.dispatch("diagnose_roas_change", {"campaign": old_name, "day": "yesterday"})
    assert r["ok"] and r["campaign_name"] == "Wedding Season Sale", r
    assert {a["name"] for a in r["recommended_actions"]} == CULPRITS
    r = await t.dispatch("get_performance", {"campaign": "Search Diwali Gifting", "period": "yesterday"})
    assert r["ok"] and r["campaign"] == "Search - Wedding Gifting", r
    listed = await t.dispatch("list_campaigns", {})
    # older names appear only as also_called, so the model can match "Diwali Sale" but answers with the current name
    assert all("Diwali" not in c["name"] for c in listed["campaigns"])
    assert "Diwali Sale" in next(c for c in listed["campaigns"] if c["name"] == "Wedding Season Sale")["also_called"]


def test_catalog_seeded_without_aliases_gets_them_from_the_scenario():
    cat = catalog_from_scenario(SCENARIO)
    for p in ("meta", "google_ads"):
        for c in cat[p]["campaigns"]:
            c.pop("aliases", None)
    refs = {c["name"]: c.get("aliases") for c in AgentTools._index_campaigns(cat)}
    assert refs["Wedding Season Sale"] == ["Diwali Sale", "Diwali", "Year-End Sale", "Year End"]
    assert refs["Search - Wedding Gifting"] == ["Search - Diwali Gifting", "Search - Year-End Gifting"]
    assert refs["Always-on Prospecting"] is None


async def test_unknown_and_future(env):
    t, *_ = env
    r = await t.dispatch("diagnose_roas_change", {"campaign": "Holi Mega Sale"})
    assert not r["ok"] and "Campaigns are" in r["error"]
    r = await t.dispatch("get_performance", {"campaign": "Wedding Season Sale", "period": "2027-05-01 to 2027-05-02"})
    assert not r["ok"]


async def test_full_flow_through_tools(env):
    t, meta, hooks = env
    d = await t.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale"})
    ids = [a["object_id"] for a in d["recommended_actions"]]
    p = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": ids, "reason": "ROAS 0.72"})
    assert p["ok"] and len(p["items"]) == 3
    r = await t.dispatch("execute_approved_action", {"proposal_id": p["proposal_id"]})
    assert not r["ok"] and "not clearly approved" in r["error"]  # the model cannot self-approve
    await say(t.gate, "haan kar do")
    r = await t.dispatch("execute_approved_action", {"proposal_id": p["proposal_id"]})
    assert r["ok"] and r["state"] == "DONE"
    assert {meta.objects[i].status for i in ids} == {"PAUSED"}
    assert hooks.events[-1][0] == "executed" and hooks.events[-1][2] is not None
    # a second diagnosis now reports the culprits as already paused
    d2 = await t.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale"})
    assert {a["current_status"] for a in d2["recommended_actions"]} == {"PAUSED"}
    u = await t.dispatch("propose_undo", {})
    assert u["ok"] and u["kind"] == "undo"


async def test_propose_by_name_and_unknown(env):
    t, *_ = env
    p = await t.dispatch("propose_action", {"action": "pause", "ad_set_ids": ["WS | Men 25-44 | Metros | Video 07", "nope"], "reason": "x"})
    assert p["ok"] and len(p["items"]) == 1 and "nope" in p["notes"][-1]
    p = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": ["nope"], "reason": "x"})
    assert not p["ok"]
    p = await t.dispatch("propose_action", {"action": "DELETE", "ad_set_ids": ["x"], "reason": "x"})
    assert not p["ok"]


async def test_budget_proposal_rounds_and_limits(env):
    t, meta, _ = env
    rt = next(o for o in meta.objects.values() if "Retargeting" in o.name)
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [rt.id], "reason": "x", "budget_change_pct": -20})
    assert p["ok"] and p["items"][0]["new_daily_budget"] == "₹8,000"
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [rt.id], "reason": "x", "budget_change_pct": -80})
    assert p["ok"] and p["items"][0]["new_daily_budget"] == "₹7,000"  # capped at the 30% limit, and said so
    assert any("capped at -30%" in n for n in p["notes"])
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [rt.id], "reason": "x"})
    assert not p["ok"]


@pytest.mark.parametrize("pct, expected", [(30, "₹1,319"), (-30, "₹711")])
async def test_budget_rounds_toward_current_so_30pct_stays_within_limit(env, pct, expected):
    # ₹1,015 +30% = ₹1,319.50 and -30% = ₹710.50: rounding to the nearest rupee gives ₹1,320 / ₹710, both
    # just over 30% and refused by the gate. Rounding toward the current budget keeps them inside the limit.
    t, meta, _ = env
    rt = next(o for o in meta.objects.values() if "Retargeting" in o.name)
    rt.daily_budget_minor = 101500
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [rt.id], "reason": "x", "budget_change_pct": pct})
    assert p["ok"], p
    assert p["items"][0]["new_daily_budget"] == expected


def test_whole_rupees_toward_never_exceeds_requested_change():
    for rupees in range(500, 5000, 7):
        for pct in (30, -30, 29.9, -29.9, 10, -10, 0.1, -0.1):
            cur = rupees * 100
            new = _whole_rupees_toward(cur, pct)
            assert new % 100 == 0
            assert abs(new - cur) / cur * 100 <= abs(pct) + 1e-9, (cur, pct, new)
    assert _whole_rupees_toward(51500, 30) == 66900  # ₹515 +30% → ₹669, not ₹670 (+30.1%)


async def test_google_ad_group_budget_refused(env):
    t, *_ = env
    g = next(o for o in t.objects.values() if o["platform"] == "google_ads")
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [g["id"]], "reason": "x", "budget_change_pct": -10})
    assert not p["ok"]


async def test_bad_args_and_unknown_tool(env):
    t, *_ = env
    assert not (await t.dispatch("drop_table", {}))["ok"]
    r = await t.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale", "evil": "x"})
    assert r["ok"]  # unknown args are dropped, not passed through
    assert not (await t.dispatch("diagnose_roas_change", {}))["ok"]


async def test_performance_account_and_campaign(env):
    t, *_ = env
    r = await t.dispatch("get_performance", {"period": "last 7 days"})
    assert r["ok"] and r["overview"]["campaigns"]
    r = await t.dispatch("get_performance", {"campaign": "Always-on Prospecting", "period": "last 30 days"})
    assert r["ok"] and r["ad_sets"] and "spend_inr" in r["summary"]
    r = await t.dispatch("get_performance", {"campaign": "Wedding Season Sale", "period": "today"})
    assert r["ok"] and r["period_note"]


async def test_platform_errors_are_spoken_plainly(env):
    t, meta, _ = env
    from adpilot.platforms.base import PlatformError
    meta.fail_reads = PlatformError("meta", "auth", "Error validating access token", code=190, subcode=463)
    r = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": ["WS | Men 25-44 | Metros | Video 07"], "reason": "x"})
    assert not r["ok"] and "access token" in r["error"] and "Reconnect" in r["error"]


async def test_diagnosis_never_guesses_status_when_platform_unreachable(env):
    """Reads fail (expired token): the model must be told the status is unknown, never that the ad sets are paused."""
    t, meta, _ = env
    from adpilot.platforms.base import PlatformError
    meta.fail_reads = PlatformError("meta", "auth", "Error validating access token", code=190, subcode=463)
    r = await t.dispatch("diagnose_roas_change", {"campaign": "diwali sale", "day": "yesterday"})
    assert r["ok"] and r.get("live_status_error")
    assert "already paused" not in r["next_step"] and "Do NOT say they are paused" in r["next_step"]


async def test_diagnosis_gives_the_days_on_the_new_creative_to_speak(env):
    t, *_ = env
    r = await t.dispatch("diagnose_roas_change", {"campaign": "wedding season sale", "day": "yesterday"})
    sc = r["shared_creative"]
    from datetime import date
    assert sc["days_on_new_creative"] >= 1
    assert sc["days_on_new_creative"] == (date.fromisoformat(r["target_day"]) - date.fromisoformat(sc["switched_on"])).days + 1


async def test_diagnosis_creates_the_pause_proposal_itself_and_changes_nothing(env):
    t, meta, hooks = env
    r = await t.dispatch("diagnose_roas_change", {"campaign": "wedding season sale", "day": "yesterday"})
    assert r["proposal"]["proposal_id"] and "Do NOT call propose_action" in r["next_step"]
    assert {i["name"] for i in r["proposal"]["items"]} == CULPRITS
    assert t.gate.current().state == "PENDING"
    assert not [c for c in meta.calls if c[0] == "write"]


async def test_diagnosis_survives_a_failed_read_while_proposing(env):
    t, meta, hooks = env
    from adpilot.platforms.base import PlatformError
    orig, n = meta.get_ad_set, {"c": 0}

    async def flaky(i):
        n["c"] += 1
        if n["c"] > 3:  # the live-status reads succeed, the re-read inside the proposal fails
            raise PlatformError("meta", "rate_limit", "too many calls", code=17)
        return await orig(i)
    meta.get_ad_set = flaky
    r = await t.dispatch("diagnose_roas_change", {"campaign": "wedding season sale", "day": "yesterday"})
    assert r["ok"] and "proposal" not in r and "propose_action" in r["next_step"]


async def test_list_campaigns_shows_older_names(env):
    t, meta, _ = env
    r = await t.dispatch("list_campaigns", {})
    ws = next(c for c in r["campaigns"] if c["name"] == "Wedding Season Sale")
    assert "Diwali Sale" in ws.get("also_called", [])


@pytest.mark.parametrize("days_later", [1, 8, 40])
async def test_rolling_dates_demo_still_works_days_after_the_load(env, monkeypatch, days_later):
    """The data is loaded once (on AS_OF). Days later, with no AS_OF pinned, 'yesterday' is the real yesterday and
    still shows the drop: same culprits, same numbers, real calendar dates."""
    t, meta, hooks = env
    before = await t.dispatch("diagnose_roas_change", {"campaign": "wedding season sale", "day": "yesterday"})
    later = AS_OF + timedelta(days=days_later)
    monkeypatch.setenv("AS_OF", later.isoformat())  # stands in for "the real today" on a later day
    s = Settings()
    t2 = AgentTools(s, PerformanceStore(s), t.platforms, t.gate, t.catalog, hooks={"session": Hooks()})
    after = await t2.dispatch("diagnose_roas_change", {"campaign": "wedding season sale", "day": "yesterday"})
    assert after["ok"], after
    assert {a["name"] for a in after["recommended_actions"]} == CULPRITS
    assert after["cause_impact"] == before["cause_impact"]
    perf = await t2.dispatch("get_performance", {"campaign": "wedding season sale", "period": "yesterday"})
    assert perf["ok"] and perf["end"] == str(later - timedelta(days=1))


@pytest.fixture
def meta_only(env):
    """Google Ads switched off (as on the deployed app): the catalog still has the Google campaigns."""
    t, meta, hooks = env
    plats = {"meta": meta}
    t2 = AgentTools(t.s, t.store, plats, ActionGate(plats, t.gate.audit, t.s, sleep=no_sleep), t.catalog,
                    hooks={"session": hooks})
    return t2, meta


async def test_google_off_campaigns_are_left_out(meta_only):
    """The Meta-only demo shows Meta only: Google campaigns are not listed, and naming one says it is not connected."""
    t, _ = meta_only
    camps = (await t.list_campaigns())["campaigns"]
    assert camps and all(c["platform"] == "meta" for c in camps)
    assert all(not c.get("reporting_only") for c in camps if c["name"] == "Wedding Season Sale")
    g = t.offline_campaigns[0]
    r = await t.diagnose_roas_change(g["name"])
    assert not r["ok"] and "Google Ads campaign, and Google Ads is not connected in this demo" in r["error"]
    r = await t.get_performance(g["name"])
    assert not r["ok"] and "not connected" in r["error"]


async def test_google_off_rows_are_hidden_from_the_account_overview(tmp_path, monkeypatch):
    from adpilot.data.store import PerformanceStore
    from datetime import date
    monkeypatch.setenv("GOOGLE_ADS_ENABLED", "false")
    s = Settings()
    if s.data_backend != "sqlite":
        pytest.skip("sqlite only")
    store = PerformanceStore(s)
    rows = await store.fetch_rows(date(2000, 1, 1), date(2100, 1, 1))
    assert rows and all(r["platform"] == "meta" for r in rows)
    assert await store.fetch_rows(date(2000, 1, 1), date(2100, 1, 1), platform="google_ads") == []


async def test_google_off_status_is_not_connected_not_an_error(meta_only):
    """Seen live 5 Dec: "Search - Brand ... status abhi available nahi hai, error dikha raha hai"."""
    t, _ = meta_only
    g = next(o for o in t.objects.values() if o["platform"] == "google_ads")
    r = await t.get_ad_set_status([g["id"]])
    assert r["ok"] and r["ad_sets"][0]["status"] == "NOT_CONNECTED"
    assert "not an error" in r["note"]


async def test_google_off_propose_says_not_connected(meta_only):
    t, _ = meta_only
    g = next(o for o in t.objects.values() if o["platform"] == "google_ads")
    r = await t.propose_action("PAUSE", [g["id"]], "test")
    assert not r["ok"] and "not connected" in r["error"]


async def test_status_note_only_when_not_connected(env):
    t, _, _ = env
    a = next(o for o in t.objects.values() if o["platform"] == "meta" and not o.get("reporting_only"))
    r = await t.get_ad_set_status([a["id"]])
    assert "note" not in r and r["ad_sets"][0]["status"] == "ACTIVE"


async def test_google_off_pause_names_google_ads_as_not_connected(meta_only):
    """5 Dec wide run: with Google Ads off the agent said 'not connected to the ad platform' without naming it."""
    t, _ = meta_only
    gid = next(o["id"] for o in t.objects.values() if o["platform"] == "google_ads")
    r = await t.propose_action("PAUSE", [gid], "test")
    assert not r["ok"] and "Google Ads is not connected in this demo" in r["error"]


async def test_raising_budget_on_ad_sets_losing_money_warns_but_still_proposes(env):
    """Live, 5 Dec: "Wedding Season Sale ka budget badha do" proposed +10% on the Video 07 ad sets at ROAS 0.69 with
    no word about it. It must still propose (the buyer's call) and tell the agent to warn first."""
    t, meta, _ = env
    v7 = [o for o in meta.objects.values() if "Video 07" in o.name]
    rt = next(o for o in meta.objects.values() if "Retargeting" in o.name)
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [o.id for o in v7] + [rt.id],
                                            "reason": "x", "budget_change_pct": 10})
    assert p["ok"] and len(p["items"]) == len(v7) + 1
    warn = [n for n in p["notes"] if n.startswith("Losing money yesterday")]
    assert len(warn) == 1 and "Retargeting" not in warn[0]
    assert all(o.name in warn[0] for o in v7) and ("ROAS 0.6" in warn[0] or "ROAS 0.7" in warn[0])


@pytest.mark.parametrize("pct, which", [(-10, "Video 07"), (10, "Retargeting")])
async def test_no_money_warning_for_a_cut_or_a_profitable_ad_set(env, pct, which):
    t, meta, _ = env
    o = next(o for o in meta.objects.values() if which in o.name)
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [o.id], "reason": "x",
                                            "budget_change_pct": pct})
    assert p["ok"] and not any(n.startswith("Losing money") for n in p["notes"])


async def test_money_warning_failure_never_blocks_the_proposal(env, monkeypatch):
    t, meta, _ = env
    o = next(o for o in meta.objects.values() if "Video 07" in o.name)

    async def boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(t.store, "fetch_rows", boom)
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [o.id], "reason": "x",
                                            "budget_change_pct": 10})
    assert p["ok"] and not any(n.startswith("Losing money") for n in p["notes"])


async def test_reporting_only_is_explained_in_plain_words(env):
    t, *_ = env
    r = await t.dispatch("list_campaigns", {})
    if any(c.get("reporting_only") for c in r["campaigns"]):
        assert "never say \"reporting only\"" in r["note"]


async def test_performance_answers_ad_level_questions(env):
    """Live, 5 Dec: "which ad performs best?" got "I can't pull ad-level data". Each row carries the ad's creative."""
    t, *_ = env
    r = await t.dispatch("get_performance", {"campaign": "Wedding Season Sale", "period": "last 30 days"})
    assert r["ok"] and r["ads"] and "ads_note" in r
    names = {a["ad"] for a in r["ads"]}
    assert "Video 07" in names
    v7 = next(a for a in r["ads"] if a["ad"] == "Video 07")
    assert v7["roas"] is not None and v7["ad_sets"] and v7["campaign"] == "Wedding Season Sale"
    acct = await t.dispatch("get_performance", {"period": "last 30 days"})
    assert acct["ok"] and acct["ads"] and all(a.get("creative_id") for a in acct["ads"])


def test_ad_names_are_spoken_names():
    from adpilot.tools import _ad_name, _by_ad
    assert _ad_name("WS-VID-07") == "Video 07" and _ad_name("CR-DPA-01") == "Catalog ad 01" and _ad_name("odd") == "odd"
    rows = [{"creative_id": None, "campaign_name": "G", "adset_name": "g", "spend": 5.0, "revenue": 9.0, "purchases": 1},
            {"creative_id": "WS-VID-07", "campaign_name": "W", "adset_name": "a", "spend": 10.0, "revenue": 7.0, "purchases": 1},
            {"creative_id": "WS-VID-07", "campaign_name": "W", "adset_name": "b", "spend": 10.0, "revenue": 7.0, "purchases": 2}]
    out = _by_ad(rows)
    assert len(out) == 1 and out[0]["roas"] == 0.7 and out[0]["purchases"] == 3 and out[0]["ad_sets"] == ["a", "b"]


@pytest.mark.parametrize("ref", ["Video 07", "WS-VID-07", "video07"])
async def test_an_ad_name_in_a_budget_change_is_explained(env, ref):
    """Live check, 5 Dec: "Catalog ad 01 ka budget badha do" got "no ad set by that name". An ad's budget is on its ad sets."""
    t, *_ = env
    p = await t.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [ref], "reason": "x", "budget_change_pct": 10})
    assert not p["ok"] and "These are ads, not ad sets" in p["error"] and "Video 07" in p["error"]
    assert t.gate.current() is None or t.gate.current().state != "PENDING"


async def test_a_truly_unknown_name_is_still_unknown(env):
    t, *_ = env
    p = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": ["Nonexistent 99"], "reason": "x"})
    assert not p["ok"] and p["error"].startswith("Unknown ad sets")


async def test_list_campaigns_names_each_campaigns_ads(env):
    t, *_ = env
    r = await t.dispatch("list_campaigns", {})
    ws = next(c for c in r["campaigns"] if c["name"] == "Wedding Season Sale")
    assert "Video 07" in ws.get("ads", []) and "is an ad, not an ad set" in r["note"]


async def test_recent_changes_lists_who_approved_what_today(env):
    """Gemini Enterprise oversight: "what changed today and who approved it?" comes from the audit log."""
    t, meta, _ = env
    rt = next(o for o in meta.objects.values() if "Retargeting" in o.name)
    p = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [rt.id], "reason": "x"})
    await t.gate.record_user_utterance("yes, pause it", source="text")
    await t.dispatch("execute_approved_action", {"proposal_id": p["proposal_id"]})
    r = await t.dispatch("recent_changes", {"day": "today"})
    assert r["ok"] and r["changes_total"] >= 1
    last = r["changes"][-1]
    assert last["approved_with"] == "yes, pause it" and last["via"] and any("Retargeting" in c for c in last["changes"])
    assert last["approved_by"]


async def test_recent_changes_counts_declines_and_rejects_bad_days(env):
    t, meta, _ = env
    rt = next(o for o in meta.objects.values() if "Retargeting" in o.name)
    await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [rt.id], "reason": "x"})
    await t.gate.record_user_utterance("no, leave it", source="text")
    r = await t.dispatch("recent_changes", {})
    assert r["ok"] and r["proposals_declined"] == 1 and r["changes_total"] == 0
    assert not (await t.dispatch("recent_changes", {"day": "last week"}))["ok"]
    assert (await t.dispatch("recent_changes", {"day": "2001-01-01"}))["changes_total"] == 0


async def test_audit_read_recent_survives_a_broken_store(tmp_path, monkeypatch):
    from adpilot.audit import AuditLog
    from adpilot.config import Settings
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "a.jsonl"))
    log_ = AuditLog(Settings())
    await log_.write("execution_finished", actor="x", proposal={})
    (tmp_path / "a.jsonl").write_text((tmp_path / "a.jsonl").read_text() + "not json\n")
    recs = await log_.read_recent()
    assert [r["event"] for r in recs] == ["execution_finished"]
