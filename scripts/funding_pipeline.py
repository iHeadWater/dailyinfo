"""Funding pipeline: ledger rows become canonical items and a daily briefing.

The ledger is the durable record; the canonical bundle is what MCP and the web
publisher read.  This module keeps that boundary free of network, database and
model calls so it can be tested directly.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any, Callable

import funding_health
import funding_ledger
from publication.identity import canonicalize_source_url
from publication.pipeline import StructuredItemResult, source_ref
from url_guards import is_login_url

FALLBACK_SUMMARY = "未提取摘要，请查看原文。"
SOURCE_NAME = "funding"


@dataclass(frozen=True)
class FundingRun:
    ledger: dict[str, dict]
    calls: int
    new_urls: tuple[str, ...]
    dropped_login_urls: tuple[str, ...]
    results: tuple[StructuredItemResult, ...]
    full_markdown: str
    new_markdown: str


def _retrieved_at(record: dict, today: datetime.date) -> datetime.datetime:
    raw = record.get("first_seen") or record.get("extracted_at")
    try:
        day = datetime.date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError):
        day = today
    return datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc)


def _live_sorted(
    ledger: dict[str, dict], today: datetime.date
) -> list[tuple[str, dict]]:
    return funding_ledger.live_records(ledger, today)


def needs_extraction(record: Any) -> bool:
    if not isinstance(record, dict):
        return True
    status = record.get("extract_status", "ok")
    attempts = record.get("extract_attempts", 0)
    attempts = attempts if isinstance(attempts, int) else 0
    return status != "ok" and attempts < funding_ledger.MAX_EXTRACT_ATTEMPTS


def _insert_warnings(markdown: str, warnings: str) -> str:
    if not warnings:
        return markdown
    heading, separator, rest = markdown.partition("\n")
    if not separator:
        return f"{heading}\n\n{warnings}\n"
    return f"{heading}\n\n{warnings}\n\n{rest}"


def mark_extraction_failures(
    ledger: dict[str, dict], urls: list[str], today: Any, *, error: str = "detail_fetch"
) -> dict[str, dict]:
    """Record detail-fetch failures so they consume the retry budget.

    ``extract_notice("")`` reports ``skipped`` and never calls the model, so
    without this a permanently broken detail page would be re-fetched on every
    run forever and never surface as a failed notice.
    """
    today_str = funding_ledger._as_date(today).isoformat()
    for url in urls:
        record = ledger.get(url)
        if not isinstance(record, dict):
            continue
        attempts = record.get("extract_attempts", 0)
        attempts = attempts if isinstance(attempts, int) else 0
        ledger = funding_ledger.upsert(
            ledger,
            url,
            {
                "extract_status": "failed",
                "extract_error": error,
                "extract_attempts": attempts + 1,
            },
            today_str,
        )
    return ledger


def drop_login_records(
    ledger: dict[str, dict],
) -> tuple[dict[str, dict], tuple[str, ...]]:
    """Remove SSO/CAS login URLs, which can never be a notice's identity.

    A listing parser can pair a navigation login link with a notice title;
    keeping that record would render a dead "原文" link forever.
    """
    dropped = tuple(url for url in ledger if is_login_url(url))
    if not dropped:
        return ledger, ()
    removed = set(dropped)
    kept = {url: record for url, record in ledger.items() if url not in removed}
    return kept, dropped


def prepare_run(
    ledger: dict[str, dict],
    items: list[dict],
    today: Any,
    *,
    extract: Callable[..., dict] | None = None,
    max_extractions: int = 20,
    health_state: dict[str, dict] | None = None,
    detail_failures: list[str] | None = None,
) -> FundingRun:
    """Collect, render and shape one funding run without writing anything."""
    today_date = funding_ledger._as_date(today)
    ledger, dropped_login_urls = drop_login_records(ledger)
    updated, calls, new_urls = collect_items(
        ledger, items, today_date, extract=extract, max_extractions=max_extractions
    )
    if detail_failures:
        updated = mark_extraction_failures(updated, detail_failures, today_date)
    markdown = funding_ledger.render(
        updated, today_date, date_str=today_date.isoformat()
    )
    markdown = _insert_warnings(
        markdown, funding_health.warning_markdown(health_state or {})
    )
    return FundingRun(
        ledger=updated,
        calls=calls,
        new_urls=tuple(new_urls),
        dropped_login_urls=dropped_login_urls,
        results=tuple(build_item_results(updated, today_date)),
        full_markdown=markdown,
        new_markdown=render_new_lines(updated, new_urls, today_date),
    )


def collect_items(
    ledger: dict[str, dict],
    items: list[dict],
    today: Any,
    *,
    extract: Callable[..., dict] | None = None,
    max_extractions: int = 20,
) -> tuple[dict[str, dict], int, list[str]]:
    """Collect new notices, canonicalising URLs and capping model calls.

    The cap keeps the first run of a season from spending a long serial chain
    of model calls; the remainder is picked up on the next run.  Items already
    in the ledger cost nothing and are not capped.
    """
    if isinstance(max_extractions, bool) or not isinstance(max_extractions, int):
        raise ValueError("max_extractions must be an integer")
    if max_extractions < 1:
        raise ValueError("max_extractions must be >= 1")
    today_str = funding_ledger._as_date(today).isoformat()
    original = set(ledger)
    prepared: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        canonical = canonicalize_source_url(url)
        if is_login_url(canonical):
            continue
        if canonical in seen:
            continue
        seen.add(canonical)
        prepared.append({**item, "url": canonical})
    prepared.sort(key=lambda item: str(item.get("date") or ""), reverse=True)
    ledger = funding_ledger.backfill_published(ledger, prepared)
    capped = [
        item
        for item in prepared
        if item["url"] not in ledger or needs_extraction(ledger[item["url"]])
    ][:max_extractions]
    updated, calls = funding_ledger.collect(ledger, capped, today_str, extract=extract)
    new_urls = [item["url"] for item in capped if item["url"] not in original]
    return updated, calls, new_urls


def render_new_lines(ledger: dict[str, dict], new_urls: list[str], today: Any) -> str:
    """Only the lines for notices this run added.

    A same-day re-run merges into the day's existing canonical bundle, which
    never replaces its body.  Rendering the whole ledger here would duplicate
    every notice already in that body.
    """
    today = funding_ledger._as_date(today)
    wanted = set(new_urls)
    lines = [
        funding_ledger.render_notice_line(url, record, today)
        for url, record in _live_sorted(ledger, today)
        if url in wanted
    ]
    if not lines:
        return ""
    return "## 同日新增通知\n\n" + "\n".join(lines)


def build_item_results(
    ledger: dict[str, dict], today: Any
) -> list[StructuredItemResult]:
    """One canonical item per live notice; undated notices age out by publish date."""
    today = funding_ledger._as_date(today)
    results: list[StructuredItemResult] = []
    for index, (url, record) in enumerate(_live_sorted(ledger, today)):
        notice_type = record.get("notice_type")
        results.append(
            StructuredItemResult(
                source_ref=source_ref(index),
                source_name=SOURCE_NAME,
                raw_item={
                    "url": url,
                    "title": record.get("title") or "(无标题)",
                },
                summary=record.get("summary") or FALLBACK_SUMMARY,
                tags=[notice_type] if notice_type else [],
                retrieved_at=_retrieved_at(record, today),
            )
        )
    return results
