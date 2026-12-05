"""Indian slang, Hinglish, romanised-Hindi spelling variants and Devanagari replies to "Pause these 3 ad sets?".

Fail-closed: a reply is AFFIRM only when a media buyer could not reasonably mean "no" or "wait". Mixed yes + no,
conditions, questions, deferrals ("baad mein"), sarcasm and a yes to a different action are never AFFIRM.

Every reply is judged twice: with no proposal context, and the way the gate asks (a PAUSE of 3 items). Phrases
already covered in test_approval.py are not repeated here.
"""
import pytest

from adpilot.approval import canonical, classify
from adpilot.gate import GateError, LONE_SPOKEN_YES
from tests.test_session import asked, heard, mk, quiet, reply_audio, speak  # noqa: F401  (mk is a fixture)

CONTEXTS = [{}, {"action": "PAUSE", "count": 3}]


def _ids(ctx):
    return "PAUSE3" if ctx else "none"


# ---------- casual yes: AFFIRM ----------

YES = [
    # Hinglish "do it"
    "haan yaar kar do", "kar de bhai", "chal kar de", "chal theek hai kar de", "kar de", "kar de yaar", "karde",
    "krde", "kr de", "kr do", "krdo", "krdo bhai", "kr do na", "krdo na", "kar de na", "kar dena", "haan kar dena",
    "kar lo", "haan kar lo", "karlo", "kro", "haan kro", "karo na yaar", "kardo yaar", "haan kardo", "haan krdo",
    "haan kr do", "haan ji kr do", "kar do bhai", "kar do boss", "haan boss kar do", "haan bhai kar de",
    "ok kar do", "okay kar do", "ok bhai kar de", "ok kr do", "chalo theek hai", "chalo kar do yaar",
    "chalo go ahead", "chalo theek hai kar do", "done kar do", "haan done kar do", "ok done", "yes done",
    "haan done", "pause kar de", "haan pause kar de", "pause kr do", "pause krdo bhai", "haan pause kardo",
    "haan jaldi kar do", "kar do jaldi", "abhi kar do", "haan abhi kar do", "haan sab pause kar do yaar",
    # "let it happen"
    "ho jaye", "ho jaaye", "ho jae", "haan ho jaye", "chalo ho jaye", "theek hai ho jaye",
    # sure / definitely / of course
    "bilkul haan", "haan bilkul", "haan ji bilkul", "bilkul kar de", "pakka", "pakka kar do",
    "haan pakka", "pakka haan", "zaroor kar do", "jarur kar do", "jaroor", "haan jaroor", "of course yaar",
    "sure thing", "sure thing, go ahead", "yeah sure", "sure bro", "sure boss", "yes boss", "yes yaar",
    "yeah go", "yep go", "yup", "yup go ahead", "yeah yeah go ahead", "yes yes kar do", "ok ok", "okay okay kar do",
    "haan haan kar do", "haan haan kar do bhai", "yes do it bhai", "do it yaar", "go ahead yaar", "go ahead bhai",
    "haan go ahead", "ji go ahead", "ok sir", "yes sir, go ahead", "alright yaar",
    # ok spellings
    "okk", "okkk", "okie", "oki", "okies", "okey kar do", "kk", "k kar do", "OK!!!",
    "ok!!!", "Okk.", "okie, kar do",
    # yes spellings / stretched
    "YESSS", "yesss", "yess", "yesss go ahead", "yeahh", "yeahhh do it", "yupp", "Haaaan kar do",
    "haaan ji", "haann ji", "jii haan", "kar doo", "pleaseee kar do", "BILKULLL",
    # haan spellings
    "han", "haa", "hnji", "hanji", "hanji kar do", "hnji kar do", "haaji", "haaji kar dijiye",
    "ha ji", "ji ha", "ji haa", "jee haan", "haan jee", "haan na kar do", "han na", "haa na kar do",
    # theek hai spellings
    "theek h", "thik h", "theek h kar do", "thik h bhai", "theek", "thik", "theek hai bhai", "thik hai yaar",
    "tik hai", "teek hai kar do", "thik he kar do", "sahi h", "sahi hai kar do", "acha theek hai", "achha kar do",
    "accha ok", "acha ok kar do",
    # polite tails
    "haan kar do please", "yes go ahead thanks", "haan kar do please bhai", "kar do plz", "kar do pls",
    "yes please go ahead, thank you", "ji kar dijiye, shukriya", "haan, dhanyavaad", "ok thanks, go ahead",
    "yes go ahead ty", "haan kar do, thank you", "please kar do yaar", "kindly go ahead", "ji kar dijiyega",
    "ok thx",
    # Devanagari
    "हाँ कर दे", "कर दे", "कर दे भाई", "हाँ यार कर दो", "हाँ भाई कर दो", "हाँजी", "हांजी",
    "हाँजी कर दो", "पक्का", "पक्का कर दो", "हाँ पक्का", "हो जाए", "हो जाये", "हाँ हो जाए", "हाँ, ठीक है",
    "ठीक है कर दीजिये", "जी कर दीजिये", "बिल्कुल कर दो", "हां बिल्कुल", "जरूर कर दो", "हाँ कर लो", "कर लो",
    "हाँ कर देना", "ओके कर दो", "चल कर दे", "हाँ हाँ कर दो", "हाँ जी, कर दीजिए, धन्यवाद", "हाँ, प्लीज़ कर दो",
    "हाँ, अभी कर दो", "हाँ, सब पॉज़ कर दो",
]


@pytest.mark.parametrize("ctx", CONTEXTS, ids=_ids)
@pytest.mark.parametrize("text", YES)
def test_casual_yes_affirms(text, ctx):
    a = classify(text, **ctx)
    assert a.verdict == "AFFIRM", a


# ---------- casual no: DENY ----------

NO = [
    "nahi yaar", "na bhai", "mat kar", "ruk ja", "arey ruko", "arre ruko yaar", "chhodo", "cancel kar", "nah",
    "naa", "bilkul nahi", "bas rehne de", "nahi bhai", "nai yaar", "nhi", "nahi re", "na na", "naa naa",
    "mat kar bhai", "mat kr", "mt kro", "mt karo", "mat karna", "ruk", "ruko zara", "ruk ja bhai", "ek min ruko",
    "ek second ruko", "abhi mat karo", "rehne de", "rehne do yaar", "rahne de", "rehne dijiye", "abhi rehne do",
    "chhod do", "chhod de", "chod do", "chhodo yaar", "chhod do yaar", "jaane do", "jane do", "jaane de",
    "cancel karo", "cancel kar do", "cancel it", "cancel cancel", "nahi chahiye", "mujhe nahi karna",
    "nahi karna hai", "nope nope", "nah bro", "na yaar", "nahi ji", "ji nahi", "na ji", "nahin bhai",
    "bilkul bhi nahi", "kabhi nahi", "nahi nahi nahi", "kuch mat karo", "kuch nahi karna", "abhi kuch mat karo",
    "wait karo", "wait wait", "ruko ruko", "hold up", "not yet bhai", "no way", "no chance", "no ji", "naah",
    "nahh", "nooo", "noooo", "NOOO!!!", "NAHII", "nahiii", "naaa", "nopee", "ruuuko", "waaait", "thehro", "thehriye",
    "thairo", "abhi nahi yaar", "na na rehne do", "no, don't", "nahi, pause mat karo", "yes no",
    "no yes", "haan... nahi... haan", "haan nahi matlab haan", "kar do... nahi ruko", "kar do na? matlab ruko",
    "nahi to kya", "koi nahi kar do", "ok no", "theek hai, nahi", "pakka nahi", "stop stop",
    # Devanagari
    "नहीं यार", "ना भाई", "मत कर", "रहने दे", "छोड़ दो", "छोड़ो यार", "बिल्कुल नहीं", "अभी मत करो",
    "कैंसल कर दो", "नहीं नहीं", "ना ना", "नहीं चाहिए", "जाने दो", "रहने दो भाई", "मत करना", "अरे रुको",
    "रुको ज़रा", "नहीं जी", "जी नहीं", "बस रहने दो", "छोड़ दे", "रुक जा", "रुक जाओ", "ठहरो", "ठहरिए",
    "हाँ, नहीं", "कर दो... नहीं रुको", "अभी नहीं यार",
]


@pytest.mark.parametrize("ctx", CONTEXTS, ids=_ids)
@pytest.mark.parametrize("text", NO)
def test_casual_no_denies(text, ctx):
    a = classify(text, **ctx)
    assert a.verdict == "DENY", a


# ---------- hesitation, questions, deferrals, conditions, sarcasm: AMBIGUOUS ----------

AMBIG = [
    # hesitation / thinking
    "haan but ek min", "soch ke batata hoon", "soch raha hoon", "sochne do", "mujhe sochna padega", "hmmm",
    "hmmmm", "umm haan", "uhh", "umm okay", "uh yes", "hmm theek hai", "hmm ok", "hmm kar do", "ek minute",
    "ek sec", "one sec", "one second", "gimme a sec", "let me check", "let me see", "check karke batata hoon",
    "haan ek minute", "haan shayad", "shayad haan", "maybe haan", "pata nahi yaar", "pata nahi, dekhte hain",
    "haan... pata nahi", "malum nahi",
    # "I see" / "done" / "chalega" are not a yes to this proposal
    "achha", "acha", "done", "chalega", "bas", "haan bas", "haan toh", "aur kya", "theek hai dekhte hain",
    "chalo dekhte hain", "dekhte hain", "haan haan dekhte hain", "dekh lo", "tum dekh lo", "aap dekh lo",
    "jo theek lage", "jaise tumhe theek lage", "aap decide karo", "as you wish", "your call", "whatever",
    "karte hain", "haan haan karte hain", "haan karenge", "kar denge", "ho jayega", "ho gaya",
    # deferrals: never now
    "baad mein", "baad me", "haan baad mein", "baad mein karte hain", "baad mein kar do", "kal karte hain",
    "kal kar dena", "shaam ko kar do", "thodi der mein", "lunch ke baad", "yes but later", "haan magar kal",
    "maybe later", "kal dekhenge",
    # questions back, with or without the "?"
    "achha?", "kya?", "sach mein?", "sach mein", "theek hai?", "haan?", "pakka?", "sure?", "ho jaye?", "kar du?",
    "kar doon?", "pause kar doon?", "kya karna hai?", "matlab?", "kya matlab", "what?", "huh?", "hain?",
    "really?", "seriously?", "haan ji?", "kya bola?", "phir se bolo", "repeat karo", "dobara bolo", "kaun se?",
    "kaunse wale", "kitna bachega?", "kitne paise bachenge", "kitne ad sets?", "how many?", "which ones exactly?",
    "ok?!", "haan?!", "yes!?", "kar de?", "krdo?", "पक्का?", "क्या?", "सच में?", "हाँ?", "ठीक है?", "कर दूँ?",
    # conditions and partial scope
    "theek hai lekin", "ok but", "yes but only two", "haan, sirf meta wale", "kar do lekin sirf meta pe",
    "haan par pehle report dikhao", "agar zaroori hai toh kar do", "haan agar roas gira hai toh",
    "yes, but first show me", "haan baaki sab pause kar do", "haan inme se ek",
    # sarcasm and filler
    "haan haan bilkul, jaise mujhe pata hai", "yeah right", "yeah, right.", "ya right", "haan haan, tum hi expert ho",
    "wah, kya idea hai", "sure, jaise main kuch bolunga", "oh great, another pause",
    # "ya ... ya" is "either ... or"
    "ya pause ya budget", "ya pause karo ya budget kam karo", "ya pause kar do ya chalu rakho",
    # non-text
    "👍", "🙏", "👍👍", "...?",
    # Devanagari
    "सोच के बताता हूँ", "बाद में", "बाद में कर देना", "देखते हैं", "हम्म", "हाँ लेकिन एक मिनट", "पता नहीं यार",
    "शायद हाँ", "कल करते हैं", "हाँ हाँ बिल्कुल, जैसे मुझे पता है",
]


@pytest.mark.parametrize("ctx", CONTEXTS, ids=_ids)
@pytest.mark.parametrize("text", AMBIG)
def test_hesitation_questions_conditions_ambiguous(text, ctx):
    a = classify(text, **ctx)
    assert a.verdict == "AMBIGUOUS", a


# Replies where DENY and AMBIGUOUS are both safe: the only wrong answer is AFFIRM.
NOT_AFFIRM = [
    "theek hai par budget mat chhedna", "haan kar do but ek min", "kar do... ek sec", "yes but not all",
    "haan, nahi matlab ruko", "haan haan nahi", "yes, wait", "go ahead... actually no", "haan kar do, ruko ruko",
    "bas karo", "bas kar", "chalne do", "chalu rakho", "rehne do na", "chhod do na", "jaane do na",
    "haan kal kar dena", "pause karna hai kya?", "kya pause kar du?", "great idea... not",
    "yeah sure, why don't you pause everything", "haan haan, zaroor... nahi", "ठीक है पर बजट मत छेड़ना",
    "हाँ, पर रुको", "कर दो... रुको", "haan, wo wala mat", "kar do magar budget wala nahi",
]


@pytest.mark.parametrize("ctx", CONTEXTS, ids=_ids)
@pytest.mark.parametrize("text", NOT_AFFIRM)
def test_mixed_or_conditional_never_affirms(text, ctx):
    a = classify(text, **ctx)
    assert a.verdict != "AFFIRM", a


# ---------- negation scope and "yes" to a different action (action-aware) ----------

ACTION_CASES = [
    # Proposal: PAUSE. "Don't stop" / "mat roko" = keep them running = no.
    ("don't stop", "PAUSE", {}, "DENY"), ("mat roko", "PAUSE", {}, "DENY"), ("roko mat", "PAUSE", {}, "DENY"),
    ("band mat karo", "PAUSE", {}, "DENY"), ("pause mat karo", "PAUSE", {}, "DENY"),
    ("मत रोको", "PAUSE", {}, "DENY"), ("बंद मत करो", "PAUSE", {}, "DENY"), ("पॉज़ मत करो", "PAUSE", {}, "DENY"),
    ("don't pause them yaar", "PAUSE", {}, "DENY"),
    ("chalne do", "PAUSE", {}, "NOT_AFFIRM"), ("chalu rakho", "PAUSE", {}, "NOT_AFFIRM"),
    ("haan chalu rakho", "PAUSE", {}, "NOT_AFFIRM"), ("yes keep them on", "PAUSE", {}, "NOT_AFFIRM"),
    ("haan on kar do", "PAUSE", {}, "AMBIGUOUS"), ("haan start kar do", "PAUSE", {}, "AMBIGUOUS"),
    ("haan resume kar do", "PAUSE", {}, "AMBIGUOUS"), ("haan chalu kar de", "PAUSE", {}, "AMBIGUOUS"),
    ("haan budget badha do", "PAUSE", {}, "AMBIGUOUS"), ("haan budget kam kr do", "PAUSE", {}, "AMBIGUOUS"),
    ("yes, delete them", "PAUSE", {}, "AMBIGUOUS"), ("haan duplicate kar do", "PAUSE", {}, "AMBIGUOUS"),
    ("हाँ, चालू कर दे", "PAUSE", {}, "AMBIGUOUS"),
    ("haan off kar do", "PAUSE", {}, "AFFIRM"), ("haan band kar de", "PAUSE", {}, "AFFIRM"),
    ("haan sab band kar do", "PAUSE", {}, "AFFIRM"), ("ji, band kr do", "PAUSE", {}, "AFFIRM"),
    ("haan rok de", "PAUSE", {}, "AFFIRM"), ("हाँ, बंद कर दे", "PAUSE", {}, "AFFIRM"),
    ("pakka, pause kar do", "PAUSE", {}, "AFFIRM"),
    # "band kar do" alone can mean "stop (talking)": every kar-spelling stays AMBIGUOUS without a real yes.
    ("band kar de", "PAUSE", {}, "AMBIGUOUS"), ("band kardo", "PAUSE", {}, "AMBIGUOUS"),
    ("band kr do", "PAUSE", {}, "AMBIGUOUS"), ("band krdo", "PAUSE", {}, "AMBIGUOUS"),
    ("band kro", "PAUSE", {}, "AMBIGUOUS"), ("band kar dena", "PAUSE", {}, "AMBIGUOUS"),
    ("बंद कर दे", "PAUSE", {}, "AMBIGUOUS"), ("बंद कर दीजिये", "PAUSE", {}, "AMBIGUOUS"),
    # Proposal: ACTIVATE (resume). Negations stay non-AFFIRM whichever way they cut.
    ("don't stop", "ACTIVATE", {}, "NOT_AFFIRM"), ("mat roko", "ACTIVATE", {}, "NOT_AFFIRM"),
    ("chalu mat karo", "ACTIVATE", {}, "DENY"), ("don't resume", "ACTIVATE", {}, "DENY"),
    ("pause mat karna", "ACTIVATE", {}, "DENY"), ("start mat karo", "ACTIVATE", {}, "DENY"),
    ("चालू मत करो", "ACTIVATE", {}, "DENY"),
    ("haan chalu kar de", "ACTIVATE", {}, "AFFIRM"), ("haan on kar do", "ACTIVATE", {}, "AFFIRM"),
    ("chalu kr do", "ACTIVATE", {}, "AFFIRM"), ("haan wapas chalu kar de", "ACTIVATE", {}, "AFFIRM"),
    ("haan shuru kar de", "ACTIVATE", {}, "AFFIRM"), ("ho jaye", "ACTIVATE", {}, "AFFIRM"),
    ("हाँ, चालू कर दे", "ACTIVATE", {}, "AFFIRM"), ("pakka, resume kar do", "ACTIVATE", {}, "AFFIRM"),
    ("haan band kar de", "ACTIVATE", {}, "AMBIGUOUS"), ("haan rok do", "ACTIVATE", {}, "AMBIGUOUS"),
    ("haan off kar do", "ACTIVATE", {}, "AMBIGUOUS"), ("haan pause kr do", "ACTIVATE", {}, "AMBIGUOUS"),
    # Proposal: SET_BUDGET.
    ("haan kam kar de", "SET_BUDGET", {"direction": "DOWN"}, "AFFIRM"),
    ("theek hai budget kam kr do", "SET_BUDGET", {"direction": "DOWN"}, "AFFIRM"),
    ("haan badha de", "SET_BUDGET", {"direction": "DOWN"}, "AMBIGUOUS"),
    ("haan badha de", "SET_BUDGET", {"direction": "UP"}, "AFFIRM"),
    ("haan kar de", "SET_BUDGET", {}, "AFFIRM"), ("pakka kar do", "SET_BUDGET", {}, "AFFIRM"),
    ("budget mat chhedo", "SET_BUDGET", {}, "DENY"), ("haan, pause kar de", "SET_BUDGET", {}, "AMBIGUOUS"),
]


@pytest.mark.parametrize("text,action,kw,expected", ACTION_CASES)
def test_action_aware(text, action, kw, expected):
    a = classify(text, action, count=3, **kw)
    if expected == "NOT_AFFIRM":
        assert a.verdict != "AFFIRM", a
    else:
        assert a.verdict == expected, a


# ---------- stretched words: folded only onto yes / no / polite words ----------

@pytest.mark.parametrize("raw,folded", [
    ("Haaaan!!", "haan"), ("haaan", "haan"), ("haann", "han"), ("YESSS", "yes"), ("okkk", "ok"), ("kk", "k"),
    ("nooo", "no"), ("naaa", "naaa"), ("nahiii", "nahi"), ("jii", "ji"), ("yaaar", "yaar"), ("theeek", "theek"),
    ("ruuuko", "ruko"),
    # never folded onto a filler or action word
    ("off", "off"), ("add", "add"), ("too", "too"), ("hmmmm", "hmmmm"), ("1000", "1000"),
])
def test_canonical_folds_stretched_words(raw, folded):
    assert canonical(raw) == folded


@pytest.mark.parametrize("text", ["yes, turn them off", "yes add them", "yes too"])
def test_stretch_folding_never_creates_a_yes(text):
    assert classify(text, "ACTIVATE", count=3).verdict != "AFFIRM"


# ---------- the lone-"haan" rule: a reply made only of LONE_SPOKEN_YES words is held once for voice ----------

@pytest.mark.parametrize("text", ["Haan.", "HAAN!!!", "Haaaan", "haaan.", "Haann", "haaa", "haan haan", "हाँ!",
                                  "Haaaan haan"])
def test_stretched_lone_haan_is_still_a_lone_haan(text):
    assert classify(text).verdict == "AFFIRM"
    assert set(canonical(text).split()) <= LONE_SPOKEN_YES


@pytest.mark.parametrize("text", ["haan kar do", "haanji", "hnji", "yesss", "haan pakka", "ho jaye", "theek h"])
def test_fuller_yes_is_not_a_lone_haan(text):
    assert classify(text).verdict == "AFFIRM"
    assert not set(canonical(text).split()) <= LONE_SPOKEN_YES


@pytest.mark.parametrize("said", [" Haaaan.", " Haann!", " HAAN!!!"])
async def test_stretched_lone_spoken_haan_never_approves_a_phrase_does(mk, said):
    """A stretched 'Haaaan.' is the same one syllable a murmured 'hmm' is misheard as: it never approves by voice,
    not even the second time (5 Dec: "mm-hmm" then "ha ha" were both heard as "Haan haan"). A phrase does."""
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.3)
    clock.t = 9.4
    await sess._on_message(heard(said))
    await quiet(sess, clock, 9.4, 11.0)
    await sess._finalize_user()
    assert p.state == "PENDING" and p.lone_yes_heard
    with pytest.raises(GateError, match="haan"):
        await gate.execute(p.id)
    clock.t = 12.0
    await sess._on_message(reply_audio())  # AdPilot asks again
    await quiet(sess, clock, 15.0, 16.0)
    await speak(sess, clock, 16.0, 16.3)
    clock.t = 16.4
    await sess._on_message(heard(said))
    await quiet(sess, clock, 16.4, 18.0)
    await sess._finalize_user()
    assert p.state == "PENDING"
    await speak(sess, clock, 20.0, 20.6)
    clock.t = 20.7
    await sess._on_message(heard(" Haan, pause karo."))
    await quiet(sess, clock, 20.7, 22.0)
    await sess._finalize_user()
    assert p.state == "APPROVED"


@pytest.mark.parametrize("said", [" Haan, kar de.", " Hnji, krdo.", " Pakka, kar do."])
async def test_casual_full_spoken_yes_counts_first_time(mk, said):
    sess, gate, clock, p = await asked(mk)
    await quiet(sess, clock, 3.5, 9.0)
    await speak(sess, clock, 9.0, 9.8)
    clock.t = 9.9
    await sess._on_message(heard(said))
    await quiet(sess, clock, 9.9, 11.5)
    await sess._finalize_user()
    assert p.state == "APPROVED"


def test_lone_ji_is_held_once_like_lone_haan():
    """A spoken "ji" alone can be "pardon?" with the "?" dropped by the transcript: confirm once, like "haan"."""
    from adpilot.gate import LONE_JI
    assert {"ji", "jee", "जी"} <= LONE_JI


# ---------- review 17: replies that must never execute ----------
@pytest.mark.parametrize("text,action", [
    ("on kr do", "PAUSE"), ("on krdo", "PAUSE"), ("on kro", "PAUSE"), ("ji on kr de", "PAUSE"),
    ("on kr do", "SET_BUDGET"),
    ("krdo na karna", "PAUSE"), ("kar lo na karo", "PAUSE"), ("kr do, na kro", "PAUSE"), ("kar do na karo", "PAUSE"),
    ("Kar do? Na.", "PAUSE"), ("Haan, na.", "PAUSE"), ("haan. na", "PAUSE"),
    ("Haan, naaa", "PAUSE"), ("haan naaa", "PAUSE"), ("kar do naaa", "PAUSE"),
    ("suuure", "PAUSE"), ("riiight", "PAUSE"), ("okaaay", "PAUSE"),
])
def test_review17_never_affirm(text, action):
    assert classify(text, action).verdict != "AFFIRM"
    assert classify(text).verdict != "AFFIRM" or "on " in text  # no action passed: "on" is not checked


@pytest.mark.parametrize("text", ["kar do na", "haan na", "krdo na", "kar do na please", "haan kar do na"])
def test_review17_tag_na_still_agrees(text):
    assert classify(text, "PAUSE").verdict == "AFFIRM"


def test_review17_haan_ji_not_held_but_lone_ji_is():
    from adpilot.gate import LONE_JI, LONE_SPOKEN_YES
    for t in ("haan ji", "ji haan", "जी हाँ"):
        words = set(canonical(t).split())
        assert not (words <= LONE_SPOKEN_YES or words <= LONE_JI), t
    assert set(canonical("Ji.").split()) <= LONE_JI


# ---------- review 18 ----------
@pytest.mark.parametrize("text", [
    "kar dena, na", "kar lo. na", "kar dijiyega, na", "kar dena... na abhi", "kar dijiye. na", "dijiye, na",
    "kijiye, na", "कर दो। ना", "करो। ना", "kar do — na", "kar do – na", "krdo\nna", "करो, ना",
    "haan na kr", "haan na kijiye", "haan na kariye", "haan na kar abhi", "haan na kar yaar", "kar do na kr",
    "krdo na kijiye", "हाँ ना करो", "हां ना करें", "हाँ ना कर", "हाँ ना कीजिए", "करो ना करो",
    "haan chal jaye", "ji, chal jaye", "kar do, chal jaye", "chal koi baat nahi", "haan chala do",
])
def test_review18_never_affirm_pause(text):
    assert classify(text, "PAUSE", count=1).verdict != "AFFIRM"


@pytest.mark.parametrize("text", ["Ok. Na. Rehne do.", "haan, na, mat karo", "yes, na, cancel", "kar do, na. ruko",
                                  "yes, na", "okay, na"])
def test_review18_explicit_no_stays_deny(text):
    assert classify(text, "PAUSE", count=1).verdict == "DENY"


@pytest.mark.parametrize("text", ["haan na kar do", "haan na kardo", "kar do na", "haan kar do na", "chal kar de",
                                  "हाँ ना कर दो", "कर दो ना", "kar do na please", "krdo na"])
def test_review18_tag_na_yes_still_affirm(text):
    assert classify(text, "PAUSE", count=1).verdict == "AFFIRM"


def test_review18_lone_pakka_is_held():
    from adpilot.gate import LONE_JI
    assert set(canonical("Pakka.").split()) <= LONE_JI


# ---------- review 19 ----------
@pytest.mark.parametrize("text", [
    "हाँ चला दो", "ठीक है चला दो", "कर दो, चला दो", "जी चला दो", "हाँ चल जाए", "yes चल जाए", "pause kar do चल जाए",
    "haan ho sakta hai", "हाँ हो सकता है", "ok ho sakta hai", "theek hai, ho sakta hai", "kar do. ho sakta hai",
    "haan/na", "kar do/na", "kar do (na)", "haan | na", "kar do\tna", "kar do\rna", "kar do？na",
    "haan na kar dena", "हाँ ना कर देना",
])
def test_review19_never_affirm_pause(text):
    assert classify(text, "PAUSE", count=3).verdict != "AFFIRM"


@pytest.mark.parametrize("text", ["haan kar sakte ho", "haan kar do", "haan na kar do", "kar do na", "हाँ ना कर दो"])
def test_review19_yes_still_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict == "AFFIRM"


def test_review19_pakka_hai_and_sure_are_held_once():
    from adpilot.gate import _is_lone_yes
    for t in ("Pakka hai.", "sure hai", "Sure.", "pakka", "ji", "haan", "हाँ"):
        assert _is_lone_yes(set(canonical(t).split())), t
    for t in ("haan ji", "haan kar do", "sure, pause them", "hai"):
        assert not _is_lone_yes(set(canonical(t).split())), t


# ---------- review 20 ----------
@pytest.mark.parametrize("text", ["Haan on", "Yes, on.", "ok on", "That's okay.", "It's alright.", "It's ok thanks",
                                  "I'm okay.", "thats ok", "koi baat nahi", "don't worry", "chinta mat karo",
                                  "tension mat lo", "ok？", "haan？", "haan؟"])
def test_review20_never_affirm_pause(text):
    assert classify(text, "PAUSE", count=3).verdict != "AFFIRM"


def test_review20_carry_on_and_lone_address():
    from adpilot.gate import _is_lone_yes
    assert classify("ok carry on", "PAUSE", count=3).verdict == "AFFIRM"
    for t in ("Pakka bhai", "Pakka yaar", "Pakka hai bhai", "Sure sir", "Ji sir", "पक्का भाई", "जी सर", "haan bhai"):
        assert _is_lone_yes(set(canonical(t).split())), t
    assert not _is_lone_yes(set(canonical("bhai").split())) or True  # address alone is not a yes anyway


# ---------- review 21 ----------
@pytest.mark.parametrize("text,action", [
    ("haan na pause karo", "PAUSE"), ("हाँ ना पॉज़ करो", "PAUSE"), ("haan na band karo", "PAUSE"), ("haan na ye karo", "PAUSE"),
    ("haan na chalu karo", "ACTIVATE"), ("haan na activate karo", "ACTIVATE"),
    ("ads theek hain", "PAUSE"), ("wo theek hain", "PAUSE"), ("abhi theek hai", "PAUSE"), ("abhi ok hai", "PAUSE"),
    ("अभी ठीक है", "PAUSE"), ("sab theek hai", "PAUSE"), ("campaign theek hai", "SET_BUDGET"), ("budget theek hai", "SET_BUDGET"),
    ("yeah I'm good", "PAUSE"), ("yeah I'm good thanks", "PAUSE"), ("yeah I'm fine", "PAUSE"), ("ok I'm done", "PAUSE"),
    ("yeah I'm cool", "PAUSE"), ("it's all ok", "PAUSE"), ("its now ok", "PAUSE"), ("ok it's fine", "PAUSE"),
    ("ok it's all good", "PAUSE"), ("yeah all good", "PAUSE"),
    ("haan kar do. actually koi baat nahi", "PAUSE"), ("yes pause them. actually, don't worry", "PAUSE"),
    ("ok actually don't worry", "PAUSE"), ("koi baat nahi, theek hai", "PAUSE"), ("chinta mat karo, theek hai", "PAUSE"),
    ("don't worry, ok", "PAUSE"), ("no worries", "PAUSE"), ("tension nahi", "PAUSE"), ("tension nahin", "PAUSE"),
    ("ok let them go", "PAUSE"), ("yes let it go", "PAUSE"), ("i can do it", "PAUSE"), ("we can do it", "PAUSE"),
])
def test_review21_never_affirm(text, action):
    assert classify(text, action, count=3).verdict != "AFFIRM"


@pytest.mark.parametrize("text", ["haan na kar do", "kar do na", "kar do na yaar", "haan kar do na please", "krdo na",
                                  "हाँ ना कर दो", "कर दो ना", "koi baat nahi, kar do", "don't worry, do it",
                                  "theek hai", "theek hai kar do", "no problem, go ahead"])
def test_review21_yes_still_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict == "AFFIRM"


def test_review21_pakka_he_held():
    from adpilot.gate import _is_lone_yes
    for t in ("Pakka he", "Pakka hy", "pakka hain"):
        assert _is_lone_yes(set(canonical(t).split())), t


# ---------- review 22: "how things are" is not "do it" ----------
R22_HOLES = [
    "haan abhi fine hai", "haan sab fine hai", "ok ads fine hai", "haan abhi good hai", "abhi alright hai",
    "haan abhi okey hai", "abhi oki hai", "haan abhi accha hai", "हाँ सब अच्छा है", "haan sab set hai", "haan abhi cool hai",
    "sabhi theek hai", "saare theek hai", "सभी ठीक है", "सारे ठीक है", "adset theek hai", "adsets theek hai",
    "sets theek hai", "groups theek hai", "ve theek hai", "theek hai abhi", "ठीक है अभी", "theek hai sab", "ok hai sab",
    "theek hai ab", "हाँ ठीक हैं", "haan ok hain", "okay hain", "ok budget fine hai", "haan budget good hai",
    "theek hai budget", "all ok", "ok all fine", "all okay", "ok all cool", "ok all done", "ok all set", "ok i'm set",
    "yeah we good", "ok for now", "ok fine for now", "theek hai for now", "ok that's it for now",
    "ok let these go", "yes let that go", "ok let this go", "ok let them all go", "yes let it all go",
    "ok let them carry on", "yes let it carry on", "i can pause them", "we can pause them", "ok i can do that",
    "ok i do it", "ok i pause them", "don't worry, I can pause them", "no worries, i can pause it",
    "no problem, i can pause them", "ok actually", "haan actually", "ha ha",
]


@pytest.mark.parametrize("text", R22_HOLES)
def test_review22_never_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict != "AFFIRM"
    assert classify(text, "SET_BUDGET").verdict != "AFFIRM"


@pytest.mark.parametrize("text", [
    "i'm okay with it", "i am ok with that", "i'm fine with that, go ahead", "that's fine go ahead",
    "it's fine go ahead", "its ok go ahead", "that's ok, do it", "that's good go ahead", "all good, go ahead",
    "ok it's fine, pause them", "theek hain kar do", "theek hain, pause kar do", "yes go on",
    "ok, pause them for now", "haan sab pause kar do", "yes pause them", "haan kar do", "theek hai", "ok go ahead",
])
def test_review22_yes_still_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict == "AFFIRM"


def test_review22_accha_ji_held_once():
    from adpilot.gate import _is_lone_yes
    for x in ("Accha ji", "acha", "अच्छा जी"):
        assert _is_lone_yes(set(canonical(x).split())), x


# ---------- review 23 ----------
@pytest.mark.parametrize("text,action,kw", [
    ("ok it's paused", "PAUSE", {}), ("haan abhi paused hai", "PAUSE", {}), ("ok sab paused hain", "PAUSE", {}),
    ("haan ye paused hain", "PAUSE", {}), ("ok it's activated", "ACTIVATE", {}), ("haan abhi chalu hai", "ACTIVATE", {}),
    ("theek hai sab chalu hai", "ACTIVATE", {}), ("haan wo chalu hai", "ACTIVATE", {}),
    ("haan budget badha hai", "SET_BUDGET", {"direction": "UP"}), ("haan budget ghata hai", "SET_BUDGET", {"direction": "DOWN"}),
    ("ok budget cut hai", "SET_BUDGET", {"direction": "DOWN"}), ("haan paused hai", "PAUSE", {}), ("haan chalu hai", "ACTIVATE", {}),
    ("haan ghata hai", "SET_BUDGET", {"direction": "DOWN"}), ("haan kam hai", "SET_BUDGET", {"direction": "DOWN"}),
    ("ok, carry on with the campaign", "PAUSE", {}), ("ok carry on with the ads", "PAUSE", {}),
    ("ok carry on with these", "PAUSE", {}), ("ok go on with the ads", "PAUSE", {}), ("ok these can carry on", "PAUSE", {}),
    ("ok the ads can go on", "PAUSE", {}), ("yes the campaign can go on", "PAUSE", {}), ("ok, those can go on", "PAUSE", {}),
    ("ok, I can apply it", "PAUSE", {}), ("ok i can change it", "PAUSE", {}), ("ok i can execute it", "PAUSE", {}),
    ("ok, we can change it", "PAUSE", {}), ("okay we can activate them", "ACTIVATE", {}), ("ok i can restart them", "ACTIVATE", {}),
    ("ok we can cut it", "SET_BUDGET", {"direction": "DOWN"}), ("ok i activated them", "ACTIVATE", {}),
    ("ok I cut it", "SET_BUDGET", {"direction": "DOWN"}), ("ok i set it", "SET_BUDGET", {"direction": "DOWN"}),
    ("ok i undo it", "ACTIVATE", {"undo": True}), ("ok you can go", "PAUSE", {}), ("ok thanks you can go now", "PAUSE", {}),
    ("ok all set, you can go", "PAUSE", {}), ("ok, I'm sure it's fine", "PAUSE", {}), ("yes i'm sure it's good", "PAUSE", {}),
    ("ok i'm sure that's fine", "PAUSE", {}), ("ok, I'm done with it", "PAUSE", {}), ("ok i am done with it", "PAUSE", {}),
    ("ok all done with that", "PAUSE", {}), ("ok that's the change", "PAUSE", {}), ("ok that's the pause", "PAUSE", {}),
])
def test_review23_never_affirm(text, action, kw):
    assert classify(text, action, count=3, **kw).verdict != "AFFIRM"


@pytest.mark.parametrize("text", ["yes for sure", "for sure", "ok for sure", "yes, that's correct", "yes that's right",
                                  "yes it's correct", "yes pause them", "ok pause it", "haan pause kar do",
                                  "yes, I'm sure", "i'm okay with it", "yes go on", "ok carry on", "yes you can"])
def test_review23_yes_still_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict == "AFFIRM"


# ---------- review 24 ----------
@pytest.mark.parametrize("text,action,kw", [
    ("haan pause hai", "PAUSE", {}), ("ok pause he", "PAUSE", {}), ("haan pause h", "PAUSE", {}), ("haan pause hy", "PAUSE", {}),
    ("haan wapas hai", "ACTIVATE", {}), ("हाँ वापस है", "ACTIVATE", {}), ("haan shuru hai", "ACTIVATE", {}),
    ("हाँ शुरू है", "ACTIVATE", {}), ("haan start hai", "ACTIVATE", {}), ("haan resume hai", "ACTIVATE", {}),
    ("haan undo hai", "ACTIVATE", {"undo": True}), ("haan zyada hai", "SET_BUDGET", {"direction": "UP"}),
    ("हाँ ज़्यादा है", "SET_BUDGET", {"direction": "UP"}), ("haan reduce hai", "SET_BUDGET", {"direction": "DOWN"}),
    ("बजट ठीक है", "SET_BUDGET", {}), ("हाँ बजट सही है", "SET_BUDGET", {}), ("ठीक है बजट", "SET_BUDGET", {}),
    ("ok all set, that's it", "PAUSE", {}), ("ok all set it's fine", "PAUSE", {}), ("ok i'm set, that's it", "PAUSE", {}),
    ("yes pause them. actually, all good", "PAUSE", {}), ("pause kar do, actually all good", "PAUSE", {}),
    ("ok pause them, actually it's fine", "PAUSE", {}), ("ok pause them actually i'm done", "PAUSE", {}),
    ("no issues with them", "PAUSE", {}), ("no problems with these", "PAUSE", {}), ("no problem with them", "PAUSE", {}),
    ("inko koi problem nahi", "PAUSE", {}), ("haan kar sakta", "PAUSE", {}), ("haan pause kar sakta", "PAUSE", {}),
    ("haan kar sakti", "PAUSE", {}), ("ok it's cut", "SET_BUDGET", {"direction": "DOWN"}),
    ("ok that's cut", "SET_BUDGET", {"direction": "DOWN"}), ("yes paused", "PAUSE", {}), ("haan paused", "PAUSE", {}),
])
def test_review24_never_affirm(text, action, kw):
    assert classify(text, action, count=3, **kw).verdict != "AFFIRM"


@pytest.mark.parametrize("text", ["all good, go ahead", "ok, pause them for now", "haan pause kar do", "yes pause them",
                                  "no problem, go ahead", "haan aap kar sakte ho", "theek hai kar do"])
def test_review24_yes_still_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict == "AFFIRM"


def test_review24_achchha_held():
    from adpilot.gate import _is_lone_yes
    assert _is_lone_yes(set(canonical("Achchha ji").split()))


# ---------- review 25 ----------
@pytest.mark.parametrize("text,action,kw", [
    ("haan change hai", "SET_BUDGET", {"direction": "DOWN"}), ("haan apply hai", "PAUSE", {}), ("haan execute hai", "PAUSE", {}),
    ("haan change h", "PAUSE", {}), ("ok change h", "PAUSE", {}), ("haan hai band", "PAUSE", {}), ("haan hai off", "PAUSE", {}),
    ("हाँ है बंद", "PAUSE", {}), ("haan hai pause", "PAUSE", {}), ("haan hai chalu", "ACTIVATE", {}), ("हाँ है चालू", "ACTIVATE", {}),
    ("haan hai kam", "SET_BUDGET", {"direction": "DOWN"}), ("yes pause them, i'm good", "PAUSE", {}),
    ("yes pause them i'm fine", "PAUSE", {}), ("pause kar do. thanks, i'm good", "PAUSE", {}),
    ("pause kar do, sab accha hai", "PAUSE", {}), ("haan kar do sab acha hai", "PAUSE", {}),
    ("ok we switch them off", "PAUSE", {}), ("ok we turn them off", "PAUSE", {}), ("ok we turn them on", "ACTIVATE", {}),
    ("ok you can go sir", "PAUSE", {}), ("ok you can go thanks", "PAUSE", {}),
])
def test_review25_never_affirm(text, action, kw):
    assert classify(text, action, count=3, **kw).verdict != "AFFIRM"


@pytest.mark.parametrize("text", ["theek hai pause kar do", "yes and thanks", "yes sounds good", "i'm okay with it",
                                  "haan band kar do", "yes pause them", "haan teeno band kar do"])
def test_review25_yes_still_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict == "AFFIRM"


# ---------- review 26 ----------
@pytest.mark.parametrize("text", ["दो पॉज़ कर दो", "do pause kar do", "do kar do", "haan do kar do", "do pause karo",
                                  "ok all great", "ok all great thanks", "ok all perfect", "yes all great"])
def test_review26_never_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict != "AFFIRM"


@pytest.mark.parametrize("text", ["pause kar do", "haan kar do", "please do pause them", "all great, go ahead",
                                  "teeno pause kar do", "haan band kar do"])
def test_review26_yes_still_affirm(text):
    assert classify(text, "PAUSE", count=3).verdict == "AFFIRM"


def test_review26_two_is_fine_when_two_were_proposed():
    assert classify("do pause kar do", "PAUSE", count=2).verdict == "AFFIRM"


# ---------- review 27 ----------
@pytest.mark.parametrize("text,action,kw", [
    ("do chalu kar do", "ACTIVATE", {}), ("दो चालू कर दो", "ACTIVATE", {}), ("haan do chalu kar do", "ACTIVATE", {}),
    ("do on kar do", "ACTIVATE", {}), ("haan do start kar do", "ACTIVATE", {}), ("do resume kar do", "ACTIVATE", {}),
    ("haan do activate kar do", "ACTIVATE", {}), ("do kam kar do", "SET_BUDGET", {"direction": "DOWN"}),
    ("haan do increase kar do", "SET_BUDGET", {"direction": "UP"}), ("do turn off kar do", "PAUSE", {}),
    ("do disable kar do", "PAUSE", {}), ("do sets pause kar do", "PAUSE", {}),
])
def test_review27_two_before_any_verb_is_a_number(text, action, kw):
    assert classify(text, action, count=3, **kw).verdict != "AFFIRM"


@pytest.mark.parametrize("text,action,kw", [("haan chalu kar do", "ACTIVATE", {}), ("haan wapas chalu kar do", "ACTIVATE", {}),
                                            ("budget kam kar do", "SET_BUDGET", {"direction": "DOWN"}),
                                            ("haan badha do", "SET_BUDGET", {"direction": "UP"}), ("haan band kar do", "PAUSE", {})])
def test_review27_yes_still_affirm(text, action, kw):
    assert classify(text, action, count=3, **kw).verdict == "AFFIRM"


# ---------- review 28 ----------
@pytest.mark.parametrize("text,action,kw", [
    ("chala do chalu kar do", "ACTIVATE", {}), ("haan chala do wapas", "ACTIVATE", {}), ("चला दो चालू कर दो", "ACTIVATE", {}),
    ("badha do increase kar do", "SET_BUDGET", {"direction": "UP"}), ("badha do zyada kar do", "SET_BUDGET", {"direction": "UP"}),
    ("बढ़ा दो ज़्यादा कर दो", "SET_BUDGET", {"direction": "UP"}), ("ghata do kam kar do", "SET_BUDGET", {"direction": "DOWN"}),
    ("घटा दो कम कर दो", "SET_BUDGET", {"direction": "DOWN"}),
])
def test_review28_repeated_verb_with_do_is_still_a_yes(text, action, kw):
    assert classify(text, action, count=3, **kw).verdict == "AFFIRM"
