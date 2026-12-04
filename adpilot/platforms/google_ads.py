"""Google Ads API (REST) client for ad groups: the AdPlatform for Google Ads.

Talks to `settings.google_ads_base` (https://googleads.googleapis.com/v26, or the local mock) with an OAuth access
token minted from the refresh token at `settings.google_oauth_token_url` (https://oauth2.googleapis.com/token).
The token is cached until 60 s before it expires; a 401 triggers exactly one refresh and one resend.

Headers: `Authorization: Bearer`, `login-customer-id` (only when set: needed when access is through a manager
account) and `developer-token` (only when set: since 9 Sep 2026 it is optional and ignored by Google).

Budgets live on campaigns in Google Ads, not on ad groups, so `set_daily_budget` raises kind="unsupported".
"""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from typing import Any, Literal

import httpx

from adpilot.config import Settings

from ._http import RETRY_DELAYS_S, Call, Sleep, network_error, redact, with_retries
from .base import AdObject, ErrorKind, Platform, PlatformError, Status

TOKEN_EARLY_REFRESH_S = 60.0
MICROS_PER_MINOR_UNIT = 10_000  # 1 rupee = 100 paise = 1,000,000 micros

_AD_GROUP_QUERY = ("SELECT campaign.id, campaign.status, ad_group.id, ad_group.name, ad_group.status "
                   "FROM ad_group WHERE ad_group.status != 'REMOVED'")
_NUMERIC_ID = re.compile(r"\d{1,20}")
_GOOGLE_STATUS = {"ACTIVE": "ENABLED", "PAUSED": "PAUSED"}


def classify(http_status: int, category: str | None, value: str | None) -> tuple[ErrorKind, bool]:
    """(kind, transient) from the HTTP status and the first GoogleAdsError's errorCode {category: value}."""
    if category == "authenticationError" or http_status == 401:
        return "auth", False
    if category == "authorizationError" or http_status == 403:
        return "permission", False
    if category == "quotaError" or http_status == 429:
        return "rate_limit", True
    if category == "internalError" or http_status >= 500:
        return "server", True
    if (category == "mutateError" and value == "RESOURCE_NOT_FOUND") or http_status == 404:
        return "not_found", False
    if http_status == 400 or category:
        return "invalid", False
    return "unknown", False


def _to_adobject(row: dict[str, Any]) -> AdObject:
    group, campaign = row.get("adGroup") or {}, row.get("campaign") or {}
    raw = str(group.get("status", ""))
    status: Status = {"ENABLED": "ACTIVE", "PAUSED": "PAUSED"}.get(raw, "OTHER")  # type: ignore[assignment]
    campaign_status = str(campaign.get("status", "ENABLED"))
    return AdObject(
        platform="google_ads", id=str(group["id"]), name=str(group.get("name", "")), status=status,
        campaign_id=str(campaign.get("id", "")), daily_budget_minor=None, raw_status=raw,
        # Mirrors Meta's CAMPAIGN_PAUSED: an enabled ad group does not serve when its campaign is not enabled.
        effective_status=raw if campaign_status == "ENABLED" else f"CAMPAIGN_{campaign_status}")


def _id_of(resource_name: str) -> str:
    return resource_name.rsplit("/", 1)[-1]


class GoogleAdsClient:
    """AdPlatform for Google Ads ad groups. `transport`, `sleep` and `clock` are injectable for tests."""

    platform: Platform = "google_ads"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Sleep = asyncio.sleep, clock: Callable[[], float] = time.monotonic,
                 retry_delays: tuple[float, ...] = RETRY_DELAYS_S, max_pages: int = 50):
        self._base = settings.google_ads_base.rstrip("/")
        self.customer_id = settings.google_ads_customer_id
        self._login_customer_id = settings.google_ads_login_customer_id
        self._developer_token = settings.google_ads_developer_token
        self._token_url = settings.google_oauth_token_url
        self._oauth_form = {"grant_type": "refresh_token", "client_id": settings.google_oauth_client_id,
                            "client_secret": settings.google_oauth_client_secret,
                            "refresh_token": settings.google_oauth_refresh_token}
        self._secrets = (settings.google_oauth_client_secret, settings.google_oauth_refresh_token)
        self._sleep, self._clock, self._delays, self._max_pages = sleep, clock, retry_delays, max_pages
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(settings.http_timeout_s))

    # ---- AdPlatform ----
    async def list_ad_sets(self) -> list[AdObject]:
        return [_to_adobject(row) for row in await self.search(_AD_GROUP_QUERY)]

    async def get_ad_set(self, object_id: str) -> AdObject:
        rows = await self.search(f"{_AD_GROUP_QUERY} AND ad_group.id = {self._numeric_id(object_id)}")
        if not rows:
            raise PlatformError("google_ads", "not_found", f"ad group {object_id} was not found")
        return _to_adobject(rows[0])

    async def set_status(self, object_id: str, status: Literal["ACTIVE", "PAUSED"]) -> None:
        await self._update_status("adGroups", object_id, status)

    async def set_daily_budget(self, object_id: str, daily_budget_minor: int) -> None:
        raise PlatformError("google_ads", "unsupported",
                            "Google Ads budgets belong to campaigns, not ad groups; change the campaign budget instead")

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> GoogleAdsClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    # ---- queries and helpers for the seed script ----
    async def search(self, query: str) -> list[dict[str, Any]]:
        """All rows of a GAQL query via googleAds:search, following nextPageToken (at most max_pages pages)."""
        rows: list[dict[str, Any]] = []
        body: dict[str, Any] = {"query": query}
        for _ in range(self._max_pages):
            page = await self._api("googleAds:search", body, Call.READ)
            rows.extend(page.get("results") or [])
            token = page.get("nextPageToken")
            if not token:
                return rows
            body = {"query": query, "pageToken": token}
        raise PlatformError("google_ads", "unknown", f"more than {self._max_pages} pages of results; stopped")

    async def set_campaign_status(self, campaign_id: str, status: Literal["ACTIVE", "PAUSED"]) -> None:
        await self._update_status("campaigns", campaign_id, status)

    async def create_campaign_budget(self, *, name: str, daily_budget_minor: int) -> str:
        """Create a non-shared daily budget; returns its resource name."""
        results = await self._mutate("campaignBudgets", [{"create": {
            "name": name, "amountMicros": str(int(daily_budget_minor) * MICROS_PER_MINOR_UNIT),
            "deliveryMethod": "STANDARD", "explicitlyShared": False}}], Call.CREATE)
        return str(results[0]["resourceName"])

    async def create_campaign(self, *, name: str, budget_resource_name: str,
                              status: Literal["ACTIVE", "PAUSED"]) -> str:
        """Create a Search campaign with manual CPC on the given budget; returns its id."""
        results = await self._mutate("campaigns", [{"create": {
            "name": name, "status": _GOOGLE_STATUS[status], "advertisingChannelType": "SEARCH",
            "campaignBudget": budget_resource_name, "manualCpc": {},
            "networkSettings": {"targetGoogleSearch": True, "targetSearchNetwork": False,
                                "targetContentNetwork": False, "targetPartnerSearchNetwork": False},
            # Required self-declaration for new campaigns ([UNCONFIRMED] exact enforcement in v26).
            "containsEuPoliticalAdvertising": "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
        }}], Call.CREATE)
        return _id_of(str(results[0]["resourceName"]))

    async def create_ad_group(self, *, campaign_id: str, name: str, status: Literal["ACTIVE", "PAUSED"],
                              cpc_bid_minor: int) -> str:
        """Create a standard Search ad group; returns its id."""
        results = await self._mutate("adGroups", [{"create": {
            "name": name, "status": _GOOGLE_STATUS[status], "type": "SEARCH_STANDARD",
            "campaign": f"customers/{self.customer_id}/campaigns/{self._numeric_id(campaign_id)}",
            "cpcBidMicros": str(int(cpc_bid_minor) * MICROS_PER_MINOR_UNIT)}}], Call.CREATE)
        return _id_of(str(results[0]["resourceName"]))

    # ---- plumbing ----
    def _numeric_id(self, object_id: str) -> str:
        """Ids are spliced into GAQL and resource names, so only plain numeric ids are accepted (no injection)."""
        if not isinstance(object_id, str) or not _NUMERIC_ID.fullmatch(object_id):
            raise PlatformError("google_ads", "invalid", f"{str(object_id)[:40]!r} is not a Google Ads id")
        return object_id

    async def _update_status(self, collection: str, object_id: str, status: str) -> None:
        if status not in _GOOGLE_STATUS:
            raise PlatformError("google_ads", "invalid", f"status must be ACTIVE or PAUSED, not {status!r}")
        resource_name = f"customers/{self.customer_id}/{collection}/{self._numeric_id(object_id)}"
        await self._mutate(collection, [{"update": {"resourceName": resource_name, "status": _GOOGLE_STATUS[status]},
                                         "updateMask": "status"}], Call.IDEMPOTENT_WRITE)

    async def _mutate(self, service: str, operations: list[dict[str, Any]], call: Call) -> list[dict[str, Any]]:
        """One atomic mutate (partialFailure off): either every operation applies or none does."""
        body = {"operations": operations, "partialFailure": False, "validateOnly": False,
                "responseContentType": "RESOURCE_NAME_ONLY"}
        results = (await self._api(f"{service}:mutate", body, call)).get("results") or []
        if len(results) != len(operations) or not all(r.get("resourceName") for r in results):
            raise PlatformError("google_ads", "unknown", f"{service}:mutate returned no result for an operation",
                                outcome_unknown=True)
        return results

    async def _api(self, method: str, body: dict[str, Any], call: Call) -> dict[str, Any]:
        url = f"{self._base}/customers/{self.customer_id}/{method}"

        async def attempt() -> dict[str, Any]:
            token = await self._token()
            response = await self._post(url, body, token, call)
            if response.status_code == 401:  # expired or revoked: refresh once, resend once
                response = await self._post(url, body, await self._token(stale=token), call)
            return self._parse(response)

        return await with_retries(attempt, call=call, sleep=self._sleep, delays=self._delays)

    def _headers(self, token: str) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        if self._login_customer_id:
            headers["login-customer-id"] = self._login_customer_id
        if self._developer_token:
            headers["developer-token"] = self._developer_token
        return headers

    async def _post(self, url: str, body: dict[str, Any], token: str, call: Call) -> httpx.Response:
        try:
            return await self._http.post(url, json=body, headers=self._headers(token))
        except httpx.TransportError as exc:
            raise network_error("google_ads", exc, call=call) from None

    async def _token(self, *, stale: str | None = None) -> str:
        """A valid access token. With `stale`, replace that token unless a concurrent call already did."""
        async with self._token_lock:
            fresh = self._access_token and self._clock() < self._expires_at
            if fresh and self._access_token != stale:
                return self._access_token  # type: ignore[return-value]
            try:
                response = await self._http.post(self._token_url, data=self._oauth_form)
            except httpx.TransportError as exc:
                raise network_error("google_ads", exc, call=Call.READ) from None  # nothing was written yet
            try:
                body = response.json()
            except ValueError:
                body = {}
            if response.status_code != 200 or not isinstance(body, dict) or not body.get("access_token"):
                error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), str) else None
                description = body.get("error_description") if isinstance(body, dict) else None
                text = f"OAuth token refresh failed: {error or f'HTTP {response.status_code}'}"
                if isinstance(description, str) and description:
                    text += f" ({description})"
                server = response.status_code >= 500
                raise PlatformError("google_ads", "server" if server else "auth", redact(text, *self._secrets),
                                    http_status=response.status_code, code=error, transient=server)
            self._access_token = str(body["access_token"])
            self._expires_at = self._clock() + float(body.get("expires_in", 3600)) - TOKEN_EARLY_REFRESH_S
            return self._access_token

    def _parse(self, response: httpx.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError:
            body = None
        status = response.status_code
        if status == 200 and isinstance(body, dict):
            if isinstance(body.get("partialFailureError"), dict):
                raise self._error(200, body["partialFailureError"], response, partial=True)
            return body
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            raise self._error(status, body["error"], response)
        raise PlatformError("google_ads", "server" if status >= 500 else "unknown",
                            f"unexpected HTTP {status} response without a Google error", http_status=status,
                            transient=status >= 500)

    def _error(self, http_status: int, err: dict[str, Any], response: httpx.Response, *,
               partial: bool = False) -> PlatformError:
        """Map a google.rpc.Status (error envelope or partialFailureError) carrying a GoogleAdsFailure."""
        failure = next((d for d in err.get("details") or []
                        if isinstance(d, dict) and str(d.get("@type", "")).endswith(".errors.GoogleAdsFailure")), {})
        errors = [e for e in failure.get("errors") or [] if isinstance(e, dict)]
        error_code = (errors[0].get("errorCode") or {}) if errors else {}
        category, value = next(iter(error_code.items()), (None, None))
        kind, transient = classify(http_status, category, value)
        message = str((errors[0].get("message") if errors else None) or err.get("message") or f"HTTP {http_status}")
        details: dict[str, Any] = {"status": err.get("status"), "partial_failure": partial, "errors": [
            {"error_code": e.get("errorCode"), "message": e.get("message"), "operation_index": _operation_index(e)}
            for e in errors]}
        return PlatformError("google_ads", kind, redact(message, *self._secrets), http_status=http_status,
                             code=f"{category}.{value}" if category else (err.get("status") or http_status),
                             transient=transient, details=details,
                             trace_id=failure.get("requestId") or response.headers.get("request-id"))


def _operation_index(error: dict[str, Any]) -> int | None:
    for element in (error.get("location") or {}).get("fieldPathElements") or []:
        if element.get("fieldName") == "operations" and isinstance(element.get("index"), int):
            return element["index"]
    return None
