"""Classify a user's reply to "Shall I do X?" as AFFIRM, DENY or AMBIGUOUS.

This decides whether money-moving actions run, so it is deliberately deterministic (no model call) and
conservative:

* DENY beats AFFIRM. "Yes... no wait" is a DENY. In doubt, nothing happens and the agent asks again.
* AMBIGUOUS covers hesitation ("maybe", "shayad"), questions back ("haan but which ones?"), partial approval
  ("only the first one", "sirf pehla"), and empty/noise transcripts. The agent must re-ask, never act.
* Fails closed: a reply is AFFIRM only if it contains a yes AND every word in it is a known yes word or a
  harmless action/filler word ("haan pause kar do", "yes go ahead"). Any negation ("absolutely not",
  "I won't approve that"), any scope word ("yes, only google", "pause them but keep delhi") or any word the
  classifier does not know makes it DENY or AMBIGUOUS.
* Works on English, Hindi in Devanagari, and romanised Hindi/Hinglish, because the Live API transcribes
  Hindi speech in either script.

Phrases where a negative word does NOT mean "no" are neutralised first: "no problem", "koi baat nahi",
"why not", "don't worry", "kyun nahi". These are common ways of saying yes in Indian English and Hinglish.

A yes must be a yes to THIS proposal, so two more things fail closed to AMBIGUOUS:

* Any number (digits, "two", "teen", "दोनों", "both"): "yes, 40,000" for a ₹45,000 proposal, or "pause two" for
  three ad sets, is not a yes to what was proposed. When the caller passes the proposal's item ``count``, a count
  that equals it is accepted ("yes, pause all three", "haan teeno pause kar do", "both" for two); any other count,
  and every amount (rupees, lakh, 45k, 40,000), re-asks.
* When the caller passes the proposal's ``action``, an action word in the reply must match it. "Yes, activate them"
  for a PAUSE, or "yes, increase it" for a budget cut, re-asks. Undo words ("undo", "wapas") match only an ACTIVATE
  or a proposal flagged ``undo=True``; budget direction words ("cut", "badha do") match a SET_BUDGET only when the
  caller says which way the budget moves (``direction``).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

Verdict = Literal["AFFIRM", "DENY", "AMBIGUOUS"]
Action = Literal["PAUSE", "ACTIVATE", "SET_BUDGET"]
Direction = Literal["UP", "DOWN"]

# Phrases containing a negative word that actually signal agreement. Replaced by a neutral AFFIRM token.
_POSITIVE_IDIOMS = [
    r"no problem", r"no problems", r"no issues?", r"no worries", r"why not", r"don'?t worry",
    r"dont worry", r"not a problem", r"no doubt",
    r"koi baat nahi?n?", r"koi baat nai", r"koi dikkat nahi?n?", r"koi problem nahi?n?", r"kyun nahi?n?",
    r"kyu nahi?n?", r"kyon nahi?n?", r"chinta mat karo", r"tension mat lo", r"tension nahi?n?",
    # Hindi tag "na" softens a request ("kar do na" = "please do it"), it is not a "no".
    r"(?:kar|karo|kardo|kar do|do|de|de do|dijiye|kijiye|pause kar do|haa?n?) naa?",
    r"कर दो ना", r"करो ना", r"हाँ ना", r"हां ना",
    r"कोई बात नहीं", r"कोई दिक्कत नहीं", r"कोई प्रॉब्लम नहीं", r"क्यों नहीं", r"चिंता मत करो", r"टेंशन मत लो",
]

# Strong negative / stop signals. Any of these → DENY (after idioms are neutralised).
_DENY = [
    r"no", r"nope", r"nah", r"nay", r"don'?t", r"dont", r"do not", r"not now", r"not yet", r"stop", r"cancel",
    r"abort", r"wait", r"hold on", r"hold off", r"hang on", r"never ?mind", r"negative", r"leave it",
    r"keep (?:them|it|those) running", r"keep running", r"don'?t pause", r"skip it", r"forget it",
    r"nahi?n?", r"nai", r"na", r"naa", r"nahi?n? nahi?n?", r"mat", r"mat karo", r"mat kar", r"ruko", r"ruk jao",
    r"ruk", r"rehne do", r"rahne do", r"chhodo", r"chhod do", r"choddo", r"abhi nahi?n?", r"bilkul nahi?n?",
    r"cancel karo", r"band karo mat",
    r"नहीं", r"नही", r"ना", r"मत", r"रुको", r"रुक", r"रहने दो", r"छोड़ो", r"छोड़ दो", r"अभी नहीं", r"कैंसल",
    # Any negation at all ("absolutely not", "I won't approve that", "never do it") and any "hold".
    r"not", r"\w+n't", r"never", r"hold", r"no+", r"na+h+i*n?", r"nhi", r"nahin", r"nai",
    r"cannot", r"cant", r"wont", r"wouldnt", r"shouldnt", r"couldnt", r"isnt", r"arent", r"didnt", r"doesnt", r"wasnt",
    r"nahee", r"nahi?n?", r"नहीँ", r"नहिं", r"नहि", r"नही", r"रुकिए", r"रुकिये", r"रुको", r"रहने दीजिए", r"रहने दीजिये",
]

# Hesitation, uncertainty, questions back, partial scope. Any of these (with no DENY) → AMBIGUOUS.
_AMBIGUOUS = [
    r"__idiom_unsure__", r"maybe", r"perhaps", r"not sure", r"i'?m not sure", r"let me think", r"i think so", r"hmm+", r"umm+",
    r"uh+", r"which (?:one|ones)", r"what (?:if|about|will)", r"how much", r"are you sure", r"is it safe",
    r"only (?:the )?(?:first|second|third|last|one|two)", r"just (?:the )?(?:first|second|third|one|two)",
    r"except", r"but not", r"one of them", r"some of them", r"later", r"tomorrow", r"in a bit",
    r"shayad", r"sayad", r"pata nahi?n?", r"sochna", r"soch(?:ta|ti|te)", r"sirf", r"bas (?:pehla|pehle|ek|do)",
    # A question asked back by inverting subject and verb, even when the transcript drops the "?":
    # "can you confirm", "you sure", "should I".
    r"(?:can|could|will|would|should|shall|do|did|does|are|have|may) (?:you|we|i|u)", r"(?:you|u) sure",
    r"(?:is|will|does|did) (?:it|that|this)",
    r"kaun ?s[ae]", r"kitna", r"kya", r"baad me(?:in)?", r"kal karna", r"thoda ruk",
    r"शायद", r"पता नहीं", r"सोच", r"सिर्फ", r"कौन सा", r"कौनसा", r"कितना", r"क्या", r"बाद में",
    # Scope words: a yes to part of the proposal, or to something else, is not a yes to the proposal.
    r"only", r"just", r"but", r"lekin", r"par", r"magar", r"instead", r"keep", r"except", r"opposite",
    r"did i", r"who said", r"what if", r"(?<!all )(?:one|two|three|four|five|\d+) of (?:them|these|those)",
    r"लेकिन", r"पर", r"मगर", r"बस",
]

# Clear agreement.
_AFFIRM = [
    r"yes", r"yeah", r"yea", r"yep", r"yup", r"ya", r"yah", r"sure", r"of course", r"ok", r"okay", r"okey",
    r"k", r"alright", r"all right", r"right", r"correct", r"confirm(?:ed)?", r"approve(?:d)?", r"go ahead",
    r"go for it", r"do it", r"proceed", r"please do", r"absolutely", r"definitely", r"affirmative",
    r"pause (?:them|it|those|all)", r"__idiom_yes__",
    r"haa?n?", r"haan?ji", r"han", r"haa", r"ji", r"ji haa?n?", r"jee", r"theek hai", r"thik hai", r"thik he",
    r"theek he", r"sahi hai", r"kar do", r"kardo", r"kar dijiye", r"kar dijie", r"karo", r"chalo", r"bilkul",
    r"zaroor", r"jarur", r"zarur", r"haan kar do", r"pause kar do", r"chala do",
    r"हाँ", r"हां", r"हा", r"जी", r"जी हाँ", r"ठीक है", r"कर दो", r"करो", r"कर दीजिए", r"बिल्कुल", r"ज़रूर",
    r"जरूर", r"चलो", r"सही है", r"पॉज़ कर दो", r"पॉज कर दो",
]

# A yes on its own, not just a verb ending ("kar do", "karo") or a call to action ("chalo"). "band karo" means both
# "switch it off" and "stop (it / talking)", so for a PAUSE it counts only next to one of these.
_STRONG_AFFIRM = [
    r"yes", r"yeah", r"yea", r"yep", r"yup", r"ya", r"yah", r"sure", r"of course", r"ok", r"okay", r"okey",
    r"k", r"alright", r"all right", r"right", r"correct", r"confirm(?:ed)?", r"approve(?:d)?", r"go ahead",
    r"go for it", r"do it", r"proceed", r"please do", r"absolutely", r"definitely", r"affirmative", r"__idiom_yes__",
    r"haa?n?", r"haan?ji", r"han", r"haa", r"ji", r"ji haa?n?", r"jee", r"theek hai", r"thik hai", r"thik he",
    r"theek he", r"sahi hai", r"bilkul", r"zaroor", r"jarur", r"zarur",
    r"हाँ", r"हां", r"हा", r"जी", r"जी हाँ", r"ठीक है", r"बिल्कुल", r"ज़रूर", r"जरूर", r"सही है",
]

# "Switch off / stop": AMBIGUOUS unless the proposal is a PAUSE and a strong yes is said with it.
_BAND = [r"band karo", r"band kar do", r"बंद करो", r"बंद कर दो"]

# Action words, by what they ask for. With an action passed to classify(), a word from another group re-asks.
_WORD = r"[\w'ऀ-ॿ]+"
_ACTION_WORDS: dict[str, list[str]] = {
    "PAUSE": [r"pause[sd]?", r"pausing", r"band", r"बंद", r"off", r"ऑफ", r"rok(?:o|en|ein|iye|iyega)?",
              r"रोक(?:ो|ें|िए|िये)?", r"deactivate[sd]?", r"disable[sd]?", r"पॉज़", r"पॉज"],
    "ACTIVATE": [r"activate[sd]?", r"activating", r"resume[sd]?", r"unpause[sd]?", r"enable[sd]?",
                 r"restart(?:ed)?", r"start", r"chalu", r"chaalu", r"चालू", r"shuru", r"शुरू", r"ऑन",
                 rf"(?:turn|switch)(?: {_WORD}){{0,3}} on", r"on kar\w*", r"on kijiye"],
    # Reverting the last change. An undo of a pause is an ACTIVATE, so these always fit ACTIVATE; an undo can
    # also be a PAUSE or a budget restore, which the caller flags with undo=True.
    "UNDO": [r"undo", r"revert", r"restore", r"wapas", r"wapis", r"वापस"],
    "BUDGET": [r"budgets?", r"बजट", r"update", r"adjust", r"badal(?:o| do)?", r"badlo"],
    "DOWN": [r"reduce[sd]?", r"cut", r"lower", r"decrease[sd]?", r"kam", r"कम", r"ghata(?:o|a)?", r"घटा(?:ओ)?",
             r"half", r"halve"],
    "UP": [r"increase[sd]?", r"raise[sd]?", r"badha(?:o|a)?", r"badhao", r"बढ़ा(?:ओ)?", r"zyada", r"jyada",
           r"ज़्यादा", r"ज्यादा", r"double"],
}

# Words an action adds to the allowlist (the words already allowed without an action stay allowed).
_ACTION_EXTRA_WORDS = {
    "PAUSE": "turn switch off band बंद rok roko roken rokein rokiye रोक रोको रोकें रोकिए deactivate disable ऑफ",
    "ACTIVATE": "turn switch on back start chaalu shuru शुरू ऑन activating",
    "SET_BUDGET": "update adjust badal badlo बजट",
    "UNDO": "wapis",
}

# Counts: accepted when they equal the proposal's item count (classify(count=...)), otherwise re-asked.
# "do"/"दो" alone ("kar do" = "do it") is never a number; see _DO_AS_TWO.
_COUNT_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "both": 2,
    "ek": 1, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6, "chhah": 6, "cheh": 6, "saat": 7,
    "aath": 8, "nau": 9, "das": 10, "bees": 20, "pachas": 50,
    "dono": 2, "donon": 2, "teeno": 3, "teenon": 3, "charon": 4, "chaaron": 4,
    "एक": 1, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छः": 6, "सात": 7, "आठ": 8, "नौ": 9, "दस": 10,
    "बीस": 20, "पचास": 50, "दोनों": 2, "तीनों": 3, "चारों": 4,
}
# Amounts and multipliers: always re-asked, a count can never make them a yes. So is any word mixing digits and
# letters ("45k").
_AMOUNT_WORDS = """
hundred hundreds thousand thousands million lakh lakhs lac lacs crore crores half double twice triple dozen
percent rupee rupees rs inr sau hazaar hazar hajar hajaar karod aadha adha dugna
सौ हज़ार हजार लाख करोड़ आधा दुगना
"""
# "do" / "दो" IS "two" (a count) when it counts things: "do ko pause karo", "do ad sets", "inme se do".
_DO_AS_TWO = [
    r"(?<!kar )(?<!de )(?<!कर )(?<!दे )(?:do|दो) (?:ko|hi|wale|waale|wali|waali|ads?|adsets?|ad sets?|campaigns?|groups?"
    r"|को|ही|वाले|वाली|ऐड|एड)",
    r"(?:inme|unme|inmein|unmein|इनमें|उनमें) se (?:do|दो)", r"(?:inme|unme|inmein|unmein|इनमें|उनमें) से (?:do|दो)",
]

# Phrases containing a negative word that mean "I don't know", not "no". Replaced by an AMBIGUOUS token.
_UNSURE_IDIOMS = [r"pata nahi?n?", r"pata nai", r"malum nahi?n?", r"maloom nahi?n?", r"i don'?t know", r"dont know",
                  r"not sure", r"पता नहीं", r"मालूम नहीं"]

# Every word of an AFFIRM reply must be a yes word or a harmless action/filler word. Anything else
# ("yes, only google", "pause them but keep delhi", a name, a number with a unit) fails closed to AMBIGUOUS.
_YES_WORDS = """
yes yeah yea yep yup ya yah sure ok okay okey k alright right correct confirm confirmed approve approved
proceed absolutely definitely affirmative of course fine done good great perfect cool sounds
haan haa han ha haanji hanji haaji ji jee theek thik sahi hai he bilkul zaroor zarur jarur chalo chala
accha acha achha achchha
हाँ हां हा हाँजी जी ठीक है सही बिल्कुल ज़रूर जरूर चलो चला अच्छा ओके यस
"""
_FILLER_WORDS = """
actually go ahead do it them these those that this the a an all both please pls plz kindly now right away then
let let's lets it's its that's thats and carry on with for please
pause paused activate activated resume unpause enable restart restore revert undo reduce increase decrease
cut lower raise change apply execute
budget budgets ad ads set sets adset adsets group groups campaign campaigns
i i'm im am you we can thank thanks
sir ma'am maam bhai yaar boss bro
aap sakte sakti sakta ho hain आप सकते सकती सकता हो हैं
kar karo kardo krdo kr karna kariye kijiye kijie karein karen dijiye dijie de dena dijiyega
wapas chalu kam zyada jyada badha badhao badhaa ghata ghatao
abhi ab sab sabko saare sare sabhi ko inko unko isko usko inhe inhen unhe unhen ise use
ye yeh ve wo woh
कर करो करें करिए कीजिए कीजिये दो दे दें दीजिए दीजिये पॉज़ पॉज वापस चालू कम ज़्यादा ज्यादा बढ़ा बढ़ाओ घटा घटाओ
अभी अब सब सारे सभी को इन्हें इन्हे उन्हें इसे उसे इनको उनको ये वो प्लीज़ प्लीज भाई सर
"""

_WORD_BOUNDARY = r"(?<![\wऀ-ॿ]){}(?![\wऀ-ॿ])"


def _compile(patterns: list[str]) -> re.Pattern[str]:
    # NFC so Devanagari patterns match text that normalize() has put in NFC (e.g. a nukta in "ज़").
    alts = "|".join(f"(?:{unicodedata.normalize('NFC', p)})" for p in sorted(patterns, key=len, reverse=True))
    return re.compile(_WORD_BOUNDARY.format(f"(?:{alts})"), re.IGNORECASE)


_IDIOM_RE = _compile(_POSITIVE_IDIOMS)
_UNSURE_RE = _compile(_UNSURE_IDIOMS)
_DENY_RE = _compile(_DENY)
_AMBIG_RE = _compile(_AMBIGUOUS + _BAND)
_AMBIG_NO_BAND_RE = _compile(_AMBIGUOUS)
_AFFIRM_RE = _compile(_AFFIRM)
_STRONG_AFFIRM_RE = _compile(_STRONG_AFFIRM)
_DO_AS_TWO_RE = _compile(_DO_AS_TWO)
_ACTION_RES = {group: _compile(words) for group, words in _ACTION_WORDS.items()}
_ACTIONS = ("PAUSE", "ACTIVATE", "SET_BUDGET")


def normalize(text: str) -> str:
    """Lower-case, unify quotes, drop punctuation except apostrophes, collapse spaces. Keeps Devanagari."""
    t = unicodedata.normalize("NFC", text or "")
    t = t.replace("’", "'").replace("‘", "'").replace("`", "'").lower()
    t = t.replace("।", " ").replace("॥", " ")  # Devanagari full stops are punctuation, not letters
    t = re.sub(r"[^\wऀ-ॿ' ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


_COUNTS = {normalize(w): n for w, n in _COUNT_WORDS.items()}
_AMOUNTS = frozenset(normalize(_AMOUNT_WORDS).split())
_NUMBERS = frozenset(_COUNTS) | _AMOUNTS
_ALLOWED = frozenset(normalize(_YES_WORDS + " " + _FILLER_WORDS).split()) - _NUMBERS | {"__idiom_yes__"}
_EXTRA_ALLOWED = {k: frozenset(normalize(v).split()) for k, v in _ACTION_EXTRA_WORDS.items()}


@dataclass(frozen=True)
class Approval:
    verdict: Verdict
    reason: str
    text: str


def _shown(m: re.Match) -> str:
    """The matched words as the user said them (internal idiom markers are not shown)."""
    return {"__idiom_yes__": "an agreeing phrase", "__idiom_unsure__": "an unsure phrase"}.get(m.group(0), m.group(0))


def _action_mismatch(t: str, action: str, undo: bool, direction: str | None) -> str | None:
    """Why the reply's action words do not fit the proposal, or None when they fit (or there are none)."""
    allowed = {"PAUSE": {"PAUSE"}, "ACTIVATE": {"ACTIVATE", "UNDO"}, "SET_BUDGET": {"BUDGET"}}[action]
    if undo:
        allowed = allowed | {"UNDO"}
    if action == "SET_BUDGET" and direction:
        allowed = allowed | {direction}
    for group, rx in _ACTION_RES.items():
        if group in allowed or not (m := rx.search(t)):
            continue
        if action == "SET_BUDGET" and group in ("UP", "DOWN") and not direction:
            return f"names a budget direction ('{m.group(0)}'); please say yes or no"
        return f"mentions a different action ('{m.group(0)}'); please say yes or no"
    return None


def _number_not_count(t: str, count: int | None) -> str | None:
    """The first number in the reply that is not the proposal's item count (every number when count is None)."""
    found: list[tuple[str, int | None]] = []  # (as said, value); value None = an amount, never a count
    for w in t.split():
        if w in _AMOUNTS:
            found.append((w, None))
        elif w in _COUNTS:
            found.append((w, _COUNTS[w]))
        elif any(c.isdigit() for c in w):
            found.append((w, int(w) if w.isdigit() else None))  # int() reads Devanagari digits too
    found += [(m.group(0), 2) for m in _DO_AS_TWO_RE.finditer(t)]
    for shown, value in found:
        if count is None or value != count:
            return shown
    return None


def classify(text: str, action: Action | None = None, *, undo: bool = False,
             direction: Direction | None = None, count: int | None = None) -> Approval:
    """Classify one user reply to a pending proposal. Pure and deterministic.

    action: the proposal's action ("PAUSE", "ACTIVATE", "SET_BUDGET"). When given, every action word in the reply
        must fit it ("yes, activate them" re-asks for a PAUSE). None keeps the old behaviour: any of the action
        words accepted before is accepted.
    undo: the proposal reverses the last change, so "undo" / "wapas" fit it whatever its action. They always fit
        an ACTIVATE.
    direction: for a SET_BUDGET, "DOWN" or "UP" when every item moves that way. Then "cut"/"kam" (DOWN) or
        "increase"/"badha" (UP) fit and the other way re-asks. Without it, any direction word re-asks.
    count: how many items (ad sets, campaigns) the proposal changes. A number in the reply that equals it is
        accepted ("yes, pause all three", "teeno", "both" for 2); any other number re-asks. Amounts ("40,000",
        "2 lakh", "45k", "rupees") always re-ask. None: every number re-asks.
    """
    if action is not None and action not in _ACTIONS:
        raise ValueError(f"unknown action {action!r}; expected one of {_ACTIONS}")
    if direction is not None and direction not in ("UP", "DOWN"):
        raise ValueError(f"unknown direction {direction!r}; expected 'UP' or 'DOWN'")
    if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 1):
        raise ValueError(f"count must be a positive int or None, not {count!r}")
    raw = text or ""
    t = normalize(raw)
    if not t or not re.search(r"[a-zऀ-ॿ]", t):
        return Approval("AMBIGUOUS", "empty or unintelligible reply", raw)
    t = _UNSURE_RE.sub(" __idiom_unsure__ ", t)
    t = _IDIOM_RE.sub(" __idiom_yes__ ", t)
    if m := _DENY_RE.search(t):
        return Approval("DENY", f"negative or stop word: '{_shown(m)}'", raw)
    if action is not None and (why := _action_mismatch(t, action, undo, direction)):
        return Approval("AMBIGUOUS", why, raw)
    if bad := _number_not_count(t, count):
        return Approval("AMBIGUOUS", f"mentions a number ('{bad}'); please confirm with yes or no", raw)
    # "band karo" is "switch it off" only when it answers a PAUSE together with a real yes ("haan, band kar do").
    ambig_re = _AMBIG_NO_BAND_RE if action == "PAUSE" and _STRONG_AFFIRM_RE.search(t) else _AMBIG_RE
    if m := ambig_re.search(t):
        return Approval("AMBIGUOUS", f"hesitation, question or partial approval: '{_shown(m)}'", raw)
    if "?" in raw and not re.search(r"[.!]\s*$", raw.strip()):
        return Approval("AMBIGUOUS", "reply is a question", raw)
    allowed = _ALLOWED
    if action is not None:
        allowed = allowed | _EXTRA_ALLOWED[action]
        if action == "ACTIVATE" or undo:
            allowed = allowed | _EXTRA_ALLOWED["UNDO"]
    # Any number still here equals the proposal's count (_number_not_count returned on every other one).
    unknown = [w for w in t.split() if w not in allowed and w not in _COUNTS and not w.isdigit()]
    if unknown:
        return Approval("AMBIGUOUS", f"unrecognised words: {', '.join(dict.fromkeys(unknown))}", raw)
    if _AFFIRM_RE.search(t):
        return Approval("AFFIRM", "clear agreement", raw)
    return Approval("AMBIGUOUS", "no clear yes or no", raw)
