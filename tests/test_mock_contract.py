"""Contract tests: the mocks' raw HTTP behaviour matches docs/api-shapes.md (paths, auth placement, encodings, key
names, string-typed numbers, camelCase, error envelopes). These talk HTTP directly, not through the clients."""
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
    CLIENT_SECRET,
    CUSTOMER_ID,
    MANAGER_ID,
    META_TOKEN,
    REFRESH_TOKEN,
    add_faults,
    google_app,
    meta_app,
)

pytestmark = pytest.mark.asyncio

GRAPH_ERROR_KEYS = {"message", "type", "code", "fbtrace_id"}
FAILURE_TYPE = "type.googleapis.com/google.ads.googleads.v26.errors.GoogleAdsFailure"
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


# ---------------------------------------------------------------------------------------------------------------
# Google Ads mock
# ---------------------------------------------------------------------------------------------------------------

@pytest.fixture
async def gads() -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient, dict[str, str]]]:
    app = google_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://googleads.test") as c:
        token = (await c.post("/token", data={"grant_type": "refresh_token", "client_id": "mock-client-id",
                                               "client_secret": CLIENT_SECRET, "refresh_token": REFRESH_TOKEN}))
        yield app, c, {"Authorization": f"Bearer {token.json()['access_token']}"}


async def gads_fixture_objects(c: httpx.AsyncClient, auth: dict[str, str]) -> tuple[str, list[str]]:
    base = f"/v26/customers/{CUSTOMER_ID}"
    budget = (await c.post(f"{base}/campaignBudgets:mutate", headers=auth, json={"operations": [{"create": {
        "name": "B", "amountMicros": "6000000000", "deliveryMethod": "STANDARD", "explicitlyShared": False}}]}))
    campaign = await c.post(f"{base}/campaigns:mutate", headers=auth, json={"operations": [{"create": {
        "name": "C", "status": "ENABLED", "advertisingChannelType": "SEARCH", "manualCpc": {},
        "campaignBudget": budget.json()["results"][0]["resourceName"]}}]})
    campaign_rn = campaign.json()["results"][0]["resourceName"]
    groups = await c.post(f"{base}/adGroups:mutate", headers=auth, json={"operations": [
        {"create": {"name": f"G{i}", "campaign": campaign_rn, "status": "ENABLED"}} for i in range(2)]})
    return campaign_rn, [r["resourceName"] for r in groups.json()["results"]]


def failure_errors(body: dict[str, Any], http: int, status: str) -> list[dict[str, Any]]:
    assert set(body) == {"error"}
    err = body["error"]
    assert (err["code"], err["status"]) == (http, status) and isinstance(err["message"], str)
    (failure,) = err["details"]
    assert failure["@type"] == FAILURE_TYPE and failure["requestId"]
    return failure["errors"]


async def test_gads_token_endpoint_shapes(gads: tuple[FastAPI, httpx.AsyncClient, dict[str, str]]) -> None:
    _, c, _auth = gads
    ok = await c.post("/token", data={"grant_type": "refresh_token", "client_id": "mock-client-id",
                                      "client_secret": CLIENT_SECRET, "refresh_token": REFRESH_TOKEN})
    assert set(ok.json()) == {"access_token", "expires_in", "scope", "token_type"}
    assert (ok.json()["expires_in"], ok.json()["scope"], ok.json()["token_type"]) == (
        3599, "https://www.googleapis.com/auth/adwords", "Bearer")
    bad = await c.post("/token", data={"grant_type": "refresh_token", "client_id": "mock-client-id",
                                       "client_secret": CLIENT_SECRET, "refresh_token": "1//x"})
    assert (bad.status_code, bad.json()) == (400, {"error": "invalid_grant", "error_description": "Bad Request"})
    grant = await c.post("/token", data={"grant_type": "password"})
    assert grant.json()["error"] == "unsupported_grant_type"


async def test_gads_search_rows_are_camel_case_with_string_ids(
        gads: tuple[FastAPI, httpx.AsyncClient, dict[str, str]]) -> None:
    _, c, auth = gads
    campaign_rn, _ = await gads_fixture_objects(c, auth)
    response = await c.post(f"/v26/customers/{CUSTOMER_ID}/googleAds:search", headers=auth, json={
        "query": "SELECT ad_group.id, ad_group.name, ad_group.status, campaign.id, campaign_budget.amount_micros "
                 "FROM ad_group WHERE ad_group.status != 'REMOVED'"})
    body = response.json()
    assert set(body) == {"results", "fieldMask"}  # no nextPageToken on the last page
    assert body["fieldMask"] == "adGroup.id,adGroup.name,adGroup.status,campaign.id,campaignBudget.amountMicros"
    row = body["results"][0]
    assert set(row) == {"adGroup", "campaign", "campaignBudget"}
    assert set(row["adGroup"]) == {"resourceName", "id", "name", "status"}
    assert row["adGroup"]["resourceName"] == f"customers/{CUSTOMER_ID}/adGroups/{row['adGroup']['id']}"
    assert isinstance(row["adGroup"]["id"], str) and row["adGroup"]["status"] == "ENABLED"
    assert row["campaign"]["resourceName"] == campaign_rn
    assert row["campaignBudget"]["amountMicros"] == "6000000000"  # int64 as a string


async def test_gads_search_stream_is_an_array_of_batches(
        gads: tuple[FastAPI, httpx.AsyncClient, dict[str, str]]) -> None:
    _, c, auth = gads
    await gads_fixture_objects(c, auth)
    response = await c.post(f"/v26/customers/{CUSTOMER_ID}/googleAds:searchStream", headers=auth,
                            json={"query": "SELECT ad_group.id FROM ad_group"})
    batches = response.json()
    assert isinstance(batches, list) and len(batches) == 1
    assert set(batches[0]) == {"results", "fieldMask", "requestId"} and len(batches[0]["results"]) == 2


async def test_gads_page_token_paging() -> None:
    app = google_app(page_size=1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://googleads.test") as c:
        token = (await c.post("/token", data={"grant_type": "refresh_token", "client_id": "mock-client-id",
                                               "client_secret": CLIENT_SECRET, "refresh_token": REFRESH_TOKEN}))
        auth = {"Authorization": f"Bearer {token.json()['access_token']}"}
        await gads_fixture_objects(c, auth)
        url, query = f"/v26/customers/{CUSTOMER_ID}/googleAds:search", "SELECT ad_group.id FROM ad_group"
        first = (await c.post(url, headers=auth, json={"query": query})).json()
        assert len(first["results"]) == 1 and first["nextPageToken"]
        second = (await c.post(url, headers=auth, json={"query": query, "pageToken": first["nextPageToken"]})).json()
        assert len(second["results"]) == 1 and "nextPageToken" not in second
        other = await c.post(url, headers=auth, json={"query": "SELECT ad_group.name FROM ad_group",
                                                      "pageToken": first["nextPageToken"]})
        errors = failure_errors(other.json(), 400, "INVALID_ARGUMENT")
        assert errors[0]["errorCode"] == {"requestError": "INVALID_PAGE_TOKEN"}


async def test_gads_auth_errors(gads: tuple[FastAPI, httpx.AsyncClient, dict[str, str]]) -> None:
    _, c, auth = gads
    query = {"query": "SELECT customer.id FROM customer"}
    url = f"/v26/customers/{CUSTOMER_ID}/googleAds:search"
    unauthenticated = (await c.post(url, json=query)).json()["error"]
    assert (unauthenticated["code"], unauthenticated["status"]) == (401, "UNAUTHENTICATED")
    assert unauthenticated["details"][0]["@type"] == "type.googleapis.com/google.rpc.DebugInfo"
    wrong_customer = await c.post("/v26/customers/1111111111/googleAds:search", headers=auth, json=query)
    errors = failure_errors(wrong_customer.json(), 403, "PERMISSION_DENIED")
    assert errors[0]["errorCode"] == {"authorizationError": "USER_PERMISSION_DENIED"}
    for login, expected in (("5555555555", 403), (MANAGER_ID, 200), (CUSTOMER_ID, 200)):
        response = await c.post(url, headers={**auth, "login-customer-id": login, "developer-token": "ignored"},
                                json=query)
        assert response.status_code == expected


async def test_gads_query_errors(gads: tuple[FastAPI, httpx.AsyncClient, dict[str, str]]) -> None:
    _, c, auth = gads
    url = f"/v26/customers/{CUSTOMER_ID}/googleAds:search"
    unknown = await c.post(url, headers=auth, json={"query": "SELECT ad_group.colour FROM ad_group"})
    assert failure_errors(unknown.json(), 400, "INVALID_ARGUMENT")[0]["errorCode"] == {
        "queryError": "UNRECOGNIZED_FIELD"}
    garbage = await c.post(url, headers=auth, json={"query": "DROP TABLE campaign"})
    assert failure_errors(garbage.json(), 400, "INVALID_ARGUMENT")[0]["errorCode"] == {
        "queryError": "UNEXPECTED_INPUT"}


async def test_gads_mutate_shapes(gads: tuple[FastAPI, httpx.AsyncClient, dict[str, str]]) -> None:
    app, c, auth = gads
    _, groups = await gads_fixture_objects(c, auth)
    url = f"/v26/customers/{CUSTOMER_ID}/adGroups:mutate"

    def update(rn: str, status: str = "PAUSED") -> dict[str, Any]:
        return {"update": {"resourceName": rn, "status": status}, "updateMask": "status"}

    plain = (await c.post(url, headers=auth, json={"operations": [update(groups[0])]})).json()
    assert plain == {"results": [{"resourceName": groups[0]}]}
    full = (await c.post(url, headers=auth, json={"operations": [update(groups[0], "ENABLED")],
                                                  "responseContentType": "MUTABLE_RESOURCE"})).json()
    assert full["results"][0]["adGroup"]["status"] == "ENABLED" and full["results"][0]["adGroup"]["id"].isdigit()

    validate = await c.post(url, headers=auth, json={"operations": [update(groups[0])], "validateOnly": True})
    assert validate.json() == {}
    assert app.state.store.data["ad_groups"][groups[0].rsplit("/", 1)[1]]["status"] == "ENABLED"  # not applied

    missing = f"customers/{CUSTOMER_ID}/adGroups/42"
    atomic = await c.post(url, headers=auth, json={"operations": [update(groups[0]), update(missing)]})
    errors = failure_errors(atomic.json(), 400, "INVALID_ARGUMENT")
    assert errors[0]["errorCode"] == {"mutateError": "RESOURCE_NOT_FOUND"}
    assert errors[0]["location"]["fieldPathElements"][0] == {"fieldName": "operations", "index": 1}
    assert app.state.store.data["ad_groups"][groups[0].rsplit("/", 1)[1]]["status"] == "ENABLED"  # all or nothing

    partial = (await c.post(url, headers=auth, json={"operations": [update(missing), update(groups[1])],
                                                     "partialFailure": True})).json()
    assert partial["results"] == [{}, {"resourceName": groups[1]}]
    pfe = partial["partialFailureError"]
    assert pfe["code"] == 3 and "operations[0]" in pfe["message"]
    assert pfe["details"][0]["@type"] == FAILURE_TYPE
    assert app.state.store.data["ad_groups"][groups[1].rsplit("/", 1)[1]]["status"] == "PAUSED"

    not_an_object = await c.post(url, headers=auth, json={"operations": [{"create": ["G"]}]})
    assert failure_errors(not_an_object.json(), 400, "INVALID_ARGUMENT")[0]["errorCode"] == {"requestError": "UNKNOWN"}

    no_mask = await c.post(url, headers=auth, json={"operations": [{"update": {"resourceName": groups[0],
                                                                               "status": "PAUSED"}}]})
    assert failure_errors(no_mask.json(), 400, "INVALID_ARGUMENT")[0]["errorCode"] == {
        "fieldMaskError": "FIELD_MASK_MISSING"}


async def test_gads_partial_failure_fault_with_partial_failure_on(
        gads: tuple[FastAPI, httpx.AsyncClient, dict[str, str]]) -> None:
    app, c, auth = gads
    _, groups = await gads_fixture_objects(c, auth)
    await add_faults(app, {"match": {"path_regex": "adGroups:mutate$"}, "response": "partial_failure", "op_index": 1})
    ops = [{"update": {"resourceName": rn, "status": "PAUSED"}, "updateMask": "status"} for rn in groups]
    body = (await c.post(f"/v26/customers/{CUSTOMER_ID}/adGroups:mutate", headers=auth,
                         json={"operations": ops, "partialFailure": True})).json()
    assert body["results"] == [{"resourceName": groups[0]}, {}]
    assert body["partialFailureError"]["details"][0]["errors"][0]["location"]["fieldPathElements"][0] == {
        "fieldName": "operations", "index": 1}


async def test_gads_error_presets_shape(gads: tuple[FastAPI, httpx.AsyncClient, dict[str, str]]) -> None:
    app, c, auth = gads
    url = f"/v26/customers/{CUSTOMER_ID}/googleAds:search"
    expected = {"permission_denied": (403, "PERMISSION_DENIED"), "quota": (429, "RESOURCE_EXHAUSTED"),
                "internal": (500, "INTERNAL"), "unavailable": (503, "UNAVAILABLE")}
    for preset, (http, status) in expected.items():
        await add_faults(app, {"response": preset})
        response = await c.post(url, headers=auth, json={"query": "SELECT customer.id FROM customer"})
        assert response.status_code == http and response.headers["request-id"]
        assert failure_errors(response.json(), http, status)[0]["errorCode"]
