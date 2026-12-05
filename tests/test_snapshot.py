"""SnapshotPlatform: one list read serves many object reads, and a read after a write is always fresh."""
import asyncio

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.gate import ActionGate, ItemSpec
from adpilot.platforms.base import PlatformError
from adpilot.platforms.snapshot import SnapshotPlatform
from tests.fakes import FakePlatform, adset, say


class Counting(FakePlatform):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.lists = 0
        self.gets = 0
        self.list_delay = 0.0

    async def list_ad_sets(self):
        self.lists += 1
        if self.list_delay:
            await asyncio.sleep(self.list_delay)
        return await super().list_ad_sets()

    async def get_ad_set(self, object_id):
        self.gets += 1
        return await super().get_ad_set(object_id)

    async def _write(self, object_id, **changes):
        if self.list_delay:
            await asyncio.sleep(self.list_delay)  # a real write takes a round trip, as a list does
        return await super()._write(object_id, **changes)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def make():
    inner = Counting("meta", [adset("1", "WS | Women"), adset("2", "WS | Men"), adset("3", "WS | LAL"),
                              adset("9", "Old", status="OTHER")])
    clock = Clock()
    return SnapshotPlatform(inner, ttl_s=5.0, clock=clock), inner, clock


async def test_three_reads_share_one_list_call():
    sp, inner, _ = make()
    got = await asyncio.gather(*(sp.get_ad_set(i) for i in "123"))
    assert [o.name for o in got] == ["WS | Women", "WS | Men", "WS | LAL"]
    assert inner.lists == 1 and inner.gets == 0


async def test_snapshot_expires_after_ttl():
    sp, inner, clock = make()
    await sp.get_ad_set("1")
    clock.t += 4.9
    await sp.get_ad_set("2")
    assert inner.lists == 1
    clock.t += 0.2
    await sp.get_ad_set("2")
    assert inner.lists == 2


async def test_read_after_write_is_fresh_never_cached():
    sp, inner, clock = make()
    await sp.get_ad_set("1")
    clock.t += 0.1
    await sp.set_status("1", "PAUSED")
    clock.t += 0.1
    assert (await sp.get_ad_set("1")).status == "PAUSED"
    assert inner.lists == 2
    # another object, not written: the newer snapshot serves it
    assert (await sp.get_ad_set("2")).status == "ACTIVE" and inner.lists == 2


async def test_change_made_elsewhere_is_seen_after_ttl():
    sp, inner, clock = make()
    await sp.get_ad_set("1")
    inner.objects["1"] = adset("1", "WS | Women", status="PAUSED")  # someone changed it in Ads Manager
    clock.t += 5.1
    assert (await sp.get_ad_set("1")).status == "PAUSED"


async def test_object_missing_from_list_is_read_directly():
    sp, inner, _ = make()

    async def no_old():
        inner.lists += 1
        return [o for o in await FakePlatform.list_ad_sets(inner) if o.id != "9"]
    inner.list_ad_sets = no_old
    assert (await sp.get_ad_set("9")).status == "OTHER" and inner.gets == 1
    with pytest.raises(PlatformError) as e:
        await sp.get_ad_set("404")
    assert e.value.kind == "not_found"


async def test_failed_write_still_forces_a_fresh_read():
    sp, inner, clock = make()
    await sp.get_ad_set("1")
    inner.fail_next_write = PlatformError("meta", "server", "boom", transient=True)
    with pytest.raises(PlatformError):
        await sp.set_status("1", "PAUSED")
    clock.t += 0.1
    await sp.get_ad_set("1")
    assert inner.lists == 2


async def test_list_error_reaches_every_waiter_and_is_not_cached():
    sp, inner, _ = make()
    inner.fail_reads = PlatformError("meta", "rate_limit", "slow down")
    calls = {"n": 0}

    async def failing():
        calls["n"] += 1
        await asyncio.sleep(0.01)
        raise PlatformError("meta", "rate_limit", "slow down")
    inner.list_ad_sets = failing
    res = await asyncio.gather(*(sp.get_ad_set(i) for i in "123"), return_exceptions=True)
    assert all(isinstance(r, PlatformError) and r.kind == "rate_limit" for r in res)
    assert calls["n"] == 1
    inner.fail_reads = None
    inner.list_ad_sets = lambda: FakePlatform.list_ad_sets(inner)
    assert (await sp.get_ad_set("1")).status == "ACTIVE"


async def test_returned_objects_are_copies():
    sp, _, _ = make()
    a = await sp.get_ad_set("1")
    object.__setattr__(a, "name", "changed") if hasattr(a, "__dataclass_fields__") else None
    assert (await sp.get_ad_set("1")).name == "WS | Women"


async def test_other_methods_pass_through():
    sp, inner, _ = make()
    inner.custom = lambda: "ok"
    assert sp.custom() == "ok" and sp.platform == "meta"


async def test_full_cycle_with_the_gate_uses_far_fewer_calls(tmp_path, monkeypatch):
    """Propose 3 + yes + execute: was 3 + 3x(read, write, read) = 12 reads; now 3 list reads at most."""
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "a.jsonl"))
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")
    sp, inner, clock = make()
    inner.list_delay = 0.02  # network round trips, so the three items really overlap
    s = Settings()

    async def no_sleep(_):
        return None
    gate = ActionGate({"meta": sp}, AuditLog(s), s, session_id="t", clock=clock, sleep=no_sleep)
    p = await gate.propose([ItemSpec("meta", i, "PAUSE") for i in "123"], "culprits")
    clock.t += 6
    await say(gate, "haan, kar do", started_at=clock.t)
    p = await gate.execute(p.id)
    assert p.state == "DONE" and all(inner.objects[i].status == "PAUSED" for i in "123")
    assert [i.detail for i in p.items] == ["verified by reading it back"] * 3
    assert inner.gets == 0 and inner.lists == 3  # propose, the reads before the writes, the read-backs
    writes = [c for c in inner.calls if c[0] == "write"]
    assert len(writes) == 3


async def test_a_cancelled_reader_never_cancels_the_shared_read():
    """Review 34: session A's request is cancelled while B's read-backs wait on A's list call: B must still get it."""
    snap, inner, _ = make()
    inner.list_delay = 0.05
    a = asyncio.ensure_future(snap.get_ad_set("3"))
    await asyncio.sleep(0.01)
    b = asyncio.ensure_future(snap.get_ad_set("1"))  # joins A's call in flight
    await asyncio.sleep(0.01)
    a.cancel()
    assert (await b).id == "1"
    with pytest.raises(asyncio.CancelledError):
        await a
    assert inner.lists == 1


async def test_a_failed_shared_read_reaches_every_waiter_as_the_platform_error():
    snap, inner, _ = make()
    inner.list_delay = 0.02

    async def boom():
        await asyncio.sleep(0.02)
        raise PlatformError("meta", "rate_limit", "slow down")
    inner.list_ad_sets = boom
    r = await asyncio.gather(snap.get_ad_set("1"), snap.get_ad_set("2"), return_exceptions=True)
    assert all(isinstance(x, PlatformError) for x in r)


@pytest.mark.parametrize("change, result", [({"status": "PAUSED"}, "skipped_already"),
                                            ({"status": "OTHER"}, "skipped_changed")])
async def test_a_change_made_elsewhere_seconds_before_the_yes_is_seen(tmp_path, monkeypatch, change, result):
    """Browser F08/F12: an ad set paused or archived in Ads Manager 1 s after the proposal (inside the shared read's
    5 s) must still be seen by the check before the write."""
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "a.jsonl"))
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")
    sp, inner, clock = make()
    s = Settings()

    async def no_sleep(_):
        return None
    gate = ActionGate({"meta": sp}, AuditLog(s), s, session_id="t", clock=clock, sleep=no_sleep)
    p = await gate.propose([ItemSpec("meta", i, "PAUSE") for i in "123"], "culprits")
    for k, v in change.items():
        setattr(inner.objects["2"], k, v)  # someone else, outside AdPilot
    clock.t += 1
    await say(gate, "haan, kar do", started_at=clock.t)
    p = await gate.execute(p.id)
    assert [i.result for i in p.items] == ["done", result, "done"]


async def test_budget_changed_elsewhere_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "a.jsonl"))
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")
    sp, inner, clock = make()
    s = Settings()

    async def no_sleep(_):
        return None
    gate = ActionGate({"meta": sp}, AuditLog(s), s, session_id="t", clock=clock, sleep=no_sleep)
    before = inner.objects["1"].daily_budget_minor
    p = await gate.propose([ItemSpec("meta", "1", "SET_BUDGET", before - 100_000)], "cut")
    inner.objects["1"].daily_budget_minor = before + 500_000  # raised in Ads Manager meanwhile
    clock.t += 1
    await say(gate, "haan, budget kam kar do", started_at=clock.t)
    p = await gate.execute(p.id)
    assert p.items[0].result == "skipped_changed" and inner.objects["1"].daily_budget_minor == before + 500_000
