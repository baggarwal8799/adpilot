"""The store: fixed parameterised SELECTs only, SQLite opened read-only, BigQuery driven through query params."""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from decimal import Decimal

import pytest
from google.cloud import bigquery

from adpilot.config import Settings
from adpilot.data.catalog import catalog_from_scenario
from adpilot.data.schema import COLUMN_NAMES, bigquery_schema_json
from adpilot.data.simulate import generate_rows
from adpilot.data.store import (
    SQLITE_ROWS_SQL, BigQuerySource, PerformanceStore, SqliteSource, bigquery_table_id, load_sqlite,
)

AS_OF = date(2026, 12, 6)
YESTERDAY = AS_OF - timedelta(days=1)


def _key(r: dict) -> tuple:
    return (r["date"], r["platform"], r["adset_id"])


@pytest.fixture(scope="module")
def rows() -> list[dict]:
    return generate_rows(catalog_from_scenario(), AS_OF)


@pytest.fixture
def db(tmp_path, rows):
    path = tmp_path / "adpilot.db"
    assert load_sqlite(rows, path) == len(rows)
    return path


@pytest.fixture
def store(db) -> PerformanceStore:
    return PerformanceStore(Settings(data_backend="sqlite", sqlite_path=str(db)))


# ---------------------------------------------------------------- SQLite


async def test_fetch_all_rows_round_trips_exactly(store, rows):
    got = await store.fetch_rows(AS_OF - timedelta(days=30), YESTERDAY)
    assert sorted(got, key=_key) == sorted(rows, key=_key)
    assert got == sorted(got, key=lambda r: (r["date"], r["platform"], r["campaign_id"], r["adset_id"]))
    assert all(tuple(r) == COLUMN_NAMES for r in got)


async def test_dates_are_inclusive(store):
    got = await store.fetch_rows(YESTERDAY, YESTERDAY)
    assert len(got) == 13 and {r["date"] for r in got} == {YESTERDAY.isoformat()}
    week = await store.fetch_rows(AS_OF - timedelta(days=7), YESTERDAY)
    assert len({r["date"] for r in week}) == 7


async def test_platform_and_campaign_filters(store, rows):
    google = await store.fetch_rows(YESTERDAY, YESTERDAY, platform="google_ads")
    assert len(google) == 4 and {r["platform"] for r in google} == {"google_ads"}
    ds_id = next(r["campaign_id"] for r in rows if r["campaign_name"] == "Wedding Season Sale")
    ds = await store.fetch_rows(YESTERDAY, YESTERDAY, campaign_ids=[ds_id])
    assert len(ds) == 6 and {r["campaign_id"] for r in ds} == {ds_id}
    assert await store.fetch_rows(YESTERDAY, YESTERDAY, platform="google_ads", campaign_ids=[ds_id]) == []
    assert await store.fetch_rows(YESTERDAY, YESTERDAY, campaign_ids=[]) == []


async def test_no_rows_outside_the_data(store):
    assert await store.fetch_rows(AS_OF, AS_OF + timedelta(days=3)) == []


async def test_start_after_end_is_rejected(store):
    with pytest.raises(ValueError):
        await store.fetch_rows(YESTERDAY, YESTERDAY - timedelta(days=1))


async def test_values_are_bound_not_interpolated(store, db):
    hostile = "meta' OR '1'='1"
    assert await store.fetch_rows(YESTERDAY, YESTERDAY, platform=hostile) == []
    assert await store.fetch_rows(YESTERDAY, YESTERDAY, campaign_ids=["x') OR 1=1 --"]) == []
    assert "meta" not in SQLITE_ROWS_SQL and "'" not in SQLITE_ROWS_SQL
    assert len(await store.fetch_rows(YESTERDAY, YESTERDAY)) == 13  # table intact


async def test_date_bounds(store, tmp_path):
    assert await store.date_bounds() == (AS_OF - timedelta(days=30), YESTERDAY)
    empty = tmp_path / "empty.db"
    load_sqlite([], empty)
    assert await PerformanceStore(Settings(data_backend="sqlite", sqlite_path=str(empty))).date_bounds() is None


def test_sqlite_connection_is_read_only(db):
    conn = SqliteSource(db)._connect()
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly|read-only"):
            conn.execute("DELETE FROM ad_performance_daily")
        with pytest.raises(sqlite3.OperationalError, match="readonly|read-only"):
            conn.execute("CREATE TABLE evil (x)")
    finally:
        conn.close()


async def test_missing_database_says_how_to_create_it(tmp_path):
    store = PerformanceStore(Settings(data_backend="sqlite", sqlite_path=str(tmp_path / "nope.db")))
    with pytest.raises(FileNotFoundError, match="load_data"):
        await store.fetch_rows(YESTERDAY, YESTERDAY)
    assert not (tmp_path / "nope.db").exists()  # opening read-only never creates the file


def test_load_sqlite_replaces_previous_contents(tmp_path, rows):
    path = tmp_path / "db.sqlite"
    load_sqlite(rows, path)
    load_sqlite(rows[:5], path)
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM ad_performance_daily").fetchone()[0] == 5
    finally:
        conn.close()
    assert not (tmp_path / "db.sqlite.tmp").exists()


def test_unknown_backend_is_rejected():
    with pytest.raises(ValueError, match="DATA_BACKEND"):
        PerformanceStore(Settings(data_backend="postgres"))


# ---------------------------------------------------------------- BigQuery (fake client)


class FakeJob:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def result(self, timeout: float | None = None) -> list[dict]:
        return self._rows


class FakeBigQueryClient:
    """Records every query; returns canned rows shaped like google.cloud.bigquery.Row (items())."""

    project = "fallback-project"

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.calls: list[tuple[str, bigquery.QueryJobConfig]] = []

    def query(self, sql: str, job_config: bigquery.QueryJobConfig, timeout: float | None = None) -> FakeJob:
        self.calls.append((sql, job_config))
        return FakeJob(self.rows)


def _bq_settings(**kw) -> Settings:
    return Settings(data_backend="bigquery", gcp_project=kw.get("project", "demo-proj"),
                    bq_dataset=kw.get("dataset", "adpilot"), bq_table="ad_performance_daily")


def _params(job_config: bigquery.QueryJobConfig) -> dict:
    out = {}
    for p in job_config.query_parameters:
        if isinstance(p, bigquery.ArrayQueryParameter):
            out[p.name] = ("ARRAY", p.array_type, list(p.values))
        else:
            out[p.name] = (p.type_, p.value)
    return out


async def test_bigquery_sends_fixed_parameterised_sql(rows):
    bq_row = dict(rows[0], date=date.fromisoformat(rows[0]["date"]), spend=Decimal(str(rows[0]["spend"])),
                  revenue=Decimal(str(rows[0]["revenue"])))
    client = FakeBigQueryClient([bq_row])
    store = PerformanceStore(_bq_settings(), bigquery_client=client)
    hostile = "1'; DROP TABLE x; --"
    got = await store.fetch_rows(AS_OF - timedelta(days=7), YESTERDAY, platform="meta", campaign_ids=[hostile, "42"])

    sql, config = client.calls[0]
    assert isinstance(store.source, BigQuerySource)
    assert sql == store.source.rows_sql
    assert "FROM `demo-proj.adpilot.ad_performance_daily`" in sql
    assert "WHERE date BETWEEN @start AND @end" in sql and "IN UNNEST(@campaign_ids)" in sql
    assert hostile not in sql and "meta" not in sql
    assert _params(config) == {
        "start": ("DATE", AS_OF - timedelta(days=7)),
        "end": ("DATE", YESTERDAY),
        "platform": ("STRING", "meta"),
        "filter_campaigns": ("BOOL", True),
        "campaign_ids": ("ARRAY", "STRING", [hostile, "42"]),
    }
    assert config.labels == {"app": "adpilot", "kind": "read"}
    # BigQuery DATE / NUMERIC come back as date / Decimal; the store normalises them to the generator's types.
    assert got == [rows[0]]


async def test_bigquery_without_filters_binds_nulls(rows):
    client = FakeBigQueryClient([])
    store = PerformanceStore(_bq_settings(), bigquery_client=client)
    assert await store.fetch_rows(YESTERDAY, YESTERDAY) == []
    params = _params(client.calls[0][1])
    assert params["platform"] == ("STRING", None)
    assert params["filter_campaigns"] == ("BOOL", False)
    assert params["campaign_ids"] == ("ARRAY", "STRING", [])


async def test_bigquery_date_bounds():
    client = FakeBigQueryClient([{"min_date": date(2026, 11, 6), "max_date": YESTERDAY}])
    store = PerformanceStore(_bq_settings(), bigquery_client=client)
    assert await store.date_bounds() == (date(2026, 11, 6), YESTERDAY)
    sql, config = client.calls[0]
    assert sql == "SELECT MIN(date) AS min_date, MAX(date) AS max_date FROM `demo-proj.adpilot.ad_performance_daily`"
    assert list(config.query_parameters) == []
    client.rows = [{"min_date": None, "max_date": None}]
    assert await store.date_bounds() is None


def test_bigquery_project_defaults_to_the_client(rows):
    store = PerformanceStore(_bq_settings(project=""), bigquery_client=FakeBigQueryClient([]))
    assert store.source.table_id == "fallback-project.adpilot.ad_performance_daily"


@pytest.mark.parametrize("dataset", ["ad`pilot", "a.b", "x; DROP", ""])
def test_bigquery_table_parts_are_validated(dataset):
    with pytest.raises(ValueError, match="dataset"):
        bigquery_table_id("demo-proj", dataset, "t")


def test_bigquery_schema_matches_columns():
    schema = bigquery_schema_json()
    assert [f["name"] for f in schema] == list(COLUMN_NAMES)
    types = {f["name"]: (f["type"], f["mode"]) for f in schema}
    assert types["date"] == ("DATE", "REQUIRED")
    assert types["spend"] == ("NUMERIC", "REQUIRED") and types["revenue"] == ("NUMERIC", "REQUIRED")
    assert types["creative_id"] == ("STRING", "NULLABLE")


# ---------------------------------------------------------------- the BigQuery load job (fake client)


class FakeLoadClient:
    project = "demo-proj"

    def __init__(self):
        self.datasets: list = []
        self.tables: list = []
        self.loads: list = []

    def create_dataset(self, dataset, exists_ok=False):
        self.datasets.append((dataset, exists_ok))

    def create_table(self, table, exists_ok=False):
        self.tables.append((table, exists_ok))

    def load_table_from_json(self, rows, table_id, job_config):
        self.loads.append((rows, table_id, job_config))
        return FakeJob([])


def test_load_bigquery_creates_a_partitioned_table_and_truncates(rows):
    from scripts.load_data import load_bigquery

    client = FakeLoadClient()
    table_id = load_bigquery(rows, _bq_settings(), client=client)
    assert table_id == "demo-proj.adpilot.ad_performance_daily"
    (dataset, ok), = client.datasets
    assert dataset.dataset_id == "adpilot" and ok is True
    (table, ok), = client.tables
    assert ok is True and table.time_partitioning.field == "date"
    assert table.clustering_fields == ["platform", "campaign_id", "adset_id"]
    (loaded, target, config), = client.loads
    assert loaded is rows and target == table_id
    assert config.write_disposition == bigquery.WriteDisposition.WRITE_TRUNCATE
    assert config.source_format == bigquery.SourceFormat.NEWLINE_DELIMITED_JSON
    assert [f.name for f in config.schema] == list(COLUMN_NAMES)
