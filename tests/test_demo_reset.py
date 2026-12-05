"""DEMO_RESET_ON_CLOSE: a shared demo puts back what a session changed when its page closes."""
import json

from adpilot.gate import ActionGate, DemoBaseline, ItemSpec
from adpilot.audit import AuditLog
from tests.test_gate import Clock, env, no_sleep, specs  # noqa: F401  (fixture)
from tests.fakes import say


import pytest


@pytest.fixture(autouse=True)
def _baseline(env):
    env[0].demo_baseline = DemoBaseline()


def second_session(gate, sid="t2"):
    g = ActionGate(gate.platforms, gate.audit, gate.s, session_id=sid, clock=gate.clock, sleep=no_sleep)
    g.demo_baseline = gate.demo_baseline
    return g


async def approve_and_run(gate, clock, p, text="haan, kar do"):
    clock.t += 5
    await say(gate, text, started_at=clock.t)
    return await gate.execute(p.id)


async def test_pause_is_put_back_on_close(env):
    gate, meta, clock, audit = env
    p = await gate.propose(specs("1", "2", "3"), "culprits")
    await approve_and_run(gate, clock, p)
    assert all(meta.objects[i].status == "PAUSED" for i in "123")
    restored = await gate.demo_restore()
    assert sorted(restored) == ["WS | LAL", "WS | Men", "WS | Women"]
    assert all(meta.objects[i].status == "ACTIVE" for i in "123")
    assert json.loads(audit.read_text().splitlines()[-1])["event"] == "demo_reset"


async def test_nothing_written_when_already_undone(env):
    gate, meta, clock, audit = env
    p = await gate.propose(specs("1"), "x")
    await approve_and_run(gate, clock, p)
    u = await gate.propose_undo()
    await approve_and_run(gate, clock, u)
    writes = len([c for c in meta.calls if c[0] == "write"])
    assert await gate.demo_restore() == []
    assert len([c for c in meta.calls if c[0] == "write"]) == writes
    assert json.loads(audit.read_text().splitlines()[-1])["event"] != "demo_reset"


async def test_budget_and_status_put_back_to_the_first_state(env):
    gate, meta, clock, _ = env
    before = meta.objects["1"].daily_budget_minor
    p = await gate.propose([ItemSpec("meta", "1", "SET_BUDGET", before - 100_000)], "cut")
    await approve_and_run(gate, clock, p, "haan, budget kam kar do")
    p = await gate.propose(specs("1"), "then pause")
    await approve_and_run(gate, clock, p)
    assert meta.objects["1"].status == "PAUSED" and meta.objects["1"].daily_budget_minor != before
    await gate.demo_restore()
    assert meta.objects["1"].status == "ACTIVE" and meta.objects["1"].daily_budget_minor == before


async def test_denied_or_pending_proposals_change_nothing(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "nahi")
    await gate.propose(specs("2"), "y")  # left pending
    assert await gate.demo_restore() == []
    assert not [c for c in meta.calls if c[0] == "write"]


async def test_a_platform_error_never_raises(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1", "2"), "x")
    await approve_and_run(gate, clock, p)

    async def boom(*a, **k):
        raise RuntimeError("down")
    meta.get_ad_set = boom
    assert await gate.demo_restore() == []


async def test_an_open_session_keeps_its_change_when_another_closes(env):
    """Review 36 #1: A cuts a budget, B (still open) pauses the same ad set, A closes: B's pause stays."""
    a, meta, clock, _ = env
    b = second_session(a)
    before = meta.objects["1"].daily_budget_minor
    p = await a.propose([ItemSpec("meta", "1", "SET_BUDGET", before - 100_000)], "cut")
    await approve_and_run(a, clock, p, "haan, budget kam kar do")
    p = await b.propose(specs("1"), "pause")
    await approve_and_run(b, clock, p)
    assert await a.demo_restore() == []
    assert meta.objects["1"].status == "PAUSED"
    await b.demo_restore()  # the last one out puts everything back as it was before any session
    assert meta.objects["1"].status == "ACTIVE" and meta.objects["1"].daily_budget_minor == before


async def test_two_sessions_end_in_the_original_state(env):
    """Review 36 #2: A pauses, B re-activates, A closes, B closes: back to ACTIVE (the state before any session)."""
    a, meta, clock, _ = env
    b = second_session(a)
    p = await a.propose(specs("1"), "pause")
    await approve_and_run(a, clock, p)
    p = await b.propose(specs("1", action="ACTIVATE"), "back on")
    await approve_and_run(b, clock, p, "haan, chalu kar do")
    await a.demo_restore()
    await b.demo_restore()
    assert meta.objects["1"].status == "ACTIVE"


async def test_without_a_baseline_nothing_is_restored(env):
    gate, meta, clock, _ = env
    gate.demo_baseline = None
    p = await gate.propose(specs("1"), "x")
    await approve_and_run(gate, clock, p)
    assert await gate.demo_restore() == [] and meta.objects["1"].status == "PAUSED"


async def test_original_state_comes_from_the_fresh_read_before_the_write(env):
    """Review 37 #1: A proposed while B's budget cut stood; B closed (budget restored); A's pause must not record
    B's budget as the original."""
    a, meta, clock, _ = env
    b = second_session(a)
    orig = meta.objects["1"].daily_budget_minor
    pb = await b.propose([ItemSpec("meta", "1", "SET_BUDGET", orig - 100_000)], "cut")
    await approve_and_run(b, clock, pb, "haan, budget kam kar do")
    pa = await a.propose(specs("1"), "pause")
    await b.demo_restore()
    assert meta.objects["1"].daily_budget_minor == orig
    await approve_and_run(a, clock, pa)
    await a.demo_restore()
    assert meta.objects["1"].status == "ACTIVE" and meta.objects["1"].daily_budget_minor == orig


async def test_a_close_waits_for_another_sessions_write(env):
    """Review 37 #2: B closes while A's budget write to the same ad set is in flight: the reset waits for it."""
    import asyncio
    from tests.fakes import say as say_
    a, meta, clock, _ = env
    b = second_session(a)
    orig = meta.objects["1"].daily_budget_minor
    pb = await b.propose(specs("1"), "pause")
    await approve_and_run(b, clock, pb)
    pa = await a.propose([ItemSpec("meta", "1", "SET_BUDGET", orig - 100_000)], "cut")
    gate_open, started = asyncio.Event(), asyncio.Event()
    real = meta.set_daily_budget

    async def slow(oid, v):
        started.set()
        await gate_open.wait()
        await real(oid, v)
    meta.set_daily_budget = slow
    clock.t += 5
    await say_(a, "haan, budget kam kar do", started_at=clock.t)
    t = asyncio.create_task(a.execute(pa.id))
    await started.wait()
    r = asyncio.create_task(b.demo_restore())
    await asyncio.sleep(0.01)
    assert not r.done()  # waits for A's write
    gate_open.set()
    await t
    await r
    await a.demo_restore()
    assert meta.objects["1"].status == "ACTIVE" and meta.objects["1"].daily_budget_minor == orig
