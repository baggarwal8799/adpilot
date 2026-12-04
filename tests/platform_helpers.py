"""Test helpers for the platform clients: in-process mock apps, a timeout-honouring ASGI transport, a fake sleep."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from adpilot.config import Settings
from mock.google_ads import GoogleAdsMockConfig
from mock.google_ads import create_app as create_google_app
from mock.meta_graph import MetaMockConfig
from mock.meta_graph import create_app as create_meta_app

META_TOKEN = "EAAB-test-token-0123456789-do-not-leak"
CLIENT_SECRET = "gads-client-secret-do-not-leak"
REFRESH_TOKEN = "1//gads-refresh-token-do-not-leak"
AD_ACCOUNT = "act_1000000000000001"
CUSTOMER_ID = "1234567890"
MANAGER_ID = "9999999999"


class ASGITimeoutTransport(httpx.AsyncBaseTransport):
    """httpx.ASGITransport ignores timeouts. This one enforces the request's read timeout the way a real socket
    would, so a mock that hangs produces a genuine httpx.ReadTimeout in the client. It also records requests."""

    def __init__(self, app: FastAPI):
        self._inner = httpx.ASGITransport(app=app)
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        timeout = (request.extensions.get("timeout") or {}).get("read")
        try:
            return await asyncio.wait_for(self._inner.handle_async_request(request), timeout)
        except TimeoutError:
            raise httpx.ReadTimeout("timed out", request=request) from None

    def count(self, method: str, path_suffix: str = "") -> int:
        return sum(1 for r in self.requests if r.method == method and r.url.path.endswith(path_suffix))


class FailFirstTransport(httpx.AsyncBaseTransport):
    """Raises `exc` for the first `times` requests (before anything is sent), then delegates."""

    def __init__(self, inner: httpx.AsyncBaseTransport, exc: type[httpx.TransportError], times: int = 1):
        self.inner, self.exc, self.left = inner, exc, times

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.left > 0:
            self.left -= 1
            raise self.exc("refused", request=request)
        return await self.inner.handle_async_request(request)


@dataclass
class FakeSleep:
    calls: list[float] = field(default_factory=list)

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        meta_graph_base="http://graph.test/v27.0", meta_access_token=META_TOKEN, meta_ad_account_id=AD_ACCOUNT,
        meta_page_id="", google_ads_base="http://googleads.test/v26", google_oauth_token_url="http://oauth.test/token",
        google_ads_customer_id=CUSTOMER_ID, google_ads_login_customer_id="", google_ads_developer_token="",
        google_oauth_client_id="mock-client-id", google_oauth_client_secret=CLIENT_SECRET,
        google_oauth_refresh_token=REFRESH_TOKEN, google_ads_enabled=True, http_timeout_s=5.0)
    values.update(overrides)
    return Settings(**values)


def meta_app(state_path: Path | None = None) -> FastAPI:
    return create_meta_app(MetaMockConfig(token=META_TOKEN, ad_account_id=AD_ACCOUNT, state_path=state_path))


def google_app(state_path: Path | None = None, page_size: int = 10_000) -> FastAPI:
    return create_google_app(GoogleAdsMockConfig(
        customer_id=CUSTOMER_ID, manager_id=MANAGER_ID, client_id="mock-client-id", client_secret=CLIENT_SECRET,
        refresh_token=REFRESH_TOKEN, state_path=state_path, page_size=page_size))


async def add_faults(app: FastAPI, *rules: dict[str, Any]) -> None:
    """Install fault rules through the admin API, as an operator would."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://admin.test") as admin:
        response = await admin.post("/__mock__/faults", json=list(rules))
        assert response.status_code == 200, response.text
