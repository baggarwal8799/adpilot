import json

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.gate import ActionGate, GateError, ItemSpec
from adpilot.platforms.base import PlatformError
from tests.fakes import FakePlatform, adset, say


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


async def no_sleep(_):
    return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")
    s = Settings()
    meta = FakePlatform("meta", [adset("1", "WS | Women"), adset("2", "WS | Men"), adset("3", "WS | LAL"),
                                 adset("4", "Paused one", status="PAUSED"), adset("5", "Archived", status="OTHER")])
    clock = Clock()
    gate = ActionGate({"meta": meta}, AuditLog(s), s, session_id="t", clock=clock, sleep=no_sleep)
    return gate, meta, clock, tmp_path / "audit.jsonl"


def specs(*ids, action="PAUSE"):
    return [ItemSpec("meta", i, action) for i in ids]


async def test_happy_path_pause_three(env):
    gate, meta, clock, audit = env
    p = await gate.propose(specs("1", "2", "3"), "culprits")
    clock.t += 5
    await say(gate, "haan, kar do", started_at=clock.t)
    p = await gate.execute(p.id)
    assert p.state == "DONE"
    assert all(meta.objects[i].status == "PAUSED" for i in "123")
    assert [i.result for i in p.items] == ["done"] * 3
    events = [json.loads(line)["event"] for line in audit.read_text().splitlines()]
    assert events[0] == "proposal_created" and "approval_affirm" in events and events[-1] == "execution_finished"


async def test_execute_without_approval_refused(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    with pytest.raises(GateError, match="not clearly approved"):
        await gate.execute(p.id)
    assert meta.objects["1"].status == "ACTIVE"
    assert not [c for c in meta.calls if c[0] == "write"]


async def test_deny_then_execute_refused(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "nahi, rehne do")
    with pytest.raises(GateError, match="said no"):
        await gate.execute(p.id)
    assert meta.objects["1"].status == "ACTIVE"


async def test_yes_then_wait_withdraws(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    await say(gate, "wait")
    with pytest.raises(GateError):
        await gate.execute(p.id)
    assert meta.objects["1"].status == "ACTIVE"


async def test_yes_then_hmm_withdraws_approval(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    await say(gate, "hmm which ones?")
    with pytest.raises(GateError, match="not clearly approved"):
        await gate.execute(p.id)


async def test_ambiguous_then_yes_runs(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "shayad")
    await say(gate, "haan theek hai")
    assert (await gate.execute(p.id)).state == "DONE"


async def test_speech_started_before_proposal_is_not_approval(env):
    gate, meta, clock, _ = env
    started = clock.t
    clock.t += 1
    p = await gate.propose(specs("1"), "x")
    await say(gate, "pause them, yes do it", started_at=started)
    with pytest.raises(GateError):
        await gate.execute(p.id)


async def test_echo_of_agent_voice_ignored(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    gate.note_agent_speech("Shall I pause them? Say yes to pause or no to keep them running.")
    await say(gate, "say yes to pause")
    with pytest.raises(GateError):
        await gate.execute(p.id)
    await say(gate, "yes")  # a short real "yes" is never treated as echo
    assert (await gate.execute(p.id)).state == "DONE"


async def test_expired_proposal(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    clock.t += gate.s.proposal_ttl_s + 1
    with pytest.raises(GateError, match="expired"):
        await gate.execute(p.id)
    assert meta.objects["1"].status == "ACTIVE"


async def test_yes_after_expiry_does_nothing(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    clock.t += gate.s.proposal_ttl_s + 1
    assert await say(gate, "yes") is None
    with pytest.raises(GateError):
        await gate.execute(p.id)


async def test_double_execute_is_refused(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    await gate.execute(p.id)
    with pytest.raises(GateError, match="already carried out"):
        await gate.execute(p.id)
    assert len([c for c in meta.calls if c[0] == "write"]) == 1


async def test_new_proposal_supersedes_old(env):
    gate, meta, clock, _ = env
    p1 = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    p2 = await gate.propose(specs("2"), "y")
    with pytest.raises(GateError, match="replaced"):
        await gate.execute(p1.id)
    await say(gate, "yes")
    assert (await gate.execute(p2.id)).state == "DONE"
    assert meta.objects["1"].status == "ACTIVE"


async def test_unknown_proposal(env):
    gate, *_ = env
    with pytest.raises(GateError, match="No such proposal"):
        await gate.execute("p_fake")


async def test_already_paused_and_archived_are_excluded(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1", "4", "5"), "x")
    assert [i.object_id for i in p.items] == ["1"]
    assert any("already paused" in n for n in p.notes)
    with pytest.raises(GateError, match="Nothing to change"):
        await gate.propose(specs("4"), "x")


async def test_duplicates_collapsed(env):
    gate, *_ = env
    p = await gate.propose(specs("1", "1", "2"), "x")
    assert [i.object_id for i in p.items] == ["1", "2"]


async def test_changed_since_proposal_is_skipped(env):
    gate, meta, clock, _ = env
    p = await gate.propose([ItemSpec("meta", "1", "SET_BUDGET", 1_400_000)], "trim")
    meta.objects["1"].daily_budget_minor = 1_500_000  # someone changed it in Ads Manager meanwhile
    await say(gate, "yes")
    p = await gate.execute(p.id)
    assert p.items[0].result == "skipped_changed" and p.state == "PARTIAL"  # left alone on purpose, not a failure
    assert meta.objects["1"].daily_budget_minor == 1_500_000


async def test_paused_by_someone_else_counts_as_done(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    meta.objects["1"].status = "PAUSED"
    await say(gate, "yes")
    p = await gate.execute(p.id)
    assert p.items[0].result == "skipped_already" and p.state == "DONE"


async def test_partial_failure(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1", "2"), "x")
    await say(gate, "yes")
    meta.fail_next_write = PlatformError("meta", "rate_limit", "too many calls", code=80004, transient=True)
    p = await gate.execute(p.id)
    assert [i.result for i in p.items] == ["failed", "done"] and p.state == "PARTIAL"


async def test_timeout_after_apply_resolved_by_readback(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    meta.fail_next_write = PlatformError("meta", "network", "timed out", outcome_unknown=True)
    meta.apply_then_fail = True
    p = await gate.execute(p.id)
    assert p.items[0].result == "done" and "verified" in p.items[0].detail


async def test_timeout_without_apply_reported_failed(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    meta.fail_next_write = PlatformError("meta", "network", "timed out", outcome_unknown=True)
    p = await gate.execute(p.id)
    assert p.items[0].result == "failed" and meta.objects["1"].status == "ACTIVE"


async def test_platform_silently_ignores_write(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    meta.ignore_writes = True
    p = await gate.execute(p.id)
    assert p.items[0].result == "failed" and "did not apply" in p.items[0].detail


async def test_token_expired_on_read(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    meta.fail_reads = PlatformError("meta", "auth", "Error validating access token: Session has expired", code=190, subcode=463)
    p = await gate.execute(p.id)
    assert p.state == "FAILED" and "access token" in p.items[0].detail and "Reconnect" in p.items[0].detail


async def test_budget_limits(env):
    gate, meta, clock, _ = env
    with pytest.raises(GateError, match="limit"):
        await gate.propose([ItemSpec("meta", "1", "SET_BUDGET", 800_000)], "halve")  # -50%
    with pytest.raises(GateError, match="below"):
        await gate.propose([ItemSpec("meta", "1", "SET_BUDGET", 10_000)], "tiny")
    with pytest.raises(GateError, match="positive"):
        await gate.propose([ItemSpec("meta", "1", "SET_BUDGET", -5)], "neg")
    p = await gate.propose([ItemSpec("meta", "1", "SET_BUDGET", 1_200_000)], "-25%")
    assert p.items[0].new_daily_budget_minor == 1_200_000


async def test_undo_restores_and_is_gated(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1", "2"), "x")
    await say(gate, "yes")
    await gate.execute(p.id)
    u = await gate.propose_undo()
    assert u.kind == "undo" and {i.action for i in u.items} == {"ACTIVATE"}
    with pytest.raises(GateError):
        await gate.execute(u.id)
    await say(gate, "haan wapas chalu karo")
    await gate.execute(u.id)
    assert meta.objects["1"].status == "ACTIVE" and meta.objects["2"].status == "ACTIVE"


async def test_undo_of_budget_cut_may_exceed_limit(env):
    gate, meta, clock, _ = env
    p = await gate.propose([ItemSpec("meta", "1", "SET_BUDGET", 1_120_000)], "-30%")
    await say(gate, "yes")
    await gate.execute(p.id)
    u = await gate.propose_undo()  # +42.9% back to the original value is allowed for an undo
    await say(gate, "yes")
    await gate.execute(u.id)
    assert meta.objects["1"].daily_budget_minor == 1_600_000


async def test_undo_without_history(env):
    gate, *_ = env
    with pytest.raises(GateError, match="no completed action"):
        await gate.propose_undo()


async def test_click_approve_and_wrong_id(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    with pytest.raises(GateError):
        await gate.click("p_other", True)
    await gate.click(p.id, True)
    assert (await gate.execute(p.id)).state == "DONE"
    assert p.approval_source == "click"


async def test_unknown_platform_and_object(env):
    gate, *_ = env
    with pytest.raises(GateError, match="not connected"):
        await gate.propose([ItemSpec("tiktok", "1", "PAUSE")], "x")
    with pytest.raises(PlatformError):
        await gate.propose(specs("999"), "x")


async def test_late_transcript_is_waited_for(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    calls = {"n": 0}

    async def sleep_then_yes(_):
        calls["n"] += 1
        if calls["n"] == 3:
            await say(gate, "yes")

    gate.sleep = sleep_then_yes
    assert (await gate.execute(p.id)).state == "DONE"


async def test_audit_failure_does_not_break_flow(env, monkeypatch):
    gate, meta, clock, _ = env

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(gate.audit, "_append_jsonl", boom)
    p = await gate.propose(specs("1"), "x")
    await say(gate, "yes")
    assert (await gate.execute(p.id)).state == "DONE"
    assert gate.audit.recent[-1]["audit_write_error"] == "OSError"


async def test_state_round_trip(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "x")
    st = gate.to_state()
    import json as _j
    st = _j.loads(_j.dumps(st))  # must be JSON-serialisable for ADK session state
    g2 = ActionGate(gate.platforms, gate.audit, gate.s, clock=clock, sleep=no_sleep)
    g2.load_state(st)
    await g2.record_user_utterance("yes", source="text")
    assert (await g2.execute(p.id)).state == "DONE"


# ---- review fixes: no self-approval, echo can't swallow a "no", never stuck in EXECUTING ----
async def test_yes_inside_the_request_never_approves(env):
    """'Pause them, yes go ahead' in one breath: the transcript arrives after the proposal, but the speech began
    before AdPilot asked anything, so it is not an answer."""
    gate, meta, clock, _ = env
    spoke_at = clock.t
    clock.t += 1
    await gate.propose(specs("1"), "r")
    clock.t += 0.4  # transcript lands after the proposal, before the agent spoke
    assert await gate.record_user_utterance("pause it, yes go ahead", source="voice", started_at=spoke_at) is None
    gate.note_agent_audio()
    assert await gate.record_user_utterance("yes go ahead", source="voice", started_at=spoke_at) is None
    assert gate.current().state == "PENDING"


async def test_voice_before_agent_speaks_is_ignored(env):
    gate, meta, clock, _ = env
    await gate.propose(specs("1"), "r")
    clock.t += 0.5
    assert await gate.record_user_utterance("yes", source="voice", started_at=clock.t) is None  # not asked yet
    assert gate.current().state == "PENDING"


async def test_typed_and_click_do_not_need_the_spoken_question(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "r")
    clock.t += 1
    await gate.record_user_utterance("yes", source="text", started_at=clock.t)
    assert gate.current().state == "APPROVED"
    await gate.click(p.id, False)
    assert gate.current().state == "DENIED"


async def test_short_no_matching_agent_words_is_obeyed(env):
    """The agent says '... or no to keep them running'. The user's own 'keep them running' must still cancel."""
    gate, meta, clock, _ = env
    await gate.propose(specs("1"), "r")
    gate.note_agent_speech("Shall I pause these three ad sets? Say yes to pause, or no to keep them running.")
    await say(gate, "yes")
    assert gate.current().state == "APPROVED"
    await say(gate, "no, keep them running")
    assert gate.current().state == "DENIED"


async def test_echo_with_numbers_written_differently_is_ignored(env):
    gate, meta, clock, _ = env
    await gate.propose(specs("1"), "r")
    gate.note_agent_speech("Yesterday's ROAS dropped because three ad sets using Video 07 fell to zero point seven after "
                           "spending about forty-eight thousand rupees. Shall I pause these three ad sets? Say yes to "
                           "pause, or no to keep them running.")
    heard = ("Yesterday's ROAS dropped because three ad sets using Video 07 fell to 0.7 after spending about ₹48,000. "
             "Shall I pause these three ad sets? Say yes to pause, or no to keep them running.")
    assert await say(gate, heard) is None
    assert gate.current().state == "PENDING"


async def test_unexpected_error_never_leaves_executing(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1", "2"), "r")
    await say(gate, "yes")
    orig = meta.set_status
    calls = {"n": 0}

    async def boom(oid, status):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyError("id")
        return await orig(oid, status)

    meta.set_status = boom
    done = await gate.execute(p.id)
    assert done.state == "PARTIAL"
    assert [i.result for i in done.items] == ["done", "failed"]
    assert gate.last_done_id == p.id


async def test_short_reply_reusing_agent_words_is_not_echo(env):
    gate, meta, clock, _ = env
    await gate.propose(specs("1"), "r")
    gate.note_agent_speech("Kya main ye teen ad sets pause kar doon? Haan ya nahi boliye.")
    await say(gate, "Pause kar do.")
    assert gate.current().state == "APPROVED"


async def test_reply_naming_another_action_or_count_does_not_approve(env):
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1", "2", "3"), "r")
    await say(gate, "Yes, activate them")
    assert p.state == "PENDING"
    await say(gate, "Yes, pause two")
    assert p.state == "PENDING"
    await say(gate, "Yes, pause all three")
    assert p.state == "APPROVED"


async def test_different_ad_sets_change_at_the_same_time(env):
    """3 ad sets are changed concurrently: one round of read-write-read, not three (yes->verified on Meta)."""
    import asyncio
    gate, meta, clock, audit = env
    live = {"now": 0, "max": 0}
    real_get, real_write = meta.get_ad_set, meta._write

    async def slow(fn, *a, **k):
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
        await asyncio.sleep(0.05)
        live["now"] -= 1
        return await fn(*a, **k)

    meta.get_ad_set = lambda oid: slow(real_get, oid)
    meta._write = lambda oid, **ch: slow(real_write, oid, **ch)
    p = await gate.propose(specs("1", "2", "3"), "culprits")
    clock.t += 5
    await say(gate, "haan, kar do", started_at=clock.t)
    p = await gate.execute(p.id)
    assert p.state == "DONE" and [i.result for i in p.items] == ["done"] * 3
    assert live["max"] == 3


async def test_one_failure_does_not_stop_the_others_running_at_the_same_time(env):
    gate, meta, clock, audit = env
    real_write = meta._write

    async def write(oid, **ch):
        if oid == "2":
            raise RuntimeError("boom")
        return await real_write(oid, **ch)

    meta._write = write
    p = await gate.propose(specs("1", "2", "3"), "culprits")
    clock.t += 5
    await say(gate, "haan, kar do", started_at=clock.t)
    p = await gate.execute(p.id)
    assert [i.result for i in p.items] == ["done", "failed", "done"]
    assert p.state == "FAILED" or p.state == "PARTIAL"
    assert meta.objects["1"].status == "PAUSED" and meta.objects["3"].status == "PAUSED"


async def test_execute_after_a_no_tells_the_agent_to_correct_itself(env):
    """Live, 5 Dec: the agent said "pausing now" before the server refused a closed proposal; the refusal must
    tell it to say plainly that nothing was changed."""
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1"), "r")
    gate.note_agent_speech("Shall I pause these three ad sets? Say yes to pause, or no to keep them running.")
    await say(gate, "no, keep them running")
    assert gate.current().state == "DENIED"
    with pytest.raises(GateError, match="nothing was changed"):
        await gate.execute(p.id)
    with pytest.raises(GateError, match="correct that first"):
        await gate.execute(p.id)
    assert (await meta.get_ad_set("1")).status == "ACTIVE"


@pytest.mark.parametrize("reply", ["wait, show me the other campaign and pause that instead",
                                   "ruko, batao aur kuch aur karo",
                                   "ruko, pehle batao kya Hair Care ka budget badha dein",
                                   "ruko, kya ❌", "wait, what? 👎"])
async def test_a_wait_carrying_another_request_closes_and_a_later_yes_runs_nothing(env, reply):
    """Review 2 (12 Dec): these were held open as questions, so a bare "yes" 30 s later paused all three."""
    gate, meta, clock, _ = env
    p = await gate.propose(specs("1", "2", "3"), "culprits")
    clock.t += 5
    await gate.record_user_utterance(reply, source="text", started_at=clock.t)
    assert gate.proposals[p.id].state == "DENIED"
    clock.t += 30
    await gate.record_user_utterance("yes", source="text", started_at=clock.t)
    with pytest.raises(GateError):
        await gate.execute(p.id)
    assert not [c for c in meta.calls if c[0] == "write"]
