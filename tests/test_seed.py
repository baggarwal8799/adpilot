"""scripts/seed_platforms.py against both in-process mocks: catalog contents, idempotency, restore, persistence."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from adpilot.data.catalog import SCENARIO_PATH, load_catalog
from adpilot.platforms.google_ads import GoogleAdsClient
from adpilot.platforms.meta import MetaClient
from scripts.seed_platforms import SeedReport, seed, write_catalog
from tests.platform_helpers import (
    AD_ACCOUNT,
    CUSTOMER_ID,
    ASGITimeoutTransport,
    FakeSleep,
    google_app,
    make_settings,
    meta_app,
)

pytestmark = pytest.mark.asyncio

SCENARIO: dict[str, Any] = json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))
N_META_CAMPAIGNS = len(SCENARIO["meta"]["campaigns"])
N_ADSETS = sum(len(c["adsets"]) for c in SCENARIO["meta"]["campaigns"])
N_GOOGLE_CAMPAIGNS = len(SCENARIO["google_ads"]["campaigns"])
N_AD_GROUPS = sum(len(c["ad_groups"]) for c in SCENARIO["google_ads"]["campaigns"])


async def run_seed(meta_mock: FastAPI, google_mock: FastAPI | None, **kwargs: Any) -> tuple[dict, SeedReport]:
    settings = make_settings()
    meta = MetaClient(settings, transport=ASGITimeoutTransport(meta_mock), sleep=FakeSleep())
    google = (GoogleAdsClient(settings, transport=ASGITimeoutTransport(google_mock), sleep=FakeSleep())
              if google_mock is not None else None)
    try:
        return await seed(SCENARIO, settings, meta=meta, google=google, **kwargs)
    finally:
        await meta.aclose()
        if google is not None:
            await google.aclose()


def counts(meta_mock: FastAPI, google_mock: FastAPI) -> tuple[int, int, int, int, int]:
    m, g = meta_mock.state.store.data, google_mock.state.store.data
    return (len(m["campaigns"]), len(m["adsets"]), len(g["campaign_budgets"]), len(g["campaigns"]),
            len(g["ad_groups"]))


async def test_seed_creates_everything_and_catalog_matches(tmp_path: Path) -> None:
    meta_mock, google_mock = meta_app(), google_app()
    catalog, report = await run_seed(meta_mock, google_mock)
    expected = (N_META_CAMPAIGNS, N_ADSETS, N_GOOGLE_CAMPAIGNS, N_GOOGLE_CAMPAIGNS, N_AD_GROUPS)
    assert counts(meta_mock, google_mock) == expected
    assert len(report.created) == N_META_CAMPAIGNS + N_ADSETS + N_GOOGLE_CAMPAIGNS + N_AD_GROUPS
    assert report.reused == [] and report.updated == [] and report.warnings == []

    assert (catalog["brand"], catalog["currency"]) == (SCENARIO["brand"], "INR")
    assert catalog["generated_at"].endswith("+05:30")  # IST
    assert catalog["meta"]["ad_account_id"] == AD_ACCOUNT
    assert catalog["google_ads"]["customer_id"] == CUSTOMER_ID

    meta_state = meta_mock.state.store.data
    for spec, campaign in zip(SCENARIO["meta"]["campaigns"], catalog["meta"]["campaigns"], strict=True):
        assert (campaign["key"], campaign["name"], campaign["objective"]) == (spec["key"], spec["name"],
                                                                              spec["objective"])
        assert campaign["platform_objective"] == "OUTCOME_AWARENESS"
        assert meta_state["campaigns"][campaign["id"]]["name"] == spec["name"]
        for a_spec, adset in zip(spec["adsets"], campaign["adsets"], strict=True):
            assert {k: adset[k] for k in a_spec} == a_spec  # every scenario field is copied
            assert adset["daily_budget_minor"] == a_spec["daily_budget_inr"] * 100
            stored = meta_state["adsets"][adset["id"]]
            assert (stored["name"], stored["campaign_id"], stored["daily_budget"], stored["status"]) == (
                a_spec["name"], campaign["id"], str(a_spec["daily_budget_inr"] * 100), "ACTIVE")
            assert stored["targeting"] == {"geo_locations": {"countries": ["IN"]},
                                           "targeting_automation": {"advantage_audience": 0}}
            assert (stored["billing_event"], stored["optimization_goal"], stored["bid_strategy"]) == (
                "IMPRESSIONS", "REACH", "LOWEST_COST_WITHOUT_CAP")

    google_state = google_mock.state.store.data
    for spec, campaign in zip(SCENARIO["google_ads"]["campaigns"], catalog["google_ads"]["campaigns"], strict=True):
        assert (campaign["key"], campaign["name"]) == (spec["key"], spec["name"])
        assert campaign["daily_budget_minor"] == spec["daily_budget_inr"] * 100
        stored = google_state["campaigns"][campaign["id"]]
        budget_id = stored["campaign_budget"].rsplit("/", 1)[1]
        assert google_state["campaign_budgets"][budget_id]["amount_micros"] == str(spec["daily_budget_inr"] * 10**6)
        assert stored["status"] == "ENABLED"
        for g_spec, group in zip(spec["ad_groups"], campaign["ad_groups"], strict=True):
            assert {k: group[k] for k in g_spec} == g_spec
            assert google_state["ad_groups"][group["id"]]["campaign"].endswith(f"/campaigns/{campaign['id']}")

    path = write_catalog(catalog, tmp_path / "var" / "catalog.json")
    loaded = load_catalog(path)  # the app's own validator accepts it
    assert loaded["meta"]["campaigns"][0]["adsets"][0]["id"] == catalog["meta"]["campaigns"][0]["adsets"][0]["id"]


async def test_seed_twice_creates_no_duplicates() -> None:
    meta_mock, google_mock = meta_app(), google_app()
    first, _ = await run_seed(meta_mock, google_mock)
    before = counts(meta_mock, google_mock)
    second, report = await run_seed(meta_mock, google_mock)
    assert counts(meta_mock, google_mock) == before
    assert report.created == [] and report.updated == []
    assert len(report.reused) == N_META_CAMPAIGNS + N_ADSETS + N_GOOGLE_CAMPAIGNS + N_AD_GROUPS
    assert {k: v for k, v in first.items() if k != "generated_at"} == {
        k: v for k, v in second.items() if k != "generated_at"}


async def test_reseed_restores_status_and_budget_after_a_demo() -> None:
    meta_mock, google_mock = meta_app(), google_app()
    catalog, _ = await run_seed(meta_mock, google_mock)
    culprit = catalog["meta"]["campaigns"][0]["adsets"][0]
    group = catalog["google_ads"]["campaigns"][0]["ad_groups"][0]
    settings = make_settings()
    async with MetaClient(settings, transport=ASGITimeoutTransport(meta_mock)) as meta:
        await meta.set_status(culprit["id"], "PAUSED")
        await meta.set_daily_budget(culprit["id"], 99_900)
    async with GoogleAdsClient(settings, transport=ASGITimeoutTransport(google_mock)) as google:
        await google.set_status(group["id"], "PAUSED")

    _, report = await run_seed(meta_mock, google_mock)
    assert report.created == [] and len(report.updated) == 3
    adset = meta_mock.state.store.data["adsets"][culprit["id"]]
    assert (adset["status"], adset["daily_budget"]) == ("ACTIVE", str(culprit["daily_budget_minor"]))
    assert google_mock.state.store.data["ad_groups"][group["id"]]["status"] == "ENABLED"


async def test_status_flag_paused() -> None:
    meta_mock, google_mock = meta_app(), google_app()
    await run_seed(meta_mock, google_mock, status="PAUSED")
    meta_state, google_state = meta_mock.state.store.data, google_mock.state.store.data
    assert {c["status"] for c in meta_state["campaigns"].values()} == {"PAUSED"}
    assert {a["status"] for a in meta_state["adsets"].values()} == {"PAUSED"}
    assert {c["status"] for c in google_state["campaigns"].values()} == {"PAUSED"}
    assert {g["status"] for g in google_state["ad_groups"].values()} == {"PAUSED"}


async def test_google_disabled_keeps_placeholder_section() -> None:
    meta_mock = meta_app()
    catalog, report = await run_seed(meta_mock, None)
    assert len(catalog["google_ads"]["campaigns"]) == N_GOOGLE_CAMPAIGNS
    assert catalog["google_ads"]["customer_id"] == CUSTOMER_ID
    assert any("Google Ads disabled" in w for w in report.warnings)


async def test_interrupted_google_run_reuses_the_orphan_budget() -> None:
    meta_mock, google_mock = meta_app(), google_app()
    settings = make_settings()
    async with GoogleAdsClient(settings, transport=ASGITimeoutTransport(google_mock)) as google:
        first = SCENARIO["google_ads"]["campaigns"][0]
        await google.create_campaign_budget(name=f"{first['name']} budget", daily_budget_minor=1)
    await run_seed(meta_mock, google_mock)
    assert counts(meta_mock, google_mock)[2:] == (N_GOOGLE_CAMPAIGNS, N_GOOGLE_CAMPAIGNS, N_AD_GROUPS)


async def test_mock_state_survives_restart_and_seed_reuses_it(tmp_path: Path) -> None:
    meta_path, google_path = tmp_path / "meta.json", tmp_path / "gads.json"
    catalog, _ = await run_seed(meta_app(meta_path), google_app(google_path))
    restarted_meta, restarted_google = meta_app(meta_path), google_app(google_path)  # fresh processes, same files
    again, report = await run_seed(restarted_meta, restarted_google)
    assert report.created == []
    assert again["meta"]["campaigns"] == catalog["meta"]["campaigns"]
    assert again["google_ads"]["campaigns"] == catalog["google_ads"]["campaigns"]


async def test_reporting_only_campaigns_are_never_created_on_either_platform() -> None:
    """The scenario's reporting_only campaigns are background data: seeding creates none of them and the catalog it
    writes does not list them (load_data.py and the tools append them with placeholder ids)."""
    extra = SCENARIO["reporting_only"]
    names = {c["name"] for p in ("meta", "google_ads") for c in extra.get(p, {}).get("campaigns", [])}
    names |= {a["name"] for c in extra.get("meta", {}).get("campaigns", []) for a in c["adsets"]}
    names |= {g["name"] for c in extra["google_ads"]["campaigns"] for g in c["ad_groups"]}
    assert len(names) == 13  # since 5 Dec only the Google Ads background campaigns stay data-only
    meta_mock, google_mock = meta_app(), google_app()
    catalog, report = await run_seed(meta_mock, google_mock)
    m, g = meta_mock.state.store.data, google_mock.state.store.data
    stored = {o["name"] for o in [*m["campaigns"].values(), *m["adsets"].values(), *g["campaigns"].values(),
                                  *g["ad_groups"].values()]}
    assert not names & stored
    assert not any(n in line for n in names for line in report.created)
    in_catalog = {c["name"] for p in ("meta", "google_ads") for c in catalog[p]["campaigns"]}
    assert not names & in_catalog
    assert counts(meta_mock, google_mock) == (N_META_CAMPAIGNS, N_ADSETS, N_GOOGLE_CAMPAIGNS, N_GOOGLE_CAMPAIGNS,
                                              N_AD_GROUPS) == (6, 22, 2, 2, 4)
