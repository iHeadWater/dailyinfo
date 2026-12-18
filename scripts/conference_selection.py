"""Shared conference snapshot selection.

The featured conference follows the conference timeline (the official event
dates), not the time at which a snapshot happened to be generated.  Per-source
snapshot recency only chooses the newest snapshot *within* that conference.
"""

from __future__ import annotations

from datetime import date
import logging
import re
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


class ConferenceSelectionError(ValueError):
    """Invalid conference timeline metadata."""


def _parse_date(source: str, field: str, value: Any) -> date:
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        raise ConferenceSelectionError(
            f"{source}: stats.{field} must be YYYY-MM-DD"
        )
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ConferenceSelectionError(
            f"{source}: stats.{field} must be a valid date"
        ) from None


def event_dates(source_cfg: dict) -> tuple[date, date] | None:
    """Return validated event bounds, or None when the source has neither."""

    stats = source_cfg.get("stats") if isinstance(source_cfg, dict) else None
    if not isinstance(stats, dict):
        return None
    source = str(source_cfg.get("name") or "?")
    start_raw = stats.get("event_start")
    end_raw = stats.get("event_end")
    if start_raw is None and end_raw is None:
        return None
    if start_raw is None or end_raw is None:
        raise ConferenceSelectionError(
            f"{source}: stats.event_start and stats.event_end must be set together"
        )
    start = _parse_date(source, "event_start", start_raw)
    end = _parse_date(source, "event_end", end_raw)
    if end < start:
        raise ConferenceSelectionError(
            f"{source}: stats.event_end must not precede stats.event_start"
        )
    return start, end


def _latest_row(rows: Iterable[dict]) -> dict | None:
    candidates = list(rows)
    if not candidates:
        return None
    max_date = max(str(row.get("snapshot_date", "")) for row in candidates)
    candidates = [
        row for row in candidates if str(row.get("snapshot_date", "")) == max_date
    ]
    max_fetched = max(int(row.get("fetched_at_ms") or 0) for row in candidates)
    candidates = [
        row
        for row in candidates
        if int(row.get("fetched_at_ms") or 0) == max_fetched
    ]
    # Keep the legacy ordering's track tie-break (ASC) deterministic.
    return sorted(candidates, key=lambda row: str(row.get("track", "")))[0]


def select_featured_snapshot(
    rows: Iterable[dict],
    source_cfgs: dict[str, dict],
    *,
    source: str | None = None,
    snapshot_date: str | None = None,
) -> dict | None:
    """Select the latest snapshot of the latest conference on the timeline.

    An explicit ``source`` is an on-demand lookup: it still works for sources
    without event dates and chooses that source's newest snapshot.  Without a
    source, rows whose source has no valid event dates are skipped with a
    warning so a missing/incorrect date can never silently change the featured
    conference based on ingestion time.
    """

    candidates = [
        dict(row)
        for row in rows
        if (source is None or row.get("source") == source)
        and (snapshot_date is None or row.get("snapshot_date") == snapshot_date)
    ]
    if source is not None:
        return _latest_row(candidates)

    by_source: dict[str, list[dict]] = {}
    for row in candidates:
        by_source.setdefault(str(row.get("source") or ""), []).append(row)

    ranked: list[tuple[str, dict, date, date]] = []
    for name, source_rows in sorted(by_source.items()):
        cfg = source_cfgs.get(name)
        if not isinstance(cfg, dict):
            logger.warning(
                "conference source %s has no config; skipped for default selection",
                name,
            )
            continue
        try:
            bounds = event_dates(cfg)
        except ConferenceSelectionError as exc:
            logger.warning("conference source %s skipped: %s", name, exc)
            continue
        if bounds is None:
            logger.warning(
                "conference source %s has no event_start/event_end; "
                "skipped for default selection",
                name,
            )
            continue
        row = _latest_row(source_rows)
        if row is not None:
            ranked.append((name, row, bounds[0], bounds[1]))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0])
    # max() keeps the first maximal item, so pre-sorting by source makes the
    # final tie-break deterministic without reversing the name order.
    return max(ranked, key=lambda item: (item[2], item[3]))[1]
