"""Voice-session timing: which transcripts may answer a proposal, driven by fake Live messages and a fake clock."""
from __future__ import annotations

import asyncio
import struct

import pytest
from google.genai import types

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.gate import ActionGate, GateError, ItemSpec
from adpilot.voice.session import VoiceSession
from tests.fakes import FakePlatform, adset

LOUD = struct.pack("<1600h", *([4000, -4000] * 800))  # 0.1 s of speech at 16 kHz
QUIET = bytes(3200)


class Clock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeLive:
    def __init__(self):
        self.sent = []

    async def send_tool_response(self, **kw):
        self.sent.append(("tool_response", kw))

    async def send_client_content(self, **kw):
        self.sent.append(("client_content", kw))

    async def send_realtime_input(self, **kw):
        pass


class Tools:
    def __init__(self, gate):
        self.gate = gate

    def declarations(self):
        return []

    async def dispatch(self, name, args):
        if name == "propose_action":
            p = await self.gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
            return {"ok": True, "proposal_id": p.id}
        if name == "execute_approved_action":
            try:
                p = await self.gate.execute(args["proposal_id"], wait_for_approval_s=0.5)
                return {"ok": True, "state": p.state}
            except GateError as e:
                return {"ok": False, "error": str(e)}
        return {"ok": True}


def msg(**sc):
    return types.LiveServerMessage(server_content=types.LiveServerContent(**sc))


def heard(text):
    return msg(input_transcription=types.Transcription(text=text))


def agent_audio():
    return msg(model_turn=types.Content(role="model", parts=[types.Part(inline_data=types.Blob(data=b"\0\0", mime_type="audio/pcm"))]))


def tool_call(name, args):
    return types.LiveServerMessage(tool_call=types.LiveServerToolCall(
        function_calls=[types.FunctionCall(id="f1", name=name, args=args)]))


@pytest.fixture
def mk(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")

    def make(t0=0.0):
        clock = Clock(t0)
        s = Settings()
        meta = FakePlatform("meta", [adset("1", "Women")])
        gate = ActionGate({"meta": meta}, AuditLog(s), s, clock=clock)
        sent = []

        async def sj(o):
            sent.append(o)

        async def sb(b):
            pass

        sess = VoiceSession(s, Tools(gate), gate, sj, sb, client=object(), clock=clock)
        sess.live = FakeLive()
        return sess, gate, clock, sent
    return make


async def drain(sess):
    while sess._tool_tasks:
        await asyncio.gather(*list(sess._tool_tasks), return_exceptions=True)


async def test_late_tail_of_the_request_never_approves(mk):
    """'Pause the women ad set, yes do it': the tail's transcript arrives after AdPilot started asking."""
    sess, gate, clock, _ = mk()
    for i in range(-10, 0):  # the mic is open (room noise) before the user speaks
        clock.t = i * 0.1
        await sess.on_client_audio(QUIET)
    for i in range(20):
        clock.t = i * 0.1
        await sess.on_client_audio(LOUD)
    for i in range(20, 60):
        clock.t = i * 0.1
        await sess.on_client_audio(QUIET)
    clock.t = 2.1
    await sess._on_message(heard("Pause the women ad set,"))
    clock.t = 2.3
    await sess._on_message(tool_call("propose_action", {}))
    await drain(sess)
    p = gate.current()
    clock.t = 3.0
    await sess._on_message(agent_audio())
    clock.t = 3.2
    await sess._on_message(heard(" yes do it."))
    clock.t = 3.4
    await sess._on_message(agent_audio())
    assert p.state == "PENDING" and p.approval_text == ""


async def test_yes_still_in_the_buffer_is_judged_at_the_end_of_the_wait(mk):
    """The model calls execute before the 'yes' transcript is finalised: the gate pulls it from the buffer."""
    sess, gate, clock, _ = mk(100.0)
    for i in range(10):
        clock.t = 99.0 + i * 0.1
        await sess.on_client_audio(QUIET)
    clock.t = 100.0
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    clock.t = 101.0
    await sess._on_message(agent_audio())  # AdPilot asks
    for i in range(10):
        clock.t = 103.0 + i * 0.05
        await sess.on_client_audio(LOUD)
    clock.t = 104.0
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await asyncio.sleep(0.05)
    clock.t = 104.3
    await sess._on_message(heard("Yes."))  # arrives during the wait, nothing else finalises it
    await drain(sess)
    assert p.state == "DONE"


async def test_typed_yes_before_the_question_is_ignored_in_the_voice_app(mk):
    sess, gate, clock, _ = mk()
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    clock.t = 0.5
    await sess.on_client_json({"type": "text", "text": "yes"})
    assert p.state == "PENDING"
    clock.t = 1.0
    await sess._on_message(agent_audio())
    clock.t = 3.0
    await sess.on_client_json({"type": "text", "text": "yes"})
    assert p.state == "APPROVED"


async def test_typed_no_before_the_question_still_cancels(mk):
    sess, gate, clock, _ = mk()
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    await sess.on_client_json({"type": "text", "text": "no, don't"})
    assert p.state == "DENIED"


async def test_small_talk_does_not_inflate_the_latency_of_the_real_question(mk):
    sess, gate, clock, _ = mk()
    await sess.on_client_json({"type": "text", "text": "hello"})
    clock.t = 1.0
    await sess._on_message(agent_audio())
    clock.t = 30.0
    await sess.on_client_json({"type": "text", "text": "why did the ROAS drop yesterday?"})
    assert sess.cycle.marks["question_end"] == 30.0
    assert "first_answer_audio" not in sess.cycle.marks


def test_gate_without_voice_session_accepts_typed_yes_immediately(tmp_path, monkeypatch):
    """The Agent Engine (typed) agent never plays audio, so the typed guard must stay off there."""
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "a.jsonl"))
    s = Settings()
    gate = ActionGate({"meta": FakePlatform("meta", [adset("1", "W")])}, AuditLog(s), s)
    assert gate.require_question_for_text is False and gate.flush_pending_reply is None


async def test_a_yes_the_mic_did_not_hear_is_asked_again_never_accepted(mk):
    """A transcript with no new speech on the mic (a soft 'haan' below the threshold, or a late tail) never approves."""
    sess, gate, clock, _ = mk()
    for i in range(-10, 0):
        clock.t = i * 0.1
        await sess.on_client_audio(QUIET)
    for i in range(20):
        clock.t = i * 0.1
        await sess.on_client_audio(LOUD)
    clock.t = 2.1
    await sess._on_message(heard("Why did the ROAS drop?"))
    clock.t = 2.3
    await sess._on_message(tool_call("propose_action", {}))
    await drain(sess)
    p = gate.current()
    clock.t = 3.0
    await sess._on_message(agent_audio())
    await sess._on_message(msg(output_transcription=types.Transcription(text="Shall I pause them?")))
    clock.t = 3.5
    await sess._on_message(msg(turn_complete=True))  # AdPilot finished asking
    clock.t = 12.0
    await sess._on_message(heard("Haan."))
    clock.t = 12.3
    await sess._on_message(agent_audio())
    assert p.state == "PENDING"


async def test_end_of_wait_flush_never_cuts_a_reply_still_being_spoken(mk):
    sess, gate, clock, _ = mk(100.0)
    for i in range(10):
        clock.t = 99.0 + i * 0.1
        await sess.on_client_audio(QUIET)
    clock.t = 100.0
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    clock.t = 101.0
    await sess._on_message(agent_audio())
    clock.t = 103.0
    await sess._on_message(heard("Haan kar do"))
    clock.t = 103.2
    await sess.on_client_audio(LOUD)  # still talking: "...lekin Delhi wala mat karo"
    await sess._flush_reply()
    assert p.state == "PENDING" and sess._user_buf


async def test_agents_own_question_tail_in_the_mic_does_not_cancel(mk):
    sess, gate, clock, _ = mk()
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    clock.t = 1.0
    await sess._on_message(agent_audio())
    gate.note_agent_partial("Kya main ye teen ad sets pause kar doon? Haan ya nahi boliye.")
    from tests.fakes import say
    await say(gate, "haan ya nahi boliye", started_at=2.0)
    assert p.state == "PENDING"
    gate.note_agent_partial("")
    gate.note_agent_speech("Say yes to pause, or no to keep them running.")
    await say(gate, "No, keep them running.", started_at=4.0)
    assert p.state == "DENIED"


async def test_late_tail_arriving_seconds_into_the_question_still_never_approves(mk):
    sess, gate, clock, _ = mk()
    for i in range(-10, 0):
        clock.t = i * 0.1
        await sess.on_client_audio(QUIET)
    for i in range(20):
        clock.t = i * 0.1
        await sess.on_client_audio(LOUD)
    clock.t = 2.1
    await sess._on_message(heard("Pause the women ad set,"))
    clock.t = 2.3
    await sess._on_message(tool_call("propose_action", {}))
    await drain(sess)
    p = gate.current()
    clock.t = 4.0
    await sess._on_message(agent_audio())
    clock.t = 5.5
    await sess._on_message(heard(" yes do it."))
    clock.t = 5.7
    await sess._on_message(agent_audio())
    assert p.state == "PENDING"


async def test_echo_of_the_question_after_turn_complete_does_not_cancel(mk):
    sess, gate, clock, _ = mk()
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    clock.t = 1.0
    out = types.LiveServerMessage(server_content=types.LiveServerContent(
        model_turn=types.Content(role="model", parts=[types.Part(inline_data=types.Blob(data=bytes(48_000 * 4), mime_type="audio/pcm"))]),
        output_transcription=types.Transcription(text="Kya main ye teen ad sets pause kar doon? Haan ya nahi boliye.")))
    await sess._on_message(out)
    clock.t = 1.5
    await sess._on_message(msg(turn_complete=True))  # generation done; the browser plays until ~5.0
    clock.t = 5.6
    await sess._on_message(heard("Haan ya nahi boliye."))
    sess.vad.utterance_start = 4.2  # the echo started while the speakers were still playing
    await sess._finalize_user()
    assert p.state == "PENDING"
    clock.t = 9.0
    sess.vad.utterance_start = 8.0
    await sess._on_message(heard("No, keep them running."))
    await sess._finalize_user()
    assert p.state == "DENIED"


def speech(text, nbytes):
    return msg(model_turn=types.Content(role="model", parts=[types.Part(inline_data=types.Blob(data=bytes(nbytes), mime_type="audio/pcm"))]),
               output_transcription=types.Transcription(text=text))


async def speak(sess, clock, t0, t1):
    for i in range(int(round((t1 - t0) * 10))):
        clock.t = t0 + i * 0.1
        await sess.on_client_audio(LOUD)


async def quiet(sess, clock, t0, t1):
    for i in range(int(round((t1 - t0) * 10))):
        clock.t = t0 + i * 0.1
        await sess.on_client_audio(QUIET)


async def asked(mk):
    """Proposal made at 2.0; AdPilot's question arrives at 3.0 and plays for 5 s (until 8.0); turn_complete at 3.5."""
    sess, gate, clock, sent = mk()
    await quiet(sess, clock, -1.0, 0.0)
    await speak(sess, clock, 0.0, 1.5)
    await quiet(sess, clock, 1.5, 2.0)
    clock.t = 1.8
    await sess._on_message(heard("Why did the Wedding Season Sale ROAS drop yesterday?"))
    clock.t = 2.0
    await sess._on_message(tool_call("propose_action", {}))
    await drain(sess)
    p = gate.current()
    clock.t = 3.0
    await sess._on_message(speech("Shall I pause these three ad sets? Say yes to pause, or no to keep them running.", 48_000 * 5))
    clock.t = 3.5
    await sess._on_message(msg(turn_complete=True))
    return sess, gate, clock, p


async def test_yes_after_the_question_finished_playing_is_accepted(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.6)
    clock.t = 10.2
    await sess._on_message(heard("Yes, go ahead."))
    await sess._finalize_user()
    assert p.state == "APPROVED"


async def test_yes_said_over_the_question_is_asked_again(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 5.0)
    await speak(sess, clock, 5.0, 5.5)  # while the speakers still play the question (until 8.0)
    clock.t = 6.0
    await sess._on_message(heard("Yes."))
    await sess._finalize_user()
    assert p.state == "PENDING"


async def test_late_tail_after_turn_complete_never_approves(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 5.5)
    clock.t = 5.5
    await sess._on_message(heard(" yes do it."))  # tail of the request, no new speech on the mic
    await sess._finalize_user()
    assert p.state == "PENDING"


async def test_echo_of_question_tail_with_a_gap_in_the_audio_does_not_cancel(mk):
    sess, gate, clock, sent = mk()
    await quiet(sess, clock, -1.0, 0.0)
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    clock.t = 0.5
    await sess._on_message(speech("Let me check. ", 48_000 * 1))      # plays 0.5-1.5
    clock.t = 3.5
    await sess._on_message(speech("Kya main ye teen ad sets pause kar doon? Haan ya nahi boliye.", 48_000 * 6))  # 3.5-9.5
    clock.t = 4.0
    await sess._on_message(msg(turn_complete=True))
    await quiet(sess, clock, 4.0, 8.8)
    await speak(sess, clock, 8.8, 9.6)  # the speakers' echo of the last words
    clock.t = 10.0
    await sess._on_message(heard("Haan ya nahi boliye."))
    await sess._finalize_user()
    assert p.state == "PENDING"


async def test_barge_in_no_over_the_question_is_obeyed(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 5.0)
    await speak(sess, clock, 5.0, 5.8)
    clock.t = 5.9
    await sess._on_message(msg(interrupted=True))
    await sess._on_message(heard("Keep them running."))
    await sess._finalize_user()
    assert p.state == "DENIED"


def reply_audio(nbytes=48_000):
    return msg(model_turn=types.Content(role="model", parts=[types.Part(inline_data=types.Blob(data=bytes(nbytes), mime_type="audio/pcm"))]))


async def test_yes_whose_transcript_arrives_after_adpilot_starts_replying_is_accepted(mk):
    """Question plays 3.0-8.0; 'Yes' said 9.0-9.4; AdPilot's reply audio (9.9) comes BEFORE the transcript (10.1)."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.4)
    await quiet(sess, clock, 9.4, 9.9)
    clock.t = 9.9
    await sess._on_message(reply_audio())
    clock.t = 10.1
    await sess._on_message(heard(" Yes."))
    clock.t = 10.2
    await sess._on_message(reply_audio())
    assert p.state == "APPROVED"
    clock.t = 10.3
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    assert p.state == "DONE"


async def test_yes_over_the_question_is_still_refused_when_adpilot_keeps_talking(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 5.0)
    await speak(sess, clock, 5.0, 5.5)
    clock.t = 6.0
    await sess._on_message(heard("Yes."))
    await sess._on_message(reply_audio())
    assert p.state == "PENDING"


async def test_quick_yes_right_after_the_speakers_echo_is_accepted(mk):
    """Echo cancellation lets the question through the mic (3.6-8.1); the buyer answers at 8.5."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 3.6)
    echo = struct.pack("<1600h", *([1200, -1200] * 800))  # residual echo: well above silence, below the voice
    for i in range(45):
        clock.t = 3.6 + i * 0.1
        await sess.on_client_audio(echo)
    await quiet(sess, clock, 8.1, 8.5)
    await speak(sess, clock, 8.5, 9.0)
    clock.t = 9.3
    await sess._on_message(heard(" Yes."))
    await sess._finalize_user()
    assert p.state == "APPROVED"


async def test_yes_but_not_the_women_one_never_runs_on_the_yes_alone(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 10.5)
    await quiet(sess, clock, 10.5, 11.0)
    clock.t = 9.4
    await sess._on_message(heard(" Yes,"))
    clock.t = 11.0
    await sess._on_message(reply_audio())  # "Okay..." finalises the partial "Yes,"
    clock.t = 11.1
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await asyncio.sleep(0)
    clock.t = 11.3
    await sess._on_message(heard(" but not the women one."))
    await drain(sess)
    assert p.state != "DONE" and not [i for i in p.items if i.result == "done"]


async def test_button_approve_is_carried_out_by_the_server_itself(mk):
    sess, gate, clock, sent = mk()
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    await sess.on_client_json({"type": "approve", "proposal_id": p.id, "approve": True})
    await drain(sess)
    assert p.state == "DONE"
    note = [k for k in sess.live.sent if k[0] == "client_content"][-1][1]
    assert "already ran it" in str(note)


async def test_typed_yes_is_carried_out_by_the_server_itself(mk):
    sess, gate, clock, sent = mk()
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    clock.t = 1.0
    await sess._on_message(reply_audio())  # AdPilot asks
    clock.t = 4.0
    await sess.on_client_json({"type": "text", "text": "हाँ"})
    await drain(sess)
    assert p.state == "DONE"


async def test_button_reject_closes_the_metrics_cycle(mk):
    sess, gate, clock, sent = mk()
    await sess.on_client_json({"type": "text", "text": "why did the ROAS drop?"})
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    await sess.on_client_json({"type": "approve", "proposal_id": p.id, "approve": False})
    assert p.state == "DENIED" and sess.cycle.outcome == "denied"


async def test_polite_tail_after_a_spoken_yes_keeps_the_approval(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.8)
    clock.t = 9.4
    await sess._on_message(heard(" Yes,"))
    clock.t = 10.0
    await sess._on_message(reply_audio())  # finalises "Yes,"
    assert p.state == "APPROVED"
    clock.t = 10.2
    await sess._on_message(heard(" please."))
    await sess._finalize_user()
    assert p.state == "APPROVED"


async def test_yes_transcript_landing_during_the_gate_wait_after_reply_audio_is_accepted(mk):
    """Review 7 R1: reply audio (9.9) then execute (10.2), the 'Yes.' transcript lands at 10.5 inside the wait."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.4)
    await quiet(sess, clock, 9.4, 9.9)
    clock.t = 9.9
    await sess._on_message(reply_audio(72_000))
    clock.t = 10.2
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await asyncio.sleep(0.05)
    clock.t = 10.5
    await sess._on_message(heard(" Yes."))
    await quiet(sess, clock, 10.5, 12.0)
    await drain(sess)
    assert p.state == "DONE"


async def test_yes_then_still_talking_past_the_settle_never_runs(mk):
    """Review 8 S1: 'Yes,' … pause … 'but not the women one, keep that running' still being said when settle ends."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.4)
    clock.t = 9.5
    await sess._on_message(heard(" Yes,"))
    clock.t = 9.9
    await sess._on_message(reply_audio())
    assert p.state == "APPROVED"
    await speak(sess, clock, 10.3, 11.0)  # talking again
    clock.t = 11.0
    await sess._on_message(heard(" but not"))
    await sess._on_message(tool_call("execute_approved_action", {"proposal_id": p.id}))
    await drain(sess)
    assert p.state != "DONE" and not [i for i in p.items if i.result == "done"]


async def test_reject_click_after_the_change_ran_does_not_claim_nothing_changed(mk):
    sess, gate, clock, sent = mk()
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    await sess.on_client_json({"type": "approve", "proposal_id": p.id, "approve": True})
    await drain(sess)
    assert p.state == "DONE"
    await sess.on_client_json({"type": "approve", "proposal_id": p.id, "approve": False})
    last = str([k for k in sess.live.sent if k[0] == "client_content"][-1][1])
    assert "Nothing was changed" not in last and "already" in last


async def test_lone_spoken_haan_never_approves_a_phrase_after_the_reask_does(mk):
    """'Hmm' is transcribed as 'Haan.' in 2 of 4 runs, again and again: a lone spoken haan never approves."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.3)
    clock.t = 9.4
    await sess._on_message(heard(" Haan."))
    await quiet(sess, clock, 9.4, 11.0)
    await sess._finalize_user()
    assert p.state == "PENDING" and p.lone_yes_heard
    with pytest.raises(GateError, match="haan"):
        await gate.execute(p.id)
    clock.t = 12.0
    await sess._on_message(reply_audio())  # AdPilot asks again
    await quiet(sess, clock, 15.0, 16.0)
    await speak(sess, clock, 16.0, 16.3)
    clock.t = 16.4
    await sess._on_message(heard(" Haan."))
    await quiet(sess, clock, 16.4, 18.0)
    await sess._finalize_user()
    assert p.state == "PENDING"
    await speak(sess, clock, 19.0, 19.8)
    clock.t = 19.9
    await sess._on_message(heard(" Haan, pause karo."))
    await quiet(sess, clock, 19.9, 21.5)
    await sess._finalize_user()
    assert p.state == "APPROVED"


async def test_full_haan_kar_do_counts_first_time(mk):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.8)
    clock.t = 9.9
    await sess._on_message(heard(" Haan, kar do."))
    await quiet(sess, clock, 9.9, 11.5)
    await sess._finalize_user()
    assert p.state == "APPROVED"


async def test_settle_cap_never_runs_while_the_buyer_is_still_talking(mk):
    """Review 10 #2: at the 6 s cap the loop must apply the still-talking rule, not fall through to 'run'."""
    sess, gate, clock, p = await asked(mk)
    sess._play_end = 100.0  # AdPilot still 'playing': every voiced frame could be echo, so settle waits to its cap
    sess.vad.last_voiced = clock()
    sess._last_input_chunk = clock()

    async def fake_sleep(d):
        clock.t += d
        sess.vad.last_voiced = clock.t  # buyer keeps talking
        sess._last_input_chunk = clock.t
    import types as _t
    real = asyncio
    import adpilot.voice.session as S
    ns = _t.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    ns.sleep = fake_sleep
    S_async = S.asyncio
    S.asyncio = ns
    try:
        assert await sess._settle_reply() is False
    finally:
        S.asyncio = S_async


@pytest.mark.parametrize("first,second", [(" Kar do", " na"), (" kar do", " na kr"), (" haan kar do", " na abhi"),
                                          (" करो", " ना"), (" कर दो", " ना")])
async def test_review18_separate_na_after_a_spoken_yes_cancels(mk, first, second):
    """'Kar do' then a separate 'na': joined they read as the softening tag ('kar do na'), but the new piece is a no."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.8)
    clock.t = 9.4
    await sess._on_message(heard(first))
    clock.t = 10.0
    await sess._on_message(reply_audio())
    assert p.state == "APPROVED"
    clock.t = 10.2
    await sess._on_message(heard(second))
    await sess._finalize_user()
    assert p.state != "APPROVED"


@pytest.mark.parametrize("first,second", [(" Haan, pause kar do", " koi baat nahi"), (" Yes, pause them", " actually, don't worry")])
async def test_review21_never_mind_after_a_spoken_yes_takes_it_back(mk, first, second):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.8)
    clock.t = 9.4
    await sess._on_message(heard(first))
    clock.t = 10.0
    await sess._on_message(reply_audio())
    assert p.state == "APPROVED"
    clock.t = 10.2
    await sess._on_message(heard(second))
    await sess._finalize_user()
    assert p.state != "APPROVED"


@pytest.mark.parametrize("first,second", [(" Yes, pause them.", " Actually, all good."), (" Yes, pause them.", " Actually it's fine."),
                                          (" Haan, pause kar do", " actually theek hai"), (" Haan, pause kar do", " abhi fine hai"),
                                          (" Yes, pause them", " all ok")])
async def test_review24_no_need_after_a_spoken_yes_takes_it_back(mk, first, second):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.8)
    clock.t = 9.4
    await sess._on_message(heard(first))
    clock.t = 10.0
    await sess._on_message(reply_audio())
    assert p.state == "APPROVED"
    clock.t = 10.2
    await sess._on_message(heard(second))
    await sess._finalize_user()
    assert p.state != "APPROVED"


@pytest.mark.parametrize("first,second", [(" Yes, pause them.", " all great thanks"), (" Yes, pause them.", " all perfect")])
async def test_review26_all_great_after_a_spoken_yes_takes_it_back(mk, first, second):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.8)
    clock.t = 9.4
    await sess._on_message(heard(first))
    clock.t = 10.0
    await sess._on_message(reply_audio())
    assert p.state == "APPROVED"
    clock.t = 10.2
    await sess._on_message(heard(second))
    await sess._finalize_user()
    assert p.state != "APPROVED"


def user_finals(sent):
    return [m["text"] for m in sent if m.get("type") == "transcript" and m.get("role") == "user" and m.get("final")]


async def test_same_sentence_sent_again_after_a_tool_is_shown_once(mk):
    """Seen live 5 Dec: the sentence was finalised when the model called a tool, then arrived again, word for word,
    with no new speech on the mic: it showed twice in the conversation."""
    sess, gate, clock, sent = mk()
    await quiet(sess, clock, -1.0, 0.0)
    await speak(sess, clock, 0.0, 1.5)
    await quiet(sess, clock, 1.5, 2.0)
    clock.t = 1.8
    await sess._on_message(heard("Haan, top wale ka status"))
    await sess._on_message(heard(" kya hai?"))
    clock.t = 2.0
    await sess._on_message(tool_call("get_ad_set_status", {}))
    await drain(sess)
    await quiet(sess, clock, 2.0, 3.0)
    clock.t = 3.0
    await sess._on_message(heard("Haan, top wale"))  # the re-send, in pieces
    await sess._on_message(heard(" ka status kya hai?"))
    await sess._on_message(msg(turn_complete=True))
    assert user_finals(sent) == ["Haan, top wale ka status kya hai?"]


async def test_resend_in_one_piece_marked_finished_is_dropped(mk):
    sess, gate, clock, sent = mk()
    await quiet(sess, clock, -1.0, 0.0)
    await speak(sess, clock, 0.0, 1.0)
    await quiet(sess, clock, 1.0, 1.5)
    clock.t = 1.4
    await sess._on_message(heard("Which campaign is best?"))
    await sess._on_message(tool_call("list_campaigns", {}))
    await drain(sess)
    await quiet(sess, clock, 1.5, 2.5)
    await sess._on_message(msg(input_transcription=types.Transcription(text="Which campaign is best?", finished=True)))
    await sess._on_message(msg(turn_complete=True))
    assert user_finals(sent) == ["Which campaign is best?"]


async def test_saying_the_same_words_again_is_new_speech_and_is_shown(mk):
    """A real repeat: the mic hears it, so it is never dropped."""
    sess, gate, clock, sent = mk()
    await quiet(sess, clock, -1.0, 0.0)
    await speak(sess, clock, 0.0, 0.6)
    await quiet(sess, clock, 0.6, 1.2)
    clock.t = 1.0
    await sess._on_message(heard("Yes."))
    await sess._on_message(msg(turn_complete=True))
    await speak(sess, clock, 2.0, 2.6)
    await quiet(sess, clock, 2.6, 3.2)
    clock.t = 3.0
    await sess._on_message(heard("Yes."))
    await sess._on_message(msg(turn_complete=True))
    assert user_finals(sent) == ["Yes.", "Yes."]


async def test_words_that_only_start_like_the_last_sentence_are_kept(mk):
    """No new speech measured (too quiet), and the words go on differently: nothing is lost."""
    sess, gate, clock, sent = mk()
    await quiet(sess, clock, -1.0, 0.0)
    await speak(sess, clock, 0.0, 1.0)
    await quiet(sess, clock, 1.0, 1.5)
    clock.t = 1.2
    await sess._on_message(heard("Pause the women ad set."))
    await sess._on_message(msg(turn_complete=True))
    await quiet(sess, clock, 1.5, 2.5)
    clock.t = 2.5
    await sess._on_message(heard("Pause the"))
    await sess._on_message(heard(" men ad set too."))
    await sess._on_message(msg(turn_complete=True))
    assert user_finals(sent) == ["Pause the women ad set.", "Pause the men ad set too."]


async def test_resend_window_expires(mk):
    sess, gate, clock, sent = mk()
    await quiet(sess, clock, -1.0, 0.0)
    await speak(sess, clock, 0.0, 0.6)
    await quiet(sess, clock, 0.6, 1.2)
    clock.t = 1.0
    await sess._on_message(heard("Hello."))
    await sess._on_message(msg(turn_complete=True))
    clock.t = 1.0 + sess.RESEND_WINDOW_S + 1
    await sess._on_message(heard("Hello."))
    await sess._on_message(msg(turn_complete=True))
    assert user_finals(sent) == ["Hello.", "Hello."]


@pytest.mark.parametrize("kind", ["drilldown", "breakdown", "brief", "plan"])
async def test_new_screens_reach_the_browser_as_their_own_message(mk, kind):
    sess, _, _, sent = mk()
    payload = {"title": "x", "rows": []}
    await getattr(sess, f"on_{kind}")(payload)
    assert sent[-1] == {"type": kind, kind: payload}


async def test_a_buyer_who_switches_language_before_answering_gets_the_question_in_the_new_one(mk):
    """QA rerun (12 Dec, Q11): the question is built when proposed; a typed turn in another language carries it again,
    built now in that language, so a re-ask matches the buyer. Same language: nothing added."""
    from adpilot.language import detect_language
    from adpilot.tools import confirm_line

    sess, gate, clock, _ = mk()
    sess.tools.buyer_language = "en"

    def note(text):
        sess.tools.buyer_language = detect_language(text) or sess.tools.buyer_language
        return sess.tools.buyer_language

    sess.tools.note_buyer_text = note
    p = await gate.propose([ItemSpec("meta", "1", "PAUSE")], "r")
    clock.t = 1.0
    await sess._on_message(reply_audio())  # AdPilot asks, in English
    clock.t = 4.0
    await sess.on_client_json({"type": "text", "text": "which ones exactly?"})
    clock.t = 6.0
    await sess.on_client_json({"type": "text", "text": "ye kitna kharch kar raha hai?"})
    texts = [kw["turns"].parts[0].text for kind, kw in sess.live.sent if kind == "client_content"]
    assert "if you ask again" not in texts[0]
    hinglish = confirm_line(p, "hinglish", sess.s)
    assert f'if you ask again, say exactly: "{hinglish}"' in texts[1] and "buyer language: Hinglish" in texts[1]
    assert p.state == "PENDING"
