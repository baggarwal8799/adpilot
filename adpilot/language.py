"""Which language the buyer is speaking, read from their own words, so replies and confirmation questions match it.

The Live model hears the audio itself, but it drifts: an English buyer who says "Diwali" got Hinglish questions,
and a switch mid-conversation was not followed (QA live run, 12 Dec). The server therefore reads the language of
each buyer message (typed or transcribed) and builds the yes/no question in it.

Three answers: "en" (English), "hinglish" (Hindi in Latin script, usually mixed with English marketing words) and
"hi" (Devanagari). None means the message carries no signal ("ok", "Video 07?"): the caller keeps the last one.
Campaign names and Indian context ("Diwali", "lakh", "Maharashtra") are not Hindi words and never count.
"""
from __future__ import annotations

import re
from typing import Literal

Lang = Literal["en", "hinglish", "hi"]

_DEVANAGARI_WORD = re.compile(r"[ऀ-ॿ]+")


def _word_set(text: str) -> frozenset[str]:
    return frozenset(text.split())


_WORD = re.compile(r"[a-z']+")
# Hindi function words and verbs as written in Latin script. Words that are also English ("to", "do", "me", "the",
# "band", "ab") or common in English replies ("ya") are left out, so they never make English look like Hinglish.
# "hum" is left out too: speech recognition writes it for "hmm".
_HINGLISH = _word_set("""
hai hain tha thi kya kyun kyon kyu kaise kaisa kaisi kitna kitne kitni kaun kaunsa kaunse kab kahan
kar karo karna karein kariye karte karta karti kardo krdo kijiye dijiye diya diye
nahi nahin nhi mat haan haanji hanji ji accha acha achha theek thik bilkul zaroor
mein ka ki ke ko se par aur bhi sirf bas abhi aaj kal pehle baad wala wale wali
gaya gayi gaye gira giri gire hua hui hue raha rahi rahe hoga hogi sakta sakti sakte
batao bataiye bata dikhao dikhaiye chahiye chalu wapas ruko rehne chhodo doon
aap aapka aapki aapke mujhe mera meri humara iska uska inka unka inke unke yeh woh wo ye
kuch sab saare zyada jyada kam lagbhag rupaye hazaar paisa kharch haal hafte hafta mahine din
""")
# English function words: their presence marks an English message even when it names an Indian campaign. "do" and
# action verbs ("pause", "stop", "show") are left out: Hinglish uses them as is ("pause kar do", "yes kar do").
_ENGLISH = _word_set("""
the a an is are was were be been what why how which when who where whats what's this that these those it its it's
i i'm me my we our you your yours their them they he she does did don't can could should would will shall
of in on for with from to at by about and or but not no yes yeah please
spend spent much many any anything everything something doing going happened drop dropped fall fell
before after yesterday today last week month first next than then there here just only also
""")

LANG_NAMES: dict[Lang, str] = {"en": "English", "hinglish": "Hinglish", "hi": "Hindi"}


def detect_language(text: str) -> Lang | None:
    """The language of one buyer message, or None when it gives no signal (the caller keeps the previous one).

    Any Devanagari word makes it Hindi ("hi"; Hinglish when English function words outnumber the Hindi words).
    Otherwise Hindi words against English function words: more Hindi words (a tie counts as Hindi, as in "yes kar
    do") is Hinglish, more English words is English."""
    letters = [c for c in text or "" if c.isalpha()]
    if not letters:
        return None
    words = _WORD.findall((text or "").lower().replace("’", "'"))
    hindi = sum(1 for w in words if w in _HINGLISH)
    english = sum(1 for w in words if w in _ENGLISH)
    # Every Devanagari word is a Hindi word: "the wedding sale का ROAS कल क्यों गिरा?" is Hindi, however many
    # English names and words surround it (QA live rerun, 12 Dec: under 30% Devanagari letters read as English).
    if devanagari := len(_DEVANAGARI_WORD.findall(text or "")):
        return "hi" if devanagari + hindi >= english else "hinglish"
    if not hindi and not english:
        return None
    return "hinglish" if hindi >= english else "en"
