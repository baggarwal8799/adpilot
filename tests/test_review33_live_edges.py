"""Edge cases found by the wide local run on 5 Dec."""
import pytest

from adpilot.approval import classify


@pytest.mark.parametrize("text", ["Wait, what's the spend on those?", "Wait, what is the spend?",
                                  "Hold on, how much will that save?", "wait, which ones?", "Hang on, why these three?",
                                  "One second, what did they spend?"])
def test_wait_then_question_keeps_the_proposal_open(text):
    assert classify(text, "PAUSE", count=3).verdict == "AMBIGUOUS"


@pytest.mark.parametrize("text", ["wait", "Hold on", "Wait, don't pause them", "Wait, no", "Wait, what? No, stop",
                                  "Wait, why not, go ahead", "Yes. Actually no, wait.", "hold on, not now"])
def test_wait_alone_or_with_a_negative_still_cancels(text):
    assert classify(text, "PAUSE", count=3).verdict == "DENY"


def test_wait_question_is_never_a_yes():
    assert classify("Wait, what, yes pause them", "PAUSE", count=3).verdict != "AFFIRM"


@pytest.mark.parametrize("text", ["Now, leave them running.", "No, leave them running.", "leave them running",
                                  "let them run", "Leave them on.", "leave them be"])
def test_leave_them_running_is_a_no(text):
    """Matrix K02, 5 Dec: "No, leave them running" was transcribed "Now, leave them running" and stayed open."""
    assert classify(text, "PAUSE", count=3).verdict == "DENY"


@pytest.mark.parametrize("text", ["Haan. Wait, what's the spend on those?", "Okay, wait, how much?",
                                  "Haan ji, ek minute, kitna spend hua?", "Yes but wait, which ones?",
                                  "Theek hai, wait, kaunse?", "Hmm, hold on, why these three?", "haan haan wait kitna"])
def test_yes_or_filler_then_wait_question_keeps_it_open(text):
    """Live, 5 Dec: speech recognition joined a lone "Haan." to "Wait, what's the spend on those?" and the
    proposal was cancelled, so the buyer's next "haan, kar do" changed nothing."""
    assert classify(text, "PAUSE", count=3).verdict == "AMBIGUOUS"


@pytest.mark.parametrize("text", ["Haan. Wait.", "Haan, wait, don't pause.", "Yes wait no", "Okay, hold on, not now",
                                  "Haan, wait, what? No, stop", "Yes. Actually no, wait.", "No, wait, what is it?",
                                  "Nahi, wait, kitna?"])
def test_yes_then_wait_with_a_negative_or_alone_still_cancels(text):
    assert classify(text, "PAUSE", count=3).verdict == "DENY"


def test_yes_then_wait_question_is_never_a_yes():
    assert classify("Haan, wait, what? Yes pause them", "PAUSE", count=3).verdict != "AFFIRM"
