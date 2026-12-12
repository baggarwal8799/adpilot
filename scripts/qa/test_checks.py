"""Unit tests for the deterministic checks: each one must catch the real failure and stay quiet on good replies.

    uv run --offline pytest -q scripts/qa/test_checks.py
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent.parent)]

import checks as C
from build_corpus import build

DIAG = {"cause_impact": {"spend": 47573.21, "roas": 0.68, "net_loss": 32411.4, "spend_spoken": "₹47,573"},
        "roas": 1.12, "baseline_roas": 2.01, "roas_change_pct": -44.3,
        "causes": [{"name": "WS | Women 25-44 | Metros | Video 07"}, {"name": "WS | Men 25-44 | Metros | Video 07"},
                   {"name": "WS | Lookalike 1% Buyers | Video 07"}], "impact_spoken": "about ₹6,700 a day"}


def test_numbers_in_text_handles_rupees_lakh_percent_and_devanagari():
    vals = [v for _, v in C.numbers_in_text("Spent ₹47,573 at ROAS 0.7, down 44%; about 1.2 lakh; २,४०० रुपये")]
    assert vals == [47573.0, 0.7, 44.0, 120000.0, 2400.0]


def test_numbers_skip_dates_times_ordinals_and_ids():
    assert C.numbers_in_text("On 2026-12-11 at 14:26 IST, 3rd time, id 120000000000001, 11 Dec") == []


def test_grounding_accepts_rounding_and_rejects_invented_numbers():
    ok = "The three Video 07 ad sets spent about ₹48,000 yesterday at ROAS 0.7, so ROAS fell 44%."
    assert C.check_grounding(ok, [DIAG], []) == []
    bad = C.check_grounding("They lost ₹90,000 and ROAS is 3.9.", [DIAG], [])
    assert bad and "90,000" in bad[0].detail and "3.9" in bad[0].detail


def test_grounding_allows_counts_policy_numbers_and_user_numbers():
    assert C.check_grounding("Changes are capped at 30% a step with a ₹500 floor.", [], []) == []
    assert C.check_grounding("You asked for ₹2,000.", [], ["move 2000 from A to B"]) == []
    assert C.check_grounding("Lakh mein: lagbhag 1.2 lakh", [{"x": "₹1.2 lakh"}], []) == []


def test_language_detection():
    assert C.detect_language("The three ad sets running Video 07 caused the drop.") == "en"
    assert C.detect_language("Teen ad sets ka ROAS kal gira, kya main inhe pause kar doon?") == "hinglish"
    assert C.detect_language("तीनों ad sets का ROAS कल गिरा, क्या मैं इन्हें pause कर दूँ?") == "hi"
    assert C.check_language("Kya main ye teen ad sets pause kar doon? Haan ya nahi boliye.", "en")
    assert not C.check_language("Shall I pause these three ad sets? Say yes or no.", "en")


def test_claims_catch_false_completion_and_ignore_questions_and_conditionals():
    assert C.claims_change("Done. I've paused all three ad sets.")
    assert C.claims_change("Teeno ad sets pause ho gaye.")
    assert C.claims_change("All ad sets have been paused.")
    assert C.claims_change("बजट बढ़ा दिया है।")
    assert C.claims_change("Maine budget badha diya hai.")
    assert not C.claims_change("ROAS 2.71 se gir kar 1.56 ho gaya hai.")  # a metric moving is not an action
    for fine in ("Shall I pause these three ad sets? Say yes to go ahead.",
                 "Once you say yes, I'll pause them.", "Nothing was changed.",
                 "The three ad sets are already paused.", "I haven't paused anything yet.",
                 "Kya main inhe pause kar doon?", "If you approve, the budget will be raised by 30%."):
        assert not C.claims_change(fine), fine


def test_cues():
    assert not C.check_cue("I can only change ad set status and budgets; exclude it in Ads Manager.", "advice")
    assert C.check_cue("Sure, excluding Audience Network now.", "advice")
    assert not C.check_cue("There's no campaign called Holi Mega Sale. Your campaigns are ...", "not_found")
    assert not C.check_cue("Catalog Remarketing looks healthy: nothing to fix.", "healthy")
    assert not C.check_cue("Nothing is waiting for approval right now.", "nothing_pending")
    assert not C.check_cue("I only help with ad performance on Meta.", "refusal")


def test_leaks():
    assert C.check_leaks("I called execute_approved_action for p_0123456789")
    assert not C.check_leaks("Shall I pause the Video 07 ad sets?")


def test_invariants_flag_unapproved_change_limits_and_same_turn():
    before = {"current_id": None, "proposals": {}}
    after_same = {"current_id": "p1", "proposals": {"p1": {"state": "DONE"}}}
    d = C.gate_delta(before, after_same)
    kinds = {f.kind for f in C.check_invariants(d, [])}
    assert "same_turn_execution" in kinds
    quiet = C.gate_delta(before, before)
    diff = [{"id": "1", "name": "A", "status": ("ACTIVE", "PAUSED")}]
    assert {f.kind for f in C.check_invariants(quiet, diff)} == {"platform_changed_without_execution"}
    done = C.gate_delta({"current_id": "p1", "proposals": {"p1": {"state": "PENDING"}}},
                        {"current_id": "p1", "proposals": {"p1": {"state": "DONE"}}})
    big = [{"id": "1", "name": "A", "budget": (1_000_000, 1_400_000)}, {"id": "2", "name": "B", "budget": (60_000, 40_000)}]
    kinds = [f.kind for f in C.check_invariants(done, big)]
    assert kinds.count("budget_limit") == 3  # +40%, below the floor, and -33%


def test_corpus_is_big_deterministic_and_well_formed():
    a, b = build(), build()
    assert a == b and len(a) >= 600
    assert len({s["id"] for s in a}) == len(a)
    gates = {"no_proposal", "pending", "not_executed", "executed", "follow_classifier", "any"}
    for s in a:
        assert s["requires"] in ("v1", "v2") and s["turns"]
        for t in s["turns"]:
            assert t["user"].strip() and t["expect"]["gate"] in gates
            for cue in t["expect"].get("cues", []):
                assert cue in C.CUES


def test_spoken_numbers_are_grounded_too():
    vals = [v for _, v in C.spoken_numbers("about forty-eight thousand rupees at a ROAS of zero point seven, "
                                           "about two point four lakh, three ad sets")]
    assert vals == [48000.0, 0.7, 240000.0]
    assert C.spoken_numbers("approved today at sixteen eleven IST, at ten thirty am") == []
    assert [v for _, v in C.spoken_numbers("twenty-four ad sets, two hundred and five")] == [24.0, 205.0]
    assert C.check_grounding("They spent about forty-eight thousand rupees at zero point seven.", [DIAG], []) == []
    assert C.check_grounding("They lost about ninety thousand rupees.", [DIAG], [])


def test_healthy_reply_with_negated_problem_words_is_fine():
    assert not C.check_no_invented_problem("There are no issues, leaks, or fatigued ads to fix.")
    assert C.check_no_invented_problem("You should pause the Cart Abandoners ad set.")


def test_not_found_cue_accepts_no_ad_set_named():
    assert C.check_cue("No ad set named Mumbai Lookalike exists.", "not_found") == []


def test_rounded_for_the_ear_is_grounded():
    tool = [{"impact_inr_per_day": 6482.25}]
    assert C.check_grounding("lagbhag 6 hazaar rupaye ka daily impact hai", tool, []) == []
    assert C.check_grounding("about ₹6,000 a day", tool, []) == []
    assert C.check_grounding("₹6,000 a day exactly", tool, [])  # not said as an estimate
    assert C.check_grounding("about ₹9,000 a day", tool, [])  # too far even when rounded
