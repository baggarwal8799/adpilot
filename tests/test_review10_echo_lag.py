import sys, asyncio
from tests.test_session import mk, heard, tool_call, drain, asked, speak, quiet, speech, LOUD, QUIET  # noqa
from tests.test_review9_echo import ECHO, fake_asyncio, audit, RealWaitTools  # noqa
import adpilot.voice.session as S


def resp(sess):
    tr = [k for k in sess.live.sent if k[0] == "tool_response"]
    return tr[-1][1]['function_responses'][0].response if tr else None


async def _yes_confirm_lag(mk, monkeypatch, confirm_s, lag):
    """Same as review9 E1 (normal demo, residual echo of AdPilot's confirmation), but the echo reaches the server
    `lag` s after the server's own _play_end estimate: player START_LEAD_S 0.06 + output latency + 100 ms mic chunk +
    input latency + network. lag=0 reproduces E1."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.6)
    await quiet(sess, clock, 9.6, 10.1)
    clock.t = 10.1
    await sess._on_message(heard(" Yes, go ahead."))
    clock.t = 10.2
    await sess._on_message(speech("Okay, pausing them now.", int(48_000 * confirm_s)))
    assert p.state == "APPROVED"
    end = 10.2 + confirm_s
    monkeypatch.setattr(S, "asyncio", fake_asyncio(
        sess, clock, lambda t: (ECHO if 10.2 + lag <= t < end + lag else QUIET)))
    clock.t = 10.4
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    print(f"\nconfirm={confirm_s} lag={lag}: state={p.state} clock={clock.t} play_end={sess._play_end} resp={resp(sess)}")
    return p


import pytest


@pytest.mark.parametrize("confirm_s,lag", [(2.5, 0.0), (2.5, 0.1), (2.5, 0.2), (2.5, 0.3), (2.0, 0.3), (3.0, 0.15), (1.5, 0.3), (1.8, 0.3), (1.8, 0.5)])
async def test_A_clear_yes_echo_tail_after_play_end(mk, monkeypatch, confirm_s, lag):
    p = await _yes_confirm_lag(mk, monkeypatch, confirm_s, lag)
    assert p.state == "DONE", "clear yes refused: echo tail stamped just after _play_end counted as the buyer talking"


async def _talk_over_long_confirm(mk, monkeypatch, confirm_s, talk_from, talk_to, tr_at):
    """'Yes, go ahead.' approved; AdPilot speaks a long confirmation (no echo); the buyer starts talking over it
    near its end ('…actually hold on, not the Women one'); its transcript is late (tr_at)."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.6)
    await quiet(sess, clock, 9.6, 10.1)
    clock.t = 10.1
    await sess._on_message(heard(" Yes, go ahead."))
    clock.t = 10.2
    await sess._on_message(speech("Okay, pausing Women 25-34, Men 35-44 and the lookalike ad set on Meta now.",
                                  int(48_000 * confirm_s)))
    assert p.state == "APPROVED"
    end = 10.2 + confirm_s
    feed = lambda t: (LOUD if talk_from <= t < talk_to else ECHO if t < end else QUIET)
    pending = [(tr_at, heard(" actually hold on, not the Women one."))]
    real = asyncio
    import types as pytypes

    async def sl(d):
        clock.t = round(clock.t + d, 3)
        await sess.on_client_audio(feed(clock.t))
        while pending and pending[0][0] <= clock.t:
            await sess._on_message(pending.pop(0)[1])
        await real.sleep(0)
    ns = pytypes.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.sleep = sl
    monkeypatch.setattr(S, "asyncio", ns)
    clock.t = 10.4
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    print(f"\nconfirm={confirm_s} talk={talk_from}-{talk_to} tr_at={tr_at}: state={p.state} clock={clock.t} "
          f"items={[i.result for i in p.items]} resp={resp(sess)}")
    return p


# 6.5 / 7.0 s confirmations were the 6 s-cap fall-through (fixed: range(61) + for-else). With the echo floor adapting,
# those runs now settle at 15.5 after 1 s of real quiet, before the buyer starts at 15.6: that change is correct.
@pytest.mark.parametrize("confirm_s,talk_from", [(4.5, 13.9), (5.5, 14.9)])
async def test_B_buyer_talks_over_long_confirmation_at_settle_end(mk, monkeypatch, confirm_s, talk_from):
    # residual echo during AdPilot's confirmation; the buyer starts '…actually hold on, not the Women one' 0.8-1.1 s
    # before it ends and talks on for ~2 s; the transcript arrives at 17.0
    p = await _talk_over_long_confirm(mk, monkeypatch, confirm_s, talk_from, talk_from + 2.0, 17.0)
    assert p.state != "DONE", "ran while the buyer was still talking"


@pytest.mark.parametrize("lag", [0.0, 0.3])
async def test_C_flush_echo_tail_after_play_end(mk, monkeypatch, lag):
    """'Yes.' 9.0-9.4; AdPilot reply audio 2.5 s at 9.9 (ends 12.4); tool call 10.2; the 'Yes.' transcript only at
    12.6 (after the gate's 2 s wait reaches its flush at ~12.1). Echo of the reply reaches the server `lag` late."""
    sess, gate, clock, p = await asked(mk)
    sess.tools = RealWaitTools(gate)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.4)
    await quiet(sess, clock, 9.4, 9.9)
    clock.t = 9.9
    await sess._on_message(speech("Okay, pausing them now.", int(48_000 * 2.5)))
    feed = lambda t: (ECHO if 9.9 + lag <= t < 12.4 + lag else QUIET)
    pending = [(12.6, heard(" Yes."))]

    async def sl(d):
        clock.t = round(clock.t + d, 3)
        await sess.on_client_audio(feed(clock.t))
        while pending and pending[0][0] <= clock.t:
            await sess._on_message(pending.pop(0)[1])
        await asyncio.sleep(0)
    gate.sleep = sl
    import types as pytypes
    real = asyncio
    ns = pytypes.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.sleep = sl
    monkeypatch.setattr(S, "asyncio", ns)
    clock.t = 10.2
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    print(f"\nflush lag={lag}: state={p.state} resp={resp(sess)}")
    assert p.state == "DONE"
