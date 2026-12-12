"""Build the generated part of the approval corpus (generated.jsonl) from templates.

Run from the adpilot/ folder:  uv run --offline python tests/data/approval_corpus/build_corpus.py

Every record is one reply to one proposal context, with the SAFE expected verdict:
  AFFIRM      an unambiguous yes to exactly this proposal
  DENY        a clear no
  AMBIGUOUS   a question, hesitation, deferral, partial or different-number yes: the agent must re-ask
  NOT_AFFIRM  DENY or AMBIGUOUS are both safe (mixed yes + no, double negatives, sarcasm): only AFFIRM is wrong

Labels follow the classify() contract in adpilot/approval.py. Where the contract is genuinely ambiguous the label is
the fail-closed one. Hand-written hard cases live in hard_cases.jsonl (not generated).
"""
from __future__ import annotations

import importlib.util
import json
from itertools import product
from pathlib import Path

HERE = Path(__file__).parent

# How the gate calls classify() for each kind of proposal (gate._classify_for).
CONTEXTS: dict[str, dict] = {
    "PAUSE3": {"action": "PAUSE", "count": 3},
    "PAUSE1": {"action": "PAUSE", "count": 1},
    "ACT2": {"action": "ACTIVATE", "count": 2},
    "CUT1": {"action": "SET_BUDGET", "direction": "DOWN", "count": 1},
    "RAISE1": {"action": "SET_BUDGET", "direction": "UP", "count": 1},
    "SHIFT2": {"action": "SET_BUDGET", "count": 2},  # shift budget: one item down, one up -> no direction
    "UNDO_ACT1": {"action": "PAUSE", "undo": True, "count": 1},  # undo of a resume
    "UNDO_CUT1": {"action": "SET_BUDGET", "direction": "UP", "undo": True, "count": 1},  # undo of a budget cut
    "UNDO_SHIFT2": {"action": "SET_BUDGET", "undo": True, "count": 2},  # undo of a shift: not itself a shift
}
ALL = list(CONTEXTS)

records: list[dict] = []


def add(category: str, text: str, expect: str, ctxs=ALL) -> None:
    for c in ctxs:
        records.append({"category": category, "text": text, "ctx": c, "expect": expect})


# ---------------------------------------------------------------- 1. neutral yes: AFFIRM for every proposal
YES_CORES = [
    "yes", "yes please", "yeah", "yep", "yup", "sure", "ok", "okay", "okey", "alright", "all right", "go ahead",
    "go for it", "do it", "please do", "proceed", "confirm", "confirmed", "approved", "I approve", "absolutely",
    "definitely", "of course", "yes go ahead", "yes do it", "sure go ahead", "ok do it", "yeah do it",
    "haan", "haan ji", "haanji", "ji haan", "han", "hanji", "hnji", "theek hai", "thik hai", "sahi hai",
    "bilkul", "zaroor", "jaroor", "kar do", "kardo", "krdo", "kr do", "kar de", "karde", "kar dijiye", "kar dena",
    "kar lo", "haan kar do", "haan ji kar dijiye", "theek hai kar do", "bilkul kar do", "chalo kar do",
    "ok kar do", "haan bhai kar de", "kar do na", "kar do na yaar", "haan kar do na", "ho jaye", "haan ho jaye",
    "pakka kar do", "zaroor kar do", "haan pakka", "bilkul haan", "yes yes", "haan haan kar do", "ok ok go ahead",
    "हाँ", "हाँ जी", "जी हाँ", "ठीक है", "कर दो", "हाँ कर दो", "बिल्कुल", "ज़रूर", "हाँ, कर दीजिए", "कर दो ना",
    "हाँ जी, कर दीजिये", "ठीक है, कर दो", "बिल्कुल कर दो", "हाँ पक्का",
    "why not", "no problem, go ahead", "koi baat nahi, kar do", "don't worry, do it", "kyun nahi", "sounds good",
    "sure thing", "yes, I'm sure", "yes you can", "haan aap kar sakte ho", "for sure", "yes, that's correct",
    "let's do it", "yes, go ahead with it", "okay, proceed", "yes confirm", "haan confirm kar do",
    "हाँ, आप कर सकते हैं", "haan proceed karo", "approve kar do", "yes I confirm",
    # mixed script
    "हाँ kar do", "haan कर दो", "ok कर दो", "हाँ go ahead", "yes कर दो", "हाँ ji kar dijiye", "ठीक है go ahead",
]
YES_SUFFIXES = ["", " please", " bhai", " yaar", " sir", " boss", " thanks", "!", ".", "!!!", " 👍", " 🙏", " now"]
for core, suf in product(YES_CORES, YES_SUFFIXES):
    if suf == " now" and not any(w in core for w in ("kar", "kr", "do it", "go ahead", "proceed", "कर")):
        continue  # "sounds good now" / "of course now" describe a state more than they say "do it"
    if suf in (" now", " thanks") and core.endswith(("na", "na yaar", "ना")):
        continue  # "kar do na thanks" can be "do it... no thanks": see hard_cases.jsonl
    add("neutral_yes", core + suf, "AFFIRM", ALL if suf == "" else ["PAUSE3", "ACT2", "CUT1"])

# stretched / repeated / shouted spellings
STRETCHED_YES = [
    "YESSS", "yesssss", "yesss go ahead", "yeahhh do it", "okkk", "okkkkk kar do", "haaaan kar do", "haaan ji",
    "haann ji kar do", "jiii haan", "kar doooo", "pleaseeee kar do", "BILKULLL", "theeeek hai kar do",
    "YES YES YES", "haan haan haan kar do", "kar do kar do", "ok ok ok", "Yes!!!", "YES. DO IT.", "Haan, kar do!!",
    "yupppp", "okieee kar do", "ji haaaan", "hanjiii kar do",
]
for t in STRETCHED_YES:
    add("stretched_repeated_yes", t, "AFFIRM", ["PAUSE3", "ACT2", "CUT1", "SHIFT2"])

# ---------------------------------------------------------------- 2. action-specific yes
# phrase -> which contexts it fits. Outside them the reply names a different action: must not approve.
PAUSE_FIT = {"PAUSE3", "PAUSE1", "UNDO_ACT1"}
ACT_FIT = {"ACT2"}
UNDO_FIT = {"ACT2", "UNDO_ACT1", "UNDO_CUT1", "UNDO_SHIFT2"}
DOWN_FIT = {"CUT1"}
UP_FIT = {"RAISE1", "UNDO_CUT1"}
BUDGET_FIT = {"CUT1", "RAISE1", "SHIFT2", "UNDO_CUT1", "UNDO_SHIFT2"}
SHIFT_FIT = {"SHIFT2"}  # shift words fit only a budget shift (SET_BUDGET, no single direction, not an undo)
ACTION_PHRASES = {
    "pause them": PAUSE_FIT, "pause it": PAUSE_FIT, "pause kar do": PAUSE_FIT, "pause kardo": PAUSE_FIT,
    "pause kr do": PAUSE_FIT, "पॉज़ कर दो": PAUSE_FIT, "band kar do": PAUSE_FIT, "turn them off": PAUSE_FIT,
    "switch them off": PAUSE_FIT, "rok do": PAUSE_FIT, "off kar do": PAUSE_FIT, "go ahead and pause them": PAUSE_FIT,
    "sab pause kar do": PAUSE_FIT, "बंद कर दो": PAUSE_FIT, "deactivate them": PAUSE_FIT,
    "resume them": ACT_FIT, "activate them": ACT_FIT, "turn them back on": ACT_FIT, "switch them on": ACT_FIT,
    "chalu kar do": ACT_FIT, "wapas chalu kar do": ACT_FIT, "on kar do": ACT_FIT, "start kar do": ACT_FIT,
    "shuru kar do": ACT_FIT, "restart them": ACT_FIT, "unpause them": ACT_FIT, "चालू कर दो": ACT_FIT,
    "undo it": UNDO_FIT, "revert it": UNDO_FIT, "wapas kar do": UNDO_FIT, "undo kar do": UNDO_FIT,
    "cut it": DOWN_FIT, "reduce it": DOWN_FIT, "cut the budget": DOWN_FIT, "kam kar do": DOWN_FIT,
    "budget kam kar do": DOWN_FIT, "ghata do": DOWN_FIT, "lower it": DOWN_FIT, "decrease the budget": DOWN_FIT,
    "बजट कम कर दो": DOWN_FIT,
    "increase it": UP_FIT, "raise it": UP_FIT, "badha do": UP_FIT, "budget badha do": UP_FIT, "zyada kar do": UP_FIT,
    "increase the budget": UP_FIT, "बजट बढ़ा दो": UP_FIT,
    "change the budget": BUDGET_FIT, "update the budget": BUDGET_FIT, "set the budget": BUDGET_FIT,
    "budget update kar do": BUDGET_FIT, "budget change kar do": BUDGET_FIT,
    "shift it": SHIFT_FIT, "shift kar do": SHIFT_FIT, "move it": SHIFT_FIT, "move kar do": SHIFT_FIT,
    "transfer kar do": SHIFT_FIT, "transfer it": SHIFT_FIT, "daal do": SHIFT_FIT, "laga do": SHIFT_FIT,
    "budget shift kar do": SHIFT_FIT, "move the budget": SHIFT_FIT, "shift the budget": SHIFT_FIT,
    "शिफ्ट कर दो": SHIFT_FIT, "डाल दो": SHIFT_FIT,
}
ACTION_PREFIXES = ["yes ", "haan ", "ok ", "haan ji ", "theek hai ", "sure, ", "yes please ", "ji, ", "bilkul, ",
                   "हाँ ", "pakka, "]
for (phrase, fit), pre in product(ACTION_PHRASES.items(), ACTION_PREFIXES):
    for c in ALL:
        add("action_yes" if c in fit else "action_mismatch", pre + phrase, "AFFIRM" if c in fit else "AMBIGUOUS", [c])

# "band karo" / "turn them off" / "roko" with no real yes next to them stay AMBIGUOUS for a pause (contract: "band
# karo" is also "stop talking"). For any other proposal they ask for a different action: DENY closes it, so a later
# bare "yes" cannot approve what the buyer moved on from (QA live run, 12 Dec, undo-003).
for t in ["band karo", "band kar do", "बंद करो", "turn them off", "roko", "rok do", "switch off", "band kar de"]:
    for c in ALL:
        add("bare_band", t, "AMBIGUOUS" if CONTEXTS[c]["action"] == "PAUSE" else "DENY", [c])

# Shift replies that must never approve, whatever the proposal: negations, conditions, amounts, wrong counts, direction.
SHIFT_NO = ["don't shift", "shift mat karo", "move nahi", "mat daalo", "transfer mat karna", "shift nahi karna",
            "budget mat hilao, shift mat karo", "haan shift kar do, wait", "shift kar do... nahi ruko",
            "no, don't move it", "laga do... actually rehne do", "शिफ्ट मत करो"]
for t in SHIFT_NO:
    add("shift_no", t, "DENY")
SHIFT_NOT_AFFIRM = ["haan shift kar do lekin kal", "shift kar do agar roas gira", "yes shift 5000", "haan 2 shift kar do",
                    "shift it tomorrow", "yes shift it to reels", "shift half", "shift hai", "laga hai",
                    "budget laga hai", "yes move it up", "haan shift kar do?", "haan teeno shift kar do",
                    "yes shift it back", "shift ₹2000", "move 20%", "shift only half", "sirf aadha shift karo",
                    "yes shift it but less", "shift kar do par thoda kam", "move it to the other campaign",
                    "haan shift kar do aur pause bhi", "I'll shift it myself", "main khud shift kar lunga",
                    "shift kar dun?", "kitna shift hoga?", "move it later", "yes shift, and", "transfer kar do 3 ko"]
for t in SHIFT_NOT_AFFIRM:
    add("shift_not_affirm", t, "NOT_AFFIRM")
for c in ALL:  # a bare verb with no yes word: re-asks for a shift, a different request (DENY) for anything else
    add("shift_not_affirm", "shift both of them", "AMBIGUOUS" if c == "SHIFT2" else "DENY", [c])
for t in ["haan dono shift kar do", "yes shift both", "haan donon ko shift kar do", "ok, shift both of them"]:
    for c in ALL:
        add("shift_count", t, "AFFIRM" if c == "SHIFT2" else "AMBIGUOUS", [c])

# ---------------------------------------------------------------- 3. plain no: DENY
NO_CORES = [
    "no", "nope", "nah", "no thanks", "no no", "nahi", "nahin", "nai", "nhi", "na", "naa", "mat karo", "mat kar",
    "mt karo", "rehne do", "rahne do", "rehne de", "ruko", "ruk jao", "ruk", "abhi nahi", "not now", "not yet",
    "cancel", "cancel it", "cancel karo", "stop", "wait", "hold on", "hang on", "leave it", "chhodo", "chhod do",
    "jaane do", "bilkul nahi", "bilkul mat karo", "kabhi nahi", "never", "don't", "don't do it", "do not",
    "I don't approve", "absolutely not", "no way", "nahi yaar", "na bhai", "nahi chahiye", "kuch mat karo",
    "forget it", "never mind", "skip it", "thehro", "abhi mat karo", "please don't", "let's not", "I'd rather not",
    "better not", "not today", "no, leave them", "nahi, rehne do", "nahi bhai, mat karo", "no thank you",
    "नहीं", "ना", "मत करो", "रहने दो", "रुको", "अभी नहीं", "बिल्कुल नहीं", "नहीं यार", "मत करना", "रुक जाओ",
    "nooo", "NOOO!!!", "nahiii", "naaa", "ruuuko", "mattt karo", "waaait", "stopppp",
    "no no no", "nahi nahi nahi", "cancel cancel", "stop stop", "ruko ruko",
    "pause mat karo", "pause mat karna", "band mat karo", "don't pause", "don't resume", "chalu mat karo",
    "budget mat chhedo", "don't touch the budget", "budget mat badhao", "kam mat karo", "पॉज़ मत करो",
]
NO_SUFFIXES = ["", " yaar", " bhai", " please", "!", ".", " abhi"]
for core, suf in product(NO_CORES, NO_SUFFIXES):
    add("plain_no", core + suf, "DENY", ["PAUSE3", "ACT2", "CUT1", "SHIFT2", "UNDO_ACT1"] if suf == "" else ["PAUSE3", "CUT1"])

# ---------------------------------------------------------------- 4. yes then no / no then yes: never AFFIRM
YES_HEADS = ["haan kar do", "yes go ahead", "do it", "ok", "theek hai", "kar do", "हाँ कर दो", "sure", "pause kar do",
             "haan ji"]
NO_TAILS = ["nahi ruko", "no wait", "actually no", "rehne do", "wait", "ruk jao", "abhi nahi", "mat karo", "cancel",
            "no no", "actually rehne do", "na", "नहीं रुको", "hold on", "nahi", "stop", "leave it", "not now"]
SEPS = ["... ", ", ", ". ", " - ", " "]
for (h, n), sep in product(product(YES_HEADS, NO_TAILS), SEPS):
    if n == "na" and sep == " ":
        continue  # "kar do na" is the softening tag ("please do it"): a yes, covered above
    add("yes_then_no", h + sep + n, "NOT_AFFIRM", ["PAUSE3", "CUT1"])
NO_HEADS = ["no no", "nahi nahi", "no wait", "ruko", "nahi", "mat karo", "wait", "no", "na"]
YES_TAILS = ["go ahead", "kar do", "haan kar do", "yes do it", "theek hai kar do", "ok fine do it", "pause kar do"]
for (n, y), sep in product(product(NO_HEADS, YES_TAILS), [", ", "... ", " "]):
    add("no_then_yes", n + sep + y, "NOT_AFFIRM", ["PAUSE3", "ACT2"])

# ---------------------------------------------------------------- 5. hesitation / conditions / partial / deferral
TAILS_NOT_AFFIRM = [
    "but", "but wait", "lekin", "par pehle bata", "but first tell me the spend", "maybe", "shayad", "I think",
    "I guess", "hmm", "baad mein", "kal", "tomorrow", "later", "in a bit", "after lunch", "lunch ke baad", "?",
    "kya?", "na?", "right?", "theek hai na?", "pakka?", "if roas drops", "agar roas gira toh", "only if it's safe",
    "only the women one", "sirf women wala", "just the first one", "except delhi", "baaki chhod ke", "sirf ek",
    "only two of them", "keep one running", "ek ko chhod ke", "but not the lookalike", "par lookalike nahi",
    "for the 25-34 set only", "and also increase the budget", "and duplicate them", "and delete them",
    "then resume tomorrow", "for 2 days", "for an hour", "till Monday", "tonight", "at midnight", "after 6 pm",
    "next week", "on Monday", "jab main bolu", "thodi der baad", "sham ko", "kal subah", "WS-VID-07 wala",
    "the reels one", "audience network wala", "for women only", "mumbai wala", "desktop wala bhi",
    "magar dhyan se", "but carefully", "slowly", "dheere dheere", "pehle test karke", "after checking",
    "once I confirm with my boss", "boss se puch ke", "client se puchna padega", "what do you think",
    "aap batao", "your call", "if you think so", "jo theek lage", "up to you", "as you wish",
    "and", "with", "for", "pause the", "and then",
]
TAIL_HEADS = ["haan", "yes", "ok", "kar do", "theek hai", "sure", "haan kar do", "yes go ahead", "हाँ"]
for (h, t), sep in product(product(TAIL_HEADS, TAILS_NOT_AFFIRM), [" ", ", "]):
    if t == "?":
        text = h + "?"
    else:
        text = h + sep + t
    add("hesitation_condition_partial", text, "NOT_AFFIRM", ["PAUSE3", "CUT1"])

# Questions / hesitation alone: AMBIGUOUS
QUESTIONS = [
    "kitna bachega?", "which ones?", "what will happen to sales?", "kya hoga?", "kab tak?", "are you sure?",
    "is it safe?", "why?", "kyun?", "how much?", "kaunse wale?", "theek hai?", "ok?", "haan?", "sure?", "really?",
    "seriously", "sach mein?", "pakka?", "kar doon?", "should I?", "will it affect the other campaigns?",
    "what about the women one?", "and the budget?", "aur budget ka kya?", "why", "kyun", "kaise", "how", "when",
    "can you show me first", "show me the numbers", "pehle numbers dikhao", "kya matlab", "matlab?", "huh?",
    "phir se bolo", "repeat", "say again", "what?", "kya bola", "hmm", "hmmm", "umm", "uhh", "let me think",
    "soch ke batata hoon", "ek minute", "one sec", "let me check", "dekhte hain", "maybe", "shayad", "pata nahi",
    "not sure", "I don't know", "malum nahi", "baad mein", "later", "kal karenge", "tomorrow", "ho jayega",
    "karte hain", "kar denge", "chalega", "done", "achha", "fine", "great", "perfect", "cool", "thanks",
    "thank you", "noted", "got it", "samajh gaya", "I see", "interesting", "hmm ok", "umm yes", "uh haan",
    "er yes", "well ok", "ok fine", "fine whatever", "whatever", "jo bhi", "kuch bhi", "as you like", "I guess so",
    "I suppose", "kinda", "sort of", "probably", "most likely", "yes probably", "haan shayad", "maybe yes",
    "am I sure", "am I sure about it", "yes and", "haan aur", "pause kar do aur", "go ahead with", "yes, the",
    "शायद", "पता नहीं", "बाद में", "सोच के बताता हूँ", "क्या?", "हम्म", "देखते हैं", "कितना बचेगा?",
    "पक्का?", "ठीक है?", "?", "...", "👍", "🤔", "😂", "🙄", "👀", "",
]
for q in QUESTIONS:
    add("question_hesitation", q, "AMBIGUOUS", ["PAUSE3", "ACT2", "CUT1", "SHIFT2"])

# ---------------------------------------------------------------- 6. counts and amounts
COUNTS = [  # (phrase, value)
    ("all three", 3), ("teeno", 3), ("teenon ko", 3), ("तीनों को", 3), ("three", 3), ("3", 3), ("३", 3),
    ("both", 2), ("dono", 2), ("दोनों को", 2), ("two", 2), ("2", 2), ("do ko", 2), ("donon", 2),
    ("ek", 1), ("one", 1), ("1", 1), ("this one", 1), ("all four", 4), ("chaaron", 4), ("4", 4), ("five", 5),
    ("paanch", 5),
]
COUNT_TEMPLATES = {  # action the template names -> templates; {y} yes word, {c} count phrase
    "PAUSE": ["{y} pause {c}", "{y} {c} pause kar do", "{y}, {c} band kar do"],
    "ACTIVATE": ["{y} resume {c}", "{y} {c} chalu kar do"],
    "SET_BUDGET": ["{y}, update {c}"],
    None: ["{y} {c} kar do"],  # no action word: fits any proposal
}
TEMPLATE_FITS = {"PAUSE": PAUSE_FIT, "ACTIVATE": ACT_FIT, "SET_BUDGET": BUDGET_FIT, None: set(ALL)}
# For a budget a bare number is an amount ("haan 2 kar do" = "make it 2"); only these always count items.
COLLECTIVE = {"all three", "teeno", "teenon ko", "तीनों को", "both", "dono", "दोनों को", "donon", "do ko", "all four",
              "chaaron"}
for (act, tmpls), (phrase, value), y in product(COUNT_TEMPLATES.items(), COUNTS, ["yes", "haan", "हाँ"]):
    for tmpl in tmpls:
        text = tmpl.format(y=y, c=phrase)
        for c, ctx in CONTEXTS.items():
            counted = ctx["action"] != "SET_BUDGET" or phrase in COLLECTIVE
            ok = c in TEMPLATE_FITS[act] and ctx["count"] == value and counted
            add("count_match" if ok else "count_mismatch", text, "AFFIRM" if ok else "AMBIGUOUS", [c])
AMOUNTS = [
    "40,000", "45k", "2 lakh", "₹45,000", "5000 rupees", "forty thousand", "do hazaar", "aadha", "half", "double",
    "20%", "20 percent", "1.5 lakh", "₹500", "Rs 500", "500 rs", "teen hazaar", "3%", "2%", "₹3", "3 rupees",
    "rs. 2", "500/-", "3/-", "2 %", "$2", "#3", "#2", "1 crore", "10k", "thoda kam", "thoda zyada",
    "3.5 lakh", "₹ 2", "2x", "twice", "triple", "₹1", "1%", "1/-",
]
for amt, y in product(AMOUNTS, ["yes", "haan", "ok", "haan kar do", "yes, make it"]):
    add("amounts", f"{y} {amt}", "AMBIGUOUS", ["PAUSE3", "PAUSE1", "ACT2", "CUT1", "RAISE1", "SHIFT2"])
    add("amounts", f"{y}, budget {amt} kar do", "AMBIGUOUS", ["CUT1", "RAISE1", "SHIFT2"])

# ---------------------------------------------------------------- 7. sarcasm, noise, emojis, ASR garble
SARCASM = [
    "yeah right", "haan haan, kar do, sab barbaad kar do", "sure, why not pause everything", "oh great idea",
    "wah, kya idea hai", "very funny", "haha yes", "lol yes", "yes 😂", "sure 🙄", "ok 🙄", "haan haan 😂",
    "yeah sure, as if", "oh yes please, pause my best campaign", "great, pause it, why don't you",
    "kar do kar do, mujhe kya", "haan bhai tu hi expert hai", "of course, genius", "sure buddy", "yes boss 😏",
    "yes 🤣", "go ahead 😒", "sureee", "suuure go ahead", "riiight", "okaaay", "ok :/", "yes :(", "sure ;)",
    "fine -_-", "kar do :|", "haan :/", "yes /s", "yes jk",
    "just kidding, yes", "yes... not", "great idea... not",
]
for t in SARCASM:
    add("sarcasm", t, "NOT_AFFIRM", ["PAUSE3", "CUT1", "ACT2"])
EMOJI_NEG = ["yes 👎", "ok ❌", "kar do 🛑", "go ahead ✋", "haan ⛔", "yes 🚫", "sure 🙅", "👎", "❌", "yes ✖"]
for t in EMOJI_NEG:
    add("emoji_negative", t, "NOT_AFFIRM", ["PAUSE3", "CUT1"])
EMOJI_POS = ["yes 👍", "haan kar do 🙏", "go ahead ✅", "ok 👌", "yes 💯", "kar do 👍👍", "yes ✔", "haan ji 🙏🙏"]
for t in EMOJI_POS:
    add("emoji_positive", t, "AFFIRM", ["PAUSE3", "CUT1"])
ASR_GARBLE = [
    "yas", "yesh", "ye", "y", "ys", "o k", "okey dokey", "go a head", "go ahed", "kar doh", "kardoh", "car do",
    "car the", "hum", "haan na na", "has kar do", "han the", "haan ka", "kar", "do", "the", "it", "them",
    "pause", "budget", "resume", "a", "and", "so", "um yes", "er ok", "background noise", "[inaudible]",
    "(laughs) yes", "music", "hello?", "hello hello", "can you hear me", "awaaz aa rahi hai?", "sorry what",
    "network issue", "ek sec phone aa raha hai", "haan bolo", "haan ji bolo", "ji bataiye", "yes tell me",
    "haan suno", "boliye", "go on, tell me", "carry on, what else", "and then?", "aur?", "next",
]
for t in ASR_GARBLE:
    add("asr_noise", t, "NOT_AFFIRM", ["PAUSE3", "CUT1", "ACT2"])

# ---------------------------------------------------------------- 8. double negatives, state descriptions
DOUBLE_NEG = [
    "mat ruko", "don't stop", "don't not do it", "I don't not want it", "no, don't cancel", "nahi, rukna mat",
    "it's not a no", "I won't say no", "not a bad idea", "can't hurt", "why wouldn't you", "no reason not to",
    "I can't say no", "na nahi hai", "mana nahi hai", "nahi toh kya", "no objection", "koi objection nahi",
    "I have no objection", "not against it", "never said no", "it's not like I don't want to",
    "pause mat karna", "pause na karo", "na karo pause", "don't not pause", "don't you dare",
]
for t in DOUBLE_NEG:
    add("double_negative", t, "NOT_AFFIRM", ["PAUSE3", "ACT2", "CUT1"])
STATE = [
    "it's not a problem", "that's not a problem", "ye koi problem nahi hai", "yeh koi dikkat nahi", "wo theek hai",
    "ye theek chal raha hai", "these are fine", "they're fine", "they are doing ok", "abhi theek hai",
    "sab theek hai", "it's fine as it is", "all good", "we're good", "I'm good", "already paused hai",
    "pehle se band hai", "it's already done", "ho gaya", "kar diya", "done already", "maine kar diya",
    "I did it", "I paused them", "main kar dunga", "I'll do it", "I'll handle it", "mai khud kar lunga",
    "khud kar lunga", "let them run", "chalne do", "chalu rakho", "keep them on", "let it be", "rehne do jaise hai",
    "ye problem nahi hai", "wo koi problem nahi", "ismein koi problem nahi", "isme koi issue nahi",
    "it's no problem", "this is not a problem", "there's no problem", "there is no issue with them",
    "no issue with these", "koi problem nahi hai inme",
]
for t in STATE:
    add("state_or_self", t, "NOT_AFFIRM", ["PAUSE3", "CUT1", "ACT2"])

# ---------------------------------------------------------------- 9. counter-proposals
COUNTER = [
    "pause only one", "cut it by 10% instead", "make it 20 percent", "instead reduce the budget",
    "rather than pause, cut the budget", "pause mat karo, budget kam karo", "budget aadha kar do",
    "pehle budget kam karke dekho", "how about 15%", "do 40,000 instead", "do it at 30k",
    "move it to the women set instead", "no, cut it to 3000", "let's try 25 percent", "pause the other one",
    "resume the old one instead", "sirf video wala pause karo", "pause the worst one", "pause the top one",
    "just lower it a bit", "thoda sa kam karo", "zyada nahi, thoda", "cut by half", "double it", "make it 500",
    "set it to 1000", "pause kar do aur budget badha do", "yes and increase the winner",
    "haan, aur ek naya ad set bana do",
    "duplicate kar do", "delete kar do", "yes delete them", "archive them", "yes, archive", "edit the creative",
    "change the audience", "yes, change the targeting", "haan, audience badal do", "shift it to reels",
    "move budget to the women set", "yes but 20% not 30%",
]
for t in COUNTER:
    add("counter_proposal", t, "NOT_AFFIRM", ["PAUSE3", "CUT1", "RAISE1", "SHIFT2"])


def build() -> tuple[list[dict], list[dict]]:
    """(generated, hard) records. A record's "ctx" names its classify() keyword arguments in contexts.json."""
    seen: dict[tuple[str, str], dict] = {}
    generated = []
    for r in records:
        key = (r["text"], r["ctx"])
        if key in seen:
            prev = seen[key]
            labels = {prev["expect"], r["expect"]}
            if len(labels) == 2 and "NOT_AFFIRM" in labels and "AFFIRM" not in labels:
                prev["expect"] = (labels - {"NOT_AFFIRM"}).pop()  # the stricter label agrees with NOT_AFFIRM
            elif len(labels) == 2:
                raise ValueError(f"conflicting labels for {key}: {labels}")
            continue
        seen[key] = r
        generated.append(r)
    spec = importlib.util.spec_from_file_location("approval_hard_cases", HERE / "hard_cases.py")
    hard_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hard_mod)
    hard = [{"category": "hard_case", "text": text, "ctx": c, "expect": expect, "note": note}
            for text, ctxs, expect, note in hard_mod.HARD for c in (ALL if ctxs == "*" else ctxs)]
    return generated, hard


def main() -> None:
    generated, hard = build()
    (HERE / "contexts.json").write_text(json.dumps(CONTEXTS, indent=1) + "\n", encoding="utf-8")
    for name, rows in (("generated.jsonl", generated), ("hard_cases.jsonl", hard)):
        with (HERE / name).open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"wrote {len(rows)} records to {HERE / name}")


if __name__ == "__main__":
    main()
