"""One browser voice session ↔ one Gemini Live API session.

Browser → server: binary frames = 16 kHz 16-bit mono PCM; JSON frames = {"type": "text" | "approve" | "mic" | "ping"}.
Server → browser: binary frames = 24 kHz 16-bit mono PCM; JSON frames = transcripts, tool activity, findings,
proposals, metrics, status, errors (see `send` calls).

We talk to the Live API directly (google-genai) and run the tools ourselves, so that:
  * the spoken-approval gate (gate.py) is enforced in server code and sees every user transcript,
  * tools run in background tasks, so transcripts keep flowing while a tool waits (a late "yes" must arrive),
  * we can timestamp every stage for the latency report and price every turn for the cost report,
  * GoAway / dropped connections are resumed with a session-resumption handle.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
import uuid
from array import array
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Protocol

from google import genai
from google.genai import types

from ..config import IST, Settings
from ..language import LANG_NAMES
from ..metrics import Cycle, usage_from_metadata
from ..tools import confirm_line
from .prompt import SYSTEM_PROMPT, TRANSCRIPTION_VOCABULARY

log = logging.getLogger(__name__)

SendJson = Callable[[dict], Awaitable[None]]
SendBytes = Callable[[bytes], Awaitable[None]]

MAX_RECONNECTS = 5          # consecutive failed (re)connects before giving up
MAX_EMPTY_RECEIVES = 3      # receive() returning nothing this many times in a row = connection is gone
MAX_BUFFERED_AUDIO = 16000 * 2 * 3  # keep at most 3 s of mic audio while reconnecting
WRITE_TOOLS = {"execute_approved_action"}


class Tools(Protocol):
    def declarations(self) -> list[types.FunctionDeclaration]: ...
    async def dispatch(self, name: str, args: dict) -> dict: ...


def make_client(s: Settings) -> genai.Client:
    if s.use_vertex:
        return genai.Client(vertexai=True, project=s.gcp_project, location=s.gcp_location)
    if not s.gemini_api_key:
        raise RuntimeError("Set GEMINI_API_KEY (local) or GOOGLE_GENAI_USE_VERTEXAI=TRUE with a project (cloud).")
    return genai.Client(api_key=s.gemini_api_key, http_options=types.HttpOptions(api_version="v1beta"))


TOOL_NUDGE_S = 5.0
# The mic hears AdPilot's own audio back later than the server's estimate of playback end (player start lead, output
# and input latency, 100 ms chunks, network): voiced frames up to this long after it may still be echo.
ECHO_MARGIN_S = 0.6


class SpeechTimer:
    """Energy-based timing of the user's speech on the incoming 16 kHz PCM16 audio.

    Used only for TIMING (when an utterance started, when the user stopped talking), never to decide what was
    said. The threshold adapts to the room: a frame is voiced when its RMS is well above the recent noise floor.
    """

    GAP_S = 0.7          # silence that separates two utterances
    MIN_RMS = 500.0      # absolute floor (about -36 dBFS)

    def __init__(self) -> None:
        self.utterance_start: float | None = None  # first voiced frame since the last finalised utterance
        self.last_voiced: float | None = None
        self._recent: list[float] = []  # recent frame RMS values (about 3 s)

    def feed(self, chunk: bytes, now: float) -> None:
        a = array("h")
        a.frombytes(chunk[: len(chunk) - len(chunk) % 2])
        if not a:
            return
        step = max(1, len(a) // 400)  # sample at most ~400 points per chunk: cheap
        pts = a[::step]
        rms = math.sqrt(sum(x * x for x in pts) / len(pts))
        self._recent.append(rms)
        del self._recent[:-60]
        floor = sorted(self._recent)[len(self._recent) // 5]  # 20th percentile ≈ background noise
        if rms > max(self.MIN_RMS, floor * 2.5):
            # a new speech segment starts after a pause; an utterance is timed from its latest segment
            if self.last_voiced is None or now - self.last_voiced > self.GAP_S or self.utterance_start is None:
                self.utterance_start = now
            self.last_voiced = now

    def reset_utterance(self) -> None:
        self.utterance_start = None


class VoiceSession:
    def __init__(self, settings: Settings, tools: Tools, gate: Any, send_json: SendJson, send_bytes: SendBytes, *,
                 client: genai.Client | None = None, clock: Callable[[], float] = time.monotonic):
        self.s = settings
        self.tools = tools
        self.gate = gate
        self._switched_language = False  # the latest buyer message changed the language (see _typed_note)
        if hasattr(gate, "require_question_for_text"):
            gate.require_question_for_text = True  # typed "yes" also waits for AdPilot to start asking
            gate.flush_pending_reply = self._flush_reply  # a late "yes" still in the transcript buffer
            gate.settle_reply = self._settle_reply  # the rest of a spoken "yes, but..." before a change runs
        self.send_json = send_json
        self.send_bytes = send_bytes
        self.client = client or make_client(settings)
        self.clock = clock
        self.id = "s_" + uuid.uuid4().hex[:8]
        self.live: Any = None
        self.closed = False
        self.resume_handle: str | None = None
        self.pending_audio = bytearray()
        self._user_buf: list[str] = []
        # The last spoken utterance shown as final, and any part of a re-send of it seen so far (see _is_resend).
        self._last_user_final: tuple[str, float] | None = None
        self._resend_buf = ""
        self._user_started: float | None = None
        self._agent_buf: list[str] = []
        self._agent_said = ""  # AdPilot's last finished sentence(s): its echo must not set the buyer's language
        # When the browser finishes playing the agent audio sent so far. Mirrors web/player.js: each chunk is queued
        # after the previous one, or plays at once after a gap. 24 kHz PCM16 = 48,000 bytes per second.
        self._play_end = 0.0
        self._last_input_chunk = 0.0  # time.monotonic() of the latest user transcript fragment
        self._tool_tasks: set[asyncio.Task] = set()
        self.vad = SpeechTimer()
        self._last_model_event = 0  # counts model output messages (for the tool-result watchdog)
        self.cycle: Cycle | None = None
        self.reports: list[dict] = []
        self.connected = asyncio.Event()

    # ------------------------------------------------------------------ config
    def live_config(self) -> types.LiveConnectConfig:
        speech = types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.s.live_voice)))
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=SYSTEM_PROMPT,
            tools=[types.Tool(function_declarations=self.tools.declarations())],
            speech_config=speech,
            input_audio_transcription=types.AudioTranscriptionConfig(custom_vocabulary=TRANSCRIPTION_VOCABULARY),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            session_resumption=types.SessionResumptionConfig(handle=self.resume_handle),
            context_window_compression=types.ContextWindowCompressionConfig(
                trigger_tokens=100_000, sliding_window=types.SlidingWindow(target_tokens=60_000)),
            # End-of-speech: how long a pause ends the user's turn. Shorter = faster answers; too short cuts people
            # off mid-sentence. Tuned on the voice matrix (LIVE_SILENCE_MS; 0 = the model's default).
            realtime_input_config=types.RealtimeInputConfig(automatic_activity_detection=types.AutomaticActivityDetection(
                end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                silence_duration_ms=self.s.live_silence_ms)) if self.s.live_silence_ms else None,
            thinking_config=types.ThinkingConfig(thinking_level=self.s.live_thinking_level)
            if self.s.live_thinking_level else None,
        )

    # ------------------------------------------------------------------ main loop
    async def run(self) -> None:
        """Connect, receive until closed, and reconnect (with resumption) on GoAway or drops."""
        failures = 0
        while not self.closed and failures < MAX_RECONNECTS:
            try:
                async with self.client.aio.live.connect(model=self.s.live_model, config=self.live_config()) as live:
                    self.live = live
                    self._agent_buf = []  # a turn cut off by the drop is over: no stale echo or partial sentence
                    self.gate.note_agent_partial("")
                    self.connected.set()
                    await self.send_json({"type": "status", "state": "connected", "model": self.s.live_model,
                                          "resumed": self.resume_handle is not None})
                    await self._flush_pending_audio()
                    reason = await self._receive(live)
                    log.info("live connection ended: %s", reason)
                    # A connection that closes without ever delivering a message counts as a failure, so a server
                    # that accepts and drops at once cannot keep us "reconnecting" forever.
                    failures = 0 if getattr(self, "_got_message", False) else failures + 1
                    self._got_message = False
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network drop, 1011, auth, quota…
                self.live = None  # at once: nothing may write to the dead socket during the backoff below
                self.connected.clear()
                failures = 0 if getattr(self, "_got_message", False) else failures + 1
                self._got_message = False
                if failures >= 2:
                    self.resume_handle = None  # a stale handle can make every resume fail at once; start fresh
                log.warning("live connection error (%d/%d): %s", failures, MAX_RECONNECTS, e)
                await self.send_json({"type": "status", "state": "reconnecting", "error": _safe_err(e)})
                await asyncio.sleep(min(0.5 * 2 ** failures, 8))
            finally:
                self.live = None
                self.connected.clear()
        if not self.closed:
            await self.send_json({"type": "error", "fatal": True,
                                  "message": "Lost the connection to Gemini. Please reload to start again."})

    async def _receive(self, live: Any) -> str:
        empty = 0
        while not self.closed:
            got = 0
            async for msg in live.receive():
                got += 1
                if await self._on_message(msg):
                    return "go_away"
            empty = empty + 1 if got == 0 else 0
            if empty >= MAX_EMPTY_RECEIVES:
                return "closed"
        return "client_closed"

    async def _on_message(self, msg: types.LiveServerMessage) -> bool:
        """Handle one server message. Returns True when the server asked us to reconnect (GoAway)."""
        if msg.server_content or msg.tool_call:
            self._last_model_event += 1
        self._got_message = True
        if msg.session_resumption_update and msg.session_resumption_update.resumable and msg.session_resumption_update.new_handle:
            self.resume_handle = msg.session_resumption_update.new_handle
        if msg.usage_metadata and self.cycle:
            self.cycle.usage.add(usage_from_metadata(msg.usage_metadata))
            if self.cycle.outcome != "open":
                self._late_usage = True  # the spoken confirmation after the action: re-send the final report
        sc = msg.server_content
        if sc:
            if (sc.input_transcription and sc.input_transcription.text and not self._user_buf
                    and self._is_resend(sc.input_transcription.text)):
                if sc.input_transcription.finished:  # the re-send ended (perhaps shorter): nothing is held back
                    self._last_user_final, self._resend_buf = None, ""
            elif sc.input_transcription and sc.input_transcription.text:
                if self._user_started is None:
                    self._user_started = self.clock()
                self._last_input_chunk = self.clock()
                self._user_buf.append(sc.input_transcription.text)
                await self.send_json({"type": "transcript", "role": "user", "text": "".join(self._user_buf), "final": False})
                if sc.input_transcription.finished:
                    await self._finalize_user()
            if sc.model_turn and sc.model_turn.parts:
                for part in sc.model_turn.parts:
                    if part.inline_data and part.inline_data.data and not part.thought:
                        await self._finalize_user()
                        now = self.clock()
                        self._play_end = max(self._play_end, now) + len(part.inline_data.data) / 48_000
                        # The buyer may already be answering (speech heard after the question, transcript not here
                        # yet): AdPilot's reply to that answer must not count as more of the question.
                        p = self.gate.current()
                        q_until = getattr(p, "question_until", None) if p is not None else None
                        answering = (self.vad.utterance_start is not None and q_until is not None
                                     and self.vad.utterance_start >= q_until - 0.3)
                        self.gate.note_agent_audio(plays_until=None if answering else self._play_end)
                        if self.cycle:
                            self.cycle.mark("first_answer_audio")
                        await self.send_bytes(part.inline_data.data)
            if sc.output_transcription and sc.output_transcription.text:
                await self._finalize_user()
                self._agent_buf.append(sc.output_transcription.text)
                self.gate.note_agent_partial("".join(self._agent_buf))
                await self.send_json({"type": "transcript", "role": "agent", "text": "".join(self._agent_buf), "final": False})
            if sc.interrupted:
                self._play_end = self.clock()  # the browser drops its queued audio on "interrupted"
                self.gate.note_agent_interrupted()
                await self._finalize_agent(interrupted=True)
                await self.send_json({"type": "interrupted"})
            if sc.turn_complete:
                await self._finalize_user()
                await self._finalize_agent()
                if getattr(self, "_late_usage", False) and self.cycle and self.cycle.outcome != "open":
                    self._late_usage = False
                    report = self.cycle.report(self.s.usd_inr)
                    if self.reports and self.reports[-1].get("cycle_id") == report.get("cycle_id"):
                        self.reports[-1] = report
                    await self.send_json({"type": "metrics", "report": report})
                await self.send_json({"type": "turn_complete"})
        if msg.tool_call and msg.tool_call.function_calls:
            await self._finalize_user()  # the user's reply must reach the gate before any tool runs
            t = asyncio.create_task(self._run_tools(msg.tool_call.function_calls))
            self._tool_tasks.add(t)
            t.add_done_callback(self._tool_tasks.discard)
        if msg.tool_call_cancellation and msg.tool_call_cancellation.ids:
            await self.send_json({"type": "tool_cancelled", "ids": list(msg.tool_call_cancellation.ids)})
        return msg.go_away is not None

    # ------------------------------------------------------------------ transcripts
    RESEND_WINDOW_S = 15.0

    def _is_resend(self, chunk: str) -> bool:
        """True while the transcription is repeating, word for word, the utterance just finalised although the mic
        heard no new speech since. Seen live (5 Dec): the buyer's sentence was finalised early because the model
        called a tool, then the same sentence arrived again after the tool, and showed (and was judged) twice."""
        def norm(x: str) -> str:
            return " ".join(x.lower().split())
        last = self._last_user_final
        if last is None or self.vad.utterance_start is not None or self.clock() - last[1] > self.RESEND_WINDOW_S:
            # New speech (the mic heard it before its words arrive): a part re-send held back so far is dropped.
            self._last_user_final, self._resend_buf = None, ""
            return False
        cand = norm(self._resend_buf + chunk)
        if cand and norm(last[0]).startswith(cand):
            self._resend_buf += chunk
            if cand == norm(last[0]):
                self._last_user_final, self._resend_buf = None, ""
            return True
        if self._resend_buf:
            self._user_buf.insert(0, self._resend_buf)
            self._resend_buf = ""
        return False

    async def _finalize_user(self, source: str = "voice") -> None:
        if not self._user_buf:
            return
        text = "".join(self._user_buf).strip()
        # When the user STARTED speaking: the first voiced mic frame of this utterance, measured on the audio (the
        # transcript can arrive after the model already acted on the words). Falls back to transcript arrival.
        # verified: the mic heard NEW speech for this text. Without it the text is either the late tail of something
        # said earlier (e.g. "...yes do it" at the end of the request) or too quiet to measure: it may still say no,
        # but it can never approve (the gate refuses an unverified yes, and AdPilot asks again).
        verified = source == "voice" and self.vad.utterance_start is not None
        started = self.vad.utterance_start if verified else self._user_started
        if source == "voice" and self._user_started is not None and started is not None:
            started = min(started, self._user_started)
        self.vad.reset_utterance()
        self._user_buf, self._user_started = [], None
        if not text:
            return
        self._last_user_final = (text, self.clock()) if source == "voice" else None
        self._resend_buf = ""
        await self.send_json({"type": "transcript", "role": "user", "text": text, "final": True})
        await self._on_user_utterance(text, source=source, started_at=started, verified_start=verified or source != "voice")

    async def _settle_reply(self) -> bool:
        """Before a voice-approved change runs: wait until the buyer's transcript has stopped arriving (0.5 s quiet)
        and judge what is buffered, so "yes, but not the Women one" is never cut after "yes". Voiced mic frames
        while AdPilot's own audio plays may be its echo, so then wait for playback to end (at most 6 s) rather
        than refuse. Returns False, and the gate refuses, if the buyer is still talking at the end."""
        start = self.clock()
        for i in range(61):
            now = self.clock()
            lv = self.vad.last_voiced
            # quiet: no new transcript fragment for 0.5 s AND the buyer stopped speaking 1 s ago (transcription lag)
            if now - self._last_input_chunk >= 0.5 and (lv is None or now - lv >= 1.0):
                break
            echo_possible = lv is not None and lv <= self._play_end + ECHO_MARGIN_S
            limit = min(6.0, max(2.5, self._play_end + 1.2 - start)) if echo_possible else 2.5
            if i >= round(limit * 10):
                if lv is not None and self.clock() - lv < SpeechTimer.GAP_S:
                    if self._user_buf:
                        await self._finalize_user()  # judge what was heard: a "but not" withdraws the yes ...
                    return False                      # ... but never run while the buyer is still talking
                break
            await asyncio.sleep(0.1)
        else:  # the 6 s cap: same rule, never run while the buyer is still talking
            lv = self.vad.last_voiced
            if lv is not None and self.clock() - lv < SpeechTimer.GAP_S:
                if self._user_buf:
                    await self._finalize_user()
                return False
        await self._finalize_user()
        return True

    async def _flush_reply(self) -> None:
        """Used once by the gate at the end of its short wait. Never judges a reply the user is still saying:
        "haan kar do… lekin Delhi wala mat karo" must not be cut after "kar do". Voiced frames during AdPilot's
        own playback may be echo: wait (at most 4 s) for playback to end before deciding."""
        for _ in range(40):
            lv = self.vad.last_voiced
            now = self.clock()
            if lv is None or now - lv >= SpeechTimer.GAP_S:
                break
            if lv > self._play_end + ECHO_MARGIN_S:
                return  # the buyer is really still talking
            await asyncio.sleep(0.1)
        else:
            return
        await self._finalize_user()

    def _note_language(self, text: str, source: str) -> None:
        """Tell the tools the language of this buyer message, so confirmation questions are built in it. A spoken
        utterance that mostly repeats AdPilot's own words is its echo through the speakers, not the buyer."""
        note = getattr(self.tools, "note_buyer_text", None)
        self._switched_language = False
        if note is None:
            return
        if source == "voice":
            words = text.lower().split()
            said = set(f"{self._agent_said} {''.join(self._agent_buf)}".lower().split())
            if len(words) >= 3 and sum(w in said for w in words) / len(words) >= 0.7:
                return
        before = getattr(self.tools, "buyer_language", None)
        note(text)
        self._switched_language = before is not None and getattr(self.tools, "buyer_language", before) != before

    def _language_name(self) -> str:
        return LANG_NAMES.get(getattr(self.tools, "buyer_language", "en"), "English")

    def _typed_note(self) -> str:
        """Appended to a typed message: the buyer's language and whether a proposal waits for a yes or no (QA live
        run, 12 Dec: replies drifted to the wrong language, and yes/no was asked with nothing waiting)."""
        p = self.gate.current()
        pending = p is not None and p.state == "PENDING"
        waiting = "a proposal is waiting for yes or no" if pending else "no proposal is waiting"
        if pending and self._switched_language:
            # The question was asked in the old language (QA rerun, 12 Dec, Q11): give it in the new one, built now
            # from the proposal, so a re-ask matches the buyer. Text only: nothing is added to a spoken turn.
            ask = confirm_line(p, getattr(self.tools, "buyer_language", "en"), self.s)
            waiting += f'; if you ask again, say exactly: "{ask}"'
        return f"\n[buyer language: {self._language_name()}; {waiting}]"

    async def _on_user_utterance(self, text: str, *, source: str, started_at: float | None,
                                 verified_start: bool = True) -> None:
        self._note_language(text, source)
        now = self.clock()
        if source == "voice" and self.vad.last_voiced is not None and now - self.vad.last_voiced < 15:
            now = self.vad.last_voiced  # the user stopped speaking here, before the transcript was final
        verdict = await self.gate.record_user_utterance(text, source=source, started_at=started_at,
                                                        verified_start=verified_start)
        if verdict is not None:
            if verdict.verdict == "AFFIRM" and self.cycle:
                self.cycle.mark("approval_heard", at=now, overwrite=True)
            await self.send_json({"type": "approval", "verdict": verdict.verdict, "reason": verdict.reason})
            if verdict.verdict == "DENY":
                await self._close_cycle("denied")
            return
        p = self.gate.current()
        waiting = p is not None and p.state in ("PENDING", "APPROVED", "EXECUTING")
        if self.cycle is not None and self.cycle.outcome == "open" and not waiting and \
                self.cycle.marks.get("proposal_created") is not None:
            await self._close_cycle(p.state.lower() if p else "closed")  # expired / superseded / denied earlier
        if self.cycle is not None and self.cycle.outcome == "open" and self.cycle.marks.get("proposal_created") is None \
                and self.cycle.marks.get("diagnosis_done") is None:
            # Nothing happened yet (small talk, a clarifying question): time the cycle from this latest question.
            self.cycle.mark("question_end", at=now, overwrite=True)
            self.cycle.marks.pop("first_answer_audio", None)
        if self.cycle is None or self.cycle.outcome != "open":
            self.cycle = Cycle(id="c_" + uuid.uuid4().hex[:8], model=self.s.live_model,
                               started_wall_ist=datetime.now(IST).isoformat(timespec="seconds"))
            self.cycle.mark("question_end", at=now)

    async def _finalize_agent(self, interrupted: bool = False) -> None:
        if not self._agent_buf:
            return
        text = "".join(self._agent_buf).strip()
        self._agent_buf = []
        self._agent_said = text
        # The browser keeps playing after we have received the whole turn: remember until when, so the speakers'
        # echo of the last words can still be recognised. An interrupted sentence is no echo candidate.
        self.gate.note_agent_speech(text, plays_until=None if interrupted else max(self.clock(), self._play_end))
        self.gate.note_agent_partial("")
        await self.send_json({"type": "transcript", "role": "agent", "text": text, "final": True, "interrupted": interrupted})

    # ------------------------------------------------------------------ tools
    async def _run_tools(self, calls: list[types.FunctionCall]) -> None:
        responses = []
        for fc in calls:
            name, args = fc.name or "", dict(fc.args or {})
            if self.cycle:
                self.cycle.tool_calls += 1
            await self.send_json({"type": "tool", "id": fc.id, "name": name, "status": "start", "args": args})
            if name in WRITE_TOOLS:
                # A write must never be cut off halfway by a barge-in or a dropped socket.
                result = await asyncio.shield(self.tools.dispatch(name, args))
            else:
                result = await self.tools.dispatch(name, args)
            await self.send_json({"type": "tool", "id": fc.id, "name": name, "status": "end", "ok": bool(result.get("ok"))})
            responses.append(types.FunctionResponse(id=fc.id, name=name, response=result))
        for _ in range(20):  # wait (bounded) for a live connection to hand the result back to the model
            if self.live is not None:
                break
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.connected.wait(), timeout=0.5)
        if self.live is None:
            log.error("tool results dropped: no live connection")
            return
        try:
            sent_at = self._last_model_event
            await self.live.send_tool_response(function_responses=responses)
        except Exception as e:
            log.error("send_tool_response failed: %s", e)
            return
        # Watchdog: the Live model occasionally takes a tool result and then says nothing. If no model output follows
        # within TOOL_NUDGE_S, ask it (once) to answer the user from the result.
        for _ in range(int(TOOL_NUDGE_S / 0.25)):
            await asyncio.sleep(0.25)
            if self._last_model_event != sent_at or self.closed:
                return
        if self.live is not None and self._last_model_event == sent_at and not self.closed:
            log.warning("model silent %.0f s after tool results: nudging", TOOL_NUDGE_S)
            with contextlib.suppress(Exception):
                await self.live.send_client_content(
                    turns=types.Content(role="user", parts=[types.Part(text=(
                        f"(The tool results above are ready. Answer me now from them, in {self._language_name()}, "
                        "following your rules.)"))]),
                    turn_complete=True)

    # hooks the tools call
    async def on_proposal(self, proposal: dict) -> None:
        # the proposal itself reaches the browser through the gate's on_change callback
        if self.cycle:
            self.cycle.mark("proposal_created")
        await self.send_metrics_snapshot()

    async def on_findings(self, findings: dict) -> None:
        if self.cycle:
            self.cycle.mark("diagnosis_done")
        await self.send_json({"type": "findings", "findings": findings_for_ui(findings)})
        await self.send_metrics_snapshot()

    async def on_performance(self, perf: dict) -> None:
        await self.send_json({"type": "performance", "performance": perf})

    async def on_drilldown(self, table: dict) -> None:
        await self.send_json({"type": "drilldown", "drilldown": table})

    async def on_breakdown(self, table: dict) -> None:
        await self.send_json({"type": "breakdown", "breakdown": table})

    async def on_brief(self, brief: dict) -> None:
        await self.send_json({"type": "brief", "brief": brief})

    async def on_plan(self, plan: dict) -> None:
        await self.send_json({"type": "plan", "plan": plan})

    async def on_executed(self, proposal: dict, acked_at: float | None, verified_at: float | None) -> None:
        if self.cycle:
            if acked_at:
                self.cycle.mark("platform_ack", at=acked_at, overwrite=True)
            if verified_at:
                self.cycle.mark("verified", at=verified_at, overwrite=True)
            self.cycle.platform_calls += sum(1 for _ in proposal.get("items", [])) * 3
            self.cycle.outcome = proposal.get("state", "done").lower()
            report = self.cycle.report(self.s.usd_inr)
            self.reports.append(report)
            await self.send_json({"type": "metrics", "report": report})

    async def _close_cycle(self, outcome: str) -> None:
        """End the current cycle without an action (denied, expired...) so the next question starts a fresh one."""
        if self.cycle and self.cycle.outcome == "open":
            self.cycle.outcome = outcome
            report = self.cycle.report(self.s.usd_inr)
            self.reports.append(report)
            await self.send_json({"type": "metrics", "report": report})

    async def send_metrics_snapshot(self) -> None:
        if self.cycle:
            await self.send_json({"type": "metrics", "report": self.cycle.report(self.s.usd_inr), "partial": True})

    # ------------------------------------------------------------------ client input
    async def on_client_audio(self, chunk: bytes) -> None:
        if not chunk or len(chunk) % 2:
            return  # PCM16 frames are whole samples; drop malformed frames
        now = self.clock()
        p = self.gate.current()
        q_until = getattr(p, "question_until", None) if p is not None else None
        us = self.vad.utterance_start
        if us is not None and q_until is not None and us < q_until - 0.3 and now > q_until + 0.5:
            # Whatever the mic heard while the QUESTION played (often its echo) is over: the next speech is new.
            self.vad.reset_utterance()
        self.vad.feed(chunk, now)
        if self.live is None:
            self.pending_audio += chunk
            del self.pending_audio[:-MAX_BUFFERED_AUDIO]
            return
        try:
            await self.live.send_realtime_input(audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000"))
        except Exception as e:
            log.debug("audio send failed (reconnecting?): %s", e)

    async def _flush_pending_audio(self) -> None:
        if self.pending_audio and self.live is not None:
            data, self.pending_audio = bytes(self.pending_audio), bytearray()
            await self.live.send_realtime_input(audio=types.Blob(data=data, mime_type="audio/pcm;rate=16000"))

    async def on_client_json(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "text":
            text = str(msg.get("text", "")).strip()[:2000]
            if not text:
                return
            await self.send_json({"type": "transcript", "role": "user", "text": text, "final": True, "typed": True})
            await self._on_user_utterance(text, source="text", started_at=self.clock())
            p = self.gate.current()
            if p is not None and p.state == "APPROVED" and p.approval_source == "text" and p.approval_text == text:
                # An explicit typed yes: the server carries it out at once (no model round trip can lose it).
                self._spawn(self._run_approved(p.id, f'typed "{text}"'))
                return
            await self._send_text_turn(text + self._typed_note())
        elif kind == "approve":
            from ..gate import GateError
            try:
                await self.gate.click(str(msg.get("proposal_id", "")), msg.get("approve") is True)
            except GateError as e:
                await self.send_json({"type": "error", "message": str(e)})
                return
            pid = str(msg.get("proposal_id", ""))
            if msg.get("approve") is True:
                p = self.gate.current()
                if p is None or p.id != pid or p.state != "APPROVED":  # e.g. clicked after it expired
                    await self._send_text_turn(f"(I clicked Approve on proposal {pid}, but it was no longer waiting "
                                               f"(state {p.state if p else 'none'}), so nothing was changed. Tell me that, and ask whether I want "
                                               f"it proposed again; do not create a new proposal unless I say so.)")
                    return
                if self.cycle:
                    self.cycle.mark("approval_heard", overwrite=True)
                self._spawn(self._run_approved(pid, "clicked Approve on screen"))
            else:
                p = self.gate.proposals.get(pid) if hasattr(self.gate, "proposals") else None
                if p is not None and p.state == "DENIED":
                    await self._close_cycle("denied")
                    await self._send_text_turn(f"(I rejected proposal {pid} with the button on screen. Nothing was changed.)")
                else:  # too late: it was already running or done
                    await self._send_text_turn(f"(I clicked Reject on proposal {pid}, but it was already "
                                               f"{(p.state if p else 'closed').lower()}; tell me what actually happened.)")
        elif kind == "mic" and msg.get("state") == "off" and self.live is not None:
            with contextlib.suppress(Exception):
                await self.live.send_realtime_input(audio_stream_end=True)

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tool_tasks.add(t)
        t.add_done_callback(self._tool_tasks.discard)

    async def _run_approved(self, proposal_id: str, how: str) -> None:
        """Carry out a proposal the buyer approved explicitly (button or typed yes), then let the model tell them.
        The gate re-checks the approval itself, as for any execute."""
        r = await self.tools.dispatch("execute_approved_action", {"proposal_id": proposal_id})
        if not r.get("ok") and "already carried out" in str(r.get("error", "")):
            return  # AdPilot's own execute (or a double click) ran it a moment ago and reports it itself
        items = r.get("items") or []
        changed = [i for i in items if i.get("result") in ("done", "skipped_already")]
        if items and changed:
            outcome = (f"{len(changed)} of {len(items)} are now in place. Items: "
                       f"{json.dumps(items, ensure_ascii=False)[:700]}")
        elif items:
            outcome = f"nothing was changed. Items: {json.dumps(items, ensure_ascii=False)[:700]}"
        else:
            outcome = f"nothing was changed: {r.get('error') or r.get('state')}"
        note = (f"(The buyer {how} for proposal {proposal_id}. The server already ran it: {outcome}. Do not call "
                "execute_approved_action for it again. Tell the buyer the result in one short sentence, in "
                f"{self._language_name()}, including any item that was skipped or failed and why.)")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.connected.wait(), timeout=10)  # a reconnect may be under way
        if self.live is None:
            return  # the card on screen already shows the result; never tell the buyer to "try again" for it
        await self._send_text_turn(note)

    async def _send_text_turn(self, text: str) -> None:
        if self.live is None:
            await self.send_json({"type": "error", "message": "Still connecting to Gemini, please try again in a moment."})
            return
        try:
            await self.live.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]),
                                                turn_complete=True)
        except Exception as e:
            log.warning("text turn not sent: %s", e)
            await self.send_json({"type": "error", "message": "The connection to Gemini dropped. Reconnecting, please try again."})

    async def watch_expiry(self) -> None:
        """Tell the browser when a waiting proposal expires (the gate only notices when asked)."""
        seen: str | None = None
        while not self.closed:
            await asyncio.sleep(1.0)
            p = self.gate.current()
            if p is not None and p.state == "EXPIRED" and seen != p.id:
                seen = p.id
                await self.send_json({"type": "proposal", "proposal": p.public()})

    async def close(self) -> None:
        self.closed = True
        # let an in-flight write finish (it is shielded) so the audit log and platform agree
        pending = [t for t in self._tool_tasks if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=20)


def findings_for_ui(d: dict) -> dict:
    """Map analytics.diagnose_roas_change output to the shape the findings card renders."""
    sc = d.get("shared_creative") or {}
    return {
        "campaign_name": d.get("campaign_name"), "platform": d.get("platform"), "target_day": d.get("target_day"),
        "roas_target": d.get("roas"), "roas_baseline": d.get("baseline_roas"), "change_pct": d.get("roas_change_pct"),
        "baseline_days": 7, "pattern": d.get("pattern"), "summary": d.get("message"),
        "shared_creative": sc.get("creative_id") if isinstance(sc, dict) else sc,
        "creative_switched_on": sc.get("switched_on") if isinstance(sc, dict) else None,
        "cause_impact": d.get("cause_impact"),
        "ad_sets": [{"name": a.get("name"), "platform": a.get("platform"), "spend": a.get("spend"), "roas": a.get("roas"),
                     "baseline_roas": a.get("baseline_roas"), "shortfall": a.get("revenue_shortfall"),
                     "is_cause": a.get("is_cause"), "creative": a.get("creative_id"), "status": a.get("status")}
                    for a in d.get("ad_sets", [])],
    }


def _safe_err(e: Exception) -> str:
    """Short error text for the UI. API keys and tokens can appear in websocket URLs, so redact them."""
    import re

    s = f"{type(e).__name__}: {e}"
    s = re.sub(r"(?i)(key|token|access_token)=[^&\s'\"]+", r"\1=***", s)
    s = re.sub(r"AIza[0-9A-Za-z_\-]{20,}|AQ\.[0-9A-Za-z_\-]{20,}", "***", s)
    return s[:200]
