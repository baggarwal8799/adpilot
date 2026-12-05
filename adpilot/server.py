"""FastAPI app: serves the web UI, the voice WebSocket and a small state API.

Run locally:  uv run uvicorn adpilot.server:app --port 8080
Cloud Run:    the Dockerfile runs the same command on $PORT.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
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
_SID_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")


def _mode(base: str, real_host: str, real_label: str) -> str:
    host = urlparse(base).hostname or ""
    if host == real_host:
        return real_label
    if host in {"127.0.0.1", "localhost"}:
        return "local mock"
    return host


def public_config(s: Settings) -> dict:
    return {
        "type": "config",
        "model": s.live_model,
        "meta_mode": _mode(s.meta_graph_base, "graph.facebook.com", "sandbox · live API"),
        "google_ads_mode": (_mode(s.google_ads_base, "googleads.googleapis.com", "test account · live API")
                            if s.google_ads_enabled else "off"),
        "data_backend": s.data_backend,
        "audit_backend": s.audit_backend,
        "as_of": s.as_of_date().isoformat(),
        "proposal_ttl_s": s.proposal_ttl_s,
        "demo_reset_on_close": s.demo_reset_on_close,
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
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
    import os
    import re

    if os.environ.get("ADPILOT_REPLAY") != "1" or not re.fullmatch(r"[a-z0-9_]{1,60}", name):
        return JSONResponse({"error": "not found"}, status_code=404)
    name = name.removeprefix("msgs_")
    f = ROOT / "var" / "e2e" / f"msgs_{name}.json"
    if not f.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(f, media_type="application/json")


@app.get("/")
async def index():
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


def _ws_allowed(ws: WebSocket) -> str | None:
    """Return why this socket is refused, or None. Browsers always send Origin: only this site's own page may
    connect (another website cannot drive AdPilot from a visitor's browser). Clients without Origin (tests, curl)
    are allowed. DEMO_PASSCODE, when set, must be given as ?key=."""
    import hmac
    import os
    from urllib.parse import urlparse

    origin = ws.headers.get("origin")
    hosts = {ws.headers.get("host", ""), *(h.strip() for h in ws.headers.get("x-forwarded-host", "").split(","))}
    if origin and urlparse(origin).netloc not in hosts - {""}:
        return "origin"
    code = os.environ.get("DEMO_PASSCODE", "")
    if code and not hmac.compare_digest(ws.query_params.get("key", ""), code):
        return "passcode"
    return None


# Application close codes the page understands (4000-4999 are free for applications). A browser cannot read why a
# handshake was refused, so a missing or wrong passcode is told after accepting the socket: the page then stops
# retrying and says the link needs its passcode. No Live session is ever started for such a socket.
WS_CLOSE_PASSCODE = 4401


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    refused = _ws_allowed(ws)
    if refused == "origin":
        # Another website's page: refuse the handshake itself (HTTP 403). There is no AdPilot page to inform.
        log.warning("WebSocket refused: origin %r not allowed", ws.headers.get("origin"))
        await ws.close(code=1008, reason=refused)
        return
    if refused:
        why = "wrong passcode" if ws.query_params.get("key") else "passcode required"
        log.warning("WebSocket refused: %s (closed with %d)", why, WS_CLOSE_PASSCODE)
        await ws.accept()
        await ws.close(code=WS_CLOSE_PASSCODE, reason=why)
        return
    await ws.accept()
    if len(app.state.sessions) >= MAX_SESSIONS:
        await ws.send_json({"type": "error", "message": "Too many open sessions. Try again shortly."})
        await ws.close(code=1013)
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
    saved = app.state.resume_handles.pop(sid, None) if sid else None
    if saved and time.monotonic() - saved[1] <= RESUME_TTL_S:
        session.resume_handle = saved[0]
    app.state.sessions[session.id] = session

    async def on_audit(rec: dict) -> None:
        if rec.get("session_id") in (session.id, None, ""):
            await send_json({"type": "audit", "record": rec})

    app.state.audit.listeners.append(on_audit)
    await send_json(public_config(s))
    runner = asyncio.create_task(session.run())
    watcher = asyncio.create_task(session.watch_expiry())
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:
                await session.on_client_audio(msg["bytes"])
            elif msg.get("text") is not None:
                try:
                    data = json.loads(msg["text"])
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("type") != "ping":
                    await session.on_client_json(data)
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
                await asyncio.wait_for(asyncio.shield(gate.demo_restore()), timeout=30)
        app.state.sessions.pop(session.id, None)
        if sid and session.resume_handle:
            handles = app.state.resume_handles
            handles[sid] = (session.resume_handle, time.monotonic())
            for k in [k for k, v in handles.items() if time.monotonic() - v[1] > RESUME_TTL_S]:
                handles.pop(k, None)
            while len(handles) > MAX_RESUME_HANDLES:
                handles.pop(next(iter(handles)))


app.mount("/", StaticFiles(directory=WEB), name="web")
