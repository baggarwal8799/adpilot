"""Read-only access to the daily performance table: SQLite locally, BigQuery in the cloud.

There is no free-form SQL anywhere. Each backend has exactly two FIXED statements (rows in a date range, and
the date bounds); every caller-supplied value travels as a bound query parameter. Aggregation happens in
Python (`adpilot.analytics`), so the SQL stays a trivial, portable SELECT ... WHERE date BETWEEN ... .

The table name is not a parameter (SQL cannot bind identifiers). It comes from Settings, never from a user, and
is validated against a strict identifier pattern before it is put into the statement.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from adpilot.config import Settings
from adpilot.data.schema import COLUMN_NAMES, COLUMNS, COUNT_COLUMNS, MONEY_COLUMNS, TABLE_NAME, PerfRow

if TYPE_CHECKING:
    from google.cloud import bigquery

_SELECT_LIST = ", ".join(COLUMN_NAMES)
_ORDER_BY = "date, platform, campaign_id, adset_id"
_BQ_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]+$")

SQLITE_ROWS_SQL = (
    f"SELECT {_SELECT_LIST} FROM {TABLE_NAME} "
    "WHERE date BETWEEN :start AND :end "
    "AND (:platform IS NULL OR platform = :platform) "
    "AND (:campaign_ids IS NULL OR campaign_id IN (SELECT value FROM json_each(:campaign_ids))) "
    f"ORDER BY {_ORDER_BY}"
)
SQLITE_BOUNDS_SQL = f"SELECT MIN(date), MAX(date) FROM {TABLE_NAME}"


class RowSource(Protocol):
    """A blocking backend. PerformanceStore runs its methods in a worker thread."""

    def select_rows(self, start: date, end: date, platform: str | None, campaign_ids: list[str] | None) -> list[PerfRow]: ...

    def select_bounds(self) -> tuple[date, date] | None: ...


def _normalise(record: Mapping[str, Any]) -> PerfRow:
    """One result row as a plain PerfRow: ISO date string, float money (BigQuery NUMERIC is Decimal), int counts."""
    row: dict[str, Any] = {name: record[name] for name in COLUMN_NAMES}
    if isinstance(row["date"], date):
        row["date"] = row["date"].isoformat()
    for name in MONEY_COLUMNS:
        row[name] = float(row[name]) if isinstance(row[name], Decimal) else row[name]
    for name in COUNT_COLUMNS:
        row[name] = int(row[name])
    return row  # type: ignore[return-value]


# ---------------------------------------------------------------- SQLite


class SqliteSource:
    """Reads the SQLite file in read-only mode (`mode=ro` URI plus `PRAGMA query_only`)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()

    def _connect(self) -> sqlite3.Connection:
        if not self.path.is_file():
            raise FileNotFoundError(f"performance database not found at {self.path}; run scripts/load_data.py first")
        conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn

    def select_rows(self, start: date, end: date, platform: str | None, campaign_ids: list[str] | None) -> list[PerfRow]:
        """Rows with start <= date <= end, optionally filtered by platform and campaign ids."""
        params = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "platform": platform,
            "campaign_ids": None if campaign_ids is None else json.dumps([str(c) for c in campaign_ids]),
        }
        conn = self._connect()
        try:
            return [_normalise(r) for r in conn.execute(SQLITE_ROWS_SQL, params)]
        finally:
            conn.close()

    def select_bounds(self) -> tuple[date, date] | None:
        """(first date, last date) in the table, or None when it is empty."""
        conn = self._connect()
        try:
            lo, hi = conn.execute(SQLITE_BOUNDS_SQL).fetchone()
        finally:
            conn.close()
        return None if lo is None else (date.fromisoformat(lo), date.fromisoformat(hi))


def load_sqlite(rows: Iterable[PerfRow], path: str | Path) -> int:
    """(Re)create the SQLite performance table at `path` with `rows`. Returns the number of rows written.

    The file is built next to the target and moved into place atomically, so a reader never sees a half-written
    table. This is the only writer; the app itself opens the file read-only.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)
    column_defs = ", ".join(f"{c.name} {c.sqlite_type}{' NOT NULL' if c.required else ''}" for c in COLUMNS)
    placeholders = ", ".join(f":{name}" for name in COLUMN_NAMES)
    conn = sqlite3.connect(tmp)
    try:
        with conn:
            conn.execute(f"CREATE TABLE {TABLE_NAME} ({column_defs}, PRIMARY KEY (date, platform, adset_id))")
            conn.execute(f"CREATE INDEX idx_{TABLE_NAME}_campaign ON {TABLE_NAME} (campaign_id, date)")
            count = conn.executemany(f"INSERT INTO {TABLE_NAME} ({_SELECT_LIST}) VALUES ({placeholders})", rows).rowcount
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


class BigQuerySource:
    """Reads the table with two fixed, parameterised GoogleSQL statements.

    `client` is a `google.cloud.bigquery.Client` (or a test double with the same `query()` method).
    """

    def __init__(self, client: "bigquery.Client", table_id: str, *, timeout_s: float = 30.0) -> None:
        self.client = client
        self.table_id = table_id
        self.timeout_s = timeout_s
        self.rows_sql = (
            f"SELECT {_SELECT_LIST} FROM `{table_id}` "
            "WHERE date BETWEEN @start AND @end "
            "AND (@platform IS NULL OR platform = @platform) "
            "AND (@filter_campaigns = FALSE OR campaign_id IN UNNEST(@campaign_ids)) "
            f"ORDER BY {_ORDER_BY}"
        )
        self.bounds_sql = f"SELECT MIN(date) AS min_date, MAX(date) AS max_date FROM `{table_id}`"

    def _run(self, sql: str, params: list[Any]) -> list[Any]:
        from google.cloud import bigquery

        config = bigquery.QueryJobConfig(query_parameters=params, labels={"app": "adpilot", "kind": "read"})
        job = self.client.query(sql, job_config=config, timeout=self.timeout_s)
        return list(job.result(timeout=self.timeout_s))

    def select_rows(self, start: date, end: date, platform: str | None, campaign_ids: list[str] | None) -> list[PerfRow]:
        """Rows with start <= date <= end, optionally filtered by platform and campaign ids."""
        from google.cloud import bigquery

        params = [
            bigquery.ScalarQueryParameter("start", "DATE", start),
            bigquery.ScalarQueryParameter("end", "DATE", end),
            bigquery.ScalarQueryParameter("platform", "STRING", platform),
            bigquery.ScalarQueryParameter("filter_campaigns", "BOOL", campaign_ids is not None),
            bigquery.ArrayQueryParameter("campaign_ids", "STRING", [str(c) for c in campaign_ids or []]),
        ]
        return [_normalise(dict(r.items())) for r in self._run(self.rows_sql, params)]

    def select_bounds(self) -> tuple[date, date] | None:
        """(first date, last date) in the table, or None when it is empty."""
        rows = self._run(self.bounds_sql, [])
        lo, hi = rows[0]["min_date"], rows[0]["max_date"]
        return None if lo is None else (lo, hi)


# ---------------------------------------------------------------- the store


class PerformanceStore:
    """Async, read-only access to the performance table. Blocking I/O runs in a worker thread.

    Rolling dates: the data is loaded once, but the app always shows it as if its last day were yesterday. Every
    date is moved forward by `shift` = (today - 1 day) - (last date in the table), so the demo keeps working on
    every later day without reloading, and the dates it shows are real calendar dates. A query for start..end
    reads start-shift..end-shift and moves each row's date forward by shift. With AS_OF set to the load day, or
    ROLL_DATES=0, the shift is 0 and the stored dates are used as they are.

    The backend follows `settings.data_backend`: "sqlite" reads `settings.sqlite_path`; "bigquery" reads
    `{gcp_project}.{bq_dataset}.{bq_table}` (project defaults to the client's). `bigquery_client` replaces the
    default `google.cloud.bigquery.Client` (tests inject a fake one).
    """

    def __init__(self, settings: Settings, *, bigquery_client: "bigquery.Client | None" = None) -> None:
        self.source: RowSource
        if settings.data_backend == "sqlite":
            self.source = SqliteSource(settings.sqlite_path)
        elif settings.data_backend == "bigquery":
            if bigquery_client is None:
                from google.cloud import bigquery

                bigquery_client = bigquery.Client(project=settings.gcp_project or None)
            project = settings.gcp_project or bigquery_client.project
            table_id = bigquery_table_id(project, settings.bq_dataset, settings.bq_table)
            self.source = BigQuerySource(bigquery_client, table_id, timeout_s=max(settings.http_timeout_s, 30.0))
        else:
            raise ValueError(f"unknown DATA_BACKEND {settings.data_backend!r}; use 'sqlite' or 'bigquery'")
        self._settings = settings
        # Rows of a platform that is switched off (Google Ads in the Meta-only demo) are left out of every answer.
        self._platforms = {"meta"} | ({"google_ads"} if settings.google_ads_enabled else set())
        self._raw_bounds: tuple[date, date] | None = None
        self._raw_bounds_at = float("-inf")
        # BigQuery only: the table is small and loaded once, so the whole of it is kept in memory for
        # settings.bq_cache_s and each question is answered without a BigQuery round trip (about 1-1.5 s).
        # After scripts/load_data.py runs again, a running instance serves the old table until the cache expires
        # (BQ_CACHE_S, default 1 hour): redeploy, or set BQ_CACHE_S=0, to see a reload at once.
        self._cache_s = settings.bq_cache_s if isinstance(self.source, BigQuerySource) else 0.0
        self._rows: list[PerfRow] | None = None
        self._rows_at = float("-inf")

    def _select(self, start: date, end: date, platform: str | None, campaign_ids: list[str] | None) -> list[PerfRow]:
        if self._cache_s <= 0:
            return self.source.select_rows(start, end, platform, campaign_ids)
        if self._rows is None or time.monotonic() - self._rows_at > self._cache_s:
            bounds = self.source.select_bounds()
            new_rows = [] if bounds is None else self.source.select_rows(bounds[0], bounds[1], None, None)
            now = time.monotonic()
            # bounds first, rows last: another thread that sees the new rows also sees their bounds
            self._raw_bounds, self._raw_bounds_at = bounds, now
            self._rows_at = now
            self._rows = new_rows
        lo, hi = start.isoformat(), end.isoformat()
        ids = None if campaign_ids is None else {str(c) for c in campaign_ids}
        return [dict(r) for r in self._rows  # type: ignore[misc]  (copies: the caller may move the dates)
                if lo <= r["date"] <= hi and (platform is None or r["platform"] == platform)
                and (ids is None or str(r["campaign_id"]) in ids)]

    async def warm(self) -> None:
        """Fill the BigQuery cache in the background at start-up, so the first question is fast too."""
        if self._cache_s > 0:
            try:
                await asyncio.to_thread(self._select, date.min, date.min, None, None)
            except Exception:  # noqa: BLE001  (best effort: the first question will try again)
                self._rows = None

    _BOUNDS_TTL_S = 300.0  # the table changes only when scripts/load_data.py runs again

    def _bounds_cached(self) -> tuple[date, date] | None:
        if self._cache_s > 0:  # bounds and rows come from the same read, so the shift always matches the rows
            if self._rows is None or time.monotonic() - self._rows_at > self._cache_s:
                self._select(date.min, date.min, None, None)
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

    def _select_shifted(self, start: date, end: date, platform: str | None,
                        campaign_ids: list[str] | None) -> list[PerfRow]:
        shift, _ = self._shift()
        if not shift:
            return self._select(start, end, platform, campaign_ids)
        rows = self._select(start - shift, end - shift, platform, campaign_ids)
        for r in rows:
            r["date"] = (date.fromisoformat(r["date"]) + shift).isoformat()
        return rows

    def _bounds_shifted(self) -> tuple[date, date] | None:
        if not self._settings.roll_dates:
            return self.source.select_bounds()
        shift, bounds = self._shift()
        return None if bounds is None else (bounds[0] + shift, bounds[1] + shift)

    async def fetch_rows(
        self, start: date, end: date, platform: str | None = None, campaign_ids: list[str] | None = None
    ) -> list[PerfRow]:
        """Rows for start..end inclusive, ordered by date, platform, campaign, ad set.

        `platform` ("meta" / "google_ads") and `campaign_ids` narrow the result; an empty `campaign_ids` list
        matches nothing.
        """
        if start > end:
            raise ValueError(f"start {start} is after end {end}")
        if campaign_ids is not None and not campaign_ids:
            return []
        if platform is not None and platform not in self._platforms:
            return []
        rows = await asyncio.to_thread(self._select_shifted, start, end, platform, campaign_ids)
        return [r for r in rows if r["platform"] in self._platforms]

    async def date_bounds(self) -> tuple[date, date] | None:
        """(first date, last date) with data, or None when the table is empty."""
        return await asyncio.to_thread(self._bounds_shifted)
