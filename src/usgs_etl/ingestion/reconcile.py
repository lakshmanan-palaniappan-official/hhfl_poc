
"""Reconcile the USGS source with current Silver and Gold datasets.

The latest successful extraction manifest identifies the run mode and
requested window. Reconciliation checks the complete initialized dataset
boundary from the watermark. This also works after backfills, which must
not advance the incremental watermark.

Control files are stored outside the Auto Loader raw input directory.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

from usgs_etl.ingestion.extract import (
    MANIFEST_DIRECTORY,
    WATERMARK_FILE,
    VolumeWriter,
    format_timestamp,
    parse_timestamp,
)
from usgs_etl.ingestion.usgs_client import USGSClient

LOGGER = logging.getLogger("usgs.reconciliation")
RECONCILIATION_DIRECTORY = "control/usgs/earthquakes/reconciliation"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Reconcile USGS source counts against Silver, quarantine and Gold."
    )
    parser.add_argument(
        "--volume-path",
        default=os.getenv("USGS_VOLUME_PATH"),
        help="Unity Catalog Volume root, e.g. /Volumes/catalog/schema/volume.",
    )
    parser.add_argument("--catalog", default=os.getenv("USGS_CATALOG", "usgs_dev"))
    parser.add_argument("--bronze-schema", default=os.getenv("USGS_BRONZE_SCHEMA", "bronze"))
    parser.add_argument("--silver-schema", default=os.getenv("USGS_SILVER_SCHEMA", "silver"))
    parser.add_argument("--gold-schema", default=os.getenv("USGS_GOLD_SCHEMA", "gold"))
    return parser.parse_args()


def validate_identifier(value: str, name: str) -> str:
    """Validate one Unity Catalog identifier component."""
    if not value or not value.replace("_", "").isalnum():
        raise ValueError(f"Invalid {name}: {value!r}")
    return value


def qualified_table(catalog: str, schema: str, table: str) -> str:
    """Build a quoted three-part Unity Catalog table name."""
    parts = (
        validate_identifier(catalog, "catalog"),
        validate_identifier(schema, "schema"),
        validate_identifier(table, "table"),
    )
    return ".".join(f"`{part}`" for part in parts)


def require_table(spark: SparkSession, table_name: str) -> None:
    """Fail clearly when a required pipeline output is missing."""
    if not spark.catalog.tableExists(table_name):
        raise RuntimeError(
            f"Required table does not exist: {table_name}. "
            "Confirm that the medallion pipeline completed successfully."
        )


def read_latest_successful_manifest(writer: VolumeWriter) -> dict[str, Any]:
    """Find the most recently completed successful extraction manifest."""
    manifest_directory = Path(writer.volume_path) / MANIFEST_DIRECTORY

    if not manifest_directory.is_dir():
        raise RuntimeError(
            f"Extraction manifest directory does not exist: {manifest_directory}"
        )

    manifests: list[dict[str, Any]] = []

    for manifest_path in manifest_directory.glob("*.json"):
        try:
            manifest = writer.read_json(
                f"{MANIFEST_DIRECTORY}/{manifest_path.name}"
            )
        except (OSError, RuntimeError, ValueError) as exc:
            LOGGER.warning(
                "Skipping unreadable manifest %s: %s",
                manifest_path,
                exc,
            )
            continue

        if (
            manifest
            and manifest.get("status") == "SUCCESS"
            and manifest.get("run_id")
            and manifest.get("completed_at")
            and manifest.get("starttime")
            and manifest.get("endtime")
        ):
            manifests.append(manifest)

    if not manifests:
        raise RuntimeError(
            "No successful extraction manifest was found. "
            "Run a successful full or incremental extraction first."
        )

    # UTC ISO-8601 timestamps sort lexically in chronological order.
    return max(manifests, key=lambda item: item["completed_at"])


def read_reconciliation_context(
    writer: VolumeWriter,
) -> tuple[datetime, datetime, dict[str, Any]]:
    """Read the fixed dataset boundary and latest extraction metadata."""
    state = writer.read_json(WATERMARK_FILE)

    if not state:
        raise RuntimeError(
            "Extraction watermark does not exist. "
            "Run a successful full load first."
        )

    if not state.get("dataset_starttime") or not state.get("watermark"):
        raise RuntimeError(
            "Watermark must contain dataset_starttime and watermark. "
            "Run a successful full load using the current extraction code."
        )

    starttime = parse_timestamp(
        state["dataset_starttime"],
        "stored dataset_starttime",
    )
    endtime = parse_timestamp(
        state["watermark"],
        "stored watermark",
    )

    if starttime >= endtime:
        raise RuntimeError(
            "Invalid dataset boundary: dataset_starttime must be "
            "earlier than watermark."
        )

    manifest = read_latest_successful_manifest(writer)

    # A backfill intentionally does not advance the watermark.
    # We still identify the backfill run, but reconcile the complete
    # initialized dataset after the replay.
    return starttime, endtime, manifest


def count_silver_records(
    spark: SparkSession,
    table_name: str,
    starttime: datetime,
    endtime: datetime,
) -> int:
    """Count distinct active Silver event IDs within the dataset."""
    return (
        spark.table(table_name)
        .filter(
            F.col("event_time").isNotNull()
            & (F.col("is_deleted") == F.lit(False))
            & (F.col("event_time") >= F.lit(starttime))
            & (F.col("event_time") <= F.lit(endtime))
        )
        .select("event_id")
        .filter(F.col("event_id").isNotNull())
        .distinct()
        .count()
    )


def count_quarantine_only_records(
    spark: SparkSession,
    quarantine_table: str,
    silver_table: str,
    starttime: datetime,
    endtime: datetime,
) -> dict[str, int]:
    """Count invalid events not represented in active Silver.

    Distinct event IDs prevent multiple invalid versions of one event
    from being counted more than once. Null IDs are counted separately.
    """
    quarantine = spark.table(quarantine_table)

    required_columns = {"event_id", "event_time"}
    missing_columns = required_columns.difference(quarantine.columns)

    if missing_columns:
        raise RuntimeError(
            f"Quarantine table {quarantine_table} is missing required "
            f"columns: {sorted(missing_columns)}"
        )

    silver = spark.table(silver_table)

    silver_ids = (
        silver
        .filter(
            F.col("event_time").isNotNull()
            & (F.col("event_time") >= F.lit(starttime))
            & (F.col("event_time") <= F.lit(endtime))
            & (F.col("is_deleted") == F.lit(False))
            & F.col("event_id").isNotNull()
        )
        .select("event_id")
        .distinct()
    )

    scoped_quarantine = quarantine.filter(
        (
            F.col("event_time").isNotNull()
            & (F.col("event_time") >= F.lit(starttime))
            & (F.col("event_time") <= F.lit(endtime))
        )
        | F.col("event_time").isNull()
    )

    null_id_count = (
        scoped_quarantine
        .filter(F.col("event_id").isNull())
        .count()
    )

    quarantine_ids = (
        scoped_quarantine
        .filter(F.col("event_id").isNotNull())
        .select("event_id")
        .distinct()
    )

    quarantine_only_count = (
        quarantine_ids
        .join(silver_ids, on="event_id", how="left_anti")
        .count()
    )

    return {
        "quarantine_only_distinct_event_ids": quarantine_only_count,
        "quarantine_rows_with_null_event_id": null_id_count,
    }


def count_gold_events(
    spark: SparkSession,
    table_name: str,
    starttime: datetime,
    endtime: datetime,
) -> int:
    """Sum Gold daily event totals across the initialized dataset dates."""
    start_date = starttime.date().isoformat()
    end_date = endtime.date().isoformat()

    result = (
        spark.table(table_name)
        .filter(
            (F.col("event_date") >= F.lit(start_date).cast("date"))
            & (F.col("event_date") <= F.lit(end_date).cast("date"))
        )
        .agg(
            F.coalesce(
                F.sum("total_earthquakes"),
                F.lit(0),
            ).cast("long").alias("total")
        )
        .first()
    )

    return int(result["total"])


def build_reconciliation(
    *,
    source_count: int,
    silver_count: int,
    quarantine_only_count: int,
    quarantine_null_id_count: int,
    gold_count: int,
    bronze_page_count: int,
) -> dict[str, Any]:
    """Build simple count checks and a pass/fail result."""
    silver_plus_quarantine = (
        silver_count
        + quarantine_only_count
        + quarantine_null_id_count
    )

    source_status = (
        "PASS" if source_count == silver_plus_quarantine else "FAIL"
    )
    gold_status = (
        "PASS" if silver_count == gold_count else "FAIL"
    )

    overall_status = (
        "PASS"
        if source_status == "PASS" and gold_status == "PASS"
        else "FAIL"
    )

    return {
        "status": overall_status,
        "checks": {
            "source_to_silver_and_quarantine": source_status,
            "silver_to_gold": gold_status,
        },
        "counts": {
            "source_active_events": source_count,
            "silver_current_events": silver_count,
            "quarantine_only_distinct_event_ids": quarantine_only_count,
            "quarantine_rows_with_null_event_id": quarantine_null_id_count,
            "silver_plus_quarantine": silver_plus_quarantine,
            "gold_events": gold_count,
            "bronze_api_pages_informational": bronze_page_count,
        },
        "differences": {
            "source_minus_silver_and_quarantine": (
                source_count - silver_plus_quarantine
            ),
            "silver_minus_gold": silver_count - gold_count,
        },
    }


def main() -> int:
    """Execute point-in-time source-to-target reconciliation."""
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )

    started_at = datetime.now(timezone.utc)
    args = parse_args()

    if not args.volume_path:
        raise ValueError(
            "Unity Catalog Volume root is required. "
            "Supply --volume-path or set USGS_VOLUME_PATH."
        )

    catalog = validate_identifier(args.catalog, "catalog")
    bronze_schema = validate_identifier(args.bronze_schema, "bronze schema")
    silver_schema = validate_identifier(args.silver_schema, "silver schema")
    gold_schema = validate_identifier(args.gold_schema, "gold schema")

    writer = VolumeWriter(args.volume_path)

    starttime, endtime, manifest = read_reconciliation_context(writer)
    extraction_run_id = str(manifest["run_id"])

    bronze_table = qualified_table(
        catalog, bronze_schema, "earthquake_api_responses"
    )
    silver_table = qualified_table(
        catalog, silver_schema, "earthquakes"
    )
    quarantine_table = qualified_table(
        catalog, silver_schema, "earthquakes_quarantine"
    )
    gold_table = qualified_table(
        catalog, gold_schema, "earthquake_analytics"
    )

    reconciliation_run_id = (
        started_at.strftime("%Y%m%dT%H%M%S")
        + "-"
        + uuid.uuid4().hex[:8]
    )

    LOGGER.info(
        "Reconciling extraction=%s mode=%s dataset_start=%s dataset_end=%s",
        extraction_run_id,
        manifest.get("mode"),
        format_timestamp(starttime),
        format_timestamp(endtime),
    )

    spark = (
        SparkSession.getActiveSession()
        or SparkSession.builder.getOrCreate()
    )

    for table_name in (
        bronze_table,
        silver_table,
        quarantine_table,
        gold_table,
    ):
        require_table(spark, table_name)

    # This is a live source count, not a frozen API snapshot.
    # Source changes after extraction can therefore cause a difference.
    source_count = USGSClient().count_events(
        starttime=format_timestamp(starttime),
        endtime=format_timestamp(endtime),
        include_deleted=False,
    )

    silver_count = count_silver_records(
        spark, silver_table, starttime, endtime
    )

    quarantine_counts = count_quarantine_only_records(
        spark,
        quarantine_table,
        silver_table,
        starttime,
        endtime,
    )

    gold_count = count_gold_events(
        spark, gold_table, starttime, endtime
    )

    bronze_page_count = spark.table(bronze_table).count()

    result = build_reconciliation(
        source_count=source_count,
        silver_count=silver_count,
        quarantine_only_count=(
            quarantine_counts["quarantine_only_distinct_event_ids"]
        ),
        quarantine_null_id_count=(
            quarantine_counts["quarantine_rows_with_null_event_id"]
        ),
        gold_count=gold_count,
        bronze_page_count=bronze_page_count,
    )

    completed_at = datetime.now(timezone.utc)

    result.update(
        {
            "reconciliation_run_id": reconciliation_run_id,
            "extraction_run_id": extraction_run_id,
            "extraction_mode": manifest.get("mode"),
            "extraction_started_at": manifest.get("started_at"),
            "extraction_completed_at": manifest.get("completed_at"),
            "backfill_starttime": (
                manifest.get("starttime")
                if manifest.get("mode") == "backfill"
                else None
            ),
            "backfill_endtime": (
                manifest.get("endtime")
                if manifest.get("mode") == "backfill"
                else None
            ),
            "source": "USGS FDSN Event API",
            "started_at": format_timestamp(started_at),
            "completed_at": format_timestamp(completed_at),
            "dataset_starttime": format_timestamp(starttime),
            "dataset_endtime": format_timestamp(endtime),
            "tables": {
                "bronze": bronze_table,
                "silver": silver_table,
                "quarantine": quarantine_table,
                "gold": gold_table,
            },
            "notes": [
                "The latest successful extraction manifest identifies the run mode and run window.",
                "Reconciliation checks the complete initialized dataset boundary, including after a backfill.",
                "Backfills do not advance or overwrite the incremental watermark.",
                "Bronze count represents API page records, not earthquake events.",
                "Quarantine event IDs are distinct-counted to avoid duplicate invalid versions.",
                "The USGS count endpoint is queried live; source changes after extraction can cause count differences.",
            ],
        }
    )

    writer.write_json(
        f"{RECONCILIATION_DIRECTORY}/{reconciliation_run_id}.json",
        result,
    )

    LOGGER.info(
        "Reconciliation status=%s source=%s silver=%s quarantine=%s gold=%s",
        result["status"],
        source_count,
        silver_count,
        quarantine_counts["quarantine_only_distinct_event_ids"],
        gold_count,
    )

    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    main()
