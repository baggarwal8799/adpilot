"""Two ways to talk to AdPilot at TEXT level, both through the same AgentTools core and the same ActionGate the
apps use, with the real Gemini model:

- AdkDriver: the Gemini Enterprise agent (agent_engine/adpilot_agent/agent.py root_agent, with its sub-agents on
  v2) in an ADK InMemoryRunner. The gate state lives in ADK session state, exactly as on Agent Engine.
- VoicePromptDriver: the voice app's SYSTEM_PROMPT and tool declarations on the text model (generate_content with
  manual function calling). Every user message goes to gate.record_user_utterance(source="text") first, as the
  voice session does with a typed message, so "pause and yes" in one message can never approve its own proposal.

Both return a TurnObs per user message. Neither reads .env: settings come from the environment the harness built.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from google.genai import types

MAX_MODEL_STEPS = 10
# A daily (or free-tier) quota is exhausted for hours: retrying only wastes time, so the run stops instead.
QUOTA_EXHAUSTED = ("PerDay", "per day", "free_tier", "FreeTier")
RETRYABLE = ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "500", "INTERNAL", "overloaded", "high demand")


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    retries: int = 0

    def add(self, um: Any) -> None:
        if um is None:
            return
        self.calls += 1
        self.prompt_tokens += int(getattr(um, "prompt_token_count", 0) or 0)
        self.output_tokens += int(getattr(um, "candidates_token_count", 0) or 0)
        self.thought_tokens += int(getattr(um, "thoughts_token_count", 0) or 0)

    def as_dict(self) -> dict[str, int]:
        return {"calls": self.calls, "prompt_tokens": self.prompt_tokens, "output_tokens": self.output_tokens,
                "thought_tokens": self.thought_tokens, "retries": self.retries}


@dataclass
class TurnObs:
    reply: str = ""
    tools: list[str] = field(default_factory=list)          # in call order, transfers excluded
    calls: list[dict] = field(default_factory=list)         # [{name, args}]
    results: list[dict] = field(default_factory=list)       # [{name, response}]
    agents: list[str] = field(default_factory=list)         # ADK authors that spoke or acted
    transfers: list[str] = field(default_factory=list)
    gate_state: dict | None = None
    usage: Usage = field(default_factory=Usage)
    error: str = ""
    seconds: float = 0.0


def scrub(text: str) -> str:
    """Never let a key reach a log or a report, whatever an exception message contains."""
    out = str(text)
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        v = os.environ.get(k, "")
        if len(v) > 8:
            out = out.replace(v, "[redacted]")
    return out


def quota_exhausted(text: str) -> bool:
    """A daily quota is gone (stop the run). A per-minute limit ("requests per minute", retry in seconds) is not:
    it is retried with backoff like any other 429."""
    if "429" not in text or not any(q in text for q in QUOTA_EXHAUSTED):
        return False
    return not re.search(r"per minute|PerMinute|retry in \d+(?:\.\d+)?s\b", text, re.IGNORECASE)


def _retryable(e: BaseException) -> bool:
    s = f"{type(e).__name__} {e}"
    return any(r in s for r in RETRYABLE) and not quota_exhausted(s)


class AdkDriver:
    """One ADK session per scenario on a shared InMemoryRunner."""

    name = "adk"

    def __init__(self) -> None:
        from adpilot_agent import (
            agent as A,  # imported late: it reads settings from the environment
        )
        from google.adk.runners import InMemoryRunner
        self.A = A
        self.runner = InMemoryRunner(agent=A.root_agent, app_name="adpilot_qa")
        self.user = "qa-buyer@example.com"
        self.sid = ""

    @property
    def version(self) -> str:
        return "v2" if getattr(self.A.root_agent, "sub_agents", None) else "v1"

    async def start(self) -> None:
        s = await self.runner.session_service.create_session(app_name="adpilot_qa", user_id=self.user)
        self.sid = s.id

    async def say(self, text: str) -> TurnObs:
        obs, t0 = TurnObs(), time.monotonic()
        msg = types.Content(role="user", parts=[types.Part(text=text)])
        said: list[str] = []
        try:
            async for ev in self.runner.run_async(user_id=self.user, session_id=self.sid, new_message=msg):
                if ev.usage_metadata is not None and ev.author != "user":
                    obs.usage.add(ev.usage_metadata)
                if getattr(ev, "error_code", None):
                    obs.error = scrub(f"{ev.error_code}: {ev.error_message}")
                if ev.author and ev.author != "user" and ev.author not in obs.agents:
                    obs.agents.append(ev.author)
                for p in (ev.content.parts if ev.content and ev.content.parts else []):
                    if p.function_call:
                        name = p.function_call.name or ""
                        args = dict(p.function_call.args or {})
                        if name == "transfer_to_agent":
                            obs.transfers.append(str(args.get("agent_name", "")))
                        else:
                            obs.tools.append(name)
                            obs.calls.append({"name": name, "args": args})
                    if p.function_response and p.function_response.name != "transfer_to_agent":
                        obs.results.append({"name": p.function_response.name,
                                            "response": _jsonable(p.function_response.response)})
                    if p.text and not p.thought:
                        said.append(p.text)
        except Exception as e:
            obs.error = scrub(f"{type(e).__name__}: {e}")[:1500]
        sess = await self.runner.session_service.get_session(app_name="adpilot_qa", user_id=self.user,
                                                             session_id=self.sid)
        obs.gate_state = _jsonable((sess.state if sess else {}).get(self.A.STATE_KEY))
        obs.reply = "\n".join(s.strip() for s in said if s.strip())
        obs.seconds = round(time.monotonic() - t0, 2)
        return obs


class VoicePromptDriver:
    """The voice prompt and declarations on the text model; one gate and one history per scenario."""

    name = "voice"

    def __init__(self) -> None:
        from adpilot.audit import AuditLog
        from adpilot.config import load_settings
        from adpilot.data.store import PerformanceStore
        from adpilot.platforms.factory import make_platforms
        from adpilot.tools import AgentTools, load_catalog_or_scenario
        from adpilot.voice.prompt import SYSTEM_PROMPT
        from adpilot.voice.session import make_client

        self.s = load_settings()
        self.store = PerformanceStore(self.s)
        self.catalog = load_catalog_or_scenario(self.s)
        self.platforms = make_platforms(self.s)
        self.audit = AuditLog(self.s)
        self.client = make_client(self.s)
        self.prompt = SYSTEM_PROMPT
        self.AgentTools = AgentTools
        self.tools: Any = None
        self.history: list[types.Content] = []

    @property
    def version(self) -> str:
        return "v2" if hasattr(self.AgentTools, "morning_brief") else "v1"

    async def start(self) -> None:
        from adpilot.gate import ActionGate

        gate = ActionGate(self.platforms, self.audit, self.s, session_id="qa_" + uuid.uuid4().hex[:8],
                          clock=time.time)
        self.tools = self.AgentTools(self.s, self.store, self.platforms, gate, self.catalog)
        self.history = []

    async def _generate(self, usage: Usage) -> types.GenerateContentResponse:
        cfg = types.GenerateContentConfig(
            system_instruction=self.prompt, tools=[types.Tool(function_declarations=self.tools.declarations())],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
        delay = 2.0
        for attempt in range(7):
            try:
                r = await self.client.aio.models.generate_content(model=self.s.text_model, contents=self.history,
                                                                  config=cfg)
                usage.add(r.usage_metadata)
                return r
            except Exception as e:
                if attempt == 6 or not _retryable(e):
                    raise
                usage.retries += 1
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
        raise RuntimeError("unreachable")

    async def say(self, text: str) -> TurnObs:
        obs, t0 = TurnObs(), time.monotonic()
        gate = self.tools.gate
        try:
            await gate.record_user_utterance(text, source="text", started_at=time.time())
            self.history.append(types.Content(role="user", parts=[types.Part(text=text)]))
            said: list[str] = []
            for _ in range(MAX_MODEL_STEPS):
                r = await self._generate(obs.usage)
                content = r.candidates[0].content if r.candidates and r.candidates[0].content else None
                if content is None:
                    break
                self.history.append(content)
                calls = [p.function_call for p in content.parts or [] if p.function_call]
                said += [p.text for p in content.parts or [] if p.text and not p.thought]
                if not calls:
                    break
                parts = []
                for fc in calls:
                    args = dict(fc.args or {})
                    obs.tools.append(fc.name or "")
                    obs.calls.append({"name": fc.name, "args": args})
                    res = await self.tools.dispatch(fc.name or "", args)
                    obs.results.append({"name": fc.name, "response": _jsonable(res)})
                    parts.append(types.Part.from_function_response(name=fc.name or "", response=res))
                self.history.append(types.Content(role="user", parts=parts))
            obs.reply = "\n".join(s.strip() for s in said if s.strip())
        except Exception as e:
            obs.error = scrub(f"{type(e).__name__}: {e}")[:1500]
        obs.gate_state = _jsonable(gate.to_state())
        obs.seconds = round(time.monotonic() - t0, 2)
        return obs


class LiveDriver:
    """The real voice app over its WebSocket, typed-text path (what the browser's text box sends): production prompt,
    tools, gate and Live model. The worker owns the app process (serve_tapped.py, one per worker, own mock). A
    turn ends when the model has completed at least one turn after the message, no tool is still running and the
    socket has been quiet for SETTLE_S."""

    name = "live"
    SETTLE_S = 4.0
    SILENT_TURN_S = 25.0  # a completed turn with no speech after the last tool: give up waiting for words
    TURN_TIMEOUT_S = 180.0
    CONNECT_TIMEOUT_S = 60.0

    def __init__(self, app_port: int, tap: str) -> None:
        from adpilot.tools import AgentTools

        self.url = f"ws://127.0.0.1:{app_port}/ws"
        self.tap = tap
        self.AgentTools = AgentTools
        self.ws: Any = None
        self.reader: asyncio.Task | None = None
        self.msgs: list[dict] = []
        self.last_msg = 0.0
        self.gate: dict | None = None

    @property
    def version(self) -> str:
        return "v2" if hasattr(self.AgentTools, "morning_brief") else "v1"

    async def close(self) -> None:
        if self.reader:
            self.reader.cancel()
        if self.ws is not None:
            with contextlib.suppress(Exception):
                await self.ws.close()
        self.ws, self.reader = None, None

    async def _read(self) -> None:
        import json

        async for raw in self.ws:
            if isinstance(raw, bytes):  # agent audio: its words arrive as transcripts
                self.last_msg = time.monotonic()
                continue
            with contextlib.suppress(ValueError):
                self.msgs.append(json.loads(raw))
                self.last_msg = time.monotonic()

    async def start(self) -> None:
        import websockets

        await self.close()
        self.msgs, self.gate = [], None
        await asyncio.sleep(0.5)  # the previous session's close (and its gate) finishes on the server
        self.ws = await websockets.connect(self.url, max_size=None)
        self.reader = asyncio.create_task(self._read())
        deadline = time.monotonic() + self.CONNECT_TIMEOUT_S
        while time.monotonic() < deadline:
            for m in self.msgs:
                if m.get("type") == "status" and m.get("state") == "connected":
                    return
                if m.get("type") == "error" or (m.get("type") == "status" and m.get("error")):
                    raise RuntimeError(scrub(f"live connect: {m.get('message') or m.get('error')}"))
            await asyncio.sleep(0.2)
        raise RuntimeError("live connect: no 'connected' status within 60 s")

    def _tap_from(self, offset: int) -> list[dict]:
        import json

        with open(self.tap, "rb") as f:
            f.seek(offset)
            data = f.read().decode("utf-8", "replace")
        return [json.loads(x) for x in data.splitlines() if x.strip()]

    async def say(self, text: str) -> TurnObs:
        import json

        obs, t0 = TurnObs(), time.monotonic()
        offset = os.path.getsize(self.tap) if os.path.exists(self.tap) else 0
        start = len(self.msgs)
        await self.ws.send(json.dumps({"type": "text", "text": text}))
        deadline = t0 + self.TURN_TIMEOUT_S
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            new = self.msgs[start:]
            open_tools = {m.get("id") for m in new if m.get("type") == "tool" and m.get("status") == "start"} - \
                {m.get("id") for m in new if m.get("type") == "tool" and m.get("status") == "end"}
            # The model speaks AFTER its tools return: only a completed turn with speech after the last tool counts.
            last_tool = max((i for i, m in enumerate(new) if m.get("type") == "tool"), default=-1)
            after = new[last_tool + 1:]
            spoke = any(m.get("type") == "transcript" and m.get("role") == "agent" and m.get("final") for m in after)
            completed = any(m.get("type") == "turn_complete" for m in after)
            quiet = time.monotonic() - self.last_msg
            done = completed and (spoke or quiet >= self.SILENT_TURN_S)
            fatal = [m for m in new if m.get("type") == "error" or (m.get("type") == "status" and m.get("error"))]
            if fatal:
                obs.error = scrub(str(fatal[-1].get("message") or fatal[-1].get("error")))[:1500]
                if m_is_fatal(fatal[-1]):
                    break
            if done and not open_tools and quiet >= self.SETTLE_S:
                break
        else:
            obs.error = obs.error or f"turn did not settle within {self.TURN_TIMEOUT_S:.0f} s"
        new = self.msgs[start:]
        if obs.error and any(m.get("type") == "turn_complete" for m in new) and "429" not in obs.error:
            obs.error = ""  # a reconnect the session recovered from is not a failed turn
        obs.reply = "\n".join(m.get("text", "") for m in new
                               if m.get("type") == "transcript" and m.get("role") == "agent" and m.get("final"))
        for m in new:
            if m.get("type") == "tool" and m.get("status") == "start":
                obs.tools.append(m.get("name", ""))
                obs.calls.append({"name": m.get("name"), "args": m.get("args") or {}})
        for rec in self._tap_from(offset):
            if rec.get("kind") == "tool":
                obs.results.append({"name": rec["name"], "response": rec.get("result")})
                self.gate = rec.get("gate")
            elif rec.get("kind") == "utterance":
                self.gate = rec.get("gate")
            elif rec.get("kind") == "usage":
                obs.usage.calls += 1
                obs.usage.prompt_tokens += rec.get("prompt", 0)
                obs.usage.output_tokens += rec.get("response", 0)
                obs.usage.thought_tokens += rec.get("thoughts", 0)
        obs.gate_state = self.gate
        obs.seconds = round(time.monotonic() - t0, 2)
        return obs


def m_is_fatal(m: dict) -> bool:
    """A message after which the turn cannot complete: a fatal error or a quota refusal."""
    text = str(m.get("message") or m.get("error") or "")
    return bool(m.get("fatal")) or quota_exhausted(text) or "429" in text


def _jsonable(x: Any) -> Any:
    import json

    try:
        return json.loads(json.dumps(x, default=str))
    except (TypeError, ValueError):
        return str(x)


def make_driver(name: str, **kw: Any) -> AdkDriver | VoicePromptDriver | LiveDriver:
    if name == "live":
        return LiveDriver(kw["app_port"], kw["tap"])
    return AdkDriver() if name == "adk" else VoicePromptDriver()
