
"""Unit tests for USGS extraction windows and watermark management."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from usgs_etl.ingestion.extract import (
    WATERMARK_FILE,
    determine_window,
    format_timestamp,
    parse_timestamp,
    update_watermark,
)

UTC = timezone.utc


class FakeADLSWriter:
    """In-memory substitute for ADLS control-file operations."""

    def __init__(self, state=None):
        self.state = state
        self.written = {}

    def read_json(self, path):
        assert path == WATERMARK_FILE
        return self.state

    def write_json(self, path, payload):
        self.written[path] = payload


def make_args(**overrides):
    """Create extraction arguments with safe defaults."""
    values = {
        "mode": "incremental",
        "starttime": None,
        "endtime": None,
        "dataset_starttime": None,
        "lookback_days": 2,
        "full_load_days": 365,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_format_timestamp_converts_to_utc():
    value = datetime(
        2026, 12, 16, 12, 30,
        tzinfo=timezone(timedelta(hours=5, minutes=30)),
    )

    assert format_timestamp(value) == "2026-12-16T07:00:00.000Z"


def test_parse_timestamp_rejects_timezone_missing():
    with pytest.raises(ValueError, match="must include a timezone"):
        parse_timestamp("2026-12-16T07:00:00", "test timestamp")


def test_parse_timestamp_converts_to_utc():
    result = parse_timestamp(
        "2026-12-16T12:30:00+05:30",
        "test timestamp",
    )

    assert result == datetime(2026, 12, 16, 7, 0, tzinfo=UTC)


def test_full_load_establishes_dataset_boundary():
    run_started_at = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)
    writer = FakeADLSWriter()

    args = make_args(
        mode="full",
        full_load_days=365,
    )

    start, end, updated_after, advance_watermark = determine_window(
        args,
        writer,
        run_started_at,
    )

    assert start == run_started_at - timedelta(days=365)
    assert end == run_started_at
    assert updated_after is None
    assert advance_watermark is False


def test_incremental_uses_persisted_dataset_boundary():
    watermark = datetime(2026, 12, 15, 7, 0, tzinfo=UTC)
    dataset_start = datetime(2025, 12, 15, 7, 0, tzinfo=UTC)
    run_started_at = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)

    writer = FakeADLSWriter(
        {
            "watermark": format_timestamp(watermark),
            "dataset_starttime": format_timestamp(dataset_start),
        }
    )

    args = make_args(mode="incremental", lookback_days=2)

    start, end, updated_after, advance_watermark = determine_window(
        args,
        writer,
        run_started_at,
    )

    assert start == dataset_start
    assert end == run_started_at
    assert updated_after == watermark - timedelta(days=2)
    assert advance_watermark is True


def test_incremental_can_migrate_old_watermark_once():
    watermark = datetime(2026, 12, 15, 7, 0, tzinfo=UTC)
    dataset_start = datetime(2025, 12, 15, 7, 0, tzinfo=UTC)
    run_started_at = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)

    writer = FakeADLSWriter(
        {
            "watermark": format_timestamp(watermark),
        }
    )

    args = make_args(
        mode="incremental",
        dataset_starttime=format_timestamp(dataset_start),
    )

    start, end, updated_after, advance_watermark = determine_window(
        args,
        writer,
        run_started_at,
    )

    assert start == dataset_start
    assert end == run_started_at
    assert updated_after == watermark - timedelta(days=2)
    assert advance_watermark is True


def test_incremental_rejects_missing_dataset_boundary():
    watermark = datetime(2026, 12, 15, 7, 0, tzinfo=UTC)

    writer = FakeADLSWriter(
        {
            "watermark": format_timestamp(watermark),
        }
    )

    args = make_args(mode="incremental")

    with pytest.raises(
        RuntimeError,
        match="no dataset_starttime",
    ):
        determine_window(
            args,
            writer,
            datetime(2026, 12, 16, 7, 0, tzinfo=UTC),
        )


def test_incremental_rejects_changed_dataset_boundary():
    watermark = datetime(2026, 12, 15, 7, 0, tzinfo=UTC)
    stored_start = datetime(2025, 12, 15, 7, 0, tzinfo=UTC)
    supplied_start = datetime(2025, 11, 15, 7, 0, tzinfo=UTC)

    writer = FakeADLSWriter(
        {
            "watermark": format_timestamp(watermark),
            "dataset_starttime": format_timestamp(stored_start),
        }
    )

    args = make_args(
        mode="incremental",
        dataset_starttime=format_timestamp(supplied_start),
    )

    with pytest.raises(ValueError, match="differs from the persisted"):
        determine_window(
            args,
            writer,
            datetime(2026, 12, 16, 7, 0, tzinfo=UTC),
        )


def test_incremental_rejects_dataset_start_after_watermark():
    watermark = datetime(2026, 12, 15, 7, 0, tzinfo=UTC)
    dataset_start = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)

    writer = FakeADLSWriter(
        {
            "watermark": format_timestamp(watermark),
            "dataset_starttime": format_timestamp(dataset_start),
        }
    )

    args = make_args(mode="incremental")

    with pytest.raises(
        RuntimeError,
        match="later than the stored watermark",
    ):
        determine_window(
            args,
            writer,
            datetime(2026, 12, 17, 7, 0, tzinfo=UTC),
        )


def test_backfill_does_not_advance_watermark():
    run_started_at = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)
    backfill_start = datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
    backfill_end = datetime(2025, 2, 1, 0, 0, tzinfo=UTC)

    writer = FakeADLSWriter()

    args = make_args(
        mode="backfill",
        starttime=format_timestamp(backfill_start),
        endtime=format_timestamp(backfill_end),
    )

    start, end, updated_after, advance_watermark = determine_window(
        args,
        writer,
        run_started_at,
    )

    assert start == backfill_start
    assert end == backfill_end
    assert updated_after is None
    assert advance_watermark is False


def test_backfill_rejects_future_endtime():
    run_started_at = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)

    args = make_args(
        mode="backfill",
        starttime="2026-12-17T00:00:00Z",
        endtime="2026-12-18T00:00:00Z",
    )

    with pytest.raises(ValueError, match="cannot be in the future"):
        determine_window(args, FakeADLSWriter(), run_started_at)


def test_update_watermark_persists_dataset_boundary():
    watermark = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)
    dataset_start = datetime(2025, 12, 16, 7, 0, tzinfo=UTC)
    writer = FakeADLSWriter()

    update_watermark(
        writer,
        watermark,
        "test-run-001",
        dataset_start,
    )

    saved = writer.written[WATERMARK_FILE]

    assert saved["watermark"] == format_timestamp(watermark)
    assert saved["dataset_starttime"] == format_timestamp(dataset_start)
    assert saved["last_successful_run_id"] == "test-run-001"
    assert saved["source"] == "USGS FDSN Event API"
