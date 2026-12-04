"""GoogleAdsClient against the in-process Google Ads mock: OAuth, paging, mutate, error mapping, retries."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import pytest
from fastapi import FastAPI

from adpilot.platforms.base import PlatformError
from adpilot.platforms.google_ads import GoogleAdsClient
from tests.platform_helpers import (
    CLIENT_SECRET,
    CUSTOMER_ID,
    MANAGER_ID,
    REFRESH_TOKEN,
    ASGITimeoutTransport,
    FakeClock,
    FakeSleep,
    add_faults,
    google_app,
    make_settings,
)

pytestmark = pytest.mark.asyncio

MUTATE = r"/adGroups:mutate$"
SEARCH = r"googleAds:search$"


@dataclass
class Env:
    app: FastAPI
    transport: ASGITimeoutTransport
    sleep: FakeSleep
    clock: FakeClock
    client: GoogleAdsClient
    campaign_id: str
    group_ids: list[str]

    def client_with(self, **settings: object) -> GoogleAdsClient:
        return GoogleAdsClient(make_settings(**settings), transport=self.transport, sleep=self.sleep,
                               clock=self.clock)


async def build(page_size: int = 10_000, groups: int = 2) -> Env:
    app = google_app(page_size=page_size)
    transport, sleep, clock = ASGITimeoutTransport(app), FakeSleep(), FakeClock()
    client = GoogleAdsClient(make_settings(), transport=transport, sleep=sleep, clock=clock)
    budget = await client.create_campaign_budget(name="Search - Brand budget", daily_budget_minor=600_000)
    campaign_id = await client.create_campaign(name="Search - Brand", budget_resource_name=budget, status="ACTIVE")
    group_ids = [await client.create_ad_group(campaign_id=campaign_id, name=f"Group {i}", status="ACTIVE",
                                              cpc_bid_minor=1_000) for i in range(groups)]
    transport.requests.clear()
    return Env(app, transport, sleep, clock, client, campaign_id, group_ids)


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    built = await build()
    yield built
    await built.client.aclose()


def assert_no_secret(err: PlatformError) -> None:
    for text in (str(err), repr(err), err.message, str(err.details)):
        assert CLIENT_SECRET not in text and REFRESH_TOKEN not in text and "ya29." not in text


# ---------------------------------------------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------------------------------------------

async def test_token_is_fetched_once_and_cached(env: Env) -> None:
    client = env.client_with()
    await client.list_ad_sets()
    await client.get_ad_set(env.group_ids[0])
    assert env.transport.count("POST", "/token") == 1
    token_request = next(r for r in env.transport.requests if r.url.path == "/token")
    assert token_request.headers["content-type"] == "application/x-www-form-urlencoded"
    form = dict(httpx.QueryParams(token_request.content.decode()))
    assert form == {"grant_type": "refresh_token", "client_id": "mock-client-id", "client_secret": CLIENT_SECRET,
                    "refresh_token": REFRESH_TOKEN}


async def test_token_is_refreshed_60s_before_expiry(env: Env) -> None:
    client = env.client_with()
    await client.list_ad_sets()
    env.clock.now += 3599 - 61
    await client.list_ad_sets()
    assert env.transport.count("POST", "/token") == 1
    env.clock.now += 2  # now inside the last 60 s of the token's life
    await client.list_ad_sets()
    assert env.transport.count("POST", "/token") == 2


async def test_401_triggers_exactly_one_refresh_and_resend(env: Env) -> None:
    client = env.client_with()
    await client.list_ad_sets()
    await add_faults(env.app, {"match": {"path_regex": SEARCH}, "times": 1, "response": "unauthenticated"})
    assert len(await client.list_ad_sets()) == 2
    assert env.transport.count("POST", "/token") == 2
    assert env.sleep.calls == []


async def test_persistent_401_is_auth_error_after_one_refresh(env: Env) -> None:
    client = env.client_with()
    await add_faults(env.app, {"match": {"path_regex": SEARCH}, "times": None, "response": "unauthenticated"})
    with pytest.raises(PlatformError) as info:
        await client.list_ad_sets()
    err = info.value
    assert (err.kind, err.http_status, err.code, err.transient) == ("auth", 401, "UNAUTHENTICATED", False)
    assert env.transport.count("POST", "/token") == 2 and env.transport.count("POST", "googleAds:search") == 2
    assert_no_secret(err)


async def test_mock_restart_forgets_tokens_and_client_recovers(env: Env) -> None:
    client = env.client_with()
    await client.list_ad_sets()
    env.app.state.tokens.clear()  # what a restart of the mock (or a revoked token) looks like to the client
    assert len(await client.list_ad_sets()) == 2
    assert env.transport.count("POST", "/token") == 2


async def test_bad_refresh_token_is_auth_error(env: Env) -> None:
    client = env.client_with(google_oauth_refresh_token="1//revoked")
    with pytest.raises(PlatformError) as info:
        await client.list_ad_sets()
    err = info.value
    assert (err.kind, err.code, err.http_status) == ("auth", "invalid_grant", 400)
    assert "invalid_grant" in err.message and "1//revoked" not in str(err)
    assert env.transport.count("POST", "/token") == 1  # not retried: a bad grant does not heal


async def test_token_endpoint_5xx_is_retried(env: Env) -> None:
    await add_faults(env.app, {"match": {"path_regex": "^/token$"}, "times": 1, "response": "unavailable"})
    client = env.client_with()
    assert len(await client.list_ad_sets()) == 2
    assert env.transport.count("POST", "/token") == 2 and env.sleep.calls == [0.5]


# ---------------------------------------------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------------------------------------------

async def test_optional_headers_absent_when_not_configured(env: Env) -> None:
    await env.client.list_ad_sets()
    api = next(r for r in env.transport.requests if "googleAds:search" in r.url.path)
    assert api.headers["authorization"].startswith("Bearer ya29.")
    assert "login-customer-id" not in api.headers and "developer-token" not in api.headers
    assert api.headers["content-type"] == "application/json"


async def test_manager_login_customer_id_and_ignored_developer_token(env: Env) -> None:
    client = env.client_with(google_ads_login_customer_id=MANAGER_ID, google_ads_developer_token="legacy-token")
    assert len(await client.list_ad_sets()) == 2
    api = next(r for r in env.transport.requests if "googleAds:search" in r.url.path)
    assert api.headers["login-customer-id"] == MANAGER_ID and api.headers["developer-token"] == "legacy-token"


async def test_wrong_login_customer_id_is_permission_error(env: Env) -> None:
    client = env.client_with(google_ads_login_customer_id="5555555555")
    with pytest.raises(PlatformError) as info:
        await client.list_ad_sets()
    err = info.value
    assert (err.kind, err.http_status, err.code) == ("permission", 403, "authorizationError.USER_PERMISSION_DENIED")
    assert err.trace_id


# ---------------------------------------------------------------------------------------------------------------
# Reads and writes
# ---------------------------------------------------------------------------------------------------------------

async def test_list_and_get_normalise_ad_groups(env: Env) -> None:
    groups = await env.client.list_ad_sets()
    expected = {gid: f"Group {i}" for i, gid in enumerate(env.group_ids)}
    assert {(g.id, g.name, g.status, g.raw_status, g.campaign_id, g.daily_budget_minor) for g in groups} == {
        (gid, name, "ACTIVE", "ENABLED", env.campaign_id, None) for gid, name in expected.items()}
    one = await env.client.get_ad_set(env.group_ids[1])
    assert (one.platform, one.id, one.name, one.effective_status) == ("google_ads", env.group_ids[1], "Group 1",
                                                                      "ENABLED")


async def test_list_follows_next_page_token() -> None:
    env = await build(page_size=2, groups=5)
    groups = await env.client.list_ad_sets()
    assert sorted(g.id for g in groups) == sorted(env.group_ids)
    searches = [json.loads(r.content) for r in env.transport.requests if "googleAds:search" in r.url.path]
    assert len(searches) == 3
    assert "pageToken" not in searches[0] and all(s["pageToken"] for s in searches[1:])
    await env.client.aclose()


async def test_set_status_maps_active_to_enabled(env: Env) -> None:
    gid = env.group_ids[0]
    await env.client.set_status(gid, "PAUSED")
    body = json.loads(next(r for r in env.transport.requests if r.url.path.endswith("adGroups:mutate")).content)
    assert body == {"operations": [{"update": {"resourceName": f"customers/{CUSTOMER_ID}/adGroups/{gid}",
                                               "status": "PAUSED"}, "updateMask": "status"}],
                    "partialFailure": False, "validateOnly": False, "responseContentType": "RESOURCE_NAME_ONLY"}
    assert (await env.client.get_ad_set(gid)).status == "PAUSED"
    await env.client.set_status(gid, "ACTIVE")
    group = await env.client.get_ad_set(gid)
    assert (group.status, group.raw_status) == ("ACTIVE", "ENABLED")


async def test_paused_campaign_shows_in_effective_status(env: Env) -> None:
    await env.client.set_campaign_status(env.campaign_id, "PAUSED")
    group = await env.client.get_ad_set(env.group_ids[0])
    assert (group.status, group.effective_status) == ("ACTIVE", "CAMPAIGN_PAUSED")


async def test_set_daily_budget_is_unsupported_and_sends_nothing(env: Env) -> None:
    with pytest.raises(PlatformError) as info:
        await env.client.set_daily_budget(env.group_ids[0], 500_000)
    assert info.value.kind == "unsupported" and env.transport.requests == []


async def test_unknown_ad_group_is_not_found(env: Env) -> None:
    with pytest.raises(PlatformError) as info:
        await env.client.get_ad_set("99999999999")
    assert info.value.kind == "not_found"
    with pytest.raises(PlatformError) as info:
        await env.client.set_status("99999999999", "PAUSED")
    assert (info.value.kind, info.value.code) == ("not_found", "mutateError.RESOURCE_NOT_FOUND")
    assert info.value.details["errors"][0]["operation_index"] == 0


@pytest.mark.parametrize("bad_id", ["1 OR 1=1", "1' --", "customers/1/adGroups/2", "", "12a"])
async def test_non_numeric_ids_never_reach_gaql_or_resource_names(env: Env, bad_id: str) -> None:
    for call in (env.client.get_ad_set(bad_id), env.client.set_status(bad_id, "PAUSED")):
        with pytest.raises(PlatformError) as info:
            await call
        assert info.value.kind == "invalid"
    assert env.transport.requests == []


# ---------------------------------------------------------------------------------------------------------------
# Error presets and retries
# ---------------------------------------------------------------------------------------------------------------

PRESETS = [
    # preset, kind, http, code, transient
    ("permission_denied", "permission", 403, "authorizationError.USER_PERMISSION_DENIED", False),
    ("quota", "rate_limit", 429, "quotaError.RESOURCE_EXHAUSTED", True),
    ("internal", "server", 500, "internalError.INTERNAL_ERROR", True),
    ("unavailable", "server", 503, "internalError.TRANSIENT_ERROR", True),
]


@pytest.mark.parametrize(("preset", "kind", "http", "code", "transient"), PRESETS)
async def test_read_error_presets(env: Env, preset: str, kind: str, http: int, code: str, transient: bool) -> None:
    await add_faults(env.app, {"match": {"path_regex": SEARCH}, "times": None, "response": preset})
    with pytest.raises(PlatformError) as info:
        await env.client.list_ad_sets()
    err = info.value
    assert (err.platform, err.kind, err.http_status, err.code, err.transient) == ("google_ads", kind, http, code,
                                                                                 transient)
    assert err.trace_id and not err.outcome_unknown
    assert env.transport.count("POST", "googleAds:search") == (3 if transient else 1)
    assert env.sleep.calls == ([0.5, 1.5] if transient else [])
    assert_no_secret(err)


async def test_quota_on_write_retried_then_applied(env: Env) -> None:
    await add_faults(env.app, {"match": {"path_regex": MUTATE}, "times": 1, "response": "quota"})
    await env.client.set_status(env.group_ids[0], "PAUSED")
    assert env.transport.count("POST", "adGroups:mutate") == 2 and env.sleep.calls == [0.5]
    assert (await env.client.get_ad_set(env.group_ids[0])).status == "PAUSED"


async def test_persistent_server_error_on_write_is_outcome_unknown(env: Env) -> None:
    await add_faults(env.app, {"match": {"path_regex": MUTATE}, "times": None, "response": "internal"})
    with pytest.raises(PlatformError) as info:
        await env.client.set_status(env.group_ids[0], "PAUSED")
    assert (info.value.kind, info.value.outcome_unknown) == ("server", True)
    assert env.transport.count("POST", "adGroups:mutate") == 3


async def test_partial_failure_fault_fails_the_atomic_mutate_and_applies_nothing(env: Env) -> None:
    await add_faults(env.app, {"match": {"path_regex": MUTATE}, "times": 1, "response": "partial_failure",
                               "op_index": 0})
    with pytest.raises(PlatformError) as info:
        await env.client.set_status(env.group_ids[0], "PAUSED")
    err = info.value
    assert (err.kind, err.http_status, err.details["partial_failure"]) == ("not_found", 400, False)
    assert err.details["errors"][0]["operation_index"] == 0
    assert (await env.client.get_ad_set(env.group_ids[0])).status == "ACTIVE"


async def test_partial_failure_error_in_a_200_response_is_raised(env: Env) -> None:
    body = {"results": [{}], "partialFailureError": {
        "code": 3, "message": "Resource was not found., at operations[0].update.resource_name",
        "details": [{"@type": "type.googleapis.com/google.ads.googleads.v26.errors.GoogleAdsFailure",
                     "errors": [{"errorCode": {"mutateError": "RESOURCE_NOT_FOUND"},
                                 "message": "Resource was not found.",
                                 "location": {"fieldPathElements": [{"fieldName": "operations", "index": 0}]}}],
                     "requestId": "req-1"}]}}
    await add_faults(env.app, {"match": {"path_regex": MUTATE}, "times": 1,
                               "response": {"status": 200, "body": body}})
    with pytest.raises(PlatformError) as info:
        await env.client.set_status(env.group_ids[0], "PAUSED")
    err = info.value
    assert (err.kind, err.trace_id, err.details["partial_failure"]) == ("not_found", "req-1", True)


async def test_read_timeout_retried(env: Env) -> None:
    client = env.client_with(http_timeout_s=0.05)
    await client.list_ad_sets()  # token cached first, so only the search hangs
    env.transport.requests.clear()
    await add_faults(env.app, {"match": {"path_regex": SEARCH}, "times": 2, "response": "timeout", "sleep_s": 30})
    assert len(await client.list_ad_sets()) == 2
    assert env.transport.count("POST", "googleAds:search") == 3 and env.sleep.calls == [0.5, 1.5]


async def test_write_timeout_is_outcome_unknown_and_not_retried(env: Env) -> None:
    client = env.client_with(http_timeout_s=0.05)
    await add_faults(env.app, {"match": {"path_regex": MUTATE}, "times": 1, "response": "timeout", "sleep_s": 30})
    with pytest.raises(PlatformError) as info:
        await client.set_status(env.group_ids[0], "PAUSED")
    assert (info.value.kind, info.value.outcome_unknown) == ("network", True)
    assert env.transport.count("POST", "adGroups:mutate") == 1 and env.sleep.calls == []
    assert_no_secret(info.value)


async def test_apply_then_timeout_is_visible_on_read_back(env: Env) -> None:
    client = env.client_with(http_timeout_s=0.05)
    await add_faults(env.app, {"match": {"path_regex": MUTATE}, "times": 1, "response": "apply_then_timeout",
                               "sleep_s": 30})
    with pytest.raises(PlatformError) as info:
        await client.set_status(env.group_ids[0], "PAUSED")
    assert info.value.outcome_unknown
    assert (await client.get_ad_set(env.group_ids[0])).status == "PAUSED"


async def test_create_not_retried_after_server_error(env: Env) -> None:
    await add_faults(env.app, {"match": {"path_regex": MUTATE}, "times": 1, "response": "unavailable"})
    with pytest.raises(PlatformError) as info:
        await env.client.create_ad_group(campaign_id=env.campaign_id, name="Once", status="ACTIVE",
                                         cpc_bid_minor=1_000)
    assert info.value.outcome_unknown and env.transport.count("POST", "adGroups:mutate") == 1


async def test_duplicate_campaign_name_is_invalid(env: Env) -> None:
    budget = await env.client.create_campaign_budget(name="another budget", daily_budget_minor=100_000)
    with pytest.raises(PlatformError) as info:
        await env.client.create_campaign(name="Search - Brand", budget_resource_name=budget, status="ACTIVE")
    assert (info.value.kind, info.value.code) == ("invalid", "campaignError.DUPLICATE_CAMPAIGN_NAME")
