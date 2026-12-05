"""The funding notice ledger and the "申报与截止" briefing.

Phase 4 turns one body into {type, deadline}. Those results are useless if they
vanish at the end of the run: a notice published on 11-05 with a 11-20 deadline
must keep resurfacing, with a shrinking day count, until it expires. Otherwise
missing one Discord message means missing the deadline — the exact failure this
whole task exists to prevent.

So the ledger remembers every notice by URL, and each day's briefing is rendered
from *all* unexpired entries, not just today's new ones. The model is called only
for URLs the ledger has not seen.

An undated notice has no deadline to expire against, so the ledger stores its
source publish date and treats it as live for 30 days. Without that clock the
daily re-render would replay month-old guides as current for every consumer.

Idempotency is deliberately the OPPOSITE of the other six pipelines: they skip
when today's briefing exists; this one must re-render, because "剩 9 天" has to
become "剩 8 天" tomorrow. Re-running is cheap because the ledger, not a
skip-check, is what prevents duplicate model calls.

Nothing is pruned. A record is ~294 bytes, so a year of notices is ~100 KB and a
decade ~1 MB; expired entries never render, and keeping them is what lets the
funding-season retrospective ("which notices did we miss?") be answered at all.
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

SOON_DAYS = 14
# An undated notice has no deadline to expire against; its source publish date
# is the only clock.  Long enough for a normal application window, short enough
# that a daily re-render stops replaying month-old guides as current.
UNDATED_MAX_AGE_DAYS = 30
LEDGER_NAME = "funding_notices.json"
MAX_EXTRACT_ATTEMPTS = 3
_EMPTY_NOTE = "📭 当前没有未过期的申报通知。"


class LedgerError(RuntimeError):
    """The ledger file exists but cannot be trusted."""


class LedgerLockTimeout(RuntimeError):
    """Another process held the ledger lock past the wait budget."""


@contextmanager
def ledger_lock(path: Any = None, timeout: float = 30.0):
    """Serialise the ledger's read-modify-write across processes.

    Mirrors ``run_pipelines._store_lock``: waiting is right, waiting forever
    is not. The lock file sits beside the ledger so a read-only MCP mount of
    the funding directory never needs it.
    """
    target = _ledger_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    handle = lock_path.open("a+", encoding="utf-8")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LedgerLockTimeout(
                        f"funding ledger is locked by another run: {lock_path}"
                    ) from None
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _ledger_path(path: Any = None) -> Path:
    if path is not None:
        return Path(path)
    from paths import FUNDING_DIR

    return Path(FUNDING_DIR) / LEDGER_NAME


def load_ledger(path: Any = None) -> dict[str, dict]:
    """Read the ledger. A missing file is an empty ledger; a broken one raises.

    Silently treating a corrupt ledger as empty would re-call the model for
    every notice and lose every `first_seen` — the quiet failure this task
    exists to prevent.
    """
    target = _ledger_path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise LedgerError(f"{target}: cannot read funding ledger: {exc}") from exc
    if not isinstance(data, dict):
        raise LedgerError(f"{target}: funding ledger must be an object")
    for url, record in data.items():
        if not isinstance(record, dict):
            raise LedgerError(f"{target}: entry {url!r} must be an object")
    return data


def save_ledger(ledger: dict, path: Any = None) -> None:
    """Atomic write: a crash leaves either the old ledger or the new one."""
    target = _ledger_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(ledger, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # mkstemp creates 0600. The read-only MCP runs as a different UID and
        # reads through a group-readable setgid directory, so match the
        # canonical store's 0640 contract or the ledger is invisible to it.
        os.chmod(temp, 0o640)
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def upsert(
    ledger: dict[str, dict], url: str, fields: dict, today: str
) -> dict[str, dict]:
    """Return a new ledger with *url* recorded. Never mutates the input.

    `first_seen` is written once and never overwritten: it anchors the
    funding-season retrospective. It may be supplied on the FIRST insert so
    history can be backfilled.

    A re-extraction that failed returns `deadline=None`; merging that verbatim
    would downgrade a live, flagged notice into a permanent undated one, so a
    known deadline is never erased by a null.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("a ledger entry needs a non-empty string URL")
    url = url.strip()
    previous = ledger.get(url)
    if not isinstance(previous, dict):
        previous = {}
    merged = {**previous, **fields}
    if previous.get("deadline") and not merged.get("deadline"):
        merged["deadline"] = previous["deadline"]
        merged["deadline_kind"] = previous.get("deadline_kind")
    merged["first_seen"] = (
        previous.get("first_seen") or fields.get("first_seen") or today
    )
    merged["extracted_at"] = today
    return {**ledger, url: merged}


def backfill_published(ledger: dict[str, dict], items: list[dict]) -> dict[str, dict]:
    """Fill a missing source publish date on records already in the ledger.

    An existing record is not re-extracted, but its publish date is still what
    ages an undated notice.  Without this, a row ingested before the field
    existed would live until first_seen + the ageing window instead of its
    real publication date.
    """
    updated = ledger
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        url = url.strip()
        record = updated.get(url)
        if not isinstance(record, dict) or record.get("published"):
            continue
        published = _valid_published(item.get("date"))
        if published is not None:
            updated = {**updated, url: {**record, "published": published}}
    return updated


def _as_date(value: Any) -> datetime.date:
    """Accept a date, a datetime (datasource.NOW) or an ISO string (DATE)."""
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        return datetime.date.fromisoformat(value[:10])
    raise TypeError(f"today must be a date, datetime or ISO string, got {value!r}")


def _deadline_date(record: dict) -> Optional[datetime.date]:
    raw = record.get("deadline")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        return None


def _valid_published(value: Any) -> Optional[str]:
    """Normalise a source publish date to an ISO day, or ignore it."""
    if not isinstance(value, str):
        return None
    raw = value.strip()[:10]
    try:
        return datetime.date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def _published_date(record: dict) -> Optional[datetime.date]:
    """The source publish date, falling back to first_seen for legacy rows.

    first_seen is ingestion time, not publication time; the fallback only
    keeps a record recorded before the published field existed from living
    forever.
    """
    for raw in (record.get("published"), record.get("first_seen")):
        if not isinstance(raw, str):
            continue
        try:
            return datetime.date.fromisoformat(raw.strip()[:10])
        except ValueError:
            continue
    return None


def is_stale_undated(record: dict, today: Any) -> bool:
    """An undated notice is stale once its publish date is old enough.

    Rendering every undated notice forever makes the briefing a growing
    archive, and each nightly client re-presents month-old guides as current.
    A dated notice is judged solely by its deadline.  A failed or skipped
    extraction never learned the deadline, so it is not "undated" -- ageing it
    would silently hide a notice that still needs a human to check the source.
    """
    if _deadline_date(record) is not None:
        return False
    if record.get("extract_status", "ok") != "ok":
        return False
    today = _as_date(today)
    published = _published_date(record)
    return published is not None and (today - published).days > UNDATED_MAX_AGE_DAYS


def count_stale_undated(ledger: dict[str, dict], today: Any) -> int:
    """How many notices the ageing window keeps out of the live view."""
    today = _as_date(today)
    return sum(
        1
        for record in ledger.values()
        if isinstance(record, dict) and is_stale_undated(record, today)
    )


def is_expired(record: dict, today: datetime.date) -> bool:
    """A deadline is valid THROUGH its own calendar date.

    Mirrors `datasource._is_expired_deadline`, which treats a midnight deadline
    as an all-day one. That helper reads a module-level NOW, so it cannot render
    an arbitrary day; a test pins the two to the same semantics.
    """
    deadline = _deadline_date(record)
    return deadline is not None and deadline < today


def _days_left(record: dict, today: datetime.date) -> Optional[int]:
    deadline = _deadline_date(record)
    return None if deadline is None else (deadline - today).days


def _sort_key(item: tuple[str, dict], today: datetime.date):
    url, record = item
    deadline = _deadline_date(record)
    # Undated notices sort last; ties break on source then title so two runs
    # produce byte-identical output.
    return (
        deadline is None,
        deadline or datetime.date.max,
        str(record.get("source") or ""),
        str(record.get("title") or ""),
        url,
    )


def render_notice_line(url: str, record: dict, today: datetime.date) -> str:
    kind = record.get("notice_type") or "其他"
    title = record.get("title") or "(无标题)"
    source = record.get("source") or ""
    left = _days_left(record, today)
    if left is None:
        when = "未标注截止"
    elif left == 0:
        prefix = "校内截止" if record.get("deadline_kind") == "internal" else "截止"
        when = f"{prefix} {record['deadline']}（今天）"
    else:
        prefix = "校内截止" if record.get("deadline_kind") == "internal" else "截止"
        when = f"{prefix} {record['deadline']}（剩 {left} 天）"
    flag = "⚠ " if left is not None and left <= SOON_DAYS else ""
    tail = f" · {source}" if source else ""
    summary = record.get("summary") or ""
    lines = [f"- {flag}[{kind}] {title}", f"   {when}{tail}"]
    if summary:
        lines.append(f"   {summary}")
    lines.append(f"   [原文]({url})")
    # Two trailing spaces are CommonMark hard breaks. Discord keeps the raw
    # newlines either way; the web renderer would otherwise fold the notice
    # into one long line.
    return "  \n".join(lines)


def live_records(ledger: dict[str, dict], today: Any) -> list[tuple[str, dict]]:
    """Every unexpired, non-stale notice, soonest deadline first.

    Undated notices age out by publish date; see :func:`is_stale_undated`.
    """
    today = _as_date(today)
    live = [
        (url, record)
        for url, record in ledger.items()
        if isinstance(record, dict)
        and not is_expired(record, today)
        and not is_stale_undated(record, today)
    ]
    live.sort(key=lambda item: _sort_key(item, today))
    return live


def render(ledger: dict[str, dict], today: datetime.date, date_str: str = "") -> str:
    """Render every unexpired notice, soonest deadline first."""
    today = _as_date(today)
    live = live_records(ledger, today)

    heading = f"# 申报与截止 - {date_str or today.isoformat()}"
    if not live:
        return f"{heading}\n\n{_EMPTY_NOTE}\n"

    # `or 999` would turn a due-today 0 into 999 and drop the most urgent notice.
    soon = [
        i
        for i in live
        if _days_left(i[1], today) is not None and _days_left(i[1], today) <= SOON_DAYS
    ]
    later = [
        i
        for i in live
        if _days_left(i[1], today) is not None and _days_left(i[1], today) > SOON_DAYS
    ]
    undated = [i for i in live if _days_left(i[1], today) is None]

    parts = [heading]
    for title, group in (
        (f"## ⚠ {SOON_DAYS} 天内截止", soon),
        ("## 其他申报信号", later),
        ("## 未标注截止", undated),
    ):
        if group:
            parts.append(
                title
                + "\n"
                + "\n".join(render_notice_line(u, r, today) for u, r in group)
            )
    parts.append(f"---\n*共 {len(live)} 条未过期通知*")
    return "\n\n".join(parts) + "\n"


def collect(
    ledger: dict[str, dict],
    items: list[dict],
    today: str,
    *,
    extract: Optional[Callable[..., dict]] = None,
) -> tuple[dict[str, dict], int]:
    """Record *items*, extracting only the URLs the ledger has not seen.

    Returns the new ledger and the number of model calls made.

    This is where funding's idempotency lives. The other six pipelines skip a
    source when today's briefing exists; funding cannot, because the day count
    changes daily. Re-running must re-render but must not re-extract — the
    ledger, not a skip-check, is what prevents duplicate model calls.
    """
    if extract is None:
        from funding_notice import extract_notice

        extract = extract_notice

    updated = ledger
    calls = 0
    for item in items:
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        url = url.strip()
        previous = updated.get(url)
        if isinstance(previous, dict):
            status = previous.get("extract_status", "ok")
            attempts = previous.get("extract_attempts", 0)
            attempts = attempts if isinstance(attempts, int) else 0
            if status == "ok" or attempts >= MAX_EXTRACT_ATTEMPTS:
                # Already extracted, or a failed extraction that has used its
                # retry budget.  Re-extracting would both cost a call and risk
                # downgrading a good deadline with a failed retry.
                continue
        else:
            previous = {}
            attempts = 0
        fields = extract(item.get("content") or "")
        if fields.get("extract_status") != "skipped":
            calls += 1
        if fields.get("extract_status") == "failed":
            attempts += 1
        elif fields.get("extract_status") == "ok":
            attempts = 0
        entry = {
            **fields,
            "extract_attempts": attempts,
            "title": item.get("title") or "",
            "source": item.get("source") or "",
        }
        published = _valid_published(item.get("date"))
        if published is not None:
            entry["published"] = published
        updated = upsert(updated, url, entry, today)
    return updated, calls
