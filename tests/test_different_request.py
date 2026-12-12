"""A reply that asks for something else closes the waiting proposal (QA live run, 12 Dec, undo-003).

AdPilot proposed pausing 3 ad sets; the buyer said "revert the last change"; the proposal stayed open and AdPilot
asked nothing; the buyer's next bare "yes" paused the 3 ad sets. A different request is now a DENY, which the gate
turns into a closed (DENIED) proposal, so no later yes can run it. Questions and holds still keep it open.
"""
from __future__ import annotations

import pytest

from adpilot.approval import classify
from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.gate import ActionGate, GateError, ItemSpec
from tests.fakes import FakePlatform, adset, say


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


async def no_sleep(_):
    return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")
    s = Settings()
    meta = FakePlatform("meta", [adset("1", "WS | Women"), adset("2", "WS | Men"), adset("3", "WS | LAL"),
                                 adset("4", "Paused one", status="PAUSED")])
    clock = Clock()
    gate = ActionGate({"meta": meta}, AuditLog(s), s, session_id="t", clock=clock, sleep=no_sleep)
    return gate, meta, clock


def _writes(meta) -> list:
    return [c for c in meta.calls if c[0] == "write"]


DIFFERENT_FOR_A_PAUSE = ["revert the last change", "last change wapas karo", "पिछला बदलाव वापस करो", "resume them",
                         "chalu karo", "budget kam karo", "do something else", "kuch aur karo",
                         "pause the retargeting one instead"]


@pytest.mark.parametrize("text", DIFFERENT_FOR_A_PAUSE)
@pytest.mark.parametrize("source", ["voice", "text"])
async def test_a_different_request_closes_the_pause_and_a_later_yes_runs_nothing(env, text, source):
    gate, meta, clock = env
    p = await gate.propose([ItemSpec("meta", i, "PAUSE") for i in ("1", "2", "3")], "Video 07 collapse")
    clock.t += 5
    if source == "voice":
        v = await say(gate, text)
    else:
        v = await gate.record_user_utterance(text, source="text", started_at=clock.t)
    assert v is not None and v.verdict == "DENY" and "different request" in v.reason, v
    assert p.state == "DENIED"
    clock.t += 5
    assert await say(gate, "yes, pause them") is None  # nothing is waiting: the yes is not an answer
    with pytest.raises(GateError, match="said no"):
        await gate.execute(p.id)
    assert not _writes(meta) and {meta.objects[i].status for i in ("1", "2", "3")} == {"ACTIVE"}


@pytest.mark.parametrize(("text", "action", "kw"), [
    ("pause them", "ACTIVATE", {}), ("turn them off", "ACTIVATE", {}), ("increase it", "SET_BUDGET",
                                                                          {"direction": "DOWN"}),
    ("cut it", "SET_BUDGET", {"direction": "UP"}), ("shift both of them", "PAUSE", {}),
])
def test_other_actions_close_every_kind_of_proposal(text, action, kw):
    assert classify(text, action, count=2, **kw).verdict == "DENY"


@pytest.mark.parametrize("text", ["wait, how much?", "ruko, pehle batao kitna bachega?", "and the budget?",
                                  "aur budget ka kya?", "pause kar do aur"])
async def test_questions_and_holds_keep_it_open(env, text):
    gate, meta, clock = env
    p = await gate.propose([ItemSpec("meta", i, "PAUSE") for i in ("1", "2", "3")], "Video 07 collapse")
    clock.t += 5
    v = await say(gate, text)
    assert v is not None and v.verdict == "AMBIGUOUS" and p.state == "PENDING", v


def test_a_yes_with_the_wrong_action_still_re_asks_and_never_approves():
    """Contract kept: "yes, resume them" for a pause is a doubt (re-ask), not a no and never a yes."""
    for text in ("yes, resume them", "haan chalu kar do", "ok, revert it"):
        assert classify(text, "PAUSE", count=3).verdict == "AMBIGUOUS"


def test_a_different_budget_direction_on_a_shift_still_re_asks():
    """A shift moves budgets both ways, so "badha do" is a doubt about which side, not a different request."""
    assert classify("badha do", "SET_BUDGET", count=2).verdict == "AMBIGUOUS"
