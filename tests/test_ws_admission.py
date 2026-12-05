"""WebSocket admission: a passcode refusal reaches the page as close code 4401; a foreign Origin never gets a socket.

No lifespan runs here (TestClient is not entered), so a refused socket must be turned away before any session,
platform or Gemini code is touched.
"""
import json
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from adpilot import server


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DEMO_PASSCODE", "right-key")
    return TestClient(server.app)


@pytest.mark.parametrize(("query", "reason"), [("", "passcode required"), ("?key=wrong", "wrong passcode")])
def test_passcode_refusal_is_told_to_the_page(client, query, reason):
    with client.websocket_connect(f"/ws{query}") as ws:  # accepted, so the browser can read the close code
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_text()
    assert e.value.code == server.WS_CLOSE_PASSCODE == 4401
    assert e.value.reason == reason


def test_foreign_origin_is_refused_before_accept(client):
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect("/ws?key=right-key", headers={"origin": "http://evil.example"}):
            pass
    assert e.value.code == 1008


def test_admission_rules(monkeypatch):
    class FakeWs:
        def __init__(self, origin=None, host="127.0.0.1:8080", key=None):
            self.headers = {"host": host, **({"origin": origin} if origin else {})}
            self.query_params = {"key": key} if key is not None else {}

    monkeypatch.setenv("DEMO_PASSCODE", "right-key")
    assert server._ws_allowed(FakeWs(origin="http://127.0.0.1:8080", key="right-key")) is None
    assert server._ws_allowed(FakeWs(key="right-key")) is None  # no Origin: tests, curl
    assert server._ws_allowed(FakeWs(origin="http://evil.example", key="right-key")) == "origin"
    assert server._ws_allowed(FakeWs(origin="http://127.0.0.1:8080")) == "passcode"
    assert server._ws_allowed(FakeWs(origin="http://127.0.0.1:8080", key="nope")) == "passcode"
    monkeypatch.delenv("DEMO_PASSCODE")
    assert server._ws_allowed(FakeWs(origin="http://127.0.0.1:8080")) is None


def test_reconnect_with_the_same_tab_id_carries_on_the_gemini_conversation(monkeypatch, tmp_path):
    """A dropped browser socket that comes back with the same tab id resumes the same Gemini session (its handle);
    another tab id, a bad id or an old handle starts fresh."""
    import asyncio
    from adpilot.audit import AuditLog
    from adpilot.config import Settings

    monkeypatch.delenv("DEMO_PASSCODE", raising=False)
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "a.jsonl"))
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")
    started_with = []

    class FakeSession:
        n = 0

        def __init__(self, s, tools, gate, send_json, send_bytes):
            FakeSession.n += 1
            self.id = f"s{FakeSession.n}"
            self.resume_handle = None

        async def run(self):
            started_with.append(self.resume_handle)
            self.resume_handle = f"handle-of-{self.id}"
            await asyncio.sleep(3600)

        async def watch_expiry(self):
            await asyncio.sleep(3600)

        async def on_client_json(self, data):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(server, "VoiceSession", FakeSession)
    s = Settings()
    st = server.app.state
    for k, v in {"settings": s, "platforms": {}, "audit": AuditLog(s), "catalog": {"meta": {"campaigns": []}},
                 "store": None, "sessions": {}, "resume_handles": {}}.items():
        monkeypatch.setattr(st, k, v, raising=False)  # put back afterwards: other tests see the app as it was
    client = TestClient(server.app)
    sid = "a" * 32

    def visit(q):
        with client.websocket_connect(f"/ws{q}") as ws:
            ws.receive_text()  # config
            for _ in range(50):
                if len(started_with) == FakeSession.n:
                    break
                import time; time.sleep(0.02)

    visit(f"?sid={sid}")
    visit(f"?sid={sid}")                     # same tab: carries on s1's conversation
    visit(f"?sid={'b' * 32}")                # another tab: fresh
    visit("?sid=short")                      # not a valid id: fresh, and nothing kept
    st.resume_handles[sid] = ("old", -1e9)   # too old: fresh
    visit(f"?sid={sid}")
    assert started_with == [None, "handle-of-s1", None, None, None]
    assert "short" not in st.resume_handles


@pytest.mark.parametrize("on", [True, False])
def test_closing_the_page_puts_back_its_changes_only_in_demo_reset_mode(monkeypatch, tmp_path, on):
    import asyncio
    from adpilot.audit import AuditLog
    from adpilot.config import Settings
    from adpilot.gate import ItemSpec
    from tests.fakes import FakePlatform, adset, say

    monkeypatch.delenv("DEMO_PASSCODE", raising=False)
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "a.jsonl"))
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")
    monkeypatch.setenv("DEMO_RESET_ON_CLOSE", "true" if on else "false")
    meta = FakePlatform("meta", [adset("1", "WS | Women")])

    class FakeSession:
        def __init__(self, s, tools, gate, send_json, send_bytes):
            self.id, self.gate, self.resume_handle = "s1", gate, None

        async def run(self):  # the buyer asks, says yes, and the change is made
            p = await self.gate.propose([ItemSpec("meta", "1", "PAUSE")], "x")
            await say(self.gate, "haan, kar do", started_at=self.gate.clock() + 1)
            await self.gate.execute(p.id)
            await asyncio.sleep(3600)

        async def watch_expiry(self):
            await asyncio.sleep(3600)

        async def on_client_json(self, data):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(server, "VoiceSession", FakeSession)
    s = Settings()
    st = server.app.state
    from adpilot.gate import DemoBaseline
    for k, v in {"settings": s, "platforms": {"meta": meta}, "audit": AuditLog(s), "catalog": {"meta": {"campaigns": []}},
                 "store": None, "sessions": {}, "resume_handles": {}, "demo_baseline": DemoBaseline()}.items():
        monkeypatch.setattr(st, k, v, raising=False)
    with TestClient(server.app).websocket_connect("/ws") as ws:
        cfg = json.loads(ws.receive_text())
        assert cfg["demo_reset_on_close"] is on
        for _ in range(100):
            if meta.objects["1"].status == "PAUSED":
                break
            import time; time.sleep(0.02)
        assert meta.objects["1"].status == "PAUSED"
    assert meta.objects["1"].status == ("ACTIVE" if on else "PAUSED")
