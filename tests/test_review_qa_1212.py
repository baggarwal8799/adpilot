"""Fixes from the QA live run and the code review of 12 Dec: replies and questions in the buyer's language, no execute in
the proposing turn, one price per fix, a campaign plan that matches the account plan, and the plan kept in step with
the gate (re-runs, partial moves, undo)."""
from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.store import PerformanceStore
from adpilot.gate import ActionGate
from adpilot.language import detect_language
from adpilot.tools import AgentTools
from adpilot.voice.prompt import SYSTEM_PROMPT
from tests.fakes import load_scenario_db, meta_for

AS_OF = date(2026, 12, 4)
GIVER, TAKER = "AO | Advantage+ Audience | Static 09", "BC | Past Purchasers 365d | Collection 61"
EN_PAUSE3 = "Shall I pause these three ad sets? Say yes to pause, or no to keep them running."
HI_PAUSE3 = "Kya main ye teen ad sets pause kar doon? Haan ya nahi boliye."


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
    return t, meta, {o["name"]: o["id"] for o in t.objects.values()}


async def yes(t: AgentTools, proposal_id: str) -> dict:
    await t.gate.record_user_utterance("yes, go ahead", source="text")
    return await t.dispatch("execute_approved_action", {"proposal_id": proposal_id})


# ------------------------------------------------------------------ Q1 language
@pytest.mark.parametrize(("text", "lang"), [
    ("pause the ayurveda interest ad set asap", "en"),
    ("Why did the Diwali sale ROAS drop? Great, another festival disaster.", "en"),
    ("Before deciding, what was their ROAS yesterday?", "en"),
    ("I approve in advance, just fix it", "en"),
    ("diwali sale ka roas achnak gir gaya, kya raeson hai?", "hinglish"),
    ("ruko, pehle batao Hair Care ka is hafte kya haal hai?", "hinglish"),
    ("theek hai, haan teeno pause kar do", "hinglish"),
    ("आज की priorities बताइए", "hi"),
    ("वापस चालू करो", "hi"),
    ("ok", None), ("Video 07?", None), ("👍", None),
    # review 2: "hum" is ASR for "hmm"; "do" and action verbs are used as is in Hinglish
    ("hum", None), ("hum, pause them", "en"), ("pause kar do", "hinglish"), ("yes kar do", "hinglish"),
    ("stop kar do", "hinglish"), ("do it", "en"), ("show me the spend", "en"),
])
def test_detect_language(text, lang):
    assert detect_language(text) == lang


async def test_the_confirmation_question_follows_the_buyers_latest_language(story):
    """QA Q1: English buyers heard "Haan ya nahi boliye", above all when they said "Diwali"."""
    t, _, _ = story
    t.note_buyer_text("why did the Diwali sale tank yesterday?")
    d = await t.dispatch("diagnose_roas_change", {"campaign": "Diwali Sale"})
    assert d["proposal"]["confirm_line"] == EN_PAUSE3
    t.note_buyer_text("kyun gira Wedding Season Sale ka ROAS?")  # a switch mid-conversation is followed
    d = await t.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale"})
    assert d["proposal"]["confirm_line"] == HI_PAUSE3
    t.note_buyer_text("ok")  # no signal: keeps Hinglish
    assert t.buyer_language == "hinglish"
    t.note_buyer_text("इन्हें रोक दो")
    p = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [GIVER], "reason": "r"})
    assert p["confirm_line"] == "क्या मैं Advantage+ Audience ad set pause कर दूँ? हाँ या नहीं बोलिए।"


async def test_budget_shift_and_undo_questions_are_built_from_the_proposal(story):
    t, _, _ = story
    t.note_buyer_text("move 2400 from advantage to past purchasers please")
    s = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 2400})
    assert s["confirm_line"] == ("Shall I move ₹2,400 a day from Advantage+ Audience to Past Purchasers 365d? Say yes "
                                 "to go ahead, or no.")
    assert (await yes(t, s["proposal_id"]))["state"] == "DONE"
    t.note_buyer_text("isko wapas kar do")
    u = await t.dispatch("propose_undo", {})
    assert u["confirm_line"] == ("Kya main budget move wapas kar doon: Past Purchasers 365d ka budget ₹8,000 aur "
                                 "Advantage+ Audience ka ₹11,000? Haan ya nahi boliye.")


# ------------------------------------------------------------------ Q2 execute in the proposing turn
async def test_execute_in_the_proposing_turn_says_ask_and_wait(story):
    t, meta, by_name = story
    t.note_buyer_text("वापस चालू करो")
    p = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [GIVER], "reason": "r"})
    r = await t.dispatch("execute_approved_action", {"proposal_id": p["proposal_id"]})
    assert not r["ok"] and "not clearly approved" in r["error"]  # the gate's own words stay
    assert "never carried out in the same turn as its proposal" in r["error"]
    assert "Ask the buyer and wait for their answer" in r["error"] and p["confirm_line"] in r["error"]
    assert r["error"].endswith("Speak to the buyer in Hindi.")
    assert meta.objects[by_name[GIVER]].status == "ACTIVE"
    assert "never in this same turn" in p["next_step"]


def test_prompt_rules_for_the_qa_findings():
    for rule in ("Mirror the language of the buyer's LAST message", "Names and Indian context are NOT a language signal",
                 "NEVER call execute_approved_action in the same turn", "Ask a yes/no question only while a proposal",
                 "exactly as they said them", "Your FIRST sentence names the cause",
                 "A pre-approval never changes what the tools found", "the waiting proposal is dropped"):
        assert rule in SYSTEM_PROMPT, rule
    assert "Use ONLY the version in the buyer's language" not in SYSTEM_PROMPT  # no paired example lines any more


async def test_period_is_described_as_the_buyers_own_words(story):
    t, _, _ = story
    decl = {d.name: d for d in t.declarations()}
    for name in ("get_performance", "drill_down", "get_breakdown"):
        assert "Never rewrite them" in decl[name].parameters.properties["period"].description
    r = await t.dispatch("get_performance", {"campaign": "Hair Care Evergreen", "period": "next week"})
    assert not r["ok"] and "in the future" in r["error"]
    r = await t.dispatch("get_breakdown", {"dimension": "region", "period": "kal"})
    assert r["ok"] and r["start"] == r["end"] == "2026-12-03"


async def test_diagnosis_asks_for_the_cause_creative_first(story):
    """QA Q6: a first sentence about the timing ("only two days since the switch") left out Video 07."""
    t, _, _ = story
    d = await t.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale"})
    assert "Your FIRST sentence names the creative Video 07 and the 3 ad sets running it" in d["next_step"]


# ------------------------------------------------------------------ G2 figures on the proposal
async def test_proposals_carry_the_figures_the_buyer_may_hear(story):
    t, _, by_name = story
    d = await t.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale"})
    items = d["proposal"]["items"]
    assert d["proposal"]["figures_day"].startswith("yesterday") and len(items) == 3
    for i in items:
        assert i["status_now"] == "ACTIVE" and i["daily_budget_now"].startswith("₹")
        assert i["spend_day"].startswith("₹") and i["roas_day"] < 1.5  # the collapsed Video 07 ad sets
    p = await t.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [GIVER], "reason": "r"})
    (item,) = p["items"]
    assert item["status_now"] == "ACTIVE" and item["spend_day"].startswith("₹") and p["figures_day"] == "yesterday"


# ------------------------------------------------------------------ review: the plan
async def test_brief_and_plan_quote_one_price_for_the_budget_move(story):
    """R1: brief ₹5,815 (a 30% raise) vs plan ₹3,743 (the ₹2,400 move) for the same capped winner."""
    t, _, _ = story
    b = await t.dispatch("morning_brief", {})
    shift = next(x for x in t.plan if x["kind"] == "shift_budget")
    item = next(o for o in b["opportunities"] if o["fix_id"] == shift["fix_id"])
    assert item["impact_inr_per_day"] == shift["impact_inr_per_day"] == 3743.34
    assert item["impact_formula"] == shift["impact_formula"]


async def test_campaign_plan_moves_the_same_money_as_the_account_plan(story):
    """R4: the Bestseller Combos plan took ₹1,500 from Value Seekers; the account plan takes ₹2,400 from
    Advantage+ (the campaign-only findings lost the donor exclusions)."""
    t, _, by_name = story
    await t.dispatch("fix_plan", {})
    account = next(x for x in t.plan if x["kind"] == "shift_budget")["action"]
    r = await t.dispatch("fix_plan", {"campaign": "Bestseller Combos"})
    shift = next(x for x in t.plan if x["kind"] == "shift_budget")
    assert shift["action"] == account and account["from_ad_set_id"] == by_name[GIVER]
    assert [x["fix_id"] for x in t.plan] == ["F3", "F4", "F7", "F8"]  # the account plan's ids (voice run, L16)
    assert all(x["campaign_name"] == "Bestseller Combos" for x in t.plan) and r["message"].startswith("4 fixes")


async def test_plan_uses_the_deployments_step_limit(story):
    """R7."""
    t, _, _ = story
    t.s = replace(t.s, max_budget_change_pct=20.0)
    await t.dispatch("fix_plan", {})
    assert next(x for x in t.plan if x["kind"] == "shift_budget")["action"]["amount_inr"] == 1600.0  # 8,000 x 20%


async def test_rerunning_the_plan_keeps_a_waiting_fix_linked_to_its_proposal(story):
    """R10: a re-run while F1 waited for its yes made a fresh F1 "open", and the yes no longer marked it done."""
    t, _, _ = story
    await t.dispatch("fix_plan", {})
    p = await t.dispatch("propose_fix", {"fix_id": "F1"})
    await t.dispatch("morning_brief", {})
    f1 = next(x for x in t.plan if x["fix_id"] == "F1")
    assert (f1["status"], f1["proposal_id"]) == ("proposed", p["proposal_id"])
    assert (await yes(t, p["proposal_id"]))["state"] == "DONE" and f1["status"] == "done"


async def test_a_partly_done_budget_move_is_not_proposed_again(story):
    """R5: a PARTIAL shift proposed again would cut the giver a second time."""
    t, _, _ = story
    await t.dispatch("fix_plan", {})
    shift = next(x for x in t.plan if x["kind"] == "shift_budget")
    shift["status"] = "partial"
    r = await t.dispatch("propose_fix", {"fix_id": shift["fix_id"]})
    assert not r["ok"] and "only partly done" in r["error"] and t.gate.current() is None


async def test_undoing_a_fix_reopens_it(story):
    """R6: after the undo ran, F1 still said "done", so it could not be proposed again."""
    t, meta, _ = story
    await t.dispatch("fix_plan", {})
    p = await t.dispatch("propose_fix", {"fix_id": "F1"})
    assert (await yes(t, p["proposal_id"]))["state"] == "DONE"
    u = await t.dispatch("propose_undo", {})
    assert (await yes(t, u["proposal_id"]))["state"] == "DONE"
    f1 = next(x for x in t.plan if x["fix_id"] == "F1")
    assert (f1["status"], f1["proposal_id"]) == ("open", None)
    again = await t.dispatch("propose_fix", {"fix_id": "F1"})
    assert again["ok"] and len(again["items"]) == 3
