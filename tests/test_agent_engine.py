"""The ADK agent: its coordinator / analyst / operator structure, and the tool wrappers' per-session locking,
per-event-loop clients, plan state and audit session id."""
import asyncio
import json
import re
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent_engine"))

from google.adk.tools.agent_tool import AgentTool

from adpilot.config import Settings
from adpilot.data.store import PerformanceStore
from tests.fakes import load_scenario_db, meta_for

agent = pytest.importorskip("adpilot_agent.agent")

AS_OF = date(2026, 12, 6)


class Ctx(SimpleNamespace):
    """The parts of ADK's ToolContext the wrappers use. `state` is shared like ADK's session.state."""


def ctx(state: dict, invocation: str, text: str = "", session_id: str = "sess-42") -> Ctx:
    content = types.Content(role="user", parts=[types.Part(text=text)]) if text else None
    return Ctx(state=state, invocation_id=invocation, user_content=content, session=SimpleNamespace(id=session_id))


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    s = Settings()
    cat = load_scenario_db(s.sqlite_path, AS_OF)
    made: list[dict] = []

    def make_platforms(_s):
        made.append({"meta": meta_for(cat)})
        return made[-1]

    monkeypatch.setattr(agent, "make_platforms", make_platforms)
    monkeypatch.setattr(agent, "_shared", {"settings": s, "store": PerformanceStore(s), "catalog": cat})
    monkeypatch.setattr(agent, "_per_loop", {})
    return s, cat, made


def _first_meta_adset(cat) -> str:
    return cat["meta"]["campaigns"][0]["adsets"][0]["id"]


async def test_parallel_executes_run_once_and_audit_has_session_id(engine):
    s, cat, made = engine
    state: dict = {}
    oid = _first_meta_adset(cat)
    p = await agent.propose_action("PAUSE", [oid], "x", tool_context=ctx(state, "inv-1"))
    assert p["ok"], p
    # The user's next message says yes; the model fires the same execute twice in parallel.
    c1, c2 = ctx(state, "inv-2", "yes"), ctx(state, "inv-2", "yes")
    r1, r2 = await asyncio.gather(agent.execute_approved_action(p["proposal_id"], tool_context=c1),
                                  agent.execute_approved_action(p["proposal_id"], tool_context=c2))
    writes = [c for c in made[0]["meta"].calls if c[0] == "write"]
    assert len(writes) == 1, (writes, r1, r2)
    assert [r1.get("ok"), r2.get("ok")].count(True) == 1, (r1, r2)
    recs = [json.loads(line) for line in Path(s.audit_path).read_text().splitlines()]
    with_sid = [r for r in recs if "session_id" in r]
    assert with_sid and all(r["session_id"] == "sess-42" for r in with_sid)


async def test_parallel_proposals_see_each_other(engine):
    s, cat, _ = engine
    state: dict = {}
    ids = [a["id"] for a in cat["meta"]["campaigns"][0]["adsets"][:2]]
    r = await asyncio.gather(*(agent.propose_action("PAUSE", [i], "x", tool_context=ctx(state, "inv-1"))
                               for i in ids))
    assert all(x["ok"] for x in r)
    # The second call loaded the state the first one saved, so it superseded the first proposal instead of
    # silently overwriting it from a stale copy of the empty state.
    events = [json.loads(line)["event"] for line in Path(s.audit_path).read_text().splitlines()]
    assert events.count("proposal_created") == 2 and "proposal_superseded" in events, events


def test_platform_clients_are_per_event_loop(engine):
    _, _, made = engine

    async def grab():
        return agent._resources()

    r1 = asyncio.run(grab())
    r2 = asyncio.run(grab())
    assert r1["platforms"] is not r2["platforms"] and r1["audit"] is not r2["audit"]
    assert r1["store"] is r2["store"]  # loop-independent resources stay shared
    assert len(agent._per_loop) == 1  # the closed loop's set was dropped

    async def twice():
        return agent._resources() is agent._resources()

    assert asyncio.run(twice())


async def test_a_no_in_a_later_message_closes_the_proposal_before_any_tool_runs(engine):
    """Turn 2 'no' (the model just replies); turn 3 'okay thanks' + a wrong execute call must change nothing."""
    s, cat, made = engine
    state: dict = {}
    oid = _first_meta_adset(cat)
    p = await agent.propose_action("PAUSE", [oid], "x", tool_context=ctx(state, "inv-1"))
    await agent.record_reply(ctx(state, "inv-2", "No, keep it running"))
    await agent.record_reply(ctx(state, "inv-3", "Okay thanks"))
    r = await agent.execute_approved_action(p["proposal_id"], tool_context=ctx(state, "inv-3", "Okay thanks"))
    assert not r["ok"]
    assert not [c for c in made[0]["meta"].calls if c[0] == "write"]


async def test_yes_in_the_next_message_is_recorded_once_and_executes(engine):
    s, cat, made = engine
    state: dict = {}
    oid = _first_meta_adset(cat)
    p = await agent.propose_action("PAUSE", [oid], "x", tool_context=ctx(state, "inv-1"))
    await agent.record_reply(ctx(state, "inv-1", "yes"))  # same message that created it: ignored
    await agent.record_reply(ctx(state, "inv-2", "yes, pause it"))
    r = await agent.execute_approved_action(p["proposal_id"], tool_context=ctx(state, "inv-2", "yes, pause it"))
    assert r["ok"], r


async def test_the_analysts_diagnosis_never_proposes_and_the_operators_pause_waits_for_the_next_message(engine):
    _, _, made = engine
    state: dict = {}
    text = "Find why the Wedding Season Sale ROAS dropped and pause them, yes I approve"
    r = await agent.diagnose_roas_change("Wedding Season Sale", tool_context=ctx(state, "inv-1", text))
    assert r["ok"] and not r.get("proposal") and agent.STATE_KEY not in state
    ids = [a["object_id"] for a in r["recommended_actions"]]
    assert "transfer to the operator agent so it proposes PAUSE" in r["next_step"]
    assert "yes/no" in r["next_step"] and all(i in r["next_step"] for i in ids)
    # each cause's own spend and ROAS on the day, so no per-ad-set figure has to be made up (QA 12 Dec)
    causes = {c["object_id"]: c for c in r["cause_ad_sets"]}
    assert set(causes) == set(r["causes"]) and r["figures_day"]
    assert all(c["spend_day"].startswith("₹") and isinstance(c["roas_day"], float) for c in causes.values())
    p = await agent.propose_action("PAUSE", ids, "x", tool_context=ctx(state, "inv-1", text))  # after the transfer
    e = await agent.execute_approved_action(p["proposal_id"], tool_context=ctx(state, "inv-1", text))
    assert not e["ok"]
    assert not [c for c in made[0]["meta"].calls if c[0] == "write"]


def test_coordinator_routes_to_an_analyst_and_an_operator_by_transfer():
    root = agent.root_agent
    assert [a.name for a in root.sub_agents] == ["analyst", "operator"] and root.tools == []
    tools = {a.name: {getattr(t, "__name__", type(t).__name__) for t in a.tools} for a in root.sub_agents}
    writes = {"propose_action", "propose_budget_shift", "propose_fix", "execute_approved_action", "propose_undo"}
    assert not tools["analyst"] & writes and writes <= tools["operator"]
    assert {"drill_down", "get_breakdown", "find_creative_fatigue", "find_budget_winners", "morning_brief",
            "fix_plan", "diagnose_roas_change", "recent_changes"} <= tools["analyst"]
    assert not any(isinstance(t, AgentTool) for a in (root, *root.sub_agents) for t in a.tools)
    agents = (root, *root.sub_agents)
    assert len({id(a.model) for a in agents}) == 3  # a fresh model each: ADK binds a model to one agent's flow
    for a in agents:
        assert a.before_agent_callback is agent.record_reply
        assert a.model.retry_options.attempts == 8 and "Meta" in a.description


async def test_record_reply_judges_a_message_once_across_transfers(engine, monkeypatch):
    _, cat, _ = engine
    state: dict = {}
    oid = _first_meta_adset(cat)
    await agent.propose_action("PAUSE", [oid], "x", tool_context=ctx(state, "inv-1"))
    heard: list[str] = []
    real = agent.ActionGate.record_user_utterance

    async def spy(self, text, **kw):
        heard.append(text)
        return await real(self, text, **kw)

    monkeypatch.setattr(agent.ActionGate, "record_user_utterance", spy)
    for _agent in ("adpilot", "operator"):  # the coordinator, then the operator it transfers to
        await agent.record_reply(ctx(state, "inv-2", "yes"))
    assert heard == ["yes"]


async def test_the_plan_survives_from_the_analyst_to_the_operator(engine):
    state: dict = {}
    plan = await agent.fix_plan(tool_context=ctx(state, "inv-1", "what should I fix?"))
    assert plan["ok"] and state[agent.PLAN_KEY]["fixes"][0]["fix_id"] == "F1"
    same = await agent.propose_fix("F1", tool_context=ctx(state, "inv-2", "do F1, yes go ahead"))
    assert same["ok"] and state[agent.PLAN_KEY]["fixes"][0]["status"] == "proposed"
    e = await agent.execute_approved_action(same["proposal_id"], tool_context=ctx(state, "inv-2", "do F1, yes"))
    assert not e["ok"] and "not seen this proposal" in e["error"]
    await agent.record_reply(ctx(state, "inv-3", "yes"))
    e = await agent.execute_approved_action(same["proposal_id"], tool_context=ctx(state, "inv-3", "yes"))
    assert e["ok"] and e["state"] == "DONE" and state[agent.PLAN_KEY]["fixes"][0]["status"] == "done"


async def test_budget_shift_through_the_operator_needs_its_own_yes(engine):
    state: dict = {}
    r = await agent.propose_budget_shift("Advantage+ Audience", "Past Purchasers", 2400,
                                         tool_context=ctx(state, "inv-1", "move 2400, yes"))
    assert r["ok"] and len(r["items"]) == 2
    e = await agent.execute_approved_action(r["proposal_id"], tool_context=ctx(state, "inv-1", "move 2400, yes"))
    assert not e["ok"]
    await agent.record_reply(ctx(state, "inv-2", "yes, go ahead"))
    e = await agent.execute_approved_action(r["proposal_id"], tool_context=ctx(state, "inv-2", "yes, go ahead"))
    assert e["ok"] and e["state"] == "DONE"


def _audit(s) -> list[dict]:
    return [json.loads(line) for line in Path(s.audit_path).read_text().splitlines()]


def _with_user(c: Ctx, user_id: str) -> Ctx:
    c.user_id = user_id  # ADK's ToolContext / CallbackContext.user_id; under Gemini Enterprise, the user's email
    return c


async def test_signed_in_user_is_the_actor_on_every_proposal_approval_and_execution_record(engine):
    s, cat, made = engine
    state: dict = {}
    oid = _first_meta_adset(cat)
    who = "priya@brand.example"
    p = await agent.propose_action("PAUSE", [oid], "x", tool_context=_with_user(ctx(state, "inv-1"), who))
    assert p["ok"], p
    await agent.record_reply(_with_user(ctx(state, "inv-2", "yes, pause it"), who))
    r = await agent.execute_approved_action(p["proposal_id"],
                                            tool_context=_with_user(ctx(state, "inv-2", "yes, pause it"), who))
    assert r["ok"], r
    recs = _audit(s)
    by_event = {e: [x for x in recs if x["event"] == e] for e in
                ("proposal_created", "approval_affirm", "execution_started", "execution_finished")}
    assert all(by_event.values()), [x["event"] for x in recs]
    assert all(x["actor"] == who for v in by_event.values() for x in v), by_event
    assert not [x for x in recs if x.get("actor") == s.operator_name]


async def test_actor_falls_back_to_session_user_then_operator_name(engine):
    s, cat, _ = engine
    oid = _first_meta_adset(cat)
    # no user id anywhere (e.g. a local run): the configured operator name, as before
    await agent.propose_action("PAUSE", [oid], "x", tool_context=ctx({}, "inv-1", session_id="s-a"))
    # blank context user id, but the session carries one
    c = _with_user(ctx({}, "inv-1", session_id="s-b"), "  ")
    c.session.user_id = "ravi@brand.example"
    await agent.propose_action("PAUSE", [oid], "x", tool_context=c)
    # control characters cannot break the JSONL record, and an absurd id is capped
    await agent.propose_action("PAUSE", [oid], "x",
                               tool_context=_with_user(ctx({}, "inv-1", session_id="s-c"), "a\nb\x00c" + "x" * 400))
    created = {x["session_id"]: x["actor"] for x in _audit(s) if x["event"] == "proposal_created"}
    assert created["s-a"] == s.operator_name == "Media buyer"
    assert created["s-b"] == "ravi@brand.example"
    assert created["s-c"].startswith("abc") and len(created["s-c"]) == 254


async def test_the_approval_names_whoever_said_yes(engine):
    """Proposed by one signed-in user, approved by another in a shared session: each record names its own actor."""
    s, cat, _ = engine
    state: dict = {}
    oid = _first_meta_adset(cat)
    p = await agent.propose_action("PAUSE", [oid], "x", tool_context=_with_user(ctx(state, "inv-1"), "a@x.example"))
    await agent.record_reply(_with_user(ctx(state, "inv-2", "yes"), "b@x.example"))
    r = await agent.execute_approved_action(p["proposal_id"],
                                            tool_context=_with_user(ctx(state, "inv-2", "yes"), "b@x.example"))
    assert r["ok"], r
    actors = {x["event"]: x["actor"] for x in _audit(s) if "actor" in x}
    assert actors["proposal_created"] == "a@x.example"
    assert actors["approval_affirm"] == actors["execution_started"] == actors["execution_finished"] == "b@x.example"


async def test_the_operator_refuses_an_ad_set_the_buyers_message_does_not_name(engine):
    """Full voice run (12 Dec, M13), Gemini Enterprise path: the check reads this message's own text."""
    _, cat, _ = engine
    names = {a["name"]: a["id"] for c in cat["meta"]["campaigns"] for a in c["adsets"]}
    text = "move 2400 from Advantage+ to Past Purchasers"
    r = await agent.propose_budget_shift(names["AO | Advantage+ Audience | Static 09"],
                                         names["CR | Past Customers 180d | Cross-sell"], 2400,
                                         tool_context=ctx({}, "inv-1", text))
    assert not r["ok"] and r["error"].startswith("Did you mean BC | Past Purchasers 365d | Collection 61?")
    ok = await agent.propose_budget_shift(names["AO | Advantage+ Audience | Static 09"],
                                          names["BC | Past Purchasers 365d | Collection 61"], 2400,
                                          tool_context=ctx({}, "inv-2", text))
    assert ok["ok"], ok


async def test_the_buyers_fix_number_wins_on_the_gemini_enterprise_path(engine):
    """Voice run (12 Dec, L16): the model sent F4 for "teesra fix"; the operator reads this message's own words."""
    state: dict = {}
    await agent.fix_plan(tool_context=ctx(state, "inv-1", "what should I fix?"))
    r = await agent.propose_fix("F4", tool_context=ctx(state, "inv-2", "Ab teesra fix bhi kar do"))
    assert r["ok"] and r["fix_id"] == "F3" and "F3 was proposed, not F4" in r["fix_id_note"]


def _approvers(monkeypatch, value: str) -> None:
    monkeypatch.setenv("APPROVERS", value)
    monkeypatch.setitem(agent._shared, "settings", Settings())


async def test_a_signed_in_user_not_on_the_approver_list_can_propose_but_not_execute(engine, monkeypatch):
    """APPROVERS set: a teammate can read and propose; their yes approves nothing and execute refuses, audited."""
    s, cat, made = engine
    _approvers(monkeypatch, " Lead@Brand.example , ops@brand.example")
    state: dict = {}
    oid = _first_meta_adset(cat)
    intern = "intern@brand.example"
    p = await agent.propose_action("PAUSE", [oid], "x", tool_context=_with_user(ctx(state, "inv-1"), intern))
    assert p["ok"], p
    line = "Only an approver can make this change; ask lead@brand.example to say yes."
    assert p["approver_needed"] == line
    await agent.record_reply(_with_user(ctx(state, "inv-2", "yes, pause it"), intern))
    r = await agent.execute_approved_action(p["proposal_id"],
                                            tool_context=_with_user(ctx(state, "inv-2", "yes, pause it"), intern))
    assert not r["ok"] and r["error"].startswith(line)
    assert not [c for c in made[0]["meta"].calls if c[0] == "write"]
    recs = _audit(s)
    refused = [x for x in recs if x["event"] == "approval_refused_not_approver"]
    assert len(refused) == 1 and refused[0]["actor"] == intern and refused[0]["proposal_id"] == p["proposal_id"]
    assert refused[0]["text"] == "yes, pause it" and refused[0]["session_id"] == "sess-42"
    assert not [x for x in recs if x["event"] in ("approval_affirm", "execution_started")]
    # the approver (any case) answers in the same session: their own yes approves and runs it, in their name
    lead = "LEAD@brand.example"
    await agent.record_reply(_with_user(ctx(state, "inv-3", "yes"), lead))
    r = await agent.execute_approved_action(p["proposal_id"], tool_context=_with_user(ctx(state, "inv-3", "yes"), lead))
    assert r["ok"], r
    actors = {x["event"]: x["actor"] for x in _audit(s) if "actor" in x}
    assert actors["approval_affirm"] == actors["execution_started"] == lead


async def test_no_approver_list_keeps_anyone_signed_in_able_to_approve(engine, monkeypatch):
    s, cat, _ = engine
    _approvers(monkeypatch, "")
    state: dict = {}
    who = "anyone@brand.example"
    p = await agent.propose_action("PAUSE", [_first_meta_adset(cat)], "x", tool_context=_with_user(ctx(state, "i1"), who))
    assert p["ok"] and "approver_needed" not in p
    r = await agent.execute_approved_action(p["proposal_id"], tool_context=_with_user(ctx(state, "i2", "yes"), who))
    assert r["ok"], r


def test_approvers_setting_parses_and_is_forwarded_on_deploy(monkeypatch):
    monkeypatch.setenv("APPROVERS", "A@x.example, ,b@x.example,")
    assert Settings().approvers == ("a@x.example", "b@x.example")
    monkeypatch.delenv("APPROVERS")
    assert Settings().approvers == ()
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "deploy_agent_engine3", Path(__file__).resolve().parent.parent / "scripts" / "deploy_agent_engine.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "APPROVERS" in mod.PLAIN_ENV


def test_text_model_location_reaches_the_model_client(monkeypatch):
    """TEXT_MODEL_LOCATION=global calls the text model on the global endpoint while the agent runs in us-central1."""
    import importlib
    import sys
    monkeypatch.setenv("TEXT_MODEL_LOCATION", "global")
    monkeypatch.setenv("TEXT_MODEL", "gemini-3.5-flash")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "FALSE")  # AI Studio key: no location
    sys.modules.pop("adpilot_agent.agent", None)
    assert not getattr(importlib.import_module("adpilot_agent.agent").root_agent.model, "client_kwargs", None)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")
    sys.modules.pop("adpilot_agent.agent", None)
    sys.modules.pop("adpilot_agent.agent", None)
    mod = importlib.import_module("adpilot_agent.agent")
    assert all(a.model.client_kwargs == {"location": "global"} for a in (mod.root_agent, mod.analyst, mod.operator))
    monkeypatch.delenv("TEXT_MODEL_LOCATION")
    sys.modules.pop("adpilot_agent.agent", None)
    mod = importlib.import_module("adpilot_agent.agent")
    assert not getattr(mod.root_agent.model, "client_kwargs", None)
    sys.modules.pop("adpilot_agent.agent", None)


def test_agent_deploy_forwards_text_model_location():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "deploy_agent_engine2", Path(__file__).resolve().parent.parent / "scripts" / "deploy_agent_engine.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "TEXT_MODEL_LOCATION" in mod.PLAIN_ENV


# ------------------------------------------------------------------ the transfer walked with scripted models
class _Scripted:
    """Builds a BaseLlm whose replies come from `decide(request) -> list of parts`: no model call, the real ADK flow
    (transfer, tool calls, callbacks, session state) around it."""

    @staticmethod
    def make(name: str, decide):
        from google.adk.models.base_llm import BaseLlm
        from google.adk.models.llm_response import LlmResponse

        class ScriptedLlm(BaseLlm):
            async def generate_content_async(self, llm_request, stream=False):
                yield LlmResponse(content=types.Content(role="model", parts=decide(llm_request)))

        return ScriptedLlm(model=name)


def _call(name: str, **args) -> types.Part:
    return types.Part(function_call=types.FunctionCall(name=name, args=args))


def _last_response(req) -> str | None:
    """The name of the function whose response ends the request, if any."""
    parts = (req.contents[-1].parts or []) if req.contents else []
    return next((p.function_response.name for p in parts if p.function_response), None)


def _said_yes(req) -> bool:
    """The buyer's latest own message (not ADK's "For context" notes) is a yes."""
    texts = [p.text for c in req.contents if c.role == "user" for p in c.parts or []
             if p.text and not p.text.startswith(("For context", "["))]
    return bool(texts) and re.search(r"\byes\b", texts[-1].lower()) is not None


async def test_analyst_hands_a_recommended_pause_to_the_operator_in_the_same_message_one_yes_runs_it(engine):
    """ADK QA run, 12 Dec (G1): the analyst asked "Would you like me to pause...?" with no proposal behind it, so the
    buyer had to say yes twice. Walked with scripted models: the analyst explains and transfers in the same message,
    the operator proposes and asks once, and the buyer's single yes in the next message runs the pause."""
    from google.adk.agents import Agent
    from google.adk.runners import InMemoryRunner

    _, cat, made = engine
    seen: dict[str, list] = {"analyst": [], "operator": []}

    def coordinator(req):
        to = "operator" if _said_yes(req) else "analyst"
        return [_call("transfer_to_agent", agent_name=to)]

    def analyst(req):
        seen["analyst"].append(_last_response(req))
        if _last_response(req) == "diagnose_roas_change":
            return [types.Part(text="Video 07 sank three ad sets yesterday."),
                    _call("transfer_to_agent", agent_name="operator")]
        return [_call("diagnose_roas_change", campaign="Wedding Season Sale")]

    def operator(req):
        last = _last_response(req)
        seen["operator"].append(last)
        history = str(req.contents)
        if last == "propose_action":
            resp = next(p.function_response.response for p in req.contents[-1].parts if p.function_response)
            return [types.Part(text=resp["confirm_line"])]
        if last == "execute_approved_action":
            return [types.Part(text="Done: paused.")]
        pid = [p.function_response.response.get("proposal_id") for c in req.contents for p in c.parts or []
               if p.function_response and p.function_response.name == "propose_action"]
        if pid and _said_yes(req):
            return [_call("execute_approved_action", proposal_id=pid[-1])]
        ids = sorted(set(re.findall(r"object_id['\"]?: ?['\"](\d+)", history)))
        assert ids, "the analyst's diagnosis did not reach the operator"
        return [_call("propose_action", action="PAUSE", ad_set_ids=ids, reason="Video 07 collapse")]

    ana = Agent(name="analyst", model=_Scripted.make("analyst", analyst), instruction=agent.ANALYST_PROMPT,
                description=agent.ANALYST_DESC, tools=list(agent.analyst.tools), before_agent_callback=agent.record_reply)
    op = Agent(name="operator", model=_Scripted.make("operator", operator), instruction=agent.OPERATOR_PROMPT,
               description=agent.OPERATOR_DESC, tools=list(agent.operator.tools),
               before_agent_callback=agent.record_reply)
    root = Agent(name="adpilot", model=_Scripted.make("adpilot", coordinator), instruction=agent.COORDINATOR_PROMPT,
                 description="Meta ads co-pilot", sub_agents=[ana, op], before_agent_callback=agent.record_reply)
    runner = InMemoryRunner(agent=root, app_name="adpilot-test")
    session = await runner.session_service.create_session(app_name="adpilot-test", user_id="buyer@example.com")

    async def say(text: str) -> list:
        msg = types.Content(role="user", parts=[types.Part(text=text)])
        return [e async for e in runner.run_async(user_id="buyer@example.com", session_id=session.id, new_message=msg)]

    first = await say("Why did the Wedding Season Sale ROAS drop yesterday?")
    spoken = [p.text for e in first if e.content for p in e.content.parts or [] if p.text]
    assert spoken[-1] == "Shall I pause these three ad sets? Say yes to pause, or no to keep them running."
    assert first[-1].author == "operator" and "propose_action" in seen["operator"]
    assert not [c for c in made[-1]["meta"].calls if c[0] == "write"]  # nothing ran on the message that asked

    second = await say("yes, pause them")
    assert second[-1].author == "operator" and "execute_approved_action" in seen["operator"]
    writes = [c for c in made[-1]["meta"].calls if c[0] == "write"]
    assert len(writes) == 3, writes  # one yes, three ad sets paused


def test_analyst_never_asks_yes_no_and_operator_quotes_only_tool_numbers():
    assert "You never ask a yes/no question" in agent.ANALYST_PROMPT
    assert 'call transfer_to_agent with agent_name\n  "operator"' in agent.ANALYST_PROMPT
    assert "that\n  yes approves nothing" in agent.OPERATOR_PROMPT
    from adpilot.voice.prompt import NUMBERS, SYSTEM_PROMPT
    rule = "Quote only figures (rupees, ROAS, percentages, counts) that appear in your own tool results"
    assert rule in NUMBERS
    assert all(NUMBERS in p for p in (agent.ANALYST_PROMPT, agent.OPERATOR_PROMPT, agent.COORDINATOR_PROMPT,
                                      SYSTEM_PROMPT))
