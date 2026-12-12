"""What the product says about the demo story must not change when the dataset grows.

The golden numbers below were captured from the 30-day dataset of the first two Meta campaigns (270 rows) before it
was enlarged, and
the tests run the real tools over the dataset the product actually builds (the catalog `load_catalog_or_scenario`
returns, all three tables from `generate_dataset` with its default history). They pin:

* the 30 most recent days of every original ad set, byte for byte (so every number docs quote holds,
  for the scenario ids AND for a seeded catalog with other ids, as in the cloud);
* the Wedding Season Sale diagnosis for yesterday (culprits, creative, spend, revenue, ROAS, net loss, waste,
  confidence, the explanation text), also when asked by an older name (Diwali / Year-End);
* that no other campaign shows a drop yesterday, and that campaign / ad set names still resolve as before.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import date, timedelta

import pytest

from adpilot import analytics as an
from adpilot.audit import AuditLog
from adpilot.config import Settings
from adpilot.data.catalog import Catalog, catalog_from_scenario
from adpilot.data.simulate import generate_dataset, generate_rows
from adpilot.data.store import PerformanceStore, load_sqlite
from adpilot.gate import ActionGate
from adpilot.tools import AgentTools, load_catalog_or_scenario
from tests.fakes import FakePlatform, adset

DEMO_CAMPAIGN = "Wedding Season Sale"
CULPRITS = {"WS | Women 25-44 | Metros | Video 07", "WS | Men 25-44 | Metros | Video 07",
            "WS | Lookalike 1% Buyers | Video 07"}
ALIASES = ["Wedding Season Sale", "diwali sale", "Year-End Sale", "Year End", "Diwali", "दिवाली सेल", "ईयर एंड सेल",
           "wedding"]

# as_of: (campaign ROAS, baseline ROAS, change %, culprit spend, revenue, ROAS, baseline ROAS, net loss,
#         revenue shortfall, projected daily waste, switch day). 2026-12-04 is the AS_OF pinned for the demo.
GOLDEN: dict[str, tuple] = {
    "2026-12-01": (1.69, 3.07, -45.1, 47306.26, 32616.92, 0.69, 2.91, 14689.34, 105177.31, 36108.52, "2026-11-29"),
    "2026-12-04": (1.72, 3.08, -44.2, 47826.49, 33322.65, 0.70, 2.92, 14503.84, 106519.72, 36429.11, "2026-12-02"),
    "2026-12-05": (1.72, 3.08, -44.1, 47778.63, 33484.44, 0.70, 2.92, 14294.19, 105987.45, 36305.36, "2026-12-03"),
    "2026-12-06": (1.76, 3.08, -42.8, 47653.68, 34089.97, 0.72, 2.91, 13563.71, 104773.77, 35952.48, "2026-12-04"),
    "2027-01-03": (1.72, 3.06, -43.7, 48841.60, 34753.10, 0.71, 2.90, 14088.50, 106899.24, 36857.94, "2027-01-01"),
}
# sha256 of generate_rows(_core(catalog_from_scenario()), as_of, days=30) as captured before the change.
CORE30_SHA = {
    "2026-12-01": "1e5a647e38e8989357660a10727a8010fc4e1c3eef7e145703c813ffecb3525f",
    "2026-12-04": "fcb9ca81c05b178ad8b0245ee8866190c4e513a9cd9c558337449056edf67daa",
    "2026-12-05": "d9c36acdd7e1430ca38125e532a6354fd78b4cb70fcffc3ef148713c6f55b42d",
    "2026-12-06": "9468bed53369be61c3147fd7fa64ef2c9d44a4166e2639680e38232c38d2b908",
    "2027-01-03": "ad7ef65d7670fa196e640e86674de0fa2c5a310dca816f52f3570e41adc89ea3",
}
DEMO_EXPLANATION = [
    "Wedding Season Sale ROAS was 1.72 on 3 Dec 2026, down 44.2% from 3.08 over the previous 7 days.",
    ("3 ad sets explain 100% of the revenue shortfall: WS | Lookalike 1% Buyers | Video 07 (ROAS 0.69 vs 2.90); "
     "WS | Women 25-44 | Metros | Video 07 (ROAS 0.70 vs 2.98); WS | Men 25-44 | Metros | Video 07 (ROAS 0.69 vs 2.89)."),
    "All of them switched to creative WS-VID-07 on 2 Dec 2026 (previously WS-VID-04).",
    "On 3 Dec 2026 they spent ₹47,826 and brought back ₹33,323 (ROAS 0.70).",
    "Left running, they would waste about ₹36,429 a day: the part of their spend that no longer earns their usual return.",
    ("Not the cause, ROAS held steady: WS | Broad India | Static 11 (3.01 vs 3.01); WS | Gifting Interests | Static 11 "
     "(3.34 vs 3.29); WS | Retargeting 30d | Carousel 03 (3.80 vs 3.75)."),
]
# A seeded catalog with other ids (as in the cloud, where the ids are the sandbox's): AS_OF 2026-12-04.
SEEDED_CORE30_SHA = "560e6b520f924a6135a15a3a30d0bf6cff190316ea362220fbbc202a4e687ac1"
SEEDED_IMPACT = {"spend": 47979.29, "revenue": 33768.45, "roas": 0.70, "baseline_roas": 2.91, "net_loss": 14210.84,
                 "revenue_shortfall": 105872.61, "projected_daily_waste": 36376.35}

AS_OFS = list(GOLDEN)


def _sha(rows: list) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def _object_ids(cat: Catalog) -> set[str]:
    return {a["id"] for c in cat["meta"]["campaigns"] for a in c["adsets"]}


ORIGINAL_META = {"ds", "ao"}  # the demo's first two Meta campaigns; the other four joined Meta on 5 Dec (Fix 08)


def _core(cat: Catalog) -> Catalog:
    """Only the original objects (the first two Meta campaigns), whose numbers must never move."""
    cat = copy.deepcopy(cat)
    cat["meta"]["campaigns"] = [c for c in cat["meta"]["campaigns"] if c["key"] in ORIGINAL_META]
    return cat


def _seeded(cat: Catalog) -> Catalog:
    cat = copy.deepcopy(cat)
    for i, c in enumerate(cat["meta"]["campaigns"]):
        c["id"] = f"23850000000000{i}"
        for j, a in enumerate(c["adsets"]):
            a["id"] = f"2385000000001{i}{j}"
    return cat


async def _no_sleep(_):
    return None


def _tools(tmp_path, monkeypatch, as_of: date, *, core_only: bool = False, catalog_file: Catalog | None = None,
           tag: str = "p") -> tuple[AgentTools, list[dict], Catalog]:
    """AgentTools over the dataset the product builds (or, with core_only, a 30-day one of the seeded campaigns).

    Only the original (seeded) objects exist on the fake platforms, as on the real sandbox.
    """
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / f"{tag}.db"))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / f"{tag}.jsonl"))
    monkeypatch.setenv("AS_OF", as_of.isoformat())
    monkeypatch.delenv("CATALOG_JSON", raising=False)
    path = tmp_path / f"{tag}-catalog.json"
    if catalog_file is not None:
        path.write_text(json.dumps(catalog_file), encoding="utf-8")
    monkeypatch.setenv("CATALOG_PATH", str(path))
    s = Settings()
    seeded = catalog_file if catalog_file is not None else catalog_from_scenario()
    if core_only:
        cat, data = seeded, generate_dataset(seeded, as_of, days=30)
    else:
        cat = load_catalog_or_scenario(s)
        data = generate_dataset(cat, as_of)
    rows = data.adsets
    load_sqlite(rows, s.sqlite_path, data.ads, data.breakdowns)
    meta = FakePlatform("meta", [adset(a["id"], a["name"], budget=a["daily_budget_minor"], campaign=c["id"])
                                 for c in seeded["meta"]["campaigns"] for a in c["adsets"]])
    plats = {"meta": meta}
    gate = ActionGate(plats, AuditLog(s), s, sleep=_no_sleep)
    return AgentTools(s, PerformanceStore(s), plats, gate, cat), rows, cat


# ---------------------------------------------------------------- the original rows


@pytest.mark.parametrize("as_of", AS_OFS)
def test_original_objects_last_30_days_are_byte_identical(tmp_path, monkeypatch, as_of):
    day = date.fromisoformat(as_of)
    core = _core(catalog_from_scenario())
    assert _sha(generate_rows(core, day, days=30)) == CORE30_SHA[as_of]
    _, rows, _ = _tools(tmp_path, monkeypatch, day)
    ids, start = _object_ids(core), (day - timedelta(days=30)).isoformat()
    assert _sha([r for r in rows if r["adset_id"] in ids and r["date"] >= start]) == CORE30_SHA[as_of]


# The 22 ad sets that existed before the 12 Dec enlargement, and the sha256 of their rows (AS_OF 2026-12-04) as the
# simulator produced them before it learnt ads, breakdowns, fatigue and capped budgets: the whole history, not only
# the last 30 days, stays byte-identical.
PRE_V2_ADSETS = {"ds_w", "ds_m", "ds_lal", "ds_rt", "ds_broad", "ds_gift", "ao_ayur", "ao_yoga", "ao_adv", "hc_female",
                 "hc_male", "hc_hairfall", "hc_open", "cr_cart", "cr_viewers", "cr_past", "ks_skincare", "ks_female",
                 "ks_collection", "si_tn", "si_ka", "si_kl"}
PRE_V2_SHA = {151: "f4f01d4a79703edfc0bfbc17d479697fc4ed447270c5c4b361f88468d327fc6b",
              180: "d62ef41c57cca8f27167250ba96abfddd9c882bf1d73a11fb2bc5c033e337703"}


@pytest.mark.parametrize("days", sorted(PRE_V2_SHA))
def test_pre_v2_ad_sets_are_byte_identical_over_the_whole_history(days):
    cat = catalog_from_scenario()
    ids = {a["id"] for c in cat["meta"]["campaigns"] for a in c["adsets"] if a["key"] in PRE_V2_ADSETS}
    assert len(ids) == 22
    rows = [r for r in generate_rows(cat, date(2026, 12, 4), days=days) if r["adset_id"] in ids]
    assert _sha(rows) == PRE_V2_SHA[days]


async def test_seeded_ids_keep_every_number(tmp_path, monkeypatch):
    """A catalog seeded on the real platforms has other ids; its numbers must not move either."""
    as_of = date(2026, 12, 4)
    seeded = _seeded(catalog_from_scenario())
    t, rows, _ = _tools(tmp_path, monkeypatch, as_of, catalog_file=seeded)
    ids, start = _object_ids(_core(seeded)), (as_of - timedelta(days=30)).isoformat()
    assert _sha([r for r in rows if r["adset_id"] in ids and r["date"] >= start]) == SEEDED_CORE30_SHA
    r = await t.dispatch("diagnose_roas_change", {"campaign": DEMO_CAMPAIGN, "day": "yesterday"})
    assert r["ok"], r
    assert {k: r["cause_impact"][k] for k in SEEDED_IMPACT} == SEEDED_IMPACT
    assert (r["roas"], r["baseline_roas"], r["roas_change_pct"], r["confidence"]) == (1.72, 3.07, -44.0, "high")
    assert {a["name"] for a in r["recommended_actions"]} == CULPRITS


# ---------------------------------------------------------------- the demo diagnosis


@pytest.mark.parametrize("as_of", AS_OFS)
async def test_demo_diagnosis_numbers_are_unchanged_for_every_alias(tmp_path, monkeypatch, as_of):
    t, _, _ = _tools(tmp_path, monkeypatch, date.fromisoformat(as_of))
    roas, base, change, spend, revenue, c_roas, c_base, loss, shortfall, waste, switched = GOLDEN[as_of]
    for query in ALIASES:
        for day in ("yesterday", "kal"):
            t.gate.proposals.clear()
            r = await t.dispatch("diagnose_roas_change", {"campaign": query, "day": day})
            assert r["ok"], (query, r)
            assert r["campaign_name"] == DEMO_CAMPAIGN
            assert (r["roas"], r["baseline_roas"], r["roas_change_pct"]) == (roas, base, change)
            ci = r["cause_impact"]
            assert (ci["spend"], ci["revenue"], ci["roas"], ci["baseline_roas"], ci["net_loss"],
                    ci["revenue_shortfall"], ci["projected_daily_waste"]) == (
                spend, revenue, c_roas, c_base, loss, shortfall, waste)
            assert ci["net_loss"] == round(spend - revenue, 2)
            assert (r["pattern"], r["confidence"]) == ("isolated", "high")
            sc = r["shared_creative"]
            assert (sc["creative_id"], sc["previous_creative_ids"], sc["switched_on"], sc["days_on_new_creative"]) == (
                "WS-VID-07", ["WS-VID-04"], switched, 2)
            assert {a["name"] for a in r["recommended_actions"]} == CULPRITS
            assert all(a["current_status"] == "ACTIVE" for a in r["recommended_actions"])
            assert {i["name"] for i in r["proposal"]["items"]} == CULPRITS
            rest = r["rest_of_account"]  # the only field allowed to move: the rest of the account grew
            assert rest is not None and rest["roas_change_pct"] > -an.CAMPAIGN_DROP * 100


async def test_demo_explanation_text_is_unchanged(tmp_path, monkeypatch):
    t, _, _ = _tools(tmp_path, monkeypatch, date(2026, 12, 4))
    r = await t.dispatch("diagnose_roas_change", {"campaign": DEMO_CAMPAIGN, "day": "yesterday"})
    assert r["explanation"] == DEMO_EXPLANATION
    assert r["message"] == DEMO_EXPLANATION[0]


# ---------------------------------------------------------------- nothing else competes


@pytest.mark.parametrize("as_of", AS_OFS)
async def test_no_other_campaign_shows_a_drop_yesterday(tmp_path, monkeypatch, as_of):
    t, _, _ = _tools(tmp_path, monkeypatch, date.fromisoformat(as_of))
    demo = await t.dispatch("diagnose_roas_change", {"campaign": DEMO_CAMPAIGN})
    for c in t.campaigns:
        if c["name"] == DEMO_CAMPAIGN:
            continue
        r = await t.dispatch("diagnose_roas_change", {"campaign": c["id"]})
        assert r["ok"], (c["name"], r)
        assert r["pattern"] == "no_significant_drop", (c["name"], r["roas_change_pct"])
        assert r["recommended_actions"] == [] and "proposal" not in r
        assert r["roas_change_pct"] > demo["roas_change_pct"] + 30, c["name"]


@pytest.mark.parametrize("as_of", AS_OFS)
async def test_demo_campaign_is_still_the_biggest_spender(tmp_path, monkeypatch, as_of):
    t, _, _ = _tools(tmp_path, monkeypatch, date.fromisoformat(as_of))
    for period in ("yesterday", "last 7 days", "last 30 days"):
        r = await t.dispatch("get_performance", {"period": period})
        assert r["ok"] and r["overview"]["campaigns"][0]["campaign_name"] == DEMO_CAMPAIGN, period


@pytest.mark.parametrize("as_of", ["2026-12-04", "2026-12-06"])
async def test_original_campaign_performance_is_unchanged(tmp_path, monkeypatch, as_of):
    day = date.fromisoformat(as_of)
    product, _, _ = _tools(tmp_path, monkeypatch, day, tag="product")
    core, _, _ = _tools(tmp_path, monkeypatch, day, core_only=True, tag="core")
    assert product.s.sqlite_path != core.s.sqlite_path  # each reads its own dataset
    for name in ("Wedding Season Sale", "Always-on Prospecting", "Search - Brand", "Search - Wedding Gifting"):
        for period in ("yesterday", "last 7 days", "last 30 days", "this week"):
            want = await core.dispatch("get_performance", {"campaign": name, "period": period})
            got = await product.dispatch("get_performance", {"campaign": name, "period": period})
            assert got == want, (name, period)


# ---------------------------------------------------------------- names


DEMO_QUERIES = [*ALIASES, "Wedding Season", "wedding season sale", "वेडिंग सीज़न सेल", "Diwali campaign", "year end sale",
                "Search Diwali Gifting", "Search - Wedding Gifting", "gifting", "wedding gifting", "diwali gifting",
                "गिफ्टिंग", "brand", "brand search", "Search - Brand", "always on", "prospecting", "aop",
                "Always-on Prospecting", "Holi Mega Sale", "search", "sale", "yes", "year", "season"]


async def test_campaign_names_resolve_as_before(tmp_path, monkeypatch):
    product, _, _ = _tools(tmp_path, monkeypatch, date(2026, 12, 4), tag="product")
    core, _, _ = _tools(tmp_path, monkeypatch, date(2026, 12, 4), core_only=True, tag="core")
    core_names = {c["name"] for c in core.campaigns}
    for q in DEMO_QUERIES:
        got, want = an.resolve_campaign(q, product.campaigns), an.resolve_campaign(q, core.campaigns)
        assert (got["match"] or {}).get("name") == (want["match"] or {}).get("name"), q
        assert [c["name"] for c in got["candidates"] if c["name"] in core_names] == [c["name"] for c in want["candidates"]], q
        if want["match"]:
            # a new campaign may never even be a candidate for a name that clearly meant an original campaign
            assert got["candidates"] == want["candidates"], q


async def test_ad_set_names_resolve_as_before(tmp_path, monkeypatch):
    product, _, _ = _tools(tmp_path, monkeypatch, date(2026, 12, 4), tag="product")
    core, _, _ = _tools(tmp_path, monkeypatch, date(2026, 12, 4), core_only=True, tag="core")
    refs = {"retargeting", "women", "men", "lookalike", "broad", "gifting interests", "advantage", "advantage+",
            "yoga", "ayurveda", "video 07", "carousel", "static 11", "ugc", "metros", "buyers", "interest"}
    original = {c["id"] for c in _core(catalog_from_scenario())["meta"]["campaigns"]}
    for o in core.objects.values():
        if str(o["campaign_id"]) not in {str(i) for i in original}:
            continue  # the four campaigns seeded on Meta on 5 Dec have their own names
        words = o["name"].replace("|", " ").split()
        refs |= {o["name"], o["id"], *words, *(" ".join(words[i:i + 2]) for i in range(len(words) - 1))}
    for ref in sorted(refs):
        assert (product._resolve_object(ref) or {}).get("id") == (core._resolve_object(ref) or {}).get("id"), ref


async def test_new_campaign_names_cannot_be_heard_as_the_demo_campaign(tmp_path, monkeypatch):
    t, _, _ = _tools(tmp_path, monkeypatch, date(2026, 12, 4))
    original = {c["name"] for c in catalog_from_scenario()["meta"]["campaigns"]}
    risky = {"wedding", "yes", "year", "diwali", "season", "sale", "end", "gifting", "gift", "brand", "always",
             "prospecting"}
    for c in t.campaigns:
        if c["name"] in original:
            continue
        words = an._tokens(c["name"])
        assert words[0] not in {"wedding", "yes", "year", "ye", "yeah"}, c["name"]
        assert not risky & set(words), c["name"]
        assert not c.get("aliases"), c["name"]


async def test_list_campaigns_keeps_the_original_entries(tmp_path, monkeypatch):
    product, _, _ = _tools(tmp_path, monkeypatch, date(2026, 12, 4), tag="product")
    core, _, _ = _tools(tmp_path, monkeypatch, date(2026, 12, 4), core_only=True, tag="core")
    got, want = await product.dispatch("list_campaigns", {}), await core.dispatch("list_campaigns", {})
    n = len(want["campaigns"])
    assert got["campaigns"][:n] == want["campaigns"]  # same entries, same order, first
    assert got["campaigns"][0]["name"] == DEMO_CAMPAIGN
