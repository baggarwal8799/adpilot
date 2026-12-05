"""Review 14 sims: lone-haan re-ask after review-13 fixes."""
import json, os
import pytest
from google.genai import types
from tests.test_session import mk, msg, heard, tool_call, drain, speak, quiet, speech, reply_audio, QUIET, LOUD  # noqa
from tests.test_review9_echo import fake_asyncio  # noqa
import adpilot.voice.session as S

Q_HI = "Kya main ye teen ad sets pause kar doon? Haan ya nahi boliye."
REASK = "Pause kar doon? Haan ya nahi boliye."


def audit():
    return [(json.loads(l).get("event"), json.loads(l).get("text")) for l in open(os.environ["AUDIT_PATH"])]


def resp(sess):
    tr = [k for k in sess.live.sent if k[0] == "tool_response"]
    return tr[-1][1]['function_responses'][0].response if tr else None


async def asked_q(mk, monkeypatch):
    sess, gate, clock, sent = mk()
    monkeypatch.setattr(S, "asyncio", fake_asyncio(sess, clock, lambda t: QUIET))
    await quiet(sess, clock, -1.0, 0.0)
    await speak(sess, clock, 0.0, 1.5)
    await quiet(sess, clock, 1.5, 2.0)
    clock.t = 1.8
    await sess._on_message(heard("Diwali Sale ka ROAS kal kyun gira?"))
    clock.t = 2.0
    await sess._on_message(tool_call("propose_action", {}))
    await drain(sess)
    p = gate.current()
    clock.t = 3.0
    await sess._on_message(speech(Q_HI, 48_000 * 5))   # plays 3.0-8.0
    clock.t = 3.5
    await sess._on_message(msg(turn_complete=True))
    await quiet(sess, clock, 3.5, 9.0)
    return sess, gate, clock, p


def show(tag, sess, p):
    print(f"\n{tag}: state={p.state} heard={p.lone_yes_heard} reasked={p.lone_yes_reasked} resp={resp(sess)}")
    print("  audit:", [e for e in audit() if e[0] not in ('proposal_created',)][-7:])


async def lone_haan(sess, clock, t0, txt=" Haan."):
    await speak(sess, clock, t0, t0 + 0.3)
    await quiet(sess, clock, t0 + 0.3, t0 + 0.8)
    clock.t = t0 + 0.8
    await sess._on_message(msg(input_transcription=types.Transcription(text=txt, finished=True)))


async def execute(sess, clock, p, t):
    clock.t = t
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)


async def test_A_normal_reask_flow(mk, monkeypatch):
    sess, gate, clock, p = await asked_q(mk, monkeypatch)
    await lone_haan(sess, clock, 9.0)
    await execute(sess, clock, p, 10.0)
    show("A after 1st execute", sess, p)
    assert p.state == "PENDING" and "haan" in str(resp(sess)).lower()
    clock.t = 11.0
    await sess._on_message(speech(REASK, 48_000 * 3))   # plays 11.0-14.0
    clock.t = 11.3
    await sess._on_message(msg(turn_complete=True))
    await quiet(sess, clock, 11.3, 14.5)
    await lone_haan(sess, clock, 14.5)
    assert p.state == "PENDING", p.state  # a lone haan never approves by voice, even after the re-ask
    await lone_haan(sess, clock, 15.5, " Haan, pause karo.")
    assert p.state == "APPROVED", p.state
    await execute(sess, clock, p, 16.5)
    show("A final", sess, p)
    assert p.state == "DONE"


async def test_B_model_reasks_without_execute(mk, monkeypatch):
    sess, gate, clock, p = await asked_q(mk, monkeypatch)
    await lone_haan(sess, clock, 9.0)
    clock.t = 10.0
    await sess._on_message(speech(REASK, 48_000 * 3))   # model re-asks itself, no execute
    clock.t = 10.3
    await sess._on_message(msg(turn_complete=True))
    await quiet(sess, clock, 10.3, 13.5)
    await lone_haan(sess, clock, 13.5)
    show("B after 2nd haan", sess, p)
    assert p.state == "PENDING"            # held: no real re-ask yet
    await execute(sess, clock, p, 14.5)
    assert p.state == "PENDING"
    clock.t = 15.5
    await sess._on_message(speech(REASK, 48_000 * 3))   # 15.5-18.5
    clock.t = 15.8
    await sess._on_message(msg(turn_complete=True))
    await quiet(sess, clock, 15.8, 19.0)
    await lone_haan(sess, clock, 19.0)
    assert p.state == "PENDING"  # still only "haan"
    await lone_haan(sess, clock, 20.0, " Haan ji, pause kar do.")
    await execute(sess, clock, p, 21.0)
    show("B final", sess, p)
    assert p.state == "DONE"


@pytest.mark.parametrize("second_at", [10.3, 10.6, 11.0])
@pytest.mark.parametrize("txt", [" Haan.", " Hmm."])
async def test_C_second_haan_before_reask_audio_counts(mk, monkeypatch, second_at, txt):
    """1st 'Haan.' 9.0; execute 10.0 refused (~10.0). The buyer, hearing silence, says 'Haan' (or murmurs 'hmm',
    misheard) again at second_at, BEFORE AdPilot's re-ask. The re-ask audio arrives at 11.4, before that transcript
    (the known ordering of test_yes_whose_transcript_arrives_after_adpilot_starts_replying_is_accepted)."""
    sess, gate, clock, p = await asked_q(mk, monkeypatch)
    await lone_haan(sess, clock, 9.0)
    await execute(sess, clock, p, 10.0)
    assert p.state == "PENDING"
    await quiet(sess, clock, 10.0, second_at)
    await speak(sess, clock, second_at, second_at + 0.3)
    await quiet(sess, clock, second_at + 0.3, 11.4)
    clock.t = 11.4
    await sess._on_message(speech(REASK, 48_000 * 3))   # re-ask audio starts arriving; transcript not here yet
    clock.t = 11.6
    await sess._on_message(heard(" Haan." if txt == " Haan." else " Haan."))   # 'hmm' transcribed as 'Haan'
    clock.t = 11.7
    await sess._on_message(reply_audio(24_000))         # next re-ask chunk finalises the buffer
    show(f"C second_at={second_at}", sess, p)
    approved = p.state == "APPROVED"
    await execute(sess, clock, p, 12.0)                 # Gemini heard the second haan and calls execute
    show(f"C final second_at={second_at}", sess, p)
    assert not approved and p.state != "DONE", "second lone haan that began BEFORE the re-ask approved the change"


@pytest.mark.parametrize("second_at", [11.2, 11.6, 12.0, 12.2])
async def test_D_realistic_wait_second_haan_near_refusal(mk, monkeypatch, second_at):
    """As C, but the gate's 2 s wait advances the clock (execute 10.0 -> refused ~12.0, with the end-of-wait flush).
    'Haan' #2 spoken second_at..+0.3 into the silence; re-ask audio arrives 12.6, transcript of #2 at 12.8."""
    sess, gate, clock, p = await asked_q(mk, monkeypatch)
    mic = lambda t: LOUD if second_at <= t < second_at + 0.3 else QUIET

    async def gsleep(d):
        clock.t = round(clock.t + d, 3)
        await sess.on_client_audio(mic(clock.t))
    gate.sleep = gsleep
    monkeypatch.setattr(S, "asyncio", fake_asyncio(sess, clock, mic))
    await lone_haan(sess, clock, 9.0)
    await execute(sess, clock, p, 10.0)
    print("\nrefused_at", p.lone_yes_refused_at, "clock", clock.t)
    t = clock.t
    while t + 0.1 < 12.6 - 1e-9:
        t = round(t + 0.1, 3); clock.t = t
        await sess.on_client_audio(mic(t))
    clock.t = 12.6
    await sess._on_message(speech(REASK, 48_000 * 3))
    clock.t = 12.8
    await sess._on_message(heard(" Haan."))
    clock.t = 12.9
    await sess._on_message(reply_audio(24_000))
    approved = p.state == "APPROVED"
    await execute(sess, clock, p, 13.2)
    show(f"D second_at={second_at}", sess, p)
    assert not approved and p.state != "DONE", "second lone haan that began BEFORE the re-ask approved the change"


@pytest.mark.parametrize("second_at", [11.2, 11.6, 11.9, 12.1, 12.3])
@pytest.mark.parametrize("transcript_at", [12.8, 13.0])
async def test_E_real_2s_wait(mk, monkeypatch, second_at, transcript_at):
    """Gate called directly with the production 2 s wait (clock advances): execute 10.0 -> refused 12.0 after the
    end-of-wait flush. Re-ask audio 12.6; transcript of 'Haan' #2 (spoken second_at..+0.3) arrives transcript_at."""
    from adpilot.gate import GateError
    sess, gate, clock, p = await asked_q(mk, monkeypatch)
    mic = lambda t: LOUD if second_at <= t < second_at + 0.3 else QUIET

    async def gsleep(d):
        clock.t = round(clock.t + d, 3)
        await sess.on_client_audio(mic(clock.t))
    gate.sleep = gsleep
    monkeypatch.setattr(S, "asyncio", fake_asyncio(sess, clock, mic))
    await lone_haan(sess, clock, 9.0)
    clock.t = 10.0
    with pytest.raises(GateError):
        await gate.execute(p.id)
    refused = p.lone_yes_refused_at
    t = clock.t
    while t + 0.1 < 12.6 - 1e-9:
        t = round(t + 0.1, 3); clock.t = t
        await sess.on_client_audio(mic(t))
    clock.t = 12.6
    await sess._on_message(speech(REASK, 48_000 * 3))
    clock.t = transcript_at
    await sess._on_message(heard(" Haan."))
    clock.t = transcript_at + 0.1
    await sess._on_message(reply_audio(24_000))
    print(f"\nE second_at={second_at} tr={transcript_at} refused_at={refused} state={p.state} audit={audit()[-3:]}")
    assert p.state != "APPROVED", "second lone haan that began BEFORE the re-ask approved the change"
