"""WebSocket admission: a passcode refusal reaches the page as close code 4401; a foreign Origin never gets a socket.

No lifespan runs here (TestClient is not entered), so a refused socket must be turned away before any session,
platform or Gemini code is touched.
"""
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
