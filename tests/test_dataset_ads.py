"""ad_daily: the ads of every ad set sum exactly to it, and the creative stories are where the contract puts them.

The creative-fatigue rule of DESIGN §4 is re-implemented here (not imported from analytics.py), so the data is
checked against the contract on its own: KS-CRT-41 must be found, and no other ad may look tired.
"""
from __future__ import annotations

import copy
import json
from collections import defaultdict
from collections.abc import Iterable
from datetime import date

import pytest

from adpilot.data.catalog import (
    Catalog,
    CatalogError,
    ad_id_for,
    adset_extras,
    catalog_from_scenario,
    creative_format,
    creative_label,
)
from adpilot.data.schema import AD_TABLE
from adpilot.data.simulate import Dataset, generate_ad_rows, generate_dataset, generate_rows

AS_OFS = [date(2026, 12, 4), date(2026, 12, 1), date(2027, 1, 3)]
WS_VIDEO_07 = "WS-VID-07"

# The §4 fatigue rule.
FATIGUE_WINDOW, FREQ_UP, FREQ_MIN, CTR_DOWN, ROAS_DOWN, MIN_DAYS = 21, 1.4, 2.0, 0.8, 0.8, 14


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return catalog_from_scenario()


@pytest.fixture(scope="module")
def keys(catalog) -> dict[str, str]:
    return {a["id"]: a["key"] for c in catalog["meta"]["campaigns"] for a in c["adsets"]}


@pytest.fixture(scope="module", params=AS_OFS, ids=[d.isoformat() for d in AS_OFS])
def generated(request, catalog) -> tuple[date, Dataset]:
    return request.param, generate_dataset(catalog, request.param)


def _offset(as_of: date, r: dict) -> int:
    return (as_of - date.fromisoformat(r["date"])).days


def _roas(rows: Iterable[dict]) -> float:
    rows = list(rows)
    return sum(r["revenue"] for r in rows) / sum(r["spend"] for r in rows)


def _spend(rows: Iterable[dict]) -> float:
    return sum(r["spend"] for r in rows)


def _week(rows: list[dict], as_of: date, first: int, last: int) -> dict[str, float]:
    """Spend per day, ROAS, CTR and frequency of `rows` on offsets first..last."""
    w = [r for r in rows if first <= _offset(as_of, r) <= last]
    impressions = sum(r["impressions"] for r in w)
    return {"spend": _spend(w) / (last - first + 1), "roas": _roas(w),
            "ctr": sum(r["clicks"] for r in w) / impressions, "frequency": impressions / sum(r["reach"] for r in w)}


# ---------------------------------------------------------------- scale and ids


def test_eight_campaigns_42_ad_sets_108_ads(catalog):
    extras = adset_extras()
    adsets = [a for c in catalog["meta"]["campaigns"] for a in c["adsets"]]
    assert (len(catalog["meta"]["campaigns"]), len(adsets)) == (8, 42)
    assert set(extras) == {a["key"] for a in adsets}
    assert all(2 <= len(extras[a["key"]]["ads"]) <= 4 for a in adsets)
    ids = [ad_id_for(a["key"], ad["creative"]) for a in adsets for ad in extras[a["key"]]["ads"]]
    assert len(ids) == len(set(ids)) == 108
    assert all(i.isdigit() and len(i) == 18 for i in ids)
    assert ad_id_for("ds_w", WS_VIDEO_07) == ad_id_for("ds_w", WS_VIDEO_07) != ad_id_for("ds_m", WS_VIDEO_07)


def test_primary_ad_is_the_ad_set_creative_except_for_culprits(catalog):
    extras = adset_extras()
    for c in catalog["meta"]["campaigns"]:
        for a in c["adsets"]:
            first = extras[a["key"]]["ads"][0]["creative"]
            assert first == (a["prev_creative"] if a["role"] == "culprit" else a["creative"]), a["key"]


def test_creative_label_and_format():
    assert creative_label(WS_VIDEO_07) == "Video 07"
    assert creative_label("CR-DPA-01") == "Catalog ad 01" and creative_label("KS-CRT-41") == "Creator video 41"
    assert creative_label("odd") == "odd"
    formats = {"WS-VID-07": "video", "AO-UGC-02": "video", "HC-REL-21": "video", "KS-CRT-41": "video",
               "WS-STA-11": "image", "HC-IMG-14": "image", "WS-CAR-03": "carousel", "CR-DPA-01": "catalog",
               "KS-COL-06": "collection", "odd": "image"}
    assert {c: creative_format(c) for c in formats} == formats


def test_adset_extras_defaults_and_validation(tmp_path):
    scenario = {"meta": {"campaigns": [{"key": "x", "adsets": [{"key": "x_a", "creative": "X-IMG-31"}]}]}}
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario))
    assert adset_extras(path) == {"x_a": {"ads": [{"creative": "X-IMG-31"}], "targeting": {}}}
    scenario["meta"]["campaigns"][0]["adsets"][0]["targeting"] = {"age": ["25-34", "99+"]}
    path.write_text(json.dumps(scenario))
    with pytest.raises(CatalogError, match="99"):
        adset_extras(path)


def test_an_ad_set_the_scenario_does_not_know_runs_one_ad(catalog):
    as_of = AS_OFS[0]
    rows = generate_rows(catalog, as_of, days=3)
    ads = generate_ad_rows(catalog, rows, as_of, extras={})
    assert len(ads) == len(rows)
    assert [(a["adset_id"], a["creative_id"], a["spend"]) for a in ads] == [
        (r["adset_id"], r["creative_id"], r["spend"]) for r in rows]


def test_new_names_avoid_the_demo_words(catalog):
    banned = ("retargeting", "lookalike", "broad", "india", "yoga", "wellness", "ayurveda", "advantage", "audience",
              "carousel", "buyers", "women", "gifting", "interests", "metros", "&", "30d", "1%", "ao", "ws")
    risky = {"wedding", "yes", "year", "diwali", "season", "sale", "end", "gifting", "gift", "brand", "always",
             "prospecting", "holi", "mega", "search"}
    new_campaigns = [c for c in catalog["meta"]["campaigns"] if c["key"] in {"wb", "bc"}]
    assert [c["name"] for c in new_campaigns] == ["Winter Body Care", "Bestseller Combos"]
    for c in new_campaigns:
        assert not risky & set(c["name"].lower().split())
    new_adsets = {"hc_scalp", "hc_oil", "cr_wish", "cr_eng", "ks_viewers", "ks_glow", "si_ap", "si_tg"}
    names = [a["name"] for c in catalog["meta"]["campaigns"] for a in c["adsets"]
             if a["key"] in new_adsets or c["key"] in {"wb", "bc"}]
    assert len(names) == 20
    for name in names:
        assert not [w for w in banned if w in name.lower()], name
        number = int(name.split()[-1]) if name.split()[-1].isdigit() else None
        assert number is None or 31 <= number <= 69, name


# ---------------------------------------------------------------- exact disaggregation


def test_rows_have_the_table_columns(generated):
    _, data = generated
    for r in data.ads:
        assert tuple(r) == AD_TABLE.column_names
        assert r["ad_name"] == creative_label(r["creative_id"]) and r["format"] == creative_format(r["creative_id"])
    keys = [(r["date"], r["ad_id"]) for r in data.ads]
    assert len(keys) == len(set(keys))


def test_ads_sum_exactly_to_their_ad_set(generated):
    _, data = generated
    sums: dict[tuple, list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0])
    for r in data.ads:
        s = sums[(r["date"], r["adset_id"])]
        for i, col in enumerate(("impressions", "clicks", "purchases")):
            s[i] += r[col]
        s[3] += round(r["spend"] * 100)
        s[4] += round(r["revenue"] * 100)
    assert len(sums) == len(data.adsets)
    for p in data.adsets:
        assert sums[(p["date"], p["adset_id"])] == [p["impressions"], p["clicks"], p["purchases"],
                                                    round(p["spend"] * 100), round(p["revenue"] * 100)]


def test_reach_is_positive_and_at_most_impressions(generated):
    _, data = generated
    for r in data.ads:
        assert r["impressions"] > 0 and 0 < r["reach"] <= r["impressions"], r


def test_top_spending_ad_is_the_ad_set_creative_every_day(generated):
    _, data = generated
    top: dict[tuple, dict] = {}
    for r in data.ads:
        k = (r["date"], r["adset_id"])
        if k not in top or r["spend"] > top[k]["spend"]:
            top[k] = r
    for p in data.adsets:
        assert top[(p["date"], p["adset_id"])]["creative_id"] == p["creative_id"], p


def test_ads_run_only_inside_their_window(generated, keys):
    as_of, data = generated
    def offsets(key: str, creative: str) -> set[int]:
        return {_offset(as_of, r) for r in data.ads if keys[r["adset_id"]] == key and r["creative_id"] == creative}
    assert max(offsets("ds_w", WS_VIDEO_07)) == 2
    assert max(offsets("ds_gift", "WS-UGC-13")) == 40
    assert min(offsets("hc_hairfall", "HC-VID-34")) == 30


# ---------------------------------------------------------------- the creative collapse (a)


def test_video_07_takes_the_culprits_spend_and_returns_little(generated, catalog):
    as_of, data = generated
    culprits = {a["id"] for c in catalog["meta"]["campaigns"] for a in c["adsets"] if a["role"] == "culprit"}
    ads = [r for r in data.ads if r["adset_id"] in culprits]
    assert not [r for r in ads if r["creative_id"] == WS_VIDEO_07 and _offset(as_of, r) >= 3]
    for offset, min_share in ((2, 0.65), (1, 0.80)):
        day = [r for r in ads if _offset(as_of, r) == offset]
        v07 = [r for r in day if r["creative_id"] == WS_VIDEO_07]
        assert _spend(v07) / _spend(day) >= min_share, offset
    yesterday = [r for r in ads if _offset(as_of, r) == 1]
    assert _roas(r for r in yesterday if r["creative_id"] == WS_VIDEO_07) <= 0.6
    assert _roas(r for r in yesterday if r["creative_id"] != WS_VIDEO_07) >= 1.8


# ---------------------------------------------------------------- creative fatigue (c)


def _fatigued(rows: list[dict], as_of: date) -> bool:
    """The §4 rule on one ad's rows."""
    window = [r for r in rows if _offset(as_of, r) <= FATIGUE_WINDOW and r["spend"] > 0]
    if len({r["date"] for r in window}) < MIN_DAYS:
        return False
    first, last = _week(rows, as_of, 15, 21), _week(rows, as_of, 1, 7)
    return (last["spend"] >= 500 and last["frequency"] >= FREQ_UP * first["frequency"]
            and last["frequency"] >= FREQ_MIN and last["ctr"] <= CTR_DOWN * first["ctr"]
            and last["roas"] <= ROAS_DOWN * first["roas"])


def test_creator_41_tires_and_its_partner_does_not(generated, keys):
    as_of, data = generated
    own = [r for r in data.ads if keys[r["adset_id"]] == "ks_viewers"]
    lead = [r for r in own if r["creative_id"] == "KS-CRT-41"]
    first, last = _week(lead, as_of, 15, 21), _week(lead, as_of, 1, 7)
    assert last["frequency"] >= 1.8 * first["frequency"]
    assert last["ctr"] <= 0.7 * first["ctr"] and last["roas"] <= 0.65 * first["roas"]
    partner = [r for r in own if r["creative_id"] == "KS-STA-42"]
    assert _week(partner, as_of, 1, 7)["frequency"] == pytest.approx(1.35, abs=0.1)
    assert _week(partner, as_of, 1, 7)["roas"] == pytest.approx(_week(partner, as_of, 15, 21)["roas"], rel=0.08)


def test_only_creator_41_meets_the_fatigue_rule(generated, keys):
    as_of, data = generated
    by_ad: dict[str, list[dict]] = defaultdict(list)
    for r in data.ads:
        by_ad[r["ad_id"]].append(r)
    tired = {(keys[rs[0]["adset_id"]], rs[0]["creative_id"]) for rs in by_ad.values() if _fatigued(rs, as_of)}
    assert tired == {("ks_viewers", "KS-CRT-41")}


def test_kumkumadi_campaign_does_not_drop_yesterday(generated):
    as_of, data = generated
    ks = [r for r in data.adsets if r["campaign_name"] == "Kumkumadi Serum Launch"]
    change = _roas(r for r in ks if _offset(as_of, r) == 1) / _roas(r for r in ks if 2 <= _offset(as_of, r) <= 8)
    assert change - 1 > -0.10


# ---------------------------------------------------------------- independence and ids


def test_ad_rows_do_not_depend_on_the_history_length(catalog):
    as_of = AS_OFS[0]
    short, full = generate_dataset(catalog, as_of, days=30), generate_dataset(catalog, as_of)
    start = min(r["date"] for r in short.ads)
    assert short.ads == [r for r in full.ads if r["date"] >= start]


def test_a_seeded_catalog_with_other_ids_keeps_the_ad_stories(catalog):
    seeded = copy.deepcopy(catalog)
    for i, c in enumerate(seeded["meta"]["campaigns"]):
        c["id"] = f"23850000000000{i}"
        for j, a in enumerate(c["adsets"]):
            a["id"] = f"2385000000001{i:02d}{j}"
    as_of = AS_OFS[0]
    data = generate_dataset(seeded, as_of, days=30)
    plain = generate_dataset(catalog, as_of, days=30)
    assert sorted(r["ad_id"] for r in data.ads) == sorted(r["ad_id"] for r in plain.ads)  # ads hang off keys
    culprits = {a["id"] for c in seeded["meta"]["campaigns"] for a in c["adsets"] if a["role"] == "culprit"}
    yesterday = [r for r in data.ads if r["adset_id"] in culprits and _offset(as_of, r) == 1]
    v07 = [r for r in yesterday if r["creative_id"] == WS_VIDEO_07]
    assert _spend(v07) / _spend(yesterday) >= 0.80 and _roas(v07) <= 0.6
    keys = {a["id"]: a["key"] for c in seeded["meta"]["campaigns"] for a in c["adsets"]}
    lead = [r for r in data.ads if keys[r["adset_id"]] == "ks_viewers" and r["creative_id"] == "KS-CRT-41"]
    assert _week(lead, as_of, 1, 7)["frequency"] >= 1.8 * _week(lead, as_of, 15, 21)["frequency"]
