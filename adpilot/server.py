"""FastAPI app: serves the web UI and the voice WebSocket (one VoiceSession and one ActionGate per browser tab).

Run locally:  uv run uvicorn adpilot.server:app --port 8080
Cloud Run:    the Dockerfile runs the same command on $PORT.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .audit import AuditLog
from .config import ROOT, Settings, load_settings
from .data.store import PerformanceStore
from .gate import ActionGate, DemoBaseline
from .platforms.factory import make_platforms
from .tools import AgentTools, load_catalog_or_scenario
from .voice.session import VoiceSession

log = logging.getLogger("adpilot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
WEB = ROOT / "web"
MAX_SESSIONS = 20
# A browser that reconnects (network blip, laptop asleep) with the same tab id carries on the same Gemini
# conversation: the last session's resumption handle is kept this long. Proposals never carry over.
RESUME_TTL_S = 600.0
MAX_RESUME_HANDLES = 200
DEMO_RESTORE_TIMEOUT_S = 30.0
_SID_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
_REPLAY_NAME_RE = re.compile(r"[a-z0-9_]{1,60}")

# Application close codes the page understands (4000-4999 are free for applications). A browser cannot read why a
# handshake was refused, so a missing or wrong passcode is told after accepting the socket: the page then stops
# retrying and says the link needs its passcode. No Live session is ever started for such a socket.
WS_CLOSE_PASSCODE = 4401
WS_CLOSE_POLICY_VIOLATION = 1008  # standard code: a foreign Origin
WS_CLOSE_TRY_AGAIN_LATER = 1013  # standard code: too many open sessions


def _meta_mode(graph_base: str) -> str:
    """Which Meta the app talks to, for the page header: the real sandbox, the local mock, or another host."""
    host = urlparse(graph_base).hostname or ""
    if host == "graph.facebook.com":
        return "sandbox · live API"
    if host in {"127.0.0.1", "localhost"}:
        return "local mock"
    return host


def public_config(s: Settings) -> dict:
    """The settings the page may show (no secrets)."""
    return {
        "type": "config",
        "model": s.live_model,
        "meta_mode": _meta_mode(s.meta_graph_base),
        "data_backend": s.data_backend,
        "audit_backend": s.audit_backend,
        "as_of": s.as_of_date().isoformat(),
        "proposal_ttl_s": s.proposal_ttl_s,
        "demo_reset_on_close": s.demo_reset_on_close,
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Build what every session shares (platform clients, data store, audit log, catalog) once per process."""
    s = load_settings()
    app.state.settings = s
    app.state.platforms = make_platforms(s)
    app.state.store = PerformanceStore(s)
    app.state.warm_task = asyncio.create_task(app.state.store.warm())  # BigQuery table into memory
    app.state.audit = AuditLog(s)
    app.state.demo_baseline = DemoBaseline()  # shared demo: original state of what sessions changed
    app.state.catalog = load_catalog_or_scenario(s)
    app.state.sessions = {}
    app.state.resume_handles = {}  # tab id -> (Gemini resumption handle, saved at, monotonic)
    log.info("AdPilot ready: %s", public_config(s))
    yield
    for p in app.state.platforms.values():
        with contextlib.suppress(Exception):
            await p.aclose()


app = FastAPI(title="AdPilot", lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    """Liveness probe for Cloud Run."""
    return {"ok": True}


@app.get("/api/state")
async def state():
    """Public config only. Each browser sees its own proposals, audit and metrics over its own WebSocket; nothing
    from other people's sessions is ever served here."""
    s: Settings = app.state.settings
    return JSONResponse({"config": public_config(s), "proposal": None, "audit_recent": [], "reports": []})


@app.get("/replay/{name}.json")
async def replay(name: str):
    """Dev/demo only (ADPILOT_REPLAY=1): recorded sessions from scripts/voice_e2e.py, played by web/?replay=<name>."""
    if os.environ.get("ADPILOT_REPLAY") != "1" or not _REPLAY_NAME_RE.fullmatch(name):
        return JSONResponse({"error": "not found"}, status_code=404)
    name = name.removeprefix("msgs_")
    f = ROOT / "var" / "e2e" / f"msgs_{name}.json"
    if not f.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(f, media_type="application/json")


@app.get("/")
async def index():
    """The voice app page (never cached, so a redeploy shows at once)."""
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


def _ws_allowed(ws: WebSocket) -> str | None:
    """Return why this socket is refused, or None. Browsers always send Origin: only this site's own page may
    connect (another website cannot drive AdPilot from a visitor's browser). Clients without Origin (tests, curl)
    are allowed. DEMO_PASSCODE, when set, must be given as ?key=."""
    origin = ws.headers.get("origin")
    hosts = {ws.headers.get("host", ""), *(h.strip() for h in ws.headers.get("x-forwarded-host", "").split(","))}
    if origin and urlparse(origin).netloc not in hosts - {""}:
        return "origin"
    code = os.environ.get("DEMO_PASSCODE", "")
    if code and not hmac.compare_digest(ws.query_params.get("key", ""), code):
        return "passcode"
    return None


async def _refuse(ws: WebSocket, refused: str) -> None:
    """Close a socket that _ws_allowed() refused, in the way the page can understand."""
    if refused == "origin":
        # Another website's page: refuse the handshake itself (HTTP 403). There is no AdPilot page to inform.
        log.warning("WebSocket refused: origin %r not allowed", ws.headers.get("origin"))
        await ws.close(code=WS_CLOSE_POLICY_VIOLATION, reason=refused)
        return
    why = "wrong passcode" if ws.query_params.get("key") else "passcode required"
    log.warning("WebSocket refused: %s (closed with %d)", why, WS_CLOSE_PASSCODE)
    await ws.accept()
    await ws.close(code=WS_CLOSE_PASSCODE, reason=why)


def _take_resume_handle(sid: str) -> str | None:
    """The Gemini resumption handle a reconnecting tab left behind, if it is recent enough (used once)."""
    saved = app.state.resume_handles.pop(sid, None) if sid else None
    if saved and time.monotonic() - saved[1] <= RESUME_TTL_S:
        return saved[0]
    return None


def _keep_resume_handle(sid: str, handle: str) -> None:
    """Remember a closed tab's resumption handle; drop old ones and cap how many are kept."""
    handles = app.state.resume_handles
    handles[sid] = (handle, time.monotonic())
    for k in [k for k, v in handles.items() if time.monotonic() - v[1] > RESUME_TTL_S]:
        handles.pop(k, None)
    while len(handles) > MAX_RESUME_HANDLES:
        handles.pop(next(iter(handles)))


async def _pump_client_messages(ws: WebSocket, session: VoiceSession) -> None:
    """Hand the browser's microphone audio and JSON messages to the session until the socket closes."""
    while True:
        msg = await ws.receive()
        if msg["type"] == "websocket.disconnect":
            return
        if msg.get("bytes") is not None:
            await session.on_client_audio(msg["bytes"])
        elif msg.get("text") is not None:
            try:
                data = json.loads(msg["text"])
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("type") != "ping":
                await session.on_client_json(data)


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    """One browser tab: a voice session with its own approval gate, torn down (and, in demo mode, its changes put
    back) when the tab closes."""
    refused = _ws_allowed(ws)
    if refused:
        await _refuse(ws, refused)
        return
    await ws.accept()
    if len(app.state.sessions) >= MAX_SESSIONS:
        await ws.send_json({"type": "error", "message": "Too many open sessions. Try again shortly."})
        await ws.close(code=WS_CLOSE_TRY_AGAIN_LATER)
        return
    s: Settings = app.state.settings
    send_lock = asyncio.Lock()

    async def send_json(obj: dict) -> None:
        async with send_lock:
            with contextlib.suppress(Exception):
                await ws.send_text(json.dumps(obj, ensure_ascii=False, default=str))

    async def send_bytes(b: bytes) -> None:
        async with send_lock:
            with contextlib.suppress(Exception):
                await ws.send_bytes(b)

    session_ref: dict = {}

    async def on_gate_change(p) -> None:
        await send_json({"type": "proposal", "proposal": p.public()})

    gate = ActionGate(app.state.platforms, app.state.audit, s, on_change=on_gate_change)
    if s.demo_reset_on_close:
        gate.demo_baseline = app.state.demo_baseline
    tools = AgentTools(s, app.state.store, app.state.platforms, gate, app.state.catalog, hooks=session_ref)
    try:
        session = VoiceSession(s, tools, gate, send_json, send_bytes)
    except RuntimeError as e:
        await send_json({"type": "error", "message": str(e)})
        await ws.close()
        return
    gate.session_id = session.id
    session_ref["session"] = session
    sid = ws.query_params.get("sid", "")
    sid = sid if _SID_RE.fullmatch(sid) else ""
    handle = _take_resume_handle(sid)
    if handle is not None:
        session.resume_handle = handle
    app.state.sessions[session.id] = session

    async def on_audit(rec: dict) -> None:
        if rec.get("session_id") in (session.id, None, ""):
            await send_json({"type": "audit", "record": rec})

    app.state.audit.listeners.append(on_audit)
    await send_json(public_config(s))
    runner = asyncio.create_task(session.run())
    watcher = asyncio.create_task(session.watch_expiry())
    try:
        await _pump_client_messages(ws, session)
    except WebSocketDisconnect:
        pass
    finally:
        with contextlib.suppress(ValueError):
            app.state.audit.listeners.remove(on_audit)
        await session.close()
        runner.cancel()
        watcher.cancel()
        for t in (runner, watcher):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if s.demo_reset_on_close:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(gate.demo_restore()), timeout=DEMO_RESTORE_TIMEOUT_S)
        app.state.sessions.pop(session.id, None)
        if sid and session.resume_handle:
            _keep_resume_handle(sid, session.resume_handle)


app.mount("/", StaticFiles(directory=WEB), name="web")
