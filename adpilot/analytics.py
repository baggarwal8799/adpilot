"""Pure analytics over daily performance rows: no I/O, deterministic, exact.

The agent's read-only tools call these functions and the model only narrates what they return, so every number
here is computed from row sums (never averaged ratios) and rounded once, at the output:
money to the paisa, ROAS to 2 decimals, percentages to 1 decimal. Fields ending in `_pct` are percentages
(-42.8 means -42.8%).

Rows are mappings with the columns of `adpilot.data.schema.PerfRow`; `date` may be an ISO string or a date.
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from difflib import SequenceMatcher
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict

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
    Raises PeriodError for future dates and for text it cannot read.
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
        f"{name} ROAS was {_roas_text(d['roas'])} on {_fmt_day(target_day)}, "
        f"{'down' if (d['roas_change_pct'] or 0) < 0 else 'up'} {pct(abs(d['roas_change_pct'] or 0) / 100)} from "
        f"{_roas_text(d['baseline_roas'])} over the previous {baseline_days} days."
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
