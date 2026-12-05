"""Build the demo performance data and load it.

    uv run python scripts/load_data.py              # var/adpilot.db + JSONL + schema for `bq load`
    uv run python scripts/load_data.py --bigquery   # also load straight into BigQuery (WRITE_TRUNCATE)

Objects come from the catalog the seed script wrote (Settings.catalog_path); without one, from scenario.json
with fake ids (a warning says so). The scenario's reporting-only background campaigns are added to either (they are
never created on the platforms; --core-only leaves them out). Dates end the day before AS_OF (Settings.as_of_date(),
IST); the default history is 151 days (5,000 rows). Load once: the app rolls the dates forward by itself
(adpilot/data/store.py), so the last loaded day always shows as yesterday and the data never goes stale. `--days 30 --core-only` rebuilds the original 390-row dataset exactly.

Manual BigQuery load with the files this writes:
    bq load --source_format=NEWLINE_DELIMITED_JSON --replace \
        --time_partitioning_field=date --clustering_fields=platform,campaign_id,adset_id \
        <project>:<dataset>.ad_performance_daily var/ad_performance_daily.jsonl var/bq_schema.json
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.cloud import bigquery

if __package__ in (None, ""):  # run as a file: make the project importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adpilot.config import ROOT, Settings, load_settings  # noqa: E402

_CONFIG_ROOT = ROOT  # the real project folder (tests may point ROOT elsewhere)
from adpilot.data.catalog import Catalog, catalog_from_scenario, load_catalog, with_reporting_only  # noqa: E402
from adpilot.data.schema import (  # noqa: E402
    BQ_CLUSTERING_FIELDS, BQ_PARTITION_FIELD, TABLE_NAME, PerfRow, bigquery_schema_json,
)
from adpilot.data.simulate import DEFAULT_DAYS, generate_rows  # noqa: E402
from adpilot.data.store import bigquery_table_id, load_sqlite  # noqa: E402

log = logging.getLogger("load_data")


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
                    "which will not match objects on the ad platforms", path)
        catalog = catalog_from_scenario()
    return with_reporting_only(catalog) if reporting_only else catalog


def write_files(rows: list[PerfRow], out_dir: Path) -> tuple[Path, Path]:
    """Write newline-delimited JSON rows and the BigQuery schema; returns (jsonl path, schema path)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl = out_dir / f"{TABLE_NAME}.jsonl"
    schema = out_dir / "bq_schema.json"
    jsonl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    schema.write_text(json.dumps(bigquery_schema_json(), indent=2) + "\n", encoding="utf-8")
    return jsonl, schema


def load_bigquery(rows: list[PerfRow], settings: Settings, client: "bigquery.Client | None" = None) -> str:
    """Replace the BigQuery table's contents with `rows`, creating the dataset and table if missing.

    The table is partitioned by day on `date` and clustered by platform, campaign and ad set. Returns its id.
    """
    from google.cloud import bigquery

    client = client or bigquery.Client(project=settings.gcp_project or None)
    project = settings.gcp_project or client.project
    table_id = bigquery_table_id(project, settings.bq_dataset, settings.bq_table)
    dataset = bigquery.Dataset(f"{project}.{settings.bq_dataset}")
    dataset.location = settings.gcp_location
    client.create_dataset(dataset, exists_ok=True)

    schema = [bigquery.SchemaField(f["name"], f["type"], mode=f["mode"]) for f in bigquery_schema_json()]
    partitioning = bigquery.TimePartitioning(type_=bigquery.TimePartitioningType.DAY, field=BQ_PARTITION_FIELD)
    table = bigquery.Table(table_id, schema=schema)
    table.time_partitioning = partitioning
    table.clustering_fields = list(BQ_CLUSTERING_FIELDS)
    table.description = "AdPilot demo: daily ad performance per ad set / ad group (INR)."
    client.create_table(table, exists_ok=True)

    job_config = bigquery.LoadJobConfig(
        schema=schema,
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        time_partitioning=partitioning,
        clustering_fields=list(BQ_CLUSTERING_FIELDS),
    )
    client.load_table_from_json(rows, table_id, job_config=job_config).result(timeout=300)
    return table_id


def main(argv: list[str] | None = None) -> int:
    # AS_OF set on purpose by a test or e2e run is kept, and .env is not touched. An AS_OF that is only the old
    # pinned .env line (exported by `set -a; . ./.env`) is dropped, so the data and the app use today.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # KEEP_AS_OF=1 (the browser e2e run) and the test suite never edit the real .env.
    protected = bool(os.environ.get("KEEP_AS_OF")) or (
        bool(os.environ.get("PYTEST_CURRENT_TEST")) and (ROOT / ".env").resolve() == (_CONFIG_ROOT / ".env").resolve())
    shell = os.environ.get("AS_OF", "").strip()
    as_of_from_shell = bool(shell) and shell != _dotenv_as_of()
    if not as_of_from_shell and not protected:
        os.environ.pop("AS_OF", None)
        unpin_as_of()  # before the settings read .env, or they would load the stale line again
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bigquery", action="store_true", help="also load into BigQuery (replaces the table)")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help=f"number of complete days to generate (default {DEFAULT_DAYS})")
    parser.add_argument("--core-only", action="store_true",
                        help="leave out the reporting-only background campaigns (only the seeded ones)")
    parser.add_argument("--seed", type=int, default=7, help="random seed (default 7)")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "var", help="where the JSONL and schema go")
    args = parser.parse_args(argv)

    settings = load_settings()
    as_of: date = settings.as_of_date()
    catalog = resolve_catalog(settings, reporting_only=not args.core_only)
    rows = generate_rows(catalog, as_of, days=args.days, seed=args.seed)
    count = load_sqlite(rows, settings.sqlite_path)
    jsonl, schema = write_files(rows, args.out_dir)
    n_campaigns = len(catalog["meta"]["campaigns"]) + len(catalog["google_ads"]["campaigns"])
    n_extra = sum(1 for p in ("meta", "google_ads") for c in catalog[p]["campaigns"] if c.get("reporting_only"))
    log.info("as_of %s: %d rows, %s to %s; %d campaigns (%d reporting-only)", as_of, len(rows), rows[0]["date"],
             rows[-1]["date"], n_campaigns, n_extra)
    log.info("sqlite: %d rows -> %s", count, settings.sqlite_path)
    log.info("bq files: %s, %s", jsonl, schema)
    if args.bigquery:
        log.info("bigquery: loaded %d rows into %s", len(rows), load_bigquery(rows, settings))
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
