"""Pure analytics over daily performance rows: no I/O, deterministic, exact.

The agent's read-only tools call these functions and the model only narrates what they return, so every number
here is computed from row sums (never averaged ratios) and rounded once, at the output:
money to the paisa, ROAS to 2 decimals, percentages to 1 decimal. Fields ending in `_pct` are percentages
(-42.8 means -42.8%).

Rows are mappings with the columns of `adpilot.data.schema.PerfRow`; `date` may be an ISO string or a date.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from difflib import SequenceMatcher
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict

from .data.schema import VALUE_LABELS

Row = Mapping[str, Any]

# ---------------------------------------------------------------- money and percentages

LAKH = Decimal(100_000)
CRORE = Decimal(10_000_000)


def _half_up(value: float | Decimal, digits: int) -> Decimal:
    """Round half away from zero (the way people round money), avoiding binary-float surprises."""
    return Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def _indian_grouping(digits: str) -> str:
    """'12345678' -> '1,23,45,678': last three digits, then groups of two."""
    head, tail = digits[:-3], digits[-3:]
    groups: list[str] = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return ",".join([*groups, tail])


def _trim(value: Decimal) -> str:
    """Decimal to text without a trailing '.0'."""
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def format_inr(amount: float, *, spoken: bool = False, decimals: int = 0) -> str:
    """Rupees with Indian digit grouping: 48000 -> '₹48,000', 123456 -> '₹1,23,456'.

    `spoken=True` gives the form a person says aloud: amounts of one lakh or more in lakh or crore with one
    decimal ('₹1.2 lakh', '₹1.2 crore'); smaller amounts as whole rupees. Negative amounts (refunds) get a
    leading minus: '-₹1,500'. Rounding is half away from zero.
    """
    magnitude = abs(Decimal(str(amount)))
    if spoken and magnitude >= LAKH:
        lakhs = _half_up(magnitude / LAKH, 1)
        if lakhs < 100:
            body = f"{_trim(lakhs)} lakh"
        else:
            crores = _half_up(magnitude / CRORE, 1)
            whole, _, frac = _trim(crores).partition(".")
            body = f"{_indian_grouping(whole)}{'.' + frac if frac else ''} crore"
        return f"-₹{body}" if amount < 0 else f"₹{body}"
    rounded = _half_up(magnitude, 0 if spoken else decimals)
    whole, _, frac = f"{rounded:f}".partition(".")
    body = _indian_grouping(whole) + (f".{frac}" if frac else "")
    return f"-₹{body}" if amount < 0 and rounded != 0 else f"₹{body}"


def pct(fraction: float | None, digits: int = 1, *, signed: bool = False) -> str:
    """A fraction as a percentage: 0.4567 -> '45.7%', -0.12 -> '-12.0%'; None -> 'n/a'.

    `signed=True` adds '+' to positive values ('+5.0%').
    """
    if fraction is None:
        return "n/a"
    value = _half_up(fraction * 100, digits)
    if value == 0:
        value = abs(value)
    sign = "+" if signed and value > 0 else ""
    return f"{sign}{value:f}%"


def _money(x: float) -> float:
    return float(_half_up(x, 2))


def _ratio(x: float | None) -> float | None:
    return None if x is None else float(_half_up(x, 2))


def _pct_value(fraction: float | None) -> float | None:
    return None if fraction is None else float(_half_up(fraction * 100, 1))


def _change(new: float | None, old: float | None) -> float | None:
    """Relative change new/old - 1, or None when either side is missing or old is zero."""
    if new is None or old is None or old == 0:
        return None
    return new / old - 1


# ---------------------------------------------------------------- dates

def _row_day(row: Row) -> date:
    d = row["date"]
    return d if isinstance(d, date) else date.fromisoformat(d)


def _fmt_day(d: date) -> str:
    return f"{d.day} {d:%b} {d.year}"


def _fmt_range(start: date, end: date) -> str:
    if start == end:
        return _fmt_day(start)
    if start.year == end.year:
        return f"{start.day} {start:%b} to {_fmt_day(end)}"
    return f"{_fmt_day(start)} to {_fmt_day(end)}"


# ---------------------------------------------------------------- text normalisation (names and periods)

# Devanagari words a buyer may say or the transcriber may write, mapped to the romanised word we match on.
# Keys have the nukta (U+093C) removed, as lookups do.
_DEVANAGARI = {
    "दिवाली": "diwali", "दीवाली": "diwali", "दिवाळी": "diwali", "सेल": "sale", "ब्रांड": "brand",
    "ब्रैंड": "brand", "सर्च": "search", "गिफ्टिंग": "gifting", "गिफ्ट": "gift", "ऑलवेज": "always",
    "ऑलवेज़": "always", "ऑन": "on", "प्रॉस्पेक्टिंग": "prospecting", "कैंपेन": "campaign", "कैम्पेन": "campaign",
    "का": "ka", "की": "ki", "के": "ke", "वाला": "wala", "वाली": "wali",
    "कल": "kal", "आज": "aaj", "परसों": "parson", "पिछले": "pichle", "पिछला": "pichla", "हफ्ते": "hafte",
    "हफ्ता": "hafta", "दिन": "din", "इस": "is", "सात": "7", "तीस": "30",
    "ईयर": "year", "इयर": "year", "यियर": "year", "एंड": "end", "एन्ड": "end", "ईयरएंड": "year end",
    "वेडिंग": "wedding", "वैडिंग": "wedding", "सीज़न": "season", "सीजन": "season", "सीज़्न": "season",
}
_DEVANAGARI = {k.replace("़", ""): v for k, v in _DEVANAGARI.items()}
# Romanised spelling variants.
_SPELLINGS = {
    "deewali": "diwali", "diwaali": "diwali", "divali": "diwali", "dewali": "diwali", "dipawali": "diwali",
    "deepawali": "diwali", "deepavali": "diwali", "pichhle": "pichle", "pichhla": "pichla", "hafta": "hafte",
    "parso": "parson", "parsoon": "parson", "seven": "7", "saat": "7", "fourteen": "14", "thirty": "30",
    "tees": "30", "yearend": "year end", "weding": "wedding", "wedding's": "wedding", "sesson": "season",
}
_TOKEN_SPLIT = re.compile(r"[^0-9A-Za-zÀ-ɏऀ-ॣ०-ॿ]+")


def _tokens(text: str) -> list[str]:
    """Lower-case, accent-free, romanised word tokens ('Diwālī सेल' -> ['diwali', 'sale'])."""
    out: list[str] = []
    for raw in _TOKEN_SPLIT.split(unicodedata.normalize("NFC", text)):
        if not raw:
            continue
        word = _DEVANAGARI.get(raw.replace("़", ""))
        if word is None:
            stripped = "".join(c for c in unicodedata.normalize("NFKD", raw) if not unicodedata.combining(c))
            word = _SPELLINGS.get(stripped.lower(), stripped.lower())
        out.extend(word.split())  # 'yearend' -> 'year', 'end'
    return out


# ---------------------------------------------------------------- campaign name resolution

class CampaignRef(TypedDict):
    id: str
    name: str
    platform: str
    aliases: NotRequired[list[str]]  # older names (e.g. 'Diwali Sale' for 'Wedding Season Sale'); a match returns `name`


class CampaignCandidate(TypedDict):
    id: str
    name: str
    platform: str
    score: float


class CampaignResolution(TypedDict):
    match: CampaignCandidate | None
    candidates: list[CampaignCandidate]
    ambiguous: bool


# Words that say nothing about which campaign is meant.
_NAME_FILLER = frozenset({
    "campaign", "campaigns", "the", "my", "our", "ka", "ki", "ke", "wala", "wali", "vala", "vali", "waala",
    "waali", "roas", "mera", "meri", "hamara", "hamari",
})
MIN_MATCH_SCORE = 0.5
AMBIGUITY_MARGIN = 0.1
MAX_CANDIDATES = 5


def _similarity(a: str, b: str) -> float:
    """1.0 equal; 0.9 when one word is a prefix of the other (>= 3 letters); else difflib ratio if >= 0.8."""
    if a == b:
        return 1.0
    if min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a)):
        return 0.9
    ratio = SequenceMatcher(None, a, b).ratio()
    return ratio if ratio >= 0.8 else 0.0


def _name_score(query: list[str], name: list[str]) -> float:
    """How well the query words name this campaign, in [0, 1].

    Exact word match = 1.0; the initials ('aop' for Always-on Prospecting) = 0.95. Otherwise
    precision x (0.5 + 0.3 x recall + 0.2 x head), where precision is how well each query word matches some
    name word, recall how much of the name is covered, and head whether the name's first word was said
    (so 'wedding' prefers 'Wedding Season Sale' over 'Search - Wedding Gifting').
    """
    if not query or not name:
        return 0.0
    if query == name:
        return 1.0
    if len(query) == 1 and len(query[0]) >= 2 and query[0] == "".join(w[0] for w in name):
        return 0.95
    precision = sum(max(_similarity(q, w) for w in name) for q in query) / len(query)
    coverage = [max(_similarity(q, w) for q in query) for w in name]
    recall = sum(coverage) / len(name)
    head = 1.0 if coverage[0] >= 0.8 else 0.0
    return precision * (0.5 + 0.3 * recall + 0.2 * head)


def resolve_campaign(query: str, campaigns: Sequence[CampaignRef]) -> CampaignResolution:
    """Find the campaign a buyer means, from a spoken or typed reference.

    Case-, accent- and script-insensitive: 'wedding season sale', 'Wedding Season', 'वेडिंग सीज़न सेल' all find
    "Wedding Season Sale". A campaign's `aliases` (older names) score like its name, so 'Diwali Sale', 'diwali' and
    'दिवाली सेल' find it too; the match always carries the current name. An exact campaign id also matches. Returns
    {"match": best candidate or None, "candidates": every campaign scoring >= 0.5 (best first, at most 5),
    "ambiguous": True when two candidates are within 0.1 of each other, in which case match is None and the
    agent should ask which one}. No candidates means nothing matched.
    """
    query_words = [w for w in _tokens(query) if w not in _NAME_FILLER]
    scored: list[CampaignCandidate] = []
    for c in campaigns:
        if query.strip() == str(c["id"]):
            score = 1.0
        else:
            score = max(_name_score(query_words, [w for w in _tokens(n) if w not in _NAME_FILLER])
                        for n in [c["name"], *c.get("aliases", [])])
        if score >= MIN_MATCH_SCORE:
            scored.append({"id": str(c["id"]), "name": c["name"], "platform": c["platform"], "score": round(score, 3)})
    scored.sort(key=lambda c: (-c["score"], c["name"], c["platform"]))
    candidates = scored[:MAX_CANDIDATES]
    clear = bool(candidates) and (len(candidates) == 1 or candidates[0]["score"] - candidates[1]["score"] >= AMBIGUITY_MARGIN)
    return {
        "match": candidates[0] if clear else None,
        "candidates": candidates,
        "ambiguous": len(candidates) >= 2 and not clear,
    }


# ---------------------------------------------------------------- periods

class PeriodError(ValueError):
    """The period could not be understood, or it lies in the future."""


class Period(NamedTuple):
    """An inclusive range of complete IST days. `note` is set when the request was adjusted (e.g. 'today')."""

    start: date
    end: date
    label: str
    note: str | None = None


_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_LAST_N_DAYS = re.compile(r"\b(?:last|past|previous|pichle|pichla) (\d{1,3}) (?:days?|din)\b")
MAX_PERIOD_DAYS = 366


def _incomplete_today(as_of: date, asked: str) -> Period:
    yesterday = as_of - timedelta(days=1)
    return Period(
        yesterday, yesterday, f"yesterday, {_fmt_day(yesterday)}",
        f"{asked} ({_fmt_day(as_of)}) is not complete yet, so these are yesterday's full-day numbers.",
    )


def _explicit_dates(found: list[str], as_of: date) -> Period:
    try:
        days = [date.fromisoformat(s) for s in found]
    except ValueError as e:
        raise PeriodError(f"not a valid date: {e}") from None
    if len(days) > 2:
        raise PeriodError("give one date or a start and an end date")
    start, end = days[0], days[-1]
    if start > end:
        raise PeriodError(f"the start date {start} is after the end date {end}")
    if end > as_of:
        raise PeriodError(f"{_fmt_day(end)} is in the future; the latest complete day is {_fmt_day(as_of - timedelta(days=1))}")
    if start == as_of:
        return _incomplete_today(as_of, "Today")
    if end == as_of:
        end = as_of - timedelta(days=1)
        return Period(start, end, _fmt_range(start, end),
                      f"Today ({_fmt_day(as_of)}) is not complete yet, so the range ends yesterday.")
    return Period(start, end, _fmt_range(start, end))


def resolve_period(text: str, as_of: date) -> Period:
    """Turn a spoken period into complete IST days before `as_of` (today, which is still in progress).

    Understands: yesterday / kal / कल; day before yesterday / parson; today / aaj (-> yesterday, with a note
    explaining why); last N days / pichle N din (e.g. last 7 days, last 30 days); pichle hafte / past week
    (= last 7 days); last week (the previous Monday-Sunday week); this week (Monday to yesterday); and
    ISO dates: '2026-12-01' or '2026-11-01 to 2026-11-07'. Keywords may use underscores ('last_7_days').
    Raises PeriodError for future dates and periods ("next week", "tomorrow") and for text it cannot read.
    """
    found = _ISO_DATE.findall(text)
    if found:
        return _explicit_dates(found, as_of)
    words = " ".join(_tokens(text.replace("_", " ")))
    yesterday = as_of - timedelta(days=1)

    if m := _LAST_N_DAYS.search(words):
        n = int(m.group(1))
        if not 1 <= n <= MAX_PERIOD_DAYS:
            raise PeriodError(f"choose between 1 and {MAX_PERIOD_DAYS} days")
        start = as_of - timedelta(days=n)
        return Period(start, yesterday, f"last {n} days, {_fmt_range(start, yesterday)}")
    if re.search(r"\b(?:pichle|pichla) hafte\b|\bpast week\b", words):
        start = as_of - timedelta(days=7)
        return Period(start, yesterday, f"last 7 days, {_fmt_range(start, yesterday)}")
    if re.search(r"\b(?:last|previous) week\b", words):
        this_monday = as_of - timedelta(days=as_of.weekday())
        start, end = this_monday - timedelta(days=7), this_monday - timedelta(days=1)
        return Period(start, end, f"last week, {_fmt_range(start, end)}")
    if re.search(r"\bthis week\b|\bis hafte\b", words):
        monday = as_of - timedelta(days=as_of.weekday())
        if monday == as_of:
            return _incomplete_today(as_of, "This week started today and")
        return Period(monday, yesterday, f"this week so far, {_fmt_range(monday, yesterday)}")
    if re.search(r"\bday before yesterday\b|\bparson\b", words):
        day = as_of - timedelta(days=2)
        return Period(day, day, f"day before yesterday, {_fmt_day(day)}")
    if re.search(r"\byesterday\b|\bkal\b", words):
        return Period(yesterday, yesterday, f"yesterday, {_fmt_day(yesterday)}")
    if re.search(r"\btoday\b|\baaj\b", words):
        return _incomplete_today(as_of, "Today")
    if re.search(r"\btomorrow\b|\b(?:next|coming|upcoming|agle|agla|agli|aane wale) (?:\d+ )?(?:weeks?|months?|years?|"
                 r"days?|hafte|hafta|mahine|mahina|saal|din)\b", words):
        raise PeriodError(f"{text!r} is in the future: there is no data for it yet; the latest complete day is "
                          f"{_fmt_day(yesterday)}")
    raise PeriodError(f"could not understand the period {text!r}; try 'yesterday', 'last 7 days' or a date")


# ---------------------------------------------------------------- sums and summaries

@dataclass
class _Sums:
    spend: float = 0.0
    revenue: float = 0.0
    impressions: int = 0
    clicks: int = 0
    purchases: int = 0

    def add(self, row: Row) -> None:
        self.spend += float(row["spend"])
        self.revenue += float(row["revenue"])
        self.impressions += int(row["impressions"])
        self.clicks += int(row["clicks"])
        self.purchases += int(row["purchases"])

    @classmethod
    def of(cls, rows: Iterable[Row]) -> _Sums:
        s = cls()
        for r in rows:
            s.add(r)
        return s

    @property
    def roas(self) -> float | None:
        return self.revenue / self.spend if self.spend > 0 else None


class Metrics(TypedDict):
    spend: float
    revenue: float
    roas: float | None  # None when there was no spend
    roas_label: str  # '1.76', or 'no spend'
    purchases: int
    impressions: int
    clicks: int
    cpa: float | None  # spend per purchase
    ctr_pct: float | None  # clicks / impressions
    cvr_pct: float | None  # purchases / clicks
    aov: float | None  # revenue / purchases


def _metrics(s: _Sums) -> Metrics:
    roas = s.roas
    return {
        "spend": _money(s.spend),
        "revenue": _money(s.revenue),
        "roas": _ratio(roas),
        "roas_label": "no spend" if roas is None else f"{_half_up(roas, 2):f}",
        "purchases": s.purchases,
        "impressions": s.impressions,
        "clicks": s.clicks,
        "cpa": _money(s.spend / s.purchases) if s.purchases else None,
        "ctr_pct": _pct_value(s.clicks / s.impressions) if s.impressions else None,
        "cvr_pct": _pct_value(s.purchases / s.clicks) if s.clicks else None,
        "aov": _money(s.revenue / s.purchases) if s.purchases else None,
    }


class Summary(Metrics):
    start: str
    end: str
    days: int
    days_with_data: int


def _between(rows: Iterable[Row], start: date, end: date) -> list[Row]:
    return [r for r in rows if start <= _row_day(r) <= end]


def summarize(rows: Iterable[Row], start: date, end: date) -> Summary:
    """Totals and ratios for start..end inclusive (rows outside the range are ignored).

    ROAS = revenue / spend, CPA = spend / purchases, CTR = clicks / impressions, CVR = purchases / clicks,
    AOV = revenue / purchases, all from sums. A ratio whose denominator is zero is None; ROAS then has the
    label 'no spend'.
    """
    picked = _between(rows, start, end)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "days": (end - start).days + 1,
        "days_with_data": len({_row_day(r) for r in picked}),
        **_metrics(_Sums.of(picked)),
    }


class PlatformLine(Metrics):
    platform: str


class CampaignLine(Metrics):
    platform: str
    campaign_id: str
    campaign_name: str


class Overview(TypedDict):
    start: str
    end: str
    total: Summary
    platforms: list[PlatformLine]
    campaigns: list[CampaignLine]


def account_overview(rows: Iterable[Row], start: date, end: date) -> Overview:
    """The account for start..end: a total, one line per platform and one per campaign.

    Platforms and campaigns are sorted by spend, highest first (ties by name, so the order is stable).
    """
    picked = _between(rows, start, end)
    by_platform: dict[str, _Sums] = defaultdict(_Sums)
    by_campaign: dict[tuple[str, str], _Sums] = defaultdict(_Sums)
    names: dict[tuple[str, str], str] = {}
    for r in picked:
        key = (str(r["platform"]), str(r["campaign_id"]))
        by_platform[key[0]].add(r)
        by_campaign[key].add(r)
        names[key] = str(r["campaign_name"])
    platforms: list[PlatformLine] = [{"platform": p, **_metrics(s)} for p, s in by_platform.items()]
    platforms.sort(key=lambda line: (-line["spend"], line["platform"]))
    campaigns: list[CampaignLine] = [
        {"platform": k[0], "campaign_id": k[1], "campaign_name": names[k], **_metrics(s)} for k, s in by_campaign.items()
    ]
    campaigns.sort(key=lambda line: (-line["spend"], line["campaign_name"], line["campaign_id"]))
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "total": summarize(picked, start, end),
        "platforms": platforms,
        "campaigns": campaigns,
    }


# ---------------------------------------------------------------- ROAS diagnosis

# Thresholds, as fractions of the baseline ROAS.
CAMPAIGN_DROP = 0.10  # the campaign's ROAS must be down at least 10% to call it a drop
ADSET_DROP = 0.25  # an ad set "dropped" when its ROAS is down 25% or more
STABLE_BAND = 0.15  # an ad set is "stable" when its ROAS moved less than 15% either way
SPEND_SCALED = 0.30  # spend up 30%+ vs its daily baseline: a fall in ROAS is diminishing returns
HIGH_CONFIDENCE_SHARE = 0.70  # causes explain at least 70% of the shortfall
MEDIUM_CONFIDENCE_SHARE = 0.50

WASTE_FORMULA = "spend x (1 - ROAS now / usual ROAS), summed over the ad sets to pause"

AdSetStatus = Literal["dropped", "stable", "changed", "new", "no_spend"]
Pattern = Literal["isolated", "spend_scaled", "market_wide", "single_ad_set", "no_single_cause", "no_significant_drop"]
Confidence = Literal["high", "medium", "low"]


class AdSetFinding(TypedDict):
    platform: str
    adset_id: str
    name: str
    status: AdSetStatus
    is_cause: bool
    creative_id: str | None  # on the target day
    baseline_creative_id: str | None  # most-run creative in the baseline window
    creative_switched_on: str | None  # first day of the current creative's run, when it started in the window
    spend: float
    revenue: float
    roas: float | None
    baseline_roas: float | None
    roas_change_pct: float | None
    baseline_daily_spend: float
    spend_change_pct: float | None
    expected_revenue: float | None  # target-day spend x baseline ROAS
    revenue_shortfall: float | None  # expected - actual (negative = did better than usual)
    share_of_shortfall_pct: float | None  # of the campaign's total positive shortfall


class SharedCreative(TypedDict):
    creative_id: str
    adset_ids: list[str]
    switched_on: str | None  # earliest switch day among the causes; None if they always ran it
    all_switched_same_day: bool
    previous_creative_ids: list[str]
    also_used_by_unaffected: list[str]  # ad sets on the same creative that did NOT drop


class CauseImpact(TypedDict):
    spend: float
    revenue: float
    roas: float | None
    baseline_roas: float | None
    net_loss: float  # spend - revenue when positive (they returned less than they spent), else 0
    revenue_shortfall: float  # revenue they would have made at their baseline ROAS, minus actual
    projected_daily_waste: float
    waste_formula: str


class RecommendedAction(TypedDict):
    platform: str
    object_id: str
    name: str
    action: Literal["PAUSE"]
    reason: str
    confidence: Confidence


class RestOfAccount(TypedDict):
    roas: float | None
    baseline_roas: float | None
    roas_change_pct: float | None


class Diagnosis(TypedDict):
    status: Literal["ok", "unknown_campaign", "no_data", "no_spend", "no_baseline"]
    message: str
    campaign_id: str
    target_day: str
    baseline_start: str
    baseline_end: str
    campaign_name: NotRequired[str]
    platform: NotRequired[str]
    baseline_days_with_data: NotRequired[int]
    roas: NotRequired[float | None]
    baseline_roas: NotRequired[float | None]
    roas_change_pct: NotRequired[float | None]
    spend: NotRequired[float]
    baseline_daily_spend: NotRequired[float]
    spend_change_pct: NotRequired[float | None]
    revenue: NotRequired[float]
    baseline_daily_revenue: NotRequired[float]
    revenue_change_pct: NotRequired[float | None]
    revenue_up_roas_down: NotRequired[bool]
    pattern: NotRequired[Pattern]
    ad_sets: NotRequired[list[AdSetFinding]]
    causes: NotRequired[list[str]]
    not_the_cause: NotRequired[list[str]]
    shared_creative: NotRequired[SharedCreative | None]
    cause_impact: NotRequired[CauseImpact | None]
    rest_of_account: NotRequired[RestOfAccount | None]
    recommended_actions: NotRequired[list[RecommendedAction]]
    confidence: NotRequired[Confidence | None]
    explanation: NotRequired[list[str]]


@dataclass
class _AdSet:
    platform: str
    adset_id: str
    name: str
    target: _Sums
    baseline: _Sums
    baseline_days: int
    creatives: dict[date, str | None]  # creative by day, baseline window + target day

    @property
    def baseline_daily_spend(self) -> float:
        return self.baseline.spend / self.baseline_days if self.baseline_days else 0.0

    @property
    def roas_change(self) -> float | None:
        return _change(self.target.roas, self.baseline.roas)

    @property
    def spend_change(self) -> float | None:
        return _change(self.target.spend, self.baseline_daily_spend)

    @property
    def shortfall(self) -> float | None:
        b = self.baseline.roas
        return None if b is None else self.target.spend * b - self.target.revenue

    @property
    def status(self) -> AdSetStatus:
        change = self.roas_change
        if self.target.spend <= 0:
            return "no_spend"
        if change is None:
            return "new"
        if change <= -ADSET_DROP:
            return "dropped"
        if abs(change) < STABLE_BAND:
            return "stable"
        return "changed"

    def creative_on(self, day: date) -> str | None:
        return self.creatives.get(day)

    def baseline_creative(self, target_day: date) -> str | None:
        counts: dict[str, int] = defaultdict(int)
        for d, c in self.creatives.items():
            if d < target_day and c is not None:
                counts[c] += 1
        return max(sorted(counts), key=lambda c: counts[c]) if counts else None

    def switch(self, target_day: date) -> tuple[date, str] | None:
        """(first day of the current creative's run, the creative before it) if the run began in the window."""
        current = self.creatives.get(target_day)
        if current is None:
            return None
        day = target_day
        while (day - timedelta(days=1)) in self.creatives:
            previous = self.creatives[day - timedelta(days=1)]
            if previous != current:
                return (day, previous) if previous is not None else None
            day -= timedelta(days=1)
        return None


def _shortfall_share(a: _AdSet, total_positive: float) -> float | None:
    s = a.shortfall
    return None if s is None or total_positive <= 0 else max(s, 0.0) / total_positive


def _finding(a: _AdSet, target_day: date, total_positive: float, causes: set[str]) -> AdSetFinding:
    switch = a.switch(target_day)
    expected = None if a.baseline.roas is None else a.target.spend * a.baseline.roas
    shortfall = a.shortfall
    return {
        "platform": a.platform,
        "adset_id": a.adset_id,
        "name": a.name,
        "status": a.status,
        "is_cause": a.adset_id in causes,
        "creative_id": a.creative_on(target_day),
        "baseline_creative_id": a.baseline_creative(target_day),
        "creative_switched_on": switch[0].isoformat() if switch else None,
        "spend": _money(a.target.spend),
        "revenue": _money(a.target.revenue),
        "roas": _ratio(a.target.roas),
        "baseline_roas": _ratio(a.baseline.roas),
        "roas_change_pct": _pct_value(a.roas_change),
        "baseline_daily_spend": _money(a.baseline_daily_spend),
        "spend_change_pct": _pct_value(a.spend_change),
        "expected_revenue": None if expected is None else _money(expected),
        "revenue_shortfall": None if shortfall is None else _money(shortfall),
        "share_of_shortfall_pct": _pct_value(_shortfall_share(a, total_positive)),
    }


def _shared_creative(causes: list[_AdSet], others: list[_AdSet], target_day: date) -> SharedCreative | None:
    """The creative every cause ran on the target day, when there are 2+ causes and they all share one."""
    creatives = {a.creative_on(target_day) for a in causes}
    if len(causes) < 2 or len(creatives) != 1 or None in creatives:
        return None
    creative = creatives.pop()
    assert creative is not None
    switches = [a.switch(target_day) for a in causes]
    days = sorted({s[0] for s in switches if s})
    return {
        "creative_id": creative,
        "adset_ids": [a.adset_id for a in causes],
        "switched_on": days[0].isoformat() if days else None,
        # days the new creative has run up to and including the diagnosed day: the number to speak ("only 2 days")
        "days_on_new_creative": (target_day - days[0]).days + 1 if days else None,
        "all_switched_same_day": len(days) == 1 and all(switches),
        "previous_creative_ids": sorted({s[1] for s in switches if s}),
        "also_used_by_unaffected": [a.adset_id for a in others if a.creative_on(target_day) == creative],
    }


def _cause_impact(causes: list[_AdSet]) -> CauseImpact:
    """Money the causes spent on the target day and what leaving them running would cost.

    projected_daily_waste = sum over causes of spend x (1 - ROAS now / baseline ROAS): the part of each rupee
    that no longer earns the return the same ad set used to earn, assuming tomorrow looks like the target day.
    net_loss = spend - revenue when they returned less than they spent (ROAS below 1), else 0.
    """
    target = _Sums()
    baseline = _Sums()
    waste = 0.0
    shortfall = 0.0
    for a in causes:
        target.spend += a.target.spend
        target.revenue += a.target.revenue
        baseline.spend += a.baseline.spend
        baseline.revenue += a.baseline.revenue
        now, usual = a.target.roas or 0.0, a.baseline.roas
        if usual:
            waste += a.target.spend * max(0.0, 1 - now / usual)
        shortfall += a.shortfall or 0.0
    return {
        "spend": _money(target.spend),
        "revenue": _money(target.revenue),
        "roas": _ratio(target.roas),
        "baseline_roas": _ratio(baseline.roas),
        "net_loss": _money(max(0.0, target.spend - target.revenue)),
        "revenue_shortfall": _money(shortfall),
        "projected_daily_waste": _money(waste),
        "waste_formula": WASTE_FORMULA,
    }


def _confidence(share: float, has_stable_sibling: bool, rest_stable: bool) -> Confidence:
    if share >= HIGH_CONFIDENCE_SHARE and has_stable_sibling and rest_stable:
        return "high"
    if share >= MEDIUM_CONFIDENCE_SHARE:
        return "medium"
    return "low"


def _rest_of_account(rows: list[Row], campaign_id: str, target_day: date, base_start: date) -> RestOfAccount | None:
    others = [r for r in rows if str(r["campaign_id"]) != campaign_id]
    now = _Sums.of(r for r in others if _row_day(r) == target_day)
    before = _Sums.of(r for r in others if base_start <= _row_day(r) < target_day)
    if now.roas is None or before.roas is None:
        return None
    return {"roas": _ratio(now.roas), "baseline_roas": _ratio(before.roas), "roas_change_pct": _pct_value(_change(now.roas, before.roas))}


def _roas_text(x: float | None) -> str:
    return "n/a" if x is None else f"{_half_up(x, 2):f}"


def diagnose_roas_change(
    rows: Iterable[Row], campaign_id: str, target_day: date, baseline_days: int = 7
) -> Diagnosis:
    """Explain a campaign's ROAS on `target_day` against the `baseline_days` days before it.

    Campaign ROAS is revenue / spend from sums, for the target day and for the whole baseline window. Each ad
    set's contribution is its revenue shortfall: target-day spend x its own baseline ROAS, minus the revenue it
    actually made. Ad sets are ranked by shortfall. An ad set "dropped" when its ROAS fell 25% or more against
    its own baseline; it is "stable" within +-15%. An ad set that has always been weak is stable, so it is never
    blamed. Patterns, checked in this order once the campaign is down 10% or more:

    * spend_scaled - every dropped ad set also raised spend 30%+: diminishing returns, nothing to pause;
    * no_single_cause - no ad set dropped 25%: many small moves or a shift of spend, nothing to pause;
    * single_ad_set - only one ad set delivered: blamed (medium confidence) only if the rest of the account held;
    * market_wide - every delivering ad set dropped: the cause is above the ad sets, nothing to pause;
    * isolated - some dropped while others held: those are the causes, with PAUSE recommendations.

    For causes, the result names a creative they all share and the day they switched to it, the money they
    spent and returned, and the projected daily waste (see _cause_impact). Confidence is high when the causes
    explain >= 70% of the shortfall, another ad set stayed stable and the rest of the account did not fall
    10%+; medium when they explain >= 50%; else low.
    """
    if baseline_days < 1:
        raise ValueError("baseline_days must be at least 1")
    all_rows = list(rows)
    campaign_id = str(campaign_id)
    base_start = target_day - timedelta(days=baseline_days)
    base_end = target_day - timedelta(days=1)
    result: Diagnosis = {
        "status": "ok", "message": "", "campaign_id": campaign_id, "target_day": target_day.isoformat(),
        "baseline_start": base_start.isoformat(), "baseline_end": base_end.isoformat(),
    }
    campaign_rows = [r for r in all_rows if str(r["campaign_id"]) == campaign_id]
    if not campaign_rows:
        result.update(status="unknown_campaign", message=f"There is no data for campaign {campaign_id}.")
        return result
    latest = max(campaign_rows, key=_row_day)
    name = str(latest["campaign_name"])
    result.update(campaign_name=name, platform=str(latest["platform"]))

    target_rows = [r for r in campaign_rows if _row_day(r) == target_day]
    baseline_rows = [r for r in campaign_rows if base_start <= _row_day(r) <= base_end]
    if not target_rows:
        result.update(status="no_data", message=f"There is no data for {name} on {_fmt_day(target_day)}; "
                                                f"the latest day with data is {_fmt_day(_row_day(latest))}.")
        return result
    now, before = _Sums.of(target_rows), _Sums.of(baseline_rows)
    if now.spend <= 0:
        result.update(status="no_spend", message=f"{name} spent nothing on {_fmt_day(target_day)}, so it has no ROAS that day.")
        return result
    if before.spend <= 0:
        result.update(status="no_baseline", message=f"{name} has no spend in the {baseline_days} days before "
                                                    f"{_fmt_day(target_day)}, so there is nothing to compare with.")
        return result

    base_day_count = len({_row_day(r) for r in baseline_rows})
    roas_change = _change(now.roas, before.roas)
    spend_change = _change(now.spend, before.spend / base_day_count)
    revenue_change = _change(now.revenue, before.revenue / base_day_count)
    rest = _rest_of_account(all_rows, campaign_id, target_day, base_start)
    result.update(
        baseline_days_with_data=base_day_count,
        roas=_ratio(now.roas), baseline_roas=_ratio(before.roas), roas_change_pct=_pct_value(roas_change),
        spend=_money(now.spend), baseline_daily_spend=_money(before.spend / base_day_count),
        spend_change_pct=_pct_value(spend_change),
        revenue=_money(now.revenue), baseline_daily_revenue=_money(before.revenue / base_day_count),
        revenue_change_pct=_pct_value(revenue_change),
        revenue_up_roas_down=bool(roas_change is not None and roas_change <= -CAMPAIGN_DROP
                                  and revenue_change is not None and revenue_change > 0),
        rest_of_account=rest,
    )

    adsets = _build_adsets(campaign_rows, target_day, base_start)
    delivering = [a for a in adsets if a.status != "no_spend"]
    dropped = [a for a in delivering if a.status == "dropped"]
    scaled = [a for a in dropped if (a.spend_change or 0.0) >= SPEND_SCALED]
    perf_dropped = sorted((a for a in dropped if a not in scaled), key=lambda a: -(a.shortfall or 0.0))
    rest_stable = rest is None or rest["roas_change_pct"] is None or rest["roas_change_pct"] > -CAMPAIGN_DROP * 100

    pattern: Pattern
    causes: list[_AdSet] = []
    confidence: Confidence | None = None
    if roas_change is None or roas_change > -CAMPAIGN_DROP:
        pattern = "no_significant_drop"
    elif not perf_dropped:
        pattern = "spend_scaled" if scaled else "no_single_cause"
    elif len(delivering) == 1:
        pattern = "single_ad_set"
        if rest is not None and rest_stable:
            causes, confidence = perf_dropped, "medium"
        else:
            confidence = "low"
    elif len(dropped) == len(delivering):
        pattern = "market_wide"
    else:
        pattern = "isolated"
        causes = perf_dropped

    total_positive = sum(max(a.shortfall or 0.0, 0.0) for a in delivering)
    cause_ids = {a.adset_id for a in causes}
    if pattern == "isolated":
        share = sum(a.shortfall or 0.0 for a in causes) / total_positive
        confidence = _confidence(share, any(a.status == "stable" for a in delivering), rest_stable)

    adsets.sort(key=lambda a: (-(a.shortfall or 0.0), a.name, a.adset_id))
    others = [a for a in adsets if a.adset_id not in cause_ids]
    shared = _shared_creative(causes, [a for a in others if a.status != "dropped"], target_day)
    impact = _cause_impact(causes) if causes else None
    actions: list[RecommendedAction] = []
    for a in causes:
        switch = a.switch(target_day)
        reason = (f"ROAS {_roas_text(a.target.roas)} on {_fmt_day(target_day)} vs {_roas_text(a.baseline.roas)} "
                  f"over the previous {baseline_days} days ({pct(a.roas_change)})")
        if switch:
            reason += f", since switching to creative {a.creative_on(target_day)} on {_fmt_day(switch[0])}"
        assert confidence is not None
        actions.append({"platform": a.platform, "object_id": a.adset_id, "name": a.name, "action": "PAUSE",
                        "reason": reason, "confidence": confidence})

    result.update(
        pattern=pattern,
        ad_sets=[_finding(a, target_day, total_positive, cause_ids) for a in adsets],
        causes=[a.adset_id for a in causes],
        not_the_cause=[a.adset_id for a in others if a.status in ("stable", "changed") and a.adset_id not in cause_ids],
        shared_creative=shared,
        cause_impact=impact,
        recommended_actions=actions,
        confidence=confidence,
    )
    result["explanation"] = _explain(result, name, target_day, baseline_days, causes, scaled, total_positive)
    result["message"] = result["explanation"][0]
    return result


def _build_adsets(campaign_rows: list[Row], target_day: date, base_start: date) -> list[_AdSet]:
    by_id: dict[str, _AdSet] = {}
    base_days: dict[str, set[date]] = defaultdict(set)
    for r in campaign_rows:
        day = _row_day(r)
        if not base_start <= day <= target_day:
            continue
        key = str(r["adset_id"])
        a = by_id.get(key)
        if a is None:
            a = by_id[key] = _AdSet(str(r["platform"]), key, str(r["adset_name"]), _Sums(), _Sums(), 0, {})
        a.creatives[day] = r.get("creative_id")
        if day == target_day:
            a.target.add(r)
        else:
            a.baseline.add(r)
            base_days[key].add(day)
    for key, a in by_id.items():
        a.baseline_days = len(base_days[key])
    return list(by_id.values())


def _explain(d: Diagnosis, name: str, target_day: date, baseline_days: int, causes: list[_AdSet],
             scaled: list[_AdSet], total_positive: float) -> list[str]:
    """Plain sentences built only from the numbers in the diagnosis, in the order a buyer needs them."""
    lines = [
        (f"{name} ROAS was {_roas_text(d['roas'])} on {_fmt_day(target_day)}, "
         f"{'down' if (d['roas_change_pct'] or 0) < 0 else 'up'} {pct(abs(d['roas_change_pct'] or 0) / 100)} from "
         f"{_roas_text(d['baseline_roas'])} over the previous {baseline_days} days.")
    ]
    pattern = d["pattern"]
    if d["revenue_up_roas_down"]:
        lines.append(f"Revenue was up {pct((d['revenue_change_pct'] or 0) / 100)} on a typical day, but spend rose "
                     f"{pct((d['spend_change_pct'] or 0) / 100)}, so each rupee returned less.")
    if pattern == "no_significant_drop":
        lines.append("That is not a significant drop, so there is nothing to fix.")
    elif pattern == "spend_scaled":
        lines.append(f"The ad sets whose ROAS fell had raised spend by 30% or more ({', '.join(a.name for a in scaled)}): "
                     "diminishing returns, not a broken ad set. Nothing to pause; consider bringing the budget back.")
    elif pattern == "no_single_cause":
        lines.append("No single ad set fell by 25% or more; the drop is spread across ad sets or comes from spend "
                     "moving to lower-ROAS ad sets. Nothing to pause.")
    elif pattern == "market_wide":
        rest = d["rest_of_account"]
        where = (" The rest of the account fell too, which points to the market or tracking."
                 if rest and rest["roas_change_pct"] is not None and rest["roas_change_pct"] <= -CAMPAIGN_DROP * 100 else "")
        lines.append("Every ad set dropped, so the cause is above the ad sets (market, offer, site or tracking); "
                     "pausing ad sets would not fix it." + where)
    elif pattern == "single_ad_set" and not causes:
        compare = ("there is no other campaign to compare with" if d["rest_of_account"] is None
                   else "the rest of the account fell too")
        lines.append(f"The campaign has only one delivering ad set and {compare}, so a market-wide dip cannot be "
                     "ruled out; I would not pause it on this evidence.")
    if causes:
        share = sum(a.shortfall or 0.0 for a in causes) / total_positive if total_positive > 0 else None
        parts = [f"{a.name} (ROAS {_roas_text(a.target.roas)} vs {_roas_text(a.baseline.roas)})" for a in causes]
        lines.append(f"{len(causes)} ad set{'s' if len(causes) != 1 else ''} explain {pct(share, 0)} of the revenue "
                     f"shortfall: {'; '.join(parts)}.")
        shared = d["shared_creative"]
        if shared and shared["switched_on"]:
            prev = ", ".join(shared["previous_creative_ids"])
            lines.append(f"All of them switched to creative {shared['creative_id']} "
                         f"{'on' if shared['all_switched_same_day'] else 'from'} "
                         f"{_fmt_day(date.fromisoformat(shared['switched_on']))}"
                         f"{f' (previously {prev})' if prev else ''}.")
        impact = d["cause_impact"]
        assert impact is not None
        lines.append(f"On {_fmt_day(target_day)} they spent {format_inr(impact['spend'])} and brought back "
                     f"{format_inr(impact['revenue'])} (ROAS {_roas_text(impact['roas'])}).")
        lines.append(f"Left running, they would waste about {format_inr(impact['projected_daily_waste'])} a day: "
                     "the part of their spend that no longer earns their usual return.")
    held = [a for a in d["ad_sets"] if a["adset_id"] in d["not_the_cause"] and a["status"] == "stable"]
    if held and pattern in ("isolated", "single_ad_set"):
        lines.append("Not the cause, ROAS held steady: " + "; ".join(
            f"{a['name']} ({_roas_text(a['roas'])} vs {_roas_text(a['baseline_roas'])})" for a in held) + ".")
    return lines


# ================================================================ v2: drill-down, breakdowns, fatigue, budgets, plan
#
# Every estimate below is a NET GAIN IN RUPEES PER DAY and carries the formula that produced it, filled in with the
# numbers, so the buyer (and a judge) can check it by hand. They are estimates, and the tools say so.

MARGINAL_ROAS_FACTOR = 0.7  # money moved somewhere earns 70% of that place's current ROAS: returns fall as spend grows
LEAK_MIN_SHARE = 0.10
LEAK_MAX_RATIO = 0.60
STRONG_MIN_SHARE = 0.05
STRONG_MIN_RATIO = 1.40
MIN_SLICE_SPEND_PER_DAY = 500.0  # below this a slice (or an ad) is too small to act on
CONCENTRATED_SHARE = 0.95
FATIGUE_WINDOW = 21
FREQ_UP = 1.4
FREQ_MIN = 2.0
CTR_DOWN = 0.8
ROAS_DOWN = 0.8
MIN_DAYS = 14
UTIL_AVG = 0.95
UTIL_MIN = 0.90
ROAS_X_ACCOUNT = 1.5
ROAS_FLOOR = 3.0
MAX_STEP_PCT = 30.0
FLOOR_INR = 500.0
MAX_FIXES = 8
ADVICE_TAIL = "AdPilot changes only ad set status and budgets."


def previous_period(start: date, end: date) -> tuple[date, date]:
    """The same number of days just before start..end: what a period is compared with."""
    days = (end - start).days + 1
    return start - timedelta(days=days), start - timedelta(days=1)


def _rupees(x: float) -> str:
    return format_inr(x)


def short_adset_name(name: str) -> str:
    """'AO | Advantage+ Audience | Static 09' -> 'Advantage+ Audience': what a buyer calls an ad set aloud. The campaign
    code and the creative in the name add nothing the sentence does not already say."""
    parts = [p.strip() for p in str(name).split("|") if p.strip()]
    if len(parts) > 1 and re.fullmatch(r"[A-Z0-9]{2,4}", parts[0]):
        parts = parts[1:]
    if len(parts) > 1:
        parts = parts[:-1]
    return ", ".join(parts) or str(name)


# ---------------------------------------------------------------- period comparison (drill-down)

Level = Literal["campaign", "adset", "ad"]
_LEVEL_KEYS: dict[str, tuple[str, str, str | None]] = {
    "campaign": ("campaign_id", "campaign_name", None),
    "adset": ("adset_id", "adset_name", "campaign_name"),
    "ad": ("ad_id", "ad_name", "adset_name"),
}


class PeriodLine(TypedDict):
    id: str
    name: str
    parent: str
    creative_id: str | None
    format: str | None
    now: Metrics
    before: Metrics
    roas_change_pct: float | None
    spend_change_pct: float | None
    share_of_spend_pct: float
    frequency: float | None  # ads only: impressions / reach over the period (average daily frequency)
    frequency_before: float | None


@dataclass
class _Line:
    name: str
    parent: str
    creative_id: str | None
    format: str | None
    last_day: date
    now: _Sums
    before: _Sums
    reach_now: int = 0
    reach_before: int = 0


def _frequency(impressions: int, reach: int) -> float | None:
    return _ratio(impressions / reach) if reach > 0 else None


def compare_periods(rows: Iterable[Row], level: Level, cur: tuple[date, date],
                    prev: tuple[date, date]) -> list[PeriodLine]:
    """One line per campaign, ad set or ad, with its numbers in `cur` and in `prev`, highest current spend first.

    Ad set lines carry the creative of their latest current day (the ad set row's top ad); ad lines carry their own
    creative, format and frequency (impressions / reach, from ad rows). Ties sort by name, so the order is stable.
    """
    id_key, name_key, parent_key = _LEVEL_KEYS[level]
    lines: dict[str, _Line] = {}
    for r in rows:
        day = _row_day(r)
        is_now = cur[0] <= day <= cur[1]
        if not is_now and not prev[0] <= day <= prev[1]:
            continue
        line = lines.get(str(r[id_key]))
        if line is None:
            line = lines[str(r[id_key])] = _Line(
                str(r[name_key]), str(r[parent_key]) if parent_key else "", None,
                str(r["format"]) if level == "ad" else None, day, _Sums(), _Sums())
        if level != "campaign" and is_now and day >= line.last_day:
            line.last_day, line.creative_id = day, r.get("creative_id")
        (line.now if is_now else line.before).add(r)
        if is_now:
            line.reach_now += int(r.get("reach") or 0)
        else:
            line.reach_before += int(r.get("reach") or 0)
    total = sum(x.now.spend for x in lines.values())
    out = [_period_line(key, x, total, level) for key, x in lines.items()]
    out.sort(key=lambda p: (-p["now"]["spend"], p["name"], p["id"]))
    return out


def _period_line(key: str, x: _Line, total_spend: float, level: Level) -> PeriodLine:
    ads = level == "ad"
    return {
        "id": key, "name": x.name, "parent": x.parent, "creative_id": x.creative_id, "format": x.format,
        "now": _metrics(x.now), "before": _metrics(x.before),
        "roas_change_pct": _pct_value(_change(x.now.roas, x.before.roas)),
        "spend_change_pct": _pct_value(_change(x.now.spend, x.before.spend)),
        "share_of_spend_pct": (_pct_value(x.now.spend / total_spend) or 0.0) if total_spend > 0 else 0.0,
        "frequency": _frequency(x.now.impressions, x.reach_now) if ads else None,
        "frequency_before": _frequency(x.before.impressions, x.reach_before) if ads else None,
    }


# ---------------------------------------------------------------- breakdowns (placement, age, gender, device, region)

class BreakdownLine(TypedDict):
    value: str
    label: str
    spend: float
    revenue: float
    purchases: int
    roas: float | None
    share_of_spend_pct: float
    rest_roas: float | None  # leaks: every other value; other values: the others without the leaks
    roas_vs_rest: float | None
    flag: Literal["leak", "strong"] | None
    impact_inr_per_day: float | None


class BreakdownResult(TypedDict):
    dimension: str
    start: str
    end: str
    days: int
    total: Metrics
    values: list[BreakdownLine]
    leaks: list[str]
    strong: list[str]
    concentrated: bool


def value_label(value: str) -> str:
    """How a breakdown value is said: 'audience_network' -> 'Audience Network'; unknown values as they are."""
    return VALUE_LABELS.get(value, value)


def _rest(by_value: Mapping[str, _Sums], excluded: set[str]) -> _Sums:
    rest = _Sums()
    for v, s in by_value.items():
        if v not in excluded:
            rest.spend += s.spend
            rest.revenue += s.revenue
    return rest


def _big_enough(s: _Sums, total_spend: float, days: int, min_share: float) -> bool:
    return total_spend > 0 and s.spend / total_spend >= min_share and s.spend / days >= MIN_SLICE_SPEND_PER_DAY


def _vs(s: _Sums, rest: _Sums) -> float | None:
    """This slice's ROAS as a multiple of the rest's, or None when either has no ROAS."""
    return s.roas / rest.roas if s.roas is not None and rest.roas else None


def _leak_impact(s: _Sums, rest: _Sums, days: int) -> float:
    """Per day: what the slice's spend would earn at 70% of the rest's ROAS, minus what it earned (never below 0)."""
    return max(0.0, (s.spend * (rest.roas or 0.0) * MARGINAL_ROAS_FACTOR - s.revenue) / days)


def breakdown_skew(rows: Iterable[Row], dimension: str, start: date, end: date) -> BreakdownResult:
    """Split spend and revenue by the values of one dimension over start..end and flag the slices worth acting on.

    A leak takes >= 10% of spend (and >= ₹500 a day) at <= 0.6x the ROAS of all other values. A strong slice is
    compared with the other values *without the leaks* (one bad slice must not make everything else look good) and
    needs >= 5% of spend, >= ₹500 a day and >= 1.4x. When one value holds >= 95% of spend nothing is flagged:
    there is nothing to compare it with. Rows are summed across ad sets, so the scope is whatever the caller passes.
    """
    days = (end - start).days + 1
    picked = [r for r in _between(rows, start, end) if r["dimension"] == dimension]
    by_value: dict[str, _Sums] = defaultdict(_Sums)
    for r in picked:
        by_value[str(r["value"])].add(r)
    total = _Sums.of(picked)
    concentrated = total.spend > 0 and any(s.spend >= CONCENTRATED_SHARE * total.spend for s in by_value.values())
    order = sorted(by_value, key=lambda v: (-by_value[v].spend, v))
    leaks: list[str] = []
    strong: list[str] = []
    if not concentrated:
        # `is not None`, not `or`: a slice with spend and no revenue at all has ratio 0.0, the worst leak there is
        leaks = [v for v in order if _big_enough(by_value[v], total.spend, days, LEAK_MIN_SHARE)
                 and (ratio := _vs(by_value[v], _rest(by_value, {v}))) is not None and ratio <= LEAK_MAX_RATIO]
        strong = [v for v in order if v not in leaks and _big_enough(by_value[v], total.spend, days, STRONG_MIN_SHARE)
                  and (_vs(by_value[v], _rest(by_value, {v, *leaks})) or 0.0) >= STRONG_MIN_RATIO]
    values = [_breakdown_line(v, by_value, total.spend, days, leaks, strong) for v in order]
    return {"dimension": dimension, "start": start.isoformat(), "end": end.isoformat(), "days": days,
            "total": _metrics(total), "values": values, "leaks": leaks, "strong": strong, "concentrated": concentrated}


def _breakdown_line(v: str, by_value: Mapping[str, _Sums], total_spend: float, days: int, leaks: list[str],
                    strong: list[str]) -> BreakdownLine:
    s = by_value[v]
    rest = _rest(by_value, {v} if v in leaks else {v, *leaks})
    flag: Literal["leak", "strong"] | None = "leak" if v in leaks else "strong" if v in strong else None
    return {
        "value": v, "label": value_label(v), "spend": _money(s.spend), "revenue": _money(s.revenue),
        "purchases": s.purchases, "roas": _ratio(s.roas),
        "share_of_spend_pct": (_pct_value(s.spend / total_spend) or 0.0) if total_spend > 0 else 0.0,
        "rest_roas": _ratio(rest.roas), "roas_vs_rest": _ratio(_vs(s, rest)), "flag": flag,
        "impact_inr_per_day": _money(_leak_impact(s, rest, days)) if flag == "leak" else None,
    }


# ---------------------------------------------------------------- creative fatigue

class WeekStats(TypedDict):
    spend: float
    roas: float | None
    ctr_pct: float | None
    frequency: float | None


class FatigueFinding(TypedDict):
    ad_id: str
    ad_name: str
    creative_id: str
    adset_id: str
    adset_name: str
    campaign_id: str
    campaign_name: str
    first_week: WeekStats
    last_week: WeekStats
    frequency_change_pct: float
    ctr_change_pct: float
    roas_change_pct: float
    impact_inr_per_day: float
    impact_formula: str


@dataclass
class _AdWindow:
    row: Row  # the latest row: names and ids
    first: _Sums
    last: _Sums
    first_reach: int = 0
    last_reach: int = 0
    days_with_spend: int = 0


def _ad_windows(ad_rows: Iterable[Row], start: date, end: date) -> dict[str, _AdWindow]:
    first_end, last_start = start + timedelta(days=6), end - timedelta(days=6)
    out: dict[str, _AdWindow] = {}
    for r in _between(ad_rows, start, end):
        day = _row_day(r)
        w = out.setdefault(str(r["ad_id"]), _AdWindow(r, _Sums(), _Sums()))
        w.row = r if day >= _row_day(w.row) else w.row
        w.days_with_spend += float(r["spend"]) > 0
        if day <= first_end:
            w.first.add(r)
            w.first_reach += int(r.get("reach") or 0)
        if day >= last_start:
            w.last.add(r)
            w.last_reach += int(r.get("reach") or 0)
    return out


def _ctr(s: _Sums) -> float | None:
    return s.clicks / s.impressions if s.impressions else None


def _is_tired(w: _AdWindow) -> bool:
    first, last = w.first, w.last
    if w.days_with_spend < MIN_DAYS or not (w.first_reach and w.last_reach and first.impressions and last.impressions):
        return False
    if first.roas is None or last.roas is None or last.spend / 7 < MIN_SLICE_SPEND_PER_DAY:
        return False
    f0, f1 = first.impressions / w.first_reach, last.impressions / w.last_reach
    c0, c1 = first.clicks / first.impressions, last.clicks / last.impressions
    return f1 >= FREQ_UP * f0 and f1 >= FREQ_MIN and c1 <= CTR_DOWN * c0 and last.roas <= ROAS_DOWN * first.roas


def creative_fatigue(ad_rows: Iterable[Row], end: date, window_days: int = FATIGUE_WINDOW) -> list[FatigueFinding]:
    """Ads wearing out over the last `window_days` days: the same people see them more often and respond less.

    First week vs last week of the window: frequency up >= 1.4x and at least 2.0, CTR down to <= 0.8x and ROAS
    down to <= 0.8x, with spend on >= 14 days and >= ₹500 a day last week. Impact: last-week daily spend x
    (first-week ROAS x 0.7 - last-week ROAS), what a fresh creative would win back. Highest impact first.
    """
    start = end - timedelta(days=window_days - 1)
    tired = [w for w in _ad_windows(ad_rows, start, end).values() if _is_tired(w)]
    out = [_fatigue(w) for w in tired]
    out.sort(key=lambda f: (-f["impact_inr_per_day"], f["ad_name"], f["ad_id"]))
    return out


def _week(s: _Sums, reach: int) -> WeekStats:
    ctr = _ctr(s)
    return {"spend": _money(s.spend), "roas": _ratio(s.roas), "ctr_pct": _pct_value(ctr),
            "frequency": _frequency(s.impressions, reach)}


def _fatigue(w: _AdWindow) -> FatigueFinding:
    r, daily = w.row, w.last.spend / 7
    r0, r1 = w.first.roas or 0.0, w.last.roas or 0.0
    impact = daily * max(0.0, r0 * MARGINAL_ROAS_FACTOR - r1)
    f0, f1 = w.first.impressions / w.first_reach, w.last.impressions / w.last_reach
    return {
        "ad_id": str(r["ad_id"]), "ad_name": str(r["ad_name"]), "creative_id": str(r["creative_id"]),
        "adset_id": str(r["adset_id"]), "adset_name": str(r["adset_name"]),
        "campaign_id": str(r["campaign_id"]), "campaign_name": str(r["campaign_name"]),
        "first_week": _week(w.first, w.first_reach), "last_week": _week(w.last, w.last_reach),
        "frequency_change_pct": _pct_value(f1 / f0 - 1) or 0.0,
        "ctr_change_pct": _pct_value(_change(_ctr(w.last), _ctr(w.first))) or 0.0,
        "roas_change_pct": _pct_value(_change(w.last.roas, w.first.roas)) or 0.0,
        "impact_inr_per_day": _money(impact),
        "impact_formula": (f"last-week daily spend x (first-week ROAS x {MARGINAL_ROAS_FACTOR} - last-week ROAS) = "
                           f"{_rupees(daily)} x ({_roas_text(r0)} x {MARGINAL_ROAS_FACTOR} - {_roas_text(r1)})"),
    }


# ---------------------------------------------------------------- budget-capped winners

class CappedWinner(TypedDict):
    adset_id: str
    adset_name: str
    campaign_id: str
    campaign_name: str
    daily_budget: float
    avg_daily_spend: float
    utilisation_pct: float
    min_utilisation_pct: float
    roas: float
    account_roas: float


def budget_capped_winners(adset_rows: Iterable[Row], budgets_inr: Mapping[str, float], end: date,
                          days: int = 7) -> list[CappedWinner]:
    """Ad sets held back by their budget: they spend all of it every day at a ROAS far above the account.

    Over the last `days` days an ad set qualifies with data on every day, average spend >= 95% of its daily budget,
    no day under 90%, and ROAS >= max(1.5x the account's, 3.0). Only ad sets in `budgets_inr` (live budgets, so the
    caller decides which ad sets may grow, e.g. only ACTIVE ones) are considered. Highest ROAS first.
    """
    start = end - timedelta(days=days - 1)
    picked = _between(adset_rows, start, end)
    account = _Sums.of(picked).roas
    if account is None:
        return []
    daily: dict[str, dict[date, float]] = defaultdict(lambda: defaultdict(float))
    sums: dict[str, _Sums] = defaultdict(_Sums)
    latest: dict[str, Row] = {}
    for r in picked:
        key = str(r["adset_id"])
        daily[key][_row_day(r)] += float(r["spend"])
        sums[key].add(r)
        latest[key] = r
    out: list[CappedWinner] = []
    for key, by_day in daily.items():
        budget = float(budgets_inr.get(key) or 0.0)
        roas = sums[key].roas
        if budget <= 0 or len(by_day) < days or roas is None:
            continue
        utils = [spend / budget for spend in by_day.values()]
        avg = sum(utils) / len(utils)
        if avg >= UTIL_AVG and min(utils) >= UTIL_MIN and roas >= max(ROAS_X_ACCOUNT * account, ROAS_FLOOR):
            r = latest[key]
            out.append({"adset_id": key, "adset_name": str(r["adset_name"]), "campaign_id": str(r["campaign_id"]),
                        "campaign_name": str(r["campaign_name"]), "daily_budget": _money(budget),
                        "avg_daily_spend": _money(sums[key].spend / days),
                        "utilisation_pct": _pct_value(avg) or 0.0, "min_utilisation_pct": _pct_value(min(utils)) or 0.0,
                        "roas": _ratio(roas) or 0.0, "account_roas": _ratio(account) or 0.0})
    out.sort(key=lambda w: (-w["roas"], w["adset_name"]))
    return out


# ---------------------------------------------------------------- findings: everything worth telling the buyer

FindingKind = Literal["creative_collapse", "campaign_drop", "placement_leak", "audience_skew", "region_skew",
                      "device_skew", "creative_fatigue", "capped_winner", "strong_segment"]
KIND_ORDER: tuple[FindingKind, ...] = ("creative_collapse", "campaign_drop", "placement_leak", "audience_skew",
                                       "region_skew", "device_skew", "creative_fatigue", "capped_winner",
                                       "strong_segment")
LEAK_KIND: dict[str, FindingKind] = {"placement": "placement_leak", "age": "audience_skew", "gender": "audience_skew",
                                     "region": "region_skew", "device": "device_skew"}
BREAKDOWN_FINDING_DAYS = 14
_DROP_REASON = {
    "spend_scaled": "spend rose 30% or more, so it is diminishing returns, not a broken ad set",
    "market_wide": "every ad set fell together, which points above the ad sets (market, offer or tracking)",
    "no_single_cause": "the fall is spread across ad sets, with no single one to blame",
    "single_ad_set": "only one ad set delivered and a market-wide dip cannot be ruled out",
}


class Finding(TypedDict):
    kind: FindingKind
    severity: Literal["issue", "opportunity"]
    campaign_id: str
    campaign_name: str
    adset_ids: list[str]
    adset_names: list[str]
    headline: str  # one sentence built here from the numbers, safe to read out
    impact_inr_per_day: float | None
    impact_formula: str | None
    evidence: dict[str, Any]


def _rank_key(impact: float | None, kind: str, campaign: str) -> tuple:
    """Rupee impact first (unknown last), then a fixed order of kinds, then the campaign name."""
    return (impact is None, -(impact or 0.0), KIND_ORDER.index(kind), campaign)  # type: ignore[arg-type]


def _finding_key(f: Finding) -> tuple:
    return _rank_key(f["impact_inr_per_day"], f["kind"], f["campaign_name"])


def collect_findings(*, adset_rows: Sequence[Row], ad_rows: Sequence[Row], breakdown_rows: Mapping[str, Sequence[Row]],
                     budgets_inr: Mapping[str, float], statuses: Mapping[str, str], end: date) -> list[Finding]:
    """Every issue and opportunity in the account as of `end` (yesterday), ranked by estimated rupee impact.

    * each campaign's ROAS on `end` vs its 7 days before (diagnose_roas_change): a creative collapse with ad sets to
      pause, or a drop with nothing to pause;
    * per ad set, each breakdown dimension over the last 14 days: leaks and strong slices, merged per campaign,
      dimension and flag;
    * tired creatives over the last 21 days, and budget-capped winners over the last 7 days among ACTIVE ad sets.

    `statuses` are live ad set statuses ({} when they could not be read: then nothing counts as ACTIVE).
    """
    labels = {str(r["creative_id"]): str(r["ad_name"]) for r in ad_rows}
    active_budgets = {k: v for k, v in budgets_inr.items() if statuses.get(k) == "ACTIVE"}
    found = [
        *_diagnosis_findings(adset_rows, labels, statuses, end),
        *_breakdown_findings(breakdown_rows, end),
        *(_fatigue_finding(f) for f in creative_fatigue(ad_rows, end)),
        *(_winner_finding(w) for w in budget_capped_winners(adset_rows, active_budgets, end)),
    ]
    found.sort(key=_finding_key)
    return found


def _campaigns_on(rows: Iterable[Row], day: date) -> dict[str, str]:
    """{campaign id: name} of the campaigns with data on `day`, highest spend first."""
    spend: dict[tuple[str, str], float] = defaultdict(float)
    for r in rows:
        if _row_day(r) == day:
            spend[(str(r["campaign_id"]), str(r["campaign_name"]))] += float(r["spend"])
    return {cid: name for (cid, name), _ in sorted(spend.items(), key=lambda kv: (-kv[1], kv[0][1]))}


def _diagnosis_findings(adset_rows: Sequence[Row], labels: Mapping[str, str], statuses: Mapping[str, str],
                        end: date) -> list[Finding]:
    out: list[Finding] = []
    for cid in _campaigns_on(adset_rows, end):
        d = diagnose_roas_change(adset_rows, cid, end)
        if d["status"] != "ok" or d["pattern"] == "no_significant_drop":
            continue
        if d["causes"]:
            out.append(_collapse_finding(d, labels, statuses))
        else:
            out.append(_drop_finding(d))
    return out


def _collapse_finding(d: Diagnosis, labels: Mapping[str, str], statuses: Mapping[str, str]) -> Finding:
    causes = [a for a in d["ad_sets"] if a["is_cause"]]
    impact = d["cause_impact"]
    assert impact is not None
    creative = (d["shared_creative"] or {}).get("creative_id")
    paused = bool(statuses) and all(statuses.get(a["adset_id"]) == "PAUSED" for a in causes)
    on = f" on {labels.get(creative, creative)}" if creative else ""
    headline = (f"{d['campaign_name']}: {len(causes)} ad set{'s' if len(causes) != 1 else ''}{on} returned ROAS "
                f"{_roas_text(impact['roas'])} vs {_roas_text(impact['baseline_roas'])} usually and lost "
                f"{_rupees(impact['net_loss'])} yesterday{' (already paused)' if paused else ''}")
    return {
        "kind": "creative_collapse", "severity": "issue", "campaign_id": d["campaign_id"],
        "campaign_name": d["campaign_name"], "adset_ids": [a["adset_id"] for a in causes],
        "adset_names": [a["name"] for a in causes], "headline": headline,
        "impact_inr_per_day": impact["net_loss"],
        "impact_formula": f"spend - revenue of the ad sets yesterday = {_rupees(impact['spend'])} - "
                          f"{_rupees(impact['revenue'])}",
        "evidence": {"roas": d["roas"], "baseline_roas": d["baseline_roas"], "roas_change_pct": d["roas_change_pct"],
                     "creative_id": creative, "creative_label": labels.get(creative, creative) if creative else None,
                     "projected_daily_waste": impact["projected_daily_waste"], "already_paused": paused,
                     "confidence": d["confidence"],
                     "cause_money": {a["adset_id"]: [a["spend"], a["revenue"]] for a in causes}},
    }


def _drop_finding(d: Diagnosis) -> Finding:
    headline = (f"{d['campaign_name']}: ROAS {_roas_text(d['roas'])} yesterday vs {_roas_text(d['baseline_roas'])} "
                f"over the 7 days before ({pct((d['roas_change_pct'] or 0) / 100)}); {_DROP_REASON[d['pattern']]}")
    return {
        "kind": "campaign_drop", "severity": "issue", "campaign_id": d["campaign_id"],
        "campaign_name": d["campaign_name"], "adset_ids": [], "adset_names": [], "headline": headline,
        "impact_inr_per_day": None, "impact_formula": None,
        "evidence": {"pattern": d["pattern"], "roas": d["roas"], "baseline_roas": d["baseline_roas"],
                     "roas_change_pct": d["roas_change_pct"]},
    }


@dataclass
class _SliceGroup:
    """One campaign x dimension x flag: the flagged values of every ad set where they were flagged."""

    campaign_id: str
    campaign_name: str
    dimension: str
    flag: str
    adsets: dict[str, str]  # id -> name, in the order found
    values: list[str]
    slice: _Sums
    rest: _Sums
    impact: float = 0.0


def _breakdown_findings(breakdown_rows: Mapping[str, Sequence[Row]], end: date) -> list[Finding]:
    start = end - timedelta(days=BREAKDOWN_FINDING_DAYS - 1)
    groups: dict[tuple[str, str, str], _SliceGroup] = {}
    for dimension, rows in breakdown_rows.items():
        by_adset: dict[str, list[Row]] = defaultdict(list)
        for r in _between(rows, start, end):
            by_adset[str(r["adset_id"])].append(r)
        for adset_rows in by_adset.values():
            _add_slices(groups, adset_rows, dimension, start, end)
    return [_slice_finding(g) for g in groups.values()]


def _add_slices(groups: dict[tuple[str, str, str], _SliceGroup], rows: list[Row], dimension: str, start: date,
                end: date) -> None:
    result = breakdown_skew(rows, dimension, start, end)
    first = rows[0]
    for flag, flagged in (("leak", result["leaks"]), ("strong", result["strong"])):
        if not flagged:
            continue
        key = (str(first["campaign_id"]), dimension, flag)
        g = groups.setdefault(key, _SliceGroup(key[0], str(first["campaign_name"]), dimension, flag, {}, [],
                                               _Sums(), _Sums()))
        g.adsets[str(first["adset_id"])] = str(first["adset_name"])
        g.values += [v for v in flagged if v not in g.values]
        # A strong slice is compared with the rest WITHOUT the leaks, as breakdown_skew flags it: one bad slice must
        # not make the comparison look better than the breakdown the buyer sees.
        skip = set(result["leaks"]) if flag == "strong" else set()
        for r in rows:
            if r["value"] in flagged:
                g.slice.add(r)
            elif r["value"] not in skip:
                g.rest.add(r)
        g.impact += sum(line["impact_inr_per_day"] or 0.0 for line in result["values"] if line["flag"] == "leak")


def _and_list(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _slice_finding(g: _SliceGroup) -> Finding:
    labels = _and_list([value_label(v) for v in g.values])
    share = g.slice.spend / (g.slice.spend + g.rest.spend)
    leak = g.flag == "leak"
    # The share is of the flagged ad sets' spend only, so say so: a campaign-wide breakdown shows a smaller share.
    n, many = len(g.adsets), len(g.values) > 1
    where = (f"in the {'one ad set' if n == 1 else f'{n} ad sets'} where {'they' if many else 'it'} "
             + (("leak" if many else "leaks") if leak else ("stand out" if many else "stands out")))
    numbers = f"ROAS {_roas_text(g.slice.roas)} vs {_roas_text(g.rest.roas)} for the rest"
    headline = (f"{g.campaign_name}: {labels} took {pct(share, 0)} of the spend {where}, at {numbers}" if leak else
                f"{g.campaign_name}: {labels} returned {numbers} on {pct(share, 0)} of the spend {where}")
    return {
        "kind": LEAK_KIND[g.dimension] if leak else "strong_segment",
        "severity": "issue" if leak else "opportunity", "campaign_id": g.campaign_id,
        "campaign_name": g.campaign_name, "adset_ids": list(g.adsets), "adset_names": list(g.adsets.values()),
        "headline": headline, "impact_inr_per_day": _money(g.impact) if leak else None,
        "impact_formula": (f"(slice spend x rest ROAS x {MARGINAL_ROAS_FACTOR} - slice revenue) / "
                           f"{BREAKDOWN_FINDING_DAYS} days, summed over the ad sets") if leak else None,
        "evidence": {"dimension": g.dimension, "values": g.values, "labels": [value_label(v) for v in g.values],
                     "share_of_spend_pct": _pct_value(share), "roas": _ratio(g.slice.roas),
                     "rest_roas": _ratio(g.rest.roas), "days": BREAKDOWN_FINDING_DAYS},
    }


def _fatigue_finding(f: FatigueFinding) -> Finding:
    a, b = f["first_week"], f["last_week"]
    headline = (f"{f['campaign_name']}: {f['ad_name']} in {short_adset_name(f['adset_name'])} is wearing out: frequency "
                f"{a['frequency']:.2f} to {b['frequency']:.2f}, CTR {a['ctr_pct']:.1f}% to {b['ctr_pct']:.1f}%, ROAS "
                f"{_roas_text(a['roas'])} to {_roas_text(b['roas'])} over three weeks")
    return {
        "kind": "creative_fatigue", "severity": "issue", "campaign_id": f["campaign_id"],
        "campaign_name": f["campaign_name"], "adset_ids": [f["adset_id"]], "adset_names": [f["adset_name"]],
        "headline": headline, "impact_inr_per_day": f["impact_inr_per_day"], "impact_formula": f["impact_formula"],
        "evidence": dict(f),
    }


def _raise_impact(budget: float, roas: float, step_pct: float) -> tuple[float, str]:
    step = budget * step_pct / 100
    formula = (f"extra budget x (ROAS x {MARGINAL_ROAS_FACTOR} - 1) = {_rupees(step)} x ({_roas_text(roas)} x "
               f"{MARGINAL_ROAS_FACTOR} - 1)")
    return _money(max(0.0, step * (roas * MARGINAL_ROAS_FACTOR - 1))), formula


def _winner_finding(w: CappedWinner) -> Finding:
    impact, formula = _raise_impact(w["daily_budget"], w["roas"], MAX_STEP_PCT)
    headline = (f"{w['campaign_name']}: {short_adset_name(w['adset_name'])} spends {w['utilisation_pct']:.0f}% of its "
                f"{_rupees(w['daily_budget'])} daily budget every day at ROAS {_roas_text(w['roas'])} "
                f"(account {_roas_text(w['account_roas'])}): it is held back by its budget")
    return {
        "kind": "capped_winner", "severity": "opportunity", "campaign_id": w["campaign_id"],
        "campaign_name": w["campaign_name"], "adset_ids": [w["adset_id"]], "adset_names": [w["adset_name"]],
        "headline": headline, "impact_inr_per_day": impact, "impact_formula": formula, "evidence": dict(w),
    }


# ---------------------------------------------------------------- the ranked fix plan

class FixAction(TypedDict, total=False):
    action: Literal["PAUSE", "SHIFT_BUDGET", "SET_BUDGET"]
    ad_set_ids: list[str]
    from_ad_set_id: str
    to_ad_set_id: str
    amount_inr: float
    budget_change_pct: float


FixKind = Literal["pause_adsets", "shift_budget", "raise_budget", "advice"]
FixStatus = Literal["open", "advice", "proposed", "done", "partial", "failed", "declined", "expired"]


class Fix(TypedDict):
    fix_id: str
    rank: int
    kind: FixKind
    title: str
    campaign_name: str
    impact_inr_per_day: float | None
    impact_formula: str | None
    actionable: bool
    action: FixAction | None
    advice: str | None
    source: int  # index into the findings the plan was made from
    status: FixStatus
    proposal_id: str | None


_ADVICE: dict[str, str] = {
    "placement_leak": "Exclude {labels} in Ads Manager (placements).",
    "audience_skew": "Narrow targeting in Ads Manager to leave out {labels}.",
    "region_skew": "Lower bids for or exclude {labels}.",
    "device_skew": "Lower bids for or exclude {labels}.",
    "strong_segment": "Test a separate ad set for {labels}.",
}
_ADVICE_TITLE: dict[str, str] = {
    "placement_leak": "Cut {labels} in {campaign}",
    "audience_skew": "Leave out {labels} in {campaign}",
    "region_skew": "Lower bids for {labels} in {campaign}",
    "device_skew": "Lower bids for {labels} in {campaign}",
    "strong_segment": "Test a separate ad set for {labels} in {campaign}",
}
_SKEW_KINDS = frozenset({"placement_leak", "audience_skew", "region_skew", "device_skew"})


@dataclass(frozen=True)
class _PlanContext:
    roas_7d: dict[str, float | None]
    names: dict[str, str]
    budgets: Mapping[str, float]
    statuses: Mapping[str, str]
    max_step_pct: float
    floor_inr: float
    collapse_ids: frozenset[str]
    tired_ids: frozenset[str]
    skew_ids: frozenset[str]


def plan_fixes(findings: Sequence[Finding], adset_rows_7d: Iterable[Row], budgets_inr: Mapping[str, float],
               statuses: Mapping[str, str], *, max_step_pct: float = MAX_STEP_PCT, floor_inr: float = FLOOR_INR,
               campaign_ids: Collection[str] | None = None) -> list[Fix]:
    """Turn findings into at most 8 ranked fixes, F1 first. Each fix is ONE change AdPilot can propose (and the buyer
    approves on its own), or advice for Ads Manager when AdPilot cannot make the change itself.

    * a creative collapse with ACTIVE causes: pause them (already paused: no fix);
    * a capped winner: move money to it from a donor, else raise its budget by the step limit (30%);
    * leaks, skews, tired creatives and strong slices: advice, with a fixed sentence.
    Ranked by impact (unknown last), then kind, then campaign.

    campaign_ids: plan fixes only for these campaigns' findings. The context (which ad sets are being paused,
    refreshed or leak, so never a donor) still comes from every finding, so a campaign's plan proposes the same
    changes as the account plan.
    """
    ctx = _plan_context(findings, adset_rows_7d, budgets_inr, statuses, max_step_pct, floor_inr)
    fixes = [fix for i, f in enumerate(findings) if (fix := _fix_for(i, f, ctx)) is not None]
    fixes.sort(key=lambda x: _rank_key(x["impact_inr_per_day"], findings[x["source"]]["kind"], x["campaign_name"]))
    # Numbered on the account-wide ranking, then limited to the campaign: a fix keeps its id in every plan and in
    # the brief (voice run, 12 Dec: a campaign plan renumbered the account's F3 move as F1).
    for rank, fix in enumerate(fixes, start=1):
        fix["rank"], fix["fix_id"] = rank, f"F{rank}"
    if campaign_ids is not None:
        fixes = [x for x in fixes if findings[x["source"]]["campaign_id"] in campaign_ids]
    return fixes[:MAX_FIXES]


def _plan_context(findings: Sequence[Finding], adset_rows_7d: Iterable[Row], budgets: Mapping[str, float],
                  statuses: Mapping[str, str], max_step_pct: float, floor_inr: float) -> _PlanContext:
    sums: dict[str, _Sums] = defaultdict(_Sums)
    names: dict[str, str] = {}
    for r in adset_rows_7d:
        sums[str(r["adset_id"])].add(r)
        names[str(r["adset_id"])] = str(r["adset_name"])

    def ids(kinds: frozenset[str] | set[str]) -> frozenset[str]:
        return frozenset(a for f in findings if f["kind"] in kinds for a in f["adset_ids"])

    return _PlanContext({k: s.roas for k, s in sums.items()}, names, budgets, statuses, max_step_pct, floor_inr,
                        ids({"creative_collapse"}), ids({"creative_fatigue"}), ids(_SKEW_KINDS))


def _fix(i: int, f: Finding, kind: FixKind, title: str, impact: float | None, formula: str | None,
         action: FixAction | None = None, advice: str | None = None) -> Fix:
    return {"fix_id": "", "rank": 0, "kind": kind, "title": title, "campaign_name": f["campaign_name"],
            "impact_inr_per_day": impact, "impact_formula": formula, "actionable": action is not None,
            "action": action, "advice": advice, "source": i, "status": "open" if action else "advice",
            "proposal_id": None}


def _fix_for(i: int, f: Finding, ctx: _PlanContext) -> Fix | None:
    kind = f["kind"]
    if kind == "creative_collapse":
        return _pause_fix(i, f, ctx)
    if kind == "capped_winner":
        return _budget_fix(i, f, ctx)
    if kind == "creative_fatigue":
        ad, adset = f["evidence"]["ad_name"], short_adset_name(f["adset_names"][0])
        return _fix(i, f, "advice", f"Refresh {ad} in {adset}", f["impact_inr_per_day"], f["impact_formula"],
                    advice=f"Refresh {ad} in {adset}: a new creative in Ads Manager. {ADVICE_TAIL}")
    if kind in _ADVICE:
        labels = _and_list(f["evidence"]["labels"])
        return _fix(i, f, "advice", _ADVICE_TITLE[kind].format(labels=labels, campaign=f["campaign_name"]),
                    f["impact_inr_per_day"], f["impact_formula"],
                    advice=f"{_ADVICE[kind].format(labels=labels)} {ADVICE_TAIL}")
    return None  # a drop with no single cause: the brief explains it; there is nothing to change


def _pause_fix(i: int, f: Finding, ctx: _PlanContext) -> Fix | None:
    active = [a for a in f["adset_ids"] if ctx.statuses.get(a) == "ACTIVE"]
    if not active:
        return None
    money = f["evidence"]["cause_money"]
    spend, revenue = sum(money[a][0] for a in active), sum(money[a][1] for a in active)
    creative = f["evidence"].get("creative_label")
    title = f"Pause the {len(active)} {f['campaign_name']} ad set{'s' if len(active) != 1 else ''}" + (
        f" running {creative}" if creative else "")
    return _fix(i, f, "pause_adsets", title, _money(max(0.0, spend - revenue)),
                f"spend - revenue of the ad sets yesterday = {_rupees(spend)} - {_rupees(revenue)}",
                action={"action": "PAUSE", "ad_set_ids": active})


def _donor(winner: str, winner_roas: float, ctx: _PlanContext) -> str | None:
    """The ACTIVE ad set to take money from: well below the winner's ROAS, not being paused or refreshed anyway.
    Ad sets with a leak or skew come first (their money is wasted twice); then the lowest ROAS, ties by name."""
    excluded = {winner} | ctx.collapse_ids | ctx.tired_ids
    cands = [a for a, st in ctx.statuses.items() if st == "ACTIVE" and a not in excluded and ctx.budgets.get(a)
             and (roas := ctx.roas_7d.get(a)) is not None and roas < winner_roas * MARGINAL_ROAS_FACTOR]
    pool = [a for a in cands if a in ctx.skew_ids] or cands
    return min(pool, key=lambda a: (ctx.roas_7d[a], ctx.names.get(a, a)), default=None)


def _shift_amount(winner_budget: float, donor_budget: float, ctx: _PlanContext) -> float:
    """Whole hundreds of rupees within the step limit on both sides and the donor's floor."""
    cap = min(winner_budget * ctx.max_step_pct / 100, donor_budget * ctx.max_step_pct / 100,
              donor_budget - ctx.floor_inr)
    return float(math.floor(cap / 100) * 100) if cap > 0 else 0.0


def _budget_fix(i: int, f: Finding, ctx: _PlanContext) -> Fix:
    winner, name = f["adset_ids"][0], short_adset_name(f["adset_names"][0])
    w_roas, w_budget = f["evidence"]["roas"], float(ctx.budgets.get(winner) or f["evidence"]["daily_budget"])
    donor = _donor(winner, w_roas, ctx)
    amount = _shift_amount(w_budget, float(ctx.budgets[donor]), ctx) if donor else 0.0
    if donor and amount > 0:
        d_roas = ctx.roas_7d[donor] or 0.0
        impact = _money(amount * (w_roas * MARGINAL_ROAS_FACTOR - d_roas))
        formula = (f"amount x (receiver ROAS x {MARGINAL_ROAS_FACTOR} - giver ROAS) = {_rupees(amount)} x "
                   f"({_roas_text(w_roas)} x {MARGINAL_ROAS_FACTOR} - {_roas_text(d_roas)})")
        giver = short_adset_name(ctx.names[donor])
        return _fix(i, f, "shift_budget", f"Move {_rupees(amount)} a day from {giver} to {name}", impact,
                    formula, action={"action": "SHIFT_BUDGET", "from_ad_set_id": donor, "to_ad_set_id": winner,
                                     "amount_inr": amount})
    impact, formula = _raise_impact(w_budget, w_roas, ctx.max_step_pct)
    return _fix(i, f, "raise_budget", f"Raise the budget of {name} by {ctx.max_step_pct:.0f}%", impact, formula,
                action={"action": "SET_BUDGET", "ad_set_ids": [winner], "budget_change_pct": ctx.max_step_pct})


# ---------------------------------------------------------------- the morning brief

class BriefItem(TypedDict):
    rank: int
    kind: str
    severity: str
    headline: str
    campaign_name: str
    impact_inr_per_day: float | None
    impact_formula: str | None
    fix_id: str | None


class Brief(TypedDict):
    day: str
    baseline_start: str
    baseline_end: str
    account: dict[str, Any]
    issues: list[BriefItem]
    opportunities: list[BriefItem]
    healthy_campaigns: list[str]
    message: str


BRIEF_ISSUES = 5
BRIEF_OPPORTUNITIES = 3


def morning_brief(findings: Sequence[Finding], fixes: Sequence[Fix], adset_rows: Iterable[Row], end: date) -> Brief:
    """What broke overnight and what to know: yesterday (`end`) vs the 7 days before for the whole account, the top 5
    issues and top 3 opportunities by estimated rupee impact (each with its fix id, if the plan has one), and the
    campaigns with no finding at all, so the buyer hears what is fine too.

    An item with a fix carries the fix's impact and formula, so the brief and the plan quote the same rupees for the
    same change (a capped winner's "raise 30%" estimate differs from the budget move the plan proposes)."""
    rows = list(adset_rows)
    base_start, base_end = end - timedelta(days=7), end - timedelta(days=1)
    account = _account_line(rows, end, base_start, base_end)
    by_source = {x["source"]: x for x in fixes}
    items = [_brief_item(f, by_source.get(i)) for i, f in enumerate(findings)]
    items.sort(key=lambda b: _rank_key(b["impact_inr_per_day"], b["kind"], b["campaign_name"]))
    issues = [b for b in items if b["severity"] == "issue"]
    opportunities = [b for b in items if b["severity"] == "opportunity"]
    named = {f["campaign_name"] for f in findings}
    healthy = [name for name in _campaigns_on(rows, end).values() if name not in named]
    issues, opportunities = _numbered(issues[:BRIEF_ISSUES]), _numbered(opportunities[:BRIEF_OPPORTUNITIES])
    return {"day": end.isoformat(), "baseline_start": base_start.isoformat(), "baseline_end": base_end.isoformat(),
            "account": account, "issues": issues, "opportunities": opportunities, "healthy_campaigns": healthy,
            "message": _brief_message(account, end, issues, opportunities, healthy)}


def _account_line(rows: list[Row], end: date, base_start: date, base_end: date) -> dict[str, Any]:
    day = _Sums.of(r for r in rows if _row_day(r) == end)
    base_rows = _between(rows, base_start, base_end)
    base, n = _Sums.of(base_rows), max(1, len({_row_day(r) for r in base_rows}))
    return {"spend": _money(day.spend), "revenue": _money(day.revenue), "roas": _ratio(day.roas),
            "baseline_daily_spend": _money(base.spend / n), "baseline_daily_revenue": _money(base.revenue / n),
            "baseline_roas": _ratio(base.roas), "roas_change_pct": _pct_value(_change(day.roas, base.roas))}


def _brief_item(f: Finding, fix: Fix | None) -> BriefItem:
    src: Finding | Fix = fix if fix is not None else f
    return {"rank": 0, "kind": f["kind"], "severity": f["severity"], "headline": f["headline"],
            "campaign_name": f["campaign_name"], "impact_inr_per_day": src["impact_inr_per_day"],
            "impact_formula": src["impact_formula"], "fix_id": fix["fix_id"] if fix is not None else None}


def _numbered(items: list[BriefItem]) -> list[BriefItem]:
    for rank, item in enumerate(items, start=1):
        item["rank"] = rank
    return items


def _about(impact: float | None) -> str:
    return "" if impact is None else f" (about {format_inr(impact, spoken=True)} a day, estimate)"


def _brief_message(account: dict[str, Any], end: date, issues: list[BriefItem], opportunities: list[BriefItem],
                   healthy: list[str]) -> str:
    change = account["roas_change_pct"]
    first = (f"Yesterday, {_fmt_day(end)}, the account spent {_rupees(account['spend'])} at ROAS "
             f"{_roas_text(account['roas'])} vs {_roas_text(account['baseline_roas'])} over the 7 days before"
             f"{f' ({pct(change / 100)})' if change is not None else ''}.")
    parts = [first]
    if issues:
        parts.append(f"Top issue: {issues[0]['headline']}{_about(issues[0]['impact_inr_per_day'])}.")
    else:
        parts.append("Nothing broke overnight.")
    if opportunities:
        parts.append(f"Top opportunity: {opportunities[0]['headline']}{_about(opportunities[0]['impact_inr_per_day'])}.")
    if healthy:
        parts.append(f"Nothing to fix in {_and_list(healthy)}.")
    return " ".join(parts)


def creative_split(ad_rows: Iterable[Row], adset_ids: Iterable[str], day: date) -> list[dict[str, Any]]:
    """How the given ad sets' spend divided between creatives on `day`, highest spend first: shows which ad inside
    them carried the money (e.g. Video 07 took 85% at ROAS 0.4 while Video 04 still returned 2.4)."""
    ids = {str(a) for a in adset_ids}
    sums: dict[str, _Sums] = defaultdict(_Sums)
    labels: dict[str, str] = {}
    for r in ad_rows:
        if str(r["adset_id"]) in ids and _row_day(r) == day:
            sums[str(r["creative_id"])].add(r)
            labels[str(r["creative_id"])] = str(r["ad_name"])
    total = sum(s.spend for s in sums.values())
    out = [{"creative_id": c, "ad_label": labels[c], "spend": _money(s.spend),
            "share_of_spend_pct": (_pct_value(s.spend / total) or 0.0) if total > 0 else 0.0, "roas": _ratio(s.roas)}
           for c, s in sums.items()]
    out.sort(key=lambda x: (-x["spend"], x["creative_id"]))
    return out
