"""scripts/seed_platforms.py against the in-process Meta mock: catalog contents, idempotency, restore, persistence."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from adpilot.data.catalog import SCENARIO_PATH, load_catalog
from adpilot.platforms.meta import MetaClient
from scripts.seed_platforms import SeedReport, seed, write_catalog
from tests.platform_helpers import (
    AD_ACCOUNT,
    ASGITimeoutTransport,
    FakeSleep,
    make_settings,
    meta_app,
)

SCENARIO: dict[str, Any] = json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))
N_META_CAMPAIGNS = len(SCENARIO["meta"]["campaigns"])
N_ADSETS = sum(len(c["adsets"]) for c in SCENARIO["meta"]["campaigns"])


async def run_seed(meta_mock: FastAPI, scenario: dict[str, Any] = SCENARIO, **kwargs: Any) -> tuple[dict, SeedReport]:
    settings = make_settings()
    meta = MetaClient(settings, transport=ASGITimeoutTransport(meta_mock), sleep=FakeSleep())
    try:
        return await seed(scenario, settings, meta=meta, **kwargs)
    finally:
        await meta.aclose()


def counts(meta_mock: FastAPI) -> tuple[int, int]:
    m = meta_mock.state.store.data
    return len(m["campaigns"]), len(m["adsets"])


async def test_seed_creates_everything_and_catalog_matches(tmp_path: Path) -> None:
    meta_mock = meta_app()
    catalog, report = await run_seed(meta_mock)
    assert counts(meta_mock) == (N_META_CAMPAIGNS, N_ADSETS)
    assert len(report.created) == N_META_CAMPAIGNS + N_ADSETS
    assert report.reused == [] and report.updated == [] and report.warnings == []

    assert (catalog["brand"], catalog["currency"]) == (SCENARIO["brand"], "INR")
    assert catalog["generated_at"].endswith("+05:30")  # IST
    assert catalog["meta"]["ad_account_id"] == AD_ACCOUNT
    assert set(catalog) == {"generated_at", "currency", "brand", "meta"}

    meta_state = meta_mock.state.store.data
    for spec, campaign in zip(SCENARIO["meta"]["campaigns"], catalog["meta"]["campaigns"], strict=True):
        assert (campaign["key"], campaign["name"], campaign["objective"]) == (spec["key"], spec["name"],
                                                                              spec["objective"])
        assert campaign["platform_objective"] == "OUTCOME_AWARENESS"
        assert meta_state["campaigns"][campaign["id"]]["name"] == spec["name"]
        for a_spec, adset in zip(spec["adsets"], campaign["adsets"], strict=True):
            scalars = {k: v for k, v in a_spec.items() if not isinstance(v, (list, dict))}
            assert {k: adset[k] for k in scalars} == scalars  # every scenario field is copied
            assert "ads" not in adset and "targeting" not in adset  # data only: never on Meta, never in the catalog
            assert adset["daily_budget_minor"] == a_spec["daily_budget_inr"] * 100
            stored = meta_state["adsets"][adset["id"]]
            assert (stored["name"], stored["campaign_id"], stored["daily_budget"], stored["status"]) == (
                a_spec["name"], campaign["id"], str(a_spec["daily_budget_inr"] * 100), "ACTIVE")
            assert stored["targeting"] == {"geo_locations": {"countries": ["IN"]},
                                           "targeting_automation": {"advantage_audience": 0}}
            assert (stored["billing_event"], stored["optimization_goal"], stored["bid_strategy"]) == (
                "IMPRESSIONS", "REACH", "LOWEST_COST_WITHOUT_CAP")

    path = write_catalog(catalog, tmp_path / "var" / "catalog.json")
    loaded = load_catalog(path)  # the app's own validator accepts it
    assert loaded["meta"]["campaigns"][0]["adsets"][0]["id"] == catalog["meta"]["campaigns"][0]["adsets"][0]["id"]


async def test_seed_twice_creates_no_duplicates() -> None:
    meta_mock = meta_app()
    first, _ = await run_seed(meta_mock)
    before = counts(meta_mock)
    second, report = await run_seed(meta_mock)
    assert counts(meta_mock) == before
    assert report.created == [] and report.updated == []
    assert len(report.reused) == N_META_CAMPAIGNS + N_ADSETS
    assert {k: v for k, v in first.items() if k != "generated_at"} == {
        k: v for k, v in second.items() if k != "generated_at"}


async def test_reseed_restores_status_and_budget_after_a_demo() -> None:
    meta_mock = meta_app()
    catalog, _ = await run_seed(meta_mock)
    culprit = catalog["meta"]["campaigns"][0]["adsets"][0]
    settings = make_settings()
    async with MetaClient(settings, transport=ASGITimeoutTransport(meta_mock)) as meta:
        await meta.set_status(culprit["id"], "PAUSED")
        await meta.set_daily_budget(culprit["id"], 99_900)

    _, report = await run_seed(meta_mock)
    assert report.created == [] and len(report.updated) == 2
    adset = meta_mock.state.store.data["adsets"][culprit["id"]]
    assert (adset["status"], adset["daily_budget"]) == ("ACTIVE", str(culprit["daily_budget_minor"]))


async def test_status_flag_paused() -> None:
    meta_mock = meta_app()
    await run_seed(meta_mock, status="PAUSED")
    meta_state = meta_mock.state.store.data
    assert {c["status"] for c in meta_state["campaigns"].values()} == {"PAUSED"}
    assert {a["status"] for a in meta_state["adsets"].values()} == {"PAUSED"}


async def test_mock_state_survives_restart_and_seed_reuses_it(tmp_path: Path) -> None:
    meta_path = tmp_path / "meta.json"
    catalog, _ = await run_seed(meta_app(meta_path))
    again, report = await run_seed(meta_app(meta_path))  # a fresh process, same file
    assert report.created == []
    assert again["meta"]["campaigns"] == catalog["meta"]["campaigns"]


async def test_reporting_only_campaigns_are_never_created() -> None:
    """A scenario's reporting_only campaigns are background data: seeding creates none of them and the catalog it
    writes does not list them (load_data.py and the tools append them with placeholder ids)."""
    scenario = copy.deepcopy(SCENARIO)
    scenario["reporting_only"] = {"meta": {"campaigns": [{
        "key": "bg", "name": "Background Evergreen", "objective": "OUTCOME_SALES", "adsets": [
            {"key": "bg_a", "name": "BG | Broad | Image 99", "daily_budget_inr": 3000, "creative": "BG-IMG-99",
             "role": "healthy"}]}]}}
    names = {"Background Evergreen", "BG | Broad | Image 99"}
    meta_mock = meta_app()
    catalog, report = await run_seed(meta_mock, scenario)
    m = meta_mock.state.store.data
    stored = {o["name"] for o in [*m["campaigns"].values(), *m["adsets"].values()]}
    assert not names & stored
    assert not any(n in line for n in names for line in report.created)
    assert not names & {c["name"] for c in catalog["meta"]["campaigns"]}
    assert counts(meta_mock) == (N_META_CAMPAIGNS, N_ADSETS) == (8, 42)
