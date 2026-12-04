"""Build the demo performance data and load it.

    uv run python scripts/load_data.py              # var/adpilot.db + JSONL + schema for `bq load`
    uv run python scripts/load_data.py --bigquery   # also load straight into BigQuery (WRITE_TRUNCATE)

Objects come from the catalog the seed script wrote (Settings.catalog_path); without one, from scenario.json
with fake ids (a warning says so). Dates end the day before AS_OF (Settings.as_of_date(), IST).

Manual BigQuery load with the files this writes:
    bq load --source_format=NEWLINE_DELIMITED_JSON --replace \
        --time_partitioning_field=date --clustering_fields=platform,campaign_id,adset_id \
        <project>:<dataset>.ad_performance_daily var/ad_performance_daily.jsonl var/bq_schema.json
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.cloud import bigquery

if __package__ in (None, ""):  # run as a file: make the project importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adpilot.config import ROOT, Settings, load_settings  # noqa: E402
from adpilot.data.catalog import Catalog, catalog_from_scenario, load_catalog  # noqa: E402
from adpilot.data.schema import (  # noqa: E402
    BQ_CLUSTERING_FIELDS, BQ_PARTITION_FIELD, TABLE_NAME, PerfRow, bigquery_schema_json,
)
from adpilot.data.simulate import generate_rows  # noqa: E402
from adpilot.data.store import bigquery_table_id, load_sqlite  # noqa: E402

log = logging.getLogger("load_data")


def resolve_catalog(settings: Settings) -> Catalog:
    """The seeded catalog if it exists, else one built from scenario.json (with a warning)."""
    path = Path(settings.catalog_path)
    if path.is_file():
        return load_catalog(path)
    log.warning("no catalog at %s (run scripts/seed_platforms.py); using scenario.json with fake ids, "
                "which will not match objects on the ad platforms", path)
    return catalog_from_scenario()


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
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bigquery", action="store_true", help="also load into BigQuery (replaces the table)")
    parser.add_argument("--days", type=int, default=30, help="number of complete days to generate (default 30)")
    parser.add_argument("--seed", type=int, default=7, help="random seed (default 7)")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "var", help="where the JSONL and schema go")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    settings = load_settings()
    as_of: date = settings.as_of_date()
    rows = generate_rows(resolve_catalog(settings), as_of, days=args.days, seed=args.seed)
    count = load_sqlite(rows, settings.sqlite_path)
    jsonl, schema = write_files(rows, args.out_dir)
    log.info("as_of %s: %d rows, %s to %s", as_of, len(rows), rows[0]["date"], rows[-1]["date"])
    log.info("sqlite: %d rows -> %s", count, settings.sqlite_path)
    log.info("bq files: %s, %s", jsonl, schema)
    if args.bigquery:
        log.info("bigquery: loaded %d rows into %s", len(rows), load_bigquery(rows, settings))
    if not settings.as_of:
        pin_as_of(as_of)
    return 0


def pin_as_of(as_of: date) -> None:
    """Write AS_OF into .env so 'yesterday' keeps meaning the last loaded day on every later day (judging runs for a
    week after the load). The deploy commands read it from .env."""
    env = ROOT / ".env"
    if not env.is_file():
        return
    lines = env.read_text(encoding="utf-8").splitlines()
    new = f"AS_OF={as_of.isoformat()}"
    for i, line in enumerate(lines):
        if line.strip().removeprefix("export ").strip().startswith("AS_OF="):
            lines[i] = new
            break
    else:
        lines.append(new)
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("pinned %s in .env: 'yesterday' now always means %s", new, as_of - timedelta(days=1))


if __name__ == "__main__":
    raise SystemExit(main())
