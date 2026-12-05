"""The store: fixed parameterised SELECTs only, SQLite opened read-only, BigQuery driven through query params."""
from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from datetime import date, timedelta
from decimal import Decimal

import pytest
from google.cloud import bigquery

from adpilot.config import Settings
from adpilot.data.catalog import catalog_from_scenario
from adpilot.data.schema import COLUMN_NAMES, bigquery_schema_json
from adpilot.data.simulate import DEFAULT_DAYS, generate_rows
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
    return PerformanceStore(Settings(data_backend="sqlite", sqlite_path=str(db), as_of=AS_OF.isoformat()))


# ---------------------------------------------------------------- SQLite


async def test_fetch_all_rows_round_trips_exactly(store, rows):
    got = await store.fetch_rows(AS_OF - timedelta(days=DEFAULT_DAYS), YESTERDAY)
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
    assert await store.date_bounds() == (AS_OF - timedelta(days=DEFAULT_DAYS), YESTERDAY)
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
                    bq_dataset=kw.get("dataset", "adpilot"), bq_table="ad_performance_daily", roll_dates=kw.get("roll", False),
                    bq_cache_s=kw.get("cache", 0.0))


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



# ---------------------------------------------------------------- rolling dates


def _rolling(db, as_of: str, roll: bool = True) -> PerformanceStore:
    return PerformanceStore(Settings(data_backend="sqlite", sqlite_path=str(db), as_of=as_of, roll_dates=roll))


async def test_rolling_dates_last_loaded_day_is_always_yesterday(db, rows):
    later = AS_OF + timedelta(days=6)  # loaded on AS_OF, the app runs six days later
    store = _rolling(db, later.isoformat())
    lo, hi = await store.date_bounds()
    assert hi == later - timedelta(days=1) and lo == AS_OF - timedelta(days=DEFAULT_DAYS) + timedelta(days=6)
    got = await store.fetch_rows(hi, hi)
    stored = sorted((r for r in rows if r["date"] == YESTERDAY.isoformat()), key=_key)
    assert sorted(got, key=_key) == [{**r, "date": hi.isoformat()} for r in stored]
    week = await store.fetch_rows(later - timedelta(days=7), hi)
    assert sorted({r["date"] for r in week}) == [(later - timedelta(days=k)).isoformat() for k in range(7, 0, -1)]


async def test_rolling_dates_no_shift_on_the_load_day_or_when_off(db):
    assert (await _rolling(db, AS_OF.isoformat()).date_bounds())[1] == YESTERDAY
    off = _rolling(db, (AS_OF + timedelta(days=6)).isoformat(), roll=False)
    assert (await off.date_bounds())[1] == YESTERDAY
    assert {r["date"] for r in await off.fetch_rows(YESTERDAY, YESTERDAY)} == {YESTERDAY.isoformat()}


async def test_rolling_dates_read_the_bounds_once_not_per_query(db):
    store = _rolling(db, (AS_OF + timedelta(days=3)).isoformat())
    calls = []
    real = store.source.select_bounds
    store.source.select_bounds = lambda: calls.append(1) or real()
    for _ in range(3):
        await store.fetch_rows(AS_OF, AS_OF + timedelta(days=2))
    assert len(calls) == 1


def test_roll_dates_setting(monkeypatch):
    monkeypatch.delenv("ROLL_DATES", raising=False)
    assert Settings().roll_dates is True
    monkeypatch.setenv("ROLL_DATES", "0")
    assert Settings().roll_dates is False


async def test_bigquery_rolling_dates_shift_the_query_and_the_rows(rows):
    class Client(FakeBigQueryClient):
        def query(self, sql, job_config=None, timeout=None):
            self.rows = ([{"min_date": AS_OF - timedelta(days=DEFAULT_DAYS), "max_date": YESTERDAY}]
                         if "MIN(date)" in sql else [dict(rows[0], date=date.fromisoformat(rows[0]["date"]))])
            return super().query(sql, job_config=job_config, timeout=timeout)

    later = AS_OF + timedelta(days=4)
    client = Client([])
    s = dataclasses.replace(_bq_settings(roll=True), as_of=later.isoformat())
    store = PerformanceStore(s, bigquery_client=client)
    got = await store.fetch_rows(later - timedelta(days=1), later - timedelta(days=1))
    assert _params(client.calls[-1][1])["start"] == ("DATE", YESTERDAY)
    assert got[0]["date"] == (date.fromisoformat(rows[0]["date"]) + timedelta(days=4)).isoformat()
    assert (await store.date_bounds())[1] == later - timedelta(days=1)


def test_load_data_removes_an_old_pinned_as_of(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("load_data", Path(__file__).resolve().parent.parent / "scripts" / "load_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    env = tmp_path / ".env"
    env.write_text("GEMINI_API_KEY=x\nAS_OF=2026-12-04\nexport AS_OF=2026-12-05\nBQ_TABLE=t\n", encoding="utf-8")
    assert mod.unpin_as_of(env) is True
    assert env.read_text(encoding="utf-8") == "GEMINI_API_KEY=x\nBQ_TABLE=t\n"
    assert mod.unpin_as_of(env) is False
    assert mod.unpin_as_of(tmp_path / "missing.env") is False


def test_agent_deploy_never_forwards_as_of():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "deploy_agent_engine", Path(__file__).resolve().parent.parent / "scripts" / "deploy_agent_engine.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "AS_OF" not in mod.PLAIN_ENV


def test_load_data_keeps_env_when_as_of_comes_from_the_shell(monkeypatch, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("load_data2", Path(__file__).resolve().parent.parent / "scripts" / "load_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    called = []
    monkeypatch.setattr(mod, "unpin_as_of", lambda *a, **k: called.append(1))
    monkeypatch.setattr(mod, "ROOT", tmp_path)  # a scratch project folder, not the real one
    monkeypatch.setenv("AS_OF", "2026-12-06")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "x.db"))
    assert mod.main(["--out-dir", str(tmp_path), "--days", "3"]) == 0
    assert called == []
    monkeypatch.delenv("AS_OF")
    assert mod.main(["--out-dir", str(tmp_path), "--days", "3"]) == 0
    assert called == [1]


def test_load_data_drops_the_old_pinned_line_even_when_dot_env_was_sourced(monkeypatch, tmp_path):
    """SETUP D2 runs `set -a; . ./.env` first, which exports the stale AS_OF: it must still be removed."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("load_data3", Path(__file__).resolve().parent.parent / "scripts" / "load_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    env = tmp_path / ".env"
    env.write_text("BQ_TABLE=t\nAS_OF=2026-12-04\n", encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setenv("AS_OF", "2026-12-04")  # exported from .env by the shell
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "x.db"))
    seen = []
    real = mod.generate_rows
    monkeypatch.setattr(mod, "generate_rows", lambda cat, as_of, **k: seen.append(as_of) or real(cat, as_of, **k))
    assert mod.main(["--out-dir", str(tmp_path), "--days", "3"]) == 0
    assert "AS_OF" not in env.read_text(encoding="utf-8")
    assert seen and seen[0] != date(2026, 12, 4)  # today, not the stale pinned day


def test_load_data_never_edits_the_real_env_under_tests_or_keep_as_of(monkeypatch, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("load_data4", Path(__file__).resolve().parent.parent / "scripts" / "load_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    called = []
    monkeypatch.setattr(mod, "unpin_as_of", lambda *a, **k: called.append(1))
    monkeypatch.setattr(mod, "_dotenv_as_of", lambda *a, **k: "2026-12-04")  # the real .env pins the same day
    monkeypatch.setenv("AS_OF", "2026-12-04")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "x.db"))
    seen = []
    real = mod.generate_rows
    monkeypatch.setattr(mod, "generate_rows", lambda cat, as_of, **k: seen.append(as_of) or real(cat, as_of, **k))
    assert mod.main(["--out-dir", str(tmp_path), "--days", "3"]) == 0  # under pytest, real ROOT
    assert called == [] and seen[-1] == date(2026, 12, 4)
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    monkeypatch.setenv("KEEP_AS_OF", "1")
    assert mod.main(["--out-dir", str(tmp_path), "--days", "3"]) == 0
    assert called == [] and seen[-1] == date(2026, 12, 4)


async def test_bigquery_cache_reads_the_table_once_and_filters_in_memory(rows):
    class Client(FakeBigQueryClient):
        def query(self, sql, job_config=None, timeout=None):
            self.rows = ([{"min_date": AS_OF - timedelta(days=DEFAULT_DAYS), "max_date": YESTERDAY}]
                         if "MIN(date)" in sql else [dict(r, date=date.fromisoformat(r["date"])) for r in rows])
            return super().query(sql, job_config=job_config, timeout=timeout)

    client = Client([])
    s = dataclasses.replace(_bq_settings(cache=3600.0, roll=True), as_of=AS_OF.isoformat())
    store = PerformanceStore(s, bigquery_client=client)
    await store.warm()
    n = len(client.calls)
    assert n == 2  # bounds + the whole table, once
    got = await store.fetch_rows(YESTERDAY, YESTERDAY, platform="meta")
    want = [r for r in rows if r["date"] == YESTERDAY.isoformat() and r["platform"] == "meta"]
    assert sorted(got, key=_key) == sorted(want, key=_key)
    camp = want[0]["campaign_id"]
    got = await store.fetch_rows(AS_OF - timedelta(days=7), YESTERDAY, campaign_ids=[camp])
    assert got and all(r["campaign_id"] == camp for r in got)
    assert len(client.calls) == n  # answered from memory
    # rolling a later day moves dates on copies only: the cache keeps the stored dates
    later = PerformanceStore(dataclasses.replace(s, as_of=(AS_OF + timedelta(days=3)).isoformat()), bigquery_client=client)
    await later.warm()
    a = await later.fetch_rows(AS_OF + timedelta(days=2), AS_OF + timedelta(days=2))
    b = await later.fetch_rows(AS_OF + timedelta(days=2), AS_OF + timedelta(days=2))
    assert a == b and a and {r["date"] for r in a} == {(AS_OF + timedelta(days=2)).isoformat()}


async def test_bigquery_cache_warm_failure_is_harmless(rows):
    class Broken(FakeBigQueryClient):
        def query(self, *a, **k):
            raise RuntimeError("bq down")
    store = PerformanceStore(_bq_settings(cache=3600.0), bigquery_client=Broken([]))
    await store.warm()  # no exception
    assert store._rows is None


async def test_sqlite_never_uses_the_cache(store):
    assert store._cache_s == 0.0
