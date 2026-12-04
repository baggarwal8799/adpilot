"""The one table AdPilot reads: daily ad performance, one row per (date, platform, ad set / ad group).

This module is the single source of truth for the column list. The simulator writes rows in this shape, the
SQLite loader and the BigQuery load job create the table from it, and the store selects exactly these columns.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict

TABLE_NAME = "ad_performance_daily"

PlatformName = Literal["meta", "google_ads"]


class PerfRow(TypedDict):
    """One day of delivery for one ad set (Meta) or ad group (Google Ads). Money is INR (major units)."""

    date: str  # YYYY-MM-DD, IST calendar day
    platform: PlatformName
    account_id: str
    campaign_id: str
    campaign_name: str
    adset_id: str
    adset_name: str
    creative_id: str | None  # Meta creative label; None for Google Ads ad groups
    spend: float
    impressions: int
    clicks: int
    purchases: int
    revenue: float
    currency: str


@dataclass(frozen=True)
class Column:
    """A column of the performance table, with its SQLite and BigQuery types."""

    name: str
    sqlite_type: str
    bq_type: str
    required: bool = True


COLUMNS: tuple[Column, ...] = (
    Column("date", "TEXT", "DATE"),
    Column("platform", "TEXT", "STRING"),
    Column("account_id", "TEXT", "STRING"),
    Column("campaign_id", "TEXT", "STRING"),
    Column("campaign_name", "TEXT", "STRING"),
    Column("adset_id", "TEXT", "STRING"),
    Column("adset_name", "TEXT", "STRING"),
    Column("creative_id", "TEXT", "STRING", required=False),
    Column("spend", "REAL", "NUMERIC"),
    Column("impressions", "INTEGER", "INTEGER"),
    Column("clicks", "INTEGER", "INTEGER"),
    Column("purchases", "INTEGER", "INTEGER"),
    Column("revenue", "REAL", "NUMERIC"),
    Column("currency", "TEXT", "STRING"),
)

COLUMN_NAMES: tuple[str, ...] = tuple(c.name for c in COLUMNS)
MONEY_COLUMNS = frozenset({"spend", "revenue"})
COUNT_COLUMNS = frozenset({"impressions", "clicks", "purchases"})

# BigQuery physical layout: one partition per day (every query filters on date), clustered for the
# platform / campaign filters the store applies.
BQ_PARTITION_FIELD = "date"
BQ_CLUSTERING_FIELDS: tuple[str, ...] = ("platform", "campaign_id", "adset_id")


def bigquery_schema_json() -> list[dict[str, str]]:
    """The table schema in the JSON form `bq load --schema=<file>` accepts."""
    return [
        {"name": c.name, "type": c.bq_type, "mode": "REQUIRED" if c.required else "NULLABLE"} for c in COLUMNS
    ]
