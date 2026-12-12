"""Build the demo performance data (three tables) and load it.

    uv run python scripts/load_data.py              # var/adpilot.db + JSONL + schemas for `bq load`
    uv run python scripts/load_data.py --bigquery   # also load straight into BigQuery (WRITE_TRUNCATE)

Objects come from the catalog the seed script wrote (Settings.catalog_path); without one, from scenario.json
with fake ids (a warning says so). The scenario's reporting-only background campaigns, if any, are added to either
(they are never created on Meta; --core-only leaves them out). Ads and targeting come from scenario.json by ad set
key. Dates end the day before AS_OF (Settings.as_of_date(), IST); the default history is 180 days (6,310 ad set rows,
about 15,600 ad rows) with breakdowns for the last 35 (about 37,000 rows). Load once: the app rolls the dates
forward by itself (adpilot/data/store.py), so the last loaded day always shows as yesterday and the data never goes
stale.

Manual BigQuery load with the files this writes (likewise ad_daily and breakdown_daily, with their own
partitioning and clustering from adpilot/data/schema.py):
    bq load --source_format=NEWLINE_DELIMITED_JSON --replace \
        --time_partitioning_field=date --clustering_fields=platform,campaign_id,adset_id \
        <project>:<dataset>.ad_performance_daily var/ad_performance_daily.jsonl var/bq_schema_ad_performance_daily.json
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.cloud import bigquery

if __package__ in (None, ""):  # run as a file: make the project importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adpilot.config import ROOT, Settings, load_settings
from adpilot.data.catalog import Catalog, catalog_from_scenario, load_catalog, with_reporting_only
from adpilot.data.schema import AD_TABLE, BREAKDOWN_TABLE, PERF_TABLE, TableSpec, bigquery_schema_json
from adpilot.data.simulate import BREAKDOWN_DAYS, DEFAULT_DAYS, DEFAULT_SEED, Dataset, generate_dataset
from adpilot.data.store import bigquery_table_ids, load_sqlite

log = logging.getLogger("load_data")
_CONFIG_ROOT = ROOT  # the real project folder (tests may point ROOT elsewhere)
BQ_LOAD_TIMEOUT_S = 300


def resolve_catalog(settings: Settings, *, reporting_only: bool = True) -> Catalog:
    """The seeded catalog if it exists, else one built from scenario.json (with a warning).

    With `reporting_only` (the default) the scenario's reporting-only campaigns are appended, exactly as the app's
    tools append them (adpilot.tools.load_catalog_or_scenario), so the data and the tools know the same campaigns.
    """
    path = Path(settings.catalog_path)
    if path.is_file():
        catalog = load_catalog(path)
    else:
        log.warning("no catalog at %s (run scripts/seed_platforms.py); using scenario.json with fake ids, "
                    "which will not match objects on Meta", path)
        catalog = catalog_from_scenario()
    return with_reporting_only(catalog) if reporting_only else catalog


def _tables(data: Dataset) -> list[tuple[str, TableSpec, list]]:
    """(kind, spec, rows) for each of the three tables, in load order."""
    return [("perf", PERF_TABLE, data.adsets), ("ad", AD_TABLE, data.ads),
            ("breakdown", BREAKDOWN_TABLE, data.breakdowns)]


def write_files(data: Dataset, out_dir: Path) -> list[Path]:
    """Write `{table}.jsonl` and `bq_schema_{table}.json` for each table; returns the paths written."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for _, spec, rows in _tables(data):
        jsonl = out_dir / f"{spec.name}.jsonl"
        schema = out_dir / f"bq_schema_{spec.name}.json"
        jsonl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        schema.write_text(json.dumps(bigquery_schema_json(spec), indent=2) + "\n", encoding="utf-8")
        paths += [jsonl, schema]
    return paths


def _load_table(client: bigquery.Client, table_id: str, spec: TableSpec, rows: list) -> None:
    """Create the table if missing (partitioned by day, clustered as the spec says) and replace its contents."""
    from google.cloud import bigquery

    schema = [bigquery.SchemaField(f["name"], f["type"], mode=f["mode"]) for f in bigquery_schema_json(spec)]
    partitioning = bigquery.TimePartitioning(type_=bigquery.TimePartitioningType.DAY, field=spec.partition_field)
    table = bigquery.Table(table_id, schema=schema)
    table.time_partitioning = partitioning
    table.clustering_fields = list(spec.clustering_fields)
    table.description = spec.description
    client.create_table(table, exists_ok=True)

    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        time_partitioning=partitioning,
        clustering_fields=list(spec.clustering_fields),
    )
    client.load_table_from_json(rows, table_id, job_config=job_config).result(timeout=BQ_LOAD_TIMEOUT_S)


def load_bigquery(data: Dataset, settings: Settings, client: bigquery.Client | None = None) -> list[str]:
    """Replace the three BigQuery tables' contents, creating the dataset and tables if missing. Returns their ids.

    The ad set table loads first: the app's rolling-date shift comes from it.
    """
    from google.cloud import bigquery

    client = client or bigquery.Client(project=settings.gcp_project or None)
    project = settings.gcp_project or client.project
    table_ids = bigquery_table_ids(settings, project)
    dataset = bigquery.Dataset(f"{project}.{settings.bq_dataset}")
    dataset.location = settings.gcp_location
    client.create_dataset(dataset, exists_ok=True)
    for kind, spec, rows in _tables(data):
        _load_table(client, table_ids[kind], spec, rows)  # type: ignore[index]
    return [table_ids[kind] for kind, _, _ in _tables(data)]  # type: ignore[index]


def _drop_stale_as_of() -> None:
    """Forget an AS_OF that is only the old pinned .env line (exported by `set -a; . ./.env`), so the data and the
    app use today. An AS_OF set on purpose by a test or e2e run is kept, and .env is not touched."""
    # KEEP_AS_OF=1 (the browser e2e run) and the test suite never edit the real .env.
    protected = bool(os.environ.get("KEEP_AS_OF")) or (
        bool(os.environ.get("PYTEST_CURRENT_TEST")) and (ROOT / ".env").resolve() == (_CONFIG_ROOT / ".env").resolve())
    shell = os.environ.get("AS_OF", "").strip()
    as_of_from_shell = bool(shell) and shell != _dotenv_as_of()
    if not as_of_from_shell and not protected:
        os.environ.pop("AS_OF", None)
        unpin_as_of()  # before the settings read .env, or they would load the stale line again


def main(argv: list[str] | None = None) -> int:
    """Generate the dataset, write SQLite and the BigQuery files, and optionally load BigQuery."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    _drop_stale_as_of()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bigquery", action="store_true", help="also load into BigQuery (replaces the table)")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help=f"number of complete days to generate (default {DEFAULT_DAYS})")
    parser.add_argument("--breakdown-days", type=int, default=BREAKDOWN_DAYS,
                        help=f"days of placement/age/gender/device/region breakdowns (default {BREAKDOWN_DAYS})")
    parser.add_argument("--core-only", action="store_true",
                        help="leave out the reporting-only background campaigns (only the seeded ones)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"random seed (default {DEFAULT_SEED})")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "var", help="where the JSONL and schema go")
    args = parser.parse_args(argv)

    settings = load_settings()
    as_of: date = settings.as_of_date()
    catalog = resolve_catalog(settings, reporting_only=not args.core_only)
    data = generate_dataset(catalog, as_of, days=args.days, seed=args.seed, breakdown_days=args.breakdown_days)
    load_sqlite(data.adsets, settings.sqlite_path, data.ads, data.breakdowns)
    paths = write_files(data, args.out_dir)
    n_campaigns = len(catalog["meta"]["campaigns"])
    n_extra = sum(1 for c in catalog["meta"]["campaigns"] if c.get("reporting_only"))
    log.info("as_of %s: %s to %s; %d campaigns (%d reporting-only)", as_of, data.adsets[0]["date"],
             data.adsets[-1]["date"], n_campaigns, n_extra)
    log.info("rows: %d ad set, %d ad, %d breakdown -> %s", len(data.adsets), len(data.ads), len(data.breakdowns),
             settings.sqlite_path)
    log.info("bq files: %s", ", ".join(p.name for p in paths))
    if args.bigquery:
        log.info("bigquery: loaded %s", ", ".join(load_bigquery(data, settings)))
    return 0


def _dotenv_as_of(env: Path | None = None) -> str | None:
    """The AS_OF value in .env (quotes and a trailing comment stripped), or None when there is no such line."""
    env = env or ROOT / ".env"
    if not env.is_file():
        return None
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip().removeprefix("export ").strip()
        if line.startswith("AS_OF="):
            return line[len("AS_OF="):].split(" #")[0].split("\t#")[0].strip().strip("'\"")
    return None


def unpin_as_of(env: Path | None = None) -> bool:
    """Delete an AS_OF line an older version of this script wrote into .env. The dates now roll forward by
    themselves (data/store.py), and a pinned AS_OF would freeze "today" for the local app and the agent deploy."""
    env = env or ROOT / ".env"
    if not env.is_file():
        return False
    lines = env.read_text(encoding="utf-8").splitlines()
    keep = [ln for ln in lines if not ln.strip().removeprefix("export ").strip().startswith("AS_OF=")]
    if len(keep) == len(lines):
        return False
    env.write_text("\n".join(keep) + "\n", encoding="utf-8")
    log.info("removed the old AS_OF line from .env: the dates now roll forward by themselves")
    return True


if __name__ == "__main__":
    raise SystemExit(main())
