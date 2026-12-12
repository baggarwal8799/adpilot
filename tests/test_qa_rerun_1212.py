"""Fixes from the QA live rerun of 12 Dec (Q7-Q12): mixed-script Hindi is Hindi, a capped change says so in its
question, the question can be re-asked in a new language, tool results never carry tool names the model could
speak, a "where should I raise budget?" question proposes nothing, and a pre-approval never hides the top fix."""
from __future__ import annotations

import re
from datetime import date

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.store import PerformanceStore
from adpilot.gate import ActionGate
from adpilot.language import detect_language
from adpilot.tools import BRIEF_NEXT_STEP, PLAN_NEXT_STEP, AgentTools
from adpilot.voice.prompt import SYSTEM_PROMPT
from tests.fakes import load_scenario_db, meta_for

AS_OF = date(2026, 12, 4)
GIVER, TAKER = "AO | Advantage+ Audience | Static 09", "BC | Past Purchasers 365d | Collection 61"
TOOL_NAMES = ("list_campaigns", "get_performance", "diagnose_roas_change", "drill_down", "get_breakdown",
              "find_creative_fatigue", "find_budget_winners", "morning_brief", "fix_plan", "get_ad_set_status",
              "propose_action", "propose_budget_shift", "propose_fix", "execute_approved_action", "propose_undo",
              "recent_changes", "transfer_to_agent")
SPOKEN_RISK = re.compile(r"\b(?:" + "|".join(TOOL_NAMES) + r")\b|\bthe user\b|propose_\*", re.IGNORECASE)


async def no_sleep(_):
    return None


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    s = Settings()
    cat = load_scenario_db(s.sqlite_path, AS_OF)
    meta = meta_for(cat)
    gate = ActionGate({"meta": meta}, AuditLog(s), s, sleep=no_sleep)
    return AgentTools(s, PerformanceStore(s), {"meta": meta}, gate, cat)


# ------------------------------------------------------------------ Q7 mixed script
@pytest.mark.parametrize("text", ["the wedding sale का ROAS कल क्यों गिरा?", "wedding sesaon sale का ROAS कल क्यों गिरा?",
                                  "weding season sale का ROAS कल क्यों गिरा?", "diwali sale का ROAS कल क्यों गिरा?",
                                  "Creator 41 का creative बदल दो", "सिर्फ men वाला pause करो"])
def test_any_devanagari_word_makes_the_message_hindi(text):
    assert detect_language(text) == "hi"


def test_a_devanagari_word_in_mostly_english_text_is_still_a_hindi_speaker():
    assert detect_language("pause the ads please, ठीक?") == "hinglish"
    assert detect_language("Why did the Diwali sale ROAS drop?") == "en"


# ------------------------------------------------------------------ Q8 a capped change says so
async def test_a_capped_raise_says_it_was_capped_in_the_question(tools):
    p = await tools.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [TAKER], "reason": "r",
                                                "budget_change_pct": 50})
    assert p["ok"], p
    line = p["confirm_line"]
    assert line.startswith("I can change a daily budget by at most 30% at a time, not 50%. Shall I change")
    assert "₹8,000 to ₹10,400" in line
    assert p["confirm_lines"]["hi"].startswith("एक बार में daily budget ज़्यादा से ज़्यादा 30% बदल सकता हूँ, 50% नहीं।")
    plain = await tools.dispatch("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [TAKER], "reason": "r",
                                                    "budget_change_pct": 20})
    assert plain["confirm_line"].startswith("Shall I change")


async def test_a_capped_move_says_it_was_capped_in_the_question(tools):
    s = await tools.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 50_000})
    assert s["ok"] and s["amount"] != "₹50,000"
    assert s["confirm_line"].startswith(f"Within the budget limits I can move at most {s['amount']} a day, not "
                                        "₹50,000. Shall I move")
    ok = await tools.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 2400})
    assert ok["confirm_line"].startswith("Shall I move ₹2,400 a day")


# ------------------------------------------------------------------ Q11 the question in the buyer's new language
async def test_every_proposal_carries_its_question_in_each_language_and_a_reask_follows_the_switch(tools):
    tools.note_buyer_text("pause the Advantage+ one")
    p = await tools.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [GIVER], "reason": "r"})
    assert set(p["confirm_lines"]) == {"en", "hinglish", "hi"} and p["confirm_line"] == p["confirm_lines"]["en"]
    assert "another language" in p["next_step"]
    tools.note_buyer_text("ye kya hai, kitna kharch hua?")  # switched before answering
    r = await tools.dispatch("execute_approved_action", {"proposal_id": p["proposal_id"]})
    assert not r["ok"] and p["confirm_lines"]["hinglish"] in r["error"]


# ------------------------------------------------------------------ Q9 nothing speakable names a tool
def _speakable(obj, key: str = "") -> list[str]:
    """Every next_step, note and error string in a tool result (the parts the model may repeat)."""
    if isinstance(obj, dict):
        return [s for k, v in obj.items() for s in _speakable(v, k)]
    if isinstance(obj, list):
        return [s for v in obj for s in _speakable(v, key)]
    return [obj] if isinstance(obj, str) and key in ("next_step", "notes", "error", "advice_note", "note") else []


async def test_no_tool_result_names_a_tool_or_says_the_user(tools):
    t = tools
    calls = [("propose_fix", {"fix_id": "F1"}),  # no plan yet
             ("list_campaigns", {}), ("get_performance", {"campaign": "Wedding Season Sale"}),
             ("drill_down", {"campaign": "Wedding Season Sale"}), ("get_breakdown", {"dimension": "placement"}),
             ("find_creative_fatigue", {}), ("find_budget_winners", {}), ("morning_brief", {}), ("fix_plan", {}),
             ("diagnose_roas_change", {"campaign": "Wedding Season Sale", "auto_propose": False}),
             ("diagnose_roas_change", {"campaign": "Wedding Season Sale"}),
             ("propose_action", {"action": "PAUSE", "ad_set_ids": ["Nope Nothing"], "reason": "r"}),
             ("propose_action", {"action": "SET_BUDGET", "ad_set_ids": [TAKER], "reason": "r",
                                 "budget_change_pct": 50}),
             ("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": "WS |", "amount_inr": 100}),
             ("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 2400}),
             ("propose_undo", {}), ("recent_changes", {})]
    results = [await t.dispatch(name, args) for name, args in calls]
    advice = next(x["fix_id"] for x in t.plan if not x["actionable"])
    results.append(await t.dispatch("propose_fix", {"fix_id": advice}))
    p = await t.dispatch("propose_fix", {"fix_id": "F1"})
    results += [p, await t.dispatch("execute_approved_action", {"proposal_id": p["proposal_id"]})]
    await t.gate.record_user_utterance("no", source="text")
    results.append(await t.dispatch("execute_approved_action", {"proposal_id": p["proposal_id"]}))
    said = [s for r in results for s in _speakable(r)]
    assert len(said) > 15
    bad = [s for s in said if SPOKEN_RISK.search(s)]
    assert not bad, bad


def test_the_prompt_forbids_mentioning_tools_or_the_system():
    assert "Never mention tools,\n  functions, the server or the system" in SYSTEM_PROMPT


# ------------------------------------------------------------------ Q10 a question proposes nothing
async def test_where_to_raise_budget_is_answered_and_offered_never_proposed(tools):
    r = await tools.dispatch("find_budget_winners", {})
    assert r["ok"] and r["winners"]
    assert "Do not prepare any change until the buyer asks for one" in r["next_step"]
    assert tools.gate.current() is None
    assert "कहाँ budget बढ़ाऊँ?" in SYSTEM_PROMPT and "Propose a change only when the buyer asks for one" in SYSTEM_PROMPT


# ------------------------------------------------------------------ Q12 a pre-approval never hides the top fix
async def test_plan_and_brief_tell_the_model_to_name_the_top_fix_whatever_was_said_in_advance(tools):
    r = await tools.dispatch("fix_plan", {})
    assert r["fixes"] and r["next_step"] == PLAN_NEXT_STEP
    for step in (PLAN_NEXT_STEP, BRIEF_NEXT_STEP):
        assert "(F1)" in step and "A yes said in advance approves nothing" in step
    assert "never say there is no issue" in PLAN_NEXT_STEP
    assert "Never say there is no issue when it has fixes" in SYSTEM_PROMPT


# ------------------------------------------------------------------ M13 the ad set the buyer named
PAST_CUSTOMERS = "CR | Past Customers 180d | Cross-sell"


@pytest.mark.parametrize("said", ["Advantage+ से 2400 Past Purchasers में डाल दो।",
                                  "move 2400 from Advantage+ to Past Purchasers",
                                  "पास्ट परचेज़र्स में 2400 डाल दो Advantage से"])
async def test_a_move_to_a_different_ad_set_than_the_buyer_named_is_refused(tools, said):
    """Full voice run (12 Dec, M13): the model moved the money to Past Customers; the buyer said Past Purchasers."""
    tools.note_buyer_text(said)
    r = await tools.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": PAST_CUSTOMERS,
                                                      "amount_inr": 2400})
    assert not r["ok"] and r["error"].startswith(f"Did you mean {TAKER}?") and "Nothing was proposed" in r["error"]
    assert tools.gate.current() is None


async def test_the_ad_set_the_buyer_named_is_proposed(tools):
    tools.note_buyer_text("Advantage+ से 2400 Past Purchasers में डाल दो।")
    r = await tools.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 2400})
    assert r["ok"], r


async def test_a_follow_up_naming_no_ad_set_is_not_checked(tools):
    tools.note_buyer_text("Wedding Season Sale ka ROAS kyun gira?")
    tools.note_buyer_text("haan teeno pause kar do")
    ids = [o["id"] for o in tools.objects.values() if "Video 07" in o["name"]]
    r = await tools.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": ids, "reason": "r"})
    assert r["ok"], r


async def test_a_pause_of_another_ad_set_than_the_one_named_is_refused(tools):
    tools.note_buyer_text("pause the Men 25-44 one")
    women = [o["id"] for o in tools.objects.values() if o["name"].startswith("WS | Women 25-44")]
    r = await tools.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": women, "reason": "r"})
    assert not r["ok"] and r["error"].startswith("Did you mean WS | Men 25-44 | Metros | Video 07?")


# ------------------------------------------------------------------ J1 who approved, in their words, in IST
async def test_what_changed_names_the_approver_their_words_and_the_ist_time(tools):
    from adpilot.tools import OVERSIGHT_STEP
    p = await tools.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [GIVER], "reason": "r"})
    await tools.gate.record_user_utterance("yes, pause it", source="text")
    await tools.dispatch("execute_approved_action", {"proposal_id": p["proposal_id"]})
    r = await tools.dispatch("recent_changes", {"day": "today"})
    c = r["changes"][-1]
    assert c["approved_by"] == tools.gate.actor and c["approved_with"] == "yes, pause it" and c["via"] == "text"
    assert re.fullmatch(r"\d{2}:\d{2} IST", c["time_ist"]) and r["next_step"] == OVERSIGHT_STEP
    assert "quote their exact words" in OVERSIGHT_STEP and "IST" in OVERSIGHT_STEP and "e.g. their email" in OVERSIGHT_STEP


# ------------------------------------------------------------------ J2 creatives by their display name
async def test_creative_ids_are_said_by_their_display_name_on_the_approval_card(tools):
    from adpilot.tools import creative_display
    assert creative_display("Three ad sets on creative DIW-VID-07 fell; WS-CAR-03 and AO-UGC-02 held") == \
        "Three ad sets on creative Video 07 fell; Carousel 03 and UGC 02 held"
    p = await tools.dispatch("propose_action", {"action": "PAUSE", "ad_set_ids": [GIVER],
                                                "reason": "Three ad sets on creative DIW-VID-07 fell to a ROAS of 0.70"})
    assert tools.gate.proposals[p["proposal_id"]].reason == "Three ad sets on creative Video 07 fell to a ROAS of 0.70"
    d = await tools.dispatch("diagnose_roas_change", {"campaign": "Wedding Season Sale"})
    reason = tools.gate.proposals[d["proposal"]["proposal_id"]].reason
    assert "Video 07" in reason and "WS-VID-07" not in reason
