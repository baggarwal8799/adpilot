"""propose_budget_shift: one proposal with two budget items, inside the gate's limits, executed and undone as one."""
from __future__ import annotations

import pytest

from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.catalog import catalog_from_scenario
from adpilot.data.store import PerformanceStore
from adpilot.gate import ActionGate
from adpilot.platforms.base import PlatformError
from adpilot.tools import AgentTools
from tests.fakes import meta_for, say

GIVER, TAKER = "AO | Advantage+ Audience | Static 09", "BC | Past Purchasers 365d | Collection 61"  # ₹11,000 / ₹8,000


async def no_sleep(_):
    return None


class Hooks:
    def __init__(self):
        self.proposals = []

    async def on_proposal(self, p):
        self.proposals.append(p)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "unused.db"))  # a shift reads only the live budgets
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    s = Settings()
    cat = catalog_from_scenario()
    meta = meta_for(cat)
    gate = ActionGate({"meta": meta}, AuditLog(s), s, sleep=no_sleep)
    hooks = Hooks()
    t = AgentTools(s, PerformanceStore(s), {"meta": meta}, gate, cat, hooks={"session": hooks})
    ids = {o["name"]: o["id"] for o in t.objects.values()}
    return t, meta, hooks, ids


def budgets(meta, ids) -> tuple[int, int]:
    return meta.objects[ids[GIVER]].daily_budget_minor, meta.objects[ids[TAKER]].daily_budget_minor


async def test_one_proposal_with_two_items_and_nothing_changes_yet(env):
    t, meta, hooks, ids = env
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": "Advantage+ Audience", "to_ad_set": "Past Purchasers",
                                                  "amount_inr": 2400})
    assert r["ok"] and r["kind"] == "budget_shift" and r["amount"] == "₹2,400", r
    assert [(i["name"], i["action"], i["old_daily_budget"], i["new_daily_budget"]) for i in r["items"]] == [
        (GIVER, "SET_BUDGET", "₹11,000", "₹8,600"), (TAKER, "SET_BUDGET", "₹8,000", "₹10,400")]
    assert len(t.gate.proposals) == 1 and t.gate.current().state == "PENDING"
    assert "shift it" in r["next_step"] and r["notes"] == []
    assert hooks.proposals and hooks.proposals[-1]["id"] == r["proposal_id"]
    assert budgets(meta, ids) == (1_100_000, 800_000)
    assert not [c for c in meta.calls if c[0] == "write"]


async def test_amount_is_capped_at_30_percent_of_the_smaller_budget(env):
    t, *_ = env
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 5000})
    assert r["ok"] and r["amount"] == "₹2,400"  # 30% of ₹8,000
    assert any("Asked for ₹5,000, capped at ₹2,400" in n for n in r["notes"])


async def test_amount_is_capped_at_the_floor_and_refused_when_nothing_fits(env):
    t, meta, _, ids = env
    meta.objects[ids[GIVER]].daily_budget_minor = 60_000  # ₹600: may give at most ₹100 and keep ₹500
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 1000})
    assert r["ok"] and r["amount"] == "₹100"
    assert [i["new_daily_budget"] for i in r["items"]] == ["₹500", "₹8,100"]
    meta.objects[ids[GIVER]].daily_budget_minor = 50_000
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 1000})
    assert not r["ok"] and "too small to move money within the 30% / ₹500 limits" in r["error"]


@pytest.mark.parametrize(("src", "dst", "amount", "words"), [
    (GIVER, "Advantage+ Audience", 1000, "two different ad sets"),
    (GIVER, "Nonexistent 99", 1000, "No ad set called"),
    (GIVER, TAKER, 0, "how many rupees"),
    (GIVER, TAKER, "lots", "how many rupees"),
])
async def test_bad_requests_are_refused_without_a_proposal(env, src, dst, amount, words):
    t, *_ = env
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": src, "to_ad_set": dst, "amount_inr": amount})
    assert not r["ok"] and words in r["error"], r
    assert t.gate.current() is None


async def test_reporting_only_ad_sets_cannot_take_part(env):
    t, _, _, ids = env
    t.objects[ids[TAKER]]["reporting_only"] = True
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 1000})
    assert not r["ok"] and "not in the connected Meta account" in r["error"]
    assert t.gate.current() is None


async def test_yes_moves_both_budgets_and_reads_them_back(env):
    t, meta, _, ids = env
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 2400})
    await t.gate.record_user_utterance("yes", source="text")
    e = await t.dispatch("execute_approved_action", {"proposal_id": r["proposal_id"]})
    assert e["ok"] and e["state"] == "DONE" and [i["result"] for i in e["items"]] == ["done", "done"]
    assert budgets(meta, ids) == (860_000, 1_040_000)
    reads = [c for c in meta.calls if c[0] == "get"]
    assert len(reads) >= 6  # propose read, check before and read-back after each write


@pytest.mark.parametrize("reply", ["yes, pause them", "yes, increase it", "haan"])
async def test_a_reply_that_does_not_fit_a_move_changes_nothing(env, reply):
    t, meta, _, ids = env
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 2400})
    v = await say(t.gate, reply)  # spoken after AdPilot asked
    assert v.verdict == "AMBIGUOUS", reply
    e = await t.dispatch("execute_approved_action", {"proposal_id": r["proposal_id"]})
    assert not e["ok"] and budgets(meta, ids) == (1_100_000, 800_000)


async def test_undo_restores_both_budgets_after_its_own_yes(env):
    t, meta, _, ids = env
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 2400})
    await t.gate.record_user_utterance("yes", source="text")
    await t.dispatch("execute_approved_action", {"proposal_id": r["proposal_id"]})
    u = await t.dispatch("propose_undo", {})
    assert u["ok"] and len(u["items"]) == 2 and budgets(meta, ids) == (860_000, 1_040_000)
    await t.gate.record_user_utterance("yes", source="text")
    e = await t.dispatch("execute_approved_action", {"proposal_id": u["proposal_id"]})
    assert e["state"] == "DONE" and budgets(meta, ids) == (1_100_000, 800_000)


async def test_a_failed_part_moves_nothing_and_leaves_nothing_to_undo(env):
    """A move is all or nothing (gate._run_budget_move): the decrease is written first, so a failure there stops
    the increase too, and the total daily budget never grows."""
    t, meta, _, ids = env
    r = await t.dispatch("propose_budget_shift", {"from_ad_set": GIVER, "to_ad_set": TAKER, "amount_inr": 2400})
    await t.gate.record_user_utterance("yes", source="text")
    meta.fail_next_write = PlatformError("meta", "server", "temporary error")
    e = await t.dispatch("execute_approved_action", {"proposal_id": r["proposal_id"]})
    assert e["state"] == "FAILED" and not e["ok"]
    assert [i["result"] for i in e["items"]] == ["failed", "failed"]
    assert budgets(meta, ids) == (1_100_000, 800_000)
    u = await t.dispatch("propose_undo", {})
    assert not u["ok"]
