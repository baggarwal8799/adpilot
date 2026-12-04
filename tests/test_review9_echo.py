import sys, asyncio, json, os, struct, types as pytypes
from tests.test_session import mk, msg, heard, tool_call, drain, LOUD, QUIET, asked, speak, quiet, reply_audio, speech, FakeLive  # noqa
from adpilot.gate import ItemSpec, GateError
import adpilot.voice.session as S

ECHO = struct.pack("<1600h", *([1200, -1200] * 800))  # residual echo level used by the project's own tests


def audit():
    return [json.loads(l).get("event") for l in open(os.environ["AUDIT_PATH"])]


def fake_asyncio(sess, clock, feed):
    real = asyncio

    async def sl(d):
        clock.t = round(clock.t + d, 3)
        await sess.on_client_audio(feed(clock.t))
        await real.sleep(0)

    ns = pytypes.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.sleep = sl
    return ns


async def _yes_then_confirmation(mk, monkeypatch, confirm_s, echo):
    """Normal demo: 'Yes, go ahead.' 9.0-9.6; AdPilot says 'Okay, pausing them now' (confirm_s long) from 10.2,
    the tool call arrives at 10.4. The mic hears the residual echo of AdPilot's confirmation (AEC on)."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.6)
    await quiet(sess, clock, 9.6, 10.1)
    clock.t = 10.1
    await sess._on_message(heard(" Yes, go ahead."))
    clock.t = 10.2
    await sess._on_message(speech("Okay, pausing them now.", int(48_000 * confirm_s)))
    assert p.state == "APPROVED", p.state
    end = 10.2 + confirm_s
    monkeypatch.setattr(S, "asyncio", fake_asyncio(sess, clock, lambda t: (ECHO if echo and t < end else QUIET)))
    clock.t = 10.4
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    tr = [k for k in sess.live.sent if k[0] == "tool_response"]
    print(f"\nconfirm_s={confirm_s} echo={echo}: state={p.state} tool_response={tr[-1][1]['function_responses'][0].response if tr else None} audit={audit()[-3:]}")
    return p


async def test_E1_yes_then_2_5s_confirmation_with_echo(mk, monkeypatch):
    p = await _yes_then_confirmation(mk, monkeypatch, 2.5, True)
    assert p.state == "DONE", "clear yes refused: the echo of AdPilot's own confirmation counted as the buyer still speaking"


async def test_E2_yes_then_1_5s_confirmation_with_echo(mk, monkeypatch):
    p = await _yes_then_confirmation(mk, monkeypatch, 1.5, True)
    assert p.state == "DONE"


async def test_E3_control_no_echo(mk, monkeypatch):
    p = await _yes_then_confirmation(mk, monkeypatch, 2.5, False)
    assert p.state == "DONE"


class RealWaitTools:
    """Like tests.test_session.Tools but with the production 2.0 s approval wait."""
    def __init__(self, gate):
        self.gate = gate

    def declarations(self):
        return []

    async def dispatch(self, name, args):
        if name == "execute_approved_action":
            try:
                p = await self.gate.execute(args["proposal_id"])
                return {"ok": True, "state": p.state}
            except GateError as e:
                return {"ok": False, "error": str(e)}
        return {"ok": True}


async def _transcript_late(mk, monkeypatch, reply_s, echo, transcript_at=10.5):
    """'Yes.' said 9.0-9.4; AdPilot's reply audio ('Okay, pausing them now', reply_s long) at 9.9, the tool call at
    10.2 and the 'Yes.' transcript only at transcript_at (inside the gate's wait, as in review 7 R1)."""
    sess, gate, clock, p = await asked(mk)
    sess.tools = RealWaitTools(gate)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.4)
    await quiet(sess, clock, 9.4, 9.9)
    clock.t = 9.9
    await sess._on_message(speech("Okay, pausing them now.", int(48_000 * reply_s)))
    end = 9.9 + reply_s
    feed = lambda t: (ECHO if echo and t < end else QUIET)
    pending = [(transcript_at, heard(" Yes."))]

    async def sl(d):
        clock.t = round(clock.t + d, 3)
        await sess.on_client_audio(feed(clock.t))
        while pending and pending[0][0] <= clock.t:
            await sess._on_message(pending.pop(0)[1])
        await asyncio.sleep(0)
    gate.sleep = sl
    monkeypatch.setattr(S, "asyncio", fake_asyncio(sess, clock, feed))
    clock.t = 10.2
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    tr = [k for k in sess.live.sent if k[0] == "tool_response"]
    print(f"\nreply_s={reply_s} echo={echo}: state={p.state} clock={clock.t} resp={tr[-1][1]['function_responses'][0].response if tr else None} audit={audit()[-3:]}")
    return p


async def test_E4_late_transcript_with_echo_2_5s(mk, monkeypatch):
    p = await _transcript_late(mk, monkeypatch, 2.5, True)
    assert p.state == "DONE"


async def test_E5_late_transcript_with_echo_1_5s(mk, monkeypatch):
    p = await _transcript_late(mk, monkeypatch, 1.5, True)
    assert p.state == "DONE"


async def test_E6_control_late_transcript_no_echo(mk, monkeypatch):
    p = await _transcript_late(mk, monkeypatch, 2.5, False)
    assert p.state == "DONE"
