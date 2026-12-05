"""MetaClient against the in-process Meta Graph mock: happy paths, paging, error mapping, retries, outcome-unknown."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import pytest
from fastapi import FastAPI

from adpilot.platforms.base import PlatformError
from adpilot.platforms.meta import MetaClient
from tests.platform_helpers import (
    AD_ACCOUNT,
    META_TOKEN,
    ASGITimeoutTransport,
    FailFirstTransport,
    FakeSleep,
    add_faults,
    make_settings,
    meta_app,
)

pytestmark = pytest.mark.asyncio

TARGETING = {"geo_locations": {"countries": ["IN"]}}
OBJECT_PATH = r"^/v27\.0/\d+$"


@dataclass
class Env:
    app: FastAPI
    transport: ASGITimeoutTransport
    sleep: FakeSleep
    client: MetaClient
    campaign_id: str
    adset_id: str


def new_client(app: FastAPI, sleep: FakeSleep, transport: httpx.AsyncBaseTransport | None = None,
               **settings: object) -> MetaClient:
    return MetaClient(make_settings(**settings), transport=transport or ASGITimeoutTransport(app), sleep=sleep)


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    app = meta_app()
    transport, sleep = ASGITimeoutTransport(app), FakeSleep()
    client = MetaClient(make_settings(), transport=transport, sleep=sleep)
    campaign_id = await client.create_campaign(name="Wedding Season Sale", objective="OUTCOME_AWARENESS", status="ACTIVE")
    adset_id = await client.create_ad_set(
        campaign_id=campaign_id, name="WS | Women", daily_budget_minor=1_600_000, targeting=TARGETING,
        billing_event="IMPRESSIONS", optimization_goal="REACH", bid_strategy="LOWEST_COST_WITHOUT_CAP",
        status="ACTIVE")
    transport.requests.clear()
    yield Env(app, transport, sleep, client, campaign_id, adset_id)
    await client.aclose()


def assert_no_secret(err: PlatformError) -> None:
    for text in (str(err), repr(err), err.message, str(err.details)):
        assert META_TOKEN not in text


# ---------------------------------------------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------------------------------------------

async def test_get_ad_set_normalises_graph_strings(env: Env) -> None:
    adset = await env.client.get_ad_set(env.adset_id)
    assert adset.platform == "meta"
    assert adset.id == env.adset_id and adset.campaign_id == env.campaign_id
    assert adset.name == "WS | Women"
    assert adset.status == "ACTIVE" and adset.raw_status == "ACTIVE" and adset.effective_status == "ACTIVE"
    assert adset.daily_budget_minor == 1_600_000  # Graph sends "1600000"


async def test_token_goes_in_query_for_get_and_form_for_post(env: Env) -> None:
    await env.client.get_ad_set(env.adset_id)
    await env.client.set_status(env.adset_id, "PAUSED")
    get, post = env.transport.requests
    assert get.url.params["access_token"] == META_TOKEN and get.content == b""
    assert "access_token" not in post.url.params
    assert post.headers["content-type"] == "application/x-www-form-urlencoded"
    assert f"access_token={META_TOKEN}".encode() in post.content
    assert "authorization" not in {k.lower() for k in post.headers}


async def test_set_status_and_budget_then_read_back(env: Env) -> None:
    await env.client.set_status(env.adset_id, "PAUSED")
    await env.client.set_daily_budget(env.adset_id, 1_200_000)
    adset = await env.client.get_ad_set(env.adset_id)
    assert (adset.status, adset.raw_status, adset.daily_budget_minor) == ("PAUSED", "PAUSED", 1_200_000)
    await env.client.set_status(env.adset_id, "ACTIVE")
    assert (await env.client.get_ad_set(env.adset_id)).status == "ACTIVE"


async def test_paused_campaign_shows_as_campaign_paused(env: Env) -> None:
    await env.client.set_status(env.campaign_id, "PAUSED")
    adset = await env.client.get_ad_set(env.adset_id)
    assert adset.status == "ACTIVE" and adset.effective_status == "CAMPAIGN_PAUSED"


async def test_list_follows_paging_next(env: Env) -> None:
    for i in range(6):
        await env.client.create_ad_set(
            campaign_id=env.campaign_id, name=f"extra {i}", daily_budget_minor=50_000 + i, targeting=TARGETING,
            billing_event="IMPRESSIONS", optimization_goal="REACH", bid_strategy="LOWEST_COST_WITHOUT_CAP",
            status="PAUSED")
    client = MetaClient(make_settings(), transport=env.transport, sleep=env.sleep, page_limit=3)
    env.transport.requests.clear()
    adsets = await client.list_ad_sets()
    assert len(adsets) == 7 and len({a.id for a in adsets}) == 7
    gets = [r for r in env.transport.requests if r.method == "GET"]
    assert len(gets) == 3  # 3 + 3 + 1
    assert "after" not in gets[0].url.params and all("after" in r.url.params for r in gets[1:])
    assert {a.name for a in adsets if a.status == "PAUSED"} == {f"extra {i}" for i in range(6)}


async def test_list_stops_at_max_pages(env: Env) -> None:
    for i in range(4):
        await env.client.create_ad_set(
            campaign_id=env.campaign_id, name=f"extra {i}", daily_budget_minor=50_000, targeting=TARGETING,
            billing_event="IMPRESSIONS", optimization_goal="REACH", bid_strategy="LOWEST_COST_WITHOUT_CAP",
            status="ACTIVE")
    client = MetaClient(make_settings(), transport=env.transport, sleep=env.sleep, page_limit=2, max_pages=2)
    with pytest.raises(PlatformError) as info:
        await client.list_ad_sets()
    assert info.value.kind == "unknown" and "pages" in info.value.message


async def test_paging_next_to_another_host_is_not_followed(env: Env) -> None:
    evil = f"http://evil.test/v27.0/{AD_ACCOUNT}/adsets?access_token={META_TOKEN}&after=x"
    await add_faults(env.app, {"match": {"method": "GET", "path_regex": "/adsets$"}, "response": {
        "status": 200, "body": {"data": [{"id": "1"}], "paging": {"next": evil}}}})
    with pytest.raises(PlatformError) as info:
        await env.client.list_ad_sets()
    assert "another host" in info.value.message
    assert all(r.url.host == "graph.test" for r in env.transport.requests)
    assert_no_secret(info.value)


async def test_account_and_campaign_helpers(env: Env) -> None:
    account = await env.client.get_ad_account()
    assert account["id"] == AD_ACCOUNT and account["currency"] == "INR"
    campaigns = await env.client.list_campaigns()
    assert [(c["id"], c["name"], c["status"], c["objective"]) for c in campaigns] == [
        (env.campaign_id, "Wedding Season Sale", "ACTIVE", "OUTCOME_AWARENESS")]


async def test_ad_account_id_without_act_prefix_is_normalised() -> None:
    client = new_client(meta_app(), FakeSleep(), meta_ad_account_id=AD_ACCOUNT.removeprefix("act_"))
    assert client.ad_account_id == AD_ACCOUNT
    assert (await client.get_ad_account())["id"] == AD_ACCOUNT
    await client.aclose()


# ---------------------------------------------------------------------------------------------------------------
# Input validation happens before any request
# ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("budget", [0, -100, True, 12.5, "50000"])
async def test_invalid_budget_rejected_locally(env: Env, budget: object) -> None:
    with pytest.raises(PlatformError) as info:
        await env.client.set_daily_budget(env.adset_id, budget)  # type: ignore[arg-type]
    assert info.value.kind == "invalid"
    assert env.transport.requests == []


@pytest.mark.parametrize("bad_id", ["../act_1000000000000001/adsets", "123?fields=x", "", "12 34", "act_1"])
async def test_non_numeric_ids_never_reach_the_url(env: Env, bad_id: str) -> None:
    for call in (env.client.get_ad_set(bad_id), env.client.set_status(bad_id, "PAUSED")):
        with pytest.raises(PlatformError) as info:
            await call
        assert info.value.kind == "invalid"
    assert env.transport.requests == []


async def test_invalid_status_rejected_locally(env: Env) -> None:
    with pytest.raises(PlatformError) as info:
        await env.client.set_status(env.adset_id, "DELETED")  # type: ignore[arg-type]
    assert info.value.kind == "invalid" and env.transport.requests == []


# ---------------------------------------------------------------------------------------------------------------
# Error mapping and retries
# ---------------------------------------------------------------------------------------------------------------

PRESETS = [
    # preset, kind, code, subcode, transient
    ("token_expired", "auth", 190, 463, False),
    ("invalid_token", "auth", 190, 467, False),
    ("permission", "permission", 200, None, False),
    ("no_ads_management", "permission", 294, None, False),
    ("app_permission", "permission", 10, None, False),
    ("not_found", "not_found", 100, 33, False),
    ("rate_limit_user", "rate_limit", 17, None, False),  # score limits: a retry only adds to the score
    ("rate_limit_custom", "rate_limit", 613, 1487742, True),
    ("ads_mgmt_buc", "rate_limit", 80004, 2446079, False),
    ("server_500", "server", 2, None, True),
    ("budget_change_limit", "rate_limit", 613, 1487632, False),
]


@pytest.mark.parametrize(("preset", "kind", "code", "subcode", "transient"), PRESETS)
async def test_read_error_presets(env: Env, preset: str, kind: str, code: int, subcode: int | None,
                                  transient: bool) -> None:
    await add_faults(env.app, {"match": {"method": "GET"}, "times": None, "response": preset})
    with pytest.raises(PlatformError) as info:
        await env.client.get_ad_set(env.adset_id)
    err = info.value
    assert (err.platform, err.kind, err.code, err.subcode, err.transient) == ("meta", kind, code, subcode, transient)
    assert err.trace_id and not err.outcome_unknown
    assert env.transport.count("GET") == (3 if transient else 1)
    assert env.sleep.calls == ([0.5, 1.5] if transient else [])
    assert_no_secret(err)


async def test_transient_read_error_then_success(env: Env) -> None:
    await add_faults(env.app, {"match": {"method": "GET"}, "times": 1, "response": "rate_limit_custom"})
    assert (await env.client.get_ad_set(env.adset_id)).id == env.adset_id
    assert env.transport.count("GET") == 2 and env.sleep.calls == [0.5]


async def test_auth_error_on_write_is_not_retried(env: Env) -> None:
    await add_faults(env.app, {"match": {"method": "POST"}, "times": None, "response": "token_expired"})
    with pytest.raises(PlatformError) as info:
        await env.client.set_status(env.adset_id, "PAUSED")
    assert info.value.kind == "auth" and not info.value.outcome_unknown
    assert env.transport.count("POST") == 1 and env.sleep.calls == []


async def test_rate_limited_write_is_retried_then_applied(env: Env) -> None:
    await add_faults(env.app, {"match": {"method": "POST", "path_regex": OBJECT_PATH}, "times": 2,
                               "response": "rate_limit_custom"})
    await env.client.set_status(env.adset_id, "PAUSED")
    assert env.transport.count("POST") == 3 and env.sleep.calls == [0.5, 1.5]
    assert (await env.client.get_ad_set(env.adset_id)).status == "PAUSED"


async def test_server_error_on_write_retried_and_final_failure_is_outcome_unknown(env: Env) -> None:
    await add_faults(env.app, {"match": {"method": "POST"}, "times": None, "response": "server_500"})
    with pytest.raises(PlatformError) as info:
        await env.client.set_daily_budget(env.adset_id, 1_000_000)
    err = info.value
    assert (err.kind, err.http_status, err.code, err.outcome_unknown) == ("server", 500, 2, True)
    assert env.transport.count("POST") == 3 and env.sleep.calls == [0.5, 1.5]


async def test_budget_change_limit_is_not_retried(env: Env) -> None:
    await add_faults(env.app, {"match": {"method": "POST"}, "times": None, "response": "budget_change_limit"})
    with pytest.raises(PlatformError) as info:
        await env.client.set_daily_budget(env.adset_id, 1_000_000)
    assert info.value.kind == "rate_limit" and not info.value.transient
    assert "4 times per hour" in info.value.message  # error_user_msg is preferred over the generic message
    assert env.transport.count("POST") == 1


async def test_custom_error_with_is_transient_is_retried(env: Env) -> None:
    body = {"error": {"message": "Service temporarily unavailable", "type": "FacebookApiException", "code": 999,
                      "is_transient": True, "fbtrace_id": "Xyz"}}
    await add_faults(env.app, {"match": {"method": "GET"}, "times": 1, "response": {"status": 400, "body": body}})
    assert (await env.client.get_ad_set(env.adset_id)).id == env.adset_id
    assert env.sleep.calls == [0.5]


async def test_html_502_from_a_proxy_is_a_transient_server_error(env: Env) -> None:
    await add_faults(env.app, {"match": {"method": "GET"}, "times": None,
                               "response": {"status": 502, "body": "<html>Bad Gateway</html>"}})
    with pytest.raises(PlatformError) as info:
        await env.client.get_ad_set(env.adset_id)
    assert (info.value.kind, info.value.transient, info.value.http_status) == ("server", True, 502)


async def test_wrong_token_is_auth_error_without_leaking_it(env: Env) -> None:
    wrong = "EAAB-some-other-token-that-is-wrong"
    client = new_client(env.app, env.sleep, meta_access_token=wrong)
    with pytest.raises(PlatformError) as info:
        await client.get_ad_set(env.adset_id)
    assert (info.value.kind, info.value.code) == ("auth", 190)
    assert wrong not in str(info.value) and wrong not in repr(info.value)
    await client.aclose()


async def test_unknown_object_is_not_found(env: Env) -> None:
    with pytest.raises(PlatformError) as info:
        await env.client.get_ad_set("120999999999999")
    assert (info.value.kind, info.value.code, info.value.subcode) == ("not_found", 100, 33)


async def test_wrong_ad_account_is_not_found(env: Env) -> None:
    client = new_client(env.app, env.sleep, meta_ad_account_id="act_2000000000000002")
    with pytest.raises(PlatformError) as info:
        await client.list_ad_sets()
    assert (info.value.kind, info.value.subcode) == ("not_found", 33)
    await client.aclose()


# ---------------------------------------------------------------------------------------------------------------
# Network failures: reads retry; writes that may have landed are outcome_unknown and never retried
# ---------------------------------------------------------------------------------------------------------------

async def test_read_timeout_is_retried_as_transient_network_error(env: Env) -> None:
    client = new_client(env.app, env.sleep, transport=env.transport, http_timeout_s=0.05)
    await add_faults(env.app, {"match": {"method": "GET"}, "times": None, "response": "timeout", "sleep_s": 30})
    with pytest.raises(PlatformError) as info:
        await client.get_ad_set(env.adset_id)
    assert (info.value.kind, info.value.transient, info.value.outcome_unknown) == ("network", True, False)
    assert env.transport.count("GET") == 3 and env.sleep.calls == [0.5, 1.5]


async def test_write_timeout_is_outcome_unknown_and_not_retried(env: Env) -> None:
    client = new_client(env.app, env.sleep, transport=env.transport, http_timeout_s=0.05)
    await add_faults(env.app, {"match": {"method": "POST"}, "times": 1, "response": "timeout", "sleep_s": 30})
    with pytest.raises(PlatformError) as info:
        await client.set_status(env.adset_id, "PAUSED")
    err = info.value
    assert (err.kind, err.outcome_unknown, err.transient) == ("network", True, False)
    assert env.transport.count("POST") == 1 and env.sleep.calls == []
    assert (await client.get_ad_set(env.adset_id)).status == "ACTIVE"  # this fault never applied the write
    assert_no_secret(err)


async def test_apply_then_timeout_leaves_the_change_visible_on_read_back(env: Env) -> None:
    client = new_client(env.app, env.sleep, transport=env.transport, http_timeout_s=0.05)
    await add_faults(env.app, {"match": {"method": "POST"}, "times": 1, "response": "apply_then_timeout",
                               "sleep_s": 30})
    with pytest.raises(PlatformError) as info:
        await client.set_daily_budget(env.adset_id, 1_100_000)
    assert info.value.outcome_unknown and env.transport.count("POST") == 1
    assert (await client.get_ad_set(env.adset_id)).daily_budget_minor == 1_100_000  # the truth, by reading back


async def test_connection_refused_on_write_is_retried_because_nothing_was_sent(env: Env) -> None:
    client = new_client(env.app, env.sleep, transport=FailFirstTransport(env.transport, httpx.ConnectError))
    await client.set_status(env.adset_id, "PAUSED")
    assert env.sleep.calls == [0.5]
    assert (await client.get_ad_set(env.adset_id)).status == "PAUSED"


async def test_create_is_not_retried_after_server_error(env: Env) -> None:
    await add_faults(env.app, {"match": {"method": "POST", "path_regex": "/campaigns$"}, "times": 1,
                               "response": "server_500"})
    with pytest.raises(PlatformError) as info:
        await env.client.create_campaign(name="Once", objective="OUTCOME_AWARENESS", status="PAUSED")
    assert info.value.outcome_unknown and env.transport.count("POST") == 1 and env.sleep.calls == []


async def test_create_is_retried_after_rate_limit(env: Env) -> None:
    await add_faults(env.app, {"match": {"method": "POST", "path_regex": "/campaigns$"}, "times": 1,
                               "response": "rate_limit_custom"})
    campaign_id = await env.client.create_campaign(name="Twice", objective="OUTCOME_AWARENESS", status="PAUSED")
    assert campaign_id.isdigit() and env.transport.count("POST") == 2
    assert [c["name"] for c in await env.client.list_campaigns()].count("Twice") == 1


# ---------------------------------------------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------------------------------------------

async def test_httpx_request_logs_redact_the_token(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="httpx"):
        await env.client.list_ad_sets()
        await env.client.get_ad_set(env.adset_id)
    assert "HTTP Request" in caplog.text and "access_token=[redacted]" in caplog.text
    assert META_TOKEN not in caplog.text


def test_appsecret_proof_added_when_secret_set(monkeypatch):
    import hashlib
    import hmac

    from adpilot.config import Settings
    from adpilot.platforms.meta import MetaClient

    monkeypatch.setenv("META_APP_SECRET", "s3cret")
    monkeypatch.setenv("META_ACCESS_TOKEN", "tok")
    auth = MetaClient(Settings())._auth()
    assert auth["appsecret_proof"] == hmac.new(b"s3cret", b"tok", hashlib.sha256).hexdigest()
    monkeypatch.delenv("META_APP_SECRET")
    assert "appsecret_proof" not in MetaClient(Settings())._auth()
