"""Shared plumbing for the local API mocks: JSON-file state, fault rules, the fault middleware and admin routes.

Fault injection lives ONLY here and in the `/__mock__/...` admin routes. The clients never call those routes and
never know they are talking to a mock: a fault looks exactly like the real API misbehaving.

A fault rule (POST /__mock__/faults takes one rule or a list):

    {"match": {"method": "POST", "path_regex": "^/v27.0/\\d+$"},   # both optional; regex uses re.search
     "times": 1,                                                    # how many matching requests it hits; null = all
     "response": "rate_limit_user",                                 # a named preset of that mock ...
     # ... or a custom response: {"status": 400, "body": {...}}
     "sleep_s": 0.5,                                                # only for timeout / apply_then_timeout
     "op_index": 0}                                                 # only for Google Ads partial_failure
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ADMIN_PREFIX = "/__mock__"

# Presets every mock understands; the middleware implements them, not the mock's routes.
TIMEOUT = "timeout"                        # never answer: hang, then drop the connection
APPLY_THEN_TIMEOUT = "apply_then_timeout"  # run the request (the write happens), then hang and drop


class MockConnectionDropped(Exception):
    """Raised after a timeout fault's sleep. The client has normally timed out long before (default sleep 30 s,
    client timeout 15 s), so nobody sees this; under uvicorn it closes the connection without a useful answer."""


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def env_str(name: str, default: str) -> str:
    raw = os.environ.get(name, "").strip()
    return raw or default


@dataclass
class FaultRule:
    response: str | dict[str, Any]
    method: str | None = None
    path_regex: str | None = None
    times: int | None = 1
    sleep_s: float | None = None
    op_index: int | None = None

    def matches(self, method: str, path: str) -> bool:
        if self.method and self.method.upper() != method.upper():
            return False
        return not self.path_regex or re.search(self.path_regex, path) is not None

    def describe(self) -> dict[str, Any]:
        return {"match": {"method": self.method, "path_regex": self.path_regex}, "times": self.times,
                "response": self.response, "sleep_s": self.sleep_s, "op_index": self.op_index}


class FaultBook:
    """The active fault rules of one mock. The first matching rule wins and uses up one of its `times`."""

    def __init__(self, presets: set[str]):
        self.presets = presets | {TIMEOUT, APPLY_THEN_TIMEOUT}
        self.rules: list[FaultRule] = []

    def parse(self, raw: dict[str, Any]) -> FaultRule:
        """Validate one rule (raises ValueError / re.error) without activating it."""
        if not isinstance(raw, dict):
            raise ValueError("a fault rule must be a JSON object")
        response = raw.get("response")
        if isinstance(response, str):
            if response not in self.presets:
                raise ValueError(f"unknown preset {response!r}; known: {sorted(self.presets)}")
        elif isinstance(response, dict):
            if not isinstance(response.get("status"), int) or "body" not in response:
                raise ValueError("a custom response needs an integer 'status' and a 'body'")
        else:
            raise ValueError("'response' must be a preset name or {status, body}")
        match = raw.get("match") or {}
        if not isinstance(match, dict):
            raise ValueError("'match' must be an object")
        path_regex = match.get("path_regex")
        if path_regex is not None:
            re.compile(path_regex)  # fail now, not on the next request
        times = raw.get("times", 1)
        if times is not None and (not isinstance(times, int) or times < 1):
            raise ValueError("'times' must be a positive integer or null (every matching request)")
        return FaultRule(response=response, method=match.get("method"), path_regex=path_regex, times=times,
                         sleep_s=raw.get("sleep_s"), op_index=raw.get("op_index"))

    def add_all(self, raws: list[dict[str, Any]]) -> None:
        """Activate rules atomically: if one is invalid, none is added."""
        self.rules.extend([self.parse(raw) for raw in raws])

    def take(self, method: str, path: str) -> FaultRule | None:
        for rule in self.rules:
            if rule.matches(method, path):
                if rule.times is not None:
                    rule.times -= 1
                    if rule.times == 0:
                        self.rules.remove(rule)
                return rule
        return None

    def clear(self) -> None:
        self.rules.clear()


class JsonStore:
    """In-memory state, optionally mirrored to a JSON file so a restarted mock keeps the objects it created."""

    def __init__(self, path: Path | None, initial: Callable[[], dict[str, Any]]):
        self.path = path
        self._initial = initial
        self.data: dict[str, Any] = initial()
        if path is not None and path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)  # atomic: a crash never leaves half a file

    def replace(self, data: dict[str, Any]) -> None:
        self.data = data
        self.save()

    def reset(self) -> None:
        self.replace(self._initial())

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.data)


# A renderer turns a preset name or custom {status, body} into a response; None = "handled inside the route".
FaultRenderer = Callable[[FaultRule], JSONResponse | None]


class FaultMiddleware:
    """Pure ASGI middleware that applies the first matching fault rule to every non-admin request."""

    def __init__(self, app: ASGIApp, *, book: FaultBook, render: FaultRenderer, default_sleep_s: float,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.app = app
        self.book = book
        self.render = render
        self.default_sleep_s = default_sleep_s
        self.sleep = sleep

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(ADMIN_PREFIX):
            await self.app(scope, receive, send)
            return
        rule = self.book.take(scope["method"], scope["path"])
        if rule is None:
            await self.app(scope, receive, send)
            return
        sleep_s = self.default_sleep_s if rule.sleep_s is None else float(rule.sleep_s)
        if rule.response == TIMEOUT:
            await self.sleep(sleep_s)
            raise MockConnectionDropped(scope["path"])
        if rule.response == APPLY_THEN_TIMEOUT:
            async def discard(_message: Message) -> None:
                return None

            await self.app(scope, receive, discard)  # the write is applied; its answer is never sent
            await self.sleep(sleep_s)
            raise MockConnectionDropped(scope["path"])
        response = self.render(rule)
        if response is None:  # a fault the route itself applies (e.g. Google Ads partial failure)
            scope.setdefault("state", {})["fault"] = rule
            await self.app(scope, receive, send)
            return
        await response(scope, receive, send)


def custom_response(rule: FaultRule) -> JSONResponse | None:
    """The {status, body} form of a fault; None when the rule names a preset."""
    if isinstance(rule.response, dict):
        return JSONResponse(rule.response["body"], status_code=rule.response["status"])
    return None


def admin_router(book: FaultBook, store: JsonStore, on_reset: Callable[[], None] | None = None) -> APIRouter:
    """POST /reset, GET /state, GET|POST|DELETE /faults under /__mock__."""
    router = APIRouter(prefix=ADMIN_PREFIX)

    @router.post("/reset")
    async def reset() -> dict[str, Any]:
        store.reset()
        book.clear()
        if on_reset is not None:
            on_reset()
        return {"ok": True}

    @router.get("/state")
    async def state() -> dict[str, Any]:
        return store.snapshot()

    @router.get("/faults")
    async def list_faults() -> list[dict[str, Any]]:
        return [r.describe() for r in book.rules]

    @router.post("/faults")
    async def add_faults(request: Request) -> JSONResponse:
        try:
            raw = await request.json()
            items = raw if isinstance(raw, list) else [raw]
            book.add_all(items)
        except (ValueError, re.error) as e:  # json.JSONDecodeError is a ValueError
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse({"added": len(items), "rules": [r.describe() for r in book.rules]})

    @router.delete("/faults")
    async def clear_faults() -> dict[str, Any]:
        book.clear()
        return {"ok": True}

    return router
