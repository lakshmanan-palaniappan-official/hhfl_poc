
"""USGS Earthquake API extraction Workflow Job task for a Unity Catalog Volume.

Execution modes:
    full        Initial historical load. Establishes the dataset start boundary.
    incremental Retrieves newly updated and deleted events within that boundary.
    backfill    Reprocesses a selected historical origin-time range.

Volume layout:
    <volume>/
        raw/usgs/earthquakes/
            ingest_date=YYYY-MM-DD/
                run_id=<run_id>/
                    page-000001.json
        control/usgs/earthquakes/
            watermark.json
            manifests/<run_id>.json

Raw GeoJSON is deliberately separated from control files so Auto Loader can
watch only raw/usgs/earthquakes and never ingest watermarks or manifests.
Each page is stored as one compact GeoJSON FeatureCollection.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from usgs_etl.ingestion.usgs_client import USGSClient

LOGGER = logging.getLogger("usgs.extraction")

DEFAULT_PAGE_SIZE = 1_000
DEFAULT_FULL_LOAD_DAYS = 365
DEFAULT_LOOKBACK_DAYS = 2

RAW_DIRECTORY = "raw/usgs/earthquakes"
CONTROL_DIRECTORY = "control/usgs/earthquakes"
WATERMARK_FILE = f"{CONTROL_DIRECTORY}/watermark.json"
MANIFEST_DIRECTORY = f"{CONTROL_DIRECTORY}/manifests"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def format_timestamp(value: datetime) -> str:
    """Format a timestamp for the USGS API and control files."""
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def parse_timestamp(value: str, argument_name: str) -> datetime:
    """Parse an ISO-8601 timestamp and normalize it to UTC."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"{argument_name} must be a valid ISO-8601 timestamp: {value}"
        ) from exc

    if parsed.tzinfo is None:
        raise ValueError(
            f"{argument_name} must include a timezone, preferably UTC."
        )

    return parsed.astimezone(timezone.utc)


class VolumeWriter:
    """Read and write extraction data and control files in a UC Volume."""

    def __init__(self, volume_path: str) -> None:
        volume_root = PurePosixPath(volume_path)

        if (
            not volume_root.is_absolute()
            or len(volume_root.parts) != 5
            or volume_root.parts[1] != "Volumes"
            or any(
                part in ("", ".", "..")
                for part in volume_root.parts[1:]
            )
        ):
            raise ValueError(
                "Volume path must have the form "
                "/Volumes/<catalog>/<schema>/<volume>. "
                f"Received: {volume_path!r}"
            )

        self.volume_path = Path(str(volume_root))

        if not self.volume_path.exists():
            raise FileNotFoundError(
                f"Unity Catalog Volume is not accessible: {self.volume_path}"
            )

        if not self.volume_path.is_dir():
            raise NotADirectoryError(
                f"Unity Catalog Volume path is not a directory: "
                f"{self.volume_path}"
            )

    def _full_path(self, relative_path: str) -> Path:
        """Resolve a safe relative path inside the configured Volume."""
        relative = PurePosixPath(relative_path)

        if (
            relative.is_absolute()
            or not relative.parts
            or any(
                part in ("", ".", "..")
                for part in relative.parts
            )
        ):
            raise ValueError(
                f"Invalid relative Volume path: {relative_path!r}"
            )

        return self.volume_path.joinpath(*relative.parts)

    def ensure_directory(self, relative_directory: str) -> Path:
        """Create a directory inside the Volume."""
        directory = self._full_path(relative_directory)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def write_json(
        self,
        relative_path: str,
        payload: dict[str, Any],
    ) -> None:
        """Write a compact UTF-8 JSON object inside the Volume."""
        target = self._full_path(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)

        content = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )

        target.write_text(content, encoding="utf-8")

    def read_json(
        self,
        relative_path: str,
    ) -> dict[str, Any] | None:
        """Read a JSON object, returning None when the file is absent."""
        target = self._full_path(relative_path)

        try:
            content = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

        try:
            result = json.loads(content)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Invalid JSON control file: {relative_path}"
            ) from exc

        if not isinstance(result, dict):
            raise RuntimeError(
                f"Expected a JSON object in control file: {relative_path}"
            )

        return result


def parse_args() -> argparse.Namespace:
    """Parse Databricks Workflow Job parameters."""
    parser = argparse.ArgumentParser(
        description=(
            "Extract USGS earthquake data into a Unity Catalog Volume."
        )
    )

    parser.add_argument(
        "--mode",
        choices=("full", "incremental", "backfill"),
        default="incremental",
    )

    parser.add_argument(
        "--volume-path",
        default=os.getenv("USGS_VOLUME_PATH"),
        help=(
            "Unity Catalog Volume root, "
            "e.g. /Volumes/catalog/schema/volume."
        ),
    )

    parser.add_argument(
        "--lookback-days",
        type=int,
        default=DEFAULT_LOOKBACK_DAYS,
    )

    parser.add_argument(
        "--full-load-days",
        type=int,
        default=DEFAULT_FULL_LOAD_DAYS,
    )

    parser.add_argument(
        "--starttime",
        help="Required for backfill mode. ISO-8601 timestamp.",
    )

    parser.add_argument(
        "--endtime",
        help="Required for backfill mode. ISO-8601 timestamp.",
    )

    parser.add_argument(
        "--dataset-starttime",
        help=(
            "Existing dataset origin-time boundary. Use only to migrate "
            "a watermark created before dataset_starttime was persisted."
        ),
    )

    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
    )

    return parser.parse_args()


def determine_window(
    args: argparse.Namespace,
    writer: VolumeWriter,
    run_started_at: datetime,
) -> tuple[datetime, datetime, datetime | None, bool]:
    """Resolve origin-time and update-time filters for an extraction."""

    if args.mode == "full":
        if args.starttime or args.endtime or args.dataset_starttime:
            raise ValueError(
                "Do not supply starttime, endtime or dataset-starttime "
                "in full mode."
            )

        start = run_started_at - timedelta(days=args.full_load_days)

        return start, run_started_at, None, False

    if args.mode == "backfill":
        if not args.starttime or not args.endtime:
            raise ValueError(
                "Backfill mode requires both --starttime and --endtime."
            )

        if args.dataset_starttime:
            raise ValueError(
                "--dataset-starttime is only supported in incremental mode."
            )

        start = parse_timestamp(args.starttime, "starttime")
        end = parse_timestamp(args.endtime, "endtime")

        if start >= end:
            raise ValueError(
                "Backfill starttime must be earlier than endtime."
            )

        if end > run_started_at:
            raise ValueError("Backfill endtime cannot be in the future.")

        return start, end, None, False

    if args.starttime or args.endtime:
        raise ValueError(
            "Do not supply starttime/endtime in incremental mode. "
            "Use backfill mode for a selected origin-time range."
        )

    state = writer.read_json(WATERMARK_FILE)

    if not state or not state.get("watermark"):
        raise RuntimeError(
            "No successful watermark exists. Run the initial full load first."
        )

    watermark = parse_timestamp(
        state["watermark"],
        "stored watermark",
    )

    stored_dataset_start = state.get("dataset_starttime")

    supplied_dataset_start = (
        parse_timestamp(args.dataset_starttime, "dataset-starttime")
        if args.dataset_starttime
        else None
    )

    if stored_dataset_start:
        dataset_start = parse_timestamp(
            stored_dataset_start,
            "stored dataset_starttime",
        )

        if (
            supplied_dataset_start is not None
            and supplied_dataset_start != dataset_start
        ):
            raise ValueError(
                "The supplied --dataset-starttime differs from the "
                "persisted dataset boundary. Do not change the dataset "
                "scope during incremental extraction."
            )

    elif supplied_dataset_start is not None:
        dataset_start = supplied_dataset_start

        LOGGER.warning(
            "Migrating an older watermark using supplied dataset boundary %s",
            format_timestamp(dataset_start),
        )

    else:
        raise RuntimeError(
            "The stored watermark has no dataset_starttime. Run a new full "
            "load, or supply --dataset-starttime once to migrate the existing "
            "watermark using the original full-load start time."
        )

    if dataset_start > watermark:
        raise RuntimeError(
            "Stored dataset_starttime is later than the stored watermark."
        )

    if dataset_start > run_started_at:
        raise RuntimeError("Dataset start time cannot be in the future.")

    updated_after = watermark - timedelta(days=args.lookback_days)

    # Keep the original full-load origin-time boundary.
    # The updatedafter filter identifies events changed since the last run.
    return dataset_start, run_started_at, updated_after, True


def extract_pages(
    client: USGSClient,
    writer: VolumeWriter,
    *,
    starttime: datetime,
    endtime: datetime,
    updatedafter: datetime | None,
    include_deleted: bool,
    run_id: str,
    page_size: int,
) -> dict[str, int]:
    """Retrieve every API page and persist original GeoJSON responses."""

    offset = 1
    page_number = 0
    event_count = 0
    deleted_count = 0

    ingest_date = utc_now().strftime("%Y-%m-%d")

    while True:
        page_number += 1

        LOGGER.info(
            "Requesting USGS page=%s offset=%s page_size=%s",
            page_number,
            offset,
            page_size,
        )

        payload = client.fetch_page(
            starttime=format_timestamp(starttime),
            endtime=format_timestamp(endtime),
            updatedafter=(
                format_timestamp(updatedafter)
                if updatedafter
                else None
            ),
            include_deleted=include_deleted,
            offset=offset,
            limit=page_size,
            orderby="time-asc",
        )

        features = payload["features"]
        returned = len(features)

        if returned == 0:
            page_number -= 1
            break

        relative_path = (
            f"{RAW_DIRECTORY}/"
            f"ingest_date={ingest_date}/"
            f"run_id={run_id}/"
            f"page-{page_number:06d}.json"
        )

        # One complete FeatureCollection per file, compacted to one line.
        # Control files are stored in a separate directory.
        writer.write_json(relative_path, payload)

        deleted_in_page = sum(
            1
            for feature in features
            if str(
                feature.get("properties", {}).get("status", "")
            ).lower() == "deleted"
        )

        event_count += returned
        deleted_count += deleted_in_page

        LOGGER.info(
            "Persisted page=%s events=%s deleted=%s total=%s",
            page_number,
            returned,
            deleted_in_page,
            event_count,
        )

        offset += returned

        if returned < page_size:
            break

    return {
        "records_extracted": event_count,
        "deleted_events": deleted_count,
        "pages_extracted": page_number,
    }


def write_manifest(
    writer: VolumeWriter,
    run_id: str,
    manifest: dict[str, Any],
) -> None:
    """Persist the run manifest outside the Auto Loader input directory."""
    writer.write_json(
        f"{MANIFEST_DIRECTORY}/{run_id}.json",
        manifest,
    )


def update_watermark(
    writer: VolumeWriter,
    watermark: datetime,
    run_id: str,
    dataset_starttime: datetime,
) -> None:
    """Persist the successful watermark and fixed dataset boundary."""
    writer.write_json(
        WATERMARK_FILE,
        {
            "watermark": format_timestamp(watermark),
            "dataset_starttime": format_timestamp(dataset_starttime),
            "updated_at": format_timestamp(utc_now()),
            "last_successful_run_id": run_id,
            "source": "USGS FDSN Event API",
        },
    )


def main() -> int:
    """Run full, incremental or backfill extraction."""

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )

    args = parse_args()

    if not args.volume_path:
        raise ValueError(
            "Unity Catalog Volume root is required. "
            "Supply --volume-path or set USGS_VOLUME_PATH."
        )

    if args.lookback_days < 0:
        raise ValueError("--lookback-days cannot be negative.")

    if args.full_load_days <= 0:
        raise ValueError("--full-load-days must be positive.")

    if not 1 <= args.page_size <= 1_000:
        raise ValueError(
            "--page-size must be between 1 and 1000 for this ingestion job."
        )

    run_started_at = utc_now()

    run_id = (
        run_started_at.strftime("%Y%m%dT%H%M%S")
        + "-"
        + uuid.uuid4().hex[:8]
    )

    writer = VolumeWriter(args.volume_path)

    start, end, updated_after, advance_watermark = determine_window(
        args,
        writer,
        run_started_at,
    )

    # Full loads establish the dataset boundary.
    # Incremental and backfill runs include deletion records for CDC.
    include_deleted = args.mode in ("incremental", "backfill")

    dataset_starttime = (
        start if args.mode in ("full", "incremental") else None
    )

    manifest: dict[str, Any] = {
        "run_id": run_id,
        "source": "USGS FDSN Event API",
        "mode": args.mode,
        "status": "RUNNING",
        "started_at": format_timestamp(run_started_at),
        "starttime": format_timestamp(start),
        "endtime": format_timestamp(end),
        "dataset_starttime": (
            format_timestamp(dataset_starttime)
            if dataset_starttime
            else None
        ),
        "updatedafter": (
            format_timestamp(updated_after)
            if updated_after
            else None
        ),
        "include_deleted": include_deleted,
        "page_size": args.page_size,
        "records_extracted": 0,
        "deleted_events": 0,
        "pages_extracted": 0,
    }

    LOGGER.info(
        "Starting run=%s mode=%s start=%s end=%s updatedafter=%s",
        run_id,
        args.mode,
        format_timestamp(start),
        format_timestamp(end),
        format_timestamp(updated_after) if updated_after else None,
    )

    try:
        client = USGSClient(page_size=args.page_size)

        metrics = extract_pages(
            client,
            writer,
            starttime=start,
            endtime=end,
            updatedafter=updated_after,
            include_deleted=include_deleted,
            run_id=run_id,
            page_size=args.page_size,
        )

        completed_at = utc_now()

        manifest.update(metrics)

        manifest.update(
            {
                "status": "SUCCESS",
                "completed_at": format_timestamp(completed_at),
                "duration_seconds": (
                    completed_at - run_started_at
                ).total_seconds(),
            }
        )

        # Persist the successful manifest before advancing the watermark.
        write_manifest(writer, run_id, manifest)

        # Full load establishes the dataset boundary.
        # Incremental runs advance the watermark and retain that boundary.
        if args.mode == "full" or advance_watermark:
            if dataset_starttime is None:
                raise RuntimeError(
                    "Cannot advance watermark without a dataset boundary."
                )

            update_watermark(
                writer,
                run_started_at,
                run_id,
                dataset_starttime,
            )

        # Backfills deliberately do not modify the incremental watermark.
        LOGGER.info(
            "Extraction successful run=%s events=%s deleted=%s pages=%s",
            run_id,
            metrics["records_extracted"],
            metrics["deleted_events"],
            metrics["pages_extracted"],
        )

        return 0

    except Exception as exc:
        manifest.update(
            {
                "status": "FAILED",
                "completed_at": format_timestamp(utc_now()),
                "error": str(exc),
            }
        )

        try:
            write_manifest(writer, run_id, manifest)
        except Exception:
            LOGGER.exception("Failed to write the failed-run manifest.")

        LOGGER.exception("USGS extraction failed. run_id=%s", run_id)
        raise


if __name__ == "__main__":
    main()
