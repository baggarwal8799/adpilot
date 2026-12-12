"""All runtime settings come from environment variables (.env locally, Cloud Run env / Secret Manager in cloud).

Switching from the local mocks to the real Meta sandbox / BigQuery / Firestore is
done ONLY by changing these values. No code path checks "am I talking to a mock?".
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str = "") -> str:
    """The variable's value, stripped; a missing or blank variable gives the default."""
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip()


def env_bool(name: str, default: bool) -> bool:
    """A yes/no variable: 1, true, yes or on (any case) is True; anything else set is False."""
    v = _env(name, "")
    if not v:
        return default
    return v.lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    v = _env(name, "")
    return float(v) if v else default


def _env_list(name: str) -> tuple[str, ...]:
    """A comma-separated variable as a tuple of stripped, lower-cased, non-empty items (emails compare by case)."""
    return tuple(x.strip().lower() for x in _env(name).split(",") if x.strip())


def today_ist() -> date:
    """Today's date in India (the data and every displayed date are IST)."""
    return datetime.now(IST).date()


@dataclass(frozen=True)
class Settings:
    """Every setting, read from the environment when the object is created. Secrets are kept out of repr()."""

    # Gemini
    gemini_api_key: str = field(default_factory=lambda: _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY"), repr=False)
    use_vertex: bool = field(default_factory=lambda: env_bool("GOOGLE_GENAI_USE_VERTEXAI", False))
    gcp_project: str = field(default_factory=lambda: _env("GOOGLE_CLOUD_PROJECT"))
    gcp_location: str = field(default_factory=lambda: _env("GOOGLE_CLOUD_LOCATION", "us-central1"))
    live_model: str = field(default_factory=lambda: _env("LIVE_MODEL", "gemini-3.8-live"))
    live_voice: str = field(default_factory=lambda: _env("LIVE_VOICE", "Kore"))
    live_silence_ms: int = field(default_factory=lambda: int(_env_float("LIVE_SILENCE_MS", 700)))
    live_thinking_level: str = field(default_factory=lambda: _env("LIVE_THINKING_LEVEL", ""))  # e.g. "low"; "" = default
    text_model: str = field(default_factory=lambda: _env("TEXT_MODEL", "gemini-3.5-flash"))
    # Where the agent's text model is called, when it differs from the agent's own region (e.g. "global": some
    # newer models are not offered in every region). Empty = the agent's region.
    text_model_location: str = field(default_factory=lambda: _env("TEXT_MODEL_LOCATION", ""))

    # Meta Marketing API (Graph). Mock: http://127.0.0.1:8781/v27.0  Real: https://graph.facebook.com/v27.0
    meta_graph_base: str = field(default_factory=lambda: _env("META_GRAPH_BASE", "http://127.0.0.1:8781/v27.0").rstrip("/"))
    meta_access_token: str = field(default_factory=lambda: _env("META_ACCESS_TOKEN", "mock-meta-token"), repr=False)
    meta_ad_account_id: str = field(default_factory=lambda: _env("META_AD_ACCOUNT_ID", "act_1000000000000001"))
    meta_page_id: str = field(default_factory=lambda: _env("META_PAGE_ID", ""))
    meta_app_secret: str = field(default_factory=lambda: _env("META_APP_SECRET", ""), repr=False)  # only if "Require App Secret" is on

    # Data + audit
    data_backend: str = field(default_factory=lambda: _env("DATA_BACKEND", "sqlite"))  # sqlite | bigquery
    sqlite_path: str = field(default_factory=lambda: _env("SQLITE_PATH", str(ROOT / "var" / "adpilot.db")))
    bq_dataset: str = field(default_factory=lambda: _env("BQ_DATASET", "adpilot"))
    bq_table: str = field(default_factory=lambda: _env("BQ_TABLE", "ad_performance_daily"))
    bq_ad_table: str = field(default_factory=lambda: _env("BQ_AD_TABLE", "ad_daily"))
    bq_breakdown_table: str = field(default_factory=lambda: _env("BQ_BREAKDOWN_TABLE", "breakdown_daily"))
    # Seconds the app keeps the whole (small, load-once) BigQuery table in memory; 0 = query BigQuery every time.
    bq_cache_s: float = field(default_factory=lambda: _env_float("BQ_CACHE_S", 3600.0))
    # Shared demo only (judges trying it one after another): when a page closes, put back what that session
    # changed, so the next visitor starts from the same story. Logged as "demo_reset" and shown on the page.
    demo_reset_on_close: bool = field(default_factory=lambda: env_bool("DEMO_RESET_ON_CLOSE", False))
    # Seconds one list read of the ad account's ad sets answers single-object reads (adpilot/platforms/snapshot.py);
    # 0 = read each object separately. A read-back after a change is always fresh.
    platform_read_cache_s: float = field(default_factory=lambda: _env_float("PLATFORM_READ_CACHE_S", 5.0))
    audit_backend: str = field(default_factory=lambda: _env("AUDIT_BACKEND", "jsonl"))  # jsonl | firestore
    audit_path: str = field(default_factory=lambda: _env("AUDIT_PATH", str(ROOT / "var" / "audit.jsonl")))
    firestore_collection: str = field(default_factory=lambda: _env("FIRESTORE_COLLECTION", "adpilot_audit"))
    catalog_path: str = field(default_factory=lambda: _env("CATALOG_PATH", str(ROOT / "var" / "catalog.json")))
    as_of: str = field(default_factory=lambda: _env("AS_OF", ""))  # YYYY-MM-DD; empty = today in IST (normal)
    # Rolling dates (data/store.py): the data's last day always shows as yesterday, so it never goes stale.
    roll_dates: bool = field(default_factory=lambda: env_bool("ROLL_DATES", True))

    # Safety
    proposal_ttl_s: float = field(default_factory=lambda: _env_float("PROPOSAL_TTL_S", 120.0))
    max_budget_change_pct: float = field(default_factory=lambda: _env_float("MAX_BUDGET_CHANGE_PCT", 30.0))
    min_daily_budget_minor: int = field(default_factory=lambda: int(_env_float("MIN_DAILY_BUDGET_MINOR", 50000)))  # ₹500
    http_timeout_s: float = field(default_factory=lambda: _env_float("HTTP_TIMEOUT_S", 15.0))

    # Who may approve a change in Gemini Enterprise (signed-in emails). Empty = anyone signed in, as before.
    # Others can still read and propose. The voice app has no Google identity and ignores this.
    approvers: tuple[str, ...] = field(default_factory=lambda: _env_list("APPROVERS"))

    # Server
    operator_name: str = field(default_factory=lambda: _env("OPERATOR_NAME", "Media buyer"))
    usd_inr: float = field(default_factory=lambda: _env_float("USD_INR", 84.0))

    def as_of_date(self) -> date:
        """The day the app treats as "today": AS_OF when set (tests, replays), else today in IST."""
        return date.fromisoformat(self.as_of) if self.as_of else today_ist()


def load_dotenv(path: Path | None = None) -> None:
    """Read KEY=VALUE lines from .env into os.environ WITHOUT overriding what the shell already set.

    So every script (seed, load_data, the server, the deploy script) sees .env even when nobody ran
    `set -a; . ./.env`. Handles quotes and trailing `# comments`. Skipped under pytest and in containers
    (Cloud Run and Agent Engine get their settings from the deploy, and .env is never shipped)."""
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("ADPILOT_NO_DOTENV"):
        return
    path = path or ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip().removeprefix("export ").strip(), val.strip()
        if val[:1] in "\"'" and val[:1] and val.count(val[0]) >= 2:
            val = val[1:val.index(val[0], 1)]
        else:
            val = re.sub(r"(^|\s)#.*$", "", val).strip()  # "KEY=   # note" is empty, "a#b" stays
        if key and key.replace("_", "").isalnum():
            os.environ.setdefault(key, val)


def load_settings() -> Settings:
    """Settings for a process started by hand: .env first (without overriding the shell), then the environment."""
    load_dotenv()
    return Settings()
