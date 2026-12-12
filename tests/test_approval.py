import pytest

from adpilot.approval import classify

AFFIRM = [
    "yes", "Yes.", "yeah go ahead", "yep, do it", "sure", "okay", "ok pause them", "confirm", "approved",
    "please do", "absolutely", "go for it", "no problem, go ahead", "why not", "don't worry, do it",
    "haan", "haan ji", "haanji", "ha", "han kar do", "theek hai", "thik hai kar do", "bilkul", "zaroor",
    "chalo kar do", "pause kar do", "kar do na", "haan na", "koi baat nahi kar do", "kyun nahi",
    "हाँ", "हां कर दो", "जी हाँ", "ठीक है", "बिल्कुल", "कोई बात नहीं, कर दो", "कर दो ना",
    "Yes!", "YES PLEASE",
]
DENY = [
    "no", "No.", "nope", "don't", "do not pause", "not now", "stop", "cancel", "wait", "hold on",
    "never mind", "yes... no wait", "yes, actually no", "keep them running", "leave it",
    "nahi", "nahin", "nai", "mat karo", "ruko", "ruk jao", "rehne do", "abhi nahi", "haan, nahi ruko",
    "नहीं", "मत करो", "रुको", "रहने दो", "अभी नहीं", "ok wait", "sure, but wait", "no no", "nahi nahi",
    "don't pause", "okay no",
]
AMBIG = [
    "", "   ", "...", "hmm", "umm", "maybe", "not sure", "let me think", "which ones?", "what will happen?",
    "only the first one", "just the first", "sirf pehla", "shayad", "pata nahi", "how much will it save?",
    "haan but which ones?", "I don't know", "मालूम नहीं", "yes?", "okay?", "later", "kal karna", "kaun sa?", "शायद", "सिर्फ पहला",
    "band karo", "the weather is nice", "pause the first two except the lookalike",
]

@pytest.mark.parametrize("text", AFFIRM)
def test_affirm(text):
    assert classify(text).verdict == "AFFIRM", classify(text)

@pytest.mark.parametrize("text", DENY)
def test_deny(text):
    assert classify(text).verdict == "DENY", classify(text)

@pytest.mark.parametrize("text", AMBIG)
def test_ambiguous(text):
    assert classify(text).verdict == "AMBIGUOUS", classify(text)

def test_none_safe():
    assert classify(None).verdict == "AMBIGUOUS"  # type: ignore[arg-type]

def test_words_inside_other_words_do_not_match():
    # "no" inside "know"/"note", "ha" inside "happy" must not trigger.
    assert classify("I know").verdict == "AMBIGUOUS"
    assert classify("happy now").verdict == "AMBIGUOUS"
    assert classify("note that").verdict == "AMBIGUOUS"


# Reproduced AFFIRMs that were not a clear yes. Anything but AFFIRM is acceptable; a few are pinned below.
NOT_AFFIRM = [
    "absolutely not", "definitely not", "of course not", "not okay", "that's not right", "I wouldn't do it",
    "I won't approve that", "can't confirm", "never do it", "yes, hold it", "हाँ लेकिन रुकिए", "हाँ नहीँ",
    "हां, नहिं", "haan nhi", "ok noo", "did I say yes", "who said yes", "yes, only google",
    "do it for google only", "pause them but keep delhi", "sure, but just meta", "okay, do the opposite",
    # safety-critical
    "yes… no wait", "yes but not the lookalike", "haan par abhi nahi", "maybe", "shayad", "pata nahi", "hmm",
    "not now", "I'm not sure", "yes?",
    # apostrophe dropped by the transcriber, partial counts, unknown objects
    "i wont approve that", "cant confirm", "yes pause two of them", "yes pause the lookalike",
    "yes, increase by 50", "haan, nahi", "okay, nah", "sure, instead do meta", "yes except delhi",
]

@pytest.mark.parametrize("text", NOT_AFFIRM)
def test_not_affirm(text):
    assert classify(text).verdict != "AFFIRM", classify(text)

@pytest.mark.parametrize("text", [
    "absolutely not", "definitely not", "of course not", "not okay", "that's not right", "I wouldn't do it",
    "I won't approve that", "can't confirm", "never do it", "yes, hold it", "हाँ लेकिन रुकिए", "हाँ नहीँ",
    "हां, नहिं", "haan nhi", "ok noo", "Nahi nahi, kar do",
])
def test_new_negations_deny(text):
    assert classify(text).verdict == "DENY", classify(text)

@pytest.mark.parametrize("text", [
    "did I say yes", "who said yes", "yes, only google", "do it for google only", "pause them but keep delhi",
    "sure, but just meta", "okay, do the opposite", "what if it fails",
])
def test_scope_and_questions_ambiguous(text):
    assert classify(text).verdict == "AMBIGUOUS", classify(text)

def test_unrecognised_words_reason():
    a = classify("yes pause the lookalike")
    assert a.verdict == "AMBIGUOUS" and "unrecognised words: lookalike" in a.reason

MORE_AFFIRM = [
    "yes go ahead", "yes please pause them", "haan ji kar dijiye", "haan pause kar do", "theek hai kar do",
    "ok do it", "sure go ahead", "bilkul kar do", "हाँ, कर दो", "हाँ जी, बिल्कुल",
    "go ahead", "do it", "confirmed", "yes reduce it", "haan wapas chalu kar do", "yes undo it", "okay proceed",
    "haan bhai kar do", "yes yes go ahead", "yeah do it now", "ji haan", "chalo kar do", "kar do",
    "pause kar do", "yes, go ahead and pause them", "okay, do it", "haan, pause kar dijiye", "sure, please proceed",
    "yes please", "yes, do it now", "yes, cut the budget", "haan budget kam kar do", "let's do it",
    "alright go ahead", "absolutely, go ahead", "yes confirm", "theek hai pause karo", "हाँ जी कर दीजिए",
    "ठीक है, कर दो", "जी हाँ, पॉज़ कर दो", "yes, activate them", "okay, carry on", "yes sir",
    "haan ji, kar dijiye please", "yes go ahead with it", "Go-ahead, do it.", "no problem, pause them",
    "koi baat nahi, kar do",
]

@pytest.mark.parametrize("text", MORE_AFFIRM)
def test_more_affirm(text):
    assert classify(text).verdict == "AFFIRM", classify(text)


def test_devanagari_full_stop_is_punctuation():
    assert classify("हाँ, कर दो।").verdict == "AFFIRM"
    assert classify("हां, कर दो।").verdict == "AFFIRM"
    assert classify("नहीं, रहने दो।").verdict == "DENY"


def test_actually_go_ahead_is_yes():
    assert classify("Actually, go ahead and pause them.").verdict == "AFFIRM"
    assert classify("Actually no.").verdict == "DENY"


# ---------- a yes must be a yes to THIS proposal ----------

# Any number re-asks: classify() cannot check it against the proposal's count or amount.
@pytest.mark.parametrize("text", [
    "Yes, 40,000", "yes 45000", "yes, ₹45,000", "yes 45k", "yes 5", "Yes, pause two", "yes, pause all three",
    "yes, pause 3", "yes pause both", "haan teeno ko pause kar do", "haan dono pause kar do", "हाँ, तीनों को पॉज़ कर दो",
    "yes, forty thousand", "haan do ko pause kar do", "हाँ, दो को पॉज़ कर दो", "haan inme se do pause kar do",
    "do ad sets pause kar do", "yes this one", "haan ek pause kar do", "yes ५", "yes, half",
])
@pytest.mark.parametrize("action", [None, "PAUSE", "ACTIVATE", "SET_BUDGET"])
def test_numbers_reask(text, action):
    a = classify(text, action)
    # "do ad sets pause kar do" for a resume or a budget change asks for another action: that closes it instead
    assert a.verdict == "AMBIGUOUS" or (a.verdict == "DENY" and "a different request" in a.reason), a

def test_number_reason():
    a = classify("Yes, 40,000", "SET_BUDGET")
    assert a.verdict == "AMBIGUOUS" and "mentions a number" in a.reason

# "do" / "दो" in "kar do" means "do it", never "two".
@pytest.mark.parametrize("text", ["haan kar do", "pause kar do", "हाँ, कर दो", "kar do na", "haan ji, kar dijiye",
                                  "ok, do it", "please do", "हाँ, पॉज़ कर दो"])
def test_do_is_not_a_number(text):
    assert classify(text, "PAUSE").verdict == "AFFIRM", classify(text, "PAUSE")

# (reply, proposal action) → AMBIGUOUS: the reply names a different action.
MISMATCH = [
    ("Yes, activate them", "PAUSE"), ("Yes, resume them", "PAUSE"), ("yes, unpause them", "PAUSE"),
    ("yes, turn them back on", "PAUSE"), ("yes, switch them on", "PAUSE"), ("haan chalu kar do", "PAUSE"),
    ("हाँ, चालू करो", "PAUSE"), ("haan wapas chalu kar do", "PAUSE"), ("yes undo it", "PAUSE"), ("yes, start them", "PAUSE"),
    ("yes reduce it", "PAUSE"), ("yes, cut the budget", "PAUSE"), ("haan budget kam kar do", "PAUSE"),
    ("yes, pause them", "ACTIVATE"), ("haan pause kar do", "ACTIVATE"), ("haan band kar do", "ACTIVATE"),
    ("हाँ, बंद करो", "ACTIVATE"), ("yes, turn them off", "ACTIVATE"), ("yes deactivate them", "ACTIVATE"),
    ("जी हाँ, पॉज़ कर दो", "ACTIVATE"), ("yes, increase the budget", "ACTIVATE"),
    ("yes, pause them", "SET_BUDGET"), ("Yes, activate them", "SET_BUDGET"), ("haan chalu kar do", "SET_BUDGET"),
    ("yes undo it", "SET_BUDGET"),
]

@pytest.mark.parametrize("text,action", MISMATCH)
def test_different_action_reasks(text, action):
    a = classify(text, action)
    assert a.verdict == "AMBIGUOUS" and "different action" in a.reason, a

# (reply, proposal action) → AFFIRM: the action words match.
MATCH = [
    ("ok pause them", "PAUSE"), ("haan pause kar do", "PAUSE"), ("yes, go ahead and pause them", "PAUSE"),
    ("हाँ, बंद करो", "PAUSE"), ("haan band kar do", "PAUSE"), ("haan ji, band kar dijiye", "PAUSE"),
    ("yes, turn them off", "PAUSE"), ("yes, switch them off", "PAUSE"), ("haan rok do", "PAUSE"),
    ("जी हाँ, पॉज़ कर दो", "PAUSE"), ("yes, deactivate them", "PAUSE"), ("ok, carry on", "PAUSE"),
    ("Yes, activate them", "ACTIVATE"), ("Yes, resume them", "ACTIVATE"), ("haan chalu kar do", "ACTIVATE"),
    ("हाँ, चालू करो", "ACTIVATE"), ("haan wapas chalu kar do", "ACTIVATE"), ("yes undo it", "ACTIVATE"),
    ("yes, turn them back on", "ACTIVATE"), ("yes, switch them on", "ACTIVATE"), ("yes, unpause them", "ACTIVATE"),
    ("yes, start them", "ACTIVATE"), ("haan shuru kar do", "ACTIVATE"), ("yes, restart them", "ACTIVATE"),
    ("yes, change the budget", "SET_BUDGET"), ("haan budget update kar do", "SET_BUDGET"),
    ("yes, set the budget", "SET_BUDGET"), ("go ahead", "SET_BUDGET"), ("haan kar do", "SET_BUDGET"),
]

@pytest.mark.parametrize("text,action", MATCH)
def test_matching_action_affirms(text, action):
    assert classify(text, action).verdict == "AFFIRM", classify(text, action)

# Without a known direction, any budget direction word re-asks ("yes, increase it" for a cut).
@pytest.mark.parametrize("text", ["Yes, increase it", "yes reduce it", "yes, cut the budget", "haan budget kam kar do",
                                  "haan budget badha do", "yes, lower it", "yes, raise it", "हाँ, बजट कम कर दो"])
def test_budget_direction_without_direction_reasks(text):
    a = classify(text, "SET_BUDGET")
    assert a.verdict == "AMBIGUOUS" and "direction" in a.reason, a

@pytest.mark.parametrize("text", ["yes reduce it", "yes, cut the budget", "haan budget kam kar do", "yes, lower it",
                                  "haan ghatao", "हाँ, बजट कम कर दो"])
def test_budget_cut_matches_down(text):
    assert classify(text, "SET_BUDGET", direction="DOWN").verdict == "AFFIRM", classify(text, "SET_BUDGET", direction="DOWN")
    a = classify(text, "SET_BUDGET", direction="UP")
    assert a.verdict == "AMBIGUOUS" and "different action" in a.reason, a

@pytest.mark.parametrize("text", ["Yes, increase it", "haan budget badha do", "yes, raise it", "haan zyada kar do"])
def test_budget_raise_matches_up(text):
    assert classify(text, "SET_BUDGET", direction="UP").verdict == "AFFIRM", classify(text, "SET_BUDGET", direction="UP")
    a = classify(text, "SET_BUDGET", direction="DOWN")
    assert a.verdict == "AMBIGUOUS" and "different action" in a.reason, a

# Undo of an ACTIVATE is a PAUSE; undo of a budget change is a SET_BUDGET. Those accept "undo"/"wapas" only when flagged.
def test_undo_words_need_undo_flag_except_activate():
    assert classify("yes undo it", "PAUSE", undo=True).verdict == "AFFIRM"
    assert classify("haan wapas kar do", "SET_BUDGET", undo=True).verdict == "AFFIRM"
    assert classify("yes, revert it", "SET_BUDGET", undo=True).verdict == "AFFIRM"
    assert classify("yes undo it", "ACTIVATE").verdict == "AFFIRM"
    assert classify("yes undo it", "PAUSE").verdict == "AMBIGUOUS"
    # undo=True does not let the other action through
    assert classify("haan chalu kar do", "PAUSE", undo=True).verdict == "AMBIGUOUS"

# "band karo" alone stays AMBIGUOUS for a pause ("switch off" or "stop it"): only a real yes next to it affirms. For
# a resume or a budget change it asks for a different action, so it closes the proposal (DENY, 12 Dec, undo-003).
@pytest.mark.parametrize("action", [None, "PAUSE", "ACTIVATE", "SET_BUDGET"])
@pytest.mark.parametrize("text", ["band karo", "band kar do", "बंद करो", "बंद कर दो", "roko", "turn them off"])
def test_band_alone_is_not_a_yes(text, action):
    want = "DENY" if action in ("ACTIVATE", "SET_BUDGET") else "AMBIGUOUS"
    assert classify(text, action).verdict == want, classify(text, action)

def test_band_without_action_stays_ambiguous():
    assert classify("haan band kar do").verdict == "AMBIGUOUS"
    assert classify("हाँ, बंद करो").verdict == "AMBIGUOUS"

# Stop words stay DENY even when they could mean "pause".
@pytest.mark.parametrize("text", ["yes, stop them", "yes hold it", "haan ruko", "हाँ, रुको", "yes, hold off"])
def test_stop_words_still_deny_for_pause(text):
    assert classify(text, "PAUSE").verdict == "DENY", classify(text, "PAUSE")

# No action: the action words accepted before stay accepted (callers that do not pass an action do not regress).
@pytest.mark.parametrize("text", ["yes, activate them", "yes undo it", "haan wapas chalu kar do", "yes reduce it",
                                  "haan budget kam kar do", "ok pause them", "yes, cut the budget"])
def test_no_action_keeps_old_verbs(text):
    assert classify(text).verdict == "AFFIRM", classify(text)

def test_unknown_action_or_direction_raises():
    with pytest.raises(ValueError):
        classify("yes", "DELETE")
    with pytest.raises(ValueError):
        classify("yes", "SET_BUDGET", direction="SIDEWAYS")


# ---------- natural yeses ----------

NATURAL_YES = [
    "Yes, I approve", "Yes, I confirm", "Yes I'm sure", "yes im sure", "Yes, I am sure", "Yes, thank you",
    "Yes, you can", "yes we can", "haan ji, aap kar sakte ho", "yes thanks", "I approve", "I confirm",
    "yes, I can confirm", "okay, thanks", "haan, aap pause kar sakte hain", "हाँ, आप कर सकते हैं",
]

@pytest.mark.parametrize("action", [None, "PAUSE"])
@pytest.mark.parametrize("text", NATURAL_YES)
def test_natural_yes(text, action):
    assert classify(text, action).verdict == "AFFIRM", classify(text, action)

# The new filler words must not turn a no, an unsure reply or a question into a yes.
@pytest.mark.parametrize("text", [
    "I can't", "you can't", "we can not", "we cannot", "I cannot approve that", "thank you, but no",
    "no thank you", "no thanks", "thanks but no thanks", "I can't confirm", "you can't do that",
    "I don't approve",
])
def test_new_filler_negations_deny(text):
    assert classify(text).verdict == "DENY", classify(text)

@pytest.mark.parametrize("text", [
    "I'm not sure", "I am not sure", "thanks", "thank you", "you sure", "can you confirm", "are you sure",
    "can we pause them", "should I", "will it work", "can you", "you can decide", "is it okay", "do you approve",
    "I think so", "i'm", "I'm not sure we can",
])
def test_new_filler_unsure_or_question_ambiguous(text):
    assert classify(text).verdict == "AMBIGUOUS", classify(text)


# ---------- count: a number that equals the proposal's item count is a yes ----------

@pytest.mark.parametrize("text,count", [
    ("yes, pause all three", 3), ("yes, pause 3", 3), ("haan teeno pause kar do", 3), ("haan teenon ko pause kar do", 3),
    ("हाँ, तीनों को पॉज़ कर दो", 3), ("yes, all three of them", 3), ("yes three", 3), ("yes ३", 3),
    ("yes both", 2), ("yes, pause both", 2), ("haan dono pause kar do", 2), ("हाँ, दोनों को पॉज़ कर दो", 2),
    ("haan do ko pause kar do", 2), ("yes two", 2), ("yes, this one", 1), ("haan ek pause kar do", 1),
    ("yes, pause all", 3), ("haan sab pause kar do", 5), ("haan saare pause kar do", 2), ("yes pause all four", 4),
])
@pytest.mark.parametrize("action", [None, "PAUSE"])
def test_matching_count_affirms(text, count, action):
    assert classify(text, action, count=count).verdict == "AFFIRM", classify(text, action, count=count)

@pytest.mark.parametrize("text,count", [
    ("Yes, pause two", 3), ("yes 2", 3), ("yes both", 3), ("haan dono pause kar do", 3), ("haan do ko pause kar do", 3),
    ("yes, pause all three", 2), ("haan teeno pause kar do", 4), ("हाँ, तीनों को पॉज़ कर दो", 2), ("yes 5", 3),
    ("yes, pause three, no wait, two", 3), ("yes three or two", 3), ("yes, this one", 3),
])
def test_other_count_reasks(text, count):
    a = classify(text, "PAUSE", count=count)
    assert a.verdict in ("AMBIGUOUS", "DENY") and a.verdict != "AFFIRM", a
    if "no" not in text.split():
        assert a.verdict == "AMBIGUOUS" and "mentions a number" in a.reason, a

# Amounts never become a yes, whatever the count.
@pytest.mark.parametrize("text", [
    "Yes, 40,000", "yes, ₹45,000", "yes 45k", "yes 2 lakh", "yes, 3 rupees", "yes forty thousand", "haan do hazaar",
    "yes, half", "yes, double it", "yes 3 percent",
])
@pytest.mark.parametrize("count", [None, 1, 2, 3, 40, 45])
def test_amounts_always_reask(text, count):
    a = classify(text, "SET_BUDGET", count=count)
    assert a.verdict == "AMBIGUOUS", a

def test_count_none_keeps_every_number_ambiguous():
    for text in ["yes, pause all three", "yes both", "haan teeno pause kar do", "yes 3"]:
        assert classify(text, "PAUSE").verdict == "AMBIGUOUS", text

@pytest.mark.parametrize("bad", [0, -1, True, 2.0, "3"])
def test_bad_count_raises(bad):
    with pytest.raises(ValueError):
        classify("yes", "PAUSE", count=bad)
