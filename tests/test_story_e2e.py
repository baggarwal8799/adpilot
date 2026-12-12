"""The v2 demo story end to end on the generated dataset (as_of 2026-12-04): brief, plan, one fix at a time, and the
unchanged Wedding Season diagnose -> pause -> yes -> verified flow."""
from __future__ import annotations

from datetime import date

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.store import PerformanceStore
from adpilot.gate import ActionGate
from adpilot.tools import AgentTools
from tests.fakes import load_scenario_db, meta_for
from tests.test_dataset_invariants import DEMO_EXPLANATION, GOLDEN

AS_OF = date(2026, 12, 4)
CULPRITS = {"WS | Women 25-44 | Metros | Video 07", "WS | Men 25-44 | Metros | Video 07",
            "WS | Lookalike 1% Buyers | Video 07"}
GIVER, TAKER = "AO | Advantage+ Audience | Static 09", "BC | Past Purchasers 365d | Collection 61"


async def no_sleep(_):
    return None


@pytest.fixture
def story(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    s = Settings()
    cat = load_scenario_db(s.sqlite_path, AS_OF)
    meta = meta_for(cat)
    gate = ActionGate({"meta": meta}, AuditLog(s), s, sleep=no_sleep)
    t = AgentTools(s, PerformanceStore(s), {"meta": meta}, gate, cat)
    by_name = {o["name"]: o["id"] for o in t.objects.values()}
    return t, meta, by_name


async def yes_and_execute(t: AgentTools, proposal_id: str) -> dict:
    await t.gate.record_user_utterance("yes, go ahead", source="text")
    return await t.dispatch("execute_approved_action", {"proposal_id": proposal_id})


async def test_brief_leads_with_the_wedding_season_collapse(story):
    t, _, _ = story
    b = await t.dispatch("morning_brief", {})
    assert b["ok"]
    first = b["issues"][0]
    assert first["kind"] == "creative_collapse" and first["campaign_name"] == "Wedding Season Sale"
    assert first["impact_inr_per_day"] == GOLDEN[AS_OF.isoformat()][7] and first["fix_id"] == "F1"
    assert "Catalog Remarketing" in b["healthy_campaigns"]
    assert b["message"].startswith("Yesterday, 3 Dec 2026, the account spent ")
    assert len(b["issues"]) <= 5 and len(b["opportunities"]) <= 3


async def test_plan_pauses_the_culprits_first_and_moves_2400_from_advantage_to_past_purchasers(story):
    t, meta, by_name = story
    plan = await t.dispatch("fix_plan", {})
    f1 = t.plan[0]
    assert (f1["fix_id"], f1["kind"], f1["actionable"]) == ("F1", "pause_adsets", True)
    assert {n for n, oid in by_name.items() if oid in f1["action"]["ad_set_ids"]} == CULPRITS
    shift = next(x for x in t.plan if x["kind"] == "shift_budget")
    assert shift["action"] == {"action": "SHIFT_BUDGET", "from_ad_set_id": by_name[GIVER],
                               "to_ad_set_id": by_name[TAKER], "amount_inr": 2400.0}
    assert shift["impact_formula"].startswith("amount x (receiver ROAS x 0.7 - giver ROAS) = ₹2,400 x ")
    assert len(t.plan) <= 8 and plan["message"].startswith(f"{len(t.plan)} fixes, biggest estimated gain first: F1 ")

    p1 = await t.dispatch("propose_fix", {"fix_id": "F1"})
    assert {i["name"] for i in p1["items"]} == CULPRITS and len(t.gate.proposals) == 1
    assert (await yes_and_execute(t, p1["proposal_id"]))["state"] == "DONE"
    assert {meta.objects[by_name[n]].status for n in CULPRITS} == {"PAUSED"}

    p2 = await t.dispatch("propose_fix", {"fix_id": shift["fix_id"]})  # the next fix: its own proposal and yes
    assert p2["amount"] == "₹2,400" and p2["proposal_id"] != p1["proposal_id"]
    assert (await yes_and_execute(t, p2["proposal_id"]))["state"] == "DONE"
    assert (meta.objects[by_name[GIVER]].daily_budget_minor, meta.objects[by_name[TAKER]].daily_budget_minor) == (
        860_000, 1_040_000)
    assert {x["fix_id"]: x["status"] for x in t.plan_state()["fixes"]}["F1"] == "done"


async def test_a_healthy_campaign_gets_no_invented_fix(story):
    t, _, _ = story
    r = await t.dispatch("fix_plan", {"campaign": "Catalog Remarketing"})
    assert r["ok"] and r["healthy"] and r["fixes"] == []
    assert r["message"].startswith("Catalog Remarketing: nothing to fix. ROAS ")


async def test_the_voice_demo_flow_is_unchanged(story):
    t, meta, by_name = story
    r = await t.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale", "day": "yesterday"})
    assert r["explanation"] == DEMO_EXPLANATION and r["message"] == DEMO_EXPLANATION[0]
    assert r["cause_impact"]["net_loss"] == GOLDEN[AS_OF.isoformat()][7]
    p = r["proposal"]  # created in the same call: no extra tool round trip before the question
    assert {i["name"] for i in p["items"]} == CULPRITS
    e = await yes_and_execute(t, p["proposal_id"])
    assert e["state"] == "DONE" and all(i["result"] == "done" for i in e["items"])
    assert {meta.objects[by_name[n]].status for n in CULPRITS} == {"PAUSED"}
