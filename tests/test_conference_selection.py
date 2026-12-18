from __future__ import annotations

import logging

import pytest

from conference_selection import (
    ConferenceSelectionError,
    event_dates,
    select_featured_snapshot,
)


def _row(source, snapshot_date="2026-12-18", fetched=1, track="main"):
    return {
        "source": source,
        "snapshot_date": snapshot_date,
        "fetched_at_ms": fetched,
        "track": track,
        "snapshot_id": f"{source}:{snapshot_date}:{track}",
    }


def _cfg(source, start=None, end=None):
    stats = {"enabled": True}
    if start is not None:
        stats["event_start"] = start
    if end is not None:
        stats["event_end"] = end
    return {"name": source, "display_name": source, "stats": stats}


def _configs(*cfg):
    return {item["name"]: item for item in cfg}


def test_latest_conference_follows_event_timeline_not_snapshot_recency():
    rows = [
        _row("iclr_2026_stats", "2026-12-18", 999),
        _row("icml_2026_stats", "2026-12-18", 999),
        _row("openreview_neurips_2026", "2026-12-01", 1),
    ]
    configs = _configs(
        _cfg("iclr_2026_stats", "2026-04-23", "2026-04-27"),
        _cfg("icml_2026_stats", "2026-07-06", "2026-07-11"),
        _cfg("openreview_neurips_2026", "2026-12-06", "2026-12-12"),
    )
    picked = select_featured_snapshot(rows, configs)
    assert picked["source"] == "openreview_neurips_2026"


def test_latest_conference_uses_one_latest_snapshot_per_source():
    rows = [
        _row("alpha", "2026-12-01", 1),
        _row("alpha", "2026-12-18", 2),
        _row("beta", "2026-11-01", 99),
    ]
    configs = _configs(
        _cfg("alpha", "2026-04-01", "2026-04-02"),
        _cfg("beta", "2026-05-01", "2026-05-02"),
    )
    picked = select_featured_snapshot(rows, configs)
    assert picked["source"] == "beta"
    assert picked["snapshot_date"] == "2026-11-01"
    alpha = select_featured_snapshot(rows, configs, source="alpha")
    assert alpha["snapshot_id"] == "alpha:2026-12-18:main"


def test_equal_event_dates_use_end_date_then_source_name():
    rows = [_row("b"), _row("a"), _row("c")]
    configs = _configs(
        _cfg("a", "2026-05-01", "2026-05-02"),
        _cfg("b", "2026-05-01", "2026-05-03"),
        _cfg("c", "2026-05-01", "2026-05-02"),
    )
    assert select_featured_snapshot(rows, configs)["source"] == "b"
    configs["b"]["stats"]["event_end"] = "2026-05-02"
    assert select_featured_snapshot(rows, configs)["source"] == "a"


def test_explicit_source_still_works_without_event_dates():
    rows = [_row("legacy", "2026-12-01"), _row("legacy", "2026-12-02")]
    picked = select_featured_snapshot(rows, {}, source="legacy")
    assert picked["snapshot_date"] == "2026-12-02"


def test_default_skips_sources_without_event_dates(caplog):
    rows = [_row("legacy"), _row("dated")]
    configs = _configs(_cfg("dated", "2026-04-01", "2026-04-02"))
    with caplog.at_level(logging.WARNING):
        picked = select_featured_snapshot(rows, configs)
    assert picked["source"] == "dated"
    assert "legacy" in caplog.text


def test_missing_or_invalid_event_dates_are_validation_errors():
    with pytest.raises(ConferenceSelectionError):
        event_dates(_cfg("bad", "2026-02-30", "2026-03-01"))
    with pytest.raises(ConferenceSelectionError):
        event_dates(_cfg("bad", "2026-04-01"))
    with pytest.raises(ConferenceSelectionError):
        event_dates(_cfg("bad", "2026-04-02", "2026-04-01"))


def test_snapshot_date_filter_keeps_event_timeline_selection():
    rows = [
        _row("older_event", "2026-12-18", 1),
        _row("newer_event", "2026-12-17", 1),
    ]
    configs = _configs(
        _cfg("older_event", "2026-04-01", "2026-04-02"),
        _cfg("newer_event", "2026-04-10", "2026-04-11"),
    )
    assert select_featured_snapshot(
        rows, configs, snapshot_date="2026-12-17"
    )["source"] == "newer_event"
    assert select_featured_snapshot(rows, configs, snapshot_date="2026-12-19") is None
