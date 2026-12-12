"""The store: fixed parameterised SELECTs only, SQLite opened read-only, BigQuery driven through query params."""
from __future__ import annotations

import dataclasses
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from google.cloud import bigquery

from adpilot.config import Settings
from adpilot.data.catalog import catalog_from_scenario
from adpilot.data.schema import AD_TABLE, BREAKDOWN_TABLE, PERF_TABLE, bigquery_schema_json
from adpilot.data.simulate import DEFAULT_DAYS, Dataset, generate_dataset
from adpilot.data.store import (
    SQLITE_AD_ROWS_SQL,
    SQLITE_BREAKDOWN_ROWS_SQL,
    SQLITE_ROWS_SQL,
    BigQuerySource,
    DataNotLoadedError,
    PerformanceStore,
    SqliteSource,
    bigquery_table_id,
    load_sqlite,
)

AS_OF = date(2026, 12, 6)
YESTERDAY = AS_OF - timedelta(days=1)


def _key(r: dict) -> tuple:
    return (r["date"], r["platform"], r["adset_id"])


N_ADSETS = 42


@pytest.fixture(scope="module")
def data() -> Dataset:
    return generate_dataset(catalog_from_scenario(), AS_OF)


@pytest.fixture(scope="module")
def rows(data) -> list[dict]:
    return data.adsets


@pytest.fixture
def db(tmp_path, data):
    path = tmp_path / "adpilot.db"
    assert load_sqlite(data.adsets, path, data.ads, data.breakdowns) == len(data.adsets)
    return path


@pytest.fixture
def store(db) -> PerformanceStore:
    return PerformanceStore(Settings(data_backend="sqlite", sqlite_path=str(db), as_of=AS_OF.isoformat()))


# ---------------------------------------------------------------- SQLite


async def test_fetch_all_rows_round_trips_exactly(store, rows):
    got = await store.fetch_rows(AS_OF - timedelta(days=DEFAULT_DAYS), YESTERDAY)
    assert sorted(got, key=_key) == sorted(rows, key=_key)
    assert got == sorted(got, key=lambda r: (r["date"], r["platform"], r["campaign_id"], r["adset_id"]))
    assert all(tuple(r) == PERF_TABLE.column_names for r in got)


async def test_dates_are_inclusive(store):
    got = await store.fetch_rows(YESTERDAY, YESTERDAY)
    assert len(got) == N_ADSETS and {r["date"] for r in got} == {YESTERDAY.isoformat()}
    week = await store.fetch_rows(AS_OF - timedelta(days=7), YESTERDAY)
    assert len({r["date"] for r in week}) == 7


async def test_platform_and_campaign_filters(store, rows):
    meta = await store.fetch_rows(YESTERDAY, YESTERDAY, platform="meta")
    assert len(meta) == N_ADSETS and {r["platform"] for r in meta} == {"meta"}
    assert await store.fetch_rows(YESTERDAY, YESTERDAY, platform="other") == []
    ds_id = next(r["campaign_id"] for r in rows if r["campaign_name"] == "Wedding Season Sale")
    ds = await store.fetch_rows(YESTERDAY, YESTERDAY, campaign_ids=[ds_id])
    assert len(ds) == 6 and {r["campaign_id"] for r in ds} == {ds_id}
    assert await store.fetch_rows(YESTERDAY, YESTERDAY, platform="other", campaign_ids=[ds_id]) == []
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
    assert len(await store.fetch_rows(YESTERDAY, YESTERDAY)) == N_ADSETS  # table intact


async def test_date_bounds(store, tmp_path):
    assert await store.date_bounds() == (AS_OF - timedelta(days=DEFAULT_DAYS), YESTERDAY)
    empty = tmp_path / "empty.db"
    load_sqlite([], empty)
    assert await PerformanceStore(Settings(data_backend="sqlite", sqlite_path=str(empty))).date_bounds() is None


def test_sqlite_connection_is_read_only(db):
    conn = SqliteSource(db)._connect()
    try:
        with pytest.raises(sqlite3.OperationalError, match=r"readonly|read-only"):
            conn.execute("DELETE FROM ad_performance_daily")
        with pytest.raises(sqlite3.OperationalError, match=r"readonly|read-only"):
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
    assert store.source.table_ids == {"perf": "fallback-project.adpilot.ad_performance_daily",
                                      "ad": "fallback-project.adpilot.ad_daily",
                                      "breakdown": "fallback-project.adpilot.breakdown_daily"}


@pytest.mark.parametrize("dataset", ["ad`pilot", "a.b", "x; DROP", ""])
def test_bigquery_table_parts_are_validated(dataset):
    with pytest.raises(ValueError, match="dataset"):
        bigquery_table_id("demo-proj", dataset, "t")


def test_bigquery_schema_matches_columns():
    schema = bigquery_schema_json()
    assert [f["name"] for f in schema] == list(PERF_TABLE.column_names)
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


def test_load_bigquery_creates_three_partitioned_tables_and_truncates(data):
    from scripts.load_data import load_bigquery

    client = FakeLoadClient()
    table_ids = load_bigquery(data, _bq_settings(), client=client)
    assert table_ids == ["demo-proj.adpilot.ad_performance_daily", "demo-proj.adpilot.ad_daily",
                         "demo-proj.adpilot.breakdown_daily"]
    (dataset, ok), = client.datasets
    assert dataset.dataset_id == "adpilot" and ok is True
    clustering = [["platform", "campaign_id", "adset_id"], ["campaign_id", "adset_id", "ad_id"],
                  ["dimension", "campaign_id", "adset_id"]]
    assert [t.clustering_fields for t, _ in client.tables] == clustering
    assert all(ok is True and t.time_partitioning.field == "date" for t, ok in client.tables)
    for (loaded, target, config), want, spec, table_id in zip(
            client.loads, (data.adsets, data.ads, data.breakdowns), (PERF_TABLE, AD_TABLE, BREAKDOWN_TABLE),
            table_ids, strict=True):
        assert loaded is want and target == table_id
        assert config.write_disposition == bigquery.WriteDisposition.WRITE_TRUNCATE
        assert config.source_format == bigquery.SourceFormat.NEWLINE_DELIMITED_JSON
        assert [f.name for f in config.schema] == list(spec.column_names)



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
    real = mod.generate_dataset
    monkeypatch.setattr(mod, "generate_dataset", lambda cat, as_of, **k: seen.append(as_of) or real(cat, as_of, **k))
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
    real = mod.generate_dataset
    monkeypatch.setattr(mod, "generate_dataset", lambda cat, as_of, **k: seen.append(as_of) or real(cat, as_of, **k))
    assert mod.main(["--out-dir", str(tmp_path), "--days", "3"]) == 0  # under pytest, real ROOT
    assert called == [] and seen[-1] == date(2026, 12, 4)
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    monkeypatch.setenv("KEEP_AS_OF", "1")
    assert mod.main(["--out-dir", str(tmp_path), "--days", "3"]) == 0
    assert called == [] and seen[-1] == date(2026, 12, 4)


class TableClient(FakeBigQueryClient):
    """Answers each fixed statement with the whole stored table it reads (BigQuery types: date objects)."""

    def __init__(self, data: Dataset):
        super().__init__([])
        self.data = data

    def query(self, sql, job_config=None, timeout=None):
        if "MIN(date)" in sql:
            self.rows = [{"min_date": AS_OF - timedelta(days=DEFAULT_DAYS), "max_date": YESTERDAY}]
        else:
            table = (self.data.ads if "ad_daily`" in sql else self.data.breakdowns if "breakdown_daily`" in sql
                     else self.data.adsets)
            self.rows = [dict(r, date=date.fromisoformat(r["date"])) for r in table]
        return super().query(sql, job_config=job_config, timeout=timeout)


async def test_bigquery_cache_reads_the_table_once_and_filters_in_memory(data):
    rows = data.adsets
    client = TableClient(data)
    s = dataclasses.replace(_bq_settings(cache=3600.0, roll=True), as_of=AS_OF.isoformat())
    store = PerformanceStore(s, bigquery_client=client)
    await store.warm()
    n = len(client.calls)
    assert n == 4  # bounds + each of the three whole tables, once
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
    assert store._cache == {}


async def test_sqlite_never_uses_the_cache(store):
    assert store._cache_s == 0.0


# ---------------------------------------------------------------- ad and breakdown tables


def _ad_key(r: dict) -> tuple:
    return (r["date"], r["campaign_id"], r["adset_id"], r["ad_id"])


def _bd_key(r: dict) -> tuple:
    return (r["date"], r["campaign_id"], r["adset_id"], r["dimension"], r["value"])


def test_load_sqlite_creates_three_tables_with_keys_and_indexes(tmp_path, rows):
    path = tmp_path / "three.db"
    assert load_sqlite(rows[:3], path) == 3  # ad and breakdown tables created empty
    conn = sqlite3.connect(path)
    try:
        tables = {n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        indexes = {n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")}
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in sorted(tables)}
    finally:
        conn.close()
    assert counts == {"ad_daily": 0, "ad_performance_daily": 3, "breakdown_daily": 0}
    assert indexes == {"idx_ad_performance_daily_campaign_id_date", "idx_ad_daily_adset_id_date",
                       "idx_ad_daily_campaign_id_date", "idx_breakdown_daily_dimension_adset_id_date",
                       "idx_breakdown_daily_dimension_campaign_id_date"}


async def test_fetch_ad_rows_round_trips_in_order(store, data):
    got = await store.fetch_ad_rows(AS_OF - timedelta(days=DEFAULT_DAYS), YESTERDAY)
    assert got == sorted(data.ads, key=_ad_key)
    assert all(tuple(r) == AD_TABLE.column_names for r in got)


async def test_fetch_ad_rows_filters(store, data):
    ds = next(r["campaign_id"] for r in data.adsets if r["campaign_name"] == "Wedding Season Sale")
    want = [r for r in data.ads if r["date"] == YESTERDAY.isoformat() and r["campaign_id"] == ds]
    assert await store.fetch_ad_rows(YESTERDAY, YESTERDAY, campaign_ids=[ds]) == sorted(want, key=_ad_key)
    one = want[0]["adset_id"]
    got = await store.fetch_ad_rows(YESTERDAY, YESTERDAY, adset_ids=[one])
    assert got and {r["adset_id"] for r in got} == {one}
    assert await store.fetch_ad_rows(YESTERDAY, YESTERDAY, campaign_ids=["nope"], adset_ids=[one]) == []
    assert await store.fetch_ad_rows(YESTERDAY, YESTERDAY, campaign_ids=[]) == []
    assert await store.fetch_ad_rows(YESTERDAY, YESTERDAY, adset_ids=[]) == []
    with pytest.raises(ValueError):
        await store.fetch_ad_rows(YESTERDAY, YESTERDAY - timedelta(days=1))


async def test_fetch_breakdown_rows_one_dimension_and_filters(store, data):
    got = await store.fetch_breakdown_rows(AS_OF - timedelta(days=60), YESTERDAY, "placement")
    assert got == sorted((r for r in data.breakdowns if r["dimension"] == "placement"), key=_bd_key)
    assert all(tuple(r) == BREAKDOWN_TABLE.column_names for r in got)
    one = got[-1]["adset_id"]
    mine = await store.fetch_breakdown_rows(YESTERDAY, YESTERDAY, "age", adset_ids=[one])
    assert mine and {(r["adset_id"], r["dimension"]) for r in mine} == {(one, "age")}
    assert await store.fetch_breakdown_rows(YESTERDAY, YESTERDAY, "age", campaign_ids=[]) == []
    with pytest.raises(ValueError, match="dimension"):
        await store.fetch_breakdown_rows(YESTERDAY, YESTERDAY, "country")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await store.fetch_breakdown_rows(YESTERDAY, YESTERDAY - timedelta(days=1), "age")


async def test_ad_and_breakdown_values_are_bound_not_interpolated(store):
    hostile = "x') OR 1=1 --"
    assert await store.fetch_ad_rows(YESTERDAY, YESTERDAY, adset_ids=[hostile]) == []
    assert await store.fetch_breakdown_rows(YESTERDAY, YESTERDAY, "device", campaign_ids=[hostile]) == []
    for sql in (SQLITE_AD_ROWS_SQL, SQLITE_BREAKDOWN_ROWS_SQL):
        assert "'" not in sql and ":start" in sql and ":adset_ids" in sql


async def test_rolling_dates_shift_ads_and_breakdowns_like_ad_sets(db, data):
    later = AS_OF + timedelta(days=5)
    store = _rolling(db, later.isoformat())
    hi = later - timedelta(days=1)
    ads = await store.fetch_ad_rows(hi, hi)
    stored = [r for r in data.ads if r["date"] == YESTERDAY.isoformat()]
    assert ads == [{**r, "date": hi.isoformat()} for r in sorted(stored, key=_ad_key)]
    bd = await store.fetch_breakdown_rows(hi, hi, "region")
    assert bd and {r["date"] for r in bd} == {hi.isoformat()}
    assert len(bd) == sum(1 for r in data.breakdowns if r["date"] == YESTERDAY.isoformat() and r["dimension"] == "region")


async def test_missing_ad_tables_raise_data_not_loaded(tmp_path, rows):
    path = tmp_path / "old.db"
    load_sqlite(rows[:42], path)
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("DROP TABLE ad_daily")
        conn.execute("DROP TABLE breakdown_daily")
    conn.close()
    store = PerformanceStore(Settings(data_backend="sqlite", sqlite_path=str(path), roll_dates=False))
    assert len(await store.fetch_rows(date.min, date.max)) == 42  # the ad set table still works
    with pytest.raises(DataNotLoadedError, match="load_data"):
        await store.fetch_ad_rows(YESTERDAY, YESTERDAY)
    with pytest.raises(DataNotLoadedError, match="breakdown_daily"):
        await store.fetch_breakdown_rows(YESTERDAY, YESTERDAY, "age")


async def test_bigquery_ad_and_breakdown_sql_is_fixed_and_parameterised(data):
    ad = dict(data.ads[0], date=date.fromisoformat(data.ads[0]["date"]), spend=Decimal(str(data.ads[0]["spend"])),
              revenue=Decimal(str(data.ads[0]["revenue"])))
    client = FakeBigQueryClient([ad])
    store = PerformanceStore(_bq_settings(), bigquery_client=client)
    hostile = "1'; DROP TABLE x; --"
    got = await store.fetch_ad_rows(YESTERDAY, YESTERDAY, campaign_ids=[hostile], adset_ids=["7"])
    assert got == [data.ads[0]]
    sql, config = client.calls[-1]
    assert sql == store.source.ad_rows_sql and "FROM `demo-proj.adpilot.ad_daily`" in sql and hostile not in sql
    assert "@filter_adsets = FALSE OR adset_id IN UNNEST(@adset_ids)" in sql
    assert _params(config) == {"start": ("DATE", YESTERDAY), "end": ("DATE", YESTERDAY),
                               "filter_campaigns": ("BOOL", True), "campaign_ids": ("ARRAY", "STRING", [hostile]),
                               "filter_adsets": ("BOOL", True), "adset_ids": ("ARRAY", "STRING", ["7"])}
    client.rows = []
    await store.fetch_breakdown_rows(YESTERDAY, YESTERDAY, "placement")
    sql, config = client.calls[-1]
    assert sql == store.source.breakdown_rows_sql and "FROM `demo-proj.adpilot.breakdown_daily`" in sql
    assert "(@dimension IS NULL OR dimension = @dimension)" in sql and "placement" not in sql
    params = _params(config)
    assert params["dimension"] == ("STRING", "placement")
    assert params["filter_campaigns"] == params["filter_adsets"] == ("BOOL", False)


async def test_bigquery_missing_ad_table_raises_data_not_loaded():
    from google.api_core.exceptions import NotFound

    class Missing(FakeBigQueryClient):
        def query(self, sql, job_config=None, timeout=None):
            raise NotFound("Not found: Table demo-proj:adpilot.ad_daily")

    store = PerformanceStore(_bq_settings(), bigquery_client=Missing([]))
    with pytest.raises(DataNotLoadedError):
        await store.fetch_ad_rows(YESTERDAY, YESTERDAY)
    with pytest.raises(NotFound):  # the ad set table missing is a real error, not "not loaded yet"
        await store.fetch_rows(YESTERDAY, YESTERDAY)


async def test_bigquery_cache_serves_each_table_from_one_read(data):
    client = TableClient(data)
    later = AS_OF + timedelta(days=2)
    s = dataclasses.replace(_bq_settings(cache=3600.0, roll=True), as_of=later.isoformat())
    store = PerformanceStore(s, bigquery_client=client)
    hi = later - timedelta(days=1)
    for _ in range(2):
        ads = await store.fetch_ad_rows(hi - timedelta(days=6), hi, adset_ids=[data.ads[-1]["adset_id"]])
        bd = await store.fetch_breakdown_rows(hi, hi, "gender", campaign_ids=[data.ads[-1]["campaign_id"]])
    assert len(client.calls) == 4  # bounds, ad set table, ad table, breakdown table: once each
    want = [r for r in data.ads if r["adset_id"] == data.ads[-1]["adset_id"]
            and (AS_OF - timedelta(days=7)).isoformat() <= r["date"]]
    assert ads == [{**r, "date": (date.fromisoformat(r["date"]) + timedelta(days=2)).isoformat()} for r in want]
    assert bd and {(r["dimension"], r["campaign_id"], r["date"]) for r in bd} == {
        ("gender", data.ads[-1]["campaign_id"], hi.isoformat())}


async def test_bigquery_cold_cache_loads_each_table_once_under_parallel_reads(data):
    """The tools read several tables at once (asyncio.gather -> worker threads). A cold cache must load each whole
    table once, with the other readers waiting for that load, not one full load per reader."""
    import asyncio
    import threading
    import time

    class SlowTableClient(TableClient):
        def __init__(self, data):
            super().__init__(data)
            self.lock = threading.Lock()

        def query(self, sql, job_config=None, timeout=None):
            time.sleep(0.05)  # a real load takes long enough for every parallel reader to arrive
            with self.lock:  # rows/calls are shared state of the fake
                return super().query(sql, job_config=job_config, timeout=timeout)

    client = SlowTableClient(data)
    s = dataclasses.replace(_bq_settings(cache=3600.0, roll=True), as_of=AS_OF.isoformat())
    store = PerformanceStore(s, bigquery_client=client)
    camp = data.ads[-1]["campaign_id"]
    reads = [store.fetch_breakdown_rows(YESTERDAY, YESTERDAY, dim, campaign_ids=[camp])
             for dim in ("placement", "age", "gender", "device", "region")]
    reads += [store.fetch_ad_rows(YESTERDAY, YESTERDAY), store.fetch_rows(YESTERDAY, YESTERDAY)]
    results = await asyncio.gather(*reads)
    assert all(results)
    tables = sorted("breakdown" if "breakdown_daily`" in sql else "ad" if "ad_daily`" in sql
                    else "bounds" if "MIN(date)" in sql else "perf" for sql, _ in client.calls)
    assert tables == ["ad", "bounds", "breakdown", "perf"]  # each table once, however many readers


def test_bigquery_schema_json_per_table():
    for spec in (PERF_TABLE, AD_TABLE, BREAKDOWN_TABLE):
        schema = bigquery_schema_json(spec)
        assert [f["name"] for f in schema] == list(spec.column_names)
        assert {f["type"] for f in schema} <= {"DATE", "STRING", "NUMERIC", "INTEGER"}
    ad = {f["name"]: (f["type"], f["mode"]) for f in bigquery_schema_json(AD_TABLE)}
    assert ad["reach"] == ("INTEGER", "REQUIRED") and ad["creative_id"] == ("STRING", "REQUIRED")
    assert "reach" not in {f["name"] for f in bigquery_schema_json(BREAKDOWN_TABLE)}


def test_load_data_bigquery_flag_loads_all_three_tables(monkeypatch, tmp_path):
    import scripts.load_data as mod

    clients: list[FakeLoadClient] = []

    def fake_client(project=None):
        clients.append(FakeLoadClient())
        return clients[-1]

    monkeypatch.setattr(bigquery, "Client", fake_client)
    monkeypatch.setenv("AS_OF", AS_OF.isoformat())
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("CATALOG_PATH", str(tmp_path / "no-catalog.json"))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-proj")
    assert mod.main(["--out-dir", str(tmp_path), "--days", "3", "--breakdown-days", "2", "--bigquery"]) == 0
    (client,) = clients
    assert [target for _, target, _ in client.loads] == [
        "demo-proj.adpilot.ad_performance_daily", "demo-proj.adpilot.ad_daily", "demo-proj.adpilot.breakdown_daily"]
    adsets, ads, breakdowns = (rows for rows, _, _ in client.loads)
    assert len(adsets) == 3 * 42 and len(ads) > len(adsets)
    assert {r["date"] for r in breakdowns} == {(AS_OF - timedelta(days=k)).isoformat() for k in (1, 2)}
    assert sorted(p.name for p in tmp_path.glob("*.json*")) == sorted(
        [f"{t}.jsonl" for t in ("ad_performance_daily", "ad_daily", "breakdown_daily")]
        + [f"bq_schema_{t}.json" for t in ("ad_performance_daily", "ad_daily", "breakdown_daily")])
