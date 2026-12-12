"""Read-only access to the three daily tables: SQLite locally, BigQuery in the cloud.

There is no free-form SQL anywhere. Each backend has a few FIXED statements (rows of each table in a date range,
and the date bounds of the ad set table); every caller-supplied value travels as a bound query parameter.
Aggregation happens in Python (`adpilot.analytics`), so the SQL stays a trivial, portable SELECT ... WHERE date
BETWEEN ... .

Table names are not parameters (SQL cannot bind identifiers). They come from Settings, never from a user, and are
validated against a strict identifier pattern before they are put into a statement.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from adpilot.config import Settings
from adpilot.data.schema import (
    AD_TABLE,
    BREAKDOWN_TABLE,
    BREAKDOWN_VALUES,
    PERF_TABLE,
    AdRow,
    BreakdownRow,
    Dimension,
    PerfRow,
    TableSpec,
)

if TYPE_CHECKING:
    from google.cloud import bigquery

TableKind = Literal["perf", "ad", "breakdown"]
SPECS: dict[TableKind, TableSpec] = {"perf": PERF_TABLE, "ad": AD_TABLE, "breakdown": BREAKDOWN_TABLE}
_BQ_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]+$")
BQ_MIN_TIMEOUT_S = 30.0  # a whole-table read can take a while; never wait less than this


def _select_list(spec: TableSpec) -> str:
    """The table's columns, in schema order, for a SELECT or INSERT."""
    return ", ".join(spec.column_names)


SQLITE_ROWS_SQL = (
    f"SELECT {_select_list(PERF_TABLE)} FROM {PERF_TABLE.name} "
    "WHERE date BETWEEN :start AND :end "
    "AND (:platform IS NULL OR platform = :platform) "
    "AND (:campaign_ids IS NULL OR campaign_id IN (SELECT value FROM json_each(:campaign_ids))) "
    f"ORDER BY {PERF_TABLE.order_by}"
)
SQLITE_BOUNDS_SQL = f"SELECT MIN(date), MAX(date) FROM {PERF_TABLE.name}"
_SQLITE_ID_FILTERS = (
    "AND (:campaign_ids IS NULL OR campaign_id IN (SELECT value FROM json_each(:campaign_ids))) "
    "AND (:adset_ids IS NULL OR adset_id IN (SELECT value FROM json_each(:adset_ids))) "
)
SQLITE_AD_ROWS_SQL = (
    f"SELECT {_select_list(AD_TABLE)} FROM {AD_TABLE.name} WHERE date BETWEEN :start AND :end "
    f"{_SQLITE_ID_FILTERS}ORDER BY {AD_TABLE.order_by}"
)
SQLITE_BREAKDOWN_ROWS_SQL = (
    f"SELECT {_select_list(BREAKDOWN_TABLE)} FROM {BREAKDOWN_TABLE.name} WHERE date BETWEEN :start AND :end "
    f"AND (:dimension IS NULL OR dimension = :dimension) {_SQLITE_ID_FILTERS}ORDER BY {BREAKDOWN_TABLE.order_by}"
)


class DataNotLoadedError(RuntimeError):
    """The ad or breakdown table does not exist yet (an older load): the ad set table alone still works."""


def _not_loaded(table: str) -> DataNotLoadedError:
    """The error for a missing ad or breakdown table, telling the operator how to fix it."""
    return DataNotLoadedError(f"ad-level data is not loaded (no {table} table); run scripts/load_data.py")


class RowSource(Protocol):
    """A blocking backend. PerformanceStore runs its methods in a worker thread."""

    def select_rows(self, start: date, end: date, platform: str | None,
                    campaign_ids: list[str] | None) -> list[PerfRow]: ...

    def select_ad_rows(self, start: date, end: date, campaign_ids: list[str] | None,
                       adset_ids: list[str] | None) -> list[AdRow]: ...

    def select_breakdown_rows(self, start: date, end: date, dimension: str | None, campaign_ids: list[str] | None,
                              adset_ids: list[str] | None) -> list[BreakdownRow]: ...

    def select_bounds(self) -> tuple[date, date] | None: ...


def _normalise(record: Mapping[str, Any], spec: TableSpec = PERF_TABLE) -> dict[str, Any]:
    """One result row as the generator wrote it: ISO date string, float money (BigQuery NUMERIC is Decimal), int
    counts."""
    row: dict[str, Any] = {c.name: record[c.name] for c in spec.columns}
    if isinstance(row["date"], date):
        row["date"] = row["date"].isoformat()
    for c in spec.columns:
        if c.bq_type == "NUMERIC" and isinstance(row[c.name], Decimal):
            row[c.name] = float(row[c.name])
        elif c.bq_type == "INTEGER":
            row[c.name] = int(row[c.name])
    return row


def _json_ids(ids: list[str] | None) -> str | None:
    """An id list as one JSON text parameter (SQLite's json_each reads it); None means "no filter"."""
    return None if ids is None else json.dumps([str(i) for i in ids])


# ---------------------------------------------------------------- SQLite


class SqliteSource:
    """Reads the SQLite file in read-only mode (`mode=ro` URI plus `PRAGMA query_only`)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()

    def _connect(self) -> sqlite3.Connection:
        """A read-only connection; a missing file is reported with the command that creates it."""
        if not self.path.is_file():
            raise FileNotFoundError(f"performance database not found at {self.path}; run scripts/load_data.py first")
        conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn

    def _query(self, sql: str, params: dict[str, Any], spec: TableSpec) -> list[Any]:
        """Run one fixed statement and normalise its rows."""
        conn = self._connect()
        try:
            return [_normalise(r, spec) for r in conn.execute(sql, params)]
        except sqlite3.OperationalError as e:
            if spec is not PERF_TABLE and "no such table" in str(e):
                raise _not_loaded(spec.name) from e
            raise
        finally:
            conn.close()

    def select_rows(self, start: date, end: date, platform: str | None,
                    campaign_ids: list[str] | None) -> list[PerfRow]:
        """Rows with start <= date <= end, optionally filtered by platform and campaign ids."""
        params = {"start": start.isoformat(), "end": end.isoformat(), "platform": platform,
                  "campaign_ids": _json_ids(campaign_ids)}
        return self._query(SQLITE_ROWS_SQL, params, PERF_TABLE)

    def select_ad_rows(self, start: date, end: date, campaign_ids: list[str] | None,
                       adset_ids: list[str] | None) -> list[AdRow]:
        """Ad rows with start <= date <= end, optionally filtered by campaign and ad set ids."""
        params = {"start": start.isoformat(), "end": end.isoformat(), "campaign_ids": _json_ids(campaign_ids),
                  "adset_ids": _json_ids(adset_ids)}
        return self._query(SQLITE_AD_ROWS_SQL, params, AD_TABLE)

    def select_breakdown_rows(self, start: date, end: date, dimension: str | None, campaign_ids: list[str] | None,
                              adset_ids: list[str] | None) -> list[BreakdownRow]:
        """Breakdown rows with start <= date <= end, for one dimension (None: all), optionally filtered by ids."""
        params = {"start": start.isoformat(), "end": end.isoformat(), "dimension": dimension,
                  "campaign_ids": _json_ids(campaign_ids), "adset_ids": _json_ids(adset_ids)}
        return self._query(SQLITE_BREAKDOWN_ROWS_SQL, params, BREAKDOWN_TABLE)

    def select_bounds(self) -> tuple[date, date] | None:
        """(first date, last date) in the ad set table, or None when it is empty."""
        conn = self._connect()
        try:
            lo, hi = conn.execute(SQLITE_BOUNDS_SQL).fetchone()
        finally:
            conn.close()
        return None if lo is None else (date.fromisoformat(lo), date.fromisoformat(hi))


def _create_table(conn: sqlite3.Connection, spec: TableSpec, rows: Iterable[Mapping[str, Any]]) -> int:
    """Create one table with its key and indexes and insert the rows; returns how many were written."""
    column_defs = ", ".join(f"{c.name} {c.sqlite_type}{' NOT NULL' if c.required else ''}" for c in spec.columns)
    conn.execute(f"CREATE TABLE {spec.name} ({column_defs}, PRIMARY KEY ({', '.join(spec.primary_key)}))")
    for cols in spec.indexes:
        conn.execute(f"CREATE INDEX idx_{spec.name}_{'_'.join(cols)} ON {spec.name} ({', '.join(cols)})")
    placeholders = ", ".join(f":{name}" for name in spec.column_names)
    sql = f"INSERT INTO {spec.name} ({_select_list(spec)}) VALUES ({placeholders})"
    return conn.executemany(sql, rows).rowcount


def load_sqlite(rows: Iterable[PerfRow], path: str | Path, ad_rows: Iterable[AdRow] = (),
                breakdown_rows: Iterable[BreakdownRow] = ()) -> int:
    """(Re)create all three tables at `path` (empty when not given). Returns the number of ad set rows written.

    The file is built next to the target and moved into place atomically, so a reader never sees a half-written
    table, or tables from two different loads. This is the only writer; the app itself opens the file read-only.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    try:
        with conn:
            count = _create_table(conn, PERF_TABLE, rows)
            _create_table(conn, AD_TABLE, ad_rows)
            _create_table(conn, BREAKDOWN_TABLE, breakdown_rows)
    finally:
        conn.close()
    os.replace(tmp, target)
    return count


# ---------------------------------------------------------------- BigQuery


def bigquery_table_id(project: str, dataset: str, table: str) -> str:
    """`project.dataset.table`, after checking each part is a plain identifier (no quoting or injection)."""
    for label, part in (("project", project), ("dataset", dataset), ("table", table)):
        if not _BQ_IDENTIFIER.match(part or ""):
            raise ValueError(f"invalid BigQuery {label} name: {part!r}")
    return f"{project}.{dataset}.{table}"


def bigquery_table_ids(settings: Settings, project: str) -> dict[TableKind, str]:
    """{perf, ad, breakdown: validated table id} from the settings."""
    names = {"perf": settings.bq_table, "ad": settings.bq_ad_table, "breakdown": settings.bq_breakdown_table}
    return {kind: bigquery_table_id(project, settings.bq_dataset, name) for kind, name in names.items()}  # type: ignore[misc]


_BQ_ID_FILTERS = ("AND (@filter_campaigns = FALSE OR campaign_id IN UNNEST(@campaign_ids)) "
                  "AND (@filter_adsets = FALSE OR adset_id IN UNNEST(@adset_ids)) ")


class BigQuerySource:
    """Reads the tables with fixed, parameterised GoogleSQL statements.

    `client` is a `google.cloud.bigquery.Client` (or a test double with the same `query()` method). `table_ids` maps
    perf, ad and breakdown to full table ids.
    """

    def __init__(self, client: bigquery.Client, table_ids: Mapping[str, str], *, timeout_s: float = 30.0) -> None:
        self.client = client
        self.table_ids = dict(table_ids)
        self.timeout_s = timeout_s
        perf, ad, bd = (self.table_ids[k] for k in ("perf", "ad", "breakdown"))
        self.rows_sql = (
            f"SELECT {_select_list(PERF_TABLE)} FROM `{perf}` "
            "WHERE date BETWEEN @start AND @end "
            "AND (@platform IS NULL OR platform = @platform) "
            "AND (@filter_campaigns = FALSE OR campaign_id IN UNNEST(@campaign_ids)) "
            f"ORDER BY {PERF_TABLE.order_by}"
        )
        self.bounds_sql = f"SELECT MIN(date) AS min_date, MAX(date) AS max_date FROM `{perf}`"
        self.ad_rows_sql = (f"SELECT {_select_list(AD_TABLE)} FROM `{ad}` WHERE date BETWEEN @start AND @end "
                            f"{_BQ_ID_FILTERS}ORDER BY {AD_TABLE.order_by}")
        self.breakdown_rows_sql = (
            f"SELECT {_select_list(BREAKDOWN_TABLE)} FROM `{bd}` WHERE date BETWEEN @start AND @end "
            f"AND (@dimension IS NULL OR dimension = @dimension) {_BQ_ID_FILTERS}ORDER BY {BREAKDOWN_TABLE.order_by}"
        )

    def _run(self, sql: str, params: list[Any], spec: TableSpec = PERF_TABLE) -> list[Any]:
        """Run one fixed statement; a missing ad or breakdown table becomes DataNotLoadedError."""
        from google.api_core.exceptions import NotFound
        from google.cloud import bigquery

        config = bigquery.QueryJobConfig(query_parameters=params, labels={"app": "adpilot", "kind": "read"})
        try:
            job = self.client.query(sql, job_config=config, timeout=self.timeout_s)
            return list(job.result(timeout=self.timeout_s))
        except NotFound as e:
            if spec is PERF_TABLE:
                raise
            raise _not_loaded(spec.name) from e

    @staticmethod
    def _range_and_ids(start: date, end: date, campaign_ids: list[str] | None,
                       adset_ids: list[str] | None) -> list[Any]:
        from google.cloud import bigquery

        return [
            bigquery.ScalarQueryParameter("start", "DATE", start),
            bigquery.ScalarQueryParameter("end", "DATE", end),
            bigquery.ScalarQueryParameter("filter_campaigns", "BOOL", campaign_ids is not None),
            bigquery.ArrayQueryParameter("campaign_ids", "STRING", [str(c) for c in campaign_ids or []]),
            bigquery.ScalarQueryParameter("filter_adsets", "BOOL", adset_ids is not None),
            bigquery.ArrayQueryParameter("adset_ids", "STRING", [str(a) for a in adset_ids or []]),
        ]

    def select_rows(self, start: date, end: date, platform: str | None,
                    campaign_ids: list[str] | None) -> list[PerfRow]:
        """Rows with start <= date <= end, optionally filtered by platform and campaign ids."""
        from google.cloud import bigquery

        params = [
            bigquery.ScalarQueryParameter("start", "DATE", start),
            bigquery.ScalarQueryParameter("end", "DATE", end),
            bigquery.ScalarQueryParameter("platform", "STRING", platform),
            bigquery.ScalarQueryParameter("filter_campaigns", "BOOL", campaign_ids is not None),
            bigquery.ArrayQueryParameter("campaign_ids", "STRING", [str(c) for c in campaign_ids or []]),
        ]
        return [_normalise(dict(r.items())) for r in self._run(self.rows_sql, params)]  # type: ignore[misc]

    def select_ad_rows(self, start: date, end: date, campaign_ids: list[str] | None,
                       adset_ids: list[str] | None) -> list[AdRow]:
        """Ad rows with start <= date <= end, optionally filtered by campaign and ad set ids."""
        params = self._range_and_ids(start, end, campaign_ids, adset_ids)
        return [_normalise(dict(r.items()), AD_TABLE) for r in self._run(self.ad_rows_sql, params, AD_TABLE)]  # type: ignore[misc]

    def select_breakdown_rows(self, start: date, end: date, dimension: str | None, campaign_ids: list[str] | None,
                              adset_ids: list[str] | None) -> list[BreakdownRow]:
        """Breakdown rows with start <= date <= end, for one dimension (None: all), optionally filtered by ids."""
        from google.cloud import bigquery

        params = [bigquery.ScalarQueryParameter("dimension", "STRING", dimension),
                  *self._range_and_ids(start, end, campaign_ids, adset_ids)]
        rows = self._run(self.breakdown_rows_sql, params, BREAKDOWN_TABLE)
        return [_normalise(dict(r.items()), BREAKDOWN_TABLE) for r in rows]  # type: ignore[misc]

    def select_bounds(self) -> tuple[date, date] | None:
        """(first date, last date) in the ad set table, or None when it is empty."""
        rows = self._run(self.bounds_sql, [])
        lo, hi = rows[0]["min_date"], rows[0]["max_date"]
        return None if lo is None else (lo, hi)


# ---------------------------------------------------------------- the store


class _Filter:
    """An in-memory WHERE: the same conditions the fixed SQL applies, for rows served from the cache."""

    def __init__(self, start: date, end: date, **eq: Any) -> None:
        self.lo, self.hi = start.isoformat(), end.isoformat()
        self.eq = {k: v for k, v in eq.items() if v is not None}
        self.ids = {k: {str(i) for i in v} for k, v in eq.items() if isinstance(v, list)}

    def __call__(self, r: Mapping[str, Any]) -> bool:
        if not self.lo <= r["date"] <= self.hi:
            return False
        return all(str(r[k]) in self.ids[k] if k in self.ids else r[k] == v for k, v in self.eq.items())


class PerformanceStore:
    """Async, read-only access to the three tables. Blocking I/O runs in a worker thread.

    Rolling dates: the data is loaded once, but the app always shows it as if its last day were yesterday. Every
    date is moved forward by `shift` = (today - 1 day) - (last date in the ad set table), so the demo keeps working on
    every later day without reloading, and the dates it shows are real calendar dates. A query for start..end
    reads start-shift..end-shift and moves each row's date forward by shift; the same shift applies to all three
    tables. With AS_OF set to the load day, or ROLL_DATES=0, the shift is 0 and the stored dates are used as they are.

    The backend follows `settings.data_backend`: "sqlite" reads `settings.sqlite_path`; "bigquery" reads
    `{gcp_project}.{bq_dataset}.{bq_table | bq_ad_table | bq_breakdown_table}` (project defaults to the client's).
    `bigquery_client` replaces the default `google.cloud.bigquery.Client` (tests inject a fake one).
    """

    def __init__(self, settings: Settings, *, bigquery_client: bigquery.Client | None = None) -> None:
        self.source: RowSource
        if settings.data_backend == "sqlite":
            self.source = SqliteSource(settings.sqlite_path)
        elif settings.data_backend == "bigquery":
            if bigquery_client is None:
                from google.cloud import bigquery

                bigquery_client = bigquery.Client(project=settings.gcp_project or None)
            project = settings.gcp_project or bigquery_client.project
            self.source = BigQuerySource(bigquery_client, bigquery_table_ids(settings, project),
                                         timeout_s=max(settings.http_timeout_s, BQ_MIN_TIMEOUT_S))
        else:
            raise ValueError(f"unknown DATA_BACKEND {settings.data_backend!r}; use 'sqlite' or 'bigquery'")
        self._settings = settings
        self._raw_bounds: tuple[date, date] | None = None
        self._raw_bounds_at = float("-inf")
        # BigQuery only: the tables are small and loaded once, so each is kept whole in memory for
        # settings.bq_cache_s and each question is answered without a BigQuery round trip (about 1-1.5 s).
        # After scripts/load_data.py runs again, a running instance serves the old tables until the cache expires
        # (BQ_CACHE_S, default 1 hour): redeploy, or set BQ_CACHE_S=0, to see a reload at once. Each table expires
        # on its own clock, so for a short while after a reload the tables may come from different load runs.
        self._cache_s = settings.bq_cache_s if isinstance(self.source, BigQuerySource) else 0.0
        self._cache: dict[TableKind, tuple[list[dict[str, Any]], float]] = {}  # kind -> (whole table, loaded at)
        # One load per table at a time: the tools read several tables in parallel (worker threads), and without this
        # a cold or expired cache made each of them load the same whole table again.
        self._load_locks: dict[TableKind, threading.Lock] = {kind: threading.Lock() for kind in SPECS}

    # -------------------------------------------------- the BigQuery cache

    def _load_whole(self, kind: TableKind) -> list[dict[str, Any]]:
        """Read one whole table from the backend (the ad set table also refreshes the date bounds)."""
        if kind == "ad":
            return self.source.select_ad_rows(date.min, date.max, None, None)  # type: ignore[return-value]
        if kind == "breakdown":
            return self.source.select_breakdown_rows(date.min, date.max, None, None, None)  # type: ignore[return-value]
        bounds = self.source.select_bounds()
        rows = [] if bounds is None else self.source.select_rows(bounds[0], bounds[1], None, None)
        # bounds first, rows last: another thread that sees the new rows also sees their bounds
        self._raw_bounds, self._raw_bounds_at = bounds, time.monotonic()
        return rows  # type: ignore[return-value]

    def _fresh(self, hit: tuple[list[dict[str, Any]], float] | None) -> bool:
        """A cached table that has not expired."""
        return hit is not None and time.monotonic() - hit[1] <= self._cache_s

    def _cached(self, kind: TableKind) -> list[dict[str, Any]]:
        """The whole table from memory, loading it first when it is missing or expired. Concurrent callers of a cold
        table wait for the one load in progress and reuse it."""
        hit = self._cache.get(kind)
        if not self._fresh(hit):
            with self._load_locks[kind]:
                hit = self._cache.get(kind)  # another thread may have loaded it while this one waited
                if not self._fresh(hit):
                    rows = self._load_whole(kind)
                    hit = self._cache[kind] = (rows, time.monotonic())
        return hit[0]

    def _select(self, kind: TableKind, start: date, end: date, read: Callable[[], list[Any]],
                **eq: Any) -> list[dict[str, Any]]:
        """`read()` straight from the backend, or the same rows filtered from the cache (as copies: the caller may
        move their dates)."""
        if self._cache_s <= 0:
            return read()
        keep = _Filter(start, end, **eq)
        return [dict(r) for r in self._cached(kind) if keep(r)]

    async def warm(self) -> None:
        """Fill the BigQuery cache in the background at start-up, so the first question is fast too."""
        if self._cache_s <= 0:
            return
        for kind in SPECS:
            try:
                await asyncio.to_thread(self._cached, kind)
            except Exception:  # best effort: the first question will try again
                self._cache.pop(kind, None)

    # -------------------------------------------------- rolling dates

    _BOUNDS_TTL_S = 300.0  # the table changes only when scripts/load_data.py runs again

    def _bounds_cached(self) -> tuple[date, date] | None:
        """The stored (unshifted) date bounds of the ad set table, re-read at most every _BOUNDS_TTL_S."""
        if self._cache_s > 0:  # bounds and rows come from the same read, so the shift always matches the rows
            self._cached("perf")
            return self._raw_bounds
        if time.monotonic() - self._raw_bounds_at > self._BOUNDS_TTL_S:
            self._raw_bounds = self.source.select_bounds()
            self._raw_bounds_at = time.monotonic()
        return self._raw_bounds

    def _shift(self) -> tuple[timedelta, tuple[date, date] | None]:
        """Days to move the stored dates forward so the last one is yesterday (0 when ROLL_DATES is off)."""
        if not self._settings.roll_dates:
            return timedelta(0), None
        bounds = self._bounds_cached()
        if bounds is None:
            return timedelta(0), None
        return (self._settings.as_of_date() - timedelta(days=1)) - bounds[1], bounds

    def _shifted(self, read: Callable[[date, date], list[dict[str, Any]]], start: date,
                 end: date) -> list[dict[str, Any]]:
        """`read(start - shift, end - shift)` with each row's date moved forward by the shift."""
        shift, _ = self._shift()
        rows = read(start - shift, end - shift)
        if shift:
            for r in rows:
                r["date"] = (date.fromisoformat(r["date"]) + shift).isoformat()
        return rows

    def _bounds_shifted(self) -> tuple[date, date] | None:
        """The date bounds as the app shows them (moved forward by the rolling-date shift)."""
        if not self._settings.roll_dates:
            return self.source.select_bounds()
        shift, bounds = self._shift()
        return None if bounds is None else (bounds[0] + shift, bounds[1] + shift)

    # -------------------------------------------------- public API

    def _perf(self, start: date, end: date, platform: str | None, campaign_ids: list[str] | None) -> list[Any]:
        return self._select("perf", start, end, lambda: self.source.select_rows(start, end, platform, campaign_ids),
                            platform=platform, campaign_id=campaign_ids)

    def _ads(self, start: date, end: date, campaign_ids: list[str] | None, adset_ids: list[str] | None) -> list[Any]:
        return self._select("ad", start, end, lambda: self.source.select_ad_rows(start, end, campaign_ids, adset_ids),
                            campaign_id=campaign_ids, adset_id=adset_ids)

    def _breakdowns(self, start: date, end: date, dimension: str, campaign_ids: list[str] | None,
                    adset_ids: list[str] | None) -> list[Any]:
        def read() -> list[Any]:
            return self.source.select_breakdown_rows(start, end, dimension, campaign_ids, adset_ids)

        return self._select("breakdown", start, end, read, dimension=dimension, campaign_id=campaign_ids,
                            adset_id=adset_ids)

    async def fetch_rows(
        self, start: date, end: date, platform: str | None = None, campaign_ids: list[str] | None = None
    ) -> list[PerfRow]:
        """Ad set rows for start..end inclusive, ordered by date, platform, campaign, ad set.

        `platform` ("meta") and `campaign_ids` narrow the result; an empty `campaign_ids` list
        matches nothing.
        """
        if start > end:
            raise ValueError(f"start {start} is after end {end}")
        if campaign_ids is not None and not campaign_ids:
            return []
        return await asyncio.to_thread(
            self._shifted, lambda s, e: self._perf(s, e, platform, campaign_ids), start, end)

    async def fetch_ad_rows(self, start: date, end: date, campaign_ids: list[str] | None = None,
                            adset_ids: list[str] | None = None) -> list[AdRow]:
        """Ad rows for start..end inclusive, ordered by date, campaign, ad set, ad; an empty id list matches nothing.

        Raises DataNotLoadedError when the ad table has not been loaded.
        """
        if start > end:
            raise ValueError(f"start {start} is after end {end}")
        if campaign_ids == [] or adset_ids == []:
            return []
        return await asyncio.to_thread(self._shifted, lambda s, e: self._ads(s, e, campaign_ids, adset_ids),
                                       start, end)

    async def fetch_breakdown_rows(self, start: date, end: date, dimension: Dimension,
                                   campaign_ids: list[str] | None = None,
                                   adset_ids: list[str] | None = None) -> list[BreakdownRow]:
        """One dimension's rows for start..end inclusive, ordered by date, campaign, ad set, dimension, value.

        Breakdowns cover only the last few weeks (simulate.BREAKDOWN_DAYS). Raises ValueError for an unknown
        dimension and DataNotLoadedError when the breakdown table has not been loaded.
        """
        if start > end:
            raise ValueError(f"start {start} is after end {end}")
        if dimension not in BREAKDOWN_VALUES:
            raise ValueError(f"unknown dimension {dimension!r}; use one of {', '.join(BREAKDOWN_VALUES)}")
        if campaign_ids == [] or adset_ids == []:
            return []
        return await asyncio.to_thread(
            self._shifted, lambda s, e: self._breakdowns(s, e, dimension, campaign_ids, adset_ids), start, end)

    async def date_bounds(self) -> tuple[date, date] | None:
        """(first date, last date) with ad set data, or None when the table is empty."""
        return await asyncio.to_thread(self._bounds_shifted)
