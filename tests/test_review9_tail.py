import sys, asyncio
from tests.test_session import mk, heard, tool_call, drain, asked, speak, quiet, reply_audio  # noqa


async def test_F1_polite_fragment_buffered_while_still_talking(mk):
    """'Yes,' ... then 'please go ahead, but not the women one' still being said when settle ends (2.5 s)."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.4)
    clock.t = 9.5
    await sess._on_message(heard(" Yes,"))
    clock.t = 9.9
    await sess._on_message(reply_audio())
    assert p.state == "APPROVED"
    await speak(sess, clock, 10.3, 11.0)  # talking again (as in test_yes_then_still_talking_past_the_settle_never_runs)
    clock.t = 11.0
    await sess._on_message(heard(" please go ahead,"))
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    clock.t = 11.5
    await sess._on_message(heard(" but not the women one."))
    await sess._finalize_user()
    print("\nF1", p.state, [i.result for i in p.items])
    assert p.state != "DONE", "ran on 'Yes, please go ahead' while '...but not the women one' was still being said"


async def test_F2_polite_fragment_arrives_during_settle_buyer_still_talking(mk, monkeypatch):
    import types as pytypes
    import adpilot.voice.session as S
    from tests.test_session import LOUD, QUIET
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.4)
    clock.t = 9.5
    await sess._on_message(heard(" Yes,"))
    clock.t = 9.9
    await sess._on_message(reply_audio())
    assert p.state == "APPROVED"
    ev = [(11.4, heard(" please go ahead,"))]  # the buyer keeps talking 10.6 .. 13.5: '...but not the women one'
    real = asyncio

    async def sl(d):
        clock.t = round(clock.t + d, 3)
        await sess.on_client_audio(LOUD if 10.0 <= clock.t < 13.5 else QUIET)
        while ev and ev[0][0] <= clock.t:
            await sess._on_message(ev.pop(0)[1])
        await real.sleep(0)
    ns = pytypes.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.sleep = sl
    await speak(sess, clock, 10.0, 10.6)
    monkeypatch.setattr(S, "asyncio", ns)
    clock.t = 10.6
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    clock.t = 13.8
    await sess._on_message(heard(" but not the women one."))
    await sess._finalize_user()
    import json, os; print([ (json.loads(l).get("event"), json.loads(l).get("text")) for l in open(os.environ["AUDIT_PATH"])])
    print("\nF2", p.state, [i.result for i in p.items], "approval_text", repr(p.approval_text))
    assert p.state != "DONE", "ran on 'Yes, please go ahead' while '...but not the women one' was still being said"
