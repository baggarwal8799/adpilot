"""A budget move (one budget down, another up, one proposal) is made whole or not at all.

Each part is re-checked before any is written; the decrease is written first; a failed part stops the rest and puts
back what was already written, so the total daily budget never grows because half a move went through.
"""
from __future__ import annotations

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.gate import ActionGate, ItemSpec
from adpilot.platforms.base import PlatformError
from tests.fakes import FakePlatform, adset

GIVER, TAKER, OTHER = "1", "2", "3"


class FlakyPlatform(FakePlatform):
    """FakePlatform whose writes to chosen ad sets fail (the first `times` times)."""

    def __init__(self, objects):
        super().__init__("meta", objects)
        self.fail_on: dict[str, list[PlatformError]] = {}

    async def _write(self, object_id, **changes):
        queue = self.fail_on.get(object_id)
        if queue:
            self.calls.append(("write", object_id, changes))
            raise queue.pop(0)
        await super()._write(object_id, **changes)


async def no_sleep(_):
    return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    s = Settings()
    meta = FlakyPlatform([adset(GIVER, "Giver", budget=1_000_000), adset(TAKER, "Taker", budget=800_000),
                          adset(OTHER, "Other", budget=800_000)])
    gate = ActionGate({"meta": meta}, AuditLog(s), s, sleep=no_sleep)
    return gate, meta


async def approved_move(gate, giver_new=800_000, taker_new=1_000_000):
    p = await gate.propose([ItemSpec("meta", GIVER, "SET_BUDGET", giver_new),
                            ItemSpec("meta", TAKER, "SET_BUDGET", taker_new)], "move ₹2,000")
    await gate.record_user_utterance("yes", source="text")
    return p


def budgets(meta) -> tuple[int, int]:
    return meta.objects[GIVER].daily_budget_minor, meta.objects[TAKER].daily_budget_minor


def writes(meta) -> list[tuple[str, int]]:
    return [(c[1], c[2]["daily_budget_minor"]) for c in meta.calls if c[0] == "write"]


def events(gate) -> list[str]:
    return [r["event"] for r in gate.audit.recent]


async def test_a_clean_move_writes_the_decrease_first_and_finishes_done(env):
    gate, meta = env
    p = await approved_move(gate)
    p = await gate.execute(p.id)
    assert p.state == "DONE" and [i.result for i in p.items] == ["done", "done"]
    assert writes(meta) == [(GIVER, 800_000), (TAKER, 1_000_000)]
    assert budgets(meta) == (800_000, 1_000_000)


async def test_decrease_goes_first_even_when_listed_second(env):
    gate, meta = env
    p = await gate.propose([ItemSpec("meta", TAKER, "SET_BUDGET", 1_000_000),
                            ItemSpec("meta", GIVER, "SET_BUDGET", 800_000)], "move")
    await gate.record_user_utterance("yes", source="text")
    assert (await gate.execute(p.id)).state == "DONE"
    assert [w[0] for w in writes(meta)] == [GIVER, TAKER]


async def test_giver_changed_since_the_proposal_writes_nothing(env):
    gate, meta = env
    p = await approved_move(gate)
    meta.objects[GIVER].daily_budget_minor = 700_000  # someone lowered it in Ads Manager meanwhile
    p = await gate.execute(p.id)
    assert p.state == "FAILED" and writes(meta) == []
    assert budgets(meta) == (700_000, 800_000)  # the taker was NOT raised
    assert all(i.result == "failed" and "changed since the proposal" in i.detail for i in p.items)
    assert "budget_move_refused" in events(gate) and gate.last_done_id is None


async def test_unreadable_part_writes_nothing(env):
    gate, meta = env
    p = await approved_move(gate)
    meta.fail_reads = PlatformError("meta", "rate_limit", "slow down")
    p = await gate.execute(p.id)
    assert p.state == "FAILED" and writes(meta) == []
    assert "rate-limiting" in p.items[0].detail


async def test_failed_decrease_leaves_the_increase_unattempted(env):
    gate, meta = env
    p = await approved_move(gate)
    meta.fail_on[GIVER] = [PlatformError("meta", "permission", "no")]
    p = await gate.execute(p.id)
    assert p.state == "FAILED" and budgets(meta) == (1_000_000, 800_000)
    assert writes(meta) == [(GIVER, 800_000)]  # the taker was never written
    taker = next(i for i in p.items if i.object_id == TAKER)
    assert taker.result == "failed" and "Not attempted" in taker.detail


async def test_failed_increase_puts_the_decrease_back(env):
    gate, meta = env
    p = await approved_move(gate)
    meta.fail_on[TAKER] = [PlatformError("meta", "permission", "no")]
    p = await gate.execute(p.id)
    assert p.state == "FAILED" and budgets(meta) == (1_000_000, 800_000)  # nothing moved in the end
    assert writes(meta) == [(GIVER, 800_000), (TAKER, 1_000_000), (GIVER, 1_000_000)]
    giver = next(i for i in p.items if i.object_id == GIVER)
    assert giver.result == "failed" and "put back to ₹10,000" in giver.detail
    rolled = [r for r in gate.audit.recent if r["event"] == "budget_move_rolled_back"]
    assert len(rolled) == 1 and rolled[0]["restored"] is True and rolled[0]["object_id"] == GIVER
    assert gate.last_done_id is None  # nothing to undo


async def test_failed_put_back_is_reported_as_partial(env):
    gate, meta = env
    p = await approved_move(gate)
    meta.fail_on[TAKER] = [PlatformError("meta", "permission", "no")]
    original = meta._write

    async def write_then_break_giver(object_id, **changes):
        await original(object_id, **changes)
        if object_id == GIVER:  # the decrease went through; the put-back after the failed increase will fail
            meta.fail_on[GIVER] = [PlatformError("meta", "server", "down")]

    meta._write = write_then_break_giver
    p = await gate.execute(p.id)
    assert p.state == "PARTIAL" and budgets(meta) == (800_000, 800_000)  # total went DOWN, never up
    giver = next(i for i in p.items if i.object_id == GIVER)
    assert giver.result == "done" and "putting it back failed" in giver.detail
    rolled = [r for r in gate.audit.recent if r["event"] == "budget_move_rolled_back"]
    assert rolled and rolled[0]["restored"] is False


async def test_an_unexpected_error_in_the_put_back_is_audited_not_raised(env):
    """Review 2 (12 Dec): the put-back caught only PlatformError; a bad response there must not leave the move
    unaudited or the proposal stuck in EXECUTING."""
    gate, meta = env
    p = await approved_move(gate)
    meta.fail_on[TAKER] = [PlatformError("meta", "permission", "no")]
    original = meta._write

    async def write_then_break_giver(object_id, **changes):
        await original(object_id, **changes)
        if object_id == GIVER:
            meta.fail_on[GIVER] = [ValueError("bad response")]

    meta._write = write_then_break_giver
    p = await gate.execute(p.id)
    assert p.state == "PARTIAL" and budgets(meta) == (800_000, 800_000)
    rolled = [r for r in gate.audit.recent if r["event"] == "budget_move_rolled_back"]
    assert len(rolled) == 1 and rolled[0]["restored"] is False and rolled[0]["object_id"] == GIVER


async def test_unknown_outcome_of_the_increase_is_not_rolled_back_blindly(env):
    gate, meta = env
    p = await approved_move(gate)
    meta.fail_on[TAKER] = [PlatformError("meta", "network", "timed out", outcome_unknown=True)]

    original_get = meta.get_ad_set
    taker_reads = 0

    async def get(object_id):
        nonlocal taker_reads
        if object_id == TAKER:
            taker_reads += 1
            # reads 1-3: the proposal, the move's check, the check before the write; then the read-back after the
            # timed-out write and the roll-back's own check both fail, so the outcome stays unknown
            if taker_reads >= 4:
                raise PlatformError("meta", "network", "unreachable")
        return await original_get(object_id)

    meta.get_ad_set = get
    p = await gate.execute(p.id)
    assert p.state == "PARTIAL" and budgets(meta) == (800_000, 800_000)
    giver = next(i for i in p.items if i.object_id == GIVER)
    assert giver.result == "done" and "not put back" in giver.detail
    assert "budget_move_rollback_skipped" in events(gate)


async def test_same_direction_budget_changes_still_run_independently(env):
    gate, meta = env
    p = await gate.propose([ItemSpec("meta", TAKER, "SET_BUDGET", 900_000),
                            ItemSpec("meta", OTHER, "SET_BUDGET", 900_000)], "raise both")
    await gate.record_user_utterance("yes", source="text")
    meta.objects[OTHER].daily_budget_minor = 850_000  # one changed: the other still goes ahead, as before
    p = await gate.execute(p.id)
    assert p.state == "PARTIAL" and sorted(i.result for i in p.items) == ["done", "skipped_changed"]
    assert "budget_move_refused" not in events(gate)


async def test_pause_of_two_ad_sets_is_unchanged(env):
    gate, meta = env
    p = await gate.propose([ItemSpec("meta", GIVER, "PAUSE"), ItemSpec("meta", TAKER, "PAUSE")], "pause both")
    await gate.record_user_utterance("yes", source="text")
    meta.fail_on[TAKER] = [PlatformError("meta", "permission", "no")]
    p = await gate.execute(p.id)
    assert p.state == "PARTIAL" and meta.objects[GIVER].status == "PAUSED"
