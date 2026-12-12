"""Contract tests: the Meta mock's raw HTTP behaviour matches docs/api-shapes.md (paths, auth placement, encodings,
key names, string-typed numbers, error envelopes). These talk HTTP directly, not through the client."""
from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from tests.platform_helpers import (
    AD_ACCOUNT,
    META_TOKEN,
    add_faults,
    meta_app,
)

GRAPH_ERROR_KEYS = {"message", "type", "code", "fbtrace_id"}
ADSET_FORM = {"name": "A", "daily_budget": "1600000", "billing_event": "IMPRESSIONS", "optimization_goal": "REACH",
              "bid_strategy": "LOWEST_COST_WITHOUT_CAP", "status": "ACTIVE",
              "targeting": json.dumps({"geo_locations": {"countries": ["IN"]}})}
CAMPAIGN_FORM = {"name": "C", "objective": "OUTCOME_AWARENESS", "status": "ACTIVE", "special_ad_categories": "[]",
                 "is_adset_budget_sharing_enabled": "false"}


def graph_error(response: httpx.Response) -> dict[str, Any]:
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) >= GRAPH_ERROR_KEYS and isinstance(body["error"]["code"], int)
    return body["error"]


# ---------------------------------------------------------------------------------------------------------------
# Meta Graph mock
# ---------------------------------------------------------------------------------------------------------------

@pytest.fixture
async def graph() -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    app = meta_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://graph.test/v27.0/") as c:
        yield app, c


async def make_campaign_and_adset(c: httpx.AsyncClient) -> tuple[str, str]:
    campaign = await c.post(f"{AD_ACCOUNT}/campaigns", data={**CAMPAIGN_FORM, "access_token": META_TOKEN})
    adset = await c.post(f"{AD_ACCOUNT}/adsets", data={**ADSET_FORM, "campaign_id": campaign.json()["id"],
                                                        "access_token": META_TOKEN})
    return campaign.json()["id"], adset.json()["id"]


async def test_meta_create_returns_numeric_string_ids(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    campaign = await c.post(f"{AD_ACCOUNT}/campaigns", data={**CAMPAIGN_FORM, "access_token": META_TOKEN})
    assert campaign.status_code == 200 and set(campaign.json()) == {"id"}
    assert re.fullmatch(r"\d{15,17}", campaign.json()["id"])
    adset = await c.post(f"{AD_ACCOUNT}/adsets", data={**ADSET_FORM, "campaign_id": campaign.json()["id"],
                                                        "access_token": META_TOKEN})
    assert adset.status_code == 200 and re.fullmatch(r"\d{15,17}", adset.json()["id"])


async def test_meta_fields_are_filtered_and_typed_like_graph(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    campaign_id, adset_id = await make_campaign_and_adset(c)
    default = await c.get(adset_id, params={"access_token": META_TOKEN})
    assert default.json() == {"id": adset_id}  # Graph returns only `id` unless fields are requested
    fields = "id,name,status,effective_status,daily_budget,campaign_id,targeting"
    body = (await c.get(adset_id, params={"fields": fields, "access_token": META_TOKEN})).json()
    assert set(body) == set(fields.split(","))
    assert body["daily_budget"] == "1600000" and body["campaign_id"] == campaign_id  # strings, minor units
    assert body["targeting"] == {"geo_locations": {"countries": ["IN"]}}
    bad = await c.get(adset_id, params={"fields": "id,spend_cap_x", "access_token": META_TOKEN})
    assert bad.status_code == 400 and graph_error(bad)["code"] == 100


async def test_meta_list_paging_shape(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    campaign_id, _ = await make_campaign_and_adset(c)
    for i in range(2):
        await c.post(f"{AD_ACCOUNT}/adsets", data={**ADSET_FORM, "name": f"B{i}", "campaign_id": campaign_id,
                                                   "access_token": META_TOKEN})
    page1 = (await c.get(f"{AD_ACCOUNT}/adsets", params={"fields": "id,name", "limit": "2",
                                                          "access_token": META_TOKEN})).json()
    assert set(page1) == {"data", "paging"} and len(page1["data"]) == 2
    assert set(page1["paging"]) == {"cursors", "next"} and set(page1["paging"]["cursors"]) == {"before", "after"}
    nxt = httpx.URL(page1["paging"]["next"])
    assert nxt.path == f"/v27.0/{AD_ACCOUNT}/adsets" and nxt.params["access_token"] == META_TOKEN
    assert nxt.params["after"] == page1["paging"]["cursors"]["after"]
    page2 = (await c.get(page1["paging"]["next"])).json()
    assert len(page2["data"]) == 1 and "next" not in page2["paging"]  # no `next` = last page
    assert {d["name"] for d in page1["data"] + page2["data"]} == {"A", "B0", "B1"}


async def test_meta_update_returns_success_and_effective_status(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    campaign_id, adset_id = await make_campaign_and_adset(c)
    response = await c.post(campaign_id, data={"status": "PAUSED", "access_token": META_TOKEN})
    assert response.json() == {"success": True}
    body = (await c.get(adset_id, params={"fields": "status,effective_status", "access_token": META_TOKEN})).json()
    assert body == {"status": "ACTIVE", "effective_status": "CAMPAIGN_PAUSED"}
    bad = await c.post(adset_id, data={"status": "RUNNING", "access_token": META_TOKEN})
    assert graph_error(bad)["code"] == 100


async def test_meta_accepts_json_body_bearer_header_and_multipart(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    _campaign_id, adset_id = await make_campaign_and_adset(c)
    by_json = await c.post(adset_id, json={"daily_budget": 1200000},
                           headers={"Authorization": f"Bearer {META_TOKEN}"})
    assert by_json.json() == {"success": True}
    by_multipart = await c.post(adset_id, files={"status": (None, "PAUSED"), "access_token": (None, META_TOKEN)})
    assert by_multipart.json() == {"success": True}
    body = (await c.get(adset_id, params={"fields": "status,daily_budget", "access_token": META_TOKEN})).json()
    assert body == {"status": "PAUSED", "daily_budget": "1200000"}


async def test_meta_campaign_budget_sharing_rule(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    form = {k: v for k, v in CAMPAIGN_FORM.items() if k != "is_adset_budget_sharing_enabled"}
    response = await c.post(f"{AD_ACCOUNT}/campaigns", data={**form, "access_token": META_TOKEN})
    err = graph_error(response)
    assert (response.status_code, err["code"], err["error_subcode"]) == (400, 100, 4834011)
    assert err["error_user_msg"] == "Must specify True or False in is_adset_budget_sharing_enabled field."
    with_budget = await c.post(f"{AD_ACCOUNT}/campaigns", data={**form, "daily_budget": "500000",
                                                                "access_token": META_TOKEN})
    assert with_budget.status_code == 200  # a campaign budget makes the flag unnecessary
    no_categories = {k: v for k, v in CAMPAIGN_FORM.items() if k != "special_ad_categories"}
    response = await c.post(f"{AD_ACCOUNT}/campaigns", data={**no_categories, "access_token": META_TOKEN})
    assert graph_error(response)["code"] == 100 and "special_ad_categories" in graph_error(response)["message"]


async def test_meta_adset_requires_countries(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    campaign_id, _ = await make_campaign_and_adset(c)
    response = await c.post(f"{AD_ACCOUNT}/adsets", data={
        **ADSET_FORM, "campaign_id": campaign_id, "targeting": json.dumps({"geo_locations": {}}),
        "access_token": META_TOKEN})
    assert graph_error(response)["code"] == 100


async def test_meta_auth_and_missing_object_errors(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    missing = await c.get(AD_ACCOUNT)
    assert (missing.status_code, graph_error(missing)["code"]) == (400, 104)
    wrong = await c.get(AD_ACCOUNT, params={"access_token": "nope"})
    assert (graph_error(wrong)["code"], graph_error(wrong)["type"]) == (190, "OAuthException")
    for path in ("120000000000001", "act_2000000000000002/adsets"):
        response = await c.get(path, params={"access_token": META_TOKEN})
        err = graph_error(response)
        assert (err["code"], err["error_subcode"], err["type"]) == (100, 33, "GraphMethodException")
        assert "does not exist, cannot be loaded due to missing permissions" in err["message"]
    traces = {graph_error(await c.get("1", params={"access_token": META_TOKEN}))["fbtrace_id"] for _ in range(3)}
    assert len(traces) == 3  # random per error


async def test_meta_usage_headers_on_every_response(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    for response in (await c.get(AD_ACCOUNT, params={"access_token": META_TOKEN}),
                     await c.get(AD_ACCOUNT, params={"access_token": "wrong"})):
        app_usage = json.loads(response.headers["x-app-usage"])
        assert set(app_usage) == {"call_count", "total_time", "total_cputime"}
        account_usage = json.loads(response.headers["x-ad-account-usage"])
        assert set(account_usage) == {"acc_id_util_pct", "reset_time_duration", "ads_api_access_tier"}
        buc = json.loads(response.headers["x-business-use-case-usage"])
        (entries,) = buc.values()
        assert entries[0]["type"] == "ads_management"
        assert {"call_count", "total_cputime", "total_time", "estimated_time_to_regain_access"} <= set(entries[0])


async def test_meta_insights_are_empty_in_the_sandbox(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    _, c = graph
    body = (await c.get(f"{AD_ACCOUNT}/insights", params={"access_token": META_TOKEN})).json()
    assert body["data"] == [] and "paging" in body


async def test_meta_fault_admin(graph: tuple[FastAPI, httpx.AsyncClient]) -> None:
    app, c = graph
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://graph.test") as admin:
        bad = await admin.post("/__mock__/faults", json=[{"response": "server_500"}, {"response": "no_such_preset"}])
        assert bad.status_code == 400 and (await admin.get("/__mock__/faults")).json() == []  # all-or-nothing
        await add_faults(app, {"match": {"method": "GET"}, "times": 2, "response": "rate_limit_user"})
        codes = [graph_error(await c.get(AD_ACCOUNT, params={"access_token": META_TOKEN}))["code"] for _ in range(2)]
        assert codes == [17, 17]
        assert (await c.get(AD_ACCOUNT, params={"access_token": META_TOKEN})).status_code == 200  # used up
        await add_faults(app, {"times": None, "response": "server_500"})
        server = await c.get(AD_ACCOUNT, params={"access_token": META_TOKEN})
        assert server.status_code == 500 and graph_error(server)["is_transient"] is True
        assert (await admin.delete("/__mock__/faults")).json() == {"ok": True}
        await make_campaign_and_adset(c)
        assert (await admin.post("/__mock__/reset")).json() == {"ok": True}
        assert (await admin.get("/__mock__/state")).json()["adsets"] == {}
