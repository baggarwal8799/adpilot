"""Review 11 sims: can the 1.5 s lone-haan join approve via a fragment that is not the buyer's continuation?"""
import asyncio, json, os
import pytest
from tests.test_session import mk, msg, heard, tool_call, drain, asked, speak, quiet, speech, reply_audio, QUIET  # noqa
from tests.test_review9_echo import ECHO, fake_asyncio  # noqa
import adpilot.voice.session as S


def audit():
    return [(json.loads(l).get("event"), json.loads(l).get("text")) for l in open(os.environ["AUDIT_PATH"])]


def resp(sess):
    tr = [k for k in sess.live.sent if k[0] == "tool_response"]
    return tr[-1][1]['function_responses'][0].response if tr else None


async def _murmur_then_ack_echo(mk, monkeypatch, lone_first, frag=" Theek hai,", frag_at=10.8):
    """Buyer murmurs 'hmm' 9.0-9.3 after the question; ASR writes ' Haan.' (the case fix 3/4 exist for).
    Gemini (same audio) takes it as yes and starts its spoken preamble 'Theek hai, pause kar deti hoon.' at 9.9
    (2.0 s of audio, chunked), which finalises the lone haan (held back). The residual echo of the preamble is
    transcribed as user input: `frag` at `frag_at`, finalised by the next model chunk 0.1 s later."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.3)
    await quiet(sess, clock, 9.3, 9.8)
    clock.t = 9.8
    await sess._on_message(heard(" Haan." if lone_first else " Hmm."))
    # model preamble in chunks 9.9 .. 11.9; echo on the mic during it
    t = 9.9
    chunks = [("Theek hai,", 0.5), (" pause", 0.5), (" kar deti", 0.5), (" hoon.", 0.5)]
    i = 0
    for txt, dur in chunks:
        clock.t = round(t, 3)
        await sess._on_message(speech(txt, int(48_000 * dur)))
        # mic: echo of what is playing until the next chunk
        nxt = t + 0.5
        while clock.t + 0.1 < nxt - 1e-9:
            clock.t = round(clock.t + 0.1, 3)
            await sess.on_client_audio(ECHO)
            if frag is not None and abs(clock.t - frag_at) < 1e-6:
                await sess._on_message(heard(frag))
        t = nxt
        i += 1
    after_lone = (p.state, p.lone_yes_heard, p.approval_text)
    clock.t = 12.0
    await sess._on_message(msg(turn_complete=True))
    monkeypatch.setattr(S, "asyncio", fake_asyncio(sess, clock, lambda tt: (ECHO if tt < 12.0 else QUIET)))
    clock.t = 12.0
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    print(f"\nlone_first={lone_first} frag={frag!r}: after preamble={after_lone} final={p.state} resp={resp(sess)}")
    print("audit:", [e for e in audit() if e[0] not in ('proposal_created',)][-6:])
    return p


async def test_J1_lone_haan_plus_echo_of_ack_approves(mk, monkeypatch):
    p = await _murmur_then_ack_echo(mk, monkeypatch, True)
    assert p.state != "DONE", "a held-back lone 'haan' (misheard hmm) + AdPilot's own echoed 'Theek hai' ran the pause"


async def test_J1_control_murmur_heard_as_hmm_same_echo_is_refused(mk, monkeypatch):
    p = await _murmur_then_ack_echo(mk, monkeypatch, False)
    assert p.state != "DONE"


async def test_J2_lone_haan_plus_echo_okay(mk, monkeypatch):
    p = await _murmur_then_ack_echo(mk, monkeypatch, True, frag=" Okay.")
    assert p.state != "DONE"
