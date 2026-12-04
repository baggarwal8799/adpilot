"""Local stand-in for the Google Ads API v26 (REST) and Google's OAuth token endpoint, shaped after
docs/api-shapes.md part B.

Point GOOGLE_ADS_BASE at http://127.0.0.1:8782/v26 and GOOGLE_OAUTH_TOKEN_URL at http://127.0.0.1:8782/token to use
it; point them at https://googleads.googleapis.com/v26 and https://oauth2.googleapis.com/token for the real test
account. Nothing in the client changes. What is copied from the real API:

- POST /token (grant_type=refresh_token, form-encoded) -> {access_token, expires_in: 3599, scope, token_type};
- POST /v26/customers/{cid}/googleAds:search (pageToken paging) and googleAds:searchStream (JSON array of batches)
  for a small GAQL subset: SELECT ... FROM campaign | campaign_budget | ad_group | customer
  [WHERE f = v | f != v | f IN (...) [AND ...]] [ORDER BY f [ASC|DESC]] [LIMIT n];
- POST /v26/customers/{cid}/{campaignBudgets|campaigns|adGroups}:mutate with create / update + updateMask,
  partialFailure, validateOnly and responseContentType;
- camelCase JSON, int64 ids and micros as strings, enums as names, `resourceName` on every resource in a row;
- `Authorization: Bearer` required; `developer-token` accepted and ignored (sunset 9 Sep 2026);
  `login-customer-id`, when sent, must be the configured manager (or the customer itself);
- errors: {"error": {code: <HTTP>, message, status, details: [GoogleAdsFailure {errors[].errorCode, requestId}]}}.

Admin (never called by the client): /__mock__/reset, /__mock__/state, /__mock__/faults (mock/common.py).
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from mock.common import (
    FaultBook,
    FaultMiddleware,
    FaultRule,
    JsonStore,
    admin_router,
    custom_response,
    env_float,
    env_str,
)

API_VERSION = "v26"
ROOT = Path(__file__).resolve().parent.parent
FAILURE_TYPE = f"type.googleapis.com/google.ads.googleads.{API_VERSION}.errors.GoogleAdsFailure"
ADWORDS_SCOPE = "https://www.googleapis.com/auth/adwords"
TOKEN_TTL_S = 3599
PARTIAL_FAILURE = "partial_failure"  # in-route preset: fail the op at `op_index` of a mutate


@dataclass(frozen=True)
class GoogleAdsMockConfig:
    customer_id: str = field(default_factory=lambda: env_str("MOCK_GADS_CUSTOMER_ID", "1234567890").replace("-", ""))
    manager_id: str = field(default_factory=lambda: env_str("MOCK_GADS_MANAGER_ID", "9999999999").replace("-", ""))
    client_id: str = field(default_factory=lambda: env_str("MOCK_GADS_CLIENT_ID", "mock-client-id"))
    client_secret: str = field(default_factory=lambda: env_str("MOCK_GADS_CLIENT_SECRET", "mock-client-secret"))
    refresh_token: str = field(default_factory=lambda: env_str("MOCK_GADS_REFRESH_TOKEN", "mock-refresh-token"))
    currency: str = "INR"
    state_path: Path | None = field(
        default_factory=lambda: Path(env_str("MOCK_GADS_STATE", str(ROOT / "var" / "mock_gads_state.json"))))
    fault_sleep_s: float = field(default_factory=lambda: env_float("MOCK_FAULT_SLEEP_S", 30.0))
    page_size: int = field(default_factory=lambda: int(env_float("MOCK_GADS_PAGE_SIZE", 10_000)))  # fixed by API


# ---------------------------------------------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------------------------------------------

STATUS_FOR_HTTP = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
                   429: "RESOURCE_EXHAUSTED", 500: "INTERNAL", 503: "UNAVAILABLE", 504: "DEADLINE_EXCEEDED"}
MESSAGE_FOR_HTTP = {400: "Request contains an invalid argument.", 403: "The caller does not have permission",
                    404: "Requested entity was not found.",
                    429: "Resource has been exhausted (e.g. check quota).", 500: "Internal error encountered.",
                    503: "The service is currently unavailable.", 504: "Deadline exceeded."}


def _request_id() -> str:
    return secrets.token_urlsafe(16)[:22]


@dataclass
class AdsError:
    """One GoogleAdsError: errorCode is {"<category>": "<ENUM>"}; path is [(fieldName, index | None), ...]."""

    error_code: dict[str, str]
    message: str
    path: list[tuple[str, int | None]] = field(default_factory=list)
    details: dict[str, Any] | None = None

    def wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"errorCode": self.error_code, "message": self.message}
        if self.path:
            out["location"] = {"fieldPathElements": [
                {"fieldName": name} if index is None else {"fieldName": name, "index": index}
                for name, index in self.path]}
        if self.details:
            out["details"] = self.details
        return out

    def where(self) -> str:
        return ".".join(name if index is None else f"{name}[{index}]" for name, index in self.path)


class ApiError(Exception):
    """A whole-request failure: the google.rpc.Status JSON with the HTTP code in error.code (AIP-193)."""

    def __init__(self, http_status: int, errors: list[AdsError] | None = None, *, message: str | None = None,
                 details: list[dict[str, Any]] | None = None):
        super().__init__(message or MESSAGE_FOR_HTTP.get(http_status, "Error"))
        self.http_status, self.errors, self.message, self.extra_details = http_status, errors or [], str(self), details

    def response(self) -> JSONResponse:
        request_id = _request_id()
        details = self.extra_details if self.extra_details is not None else [
            {"@type": FAILURE_TYPE, "errors": [e.wire() for e in self.errors], "requestId": request_id}]
        body = {"error": {"code": self.http_status, "message": self.message,
                          "status": STATUS_FOR_HTTP.get(self.http_status, "UNKNOWN"), "details": details}}
        return JSONResponse(body, status_code=self.http_status, headers={"request-id": request_id})


def _unauthenticated() -> ApiError:
    return ApiError(401, message="Request had invalid authentication credentials. Expected OAuth 2 access token, "
                    "login cookie or other valid authentication credential. See "
                    "https://developers.google.com/identity/sign-in/web/devconsole-project.",
                    details=[{"@type": "type.googleapis.com/google.rpc.DebugInfo",
                              "detail": "Authentication error: 2"}])


def _permission_denied() -> ApiError:
    return ApiError(403, [AdsError(
        {"authorizationError": "USER_PERMISSION_DENIED"},
        "User doesn't have permission to access customer. Note: If you're accessing a client customer, the manager's "
        "customer id must be set in the 'login-customer-id' header. See "
        "https://developers.google.com/google-ads/api/docs/concepts/call-structure#cid")])


def _invalid(error_code: dict[str, str], message: str, path: list[tuple[str, int | None]] | None = None) -> ApiError:
    return ApiError(400, [AdsError(error_code, message, path or [])])


FAULT_PRESETS: dict[str, Callable[[], ApiError]] = {
    "unauthenticated": _unauthenticated,
    "permission_denied": _permission_denied,
    "quota": lambda: ApiError(429, [AdsError(
        {"quotaError": "RESOURCE_EXHAUSTED"}, "Too many requests. Retry in 30 seconds.",
        details={"quotaErrorDetails": {"rateScope": "ACCOUNT", "rateName": "Requests per service per method",
                                       "retryDelay": "30s"}})]),
    "internal": lambda: ApiError(500, [AdsError({"internalError": "INTERNAL_ERROR"},
                                                "An internal error has occurred.")]),
    "unavailable": lambda: ApiError(503, [AdsError({"internalError": "TRANSIENT_ERROR"},
                                                   "The operation failed due to a transient error. Retry.")]),
}


def _render_fault(rule: FaultRule) -> JSONResponse | None:
    if rule.response == PARTIAL_FAILURE:
        return None  # applied inside the mutate route
    if isinstance(rule.response, str):
        return FAULT_PRESETS[rule.response]().response()
    return custom_response(rule)


# ---------------------------------------------------------------------------------------------------------------
# GAQL subset
# ---------------------------------------------------------------------------------------------------------------

# resource -> {field: kind}; kind "int64" renders as a string, "bool" as a JSON bool, others as strings/enums.
FIELDS: dict[str, dict[str, str]] = {
    "customer": {"resource_name": "str", "id": "int64", "descriptive_name": "str", "currency_code": "str",
                 "time_zone": "str", "manager": "bool", "test_account": "bool"},
    "campaign_budget": {"resource_name": "str", "id": "int64", "name": "str", "amount_micros": "int64",
                        "delivery_method": "enum", "explicitly_shared": "bool", "status": "enum"},
    "campaign": {"resource_name": "str", "id": "int64", "name": "str", "status": "enum",
                 "advertising_channel_type": "enum", "campaign_budget": "str"},
    "ad_group": {"resource_name": "str", "id": "int64", "name": "str", "status": "enum", "type": "enum",
                 "campaign": "str", "cpc_bid_micros": "int64"},
}
# FROM resource -> resources whose fields may be selected (the resource itself plus attributed resources).
SELECTABLE = {"customer": ["customer"], "campaign_budget": ["campaign_budget", "customer"],
              "campaign": ["campaign", "campaign_budget", "customer"],
              "ad_group": ["ad_group", "campaign", "campaign_budget", "customer"]}

_QUERY_RE = re.compile(
    r"^\s*SELECT\s+(?P<select>.+?)\s+FROM\s+(?P<resource>[a-z_]+)"
    r"(?:\s+WHERE\s+(?P<where>.+?))?(?:\s+ORDER\s+BY\s+(?P<order>[a-z_.]+)(?:\s+(?P<dir>ASC|DESC))?)?"
    r"(?:\s+LIMIT\s+(?P<limit>\d+))?\s*$", re.IGNORECASE | re.DOTALL)
_VALUE = r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[A-Za-z0-9_.\-]+"
_COND_RE = re.compile(
    rf"\s*(?P<field>[a-z_]+\.[a-z_]+)\s*(?P<op>!=|=|NOT\s+IN|IN)\s*(?P<value>\((?:\s*(?:{_VALUE})\s*,?)*\)|{_VALUE})\s*",
    re.IGNORECASE)
_AND_RE = re.compile(r"AND\b", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(_VALUE)


def _camel(snake: str) -> str:
    head, *rest = snake.split("_")
    return head + "".join(part.title() for part in rest)


def _unquote(token: str) -> str:
    return token[1:-1] if token[:1] in {"'", '"'} else token


def _query_error(enum: str, message: str) -> ApiError:
    return _invalid({"queryError": enum}, message)


@dataclass
class Query:
    resource: str
    select: list[tuple[str, str]]                  # (resource, field)
    where: list[tuple[str, str, str, list[str]]]   # (resource, field, op, values)
    order: tuple[str, str, bool] | None            # (resource, field, descending)
    limit: int | None

    def field_mask(self) -> str:
        return ",".join(f"{_camel(r)}.{_camel(f)}" for r, f in self.select)

    def fingerprint(self) -> str:
        return hashlib.sha256(repr(self).encode()).hexdigest()[:16]


def _field_ref(ref: str, resource: str) -> tuple[str, str]:
    owner, _, name = ref.lower().partition(".")
    if owner not in FIELDS or name not in FIELDS[owner]:
        raise _query_error("UNRECOGNIZED_FIELD", f"Unrecognized field in the query: '{ref}'.")
    if owner not in SELECTABLE[resource]:
        raise _query_error("PROHIBITED_RESOURCE_TYPE_IN_SELECT_CLAUSE",
                           f"Cannot select or filter on '{ref}' when querying '{resource}'.")
    return owner, name


def parse_gaql(text: str) -> Query:
    m = _QUERY_RE.match(text or "")
    if not m:
        raise _query_error("UNEXPECTED_INPUT", "Error in query: unexpected input.")
    resource = m["resource"].lower()
    if resource not in SELECTABLE:
        raise _query_error("INVALID_RESOURCE_NAME_IN_FROM_CLAUSE",
                           f"Invalid resource name in FROM clause: '{resource}'.")
    select = [_field_ref(ref.strip(), resource) for ref in m["select"].split(",")]
    where: list[tuple[str, str, str, list[str]]] = []
    if m["where"]:
        text_where, pos = m["where"], 0
        while True:
            cond = _COND_RE.match(text_where, pos)
            if not cond:
                raise _query_error("UNEXPECTED_INPUT", f"Error in query: unexpected input {text_where[pos:]!r}.")
            owner, name = _field_ref(cond["field"], resource)
            raw = cond["value"]
            values = [_unquote(v) for v in _LIST_ITEM_RE.findall(raw[1:-1])] if raw.startswith("(") else [_unquote(raw)]
            where.append((owner, name, " ".join(cond["op"].upper().split()), values))
            pos = cond.end()
            if pos >= len(text_where):
                break
            joiner = _AND_RE.match(text_where, pos)
            if not joiner:
                raise _query_error("UNEXPECTED_INPUT", f"Error in query: unexpected input {text_where[pos:]!r}.")
            pos = joiner.end()
    order = None
    if m["order"]:
        owner, name = _field_ref(m["order"], resource)
        order = (owner, name, (m["dir"] or "ASC").upper() == "DESC")
    return Query(resource, select, where, order, int(m["limit"]) if m["limit"] else None)


# ---------------------------------------------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------------------------------------------

def create_app(config: GoogleAdsMockConfig | None = None) -> FastAPI:
    cfg = config or GoogleAdsMockConfig()
    cid = cfg.customer_id
    customer_rn = f"customers/{cid}"

    def initial_state() -> dict[str, Any]:
        return {"customer": {"resource_name": customer_rn, "id": cid, "descriptive_name": "AdPilot Mock Test Client",
                             "currency_code": cfg.currency, "time_zone": "Asia/Kolkata", "manager": False,
                             "test_account": True},
                "campaign_budgets": {}, "campaigns": {}, "ad_groups": {}}

    store = JsonStore(cfg.state_path, initial_state)
    book = FaultBook(set(FAULT_PRESETS) | {PARTIAL_FAILURE})
    issued_tokens: dict[str, float] = {}  # access token -> expiry (epoch s); not persisted: a restart forces refresh

    app = FastAPI(title="Google Ads API mock", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.faults, app.state.config, app.state.tokens = store, book, cfg, issued_tokens

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return exc.response()

    # ---- OAuth token endpoint (https://oauth2.googleapis.com/token) ----
    @app.post("/token")
    async def token(request: Request) -> JSONResponse:
        form = dict(parse_qsl((await request.body()).decode("utf-8", "replace"), keep_blank_values=True))
        if form.get("grant_type") != "refresh_token":
            return JSONResponse({"error": "unsupported_grant_type",
                                 "error_description": f"Invalid grant_type: {form.get('grant_type', '')}"}, 400)
        if form.get("client_id") != cfg.client_id or form.get("client_secret") != cfg.client_secret:
            return JSONResponse({"error": "invalid_client", "error_description": "Unauthorized"}, 401)
        if form.get("refresh_token") != cfg.refresh_token:
            return JSONResponse({"error": "invalid_grant", "error_description": "Bad Request"}, 400)
        access = "ya29.mock-" + secrets.token_urlsafe(24)
        issued_tokens[access] = time.time() + TOKEN_TTL_S
        return JSONResponse({"access_token": access, "expires_in": TOKEN_TTL_S, "scope": ADWORDS_SCOPE,
                             "token_type": "Bearer"}, headers={"cache-control": "no-cache, no-store, max-age=0"})

    def authorize(request: Request, customer_id: str) -> None:
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or issued_tokens.get(bearer.strip(), 0.0) < time.time():
            raise _unauthenticated()
        login = request.headers.get("login-customer-id", "").strip()
        if customer_id != cid or (login and login not in {cfg.manager_id, cid}):
            raise _permission_denied()

    async def json_body(request: Request) -> dict[str, Any]:
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            raise ApiError(400, [], message="Invalid JSON payload received.", details=[]) from None
        if not isinstance(body, dict):
            raise ApiError(400, [], message="Invalid JSON payload received. Expected an object.", details=[])
        return body

    # ---- search ----
    def rows_for(query: Query) -> list[dict[str, Any]]:
        data = store.data
        budgets, campaigns, groups = data["campaign_budgets"], data["campaigns"], data["ad_groups"]

        def related(base: str, record: dict[str, Any]) -> dict[str, dict[str, Any]]:
            out = {base: record, "customer": data["customer"]}
            if base == "ad_group":
                out["campaign"] = campaigns[record["campaign"].rsplit("/", 1)[1]]
            if "campaign" in out and base != "campaign_budget":
                out["campaign_budget"] = budgets[out["campaign"]["campaign_budget"].rsplit("/", 1)[1]]
            return out

        if query.resource == "customer":
            base_records = [data["customer"]]
        else:
            base_records = list({"campaign_budget": budgets, "campaign": campaigns, "ad_group": groups}[
                query.resource].values())
        joined = [related(query.resource, record) for record in base_records]

        def keep(rec: dict[str, dict[str, Any]]) -> bool:
            for owner, name, op, values in query.where:
                value = rec[owner].get(name, "")
                actual = str(value).lower() if isinstance(value, bool) else str(value)
                hit = actual in values
                if (op in {"=", "IN"} and not hit) or (op in {"!=", "NOT IN"} and hit):
                    return False
            return True

        joined = [rec for rec in joined if keep(rec)]
        if query.order:
            owner, name, desc = query.order
            kind = FIELDS[owner][name]
            joined.sort(key=lambda r: int(r[owner][name]) if kind == "int64" else str(r[owner][name]), reverse=desc)
        else:
            joined.sort(key=lambda r: int(r[query.resource]["id"]))
        if query.limit is not None:
            joined = joined[:query.limit]

        rows = []
        for rec in joined:
            row: dict[str, dict[str, Any]] = {}
            for owner, name in query.select:
                obj = row.setdefault(_camel(owner), {"resourceName": rec[owner]["resource_name"]})
                value = rec[owner].get(name)
                if value is not None:
                    obj[_camel(name)] = value if FIELDS[owner][name] == "bool" else str(value)
            rows.append(row)
        return rows

    def encode_page_token(query: Query, offset: int) -> str:
        return base64.urlsafe_b64encode(f"{query.fingerprint()}:{offset}".encode()).decode()

    def decode_page_token(query: Query, token_text: str) -> int:
        try:
            fingerprint, _, offset = base64.urlsafe_b64decode(token_text.encode()).decode().partition(":")
            if fingerprint == query.fingerprint() and offset.isdigit():
                return int(offset)
        except ValueError:
            pass
        raise _invalid({"requestError": "INVALID_PAGE_TOKEN"}, "Page token is invalid.", [("page_token", None)])

    @app.post(f"/{API_VERSION}/customers/{{customer_id}}/googleAds:search")
    async def search(customer_id: str, request: Request) -> JSONResponse:
        authorize(request, customer_id)
        body = await json_body(request)
        query = parse_gaql(str(body.get("query", "")))
        rows = rows_for(query)
        offset = decode_page_token(query, body["pageToken"]) if body.get("pageToken") else 0
        out: dict[str, Any] = {}
        chunk = rows[offset:offset + cfg.page_size]
        if chunk:
            out["results"] = chunk
        if offset + cfg.page_size < len(rows):
            out["nextPageToken"] = encode_page_token(query, offset + cfg.page_size)
        out["fieldMask"] = query.field_mask()
        return JSONResponse(out, headers={"request-id": _request_id()})

    @app.post(f"/{API_VERSION}/customers/{{customer_id}}/googleAds:searchStream")
    async def search_stream(customer_id: str, request: Request) -> JSONResponse:
        authorize(request, customer_id)
        query = parse_gaql(str((await json_body(request)).get("query", "")))
        rows = rows_for(query)
        request_id = _request_id()
        batches = [{"results": rows[i:i + cfg.page_size], "fieldMask": query.field_mask(), "requestId": request_id}
                   for i in range(0, len(rows), cfg.page_size)]
        # [UNCONFIRMED] an empty result streams one batch without results.
        return JSONResponse(batches or [{"fieldMask": query.field_mask(), "requestId": request_id}],
                            headers={"request-id": request_id})

    # ---- mutate ----
    def new_id(table: dict[str, Any]) -> str:
        while True:
            candidate = str(secrets.choice("123456789")) + "".join(secrets.choice("0123456789") for _ in range(10))
            if candidate not in table:
                return candidate

    def id_from(resource_name: Any, collection: str, path: list[tuple[str, int | None]]) -> str:
        m = re.fullmatch(rf"customers/(\d+)/{collection}/(\d+)", str(resource_name or ""))
        if not m or m[1] != cid:
            raise OpError({"requestError": "RESOURCE_NAME_MALFORMED"}, "The resource name is malformed.", path)
        return m[2]

    def required(obj: dict[str, Any], key: str, path: list[tuple[str, int | None]]) -> Any:
        value = obj.get(key)
        if value in (None, ""):
            raise OpError({"fieldError": "REQUIRED"}, "The required field was not present.",
                          [*path, (_snake(key), None)])
        return value

    def enum(obj: dict[str, Any], key: str, allowed: set[str], path: list[tuple[str, int | None]],
             default: str | None = None) -> str:
        value = obj.get(key, default)
        if value not in allowed:
            raise OpError({"fieldError": "INVALID_VALUE"}, "The field's value is invalid.",
                          [*path, (_snake(key), None)])
        return str(value)

    def micros(obj: dict[str, Any], key: str, path: list[tuple[str, int | None]], *, needed: bool) -> str | None:
        value = obj.get(key)
        if value is None:
            if needed:
                required(obj, key, path)
            return None
        if isinstance(value, bool) or not str(value).isdigit() or int(value) <= 0:
            raise OpError({"rangeError": "TOO_LOW"}, "Too low.", [*path, (_snake(key), None)])
        return str(int(value))

    def create_budget(work: dict[str, Any], body: dict[str, Any], path: list) -> tuple[str, dict[str, Any]]:
        name = required(body, "name", path)
        amount = micros(body, "amountMicros", path, needed=True)
        if any(b["name"] == name and b["status"] != "REMOVED" for b in work["campaign_budgets"].values()):
            raise OpError({"campaignBudgetError": "DUPLICATE_NAME"},
                          "Campaign budget with the same name already exists.", [*path, ("name", None)])
        bid = new_id(work["campaign_budgets"])
        record = {"resource_name": f"{customer_rn}/campaignBudgets/{bid}", "id": bid, "name": name,
                  "amount_micros": amount, "status": "ENABLED",
                  "delivery_method": enum(body, "deliveryMethod", {"STANDARD", "ACCELERATED"}, path, "STANDARD"),
                  "explicitly_shared": bool(body.get("explicitlyShared", True))}
        work["campaign_budgets"][bid] = record
        return record["resource_name"], record

    def create_campaign(work: dict[str, Any], body: dict[str, Any], path: list) -> tuple[str, dict[str, Any]]:
        name = required(body, "name", path)
        channel = enum(body, "advertisingChannelType", {"SEARCH", "DISPLAY", "SHOPPING", "VIDEO", "PERFORMANCE_MAX",
                                                         "DEMAND_GEN"}, path)
        status = enum(body, "status", {"ENABLED", "PAUSED"}, path)
        budget_path = [*path, ("campaign_budget", None)]
        budget_id = id_from(required(body, "campaignBudget", path), "campaignBudgets", budget_path)
        if budget_id not in work["campaign_budgets"]:
            raise OpError({"mutateError": "RESOURCE_NOT_FOUND"}, "Resource was not found.",
                          [*path, ("campaign_budget", None)])
        if not any(k in body for k in ("manualCpc", "maximizeClicks", "targetSpend", "maximizeConversions",
                                       "maximizeConversionValue", "targetCpa", "targetRoas")):
            raise OpError({"biddingError": "BIDDING_STRATEGY_TYPE_REQUIRED"}, "A bidding strategy is required.", path)
        if any(c["name"] == name and c["status"] != "REMOVED" for c in work["campaigns"].values()):
            raise OpError({"campaignError": "DUPLICATE_CAMPAIGN_NAME"},
                          "A campaign already exists with this name.", [*path, ("name", None)])
        new = new_id(work["campaigns"])
        record = {"resource_name": f"{customer_rn}/campaigns/{new}", "id": new, "name": name, "status": status,
                  "advertising_channel_type": channel, "campaign_budget": f"{customer_rn}/campaignBudgets/{budget_id}"}
        work["campaigns"][new] = record
        return record["resource_name"], record

    def create_ad_group(work: dict[str, Any], body: dict[str, Any], path: list) -> tuple[str, dict[str, Any]]:
        name = required(body, "name", path)
        campaign_id = id_from(required(body, "campaign", path), "campaigns", [*path, ("campaign", None)])
        if campaign_id not in work["campaigns"]:
            raise OpError({"mutateError": "RESOURCE_NOT_FOUND"}, "Resource was not found.", [*path, ("campaign", None)])
        status = enum(body, "status", {"ENABLED", "PAUSED"}, path, "ENABLED")
        campaign_rn = f"{customer_rn}/campaigns/{campaign_id}"
        if any(g["name"] == name and g["campaign"] == campaign_rn and g["status"] != "REMOVED"
               for g in work["ad_groups"].values()):
            raise OpError({"adGroupError": "DUPLICATE_ADGROUP_NAME"},
                          "AdGroup with the same name already exists for the campaign.", [*path, ("name", None)])
        new = new_id(work["ad_groups"])
        record = {"resource_name": f"{customer_rn}/adGroups/{new}", "id": new, "name": name, "status": status,
                  "type": enum(body, "type", {"SEARCH_STANDARD", "DISPLAY_STANDARD"}, path, "SEARCH_STANDARD"),
                  "campaign": campaign_rn, "cpc_bid_micros": micros(body, "cpcBidMicros", path, needed=False)}
        work["ad_groups"][new] = record
        return record["resource_name"], record

    def update(collection: str, table_key: str, updatable: dict[str, Callable[[dict, list], Any]]):
        def apply(work: dict[str, Any], body: dict[str, Any], mask: Any, path: list) -> tuple[str, dict[str, Any]]:
            rid = id_from(required(body, "resourceName", path), collection, [*path, ("resource_name", None)])
            record = work[table_key].get(rid)
            if record is None or record["status"] == "REMOVED":
                raise OpError({"mutateError": "RESOURCE_NOT_FOUND"}, "Resource was not found.",
                              [*path, ("resource_name", None)])
            if not mask:
                raise OpError({"fieldMaskError": "FIELD_MASK_MISSING"},
                              "The field mask must be set for update operations.", [*path[:1], ("update_mask", None)])
            changes = {}
            for camel in str(mask).split(","):
                camel = camel.strip()
                if camel not in updatable:
                    raise OpError({"fieldMaskError": "FIELD_NOT_FOUND"},
                                  "The field mask contained an invalid field.", [*path[:1], ("update_mask", None)])
                changes[_snake(camel)] = updatable[camel](body, path)
            record.update(changes)
            return record["resource_name"], record
        return apply

    status_update = {"status": lambda body, path: enum(body, "status", {"ENABLED", "PAUSED"}, path)}
    name_update = {"name": lambda body, path: required(body, "name", path)}
    services: dict[str, tuple[str, Callable, Callable]] = {
        # URL service -> (result key for MUTABLE_RESOURCE, create, update)
        "campaignBudgets": ("campaignBudget", create_budget, update("campaignBudgets", "campaign_budgets", {
            **name_update, "amountMicros": lambda body, path: micros(body, "amountMicros", path, needed=True)})),
        "campaigns": ("campaign", create_campaign, update("campaigns", "campaigns", {**status_update, **name_update})),
        "adGroups": ("adGroup", create_ad_group, update("adGroups", "ad_groups", {
            **status_update, **name_update,
            "cpcBidMicros": lambda body, path: micros(body, "cpcBidMicros", path, needed=True)})),
    }

    def mutable_view(owner: str, record: dict[str, Any]) -> dict[str, Any]:
        return {_camel(k): (v if FIELDS[owner][k] == "bool" else str(v))
                for k, v in record.items() if v is not None and k in FIELDS[owner]}

    async def mutate(service: str, customer_id: str, request: Request) -> JSONResponse:
        authorize(request, customer_id)
        body = await json_body(request)
        result_key, create, apply_update = services[service]
        operations = body.get("operations")
        if not isinstance(operations, list) or not operations:
            raise _invalid({"requestError": "OPERATIONS_REQUIRED"}, "At least one operation is required.",
                           [("operations", None)])
        partial = bool(body.get("partialFailure", False))
        validate_only = bool(body.get("validateOnly", False))
        content = body.get("responseContentType", "RESOURCE_NAME_ONLY")
        fault: FaultRule | None = getattr(request.state, "fault", None)
        fail_index = (fault.op_index or 0) if fault is not None else None

        work = copy.deepcopy(store.data)  # every op runs on a copy; the copy is committed only if allowed
        results: list[dict[str, Any]] = []
        errors: list[AdsError] = []
        for i, op in enumerate(operations):
            try:
                if not isinstance(op, dict):
                    raise OpError({"requestError": "UNKNOWN"}, "Invalid operation.", [("operations", i)])
                if i == fail_index:
                    raise OpError({"mutateError": "RESOURCE_NOT_FOUND"}, "Resource was not found.",
                                  [("operations", i), ("update" if "update" in op else "create", None)])
                op_kind = "create" if "create" in op else "update" if "update" in op else None
                if op_kind is not None and not isinstance(op[op_kind], dict):
                    raise OpError({"requestError": "UNKNOWN"}, f"'{op_kind}' must be an object.",
                                  [("operations", i), (op_kind, None)])
                if op_kind == "create":
                    name, record = create(work, op["create"], [("operations", i), ("create", None)])
                elif op_kind == "update":
                    name, record = apply_update(work, op["update"], op.get("updateMask"),
                                                [("operations", i), ("update", None)])
                else:
                    raise OpError({"mutateError": "OPERATION_DOES_NOT_SUPPORT_REMOVE"} if "remove" in op else
                                  {"requestError": "UNKNOWN"}, "This mock supports create and update only.",
                                  [("operations", i)])
            except OpError as e:
                errors.append(e.error)
                results.append({})
                continue
            result = {"resourceName": name}
            if content == "MUTABLE_RESOURCE":
                result[result_key] = mutable_view(_snake(result_key), record)
            results.append(result)

        if errors and not partial:
            raise ApiError(400, errors)  # atomic: nothing was applied
        if validate_only:
            return JSONResponse({}, headers={"request-id": _request_id()})  # "Only errors are returned."
        store.replace(work)
        out: dict[str, Any] = {"results": results}
        if errors:
            request_id = _request_id()
            out["partialFailureError"] = {
                "code": 3,  # google.rpc.Code INVALID_ARGUMENT; the inner Status uses gRPC codes
                "message": ", ".join(f"{e.message}, at {e.where()}" for e in errors),
                "details": [{"@type": FAILURE_TYPE, "errors": [e.wire() for e in errors], "requestId": request_id}]}
        return JSONResponse(out, headers={"request-id": _request_id()})

    def mutate_route(service: str) -> Callable[[str, Request], Awaitable[JSONResponse]]:
        async def route(customer_id: str, request: Request) -> JSONResponse:
            return await mutate(service, customer_id, request)
        return route

    for service in services:
        app.add_api_route(f"/{API_VERSION}/customers/{{customer_id}}/{service}:mutate", mutate_route(service),
                          methods=["POST"])

    app.include_router(admin_router(book, store, on_reset=issued_tokens.clear))
    app.add_middleware(FaultMiddleware, book=book, render=_render_fault, default_sleep_s=cfg.fault_sleep_s)
    return app


class OpError(Exception):
    """A failure of one mutate operation (becomes part of a GoogleAdsFailure)."""

    def __init__(self, error_code: dict[str, str], message: str, path: list[tuple[str, int | None]]):
        super().__init__(message)
        self.error = AdsError(error_code, message, path)


def _snake(camel: str) -> str:
    return re.sub(r"(?<!^)([A-Z])", r"_\1", camel).lower()


app = create_app()
