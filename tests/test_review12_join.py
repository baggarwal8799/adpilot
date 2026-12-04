"""Review 12 sims: does the review-11 _in_agent_speech guard refuse genuine split 'Haan,' + continuation, and
does anything let a held lone 'haan' approve without a second genuine yes?"""
import json, os
import pytest
from google.genai import types
from tests.test_session import mk, msg, heard, tool_call, drain, speak, quiet, speech, reply_audio, QUIET  # noqa
from adpilot.gate import ActionGate

Q_HI = "Kya main ye teen ad sets pause kar doon? Haan ya nahi boliye."
Q_HI_ASR_DO = "Kya main ye teen ad sets pause kar do? Haan ya nahi boliye."
Q_EN = "Shall I pause these three ad sets? Say yes to pause, or no to keep them running."


def audit():
    return [(json.loads(l).get("event"), json.loads(l).get("text")) for l in open(os.environ["AUDIT_PATH"])][-4:]


async def asked_q(mk, q):
    sess, gate, clock, sent = mk()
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
    await sess._on_message(speech(q, 48_000 * 5))
    clock.t = 3.5
    await sess._on_message(msg(turn_complete=True))
    return sess, gate, clock, p


async def split(mk, q, reply_txt, cont, speak_until=9.8):
    """'Haan, <cont>' spoken 9.0-speak_until; ' Haan,' at 10.0; AdPilot's reply starts at 10.1 (finalises the
    'Haan,'), with output transcription reply_txt (None = audio only); ' <cont>' at 10.3; tool call 10.4."""
    sess, gate, clock, p = await asked_q(mk, q)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, speak_until)
    await quiet(sess, clock, speak_until, 10.0)
    clock.t = 10.0
    await sess._on_message(heard(" Haan,"))
    clock.t = 10.1
    await sess._on_message(reply_audio() if reply_txt is None else speech(reply_txt, 48_000))
    clock.t = 10.3
    await sess._on_message(heard(" " + cont))
    clock.t = 10.4
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    return p


CASES = [
    # (question, AdPilot reply transcript at 10.1, continuation)
    (Q_HI, None, "kar do."),
    (Q_HI, "Theek hai,", "kar do."),
    (Q_HI, "Theek hai, pause kar deti hoon.", "kar do."),
    (Q_HI_ASR_DO, None, "kar do."),               # output ASR writes "kar doon" as "kar do"
    (Q_HI, "Haan, kar doon?", "kar do."),
    (Q_HI, None, "pause kar do."),
    (Q_HI_ASR_DO, None, "pause kar do."),
    (Q_HI, "Theek hai,", "theek hai."),
    (Q_HI, None, "go ahead."),
    (Q_EN, None, "go ahead."),
    (Q_EN, "Okay,", "okay."),
    (Q_HI, None, "haan."),
    (Q_HI, None, "pause."),
    (Q_HI, "ठीक है, पॉज़ कर देती हूँ।", "कर दो।"),
    (Q_HI, "ठीक है, पॉज़ कर दो?", "कर दो।"),
]


@pytest.mark.parametrize("q,reply,cont", CASES)
async def test_split_genuine_reply(mk, q, reply, cont):
    p = await split(mk, q, reply, cont)
    print(f"\nRESULT q={'HI' if q==Q_HI else 'HI_DO' if q==Q_HI_ASR_DO else 'EN'} reply={reply!r} cont={cont!r} -> {p.state} | {audit()[-3:]}")


@pytest.mark.parametrize("frag", [".", "...", "-", "?", "!", " ", "।"])
async def test_lone_misheard_haan_plus_punct_fragment(mk, frag):
    """A murmur 9.0-9.3 transcribed ' Haan' (no punctuation); AdPilot's reply starts 9.9 and finalises it (held as a
    lone haan); then a punctuation-only fragment arrives at 10.1 with no new speech. Must not approve."""
    sess, gate, clock, p = await asked_q(mk, Q_HI)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.3)
    await quiet(sess, clock, 9.3, 9.8)
    clock.t = 9.8
    await sess._on_message(heard(" Haan"))
    clock.t = 9.9
    await sess._on_message(reply_audio())
    clock.t = 10.1
    await sess._on_message(heard(frag))
    clock.t = 10.2
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    print(f"\nPUNCT frag={frag!r} -> {p.state} approval_text={p.approval_text!r} | {audit()[-3:]}")
    assert p.state != "DONE"


async def test_two_murmurs_no_reask(mk):
    """Two murmurs, each transcribed ' Haan.' and finalised separately (input_transcription.finished), with no
    AdPilot speech between them. Design says: AdPilot asks again, THEN a second yes counts."""
    sess, gate, clock, p = await asked_q(mk, Q_HI)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.3)
    await quiet(sess, clock, 9.3, 9.5)
    clock.t = 9.5
    await sess._on_message(msg(input_transcription=types.Transcription(text=" Haan.", finished=True)))
    first = (p.state, p.lone_yes_heard)
    await quiet(sess, clock, 9.5, 10.5)
    await speak(sess, clock, 10.5, 10.8)
    await quiet(sess, clock, 10.8, 11.0)
    clock.t = 11.0
    await sess._on_message(msg(input_transcription=types.Transcription(text=" Haan.", finished=True)))
    print(f"\nTWO first={first} second={p.state} | {audit()[-3:]}")
