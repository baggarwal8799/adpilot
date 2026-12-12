"""Meta Marketing API (Graph API) client for ad sets: the AdPlatform for Meta.

Talks to `settings.meta_graph_base` (https://graph.facebook.com/v27.0, or the local mock) exactly as Meta's own
examples do: the access token goes in the `access_token` query parameter (GET) or form field (POST), structured
values are JSON-encoded form fields, and errors are read from the {"error": {code, error_subcode, ...}} envelope by
CODE, never by HTTP status (Meta documents codes only). The token never appears in an error message or a log line.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from collections.abc import Sequence
from typing import Any, Literal

import httpx

from adpilot.config import Settings

from ._http import RETRY_DELAYS_S, Call, Sleep, network_error, redact, with_retries
from .base import AdObject, ErrorKind, Platform, PlatformError, Status

ADSET_FIELDS = "id,name,status,effective_status,daily_budget,campaign_id"
CAMPAIGN_FIELDS = "id,name,status,effective_status,objective"
ACCOUNT_FIELDS = "id,account_id,name,currency,timezone_name"

# Error codes: https://developers.facebook.com/docs/marketing-api/error-reference/ and the rate-limiting pages.
AUTH_CODES = {102, 104, 190}
PERMISSION_CODES = {10} | set(range(200, 300))  # 200-299 are the permission family (294 = ads_management)
RATE_LIMIT_CODES = {4, 17, 32, 613} | set(range(80000, 80015))  # 80000-80014: business use case limits
SERVER_CODES = {1, 2}
INVALID_PARAMETER_CODE = 100
NONEXISTENT_OBJECT_SUBCODE = 33  # with code 100: the object does not exist or this token cannot see it
# 613/1487632 is the hourly ad set budget-change cap: retrying within seconds cannot succeed.
SLOW_RATE_LIMIT_SUBCODES = {1487632}
# App, user and business-use-case limits are scores over minutes (the development tier blocks for minutes once
# over): a retry within seconds cannot succeed and only adds to the score, so they are never retried.
SLOW_RATE_LIMIT_CODES = {4, 17, 32} | set(range(80000, 80015))

_OBJECT_ID = re.compile(r"\d{1,32}")


def classify(code: int | None, subcode: int | None, http_status: int, is_transient: bool) -> tuple[ErrorKind, bool]:
    """(kind, transient) for a Graph error."""
    if code in AUTH_CODES:
        return "auth", False
    if code in PERMISSION_CODES:
        return "permission", False
    if code == INVALID_PARAMETER_CODE and subcode == NONEXISTENT_OBJECT_SUBCODE:
        return "not_found", False
    if code in RATE_LIMIT_CODES:
        return "rate_limit", code not in SLOW_RATE_LIMIT_CODES and subcode not in SLOW_RATE_LIMIT_SUBCODES
    if code in SERVER_CODES or http_status >= 500:
        return "server", True
    if code == INVALID_PARAMETER_CODE:
        return "invalid", is_transient
    return ("server", True) if is_transient else ("unknown", False)


def _to_adobject(d: dict[str, Any]) -> AdObject:
    """A Graph ad set dict as an AdObject (statuses other than ACTIVE/PAUSED become OTHER)."""
    raw = str(d.get("status", ""))
    status: Status = raw if raw in ("ACTIVE", "PAUSED") else "OTHER"  # type: ignore[assignment]
    budget = str(d.get("daily_budget") or "")
    return AdObject(
        platform="meta", id=str(d["id"]), name=str(d.get("name", "")), status=status,
        campaign_id=str(d.get("campaign_id", "")),
        # "0" or absent = the ad set has no own budget (campaign budget).
        daily_budget_minor=int(budget) if budget.isdigit() and int(budget) > 0 else None,
        raw_status=raw, effective_status=str(d.get("effective_status", "")))


class MetaClient:
    """AdPlatform for Meta ad sets. `transport` and `sleep` are injectable for tests."""

    platform: Platform = "meta"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Sleep = asyncio.sleep, retry_delays: tuple[float, ...] = RETRY_DELAYS_S,
                 page_limit: int = 100, max_pages: int = 50):
        self._base = settings.meta_graph_base.rstrip("/")
        self._token = settings.meta_access_token
        self._app_secret = settings.meta_app_secret
        account = settings.meta_ad_account_id.strip()
        self.ad_account_id = account if account.startswith("act_") else f"act_{account}"
        self._sleep = sleep
        self._delays = retry_delays
        self._page_limit = page_limit
        self._max_pages = max_pages
        self._http = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(settings.http_timeout_s),
                                       headers={"Accept": "application/json"})

    # ---- AdPlatform ----
    async def list_ad_sets(self) -> list[AdObject]:
        return [_to_adobject(d) for d in await self._list_edge("adsets", ADSET_FIELDS)]

    async def get_ad_set(self, object_id: str) -> AdObject:
        body = await self._get(f"{self._base}/{self._object_id(object_id)}", {"fields": ADSET_FIELDS})
        return _to_adobject(body)

    async def set_status(self, object_id: str, status: Literal["ACTIVE", "PAUSED"]) -> None:
        """Set an ad set's (or a campaign's) status."""
        if status not in ("ACTIVE", "PAUSED"):
            raise PlatformError("meta", "invalid", f"status must be ACTIVE or PAUSED, not {status!r}")
        await self._update(object_id, {"status": status})

    async def set_daily_budget(self, object_id: str, daily_budget_minor: int) -> None:
        """Set an ad set's daily budget, in minor units of the ad account's currency (paise for INR)."""
        if isinstance(daily_budget_minor, bool) or not isinstance(daily_budget_minor, int) or daily_budget_minor <= 0:
            raise PlatformError("meta", "invalid", "daily budget must be a positive whole number of minor units")
        await self._update(object_id, {"daily_budget": str(daily_budget_minor)})

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> MetaClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    # ---- helpers for the seed script ----
    async def get_ad_account(self) -> dict[str, Any]:
        """id, account_id, name, currency, timezone_name of the configured ad account."""
        return await self._get(f"{self._base}/{self.ad_account_id}", {"fields": ACCOUNT_FIELDS})

    async def list_campaigns(self) -> list[dict[str, Any]]:
        """Raw campaign dicts (id, name, status, effective_status, objective), as Graph returns them."""
        return await self._list_edge("campaigns", CAMPAIGN_FIELDS)

    async def create_campaign(self, *, name: str, objective: str, status: Literal["ACTIVE", "PAUSED"],
                              special_ad_categories: Sequence[str] = ()) -> str:
        """Create a campaign that uses ad set budgets; returns its id."""
        return await self._create("campaigns", {
            "name": name, "objective": objective, "status": status,
            "special_ad_categories": json.dumps(list(special_ad_categories)),
            # Required since v24 when the campaign has no campaign budget (error 100/4834011 otherwise).
            "is_adset_budget_sharing_enabled": "false",
        })

    async def create_ad_set(self, *, campaign_id: str, name: str, daily_budget_minor: int, targeting: dict[str, Any],
                            billing_event: str, optimization_goal: str, bid_strategy: str,
                            status: Literal["ACTIVE", "PAUSED"], promoted_object: dict[str, Any] | None = None) -> str:
        """Create an ad set with its own daily budget (minor units); returns its id."""
        fields: dict[str, str] = {
            "campaign_id": self._object_id(campaign_id), "name": name, "daily_budget": str(int(daily_budget_minor)),
            "targeting": json.dumps(targeting), "billing_event": billing_event,
            "optimization_goal": optimization_goal, "bid_strategy": bid_strategy, "status": status,
        }
        if promoted_object:
            fields["promoted_object"] = json.dumps(promoted_object)
        return await self._create("adsets", fields)

    # ---- plumbing ----
    def _object_id(self, object_id: str) -> str:
        """Ids go into the URL path, so only plain numeric ids are accepted (no path tricks)."""
        if not isinstance(object_id, str) or not _OBJECT_ID.fullmatch(object_id):
            raise PlatformError("meta", "invalid", f"{str(object_id)[:40]!r} is not a Meta object id")
        return object_id

    async def _get(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        return await self._call("GET", url, Call.READ, params={**params, **self._auth()})

    async def _update(self, object_id: str, fields: dict[str, str]) -> None:
        body = await self._call("POST", f"{self._base}/{self._object_id(object_id)}", Call.IDEMPOTENT_WRITE,
                                data={**fields, **self._auth()})
        if body.get("success") is not True:
            raise PlatformError("meta", "unknown", "the update was not confirmed (no success: true)",
                                outcome_unknown=True)

    async def _create(self, edge: str, fields: dict[str, str]) -> str:
        body = await self._call("POST", f"{self._base}/{self.ad_account_id}/{edge}", Call.CREATE,
                                data={**fields, **self._auth()})
        if not str(body.get("id", "")).isdigit():
            raise PlatformError("meta", "unknown", f"creating {edge} returned no id", outcome_unknown=True)
        return str(body["id"])

    async def _list_edge(self, edge: str, fields: str) -> list[dict[str, Any]]:
        """All pages of an ad account edge, following paging.next (at most max_pages pages)."""
        url = f"{self._base}/{self.ad_account_id}/{edge}"
        params: dict[str, str] | None = {"fields": fields, "limit": str(self._page_limit),
                                         **self._auth()}
        items: list[dict[str, Any]] = []
        for _ in range(self._max_pages):
            body = await self._call("GET", url, Call.READ, params=params)
            items.extend(d for d in body.get("data", []) if isinstance(d, dict))
            next_url = (body.get("paging") or {}).get("next")
            if not next_url:
                return items
            url, params = self._next_page(str(next_url))
        raise PlatformError("meta", "unknown", f"more than {self._max_pages} pages of {edge}; stopped listing")

    def _next_page(self, next_url: str) -> tuple[str, dict[str, str] | None]:
        """Follow Graph's `next` URL as given, but only to the configured host: it may carry the token."""
        target, base = httpx.URL(next_url), httpx.URL(self._base)
        if (target.scheme, target.host, target.port) != (base.scheme, base.host, base.port):
            raise PlatformError("meta", "unknown", "paging.next points to another host; refusing to follow it")
        missing = {k: v for k, v in self._auth().items() if k not in target.params}
        return next_url, (missing or None)

    def _auth(self) -> dict[str, str]:
        """access_token, plus appsecret_proof when META_APP_SECRET is set (apps with "Require App Secret" on)."""
        auth = {"access_token": self._token}
        if self._app_secret:
            auth["appsecret_proof"] = hmac.new(self._app_secret.encode(), self._token.encode(), hashlib.sha256).hexdigest()
        return auth

    async def _call(self, method: str, url: str, call: Call, *, params: dict[str, str] | None = None,
                    data: dict[str, str] | None = None) -> dict[str, Any]:
        """One Graph request with the retry policy for its kind of call; returns the parsed JSON body."""
        async def attempt() -> dict[str, Any]:
            try:
                response = await self._http.request(method, url, params=params, data=data)
            except httpx.TransportError as exc:
                # `from None`: the httpx exception holds the request URL, which may contain the token.
                raise network_error("meta", exc, call=call) from None
            return self._parse(response)

        return await with_retries(attempt, call=call, sleep=self._sleep, delays=self._delays)

    def _parse(self, response: httpx.Response) -> dict[str, Any]:
        """The JSON body of a successful response; a Graph error envelope or a non-JSON reply raises PlatformError."""
        try:
            body = response.json()
        except ValueError:
            body = None
        status = response.status_code
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            raise self._error(status, body["error"])
        if status >= 400 or not isinstance(body, dict):
            raise PlatformError("meta", "server" if status >= 500 else "unknown",
                                f"unexpected HTTP {status} response without a Graph error", http_status=status,
                                transient=status >= 500)
        return body

    def _error(self, http_status: int, err: dict[str, Any]) -> PlatformError:
        """A PlatformError from Graph's {"error": {...}} envelope, classified by code (the token is redacted)."""
        code = err.get("code") if isinstance(err.get("code"), int) else None
        subcode = err.get("error_subcode") if isinstance(err.get("error_subcode"), int) else None
        kind, transient = classify(code, subcode, http_status, err.get("is_transient") is True)
        # error_user_msg is Meta's human-readable explanation when there is one.
        message = str(err.get("error_user_msg") or err.get("message") or f"HTTP {http_status}")
        details = {k: err[k] for k in ("type", "error_user_title", "is_transient") if k in err}
        return PlatformError("meta", kind, redact(message, self._token), http_status=http_status, code=code,
                             subcode=subcode, transient=transient, trace_id=err.get("fbtrace_id"), details=details)
