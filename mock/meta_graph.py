"""Local stand-in for the Meta Marketing API (Graph API v27.0), shaped after docs/api-shapes.md part A.

Point META_GRAPH_BASE at http://127.0.0.1:8781/v27.0 to use it; point it at https://graph.facebook.com/v27.0 to use
the real sandbox. Nothing in the client changes. What is copied from the real API:

- paths and methods: GET/POST /act_{id}/campaigns, GET/POST /act_{id}/adsets, GET /act_{id}/insights,
  GET /act_{id}, GET/POST /{object_id};
- auth: `access_token` as a query or form field (an `Authorization: Bearer|OAuth` header is also accepted);
- encodings: form-encoded or multipart POSTs with JSON-encoded values (`targeting`, `special_ad_categories`),
  and JSON bodies;
- responses: only the requested `fields` (default `id`), numeric ids and budgets as STRINGS, minor units, Graph
  cursor pagination with a `next` URL that carries the token like the real one;
- errors: the {"error": {message, type, code, error_subcode, fbtrace_id, ...}} envelope, HTTP 400 for API errors;
- the x-app-usage, x-ad-account-usage and x-business-use-case-usage headers on every response.

Run: `uv run python -m scripts.run_mocks`. Admin (never called by the client): /__mock__/reset, /__mock__/state,
/__mock__/faults; see mock/common.py for the rule format and FAULT_PRESETS below for the preset names.
"""
from __future__ import annotations

import base64
import hmac
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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

API_VERSION = "v27.0"
ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")

OBJECTIVES = {"OUTCOME_APP_PROMOTION", "OUTCOME_AWARENESS", "OUTCOME_ENGAGEMENT", "OUTCOME_LEADS", "OUTCOME_SALES",
              "OUTCOME_TRAFFIC"}
SPECIAL_AD_CATEGORIES = {"NONE", "EMPLOYMENT", "HOUSING", "CREDIT", "ISSUES_ELECTIONS_POLITICS",
                         "ONLINE_GAMBLING_AND_GAMING", "FINANCIAL_PRODUCTS_SERVICES"}
CREATE_STATUSES = ("ACTIVE", "PAUSED")
UPDATE_STATUSES = ("ACTIVE", "PAUSED", "DELETED", "ARCHIVED")
HIDDEN_IN_LISTS = {"DELETED", "ARCHIVED"}  # [UNCONFIRMED] edges hide these unless filtered for
BILLING_EVENTS = {"APP_INSTALLS", "CLICKS", "IMPRESSIONS", "LINK_CLICKS", "LISTING_INTERACTION", "NONE",
                  "OFFER_CLAIMS", "PAGE_LIKES", "POST_ENGAGEMENT", "PURCHASE", "THRUPLAY"}
OPTIMIZATION_GOALS = {"AD_RECALL_LIFT", "APP_INSTALLS", "CONVERSATIONS", "ENGAGED_USERS", "EVENT_RESPONSES",
                      "IMPRESSIONS", "LANDING_PAGE_VIEWS", "LEAD_GENERATION", "LINK_CLICKS", "NONE",
                      "OFFSITE_CONVERSIONS", "PAGE_LIKES", "POST_ENGAGEMENT", "QUALITY_CALL", "QUALITY_LEAD",
                      "REACH", "THRUPLAY", "VALUE", "VISIT_INSTAGRAM_PROFILE"}
BID_STRATEGIES = {"LOWEST_COST_WITHOUT_CAP", "LOWEST_COST_WITH_BID_CAP", "COST_CAP", "LOWEST_COST_WITH_MIN_ROAS"}
NEEDS_BID_AMOUNT = {"LOWEST_COST_WITH_BID_CAP", "COST_CAP"}

ACCOUNT_FIELDS = {"id", "account_id", "name", "currency", "timezone_name", "account_status"}
CAMPAIGN_FIELDS = {"id", "account_id", "name", "objective", "status", "configured_status", "effective_status",
                   "special_ad_categories", "is_adset_budget_sharing_enabled", "daily_budget", "lifetime_budget",
                   "bid_strategy", "buying_type", "created_time", "updated_time", "start_time"}
ADSET_FIELDS = {"id", "account_id", "campaign_id", "name", "status", "configured_status", "effective_status",
                "daily_budget", "lifetime_budget", "billing_event", "optimization_goal", "bid_strategy",
                "bid_amount", "targeting", "promoted_object", "created_time", "updated_time", "start_time"}


@dataclass(frozen=True)
class MetaMockConfig:
    token: str = field(default_factory=lambda: env_str("MOCK_META_TOKEN", "mock-meta-token"))
    ad_account_id: str = field(default_factory=lambda: env_str("MOCK_META_AD_ACCOUNT_ID", "act_1000000000000001"))
    currency: str = "INR"
    state_path: Path | None = field(
        default_factory=lambda: Path(env_str("MOCK_META_STATE", str(ROOT / "var" / "mock_meta_state.json"))))
    # How long `timeout` / `apply_then_timeout` hang. Longer than the client's 15 s timeout on purpose.
    fault_sleep_s: float = field(default_factory=lambda: env_float("MOCK_FAULT_SLEEP_S", 30.0))
    default_page_limit: int = 25  # Graph's default page size


# ---------------------------------------------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------------------------------------------

class GraphError(Exception):
    """A Graph API error. HTTP 400 unless said otherwise ([UNCONFIRMED]: Meta documents codes, not HTTP statuses)."""

    def __init__(self, message: str, *, code: int, subcode: int | None = None, type_: str = "OAuthException",
                 http_status: int = 400, is_transient: bool | None = None, user_title: str | None = None,
                 user_msg: str | None = None):
        super().__init__(message)
        self.message, self.code, self.subcode, self.type = message, code, subcode, type_
        self.http_status, self.is_transient = http_status, is_transient
        self.user_title, self.user_msg = user_title, user_msg

    def response(self) -> JSONResponse:
        err: dict[str, Any] = {"message": self.message, "type": self.type, "code": self.code}
        if self.subcode is not None:
            err["error_subcode"] = self.subcode
        if self.is_transient is not None:
            err["is_transient"] = self.is_transient
        if self.user_title:
            err["error_user_title"] = self.user_title
        if self.user_msg:
            err["error_user_msg"] = self.user_msg
        err["fbtrace_id"] = _fbtrace_id()
        return JSONResponse({"error": err}, status_code=self.http_status)


def _fbtrace_id() -> str:
    return secrets.token_urlsafe(16)[:22]


def _missing_object(object_id: str, method: str) -> GraphError:
    return GraphError(
        f"Unsupported {method.lower()} request. Object with ID '{object_id}' does not exist, cannot be loaded due to "
        "missing permissions, or does not support this operation. Please read the Graph API documentation at "
        "https://developers.facebook.com/docs/graph-api",
        code=100, subcode=33, type_="GraphMethodException")


def _param_error(message: str, *, subcode: int | None = None, user_title: str | None = None,
                 user_msg: str | None = None) -> GraphError:
    return GraphError(message, code=100, subcode=subcode, user_title=user_title, user_msg=user_msg)


_RATE_MSG = "(#613) Calls to this api have exceeded the rate limit."
FAULT_PRESETS: dict[str, Callable[[], GraphError]] = {
    "token_expired": lambda: GraphError(
        "Error validating access token: Session has expired on Thursday, 04-Dec-26 01:00:00 PST. "
        "The current time is Thursday, 04-Dec-26 02:00:00 PST.", code=190, subcode=463),
    "invalid_token": lambda: GraphError(
        "Error validating access token: The session has been invalidated because the user changed their password "
        "or Facebook has changed the session for security reasons.", code=190, subcode=467),
    "permission": lambda: GraphError("(#200) Permissions error", code=200),
    "no_ads_management": lambda: GraphError(
        "(#294) Managing advertisements requires the extended permission ads_management and an application that is "
        "allowlisted to access the Marketing API", code=294),
    "app_permission": lambda: GraphError("(#10) Application does not have permission for this action", code=10),
    "not_found": lambda: _missing_object("0", "post"),
    "rate_limit_user": lambda: GraphError("(#17) User request limit reached", code=17, is_transient=True),
    "rate_limit_custom": lambda: GraphError(
        _RATE_MSG, code=613, subcode=1487742, is_transient=True, user_title="Too Many Calls",
        user_msg="There have been too many calls from this ad-account. Please wait a bit and try again."),
    "ads_mgmt_buc": lambda: GraphError(
        "(#80004) There have been too many calls to this ad-account. Wait a bit and try again. For more info, "
        "please refer to https://developers.facebook.com/docs/graph-api/overview/rate-limiting#ads-management.",
        code=80004, subcode=2446079, is_transient=True),
    "server_500": lambda: GraphError(
        "An unexpected error has occurred. Please retry your request later.", code=2, http_status=500,
        is_transient=True),
    "budget_change_limit": lambda: GraphError(
        _RATE_MSG, code=613, subcode=1487632, is_transient=False, user_title="Too Many Changes to Budget",
        user_msg="You can only change your ad set budget 4 times per hour. Please try again later."),
}


def _render_fault(rule: FaultRule) -> JSONResponse | None:
    if isinstance(rule.response, str):
        return FAULT_PRESETS[rule.response]().response()
    return custom_response(rule)


# ---------------------------------------------------------------------------------------------------------------
# Request parsing
# ---------------------------------------------------------------------------------------------------------------

async def _read_params(request: Request) -> dict[str, Any]:
    """Query string plus the POST body (form-urlencoded, multipart, or JSON), like Graph accepts."""
    params: dict[str, Any] = dict(request.query_params)
    if request.method != "POST":
        return params
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype == "multipart/form-data":
        form = await request.form()
        params.update({k: v for k, v in form.items() if not isinstance(v, UploadFile)})
        return params
    body = await request.body()
    if not body:
        return params
    if ctype == "application/json":
        try:
            parsed = json.loads(body)
        except ValueError:
            raise _param_error("(#100) Invalid JSON in request body") from None
        if not isinstance(parsed, dict):
            raise _param_error("(#100) Request body must be a JSON object")
        params.update(parsed)
    else:
        params.update(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
    return params


def _token_from(request: Request, params: dict[str, Any]) -> tuple[str | None, bool]:
    """(token, came_as_param). Removes access_token from params so it is never treated as an object field."""
    token = params.pop("access_token", None)
    if token:
        return str(token), True
    scheme, _, cred = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() in {"bearer", "oauth"} and cred.strip():
        return cred.strip(), False
    return None, False


def _json_value(params: dict[str, Any], name: str) -> Any:
    """Graph form posts carry structured values as JSON strings; JSON bodies carry them as-is."""
    value = params.get(name)
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            raise _param_error(f"(#100) param {name} must be valid JSON") from None
    return value


def _budget(params: dict[str, Any], name: str) -> int | None:
    """A budget in minor units: a positive integer, sent as a string (form) or a number (JSON)."""
    value = params.get(name)
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not (isinstance(value, int) or (isinstance(value, str) and value.isdigit())):
        raise _param_error(f"(#100) param {name} must be a positive integer (minor units of the account currency)")
    n = int(value)
    if n <= 0:
        raise _param_error(f"(#100) param {name} must be greater than 0")
    return n


def _bool(params: dict[str, Any], name: str) -> bool | None:
    value = params.get(name)
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true"}:
        return True
    if text in {"0", "false"}:
        return False
    raise _param_error(f"(#100) param {name} must be a boolean")


def _enum(params: dict[str, Any], name: str, allowed: set[str] | tuple[str, ...], *, default: str | None = None,
          required: bool = False) -> str | None:
    value = params.get(name)
    if value is None or value == "":
        if required:
            raise _param_error(f"(#100) The parameter {name} is required")
        return default
    if value not in allowed:
        raise _param_error(f"(#100) param {name} must be one of {{{', '.join(sorted(allowed))}}}")
    return str(value)


def _required_str(params: dict[str, Any], name: str) -> str:
    value = params.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _param_error(f"(#100) The parameter {name} is required")
    return value


def _requested_fields(params: dict[str, Any], allowed: set[str], node_type: str) -> list[str]:
    names = [f.strip() for f in str(params.get("fields") or "id").split(",") if f.strip()]
    for name in names:
        if name not in allowed:
            raise _param_error(f"(#100) Tried accessing nonexisting field ({name}) on node type ({node_type})")
    return names


def _cursor(object_id: str) -> str:
    return base64.urlsafe_b64encode(object_id.encode()).decode().rstrip("=")


def _uncursor(cursor: str) -> str:
    try:
        return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except ValueError:
        raise _param_error("(#100) Invalid cursor") from None


def _now() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%dT%H:%M:%S%z")  # Graph style: 2026-12-04T13:00:00+0530


# ---------------------------------------------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------------------------------------------

class _UsageHeaders:
    """Adds Meta's rate-limit usage headers to every response (values are percentages of the hourly quota)."""

    HOURLY_ADS_MANAGEMENT_QUOTA = 300  # development (limited) access tier

    def __init__(self, app: ASGIApp, account_digits: str):
        self.app = app
        self.account_digits = account_digits
        self.calls = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        self.calls += 1
        pct = min(100, self.calls * 100 // self.HOURLY_ADS_MANAGEMENT_QUOTA)
        headers = {
            "x-app-usage": {"call_count": pct, "total_time": min(100, pct // 2), "total_cputime": min(100, pct // 2)},
            "x-ad-account-usage": {"acc_id_util_pct": float(pct), "reset_time_duration": 0,
                                   "ads_api_access_tier": "development_access"},
            "x-business-use-case-usage": {self.account_digits: [{
                "type": "ads_management", "call_count": pct, "total_cputime": min(100, pct // 2),
                "total_time": min(100, pct // 2), "estimated_time_to_regain_access": 0,
                "ads_api_access_tier": "development_access"}]},
        }
        encoded = [(k.encode(), json.dumps(v, separators=(",", ":")).encode()) for k, v in headers.items()]

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = list(message.get("headers", [])) + encoded
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(config: MetaMockConfig | None = None) -> FastAPI:
    cfg = config or MetaMockConfig()
    account_id = cfg.ad_account_id if cfg.ad_account_id.startswith("act_") else f"act_{cfg.ad_account_id}"
    account_digits = account_id.removeprefix("act_")

    def initial_state() -> dict[str, Any]:
        return {
            "account": {"id": account_id, "account_id": account_digits, "name": "AdPilot Mock Sandbox",
                        "currency": cfg.currency, "timezone_name": "Asia/Kolkata", "account_status": 1},
            "campaigns": {},  # id -> campaign; insertion order = creation order
            "adsets": {},
        }

    store = JsonStore(cfg.state_path, initial_state)
    book = FaultBook(set(FAULT_PRESETS))
    app = FastAPI(title="Meta Graph API mock", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.faults, app.state.config = store, book, cfg

    @app.exception_handler(GraphError)
    async def graph_error(_request: Request, exc: GraphError) -> JSONResponse:
        return exc.response()

    @app.exception_handler(StarletteHTTPException)
    async def unknown_path(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return GraphError("Unknown path components", code=2500 if exc.status_code == 404 else 100).response()

    def objects() -> tuple[dict[str, Any], dict[str, Any]]:
        return store.data["campaigns"], store.data["adsets"]

    def new_id() -> str:
        campaigns, adsets = objects()
        while True:  # real ad object ids are long numeric strings starting 120...
            candidate = "120" + "".join(secrets.choice("0123456789") for _ in range(14))
            if candidate not in campaigns and candidate not in adsets:
                return candidate

    def authenticate(request: Request, params: dict[str, Any]) -> bool:
        token, as_param = _token_from(request, params)
        if not token:
            raise GraphError("An access token is required to request this resource.", code=104)
        if not hmac.compare_digest(token.encode(), cfg.token.encode()):
            raise GraphError("Invalid OAuth access token - Cannot parse access token", code=190)
        return as_param

    # ---- views ----
    def campaign_view(c: dict[str, Any]) -> dict[str, Any]:
        view = dict(c, configured_status=c["status"], effective_status=c["status"], account_id=account_digits)
        return {k: v for k, v in view.items() if v is not None}

    def adset_view(a: dict[str, Any]) -> dict[str, Any]:
        campaign = objects()[0].get(a["campaign_id"], {})
        effective = a["status"]
        if effective == "ACTIVE" and campaign.get("status", "ACTIVE") != "ACTIVE":
            effective = "CAMPAIGN_PAUSED"
        view = dict(a, configured_status=a["status"], effective_status=effective, account_id=account_digits,
                    lifetime_budget="0")
        return {k: v for k, v in view.items() if v is not None}

    def project(view: dict[str, Any], names: list[str]) -> dict[str, Any]:
        return {name: view[name] for name in names if name in view}

    def page(request: Request, params: dict[str, Any], views: list[dict[str, Any]], names: list[str],
             token_in_query: bool) -> dict[str, Any]:
        limit_raw = params.get("limit")
        limit = int(limit_raw) if isinstance(limit_raw, str) and limit_raw.isdigit() else cfg.default_page_limit
        limit = max(1, min(limit, 5000))
        start = 0
        if params.get("after"):
            after_id = _uncursor(str(params["after"]))
            ids = [v["id"] for v in views]
            if after_id not in ids:
                raise _param_error("(#100) Invalid cursor")
            start = ids.index(after_id) + 1
        chunk = views[start:start + limit]
        body: dict[str, Any] = {"data": [project(v, names) for v in chunk]}
        if chunk:
            paging: dict[str, Any] = {"cursors": {"before": _cursor(chunk[0]["id"]), "after": _cursor(chunk[-1]["id"])}}
            if start + limit < len(views):
                query = dict(request.query_params)
                if not token_in_query:
                    query.pop("access_token", None)
                query.update({"limit": str(limit), "after": paging["cursors"]["after"]})
                paging["next"] = str(request.url.replace(query=urlencode(query)))
            body["paging"] = paging
        return body

    def check_account(node: str, method: str) -> None:
        if node != account_id:
            raise _missing_object(node, method)

    router = APIRouter(prefix=f"/{API_VERSION}")

    # ---- edges on the ad account ----
    @router.get("/{node}/{edge}")
    async def get_edge(node: str, edge: str, request: Request) -> JSONResponse:
        params = await _read_params(request)
        token_in_query = authenticate(request, params)
        check_account(node, "get")
        campaigns, adsets = objects()
        if edge == "adsets":
            names = _requested_fields(params, ADSET_FIELDS, "AdSet")
            # Graph lists the newest first.
            views = [adset_view(a) for a in reversed(adsets.values()) if a["status"] not in HIDDEN_IN_LISTS]
            return JSONResponse(page(request, params, views, names, token_in_query))
        if edge == "campaigns":
            names = _requested_fields(params, CAMPAIGN_FIELDS, "Campaign")
            views = [campaign_view(c) for c in reversed(campaigns.values()) if c["status"] not in HIDDEN_IN_LISTS]
            return JSONResponse(page(request, params, views, names, token_in_query))
        if edge == "insights":
            # The sandbox never delivers, so there is nothing to report ([UNCONFIRMED] whether the real sandbox
            # answers like this or with an error; inject a custom fault to test the error case).
            return JSONResponse({"data": [], "paging": {"cursors": {"before": "MAZDZD", "after": "MAZDZD"}}})
        raise _param_error(f"(#100) Tried accessing nonexisting field ({edge}) on node type (AdAccount)")

    @router.post("/{node}/{edge}")
    async def post_edge(node: str, edge: str, request: Request) -> JSONResponse:
        params = await _read_params(request)
        authenticate(request, params)
        check_account(node, "post")
        if edge == "campaigns":
            return JSONResponse({"id": create_campaign(params)})
        if edge == "adsets":
            return JSONResponse({"id": create_adset(params)})
        raise _missing_object(node, "post")

    # ---- single objects ----
    @router.get("/{node}")
    async def get_node(node: str, request: Request) -> JSONResponse:
        params = await _read_params(request)
        authenticate(request, params)
        campaigns, adsets = objects()
        if node == account_id:
            return JSONResponse(project(store.data["account"], _requested_fields(params, ACCOUNT_FIELDS, "AdAccount")))
        if node in adsets:
            return JSONResponse(project(adset_view(adsets[node]), _requested_fields(params, ADSET_FIELDS, "AdSet")))
        if node in campaigns:
            return JSONResponse(project(campaign_view(campaigns[node]),
                                        _requested_fields(params, CAMPAIGN_FIELDS, "Campaign")))
        raise _missing_object(node, "get")

    @router.post("/{node}")
    async def update_node(node: str, request: Request) -> JSONResponse:
        params = await _read_params(request)
        authenticate(request, params)
        campaigns, adsets = objects()
        target = adsets.get(node) or campaigns.get(node)
        if target is None:
            raise _missing_object(node, "post")
        changes: dict[str, Any] = {}
        status = _enum(params, "status", UPDATE_STATUSES)
        if status is not None:
            changes["status"] = status
        if "name" in params:
            changes["name"] = _required_str(params, "name")
        budget = _budget(params, "daily_budget")
        if budget is not None:
            if node in campaigns and target.get("daily_budget") is None:
                raise _param_error("(#100) This campaign uses ad set budgets; set daily_budget on its ad sets")
            changes["daily_budget"] = str(budget)
        if changes:
            target.update(changes, updated_time=_now())
            store.save()
        return JSONResponse({"success": True})

    # ---- creation ----
    def create_campaign(params: dict[str, Any]) -> str:
        name = _required_str(params, "name")
        objective = _enum(params, "objective", OBJECTIVES, required=True)
        categories = _json_value(params, "special_ad_categories")
        if categories is None:
            raise _param_error("(#100) The parameter special_ad_categories is required")
        if not isinstance(categories, list) or any(c not in SPECIAL_AD_CATEGORIES for c in categories):
            raise _param_error("(#100) param special_ad_categories must be a list of "
                               f"{{{', '.join(sorted(SPECIAL_AD_CATEGORIES))}}}")
        status = _enum(params, "status", CREATE_STATUSES, default="ACTIVE")
        daily = _budget(params, "daily_budget")
        lifetime = _budget(params, "lifetime_budget")
        sharing = _bool(params, "is_adset_budget_sharing_enabled")
        if daily is None and lifetime is None and sharing is None:
            # Required since v24 for campaigns without a campaign budget (docs/api-shapes.md A3).
            text = "Must specify True or False in is_adset_budget_sharing_enabled field."
            raise _param_error("Invalid parameter", subcode=4834011, user_title=text.rstrip("."), user_msg=text)
        now = _now()
        cid = new_id()
        objects()[0][cid] = {
            "id": cid, "name": name, "objective": objective, "status": status, "special_ad_categories": categories,
            "is_adset_budget_sharing_enabled": bool(sharing),
            "daily_budget": str(daily) if daily else None, "lifetime_budget": str(lifetime) if lifetime else None,
            "bid_strategy": _enum(params, "bid_strategy", BID_STRATEGIES) if (daily or lifetime) else None,
            "buying_type": "AUCTION", "created_time": now, "updated_time": now, "start_time": now,
        }
        store.save()
        return cid

    def create_adset(params: dict[str, Any]) -> str:
        campaigns, adsets = objects()
        name = _required_str(params, "name")
        campaign_id = _required_str(params, "campaign_id")
        if campaign_id not in campaigns:
            raise _param_error("Invalid parameter", user_title="Invalid campaign",
                               user_msg="The campaign ID you specified is invalid or has been deleted.")
        daily = _budget(params, "daily_budget")
        campaign_has_budget = bool(campaigns[campaign_id].get("daily_budget") or
                                   campaigns[campaign_id].get("lifetime_budget"))
        if daily is None and not campaign_has_budget:
            raise _param_error("(#100) The parameter daily_budget is required")
        billing_event = _enum(params, "billing_event", BILLING_EVENTS, required=True)
        optimization_goal = _enum(params, "optimization_goal", OPTIMIZATION_GOALS, required=True)
        bid_strategy = _enum(params, "bid_strategy", BID_STRATEGIES)
        bid_amount = _budget(params, "bid_amount")
        if bid_strategy in NEEDS_BID_AMOUNT and bid_amount is None:
            raise _param_error(f"(#100) bid_amount is required for bid_strategy {bid_strategy}")
        targeting = _json_value(params, "targeting")
        if targeting is None:
            raise _param_error("(#100) The parameter targeting is required")
        countries = (targeting.get("geo_locations") or {}).get("countries") if isinstance(targeting, dict) else None
        if not isinstance(countries, list) or not countries:
            raise _param_error("Invalid parameter", user_title="Location Is Required",
                               user_msg="Your targeting spec needs geo_locations with at least one country.")
        promoted_object = _json_value(params, "promoted_object")
        now = _now()
        aid = new_id()
        adsets[aid] = {
            "id": aid, "campaign_id": campaign_id, "name": name,
            "status": _enum(params, "status", CREATE_STATUSES, default="ACTIVE"),
            "daily_budget": str(daily) if daily else None, "billing_event": billing_event,
            "optimization_goal": optimization_goal, "bid_strategy": bid_strategy,
            "bid_amount": str(bid_amount) if bid_amount else None, "targeting": targeting,
            "promoted_object": promoted_object, "created_time": now, "updated_time": now, "start_time": now,
        }
        store.save()
        return aid

    app.include_router(router)
    app.include_router(admin_router(book, store))
    app.add_middleware(FaultMiddleware, book=book, render=_render_fault, default_sleep_s=cfg.fault_sleep_s)
    app.add_middleware(_UsageHeaders, account_digits=account_digits)  # outermost: fault responses get headers too
    return app


app = create_app()
