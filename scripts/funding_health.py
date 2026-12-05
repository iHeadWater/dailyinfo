"""Per-source zero-result tracking for the funding pipeline.

A government column that silently stops returning rows is the failure this
feature exists to surface.  Only successful fetches that return zero rows count
toward the streak; a fetch exception is a pipeline failure, not a quiet feed.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

HEALTH_NAME = "source_health.json"
THRESHOLD = 3


class HealthError(RuntimeError):
    """The health state file exists but cannot be trusted."""


def _health_path(path: Any = None) -> Path:
    if path is not None:
        return Path(path)
    from paths import FUNDING_DIR

    return Path(FUNDING_DIR) / HEALTH_NAME


def load_state(path: Any = None) -> dict[str, dict]:
    target = _health_path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise HealthError(f"{target}: cannot read funding health state: {exc}") from exc
    if not isinstance(data, dict):
        raise HealthError(f"{target}: funding health state must be an object")
    for name, entry in data.items():
        if not isinstance(entry, dict):
            raise HealthError(f"{target}: entry {name!r} must be an object")
    return data


def save_state(state: dict[str, dict], path: Any = None) -> None:
    target = _health_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # See funding_ledger.save_ledger: the MCP reads as another UID.
        os.chmod(temp, 0o640)
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def record_result(
    state: dict[str, dict], name: str, count: int, today: str
) -> dict[str, dict]:
    """Return a new state with one source's streak updated.

    A same-day re-run must not double-count; a non-empty result resets the
    streak.  The caller records only successful fetches, so an exception never
    reaches this function.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("a funding source needs a non-empty name")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError(f"count must be a non-negative integer, got {count!r}")
    entry = state.get(name) if isinstance(state.get(name), dict) else {}
    days = entry.get("consecutive_zero_days", 0)
    days = days if isinstance(days, int) else 0
    last_zero = entry.get("last_zero_date")

    if count > 0:
        updated = {"consecutive_zero_days": 0, "consecutive_failures": 0}
    elif last_zero == today:
        updated = {
            "consecutive_zero_days": days,
            "last_zero_date": today,
            "consecutive_failures": 0,
        }
    else:
        updated = {
            "consecutive_zero_days": days + 1,
            "last_zero_date": today,
            "consecutive_failures": 0,
        }
    return {**state, name: updated}


def record_failure(state: dict[str, dict], name: str, today: str) -> dict[str, dict]:
    """Record a failed fetch. Same-day re-runs do not double-count."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("a funding source needs a non-empty name")
    entry = state.get(name) if isinstance(state.get(name), dict) else {}
    count = entry.get("consecutive_failures", 0)
    count = count if isinstance(count, int) else 0
    if entry.get("last_failure_date") == today:
        count = max(count, 1)
    else:
        count += 1
    updated = {
        **entry,
        "consecutive_zero_days": 0,
        "consecutive_failures": count,
        "last_failure_date": today,
    }
    return {**state, name: updated}


def warnings(
    state: dict[str, dict], threshold: int = THRESHOLD
) -> list[tuple[str, int]]:
    flagged = []
    for name, entry in state.items():
        if not isinstance(entry, dict):
            continue
        days = entry.get("consecutive_zero_days", 0)
        if isinstance(days, int) and days >= threshold:
            flagged.append((name, days))
    return sorted(flagged)


def failure_warnings(
    state: dict[str, dict], threshold: int = THRESHOLD
) -> list[tuple[str, int]]:
    flagged = []
    for name, entry in state.items():
        if not isinstance(entry, dict):
            continue
        count = entry.get("consecutive_failures", 0)
        if isinstance(count, int) and count >= threshold:
            flagged.append((name, count))
    return sorted(flagged)


def warning_markdown(state: dict[str, dict], threshold: int = THRESHOLD) -> str:
    sections = []
    empty = warnings(state, threshold)
    if empty:
        lines = [f"- {name}：连续 {days} 天无结果，可能已失效" for name, days in empty]
        sections.append("## ⚠ 疑似失效的信源\n\n" + "\n".join(lines))
    failed = failure_warnings(state, threshold)
    if failed:
        lines = [f"- {name}：连续 {days} 天抓取失败" for name, days in failed]
        sections.append("## ⚠ 抓取失败的信源\n\n" + "\n".join(lines))
    return "\n\n".join(sections)
