"""Fewer platform calls: object reads are served from one list call of the whole account, shared for a few seconds.

Meta's development tier allows only a small call score every few minutes (a read costs 1, a write 3), and one
question + yes used to read each ad set separately up to four times. With this wrapper:

* `get_ad_set` reads the whole account's ad sets in ONE call (`GET act_<id>/adsets`) and keeps that snapshot for
  `ttl_s` seconds, so the diagnosis and the proposal right after it share one read, and three items share one;
* reads running at the same time share the call in flight (single flight);
* a write to an object marks it, and the next read of that object waits for a snapshot started AFTER the write
  finished, so a read-back after a change is always a fresh read from the platform (never the cached value);
* an object missing from the list (archived, deleted, another account) falls back to a direct read, so its real
  status or error comes from the platform.

Every other method (seeding, campaigns...) is passed straight through to the wrapped client.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, Literal

from .base import AdObject, AdPlatform


class SnapshotPlatform:
    """An AdPlatform that wraps another and answers single ad set reads from a short-lived account snapshot."""

    WRITE_WAIT_S = 5.0  # a read-back waits (at most this long) for the other writes running now, to share one read

    def __init__(self, inner: AdPlatform, *, ttl_s: float = 5.0, clock: Callable[[], float] = time.monotonic):
        self.inner = inner
        self.platform = inner.platform
        self.ttl_s = ttl_s
        self._clock = clock
        # Order is kept by a sequence number (not the clock): a snapshot serves an object only when it was started
        # after that object's last write finished. The clock only ages snapshots out.
        self._seq = itertools.count(1)
        self._snap: dict[str, AdObject] | None = None
        self._snap_seq = 0
        self._snap_at = -math.inf
        self._inflight: asyncio.Task | None = None
        self._inflight_seq = 0
        self._written: dict[str, float] = {}  # object id -> sequence number when its last write finished, inf while one runs
        self._writing = 0
        self._idle = asyncio.Event()
        self._idle.set()

    def __getattr__(self, name: str) -> Any:  # seeding helpers, campaigns, ad account...
        return getattr(self.inner, name)

    # ---- reads ----
    async def list_ad_sets(self) -> list[AdObject]:
        snap = await self._refresh(after=0, force=True)
        return [replace(o) for o in snap.values()]

    async def refresh(self) -> None:
        """A new read of the whole account, started now (the gate calls it once before writing)."""
        await self._refresh(after=0, force=True)

    async def get_ad_set(self, object_id: str) -> AdObject:
        oid = str(object_id)
        after = self._written.get(oid, 0)
        if after == math.inf:  # a write to it is under way: no snapshot can be trusted for it
            return await self.inner.get_ad_set(oid)
        fresh = self._snapshot_serves(after)
        if not fresh and after and self._writing:
            # A read-back while other changes (the rest of the same proposal) are still being written: wait for
            # them, so all the read-backs share one read. Bounded: a slow write never holds this one up for long.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._idle.wait(), timeout=self.WRITE_WAIT_S)
            fresh = self._snapshot_serves(after)
        snap = self._snap if fresh else await self._refresh(after=after)
        obj = snap.get(oid) if snap is not None else None
        if obj is None:
            return await self.inner.get_ad_set(oid)
        return replace(obj)

    def _snapshot_serves(self, after: float) -> bool:
        """The current snapshot was started after write number `after` and has not aged out."""
        return self._snap is not None and self._snap_seq > after and self._clock() - self._snap_at <= self.ttl_s

    async def _refresh(self, *, after: float, force: bool = False) -> dict[str, AdObject]:
        """A snapshot started after write number `after`: join the call in flight when it qualifies, else start one.

        The list call runs in its own task and every caller, the one that started it too, waits through a shield:
        a caller that is cancelled (one session's request) never cancels the read the others are waiting on."""
        t = self._inflight
        if t is not None and not t.done() and self._inflight_seq > after and not force:
            return await asyncio.shield(t)
        seq, at = next(self._seq), self._clock()
        t = asyncio.ensure_future(self._fetch(seq, at))
        t.add_done_callback(lambda d: d.cancelled() or d.exception())  # a failure nobody awaited is not logged
        self._inflight, self._inflight_seq = t, seq
        return await asyncio.shield(t)

    async def _fetch(self, seq: int, at: float) -> dict[str, AdObject]:
        snap = {o.id: o for o in await self.inner.list_ad_sets()}
        if seq > self._snap_seq:  # never replace a newer snapshot with an older one
            self._snap, self._snap_seq, self._snap_at = snap, seq, at
        return snap

    # ---- writes ----
    async def set_status(self, object_id: str, status: Literal["ACTIVE", "PAUSED"]) -> None:
        await self._write(str(object_id), self.inner.set_status, status)

    async def set_daily_budget(self, object_id: str, daily_budget_minor: int) -> None:
        await self._write(str(object_id), self.inner.set_daily_budget, daily_budget_minor)

    async def _write(self, oid: str, fn: Callable[[str, Any], Awaitable[None]], value: Any) -> None:
        """Run one write, marking the object so no snapshot started before the write ends is served for it."""
        self._written[oid] = math.inf
        self._writing += 1
        self._idle.clear()
        try:
            await fn(oid, value)
        finally:  # also on an error: the outcome may be unknown, so the next read must come from the platform
            self._written[oid] = next(self._seq)
            self._writing -= 1
            if not self._writing:
                self._idle.set()

    async def aclose(self) -> None:
        await self.inner.aclose()
