"""AdPilot as an ADK agent, for Vertex AI Agent Engine and Gemini Enterprise (typed chat).

The same tools and the same approval gate as the voice server. The difference is where the user's answer
comes from: here it is the user's typed message (tool_context.user_content). A proposal and its approval
must be in DIFFERENT user messages, so "pause them and yes do it" in one message never runs a change
without the user first seeing exactly what will change.
The gate's state lives in ADK session state, so it survives between turns and across Agent Engine replicas.
"""
from __future__ import annotations

import asyncio
import time
import weakref
from contextlib import asynccontextmanager
from typing import AsyncIterator

from google.adk.agents import Agent
from google.adk.models import Gemini
from google.genai import types
from google.adk.tools import ToolContext

from adpilot.audit import AuditLog
from adpilot.config import load_settings
from adpilot.data.store import PerformanceStore
from adpilot.gate import ActionGate, GateError
from adpilot.platforms.factory import make_platforms
from adpilot.tools import AgentTools, load_catalog_or_scenario
from adpilot.voice.prompt import SYSTEM_PROMPT

STATE_KEY = "adpilot_gate"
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


def _tools(ctx: ToolContext) -> AgentTools:
    r = _resources()
    # actor = the user of THIS message, so approval_* and execution_* name whoever said yes
    gate = ActionGate(r["platforms"], r["audit"], r["settings"], session_id=_session_id(ctx), actor=_actor(ctx),
                      clock=time.time)  # wall clock: state may move between processes
    gate.load_state(ctx.state.get(STATE_KEY))
    return AgentTools(r["settings"], r["store"], r["platforms"], gate, r["catalog"])


def _save(ctx: ToolContext, t: AgentTools) -> None:
    ctx.state[STATE_KEY] = t.gate.to_state()


def _user_text(ctx: ToolContext) -> str:
    c = getattr(ctx, "user_content", None)
    return " ".join(p.text for p in (c.parts or []) if getattr(p, "text", None)) if c else ""


RECORDED_INVOCATION_KEY = "adpilot_reply_recorded_in"


async def record_reply(callback_context) -> None:
    """before_agent_callback: every user message that arrives while a proposal is waiting is judged by the gate,
    whatever the model then does. A "no" closes the proposal at once, so a later, unrelated "okay thanks" can never
    approve it (the voice app does the same with every transcript)."""
    ctx = callback_context
    if not ctx.state.get(STATE_KEY) or ctx.state.get(PROPOSAL_INVOCATION_KEY) == ctx.invocation_id:
        return None
    text = _user_text(ctx)
    if not text:
        return None
    async with _gate_lock(ctx):
        t = _tools(ctx)
        p = t.gate.current()
        if p is None or p.state not in ("PENDING", "APPROVED"):
            return None
        await t.gate.record_user_utterance(text, source="text")
        ctx.state[RECORDED_INVOCATION_KEY] = ctx.invocation_id
        _save(ctx, t)
    return None


async def list_campaigns(tool_context: ToolContext) -> dict:
    """List the campaigns on Meta and Google Ads."""
    return await _tools(tool_context).list_campaigns()


async def get_performance(campaign: str = "", period: str = "last 7 days", tool_context: ToolContext = None) -> dict:
    """Read-only. Spend, revenue, ROAS, purchases and CPA for one campaign (with its ad sets) or the whole account.

    Args:
        campaign: Campaign name as the user said it, e.g. "Wedding Season Sale". Empty for the whole account.
        period: "yesterday", "last 7 days", "last 30 days", "this week", or "YYYY-MM-DD to YYYY-MM-DD".
    """
    return await _tools(tool_context).dispatch("get_performance", {"campaign": campaign, "period": period})


async def diagnose_roas_change(campaign: str, day: str = "yesterday", tool_context: ToolContext = None) -> dict:
    """Read-only. Explains why a campaign's ROAS changed on a day versus its previous 7 days: the ad sets that
    caused it, the shared creative, money burned, and recommended actions with object ids.

    Args:
        campaign: Campaign name as the user said it.
        day: Day to explain, default "yesterday". Hindi "kal" in a past-tense question means yesterday.
    """
    async with _gate_lock(tool_context):  # the diagnosis can create the pause proposal itself
        t = _tools(tool_context)
        r = await t.dispatch("diagnose_roas_change", {"campaign": campaign, "day": day})
        if r.get("proposal"):
            tool_context.state[PROPOSAL_INVOCATION_KEY] = tool_context.invocation_id
        _save(tool_context, t)
        return r


async def get_ad_set_status(ad_set_ids: list[str], tool_context: ToolContext = None) -> dict:
    """Read-only. Current live status of ad sets / ad groups.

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
    async with _gate_lock(tool_context):
        t = _tools(tool_context)
        r = await t.dispatch("propose_action", {"action": action, "ad_set_ids": ad_set_ids, "reason": reason,
                                                "budget_change_pct": budget_change_pct})
        if r.get("ok"):
            tool_context.state[PROPOSAL_INVOCATION_KEY] = tool_context.invocation_id
        _save(tool_context, t)
        return r


async def execute_approved_action(proposal_id: str, tool_context: ToolContext = None) -> dict:
    """Carry out a proposal AFTER the user answered it in a new message. The server checks the user's own
    words; if they did not clearly say yes, it refuses and nothing changes.

    Args:
        proposal_id: The id returned by propose_action or propose_undo.
    """
    async with _gate_lock(tool_context):
        if tool_context.state.get(PROPOSAL_INVOCATION_KEY) == tool_context.invocation_id:
            return {"ok": False,
                    "error": "The user has not seen this proposal yet. Show it and ask for a yes or no first."}
        t = _tools(tool_context)
        if tool_context.state.get(RECORDED_INVOCATION_KEY) != tool_context.invocation_id:
            await t.gate.record_user_utterance(_user_text(tool_context), source="text")
        t.gate.sleep = _no_wait
        r = await t.dispatch("execute_approved_action", {"proposal_id": proposal_id})
        _save(tool_context, t)
        return r


async def propose_undo(tool_context: ToolContext = None) -> dict:
    """Prepare the reverse of the last completed change. Needs a yes/no like any change."""
    async with _gate_lock(tool_context):
        t = _tools(tool_context)
        r = await t.dispatch("propose_undo", {})
        if r.get("ok"):
            tool_context.state[PROPOSAL_INVOCATION_KEY] = tool_context.invocation_id
        _save(tool_context, t)
        return r


async def recent_changes(day: str = "today", tool_context: ToolContext = None) -> dict:
    """Read-only oversight for a team lead: what AdPilot changed on the ad platforms on a day, who approved each
    change (the signed-in user), in what words and how (voice, typed or button), and how many proposals were
    declined. Use it for "what changed today?", "who approved the pause?", "aaj kya badla?".

    Args:
        day: "today", "yesterday" or a date like "2026-12-05".
    """
    return await _tools(tool_context).dispatch("recent_changes", {"day": day})


async def _no_wait(_: float) -> None:
    return None


TEXT_PROMPT = SYSTEM_PROMPT.replace("You are AdPilot, a voice co-pilot", "You are AdPilot, a co-pilot") + """
CHANNEL (these rules override the spoken-style rules above)
You are in a typed chat inside Gemini Enterprise, not on a call.
- Language: reply in the language and script of the user's LATEST message. An English message gets an English
  reply even if earlier messages were in Hinglish.
- Numbers are written, not spoken: "ROAS 0.7", "₹47,573", "−44%". Never spell numbers as words.
- Format: one short paragraph for the cause, then a compact list of the ad sets to change (name, spend, ROAS),
  then end with the question on its own line, e.g. "Shall I pause these 3 ad sets? Reply yes or no."
- Oversight: for "what changed today / who approved it / aaj kya badla", call recent_changes and answer with a
  short list: time (IST), what changed, who approved it and how (their exact words). It changes nothing.
- Approval must come in the user's NEXT message, after they have seen the proposal. If the request itself
  already says "yes / I approve / do it", still create the proposal and ask; never call execute_approved_action
  in the same turn as propose_action.
"""

root_agent = Agent(
    name="adpilot",
    # retry 429 / 503 ("model is experiencing high demand") with backoff instead of failing the user's turn
    model=Gemini(model=load_settings().text_model,
                 # Vertex only: an AI Studio key has no locations.
                 **({"client_kwargs": {"location": load_settings().text_model_location}}
                    if load_settings().text_model_location and load_settings().use_vertex else {}),
                 retry_options=types.HttpRetryOptions(attempts=8, initial_delay=2.0, max_delay=60.0, exp_base=2.0,
                                                      http_status_codes=[408, 429, 500, 502, 503, 504])),
    description="Diagnoses why ad performance changed on Meta and Google Ads and, with the buyer's approval, "
                "pauses or re-activates ad sets and adjusts budgets.",
    instruction=TEXT_PROMPT,
    tools=[list_campaigns, get_performance, diagnose_roas_change, get_ad_set_status, propose_action,
           execute_approved_action, propose_undo, recent_changes],
    before_agent_callback=record_reply,
)

__all__ = ["root_agent", "GateError"]
