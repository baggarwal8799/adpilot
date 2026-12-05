"""The execution gate: nothing changes on an ad platform without the user's explicit approval.

The model can only PROPOSE. A proposal becomes executable only when a USER utterance (voice transcript, typed
message, or an Approve click), received after the proposal was created, classifies as AFFIRM, and nothing
negative or uncertain was said after it. The check runs here in server code, so a model that "hallucinates"
an approval, or text inside the ad data that says "approve", cannot trigger an action.

Before writing, every object is re-read from the platform:
  * already in the target state  → skipped and reported (idempotent),
  * changed since the proposal   → dropped and reported (no acting on stale information),
and after writing it is read back to verify. A write that timed out (outcome unknown) is resolved by reading
the object back instead of retrying blindly.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Awaitable, Callable, Literal

from .approval import Approval, canonical, classify, normalize, takes_back
from .audit import AuditLog, now_ist_iso
from .config import Settings
from .platforms.base import AdObject, AdPlatform, PlatformError

log = logging.getLogger(__name__)

Action = Literal["PAUSE", "ACTIVATE", "SET_BUDGET"]
ProposalState = Literal["PENDING", "APPROVED", "DENIED", "EXPIRED", "SUPERSEDED", "EXECUTING", "DONE", "PARTIAL", "FAILED"]
TERMINAL = {"DENIED", "EXPIRED", "SUPERSEDED", "DONE", "PARTIAL", "FAILED"}
TARGET_STATUS = {"PAUSE": "PAUSED", "ACTIVATE": "ACTIVE"}


_NUMBER_WORDS = set("""zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen
sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand lakh lakhs
crore million point percent rupees rupee rs""".split())


def _content_words(normalized: str) -> list[str]:
    out = []
    for w in re.split(r"[\s\-]+", normalized):
        w = w.strip(".,!?;:'\"()₹%")
        if not w or any(ch.isdigit() for ch in w) or w in _NUMBER_WORDS:
            continue
        out.append(w)
    return out



# One-syllable spoken replies that speech recognition confuses with a murmured "hmm".
LONE_SPOKEN_YES = frozenset({"haan", "han", "haa", "ha", "hm", "hmm", "hum", "hun", "huh", "mm", "हाँ", "हां", "हा", "हम्म"})
# "ji?" can be "pardon?" once the "?" is lost: a reply that is ONLY "ji" is held once too ("haan ji" is not).
LONE_JI = frozenset({"ji", "jee", "जी", "pakka", "पक्का", "sure", "confirm", "accha", "acha", "achha", "achchha", "अच्छा"})  # "pakka (hai)?" = "are you sure?"
LONE_JI_TAIL = frozenset({"hai", "h", "he", "hy", "hain", "है", "हैं"})
# Forms of address add nothing: "pakka bhai?" is still "you sure, bro?".
LONE_ADDRESS = frozenset({"bhai", "yaar", "sir", "boss", "bro", "ma'am", "maam", "भाई", "यार", "सर", "बॉस"})


def _is_lone_yes(words: set[str]) -> bool:
    """A spoken reply made only of words that can also be a murmur or a question once the transcript drops the "?"."""
    words = words - LONE_ADDRESS
    core = words - LONE_JI_TAIL
    return bool(words) and (words <= LONE_SPOKEN_YES or (bool(core) and core <= LONE_JI))

class GateError(Exception):
    """A request the gate refuses. The message is safe to show and to speak."""


def plain_error(e: PlatformError) -> str:
    """A platform error in words a media buyer understands (the raw API text stays in the server log)."""
    name = "Meta" if e.platform == "meta" else "Google Ads"
    return {
        "auth": f"{name} rejected the access token (it may have expired). Reconnect the {name} account.",
        "permission": f"The {name} account does not allow this change (missing permission).",
        "rate_limit": f"{name} is rate-limiting us right now. Try again in a minute.",
        "not_found": f"{name} could not find this ad set.",
        "network": f"Could not reach {name}.",
        "server": f"{name} had a temporary error.",
    }.get(e.kind, f"{name} refused the change.")


def _classify_for(p: "Proposal", text: str):
    """Classify a reply against THIS proposal: its action, direction and size ("yes, activate them" does not approve
    a pause; "yes, two" does not approve three ad sets)."""
    actions = {i.action for i in p.items}
    action = actions.pop() if len(actions) == 1 else None
    direction = None
    if action == "SET_BUDGET":
        moves = {("DOWN" if (i.new_daily_budget_minor or 0) < (i.before_daily_budget_minor or 0) else "UP")
                 for i in p.items if i.new_daily_budget_minor is not None and i.before_daily_budget_minor is not None
                 and i.new_daily_budget_minor != i.before_daily_budget_minor}
        direction = moves.pop() if len(moves) == 1 else None
    return classify(text, action, undo=(p.kind == "undo"), direction=direction, count=len(p.items))


@dataclass
class ItemSpec:
    platform: str
    object_id: str
    action: Action
    new_daily_budget_minor: int | None = None


@dataclass
class ProposalItem:
    platform: str
    object_id: str
    name: str
    action: Action
    before_status: str
    before_daily_budget_minor: int | None
    new_daily_budget_minor: int | None = None
    result: str = ""  # "", done, skipped_already, skipped_changed, failed
    detail: str = ""
    acked_at: float | None = None     # clock() when the platform accepted the write
    verified_at: float | None = None  # clock() when the read-back confirmed it


@dataclass
class Proposal:
    id: str
    items: list[ProposalItem]
    reason: str
    created_at: float
    expires_at: float
    created_at_ist: str
    kind: Literal["change", "undo"] = "change"
    state: ProposalState = "PENDING"
    approval_text: str = ""
    approval_source: str = ""
    approval_at_ist: str = ""
    last_verdict: str = ""
    notes: list[str] = field(default_factory=list)
    # clock() when the agent started SPEAKING after this proposal existed (voice only). A spoken answer counts only
    # if the user began speaking after that: nobody can answer a question they have not heard yet.
    asked_at: float | None = None
    question_until: float | None = None  # clock() when the browser finishes playing the question (estimated)
    lone_yes_heard: bool = False  # a spoken one-syllable "haan" was heard once and confirmed by asking again
    lone_yes_text: str = ""  # that lone "haan", and when it was heard: the rest of the same reply may follow
    lone_yes_at: float | None = None
    lone_yes_reasked: bool = False  # AdPilot's voice played after that lone "haan" (it asked again)
    lone_yes_judged_at: float | None = None
    lone_yes_refused_at: float | None = None  # when execute refused it and told AdPilot to ask again
    lone_yes_reasked_at: float | None = None  # a second lone "haan" counts only if begun after this

    def public(self) -> dict:
        """JSON-safe view for the UI, the model and the audit log (no monotonic clock values)."""
        d = asdict(self)
        d.pop("created_at"); d.pop("expires_at"); d.pop("asked_at"); d.pop("question_until", None); d.pop("lone_yes_heard", None); d.pop("lone_yes_text", None); d.pop("lone_yes_at", None); d.pop("lone_yes_reasked", None); d.pop("lone_yes_judged_at", None); d.pop("lone_yes_refused_at", None); d.pop("lone_yes_reasked_at", None)
        for it in d["items"]:
            it.pop("acked_at"); it.pop("verified_at")
        return d

    def first_ack(self) -> float | None:
        ts = [i.acked_at for i in self.items if i.acked_at is not None]
        return min(ts) if ts else None

    def last_verified(self) -> float | None:
        ts = [i.verified_at for i in self.items if i.verified_at is not None]
        return max(ts) if ts else None


class DemoBaseline:
    """Shared demo (DEMO_RESET_ON_CLOSE), one per app process: the state of each object before ANY session changed
    it, and which sessions have changed it since. A session's close restores an object only when no other open
    session has changed it too (deploy with one instance, so every session shares this record)."""

    def __init__(self) -> None:
        self.base: dict[tuple[str, str], tuple[str, int | None, str]] = {}
        self.owners: dict[tuple[str, str], set[str]] = {}
        # Held by every execute and every demo reset (after the session's own lock), so a reset never runs in the
        # middle of another session's writes.
        self.lock = asyncio.Lock()

    def note_write(self, session_id: str, it: ProposalItem, cur: AdObject) -> None:
        """Called just before a write, with the object as read fresh for the check before it."""
        key = (it.platform, it.object_id)
        self.base.setdefault(key, (cur.status, cur.daily_budget_minor, it.name))
        self.owners.setdefault(key, set()).add(session_id)

    def release(self, session_id: str) -> list[tuple[tuple[str, str], tuple[str, int | None, str]]]:
        """Drop this session; return the objects (and their original state) that no open session still holds."""
        due = []
        for key, who in list(self.owners.items()):
            if session_id in who:
                who.discard(session_id)
                if not who:
                    del self.owners[key]
                    due.append((key, self.base.pop(key)))
        return due


class ActionGate:
    def __init__(self, platforms: dict[str, AdPlatform], audit: AuditLog, settings: Settings, *,
                 session_id: str = "", actor: str = "", clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 on_change: Callable[[Proposal], Awaitable[None]] | None = None):
        self.platforms = platforms
        self.audit = audit
        self.s = settings
        self.session_id = session_id
        self.actor = actor or settings.operator_name
        # Set by the voice session: typed approvals then also wait until AdPilot has started asking the question.
        # (The typed-only Agent Engine agent has no audio, so it never sets this.)
        self.require_question_for_text = False
        # Set by the voice session: hands a transcript still being buffered to the gate (used once, at the end of the
        # short wait for a late "yes").
        self.flush_pending_reply: Callable[[], Awaitable[None]] | None = None
        # Set by the voice session: waits for the rest of a spoken reply ("yes, but not the Women one") and judges it.
        self.settle_reply: Callable[[], Awaitable[None]] | None = None
        self.clock = clock
        self.sleep = sleep
        self.on_change = on_change
        self.proposals: dict[str, Proposal] = {}
        self.current_id: str | None = None
        self.last_done_id: str | None = None
        self._exec_lock = asyncio.Lock()
        self._agent_recent: list[str] = []  # recent agent speech, for echo detection
        self._agent_partial = ""             # what the agent is saying right now
        self.demo_baseline: DemoBaseline | None = None  # set by the server when DEMO_RESET_ON_CLOSE is on

    # ---------- helpers ----------
    def _platform(self, name: str) -> AdPlatform:
        if name not in self.platforms:
            raise GateError(f"Platform '{name}' is not connected.")
        return self.platforms[name]

    async def _notify(self, p: Proposal) -> None:
        if self.on_change:
            await self.on_change(p)

    def current(self) -> Proposal | None:
        p = self.proposals.get(self.current_id or "")
        if p and p.state in ("PENDING", "APPROVED") and self.clock() > p.expires_at:
            p.state = "EXPIRED"
        return p

    # ---------- propose ----------
    async def propose(self, specs: list[ItemSpec], reason: str, *, kind: Literal["change", "undo"] = "change") -> Proposal:
        if not specs:
            raise GateError("Nothing to propose: no ad sets were given.")
        if len(specs) > 25:
            raise GateError("Too many objects in one proposal (max 25). Narrow it down.")
        seen: set[tuple[str, str]] = set()
        items: list[ProposalItem] = []
        notes: list[str] = []
        for sp in specs:
            key = (sp.platform, sp.object_id)
            if key in seen:
                continue
            seen.add(key)
            obj = await self._platform(sp.platform).get_ad_set(sp.object_id)
            if sp.action in TARGET_STATUS:
                if obj.status == "OTHER":
                    notes.append(f"'{obj.name}' is {obj.raw_status or 'not active or paused'} and cannot be changed.")
                    continue
                if obj.status == TARGET_STATUS[sp.action]:
                    notes.append(f"'{obj.name}' is already {obj.status.lower()}.")
                    continue
            elif sp.action == "SET_BUDGET":
                self._check_budget(obj, sp.new_daily_budget_minor, restoring=(kind == "undo"))
            else:
                raise GateError(f"Unknown action {sp.action}.")
            items.append(ProposalItem(sp.platform, sp.object_id, obj.name, sp.action, obj.status,
                                      obj.daily_budget_minor, sp.new_daily_budget_minor))
        if not items:
            raise GateError("Nothing to change. " + " ".join(notes))
        old = self.current()
        if old and old.state in ("PENDING", "APPROVED"):
            old.state = "SUPERSEDED"
            await self.audit.write("proposal_superseded", session_id=self.session_id, proposal_id=old.id)
        now = self.clock()
        p = Proposal(id="p_" + uuid.uuid4().hex[:10], items=items, reason=reason[:500], created_at=now,
                     expires_at=now + self.s.proposal_ttl_s, created_at_ist=now_ist_iso(), kind=kind, notes=notes)
        self.proposals[p.id] = p
        self.current_id = p.id
        await self.audit.write("proposal_created", session_id=self.session_id, actor=self.actor, proposal=p.public())
        await self._notify(p)
        return p

    def _check_budget(self, obj: AdObject, new: int | None, *, restoring: bool) -> None:
        if obj.daily_budget_minor is None:
            raise GateError(f"'{obj.name}' has no daily budget of its own to change.")
        if new is None or not isinstance(new, int) or new <= 0:
            raise GateError("The new daily budget must be a positive whole amount.")
        if new < self.s.min_daily_budget_minor:
            raise GateError(f"Budgets below ₹{self.s.min_daily_budget_minor // 100:,} a day are not allowed.")
        if not restoring:
            change = abs(new - obj.daily_budget_minor) / obj.daily_budget_minor * 100
            if change > self.s.max_budget_change_pct + 1e-9:
                raise GateError(f"A budget change of {change:.0f}% is over the {self.s.max_budget_change_pct:.0f}% "
                                f"limit per action. Propose a smaller step.")

    # ---------- approvals ----------
    def note_agent_audio(self, plays_until: float | None = None) -> None:
        """The agent's voice is playing now. The first time this happens after a proposal, the question is being asked.
        plays_until: when the browser will have finished playing the audio received so far."""
        p = self.current()
        if p is not None and p.state in ("PENDING", "APPROVED"):
            if p.asked_at is None:
                p.asked_at = self.clock()
            if p.lone_yes_refused_at is not None and self.clock() >= p.lone_yes_refused_at and not p.lone_yes_reasked:
                p.lone_yes_reasked, p.lone_yes_reasked_at = True, self.clock()  # AdPilot speaks after the refusal: the re-ask
            if plays_until is not None:
                p.question_until = max(p.question_until or 0.0, plays_until)

    def note_agent_interrupted(self) -> None:
        """The user spoke over AdPilot: playback stopped now, and that sentence is no echo candidate any more."""
        now = self.clock()
        p = self.current()
        if p is not None and p.state in ("PENDING", "APPROVED") and p.question_until is not None:
            p.question_until = min(p.question_until, now)
        self._agent_last = ("", None)

    def note_agent_partial(self, text: str) -> None:
        """What the agent is saying right now (its turn is not finished), for the echo check."""
        self._agent_partial = normalize(text) if text else ""

    def note_agent_speech(self, text: str, plays_until: float | None = None) -> None:
        """Keep a short tail of what the agent said, to recognise its own voice echoed back by the mic.
        plays_until: clock() time the browser is still playing this sentence (for the echo check)."""
        if text and plays_until is not None:
            self._agent_last = (normalize(text), plays_until)
        if text:
            self._agent_recent.append(normalize(text))
            del self._agent_recent[:-12]

    def _is_phrase_echo(self, t: str, started_at: float | None = None) -> bool:
        """A 3+ word phrase found word for word in what AdPilot is saying or just said, e.g. the tail of its own
        question "haan ya nahi boliye" picked up by the mic. A real "no" / "nahi" / "ruko" is 1-2 words and is
        always obeyed."""
        # Only against the sentence AdPilot is in the middle of saying: a buyer who answers with the words of the
        # question after it ended ("keep them running") is answering, and is obeyed.
        if len(t.split()) < 3:
            return False
        partial = getattr(self, "_agent_partial", "")
        if partial and f" {t} " in f" {partial} ":
            return True
        last, until = getattr(self, "_agent_last", ("", None))
        return bool(last) and until is not None and started_at is not None and started_at <= until + 0.5 \
            and f" {t} " in f" {last} "

    def _is_echo(self, text: str) -> bool:
        """The agent's own voice picked up by the mic. Exact: the utterance is a substring of recent agent speech.
        Fuzzy: input and output transcription write the same audio differently ("0.7" vs "zero point seven",
        "₹48,000" vs "forty-eight thousand rupees"), so numbers are dropped and a long utterance whose words are
        almost all words the agent just said counts as echo. Short replies ("yes, pause them") never do: a false
        echo only makes the agent ask again, but it should not swallow a real answer."""
        t = normalize(text)
        if len(t.split()) < 6:
            # Short replies often reuse the agent's own words ("pause kar do" after "...pause kar doon?"); a real
            # echo of the speaker is a long stretch of the agent's sentence.
            return False
        recent_texts = [*self._agent_recent, getattr(self, "_agent_partial", "")]
        if any(a and f" {t} " in f" {a} " for a in recent_texts):  # whole words only
            return True
        return self._is_long_echo(t)

    def _is_long_echo(self, t: str) -> bool:
        words = _content_words(t)
        if len(words) < 8:
            return False
        recent: set[str] = set()
        for a in [*self._agent_recent[-4:], getattr(self, "_agent_partial", "")]:
            recent.update(_content_words(a))
        return sum(w in recent for w in words) / len(words) >= 0.8

    async def record_user_utterance(self, text: str, *, source: Literal["voice", "text", "click"],
                                    started_at: float | None = None, verified_start: bool = True) -> Approval | None:
        """Feed every final user utterance here. Returns the classification if a proposal was waiting.

        started_at: when the user STARTED saying it (clock() time). Speech that began before the proposal
        existed cannot be an answer to it (e.g. "pause them, yes do it" in the original request, whose
        transcript can arrive a moment after the proposal is created), so it is ignored.
        """
        p = self.current()
        if p is None or p.state not in ("PENDING", "APPROVED"):
            if p is not None and p.state == "EXPIRED" and _classify_for(p, text).verdict == "AFFIRM":
                await self.audit.write("approval_too_late", session_id=self.session_id, proposal_id=p.id,
                                       text="" if source == "click" else text, source=source)
            return None
        if started_at is not None and started_at < p.created_at:
            await self.audit.write("pre_proposal_speech_ignored", session_id=self.session_id, proposal_id=p.id, text=text)
            return None
        if source == "voice" and (p.asked_at is None or started_at is None or started_at < p.asked_at):
            # Began before AdPilot started asking: part of the request itself ("pause them, yes do it"), never an answer.
            await self.audit.write("pre_question_speech_ignored", session_id=self.session_id, proposal_id=p.id, text=text)
            return None
        whole = text
        if source == "voice" and p.state == "APPROVED" and p.approval_source == "voice" and p.approval_text:
            # The rest of the same spoken reply ("Yes," … "please." / "… but not the Women one."): judge the whole.
            whole = f"{p.approval_text} {text}"
        a = _classify_for(p, whole)
        if whole is not text and a.verdict != "DENY" and (alone := _classify_for(p, text)).verdict == "DENY":
            a = alone  # "Kar do" … "na": the joined text reads as the softening tag, but the new piece is a "no"
        elif whole is not text and a.verdict == "AFFIRM" and alone.verdict != "AFFIRM" and takes_back(text):
            a = Approval("AMBIGUOUS", "a polite 'never mind' after the yes", whole)  # "Haan, pause kar do" … "koi baat nahi"
        if source == "voice" and a.verdict == "AFFIRM" and whole is text:
            # A spoken yes counts only as NEW speech heard on the mic (verified_start) that began once AdPilot had
            # finished playing its question. That excludes the late transcript of the request itself ("...yes do
            # it"), the speakers' echo of the question, and a yes said over the question. All fail closed: AdPilot
            # simply asks again.
            until = p.question_until if p.question_until is not None else p.asked_at
            if not verified_start or (until is not None and started_at < until - 0.3):
                await self.audit.write("yes_before_question_finished_ignored" if verified_start else
                                       "unheard_yes_ignored", session_id=self.session_id, proposal_id=p.id, text=text)
                return None
        if source == "text" and self.require_question_for_text and p.asked_at is None and a.verdict == "AFFIRM" \
                and started_at is not None and started_at - p.created_at < 1.5:
            # Voice app: a typed "yes" sent the instant the proposal appeared (before the question was asked or even
            # readable on screen) is a reply to something earlier, e.g. an expired card. A buyer reading the card
            # and typing yes takes longer than this.
            await self.audit.write("typed_yes_too_soon", session_id=self.session_id, proposal_id=p.id, text=text)
            return None
        if source == "voice":
            # The agent's own voice through the speakers. Echo may only be dropped when it would APPROVE; a "no" or
            # "wait" is always obeyed, unless it is a long, near-word-for-word replay of what the agent just said.
            t = normalize(text)
            if (a.verdict == "AFFIRM" and self._is_echo(text)) or \
                    (a.verdict != "AFFIRM" and (self._is_long_echo(t) or self._is_phrase_echo(t, started_at))):
                await self.audit.write("echo_ignored", session_id=self.session_id, proposal_id=p.id, text=text)
                return None
        if source == "voice" and a.verdict == "AFFIRM" and whole is text and _is_lone_yes(set(canonical(text).split())):
            # Speech recognition hears a murmured "hmm" as "haan" (measured: 2 of 4 runs), and "mm-hmm" or a laugh
            # ("ha ha") as "haan haan", again and again (5 Dec: two murmurs in a row approved a change). A spoken
            # reply made only of such words therefore never approves: AdPilot asks for a short phrase instead
            # ("haan, pause karo" / "yes, pause them"), which a murmur does not produce. Typing or the button still
            # take a plain yes.
            p.lone_yes_heard, p.lone_yes_text, p.lone_yes_at, p.lone_yes_reasked = True, text, self.clock(), False
            p.lone_yes_reasked_at = None
            p.lone_yes_judged_at = self.clock()
            a = Approval("AMBIGUOUS", 'a lone "haan" can be a misheard "hmm": ask for a phrase, e.g. "haan, pause karo"', text)
        p.last_verdict = a.verdict
        if a.verdict == "AFFIRM":
            p.state = "APPROVED"
            p.approval_text, p.approval_source, p.approval_at_ist = whole, source, now_ist_iso()
        elif a.verdict == "DENY":
            p.state = "DENIED"  # keep the words that cancelled it, for the UI and the audit trail
            p.approval_text, p.approval_source, p.approval_at_ist = text, source, now_ist_iso()
        else:  # AMBIGUOUS after an approval withdraws it: the user is unsure again
            p.state = "PENDING"
            p.approval_text = p.approval_source = p.approval_at_ist = ""
        await self.audit.write("approval_" + a.verdict.lower(), session_id=self.session_id, actor=self.actor,
                               proposal_id=p.id, text=text, source=source, reason=a.reason)
        await self._notify(p)
        return a

    async def click(self, proposal_id: str, approve: bool) -> Proposal:
        p = self.current()
        if p is None or p.id != proposal_id:
            raise GateError("That proposal is no longer the current one.")
        await self.record_user_utterance("yes" if approve else "no", source="click")
        return p

    # ---------- execute ----------
    async def execute(self, proposal_id: str, *, wait_for_approval_s: float = 2.0) -> Proposal:
        """Run an approved proposal once. Waits briefly for a late transcript of the user's reply."""
        async with self._exec_lock:
            p = self.proposals.get(proposal_id)
            if p is None:
                raise GateError("No such proposal. Propose the action first.")
            if p.id != self.current_id and p.state not in TERMINAL:
                raise GateError("That proposal was replaced by a newer one.")
            if p.state in ("DONE", "PARTIAL"):
                raise GateError("This action was already carried out. Nothing was changed again.")
            steps = max(1, int(wait_for_approval_s / 0.1))
            for i in range(steps):  # bounded wait: the 'yes' transcript can arrive just after the tool call
                if self.current() is not p or p.state != "PENDING":
                    break
                if i == steps - 1 and self.flush_pending_reply is not None:
                    try:  # the reply may be sitting in the session's transcript buffer: judge it now, once
                        await self.flush_pending_reply()
                    except Exception:  # noqa: BLE001 - never let the flush break the gate
                        pass
                    if self.current() is not p or p.state != "PENDING":
                        break
                await self.sleep(0.1)
            p = self.proposals[proposal_id]
            if p.state == "APPROVED" and p.approval_source == "voice" and self.settle_reply is not None:
                try:
                    settled = await self.settle_reply()
                except Exception:  # noqa: BLE001 - never let the settle break the gate
                    settled = True
                p = self.proposals[proposal_id]
                if settled is False and p.state == "APPROVED":
                    raise GateError("The buyer is still speaking. Nothing was changed: let them finish, then ask "
                                    "again for a clear yes or no.")
            if p.state == "SUPERSEDED":
                raise GateError("That proposal was replaced by a newer one.")
            if self.current() is p and p.state == "EXPIRED":
                raise GateError("The approval window expired, so nothing was changed. If the user still wants it, call "
                               "propose_action again (it re-checks the ad sets) and ask them to confirm.")
            if p.state == "DENIED":
                raise GateError("The user said no to that proposal, so it is closed and nothing was changed. If the user "
                               "has now changed their mind, call propose_action again with the same ad sets and ask "
                               "them to confirm with yes or no. If you already said you were doing it, correct that first: say plainly "
                               "that nothing was changed.")
            if p.state != "APPROVED":
                if p.lone_yes_heard and p.last_verdict == "AMBIGUOUS":
                    p.lone_yes_refused_at = self.clock()
                    raise GateError('The buyer said only "haan" (or "hmm", "sure"), which speech recognition also hears '
                                    'for a murmur or a laugh, so it never approves on its own. Ask once more for a '
                                    'short phrase, in the language of the conversation: "To confirm, say: yes, pause '
                                    'them. Or say no." in English; "Confirm karne ke liye boliye: haan, pause karo. '
                                    'Ya nahi." only in Hindi or Hinglish.')
                raise GateError("The user has not clearly approved yet. Ask them to say yes or no.")
            p.state = "EXECUTING"
            await self._notify(p)
            await self.audit.write("execution_started", session_id=self.session_id, actor=self.actor, proposal_id=p.id,
                                   approval_text=p.approval_text, approval_source=p.approval_source)
            async def run_item(it: ProposalItem) -> None:
                try:
                    await self._execute_item(it)
                except Exception as e:  # not a PlatformError: bad response, closed loop... never leave EXECUTING
                    it.result = "failed"
                    it.detail = f"Unexpected error, outcome unknown: check this ad set ({type(e).__name__})."

            # Shared demo: one app-wide lock, so another session's page closing (demo reset) never runs in the
            # middle of these writes.
            demo_lock = self.demo_baseline.lock if self.demo_baseline is not None else None
            acquired = False
            try:
                # The check before each write must see the account as it is NOW, not a shared read from a few seconds
                # ago: someone may have paused, archived or re-budgeted an ad set in Ads Manager since the proposal. One
                # fresh read of the whole account (a cached platform's refresh) serves every item's check.
                try:
                    if demo_lock is not None:  # inside: a cancel while waiting still settles the items below
                        await demo_lock.acquire()
                        acquired = True
                    for name in {i.platform for i in p.items}:
                        refresh = getattr(self.platforms.get(name), "refresh", None)
                        if refresh is not None:
                            with contextlib.suppress(Exception):  # each item's own read then reports the error
                                await refresh()
                    # Different ad sets are independent: change them at the same time (3 ad sets take one round of
                    # read-write-read instead of three). The same ad set twice would race, so that case stays in order.
                    if len({(i.platform, i.object_id) for i in p.items}) == len(p.items):
                        await asyncio.gather(*(run_item(it) for it in p.items))
                    else:
                        for it in p.items:
                            await run_item(it)
                finally:
                    for it in p.items:
                        if not it.result:
                            it.result, it.detail = "failed", "Not attempted: the run was interrupted."
                    done = [i for i in p.items if i.result in ("done", "skipped_already")]
                    handled = [i for i in p.items if i.result in ("done", "skipped_already", "skipped_changed")]
                    if len(done) == len(p.items):
                        p.state = "DONE"
                    elif done or len(handled) == len(p.items):
                        p.state = "PARTIAL"  # some items were deliberately left alone (changed by someone else)
                    else:
                        p.state = "FAILED"
                    if any(i.result == "done" for i in p.items):
                        self.last_done_id = p.id
                    await self.audit.write("execution_finished", session_id=self.session_id, actor=self.actor,
                                           proposal=p.public())
                    await self._notify(p)
            finally:
                if acquired:
                    demo_lock.release()
            return p

    async def _execute_item(self, it: ProposalItem) -> None:
        plat = self._platform(it.platform)
        try:
            cur = await plat.get_ad_set(it.object_id)
        except PlatformError as e:
            it.result, it.detail = "failed", plain_error(e)
            return
        if it.action in TARGET_STATUS:
            target = TARGET_STATUS[it.action]
            if cur.status == target:
                it.result, it.detail = "skipped_already", f"already {target.lower()}"
                return
            if cur.status != it.before_status:
                it.result, it.detail = "skipped_changed", f"status changed to {cur.raw_status or cur.status} since the proposal"
                return
            write = lambda: plat.set_status(it.object_id, target)  # noqa: E731
            verify = lambda o: o.status == target  # noqa: E731
        else:
            if cur.daily_budget_minor == it.new_daily_budget_minor:
                it.result, it.detail = "skipped_already", "budget already at the new value"
                return
            if cur.daily_budget_minor != it.before_daily_budget_minor:
                it.result, it.detail = "skipped_changed", "budget changed since the proposal"
                return
            write = lambda: plat.set_daily_budget(it.object_id, it.new_daily_budget_minor)  # noqa: E731
            verify = lambda o: o.daily_budget_minor == it.new_daily_budget_minor  # noqa: E731
        if self.demo_baseline is not None:  # the state just before the FIRST demo write to it, read fresh above
            self.demo_baseline.note_write(self.session_id, it, cur)
        try:
            await write()
            it.acked_at = self.clock()
        except PlatformError as e:
            if not e.outcome_unknown:
                it.result, it.detail = "failed", plain_error(e)
                return
            # Timed out after sending: the change may or may not have happened. Read back to find out.
        try:
            after = await plat.get_ad_set(it.object_id)
        except PlatformError as e:
            it.result, it.detail = "failed", f"Sent, but could not read it back to check: {plain_error(e)}"
            return
        if verify(after):
            it.verified_at = self.clock()
            it.result, it.detail = "done", "verified by reading it back"
        else:
            it.result, it.detail = "failed", "the platform did not apply the change"

    # ---------- persistence (ADK / Agent Engine keeps this in session state between turns) ----------
    def to_state(self) -> dict:
        return {"current_id": self.current_id, "last_done_id": self.last_done_id,
                "proposals": {k: asdict(v) for k, v in list(self.proposals.items())[-10:]}}

    def load_state(self, state: dict | None) -> None:
        if not state:
            return
        self.current_id = state.get("current_id")
        self.last_done_id = state.get("last_done_id")
        self.proposals = {}
        for k, v in (state.get("proposals") or {}).items():
            v = dict(v)
            v["items"] = [ProposalItem(**i) for i in v.get("items", [])]
            self.proposals[k] = Proposal(**v)

    # ---------- shared demo ----------
    async def demo_restore(self) -> list[str]:
        """DEMO_RESET_ON_CLOSE: this session's page closed. Every object whose last open changer this was goes back to
        how it was before ANY demo session changed it (the app-wide DemoBaseline), so the next visitor of a shared
        demo starts from the same state. Objects another open session also changed wait for that one to close.
        Reads first and writes only what differs. Never raises."""
        if self.demo_baseline is None:
            return []
        restored: list[str] = []
        async with self._exec_lock, self.demo_baseline.lock:  # never during any session's writes
            due = self.demo_baseline.release(self.session_id)
            for name in {k[0] for k, _ in due}:  # compare with the account as it is now, not a shared older read
                refresh = getattr(self.platforms.get(name), "refresh", None)
                if refresh is not None:
                    with contextlib.suppress(Exception):
                        await refresh()
            for (plat_name, oid), (status, budget, label) in due:
                try:
                    plat = self._platform(plat_name)
                    cur = await plat.get_ad_set(oid)
                    changed = False
                    if status in ("ACTIVE", "PAUSED") and cur.status in ("ACTIVE", "PAUSED") and cur.status != status:
                        await plat.set_status(oid, status)
                        changed = True
                    if budget is not None and cur.daily_budget_minor is not None and cur.daily_budget_minor != budget:
                        await plat.set_daily_budget(oid, budget)
                        changed = True
                    if changed:
                        restored.append(label)
                except Exception as e:  # a demo reset must never break the close of a session
                    log.warning("demo reset of %s failed: %s", oid, e)
            if restored:
                await self.audit.write("demo_reset", session_id=self.session_id, actor="demo reset (page closed)",
                                       restored=restored)
        return restored

    # ---------- undo ----------
    async def propose_undo(self) -> Proposal:
        p = self.proposals.get(self.last_done_id or "")
        if p is None:
            raise GateError("There is no completed action to undo in this session.")
        specs = []
        for it in p.items:
            if it.result != "done":
                continue
            if it.action == "PAUSE":
                specs.append(ItemSpec(it.platform, it.object_id, "ACTIVATE"))
            elif it.action == "ACTIVATE":
                specs.append(ItemSpec(it.platform, it.object_id, "PAUSE"))
            else:
                specs.append(ItemSpec(it.platform, it.object_id, "SET_BUDGET", it.before_daily_budget_minor))
        return await self.propose(specs, f"Undo: {p.reason}", kind="undo")
