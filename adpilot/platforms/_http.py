"""HTTP plumbing for the Meta client: the retry policy, network-error mapping and log redaction.

Retry policy: a transient failure is retried at most twice, after 0.5 s and 1.5 s.
What may be retried depends on the kind of call:

- READ: any transient error.
- IDEMPOTENT_WRITE (set a status, set a budget to an absolute value): transient errors, EXCEPT when the request may
  already have reached the platform (timeout or dropped connection after sending): that raises at once with
  `outcome_unknown=True`, and the caller resolves it by reading the object back. Repeating the same absolute value
  would be harmless, but the gate must learn the outcome either way, so a read-back is the single source of truth.
- CREATE (not idempotent: a repeat makes a duplicate): only errors that prove nothing was created (rate limits,
  connection refused). A 5xx or a timeout raises at once with `outcome_unknown=True`.

A write that still fails with a server error after its retries is also reported as `outcome_unknown=True`: a 5xx
does not prove that nothing was applied.
"""
from __future__ import annotations

import enum
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TypeVar

import httpx

from .base import Platform, PlatformError

RETRY_DELAYS_S: tuple[float, ...] = (0.5, 1.5)
Sleep = Callable[[float], Awaitable[None]]
T = TypeVar("T")


class Call(enum.Enum):
    """The kind of platform call, which decides what may be retried (see the module docstring)."""

    READ = "read"
    IDEMPOTENT_WRITE = "idempotent_write"
    CREATE = "create"

    @property
    def writes(self) -> bool:
        return self is not Call.READ


def _may_retry(call: Call, err: PlatformError) -> bool:
    """A transient error that cannot have applied a change twice (never a 5xx on a CREATE)."""
    if not err.transient or err.outcome_unknown:
        return False
    return call is not Call.CREATE or err.kind != "server"


async def with_retries[T](attempt: Callable[[], Awaitable[T]], *, call: Call, sleep: Sleep,
                       delays: tuple[float, ...] = RETRY_DELAYS_S) -> T:
    """Run `attempt`; retry transient PlatformErrors per the policy above, at most len(delays) times."""
    for i in range(len(delays) + 1):
        try:
            return await attempt()
        except PlatformError as err:
            if i < len(delays) and _may_retry(call, err):
                await sleep(delays[i])
                continue
            if call.writes and err.kind == "server" and not err.outcome_unknown:
                raise replace(err, outcome_unknown=True) from err
            raise
    raise AssertionError("unreachable: the loop always returns or raises")


# Errors that prove the request never left this machine, so even a write was certainly not applied.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)


def network_error(platform: Platform, exc: httpx.HTTPError, *, call: Call) -> PlatformError:
    """Map an httpx transport failure. The message never includes the URL (it may carry an access token)."""
    not_sent = isinstance(exc, _NOT_SENT)
    unknown = call.writes and not not_sent
    if isinstance(exc, httpx.TimeoutException):
        what = "connecting timed out" if not_sent else "the request timed out"
    else:
        what = "could not connect" if not_sent else "the connection failed"
    message = f"{what} ({type(exc).__name__})"
    if unknown:
        message += "; the change may or may not have been applied"
    return PlatformError(platform, "network", message, transient=not unknown, outcome_unknown=unknown)


_TOKEN_IN_URL = re.compile(r"((?:access_token|refresh_token|client_secret)=)[^&\s\"']+")


def redact(text: str, *secrets: str) -> str:
    """Remove secrets (tokens) from text that will be shown, spoken or logged."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return _TOKEN_IN_URL.sub(r"\1[redacted]", text)


class _RedactTokensInLogs(logging.Filter):
    """httpx logs every request URL at INFO; Graph GETs and paging.next URLs carry access_token in the query."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):  # redact each argument, keeping the tuple a formatter may rely on
            record.args = tuple(_redact_arg(a) for a in record.args)
        elif isinstance(record.msg, str):
            record.msg = _TOKEN_IN_URL.sub(r"\1[redacted]", record.msg)
        return True


def _redact_arg(arg: object) -> object:
    text = str(arg) if isinstance(arg, (str, httpx.URL)) else None
    if text is None or not _TOKEN_IN_URL.search(text):
        return arg
    return _TOKEN_IN_URL.sub(r"\1[redacted]", text)


_httpx_logger = logging.getLogger("httpx")
if not any(isinstance(f, _RedactTokensInLogs) for f in _httpx_logger.filters):
    _httpx_logger.addFilter(_RedactTokensInLogs())
