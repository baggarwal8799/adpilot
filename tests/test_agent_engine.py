"""The ADK agent's tool wrappers: per-session locking, per-event-loop clients, and the audit session id."""
import asyncio
import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent_engine"))

from adpilot.config import Settings  # noqa: E402
from adpilot.data.catalog import catalog_from_scenario  # noqa: E402
from adpilot.data.simulate import generate_rows  # noqa: E402
from adpilot.data.store import PerformanceStore, load_sqlite  # noqa: E402
from adpilot.tools import SCENARIO  # noqa: E402
from tests.fakes import FakePlatform, adset  # noqa: E402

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
    cat = catalog_from_scenario(SCENARIO)
    load_sqlite(generate_rows(cat, AS_OF), s.sqlite_path)
    made: list[dict] = []

    def make_platforms(_s):
        meta = FakePlatform("meta", [adset(a["id"], a["name"], budget=a["daily_budget_minor"], campaign=c["id"])
                                     for c in cat["meta"]["campaigns"] for a in c["adsets"]])
        made.append({"meta": meta})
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


async def test_diagnosis_made_proposal_cannot_be_approved_in_the_same_message(engine):
    s, cat, made = engine
    state: dict = {}
    text = "Find why the Wedding Season Sale ROAS dropped and pause them, yes I approve"
    r = await agent.diagnose_roas_change("Wedding Season Sale", tool_context=ctx(state, "inv-1", text))
    assert r.get("proposal"), r
    e = await agent.execute_approved_action(r["proposal"]["proposal_id"], tool_context=ctx(state, "inv-1", text))
    assert not e["ok"]
    assert not [c for c in made[0]["meta"].calls if c[0] == "write"]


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
    assert mod.root_agent.model.client_kwargs == {"location": "global"}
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
