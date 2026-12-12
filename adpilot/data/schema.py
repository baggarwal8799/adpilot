"""The three tables AdPilot reads, all daily Meta delivery in INR.

* `ad_performance_daily`: one row per (date, ad set). The diagnosis and the budget actions work at this level.
* `ad_daily`: one row per (date, ad). An ad set's ads sum exactly to its row, so drilling down never disagrees.
* `breakdown_daily`: one row per (date, ad set, dimension, value), e.g. placement = audience_network. Each
  dimension's values sum exactly to the ad set row, as Meta's own breakdowns do.

This module is the single source of truth for every column list. The simulator writes rows in these shapes, the
SQLite loader and the BigQuery load job create the tables from them, and the store selects exactly these columns.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict

PlatformName = Literal["meta"]  # the only ad platform; kept as a column so the row says where it came from
Dimension = Literal["placement", "age", "gender", "device", "region"]
AdFormat = Literal["video", "image", "carousel", "catalog", "collection"]

BREAKDOWN_VALUES: dict[Dimension, tuple[str, ...]] = {
    "placement": ("feed", "reels", "stories", "marketplace", "audience_network"),
    "age": ("18-24", "25-34", "35-44", "45-54", "55-64", "65+"),
    "gender": ("female", "male", "unknown"),
    "device": ("mobile_app", "mobile_web", "desktop"),
    "region": ("Maharashtra", "Delhi", "Karnataka", "Tamil Nadu", "Telangana", "Gujarat", "West Bengal",
               "Uttar Pradesh", "Kerala", "Andhra Pradesh", "Other"),
}

# How a value is said aloud or shown. Ages and regions read as they are stored.
VALUE_LABELS: dict[str, str] = {
    "feed": "Feed", "reels": "Reels", "stories": "Stories", "marketplace": "Marketplace",
    "audience_network": "Audience Network",
    "female": "women", "male": "men", "unknown": "unknown gender",
    "mobile_app": "mobile app", "mobile_web": "mobile web", "desktop": "desktop",
    **{v: v for v in BREAKDOWN_VALUES["age"]},
    **{v: v for v in BREAKDOWN_VALUES["region"]},
}


class PerfRow(TypedDict):
    """One day of delivery for one Meta ad set. Money is INR (major units)."""

    date: str  # YYYY-MM-DD, IST calendar day
    platform: PlatformName
    account_id: str
    campaign_id: str
    campaign_name: str
    adset_id: str
    adset_name: str
    creative_id: str | None  # the ad set's top-spending creative that day, e.g. "WS-VID-07"
    spend: float
    impressions: int
    clicks: int
    purchases: int
    revenue: float
    currency: str


class AdRow(TypedDict):
    """One day of delivery for one ad (one creative inside one ad set). Money is INR (major units)."""

    date: str
    account_id: str
    campaign_id: str
    campaign_name: str
    adset_id: str
    adset_name: str
    ad_id: str
    ad_name: str  # creative_label(creative_id), e.g. "Video 07"
    creative_id: str
    format: AdFormat
    spend: float
    impressions: int
    reach: int  # people reached that day; impressions / reach is the frequency
    clicks: int
    purchases: int
    revenue: float
    currency: str


class BreakdownRow(TypedDict):
    """One day of one ad set's delivery to one value of one dimension (e.g. age 45-54)."""

    date: str
    account_id: str
    campaign_id: str
    campaign_name: str
    adset_id: str
    adset_name: str
    dimension: Dimension
    value: str
    spend: float
    impressions: int
    clicks: int
    purchases: int
    revenue: float
    currency: str


@dataclass(frozen=True)
class Column:
    """A column of a table, with its SQLite and BigQuery types."""

    name: str
    sqlite_type: str
    bq_type: str
    required: bool = True


@dataclass(frozen=True)
class TableSpec:
    """Everything the loaders and the store need to create, load and read one table."""

    name: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]
    order_by: str  # the store's ORDER BY: deterministic output for identical inputs
    partition_field: str
    clustering_fields: tuple[str, ...]
    description: str
    indexes: tuple[tuple[str, ...], ...] = ()  # SQLite secondary indexes, for the store's filters

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)


def _text(name: str) -> Column:
    """A required text column."""
    return Column(name, "TEXT", "STRING")


_IDS = tuple(_text(n) for n in ("account_id", "campaign_id", "campaign_name", "adset_id", "adset_name"))
_DATE = Column("date", "TEXT", "DATE")
_SPEND = Column("spend", "REAL", "NUMERIC")
_REVENUE = Column("revenue", "REAL", "NUMERIC")


def _count(name: str) -> Column:
    """A required integer count column."""
    return Column(name, "INTEGER", "INTEGER")


PERF_TABLE = TableSpec(
    name="ad_performance_daily",
    columns=(_DATE, _text("platform"), *_IDS, Column("creative_id", "TEXT", "STRING", required=False), _SPEND,
             _count("impressions"), _count("clicks"), _count("purchases"), _REVENUE, _text("currency")),
    primary_key=("date", "platform", "adset_id"),
    order_by="date, platform, campaign_id, adset_id",
    partition_field="date",
    clustering_fields=("platform", "campaign_id", "adset_id"),
    description="AdPilot demo: daily Meta ad performance per ad set (INR).",
    indexes=(("campaign_id", "date"),),
)

AD_TABLE = TableSpec(
    name="ad_daily",
    columns=(_DATE, *_IDS, _text("ad_id"), _text("ad_name"), _text("creative_id"), _text("format"), _SPEND,
             _count("impressions"), _count("reach"), _count("clicks"), _count("purchases"), _REVENUE,
             _text("currency")),
    primary_key=("date", "ad_id"),
    order_by="date, campaign_id, adset_id, ad_id",
    partition_field="date",
    clustering_fields=("campaign_id", "adset_id", "ad_id"),
    description="AdPilot demo: daily Meta ad performance per ad (INR); an ad set's ads sum to its row.",
    indexes=(("adset_id", "date"), ("campaign_id", "date")),
)

BREAKDOWN_TABLE = TableSpec(
    name="breakdown_daily",
    columns=(_DATE, *_IDS, _text("dimension"), _text("value"), _SPEND, _count("impressions"), _count("clicks"),
             _count("purchases"), _REVENUE, _text("currency")),
    primary_key=("date", "adset_id", "dimension", "value"),
    order_by="date, campaign_id, adset_id, dimension, value",
    partition_field="date",
    clustering_fields=("dimension", "campaign_id", "adset_id"),
    description="AdPilot demo: daily Meta delivery per ad set split by placement, age, gender, device and region "
                "(INR); each dimension's values sum to the ad set row.",
    indexes=(("dimension", "adset_id", "date"), ("dimension", "campaign_id", "date")),
)

TABLES: tuple[TableSpec, ...] = (PERF_TABLE, AD_TABLE, BREAKDOWN_TABLE)


def bigquery_schema_json(spec: TableSpec = PERF_TABLE) -> list[dict[str, str]]:
    """The table schema in the JSON form `bq load --schema=<file>` accepts."""
    return [
        {"name": c.name, "type": c.bq_type, "mode": "REQUIRED" if c.required else "NULLABLE"} for c in spec.columns
    ]
