"""propose_fix: each fix of the plan becomes its own proposal; advice is refused honestly; statuses follow the gate."""
from __future__ import annotations

import json
from datetime import date

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.store import PerformanceStore
from adpilot.gate import ActionGate
from adpilot.tools import AgentTools
from tests.fakes import load_scenario_db, meta_for

AS_OF = date(2026, 12, 4)
CULPRITS = {"WS | Women 25-44 | Metros | Video 07", "WS | Men 25-44 | Metros | Video 07",
            "WS | Lookalike 1% Buyers | Video 07"}


async def no_sleep(_):
    return None


class Hooks:
    def __init__(self):
        self.plans: list[dict] = []
        self.briefs: list[dict] = []

    async def on_plan(self, plan):
        self.plans.append(json.loads(json.dumps(plan)))  # a snapshot, as the browser would receive it

    async def on_brief(self, brief):
        self.briefs.append(brief)

    async def on_proposal(self, p):
        pass

    async def on_executed(self, p, acked, verified):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    s = Settings()
    cat = load_scenario_db(s.sqlite_path, AS_OF)
    meta = meta_for(cat)
    gate = ActionGate({"meta": meta}, AuditLog(s), s, sleep=no_sleep)
    hooks = Hooks()
    return AgentTools(s, PerformanceStore(s), {"meta": meta}, gate, cat, hooks={"session": hooks}), meta, hooks


def statuses(hooks: Hooks) -> dict[str, str]:
    return {x["fix_id"]: x["status"] for x in hooks.plans[-1]["fixes"]}


async def test_no_plan_yet(env):
    t, *_ = env
    r = await t.dispatch("propose_fix", {"fix_id": "F1"})
    assert not r["ok"] and r["error"] == "There is no fix plan yet. Make the fix plan or the morning brief first."


async def test_pause_fix_is_its_own_proposal_and_its_status_follows_the_execution(env):
    t, meta, hooks = env
    plan = await t.dispatch("fix_plan", {})
    assert plan["ok"] and plan["fixes"][0]["fix_id"] == "F1" and hooks.plans[-1]["scope"] == "Whole account"
    r = await t.dispatch("propose_fix", {"fix_id": "f1"})
    assert r["ok"] and r["fix_id"] == "F1" and {i["name"] for i in r["items"]} == CULPRITS
    assert {i["action"] for i in r["items"]} == {"PAUSE"} and len(t.gate.proposals) == 1
    assert statuses(hooks)["F1"] == "proposed" and hooks.plans[-1]["fixes"][0]["proposal_id"] == r["proposal_id"]
    assert not [c for c in meta.calls if c[0] == "write"]
    await t.gate.record_user_utterance("yes", source="text")
    e = await t.dispatch("execute_approved_action", {"proposal_id": r["proposal_id"]})
    assert e["state"] == "DONE" and statuses(hooks)["F1"] == "done"
    again = await t.dispatch("propose_fix", {"fix_id": "F1"})
    assert not again["ok"] and "already done" in again["error"]


async def test_shift_fix_moves_2400_between_the_planned_ad_sets(env):
    t, _, hooks = env
    await t.dispatch("fix_plan", {})
    shift = next(x for x in t.plan if x["kind"] == "shift_budget")
    r = await t.dispatch("propose_fix", {"fix_id": shift["fix_id"]})
    assert r["ok"] and r["kind"] == "budget_shift" and r["amount"] == "₹2,400"
    assert [(i["name"], i["old_daily_budget"], i["new_daily_budget"]) for i in r["items"]] == [
        ("AO | Advantage+ Audience | Static 09", "₹11,000", "₹8,600"),
        ("BC | Past Purchasers 365d | Collection 61", "₹8,000", "₹10,400")]
    assert statuses(hooks)[shift["fix_id"]] == "proposed"


async def test_advice_fix_is_refused_and_says_ads_manager(env):
    t, *_ = env
    await t.dispatch("fix_plan", {})
    advice = next(x for x in t.plan if not x["actionable"])
    r = await t.dispatch("propose_fix", {"fix_id": advice["fix_id"]})
    assert not r["ok"] and "is advice only" in r["error"] and "Ads Manager" in r["error"]
    assert advice["advice"].endswith("AdPilot changes only ad set status and budgets.")
    assert t.gate.current() is None
    unknown = await t.dispatch("propose_fix", {"fix_id": "F42"})
    assert not unknown["ok"] and "There is no fix F42" in unknown["error"]


async def test_raise_fix_from_a_saved_plan(env):
    t, *_ = env
    win = next(o for o in t.objects.values() if o["name"].startswith("BC | Past Purchasers"))
    t.load_plan_state({"scope": "Bestseller Combos", "fixes": [{
        "fix_id": "F1", "rank": 1, "kind": "raise_budget", "title": "Raise the budget of Past Purchasers 365d by 30%",
        "campaign_name": "Bestseller Combos", "impact_inr_per_day": 5815.2, "impact_formula": "f", "actionable": True,
        "action": {"action": "SET_BUDGET", "ad_set_ids": [win["id"]], "budget_change_pct": 30.0}, "advice": None,
        "source": 0, "status": "open", "proposal_id": None}]})
    r = await t.dispatch("propose_fix", {"fix_id": "F1"})
    assert r["ok"] and [(i["action"], i["new_daily_budget"]) for i in r["items"]] == [("SET_BUDGET", "₹10,400")]


async def test_declined_and_replaced_proposals_update_the_plan(env):
    t, *_ = env
    await t.dispatch("fix_plan", {})
    first = await t.dispatch("propose_fix", {"fix_id": "F1"})
    await t.gate.record_user_utterance("no", source="text")
    by_id = {x["fix_id"]: x for x in t.plan_state()["fixes"]}
    assert by_id["F1"]["status"] == "declined" and by_id["F1"]["proposal_id"] == first["proposal_id"]
    again = await t.dispatch("propose_fix", {"fix_id": "F1"})  # the buyer changed their mind: a fresh proposal
    assert again["ok"] and again["proposal_id"] != first["proposal_id"]
    shift = next(x for x in t.plan if x["kind"] == "shift_budget")
    await t.dispatch("propose_fix", {"fix_id": shift["fix_id"]})  # replaces the waiting F1 proposal
    by_id = {x["fix_id"]: x for x in t.plan_state()["fixes"]}
    assert by_id["F1"]["status"] == "open" and by_id["F1"]["proposal_id"] is None
    assert by_id[shift["fix_id"]]["status"] == "proposed"


async def test_plan_state_is_json_safe_and_round_trips(env):
    t, *_ = env
    await t.dispatch("morning_brief", {})
    state = json.loads(json.dumps(t.plan_state()))
    other = AgentTools(t.s, t.store, t.platforms, t.gate, t.catalog)
    other.load_plan_state(state)
    assert other.plan == t.plan and other.plan_scope == "Whole account"


async def test_brief_and_plan_reach_the_screen(env):
    t, _, hooks = env
    r = await t.dispatch("morning_brief", {})
    assert r["ok"] and hooks.briefs and hooks.plans
    assert set(hooks.briefs[-1]) == {"day", "account", "issues", "opportunities", "healthy_campaigns"}
    assert set(hooks.plans[-1]["fixes"][0]) == {"fix_id", "rank", "kind", "title", "campaign_name",
                                                "impact_inr_per_day", "actionable", "status", "proposal_id"}


async def test_live_budgets_unavailable_plans_no_change(env):
    t, meta, _ = env

    async def broken():
        from adpilot.platforms.base import PlatformError
        raise PlatformError("meta", "network", "down")

    meta.list_ad_sets = broken
    r = await t.dispatch("fix_plan", {})
    assert r["ok"] and r["notes"] and "live budgets unavailable" in r["notes"][0]
    assert all(not x["can_do"] for x in r["fixes"])  # nothing counts as ACTIVE: advice only, nothing to pause
    # Deployed app, 12 Dec: the model called this a "temporary system error"; it is told what happened instead
    assert r["next_step"].startswith("Meta could not be read just now, so the pause and budget fixes are hidden")
    assert r["fixes"]  # the advice is kept
    b = await t.dispatch("morning_brief", {})
    assert b["next_step"] == r["next_step"]


async def test_plan_and_brief_say_which_fixes_adpilot_can_do(env):
    """Deployed app, 12 Dec: with F3 a budget move the model said budget shifts "can be managed in Ads Manager"."""
    t, *_ = env
    r = await t.dispatch("fix_plan", {})
    can = {x["fix_id"]: x["can_do"] for x in r["fixes"]}
    assert can["F1"] and can["F3"] and not can["F2"] and "actionable" not in r["fixes"][0]
    assert "Never say a budget move must be done in Ads Manager" in r["next_step"]
    b = await t.dispatch("morning_brief", {})
    items = [*b["issues"], *b["opportunities"]]
    assert all(i["can_do"] == (i["fix_id"] in {k for k, v in can.items() if v}) for i in items)
    assert any(i["can_do"] for i in items) and "can_do=true" in b["next_step"]


async def test_a_budget_move_asked_by_name_is_the_plan_fix_and_its_chip_follows_it_to_done(env):
    """E2E 12 Dec: "do the fix that moves budget from Advantage+ to Past Purchasers" called propose_budget_shift, not
    propose_fix; the move ran but the plan's chip stayed "Can do". The same change, made by name, is that fix."""
    t, meta, hooks = env
    await t.dispatch("fix_plan", {})
    shift = next(x for x in t.plan if x["kind"] == "shift_budget")
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": "Advantage+ Audience",
                                                  "to_ad_set": "Past Purchasers 365d", "amount_inr": 2400})
    assert r["ok"] and r["fix_id"] == shift["fix_id"] and r["amount"] == "₹2,400"
    assert statuses(hooks)[shift["fix_id"]] == "proposed"
    assert hooks.plans[-1]["fixes"][shift["rank"] - 1]["proposal_id"] == r["proposal_id"]
    await t.gate.record_user_utterance("yes", source="text")
    e = await t.dispatch("execute_approved_action", {"proposal_id": r["proposal_id"]})
    assert e["state"] == "DONE" and statuses(hooks)[shift["fix_id"]] == "done"


async def test_an_asked_amount_capped_to_the_fix_links_and_a_different_change_does_not(env):
    t, _, hooks = env
    await t.dispatch("fix_plan", {})
    shift = next(x for x in t.plan if x["kind"] == "shift_budget")
    other = await t.dispatch("propose_budget_shift", {"from_ad_set": "Advantage+ Audience",
                                                      "to_ad_set": "Past Purchasers 365d", "amount_inr": 1000})
    assert other["ok"] and "fix_id" not in other and statuses(hooks)[shift["fix_id"]] == "open"
    # the plan's amount is under the cap here, so pretend the fix asked for more: both cap to the same move
    shift["action"]["amount_inr"] = 99_999
    capped = await t.dispatch("propose_budget_shift", {"from_ad_set": "Advantage+ Audience",
                                                       "to_ad_set": "Past Purchasers 365d", "amount_inr": 50_000})
    assert capped["ok"] and capped["fix_id"] == shift["fix_id"] and capped["notes"]
    pause = next(x for x in t.plan if x["kind"] == "pause_adsets")
    r = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": list(pause["action"]["ad_set_ids"]),
                                            "reason": "x"})
    assert r["ok"] and r["fix_id"] == pause["fix_id"]
    by_id = {x["fix_id"]: x for x in t.plan_state()["fixes"]}
    assert by_id[pause["fix_id"]]["status"] == "proposed" and by_id[shift["fix_id"]]["status"] == "open"
    one = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": pause["action"]["ad_set_ids"][:1],
                                              "reason": "x"})
    assert one["ok"] and "fix_id" not in one and statuses(hooks)[pause["fix_id"]] == "open"


async def test_propose_fix_still_links_once(env):
    t, _, hooks = env
    await t.dispatch("fix_plan", {})
    before = len(hooks.plans)
    r = await t.dispatch("propose_fix", {"fix_id": "F1"})
    assert r["ok"] and len(hooks.plans) == before + 1 and statuses(hooks)["F1"] == "proposed"


async def test_the_voice_diagnosis_pause_is_linked_to_the_plan_fix(env):
    """Review 2 (12 Dec): the diagnosis's own pause proposal (voice path) skipped the plan link, so after "haan" F1
    still showed "Can do"."""
    t, _, hooks = env
    await t.dispatch("fix_plan", {})
    f1 = t.plan[0]
    assert f1["kind"] == "pause_adsets"
    d = await t.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale"})
    pid = d["proposal"]["proposal_id"]
    assert statuses(hooks)["F1"] == "proposed" and hooks.plans[-1]["fixes"][0]["proposal_id"] == pid
    await t.gate.record_user_utterance("yes", source="text")
    e = await t.dispatch("execute_approved_action", {"proposal_id": pid})
    assert e["state"] == "DONE" and statuses(hooks)["F1"] == "done"


@pytest.mark.parametrize("said", ["3", "third", "teesra", "तीसरा", "F3", "fix 3"])
async def test_an_ordinal_is_the_fix_number_not_the_position_read_aloud(env, said):
    """Voice run (12 Dec, L16/L17): the brief read F1, F2, F4 and "teesra fix" became F4. Third means F3."""
    t, *_ = env
    await t.dispatch("fix_plan", {})
    r = await t.dispatch("propose_fix", {"fix_id": said})
    assert r["ok"] and r["fix_id"] == "F3" and r["kind"] == "budget_shift", r  # F3 is the move; F4 is advice


async def test_a_campaign_plan_keeps_the_account_plans_fix_ids(env):
    """Voice run (12 Dec, L16 run 2): the Bestseller Combos plan called the account's F3 move "F1"."""
    t, *_ = env
    account = await t.dispatch("fix_plan", {})
    ids = {(x["kind"], x["title"]): x["fix_id"] for x in account["fixes"]}
    camp = await t.dispatch("fix_plan", {"campaign": "Bestseller Combos"})
    assert camp["fixes"] and all(ids[(x["kind"], x["title"])] == x["fix_id"] for x in camp["fixes"])
    move = next(x for x in camp["fixes"] if x["kind"] == "shift_budget")
    assert move["fix_id"] == "F3"
    r = await t.dispatch("propose_fix", {"fix_id": "F3"})  # the campaign plan is the current one: F3 is still the move
    assert r["ok"] and r["kind"] == "budget_shift"
    brief = await t.dispatch("morning_brief", {})
    titles = {x["fix_id"]: x["title"] for x in account["fixes"]}
    assert all(titles.get(i["fix_id"]) for i in [*brief["issues"], *brief["opportunities"]] if i["fix_id"])


async def test_the_buyers_own_fix_number_wins_over_the_models(env):
    """Voice run (12 Dec, L16 run 1): "Ab teesra fix bhi kar do" was sent as F4 (an advice fix)."""
    t, *_ = env
    await t.dispatch("fix_plan", {})
    t.note_buyer_text("Ab teesra fix bhi kar do")
    r = await t.dispatch("propose_fix", {"fix_id": "F4"})
    assert r["ok"] and r["fix_id"] == "F3" and r["kind"] == "budget_shift"
    assert r["fix_id_note"] == "The buyer asked for F3, so F3 was proposed, not F4."
    t.note_buyer_text("haan, aur advice wala bhi")  # names no fix number: the model's pick stands
    r = await t.dispatch("propose_fix", {"fix_id": "F4"})
    assert not r["ok"] and "advice only" in r["error"]
