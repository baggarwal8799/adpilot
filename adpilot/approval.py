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
  for a PAUSE, or "yes, increase it" for a budget cut, re-asks. With no yes in it, a reply asking for a different
  action ("revert the last change", "chalu karo" for a pause) or for "something else" / "instead" is a different
  request: DENY, so the proposal closes and no later yes can run it. A question or a cut-off reply still re-asks. Undo words ("undo", "wapas") match only an ACTIVATE
  or a proposal flagged ``undo=True``; budget direction words ("cut", "badha do") match a SET_BUDGET only when the
  caller says which way the budget moves (``direction``).
* For a SET_BUDGET a bare number is an amount ("haan 2 kar do" = "make it 2"); only "both"/"dono"/"all three" count.
  A sign next to a number ("3%", "₹2", "#3", "3/-") is always an amount.
* AdPilot changes ad sets only, so a yes that names a campaign ("yes, pause the campaign") re-asks.
* Shift words ("shift", "move", "transfer", "daal do", "laga do") fit only a budget shift: a SET_BUDGET whose items move
  both ways (the gate passes no direction) that is not an undo. Anywhere else they name a different action.

Typed replies can carry emojis: a negative one ("yes 👎") is a no, and any other emoji or emoticon apart from a few
plain yeses (👍 ✅ 🙏) re-asks ("sure 🙄", "ok :/"). A reply that stops mid-sentence ("yes and", "ok, pause the")
re-asks.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

Verdict = Literal["AFFIRM", "DENY", "AMBIGUOUS"]
Action = Literal["PAUSE", "ACTIVATE", "SET_BUDGET"]
Direction = Literal["UP", "DOWN"]

# "Do it" in casual Hinglish spelling: kar do / kardo / kr do / krdo / kar de / karde / kar dena / kar lo / karo / kro.
_KAR = r"ka?r ?(?:do+|de|dena|dijiye|dijie|dijiyega|lo)|ka?ro"
_KAR_DEV = r"कर (?:दो|दे|देना|दीजिए|दीजिये|दीजियेगा|लो)|करो"
# "Put it / apply it" for a budget shift: daal do / laga do. Their words are allowed only for a shift proposal.
_PUT_DO = r"(?:daal|dal|laga) (?:do|de|dijiye)|(?:डाल|लगा) (?:दो|दे|दीजिए)"

# Forms of address that may follow the Devanagari tag "ना", in either script.
_ADDR_DEV = r"यार|भाई|जी|प्लीज़|प्लीज|yaar|bhai|ji|please|pls|plz|sir|boss|bro"

# Phrases containing a negative word that actually signal agreement. Replaced by a neutral AFFIRM token.
_POSITIVE_IDIOMS = [
    r"no problems?(?! with)", r"no issues?(?! with)", r"why not",
    r"not a problem", r"no doubt", r"sure thing", r"sounds (?:good|great|fine)",
    r"koi dikkat nahi?n?", r"koi problem nahi?n?", r"kyun nahi?n?",
    r"kyu nahi?n?", r"kyon nahi?n?",
    # Hindi tag "na" softens a request ("kar do na" = "please do it"), it is not a "no".
    rf"(?:{_KAR}|kar|do|de|de do|dijiye|kijiye|haa?n?) naa?(?=(?: (?:yaar|bhai|ji|please|pls|plz|sir|boss|bro))*(?: (?:ka?r ?(?:do+|de|lo)|kardo|krdo|karde|krde))?(?: (?:yaar|bhai|ji|please|pls|plz|sir|boss|bro))*\s*$)",
    # ... only at the end of the reply (optionally before "kar do" and address words): "haan na pause karo" is
    # "yes, don't pause", so any other word after the "na" leaves it a "no".
    # (address words in either script: the Live API mixes them, "कर दो ना bhai")
    rf"(?:कर दो|करो|हाँ|हां) ना"
    rf"(?=(?: (?:{_ADDR_DEV}))*(?: कर (?:दो|दे|लो))?(?: (?:{_ADDR_DEV}))*\s*$)",
    r"कोई दिक्कत नहीं", r"कोई प्रॉब्लम नहीं", r"क्यों नहीं",
]

# Strong negative / stop signals. Any of these → DENY (after idioms are neutralised).
_DENY = [
    r"naaa",  # a drawn-out "naaa", kept apart from the softening tag "na" by _unstretch: a "no"
    r"no", r"nope", r"nah", r"nay", r"don'?t", r"dont", r"do not", r"not now", r"not yet", r"stop", r"cancel",
    r"abort", r"wait", r"hold on", r"hold off", r"hang on", r"never ?mind", r"negative", r"leave it",
    r"keep (?:them|it|those) running", r"keep running",
    # "No, leave them running" was heard as "Now, leave them running" (5 Dec matrix K02): the rest still says no.
    r"leave (?:them|those|these|it|all)(?: (?:all|three))?(?: (?:running|on|alone|be|as (?:they|it) (?:are|is)))?",
    r"let (?:them|it|those) (?:run|be)", r"keep (?:them|it|those) (?:on|going|live)", r"don'?t pause", r"skip it", r"forget it",
    r"nahi?n?", r"nai", r"na", r"naa", r"nahi?n? nahi?n?", r"mat", r"mat karo", r"mat kar", r"ruko", r"ruk jao",
    r"ruk", r"rehne do", r"rahne do", r"chhodo", r"chhod do", r"choddo", r"abhi nahi?n?", r"bilkul nahi?n?",
    r"cancel karo", r"band karo mat",
    # "let it be" / "leave it" / "wait", in any spelling, with or without the "do/de" (a tag "na" can eat it).
    r"r[ae]h?ne", r"chh?od(?:o|e|en)?", r"ja+ne d[oe]", r"mt", r"thehr\w*", r"thair\w*",
    r"रहने", r"छोड़(?:ो|ें|िए|िये)?", r"जाने दो", r"जाने दे", r"ठहर(?:ो|िए|िये|ें)?",
    r"नहीं", r"नही", r"ना", r"मत", r"रुको", r"रुक", r"रहने दो", r"छोड़ो", r"छोड़ दो", r"अभी नहीं", r"कैंसल",
    # Any negation at all ("absolutely not", "I won't approve that", "never do it") and any "hold".
    r"not", r"\w+n't", r"never", r"hold", r"no+", r"na+h+i*n?", r"nhi", r"nahin", r"nai",
    r"cannot", r"cant", r"wont", r"wouldnt", r"shouldnt", r"couldnt", r"isnt", r"arent", r"didnt", r"doesnt", r"wasnt",
    r"nahee", r"nahi?n?", r"नहीँ", r"नहिं", r"नहि", r"नही", r"रुकिए", r"रुकिये", r"रुको", r"रहने दीजिए", r"रहने दीजिये",
]

# Hesitation, uncertainty, questions back, partial scope. Any of these (with no DENY) → AMBIGUOUS.
_AMBIGUOUS = [
    # "I'll do it myself" / "let them run": the buyer keeps the action, AdPilot must not take it.
    r"(?:i|we)(?:'ll| will| can| could| ll)? (?:do|stop|handle|set|apply|change|cut|execute|turn\w*|switch\w*|undo|revert|restore|reduce|increase|decrease|lower|raise|enable|update|adjust|pause\w*|activate\w*|restart\w*|resume\w*)",
    r"let (?:\w+ ){1,3}(?:go|carry on|run|be)",
    r"(?<!you )(?<!u )can (?:go|carry) on",
    r"(?:go|carry) on with (?:the |these |those |all )*(?:ads?|adsets?|campaigns?|groups?|sets?|them|these|those)",
    r"(?:you|u) can go(?: now)?(?: (?:thanks|thank you|thx|ty|sir|ma'?am|maam|bhai|yaar|boss|bro|ji))*$",
    r"ha(?: ha)+", r"(?:ha){2,}",  # laughter
    r"ho sakt[aei](?: hai?| h)?", r"हो सकत[ाीे](?: है)?",  # "it could be" / maybe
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
    # Sarcasm: "yeah, right" means "no way" as often as "yes". ("yeah, right away" is still a yes.)
    r"(?:yeah|yea|ya|yah) right(?! (?:away|now))",
    # Hindi "ya ... ya" is "either ... or", not "yeah": "ya pause karo ya budget kam karo".
    r"ya(?: (?!ya(?![\w']))[\w']+){1,4} ya",
]

# Clear agreement.
_AFFIRM = [
    r"yes", r"yeah", r"yea", r"yep", r"yup", r"ya", r"yah", r"sure", r"of course", r"ok", r"okay", r"okey",
    r"k", r"alright", r"all right", r"right", r"correct", r"confirm(?:ed)?", r"approve(?:d)?", r"go ahead",
    r"go for it", r"do it", r"proceed", r"please do", r"absolutely", r"definitely", r"affirmative",
    r"pause (?:them|it|those|all)", r"__idiom_yes__",
    r"(?:shift|move|transfer) (?:it|the budget)",  # its words are allowed only for a budget shift
    r"haa?n?", r"haan?ji", r"han", r"haa", r"ji", r"ji haa?n?", r"jee", r"theek hai", r"thik hai", r"thik he",
    r"theek he", r"sahi hai", r"kar do", r"kardo", r"kar dijiye", r"kar dijie", r"karo", r"chalo", r"bilkul",
    r"zaroor", r"jarur", r"zarur", r"haan kar do", r"pause kar do", r"chala do",
    _KAR, _KAR_DEV, r"ho ja+y?e", r"हो जाए", r"हो जाये", _PUT_DO,
    r"हाँ", r"हां", r"हा", r"जी", r"जी हाँ", r"ठीक है", r"कर दो", r"करो", r"कर दीजिए", r"बिल्कुल", r"ज़रूर",
    r"जरूर", r"चलो", r"सही है", r"पॉज़ कर दो", r"पॉज कर दो",
    r"pakka", r"oki", r"okie", r"okies", r"hnji", r"ha+n?ji", r"th?(?:ee|i)k(?: (?:hai|he|h|hy))?", r"sahi h",
    r"jaroor", r"हाँजी", r"हांजी", r"पक्का",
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
    r"pakka", r"oki", r"okie", r"okies", r"hnji", r"ha+n?ji", r"th?(?:ee|i)k(?: (?:hai|he|h|hy))?", r"sahi h",
    r"jaroor", r"हाँजी", r"हांजी", r"पक्का",
]

# "Switch off / stop": AMBIGUOUS unless the proposal is a PAUSE and a strong yes is said with it.
_BAND = [rf"band (?:{_KAR})", rf"बंद (?:{_KAR_DEV})"]

# Action words, by what they ask for. With an action passed to classify(), a word from another group re-asks.
_WORD = r"[\w'ऀ-ॿ]+"
_ACTION_WORDS: dict[str, list[str]] = {
    "PAUSE": [r"pause[sd]?", r"pausing", r"band", r"बंद", r"off", r"ऑफ", r"rok(?:o|en|ein|iye|iyega)?",
              r"रोक(?:ो|ें|िए|िये)?", r"deactivate[sd]?", r"disable[sd]?", r"पॉज़", r"पॉज"],
    "ACTIVATE": [r"activate[sd]?", r"activating", r"resume[sd]?", r"unpause[sd]?", r"enable[sd]?",
                 r"restart(?:ed)?", r"start", r"chalu", r"chaalu", r"चालू", r"shuru", r"शुरू", r"ऑन",
                 rf"(?:turn|switch)(?: {_WORD}){{0,3}} on", r"(?<!carry )(?<!go )on", r"on ka?r\w*", r"on kro", r"on kijiye",
                 r"chala(?:o|\w* (?:do|de))?", r"chal(?:ne)? (?:do|de)", r"chal jaa?ye", r"chal jae", r"chalne",
                 r"चला(?:ओ|ना)?", r"चला (?:दो|दे)", r"चल(?:ने)? (?:दो|दे)", r"चल जाए", r"चल जाये", r"चलने"],
    # Reverting the last change. An undo of a pause is an ACTIVATE, so these always fit ACTIVATE; an undo can
    # also be a PAUSE or a budget restore, which the caller flags with undo=True.
    "UNDO": [r"undo", r"revert", r"restore", r"wapas", r"wapis", r"वापस"],
    "BUDGET": [r"budgets?", r"बजट", r"update", r"adjust", r"badal(?:o| do)?", r"badlo"],
    "DOWN": [r"reduce[sd]?", r"cut", r"lower", r"decrease[sd]?", r"kam", r"कम", r"ghata(?:o|a)?", r"घटा(?:ओ)?",
             r"half", r"halve"],
    "UP": [r"increase[sd]?", r"raise[sd]?", r"badha(?:o|a)?", r"badhao", r"बढ़ा(?:ओ)?", r"zyada", r"jyada",
           r"ज़्यादा", r"ज्यादा", r"double"],
    # Moving budget from one ad set to another: fits only a budget shift (see _action_mismatch).
    "SHIFT": [r"shift(?:ed|ing)?", r"move[sd]?", r"transfer(?:red)?", r"daal", r"dal", r"laga", r"शिफ्ट", r"ट्रांसफर",
              r"डाल", r"लगा"],
}

# Words an action adds to the allowlist (the words already allowed without an action stay allowed).
_ACTION_EXTRA_WORDS = {
    "PAUSE": "turn switch off band बंद rok roko roken rokein rokiye रोक रोको रोकें रोकिए deactivate disable ऑफ",
    "ACTIVATE": "turn switch on back start chaalu shuru शुरू ऑन activating",
    "SET_BUDGET": "update adjust badal badlo बजट",
    "UNDO": "wapis",
    "SHIFT": "shift move transfer daal dal laga शिफ्ट ट्रांसफर डाल लगा",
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
# The first pattern is a number before the verb; for a budget that is an amount ("do kar do" = "make it two").
_DO_AS_TWO = [
    # "do pause kar do" / "दो पॉज़ कर दो" = "pause TWO": a number before the verb
    r"(?<!kar )(?<!kr )(?<!de )(?<!please )(?<!pls )(?<!plz )(?<!कर )(?<!दे )(?<!chala )(?<!badha )(?<!ghata )(?<!rok )"
    r"(?<!hata )(?<!laga )(?<!चला )(?<!बढ़ा )(?<!घटा )(?<!रोक )(?:do|दो)(?= (?:pause\w*|पॉज़|पॉज|band|बंद|off|ऑफ|rok\w*|रोक\S*|ka?r|karo|kro|कर|करो|chalu|चालू|on|ऑन|start\w*|activate\w*|resume\w*|restart\w*|enable\w*|wapas|वापस|turn\w*|switch\w*|disable\w*|deactivate\w*|stop\w*|increase\w*|decrease\w*|reduce\w*|kam|कम|zyada|ज़्यादा|badha\w*|बढ़ा\S*|ghata\w*|घटा\S*|cut|undo|revert)(?![\wऀ-ॿ]))",
    r"(?<!kar )(?<!de )(?<!कर )(?<!दे )(?:do|दो) (?:ko|hi|wale|waale|wali|waali|ads?|adsets?|ad sets?|sets?|campaigns?|groups?"
    r"|को|ही|वाले|वाली|ऐड|एड)",
    r"(?:inme|unme|inmein|unmein|इनमें|उनमें) se (?:do|दो)", r"(?:inme|unme|inmein|unmein|इनमें|उनमें) से (?:do|दो)",
]

# Phrases containing a negative word that mean "I don't know", not "no". Replaced by an AMBIGUOUS token.
_UNSURE_IDIOMS = [r"(?:inko|unko|inme|unme|inmein|unmein|isme|usme) koi (?:problem|dikkat|issue) nahi?n?",
                  r"no (?:problems?|issues?) with",
                  r"chalo? koi baat nahi?n?", r"chalo? koi baat nai", r"pata nahi?n?", r"pata nai", r"malum nahi?n?", r"maloom nahi?n?", r"i don'?t know", r"dont know",
                  r"not sure", r"पता नहीं", r"मालूम नहीं"]

# Every word of an AFFIRM reply must be a yes word or a harmless action/filler word. Anything else
# ("yes, only google", "pause them but keep delhi", a name, a number with a unit) fails closed to AMBIGUOUS.
_YES_WORDS = """
yes yeah yea yep yup ya yah sure ok okay okey k alright right correct confirm confirmed approve approved
proceed absolutely definitely affirmative of course fine done good great perfect cool sounds
haan haa han ha haanji hanji haaji ji jee theek thik sahi hai he bilkul zaroor zarur jarur chalo chala
accha acha achha achchha
pakka oki okie okies hnji tik teek jaroor
हाँ हां हा हाँजी हांजी जी ठीक है सही बिल्कुल ज़रूर जरूर चलो चला अच्छा ओके यस पक्का
"""
_FILLER_WORDS = """
actually go ahead do it them these those that this the a an all both please pls plz kindly now right away then
let let's lets it's its that's thats and carry on with for please
pause activate resume unpause enable restart restore revert undo reduce increase decrease
cut lower raise change apply execute
budget budgets ad ads set sets adset adsets group groups campaign campaigns
i i'm im am you we can thank thanks
sir ma'am maam bhai yaar boss bro
h hy chal jaye jaaye jae jaldi shukriya dhanyavaad dhanyawad dhanyavad ty thx
aap sakte ho hain आप सकते हो हैं
kar karo kardo krdo kr karna kariye kijiye kijie karein karen dijiye dijie de dena dijiyega
kro karde krde karlo krlo lo
wapas chalu kam zyada jyada badha badhao badhaa ghata ghatao
abhi ab sab sabko saare sare sabhi ko inko unko isko usko inhe inhen unhe unhen ise use
ye yeh ve wo woh
कर करो करें करिए कीजिए कीजिये दो दे दें दीजिए दीजिये पॉज़ पॉज वापस चालू कम ज़्यादा ज्यादा बढ़ा बढ़ाओ घटा घटाओ
अभी अब सब सारे सभी को इन्हें इन्हे उन्हें इसे उसे इनको उनको ये वो प्लीज़ प्लीज भाई सर
यार बॉस चल लो देना दीजियेगा जाए जाये शुक्रिया धन्यवाद
"""

_WORD_BOUNDARY = r"(?<![\wऀ-ॿ]){}(?![\wऀ-ॿ])"


def _compile(patterns: list[str]) -> re.Pattern[str]:
    # NFC so Devanagari patterns match text that normalize() has put in NFC (e.g. a nukta in "ज़").
    alts = "|".join(f"(?:{unicodedata.normalize('NFC', p)})" for p in sorted(patterns, key=len, reverse=True))
    return re.compile(_WORD_BOUNDARY.format(f"(?:{alts})"), re.IGNORECASE)


_IDIOM_RE = _compile(_POSITIVE_IDIOMS)
# "koi baat nahi" / "don't worry" alone can be a polite "never mind": allowed next to a real yes ("koi baat nahi,
# kar do"), never a yes by itself.
_SOFT_IDIOMS = [r"koi baat nahi?n?", r"koi baat nai", r"don'?t worry", r"dont worry", r"chinta mat karo",
                r"tension mat lo", r"no worries", r"tension nahi?n?", r"कोई बात नहीं", r"चिंता मत करो", r"टेंशन मत लो"]
# A soft idiom needs a real "do it" next to it: "koi baat nahi, theek hai" is still "never mind, it's okay".
_DO_RE = _compile([_KAR, _KAR_DEV, r"pause\w*", r"do it", r"go ahead", r"go for it", r"proceed", r"please do",
                   r"band ka?r\w*", r"पॉज़\w*", r"पॉज\w*", r"बंद कर\w*"])
_SOFT_RE = _compile(_SOFT_IDIOMS)

# Any sentence break (. ? ! , ; : … । ॥ dashes, newline) followed by a standalone "na" / "ना": a separate "no".
_BROKEN_TAG_NA_RE = re.compile(r"(?:[^\w\sऀ-ॿ']|[।॥\t\r\n])\s*(?:na+|ना)(?![\wऀ-ॿ])", re.IGNORECASE)
_UNSURE_RE = _compile(_UNSURE_IDIOMS)
_DENY_RE = _compile(_DENY)
# "<action word> hai": a state ("pause hai", "chalu hai", "budget zyada hai"), not "do it". Built from every action word.
_STATE_ACTION_WORDS = (rf"{'|'.join(w for ws in _ACTION_WORDS.values() for w in ws)}|paused|activated|active|running|"
                       rf"pause|wapas|shuru|zyada|jyada|done|change|apply|execute|ज़्यादा|ज्यादा|वापस|शुरू|पॉज़|पॉज|चालू|"
                       rf"बंद|कम|बढ़ा|घटा|ऑन|ऑफ")
_STATE_HAI_RE = _compile([
    rf"(?:{_STATE_ACTION_WORDS}) (?:hai|hain|he|h|hy|है|हैं)",
    # reversed: "haan hai band" ("yes, it IS off"); "theek hai pause kar do" stays a yes
    rf"(?<!theek )(?<!thik )(?<!sahi )(?<!ok )(?<!ठीक )(?<!सही )(?:hai|hain|है|हैं) (?:{_STATE_ACTION_WORDS})(?! ka?r| kro| कर)"])
_AMBIG_RE = _compile(_AMBIGUOUS + _BAND)
_AMBIG_NO_BAND_RE = _compile(_AMBIGUOUS)
_AFFIRM_RE = _compile(_AFFIRM)
_STRONG_AFFIRM_RE = _compile(_STRONG_AFFIRM)
_DO_BEFORE_VERB_RE = _compile(_DO_AS_TWO[:1])
_DO_COUNTING_RE = _compile(_DO_AS_TWO[1:])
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
# Words that can only count things ("both", "dono", "teeno"): a count even for a budget, where a bare number is an
# amount.
_COLLECTIVE = frozenset(normalize("both dono donon teeno teenon charon chaaron दोनों तीनों चारों").split())
_AMOUNTS = frozenset(normalize(_AMOUNT_WORDS).split())
_NUMBERS = frozenset(_COUNTS) | _AMOUNTS
_ALLOWED = frozenset(normalize(_YES_WORDS + " " + _FILLER_WORDS).split()) - _NUMBERS | {"__idiom_yes__", "__idiom_soft__"}
# Words that describe how things are ("abhi theek hai", "I'm good", "all fine for now", "ok thanks") rather than
# asking for the change. A reply containing any of them is a yes only next to a real "do it".
_TAKE_BACK_RE = None  # set below, after _POLITE_NO_NEED_RE and _SOFT_RE


def takes_back(text: str) -> bool:
    """Words that, said after a yes, take it back: a never-mind ("koi baat nahi"), a polite "no need" ("all good",
    "I'm done"), "actually", or "it is fine as it is" ("abhi fine hai", "theek hai abhi", "we good")."""
    return _takes_back_canonical(canonical(text or ""))


def _takes_back_canonical(t: str) -> bool:
    return bool(_SOFT_RE.search(t) or _POLITE_NO_NEED_RE.search(t) or _TAKE_BACK_RE.search(t))


_POLITE_NO_NEED_RE = _compile([r"all (?:ok|okay|okey|fine|cool|done|set|good|great|perfect)",
                                r"(?:i'?m|im|i am) (?:good|fine|ok|okay|set)(?! with)",
                                r"we(?:'re| are)? (?:good|fine|ok|okay|set|done)", r"(?:i'?m|im|i am) done"])
_TAKE_BACK_RE = _compile([r"actually", r"__idiom_soft__",
    r"(?:abhi|ab|sab|sabhi|saare|sare|all|it'?s|its|that'?s|thats|wo|woh|ye|yeh|ve|we|now)"
    r"(?: \w+)? (?:fine|good|ok|okay|theek|thik|sahi|alright|cool|done|set|accha|acha|achha|achchha)",
    r"(?:fine|good|ok|okay|theek|thik|sahi|alright|cool|done|set|accha|acha|achha|achchha)(?: (?:hai|h|he))? (?:abhi|ab|sab|now|for now)",
    r"(?:अभी|अब|सब) (?:\S+ )?(?:ठीक|सही|अच्छा)", r"(?:ठीक|सही|अच्छा)(?: है)? (?:अभी|अब|सब)"])
_STATE_WORDS = frozenset(normalize("""
abhi ab now sab sabhi saare sare sabko ye yeh wo woh ve fine good set cool hain for let carry i i'm im myself
it's its that's thats actually ad ads adset adsets set sets group groups campaign campaigns budget budgets
अभी अब सब सभी सारे ये वो हैं बजट ऐड कैंपेन
""").split())
# Imperatives only: a past form or a state ("it's paused", "chalu hai", "budget badha hai") describes how things
# are, it does not ask for the change.
_VERBS = (r"cut|change|reduce|increase|decrease|lower|raise|update|adjust|apply|execute|activate|resume|unpause|"
          r"enable|restart|restore|revert|undo|disable|deactivate|pause|shift|move|transfer")
_DO_SIGNAL_RE = _compile([_KAR, _KAR_DEV, _PUT_DO, rf"(?<!the )(?<!\ba )(?<!it's )(?<!its )(?<!that's )(?<!thats )(?<!all )(?:{_VERBS})(?:s|ing)?(?! (?:hai|hain|he|h|hy)(?:\s|$))",
                          r"do it", r"go ahead", r"go for it", r"(?<!can )go on", r"proceed", r"please do",
                          r"band ka?r\w*", r"पॉज़ कर\S*", r"पॉज कर\S*", r"बंद कर\S*", r"approve\w*", r"confirm\w*",
                          r"agree\w*", r"accept\w*", r"(?<!done )with (?:it|that|this)", r"(?<!can )carry on",
                          r"(?:i'?m|im|i am) sure(?! (?:it'?s|its|that'?s|thats|it|that|this|they|all))",
                          r"set (?:the|it|them|that|this|a|new)(?!')", r"(?:you|u) can(?! go(?: now)?(?:\s|$))",
                          r"for sure", r"(?:that'?s|it'?s|thats|its) (?:right|correct)",
                          r"badha (?:do|de|dijiye)", r"badhao", r"badl(?:o|do|dijiye)", r"badal do", r"ghata(?:o| do| de)",
                          r"chalu ka?r\w*", r"ka?r sakt\w*", r"कर सकत\S*", r"बढ़ा (?:दो|दे)", r"बढ़ाओ", r"बढा (?:दो|दे)",
                          r"घटा (?:दो|दे)", r"घटाओ", r"बदल (?:दो|दे)", r"बदलो", r"चालू कर\S*"])
_EXTRA_ALLOWED = {k: frozenset(normalize(v).split()) for k, v in _ACTION_EXTRA_WORDS.items()}

# A stretched word ("haaaan", "yesss", "okk", "nooo", "jii") is folded back to the yes, no or polite word it
# stretches. Only these single words are targets, never a filler or action word ("add" must not become "ad",
# "off" must not become "of").
_STRETCH_TARGETS = frozenset(normalize("""
yes yeah yep yup ya ok okey okie oki k alright correct confirm approve proceed absolutely
definitely cool fine done good great perfect haan haa han ha haanji hanji hnji ji jee theek thik sahi bilkul
zaroor zarur jarur jaroor pakka chalo accha acha achha please pls plz thanks thank kar karo kardo krdo kr do de
no nope nah nahi nai nahin mat ruko ruk stop wait cancel
हाँ हां हा जी नहीं ना मत रुको
""").split())
_ALLOWED_OR_TARGET = _ALLOWED | _STRETCH_TARGETS


def _unstretch(w: str) -> str:
    if re.fullmatch(r"na{3,}", w):  # "naaa": never the softening tag "na" (haan na, kar do na)
        return "naaa"
    if w in _ALLOWED_OR_TARGET or w in _NUMBERS or any(c.isdigit() for c in w):
        return w
    two = re.sub(r"(.)\1{2,}", r"\1\1", w)  # "yaaar" -> "yaar", "theeek" -> "theek"
    if two in _ALLOWED_OR_TARGET:
        return two
    one = re.sub(r"(.)\1+", r"\1", w)  # "yesss" -> "yes", "okk" -> "ok", "haaaan" -> "han", "nooo" -> "no"
    return one if one in _STRETCH_TARGETS else w


def canonical(text: str) -> str:
    """normalize(), then stretched words folded back ("Haaaan!!" -> "han", "YESSS" -> "yes"). classify() judges this
    form, and the gate's lone-"haan" rule must look at the same words, so a stretched lone "haaaan" is still held."""
    return " ".join(_unstretch(w) for w in normalize(text).split())


@dataclass(frozen=True)
class Approval:
    verdict: Verdict
    reason: str
    text: str


def _shown(m: re.Match) -> str:
    """The matched words as the user said them (internal idiom markers are not shown)."""
    return {"__idiom_yes__": "an agreeing phrase", "__idiom_unsure__": "an unsure phrase",
            "__idiom_soft__": "a polite 'never mind'"}.get(m.group(0), m.group(0))


def _is_shift(action: str | None, undo: bool, direction: str | None) -> bool:
    """A budget change with no single direction (the gate's two-item shift: one ad set down, one up). Shift words
    ("shift", "move", "daal do") fit only this; an undo is not a shift."""
    return action == "SET_BUDGET" and direction is None and not undo


# "Move it all" / "sab shift kar do" on a budget move names an amount (everything), not the capped move on the card:
# re-ask (review 2, 12 Dec).
_MOVE_ALL_RE = _compile([
    r"(?:shift|move|transfer)(?:ed|ing|s)? (?:it |them |the budget |the money |over )?(?:all|everything)",
    r"(?:shift|move|transfer)(?:ed|ing|s)? (?:the )?(?:whole|entire|full) ?(?:thing|amount|budget|lot)?",
    r"(?:all|everything) (?:of )?(?:it |the budget |the money )?(?:shift|move|transfer)",
    r"(?:sab|saara|sara|saare|sare|pura|poora|poore|pure|sabhi|सब|सारा|पूरा) (?:ka sab )?(?:paisa |paise |budget )?"
    r"(?:shift|move|transfer|daal|dal|laga|शिफ्ट|डाल|लगा)",
])


def _action_mismatch(t: str, action: str, undo: bool, direction: str | None) -> Approval | None:
    """The verdict when the reply's action words do not fit the proposal, or None when they fit (or there are none).

    A reply with no yes in it that asks for a different action ("revert the last change", "chalu karo" for a pause,
    "increase it" for a cut) is a different request: DENY, so the proposal closes. Left open, a later bare "yes"
    approved the proposal the buyer had moved on from (QA live run, 12 Dec, undo-003). A yes with the wrong action
    ("yes, resume them") and a budget direction for a change that moves both ways (a shift) re-ask."""
    allowed = {"PAUSE": {"PAUSE"}, "ACTIVATE": {"ACTIVATE", "UNDO"}, "SET_BUDGET": {"BUDGET"}}[action]
    if _is_shift(action, undo, direction):
        allowed = allowed | {"SHIFT"}
    if undo:
        allowed = allowed | {"UNDO"}
    if action == "SET_BUDGET" and direction:
        allowed = allowed | {direction}
    for group, rx in _ACTION_RES.items():
        if group in allowed or not (m := rx.search(t)):
            continue
        if action == "SET_BUDGET" and group in ("UP", "DOWN") and not direction:
            return Approval("AMBIGUOUS", f"names a budget direction ('{m.group(0)}'); please say yes or no", t)
        if _STRONG_AFFIRM_RE.search(t):
            return Approval("AMBIGUOUS", f"mentions a different action ('{m.group(0)}'); please say yes or no", t)
        return Approval("DENY", f"a different request ('{m.group(0)}'): this proposal is closed, nothing changes", t)
    return None


def _number_not_count(t: str, count: int | None, budget: bool = False) -> str | None:
    """The first number in the reply that is not the proposal's item count (every number when count is None).

    budget: for a SET_BUDGET a bare number is more likely an amount than a count ("haan 2 kar do" = "make it 2"), so
    only words that can only count ("both", "dono", "teeno") or "all <n>" are counted."""
    found: list[tuple[str, int | None]] = []  # (as said, value); value None = an amount, never a count
    words = t.split()
    for i, w in enumerate(words):
        counts_items = not budget or w in _COLLECTIVE or (i > 0 and words[i - 1] == "all")
        if w in _AMOUNTS:
            found.append((w, None))
        elif w in _COUNTS:
            found.append((w, _COUNTS[w] if counts_items else None))
        elif any(c.isdigit() for c in w):
            found.append((w, int(w) if w.isdigit() and counts_items else None))  # int() reads Devanagari digits too
    found += [(m.group(0), None if budget else 2) for m in _DO_BEFORE_VERB_RE.finditer(t)]
    found += [(m.group(0), 2) for m in _DO_COUNTING_RE.finditer(t)]
    for shown, value in found:
        if count is None or value != count:
            return shown
    return None


# "Wait, what's the spend on those?" / "ruko, pehle batao...": the "wait" opens a question, it does not cancel. The
# rest must hold no other
# negative word ("wait, don't", "hold on, no") and is never a yes on its own: the proposal stays open (AMBIGUOUS).
# A yes or filler word may come first ("Haan. Wait, what's the spend?", "okay but hold on, which ones?"): speech
# recognition often joins a lone "haan" to the question said right after it (seen live on 5 Dec).
_WAIT_LEAD = (r"(?:(?:haan|han|ha|haanji|ji|yes|yeah|yep|ok|okay|hmm|hm|mm|achha|acha|accha|sure|so|and|but|par|"
              r"lekin|um|uh|theek hai|thik hai|theek|thik|__idiom_yes__) ?,? )*")
# "ruko" / "रुको" is a wait word too, and "before that / pehle / पहले" plus "tell me / batao / बताओ" may come before the
# question: "ruko, pehle batao Hair Care ka kya haal hai?" (QA live run, 12 Dec: these cancelled the proposal).
_WAIT_WORDS = (r"wait|hold on|hang on|one sec(?:ond)?|ek (?:sec|second|minute|min)|ruko|ruk jao|ruko zara|zara ruko|"
               r"रुको|रुकिए|रुकिये|रुक जाओ|ज़रा रुको|रुको ज़रा|एक (?:सेकंड|मिनट)")
_BEFORE_THAT = (r"(?:(?:but|par|lekin|पर|लेकिन) )?(?:before that|first|pehle|pahle|usse pehle|isse pehle|uske pehle|"
                r"पहले|उससे पहले|इससे पहले|उसके पहले) ")
_ASK_WORDS = (r"what|whats|what's|how|which|why|when|who|where|tell me|show me|explain|kitna|kitne|kitni|kya|kaun|"
              r"kaunsa|kaunse|kaunsi|kaise|kaisa|kab|kyun|kyon|batao|bataiye|bataao|bata|dikhao|dikhaiye|"
              r"क्या|कितना|कितने|कितनी|कौन|कौनसा|कौनसे|कैसे|कैसा|कब|क्यों|बताओ|बताइए|बताइये|बता|दिखाओ|दिखाइए")
_WAIT_THEN_QUESTION_RE = re.compile(unicodedata.normalize("NFC", (
    r"^" + _WAIT_LEAD + rf"(?:(?:{_WAIT_WORDS}) ?,? ){{1,2}}(?:a (?:sec(?:ond)?|minute) ?,? )?(?:{_BEFORE_THAT})?"
    rf"(?=(?:{_ASK_WORDS})(?![\wऀ-ॿ]))")))


# Typed replies: an emoji or emoticon can turn a yes into a no or into sarcasm ("yes 👎", "sure 🙄", "ok :/").
# Only these few read as a plain yes; a negative one is a no; any other symbol re-asks.
_POSITIVE_SYMBOLS = frozenset("👍👌✅✔☑🙏💯🆗")
_NEGATIVE_SYMBOLS = frozenset("👎❌✖✗✘✋🛑⛔🚫🙅")
_EMOTICON_RE = re.compile(r"[:;=]'?-?[(\[/\\|{@pPoOxXsS](?![\w])|;-?\)|-_-|(?<![\w])xd(?![\w])", re.IGNORECASE)
# "yes 3%", "haan ₹2", "ok #3", "3/-": the sign is dropped by normalize(), which would leave a bare count behind.
_AMOUNT_SIGN_RE = re.compile(r"[%₹$€£#]|\d\s*/-")
# "Something else" / "instead" with no yes: the buyer asks for another change, so this proposal closes (DENY), like a
# reply that names a different action. With a yes ("yes, but the other one instead") it re-asks, as a scope word.
_ELSE_RE = _compile([r"something else", r"some ?thing different", r"instead", r"rather", r"kuch aur", r"kuchh aur",
                     r"kuch or", r"doosra", r"dusra", r"doosre", r"dusre", r"(?:iski|uski|inki|unki) jagah",
                     r"कुछ और", r"दूसरा", r"दूसरे", r"(?:इसकी|उसकी|इनकी|उनकी) जगह"])
# AdPilot changes ad sets only. "Yes, pause the campaign" / "saare campaigns band kar do" asks for more than the
# proposal (every ad set in it), so it re-asks instead of pausing only the proposed ones.
_CAMPAIGN_RE = _compile([r"campaigns?", r"कैंपेन"])
# A reply that stops mid-sentence ("yes and", "ok, pause the", "yes, let's") was cut off before the part that matters.
_TRAILING_WORDS = frozenset({"and", "with", "for", "of", "the", "a", "an", "let", "let's", "lets"})


_QUESTION_WORD_RE = _compile([r"what", r"whats", r"what's", r"how", r"which", r"why", r"when", r"kya", r"kitna",
                               r"kitne", r"kaun ?s[aei]", r"kaise", r"kyun", r"क्या", r"कितना", r"कौन", r"कैसे", r"क्यों"])


def _asks_or_trails(raw: str, t: str) -> bool:
    """A question ("and the budget?", "aur budget ka kya") or a reply that stops mid-sentence ("pause kar do aur"):
    the buyer is not done, so a different action in it does not close the proposal."""
    words = t.split()
    return ("?" in raw or bool(_QUESTION_WORD_RE.search(t)) or not words or words[-1] in _TRAILING_WORDS
            or words[-1] in ("aur", "और", "then"))


def _symbols(raw: str) -> Verdict | None:
    """DENY for a negative emoji, AMBIGUOUS for any other emoji, symbol or emoticon that is not a plain yes."""
    if any(c in _NEGATIVE_SYMBOLS for c in raw):
        return "DENY"
    if any(unicodedata.category(c) == "So" and c not in _POSITIVE_SYMBOLS for c in raw) or _EMOTICON_RE.search(raw):
        return "AMBIGUOUS"
    return None


def _wait_is_more_than_a_question(t: str, rest: str, raw: str, action: Action | None, undo: bool,
                                  direction: Direction | None) -> bool:
    """After "wait, ...": a no, a different request ("... and pause that instead", "kuch aur karo"), an emoji
    verdict or another action is not just a question, so the normal rules judge it (usually a DENY) instead of
    holding the proposal open for a later bare yes (review 2, 12 Dec)."""
    if _DENY_RE.search(rest) or _ELSE_RE.search(rest) or _symbols(raw):
        return True
    # Another action in the part after the wait ("hold on" itself holds "on"). An "on" before a determiner is a
    # preposition ("what's the spend on those?"), not "turn on"; "keep them on" / "turn them back on" still count.
    rest = _ON_PREPOSITION_RE.sub(" ", rest)
    other = _action_mismatch(rest, action, undo, direction) if action is not None else None
    return other is not None and other.verdict == "DENY"


_ON_PREPOSITION_RE = re.compile(r"\bon (?=(?:those|these|them|it|that|this|the|each|every|which|what|all)\b)")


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
    raw = re.sub(r"[？؟⁉⁈‽]", "?", text or "")  # full-width / Arabic-Urdu / interrobang question marks
    t = canonical(raw)
    if not t or not re.search(r"[a-zऀ-ॿ]", t):
        return Approval("AMBIGUOUS", "empty or unintelligible reply", raw)
    t = _UNSURE_RE.sub(" __idiom_unsure__ ", t)
    t = _SOFT_RE.sub(" __idiom_soft__ ", t)
    if "__idiom_soft__" in t and (not t.strip().startswith("__idiom_soft__") or not _DO_RE.search(t)):
        # After the yes it takes the yes back ("kar do. actually koi baat nahi"); without a "do it" it is "never mind".
        return Approval("AMBIGUOUS", "a polite 'never mind' next to the yes: please confirm with yes or no", raw)
    t = _IDIOM_RE.sub(" __idiom_yes__ ", t)
    if (q := _WAIT_THEN_QUESTION_RE.match(t.strip())) and not _wait_is_more_than_a_question(
            t, t.strip()[q.end():], raw, action, undo, direction):
        return Approval("AMBIGUOUS", "a question first ('wait, what's...?'): answer it, the proposal stays open", raw)
    if m := _DENY_RE.search(t):
        return Approval("DENY", f"negative or stop word: '{_shown(m)}'", raw)
    if sym := _symbols(raw):
        return Approval(sym, "an emoji or emoticon that is not a plain yes: please confirm with yes or no", raw)
    # "Kar do? Na." / "haan, na": a "na" after a sentence break is a separate "no", not the softening tag.
    if _BROKEN_TAG_NA_RE.search(raw):
        return Approval("AMBIGUOUS", "a yes followed by a separate 'na': please confirm with yes or no", raw)
    if action is not None and (other := _action_mismatch(t, action, undo, direction)):
        # A question about something else ("and the budget?") or a reply cut off mid-sentence holds, never closes.
        held = other.verdict == "DENY" and _asks_or_trails(raw, t)
        return Approval("AMBIGUOUS", f"mentions a different action, as a question: {other.reason}", raw) if held \
            else Approval(other.verdict, other.reason, raw)
    if (m := _ELSE_RE.search(t)) and not _STRONG_AFFIRM_RE.search(t) and not _asks_or_trails(raw, t):
        return Approval("DENY", f"a different request ('{m.group(0)}'): this proposal is closed, nothing changes", raw)
    if m := _CAMPAIGN_RE.search(t):
        return Approval("AMBIGUOUS", f"names a campaign ('{m.group(0)}'), the proposal changes ad sets: please confirm",
                        raw)
    if _AMOUNT_SIGN_RE.search(raw):
        return Approval("AMBIGUOUS", "mentions an amount (%, ₹, #, /-): please confirm with yes or no", raw)
    if _is_shift(action, undo, direction) and (m := _MOVE_ALL_RE.search(t)):
        return Approval("AMBIGUOUS", f"asks to move everything ('{_shown(m)}'), the move is capped: please confirm "
                        "with yes or no", raw)
    if bad := _number_not_count(t, count, budget=action == "SET_BUDGET"):
        return Approval("AMBIGUOUS", f"mentions a number ('{bad}'); please confirm with yes or no", raw)
    # "band karo" is "switch it off" only when it answers a PAUSE together with a real yes ("haan, band kar do").
    ambig_re = _AMBIG_NO_BAND_RE if action == "PAUSE" and _STRONG_AFFIRM_RE.search(t) else _AMBIG_RE
    if m := ambig_re.search(t):
        return Approval("AMBIGUOUS", f"hesitation, question or partial approval: '{_shown(m)}'", raw)
    if m := _STATE_HAI_RE.search(t):
        return Approval("AMBIGUOUS", f"says how things are ('{_shown(m)}'), not 'do it': please confirm", raw)
    do = _DO_SIGNAL_RE.search(t)
    if (m := _POLITE_NO_NEED_RE.search(t)) and (not do or m.start() > do.start()):
        return Approval("AMBIGUOUS", f"sounds like a polite 'no need' ('{_shown(m)}'): please confirm", raw)
    if do and _takes_back_canonical(t[do.end():]):
        return Approval("AMBIGUOUS", "something after the yes takes it back: please confirm", raw)
    if re.search(r"\bactually\b", t) and not t.strip().startswith("actually"):
        return Approval("AMBIGUOUS", "'actually' in the middle of the reply: please confirm", raw)
    if (state := set(t.split()) & _STATE_WORDS) and not _DO_SIGNAL_RE.search(t):
        return Approval("AMBIGUOUS", f"says how things are ('{sorted(state)[0]}'), not 'do it': please confirm", raw)
    if t.split()[-1] in _TRAILING_WORDS or t.endswith(" and then"):
        return Approval("AMBIGUOUS", "the reply stops mid-sentence: please confirm with yes or no", raw)
    # A question mark anywhere, unless a later sentence ends the reply ("Is it safe? Yes, do it."). "ok?!" and
    # "haan?!" are questions: the "!" only adds surprise.
    if "?" in raw and (not re.search(r"[.!]\s*$", raw.strip()) or re.search(r"\?[\s.!]*$", raw)):
        return Approval("AMBIGUOUS", "reply is a question", raw)
    allowed = _ALLOWED
    if action is not None:
        allowed = allowed | _EXTRA_ALLOWED[action]
        if action == "ACTIVATE" or undo:
            allowed = allowed | _EXTRA_ALLOWED["UNDO"]
        if _is_shift(action, undo, direction):
            allowed = allowed | _EXTRA_ALLOWED["SHIFT"]
    # Any number still here equals the proposal's count (_number_not_count returned on every other one).
    unknown = [w for w in t.split() if w not in allowed and w not in _COUNTS and not w.isdigit()]
    if unknown:
        return Approval("AMBIGUOUS", f"unrecognised words: {', '.join(dict.fromkeys(unknown))}", raw)
    if _AFFIRM_RE.search(t):
        return Approval("AFFIRM", "clear agreement", raw)
    return Approval("AMBIGUOUS", "no clear yes or no", raw)
