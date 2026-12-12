"""AdPilot as an ADK agent, for Vertex AI Agent Engine and Gemini Enterprise (typed chat).

A coordinator routes each message to one of two sub-agents: the analyst (read-only: numbers, drill-downs,
breakdowns, the morning brief and the fix plan) and the operator (the only one with write tools). They are
`sub_agents` reached by transfer, never AgentTool: transfer keeps the user's own message and the session, which the
gate needs; AgentTool would run the operator in a nested session on a message the coordinator wrote.

The same tools and the same approval gate as the voice server. The difference is where the user's answer
comes from: here it is the user's typed message (tool_context.user_content). A proposal and its approval
must be in DIFFERENT user messages, so "pause them and yes do it" in one message never runs a change
without the user first seeing exactly what will change.
The gate's state lives in ADK session state, so it survives between turns and across Agent Engine replicas.

Who may approve: when APPROVERS is set, only those signed-in users (ADK's user_id, the same identity the audit
records) may say yes. Anyone else can read and propose; their replies are not taken as answers, and
execute_approved_action refuses them ("approval_refused_not_approver" in the audit). The voice app (Cloud Run) has
no Google identity, so it has no allow-list and is unchanged.
"""
from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from google.adk.agents import Agent
from google.adk.models import Gemini
from google.adk.tools import ToolContext
from google.genai import types

from adpilot.audit import AuditLog
from adpilot.config import load_settings
from adpilot.data.store import PerformanceStore
from adpilot.gate import ActionGate, GateError
from adpilot.platforms.factory import make_platforms
from adpilot.tools import AgentTools, load_catalog_or_scenario
from adpilot.voice.prompt import LANGUAGE, NUMBERS, PERSONA, READ_RULES, SAFETY, WRITE_RULES

STATE_KEY = "adpilot_gate"
PLAN_KEY = "adpilot_plan"  # the latest fix plan, so "do F2" in a later message finds it
PROPOSAL_INVOCATION_KEY = "adpilot_proposal_invocation"
# Loop-independent resources (settings, catalog, the store, which reads via asyncio.to_thread): one per process.
_shared: dict = {}
# Loop-bound resources (httpx clients, asyncio.Locks in the audit log and per session): one set per running event
# loop, because Agent Engine may run each query in a new loop and a client from a closed loop fails with
# "Event loop is closed". Keyed by id(loop); the weakref guards against a reused id.
_per_loop: dict[int, tuple[weakref.ref, dict]] = {}


def _resources() -> dict:
    if not _shared:
        s = load_settings()
        _shared.update(settings=s, store=PerformanceStore(s), catalog=load_catalog_or_scenario(s))
    loop = asyncio.get_running_loop()
    entry = _per_loop.get(id(loop))
    if entry is not None and entry[0]() is loop:
        return entry[1]
    for k, (ref, _) in list(_per_loop.items()):  # drop sets whose loop is gone or closed
        old = ref()
        if old is None or old.is_closed():
            del _per_loop[k]
    s = _shared["settings"]
    r = dict(_shared, platforms=make_platforms(s), audit=AuditLog(s), session_locks={})
    _per_loop[id(loop)] = (weakref.ref(loop), r)
    return r


def _session_id(ctx: ToolContext) -> str:
    session = getattr(ctx, "session", None)
    return str(getattr(session, "id", "") or "")


@asynccontextmanager
async def _gate_lock(ctx: ToolContext) -> AsyncIterator[None]:
    """Serialise the tools that load, change and save the gate state of one session. ADK can run parallel
    function calls concurrently; without this two calls rebuild the gate from the same state and race
    (a proposal executed twice, or one call's saved state overwriting the other's)."""
    locks: dict[str, asyncio.Lock] = _resources()["session_locks"]
    lock = locks.setdefault(_session_id(ctx), asyncio.Lock())
    async with lock:
        yield


_ACTOR_MAX = 254  # the longest valid email address


def _actor(ctx: ToolContext) -> str:
    """The signed-in user who sent this message, for the audit log: ADK's user_id (under Gemini Enterprise, the
    user's identity / email), else the session's user_id. "" makes the gate fall back to OPERATOR_NAME. Only the
    id is used; control characters are dropped and the length capped so a record stays one clean JSONL line."""
    for uid in (getattr(ctx, "user_id", None), getattr(getattr(ctx, "session", None), "user_id", None)):
        uid = "".join(ch for ch in str(uid or "") if ch.isprintable()).strip()
        if uid:
            return uid[:_ACTOR_MAX]
    return ""


def _may_approve(ctx: ToolContext) -> bool:
    """True when APPROVERS is empty (anyone signed in) or lists this message's user (emails compare by case)."""
    approvers = _resources()["settings"].approvers
    return not approvers or _actor(ctx).lower() in approvers


def _not_approver_line() -> str:
    return f"Only an approver can make this change; ask {_resources()['settings'].approvers[0]} to say yes."


def _tools(ctx: ToolContext) -> AgentTools:
    r = _resources()
    # actor = the user of THIS message, so approval_* and execution_* name whoever said yes
    gate = ActionGate(r["platforms"], r["audit"], r["settings"], session_id=_session_id(ctx), actor=_actor(ctx),
                      clock=time.time)  # wall clock: state may move between processes
    gate.load_state(ctx.state.get(STATE_KEY))
    t = AgentTools(r["settings"], r["store"], r["platforms"], gate, r["catalog"])
    t.load_plan_state(ctx.state.get(PLAN_KEY))
    t.note_buyer_text(_user_text(ctx))  # confirmation questions in the language of this message
    return t


def _save(ctx: ToolContext, t: AgentTools) -> None:
    ctx.state[STATE_KEY] = t.gate.to_state()
    _save_plan(ctx, t)


def _save_plan(ctx: ToolContext, t: AgentTools) -> None:
    """Fix statuses follow the gate (proposed, done, declined), so the plan is saved with every gate change."""
    if t.plan or ctx.state.get(PLAN_KEY):
        ctx.state[PLAN_KEY] = t.plan_state()


def _user_text(ctx: ToolContext) -> str:
    c = getattr(ctx, "user_content", None)
    return " ".join(p.text for p in (c.parts or []) if getattr(p, "text", None)) if c else ""


RECORDED_INVOCATION_KEY = "adpilot_reply_recorded_in"


async def record_reply(callback_context) -> None:
    """before_agent_callback: every user message that arrives while a proposal is waiting is judged by the gate,
    whatever the model then does. A "no" closes the proposal at once, so a later, unrelated "okay thanks" can never
    approve it (the voice app does the same with every transcript). It runs on the coordinator and on both
    sub-agents, because the runner sends a message straight to the sub-agent that replied last; a transfer inside one
    message runs it again, so a message already recorded is skipped."""
    ctx = callback_context
    if (not ctx.state.get(STATE_KEY) or ctx.state.get(PROPOSAL_INVOCATION_KEY) == ctx.invocation_id
            or ctx.state.get(RECORDED_INVOCATION_KEY) == ctx.invocation_id):
        return
    text = _user_text(ctx)
    if not text or not _may_approve(ctx):  # a non-approver's yes must not approve a proposal an approver then runs
        return
    async with _gate_lock(ctx):
        t = _tools(ctx)
        p = t.gate.current()
        if p is None or p.state not in ("PENDING", "APPROVED"):
            return
        await t.gate.record_user_utterance(text, source="text")
        ctx.state[RECORDED_INVOCATION_KEY] = ctx.invocation_id
        _save(ctx, t)
    return


async def list_campaigns(tool_context: ToolContext) -> dict:
    """List the Meta campaigns with their ad sets."""
    return await _tools(tool_context).list_campaigns()


async def get_performance(campaign: str = "", period: str = "last 7 days", tool_context: ToolContext = None) -> dict:
    """Read-only. Spend, revenue, ROAS, purchases and CPA for one campaign (with its ad sets) or the whole account.

    Args:
        campaign: Campaign name as the user said it, e.g. "Wedding Season Sale". Empty for the whole account.
        period: Exactly the user's own time words, unchanged: "yesterday", "kal", "last 7 days",
            "next week", "this week", "2023", or "YYYY-MM-DD to YYYY-MM-DD". Never rewrite them ("next week" is not
            "this week"); the tool says when a period is in the future or has no data. Default "last 7 days".
    """
    return await _tools(tool_context).dispatch("get_performance", {"campaign": campaign, "period": period})


async def diagnose_roas_change(campaign: str, day: str = "yesterday", tool_context: ToolContext = None) -> dict:
    """Read-only. Explains why a campaign's ROAS changed on a day versus its previous 7 days: the ad sets that
    caused it, the shared creative, money burned, and recommended actions with object ids.

    Args:
        campaign: Campaign name as the user said it.
        day: Day to explain, default "yesterday". Hindi "kal" in a past-tense question means yesterday.
    """
    # The analyst never proposes: the operator does, after the transfer, so no gate lock or save is needed here.
    return await _tools(tool_context).dispatch("diagnose_roas_change",
                                               {"campaign": campaign, "day": day, "auto_propose": False})


async def drill_down(campaign: str = "", ad_set: str = "", level: str = "", period: str = "last 7 days",
                     tool_context: ToolContext = None) -> dict:
    """Read-only. Compares a period with the one before it, one level down: the account by campaign, a campaign
    by ad set, an ad set by ad. Spend, ROAS, CTR, the change, and for ads the frequency.

    Args:
        campaign: Campaign name as the user said it. Empty for the whole account.
        ad_set: Ad set name (or a unique part of it). Overrides campaign.
        level: "campaign", "ad_set" or "ad". Default: one level below the scope. "ad" for which ad or creative.
        period: Exactly the user's own time words, unchanged: "yesterday", "kal", "last 7 days",
            "next week", "this week", "2023", or "YYYY-MM-DD to YYYY-MM-DD". Never rewrite them ("next week" is not
            "this week"); the tool says when a period is in the future or has no data. Default "last 7 days";
            compared with the same number of days before.
    """
    return await _tools(tool_context).dispatch("drill_down", {"campaign": campaign, "ad_set": ad_set,
                                                              "level": level, "period": period})


async def get_breakdown(dimension: str, campaign: str = "", ad_set: str = "", period: str = "last 14 days",
                        tool_context: ToolContext = None) -> dict:
    """Read-only. Splits the account, a campaign or an ad set by one dimension and flags leaks (at least 10% of
    spend at 60% or less of the rest's ROAS) and strong slices.

    Args:
        dimension: "placement", "age", "gender", "device" or "region".
        campaign: Campaign name as the user said it. Empty for the whole account.
        ad_set: Ad set name (or a unique part of it). Overrides campaign.
        period: Exactly the user's own time words, unchanged: "yesterday", "kal", "last 7 days",
            "next week", "this week", "2023", or "YYYY-MM-DD to YYYY-MM-DD". Never rewrite them ("next week" is not
            "this week"); the tool says when a period is in the future or has no data. Default "last 14 days" ("Kerala ka kal ka ROAS": region,
            period "kal").
    """
    return await _tools(tool_context).dispatch("get_breakdown", {"dimension": dimension, "campaign": campaign,
                                                                 "ad_set": ad_set, "period": period})


async def find_creative_fatigue(campaign: str = "", tool_context: ToolContext = None) -> dict:
    """Read-only. Ads whose frequency climbed while CTR and ROAS fell over the last 21 days.

    Args:
        campaign: Campaign name as the user said it. Empty for the whole account.
    """
    return await _tools(tool_context).dispatch("find_creative_fatigue", {"campaign": campaign})


async def find_budget_winners(tool_context: ToolContext = None) -> dict:
    """Read-only. Ad sets that spend their full daily budget at a ROAS well above the account's."""
    return await _tools(tool_context).dispatch("find_budget_winners", {})


async def morning_brief(tool_context: ToolContext = None) -> dict:
    """Read-only. What broke overnight and what to know: yesterday against the 7 days before, the issues and
    opportunities ranked by estimated rupee impact a day, and the campaigns that need nothing."""
    t = _tools(tool_context)
    r = await t.dispatch("morning_brief", {})
    _save_plan(tool_context, t)
    return r


async def fix_plan(campaign: str = "", tool_context: ToolContext = None) -> dict:
    """Read-only. Ranked fixes with an estimated rupee impact a day. Each is either a change AdPilot can make
    (its own yes) or advice for Ads Manager. Says plainly when nothing needs fixing.

    Args:
        campaign: Campaign name as the user said it. Empty for the whole account.
    """
    t = _tools(tool_context)
    r = await t.dispatch("fix_plan", {"campaign": campaign})
    _save_plan(tool_context, t)
    return r


async def get_ad_set_status(ad_set_ids: list[str], tool_context: ToolContext = None) -> dict:
    """Read-only. Current live status of ad sets.

    Args:
        ad_set_ids: Object ids (preferred) or exact names.
    """
    return await _tools(tool_context).dispatch("get_ad_set_status", {"ad_set_ids": ad_set_ids})


async def propose_action(action: str, ad_set_ids: list[str], reason: str, budget_change_pct: float = 0.0,
                         tool_context: ToolContext = None) -> dict:
    """Prepare a change for the user's approval. Changes NOTHING yet. Returns a proposal_id; then ask the user
    a clear yes/no question and wait for their next message.

    Args:
        action: PAUSE, ACTIVATE or SET_BUDGET.
        ad_set_ids: Object ids from the diagnosis.
        reason: One sentence: why, with the key numbers.
        budget_change_pct: Only for SET_BUDGET, e.g. -20 for a 20% cut.
    """
    return await _propose(tool_context, "propose_action", {"action": action, "ad_set_ids": ad_set_ids,
                                                            "reason": reason, "budget_change_pct": budget_change_pct})


async def propose_budget_shift(from_ad_set: str, to_ad_set: str, amount_inr: float, reason: str = "",
                               tool_context: ToolContext = None) -> dict:
    """Prepare moving daily budget from one ad set to another: ONE proposal with two budget changes. Changes
    NOTHING yet. The amount is capped so both budgets stay within the 30% per step and ₹500 floor limits (the
    result says so). Then ask one yes/no question and wait for the user's next message.

    Args:
        from_ad_set: Ad set to take budget from (name or id).
        to_ad_set: Ad set to give it to (name or id).
        amount_inr: Rupees a day to move, e.g. 2400.
        reason: One sentence: why, with the key numbers.
    """
    return await _propose(tool_context, "propose_budget_shift", {"from_ad_set": from_ad_set, "to_ad_set": to_ad_set,
                                                                  "amount_inr": amount_inr, "reason": reason})


async def propose_fix(fix_id: str, tool_context: ToolContext = None) -> dict:
    """Prepare ONE fix from the latest fix plan or morning brief by its id, e.g. "F1". Changes nothing yet; then
    ask yes/no. Advice-only fixes are refused: they are made in Ads Manager.

    Args:
        fix_id: The fix id, e.g. "F1".
    """
    return await _propose(tool_context, "propose_fix", {"fix_id": fix_id})


async def _propose(ctx: ToolContext, name: str, args: dict) -> dict:
    """Every proposing tool: under the session lock, and marked as made in this message so it cannot be approved
    by the same message that asked for it."""
    async with _gate_lock(ctx):
        t = _tools(ctx)
        r = await t.dispatch(name, args)
        if r.get("ok"):
            ctx.state[PROPOSAL_INVOCATION_KEY] = ctx.invocation_id
            if not _may_approve(ctx):  # say so with the proposal, not after the user has said yes
                r["approver_needed"] = _not_approver_line()
        _save(ctx, t)
        return r


async def execute_approved_action(proposal_id: str, tool_context: ToolContext = None) -> dict:
    """Carry out a proposal AFTER the user answered it in a new message. The server checks the user's own
    words; if they did not clearly say yes, it refuses and nothing changes.

    Args:
        proposal_id: The id returned by propose_action, propose_budget_shift, propose_fix or propose_undo.
    """
    async with _gate_lock(tool_context):
        if not _may_approve(tool_context):
            await _resources()["audit"].write("approval_refused_not_approver", session_id=_session_id(tool_context),
                                              actor=_actor(tool_context), proposal_id=proposal_id,
                                              text=_user_text(tool_context))
            return {"ok": False, "error": _not_approver_line() + " Nothing was changed."}
        if tool_context.state.get(PROPOSAL_INVOCATION_KEY) == tool_context.invocation_id:
            return {"ok": False,
                    "error": "The buyer has not seen this proposal yet. Show it and ask for a yes or no first."}
        t = _tools(tool_context)
        if tool_context.state.get(RECORDED_INVOCATION_KEY) != tool_context.invocation_id:
            await t.gate.record_user_utterance(_user_text(tool_context), source="text")
        t.gate.sleep = _no_wait
        r = await t.dispatch("execute_approved_action", {"proposal_id": proposal_id})
        _save(tool_context, t)
        return r


async def propose_undo(tool_context: ToolContext = None) -> dict:
    """Prepare the reverse of the last completed change. Needs a yes/no like any change."""
    return await _propose(tool_context, "propose_undo", {})


async def recent_changes(day: str = "today", tool_context: ToolContext = None) -> dict:
    """Read-only oversight for a team lead: what AdPilot changed on Meta on a day, who approved each
    change (the signed-in user), in what words and how (voice, typed or button), and how many proposals were
    declined. Use it for "what changed today?", "who approved the pause?", "aaj kya badla?".

    Args:
        day: "today", "yesterday" or a date like "2026-12-05".
    """
    return await _tools(tool_context).dispatch("recent_changes", {"day": day})


async def _no_wait(_: float) -> None:
    return None


TEXT_CHANNEL = """
CHANNEL (these rules override the spoken-style rules above)
You are in a typed chat inside Gemini Enterprise, not on a call.
- Language: reply in the language and script of the user's LATEST message. An English message gets an English
  reply even if earlier messages were in Hinglish.
- Numbers are written, not spoken: "ROAS 0.7", "₹47,573", "−44%". Never spell numbers as words.
"""

APPROVAL_IN_NEXT_MESSAGE = """
APPROVAL
- Format: one short line on what will change, then a compact list of the ad sets to change (name, spend, ROAS or
  budget before and after), then end with the question on its own line, e.g. "Shall I pause these 3 ad sets? Reply
  yes or no."
- Approval must come in the user's NEXT message, after they have seen the proposal. If the request itself
  already says "yes / I approve / do it", still create the proposal and ask; never call execute_approved_action
  in the same turn as a propose tool.
- If the buyer says yes but no proposal is waiting (they answered a suggestion, or the proposal was closed), that
  yes approves nothing: make the proposal now and ask once, saying in one short clause why you ask again, e.g.
  "Nothing was set up yet, so here is the exact change:".
- If a proposal result has "approver_needed", show the change, then say that line instead of asking yes or no.
- A proposal's items carry each ad set's status, budget and, for a pause, its spend and ROAS on the day: the
  figures to show (NUMBERS above).
- A question about performance, a "why" or a request for the plan → transfer to the analyst.
"""

PERSONA_TEXT = PERSONA.replace("You are AdPilot, a voice co-pilot", "You are AdPilot, a co-pilot")

ANALYST_DESC = ("Reads Meta performance and explains it: numbers, drill-down to ad sets and ads, breakdowns, creative "
                "fatigue, budget-capped winners, morning brief, ranked fix plan. Never changes anything.")
OPERATOR_DESC = ("Makes approved changes to Meta ad sets: pause, resume, budget change, budget move between two ad "
                 "sets, one fix from the plan, undo. Always proposes first; executes only after the buyer's yes in a "
                 "later message.")

COORDINATOR_PROMPT = PERSONA_TEXT + """
You only route. Never state a number and never answer a performance question yourself.
- Questions, numbers, "why", the morning brief, the fix plan, "what changed / who approved it" → transfer to analyst.
- A request to change something, a yes or no to a waiting proposal, "do fix F2", "undo" → transfer to operator.
- "What can you do?" → answer in two lines: you read Meta performance (drill-downs, breakdowns, tired creatives,
  a ranked fix plan) and, with the buyer's yes, pause or resume ad sets and change or move budgets.
""" + LANGUAGE + NUMBERS + SAFETY + TEXT_CHANNEL

ANALYST_PROMPT = PERSONA_TEXT + LANGUAGE + READ_RULES + """
HANDING OVER (these rules override any "offer" in the rules above)
- You never ask a yes/no question: no "Would you like me to pause...?", "Shall I...?", "Should I go ahead?". You
  have no proposal behind such a question, so the buyer's yes could not approve anything and they would have to
  say yes twice.
- When a result recommends a change (e.g. the diagnosis recommends pausing ad sets), or the buyer asks for one, say
  the finding in at most 3 sentences and then, in this SAME reply, call transfer_to_agent with agent_name
  "operator". The operator makes the proposal and asks the one yes/no question. Never claim a change.
- Plan and brief: read the fixes, then end with a statement, not a question, e.g. "Say 'do F1' and I'll set it up."
- A yes, a no or "do it" from the buyer → transfer to the operator.
- Oversight: for "what changed today / who approved it / aaj kya badla", call recent_changes and answer with a
  short list: time (IST), what changed, who approved it (the approver's identity as recorded, e.g. their email,
  never just "you") and how (their exact words, quoted). It changes nothing.
- Format: one short paragraph, then at most a compact list.
""" + NUMBERS + SAFETY + TEXT_CHANNEL

OPERATOR_PROMPT = PERSONA_TEXT + LANGUAGE + WRITE_RULES + NUMBERS + SAFETY + TEXT_CHANNEL + APPROVAL_IN_NEXT_MESSAGE


def _model() -> Gemini:
    """A fresh model per agent, retrying 429 / 503 ("model is experiencing high demand") with backoff instead of
    failing the user's turn. The location is Vertex only: an AI Studio key has no locations."""
    s = load_settings()
    return Gemini(model=s.text_model,
                  **({"client_kwargs": {"location": s.text_model_location}}
                     if s.text_model_location and s.use_vertex else {}),
                  retry_options=types.HttpRetryOptions(attempts=8, initial_delay=2.0, max_delay=60.0, exp_base=2.0,
                                                       http_status_codes=[408, 429, 500, 502, 503, 504]))


analyst = Agent(
    name="analyst", model=_model(), description=ANALYST_DESC, instruction=ANALYST_PROMPT,
    tools=[list_campaigns, get_performance, drill_down, get_breakdown, diagnose_roas_change, find_creative_fatigue,
           find_budget_winners, morning_brief, fix_plan, get_ad_set_status, recent_changes],
    before_agent_callback=record_reply,
)
operator = Agent(
    name="operator", model=_model(), description=OPERATOR_DESC, instruction=OPERATOR_PROMPT,
    tools=[list_campaigns, get_ad_set_status, propose_action, propose_budget_shift, propose_fix,
           execute_approved_action, propose_undo],
    before_agent_callback=record_reply,
)
root_agent = Agent(
    name="adpilot", model=_model(),
    description="Meta ads co-pilot: diagnoses performance and, with the buyer's approval, pauses/resumes ad sets "
                "and changes or moves budgets.",
    instruction=COORDINATOR_PROMPT, sub_agents=[analyst, operator], before_agent_callback=record_reply,
)

__all__ = ["GateError", "root_agent"]
