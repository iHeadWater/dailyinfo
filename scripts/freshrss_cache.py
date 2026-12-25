"""FreshRSS SimplePie cache utilities.

Provides helpers to detect and clear stale cache files that can cause feeds
to stop updating silently (see issue #57).
"""

import datetime
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Iterable, List
from urllib.parse import urlparse

DEFAULT_FRESHRSS_CONTAINER = "dailyinfo-freshrss"

_TOKEN_BOUNDARY_CHARS = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-?/&"
)
_LEADING_BOUNDARY_CHARS = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-"
)
_CACHE_DURATION_MAX_RE = re.compile(r"""['"]cache_duration_max['"]\s*=>\s*(\d+)""")


def _cache_files(cache_dir: Path) -> Iterable[Path]:
    """Yield FreshRSS SimplePie cache files recursively."""
    if not cache_dir.exists():
        return []
    return cache_dir.rglob("*")


def _candidate_tokens(url: str) -> list[str]:
    """Return stable URL fragments likely to appear in SimplePie cache files."""
    parsed = urlparse(url)
    tokens = [url]
    if parsed.query:
        tokens.append(f"{parsed.netloc}{parsed.path}?{parsed.query}")
    elif parsed.path in {"", "/"}:
        if parsed.netloc:
            tokens.append(parsed.netloc)
    else:
        tokens.append(f"{parsed.netloc}{parsed.path}")
    deduped: list[str] = []
    for token in tokens:
        if token and token not in deduped:
            deduped.append(token)
    return deduped


def _file_contains_any(path: Path, tokens: list[str]) -> bool:
    """Read a small cache file as bytes and search URL tokens defensively."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    for token in tokens:
        needle = token.encode("utf-8")
        start = 0
        while True:
            index = data.find(needle, start)
            if index == -1:
                break
            end = index + len(needle)
            leading_ok = index == 0 or data[index - 1] not in _LEADING_BOUNDARY_CHARS
            trailing_ok = end >= len(data) or data[end] not in _TOKEN_BOUNDARY_CHARS
            if leading_ok and trailing_ok:
                return True
            start = index + 1
    return False


def find_stale_caches(cache_dir: Path, max_age_hours: int = 24) -> List[Path]:
    """Return stale .spc cache files not modified within max_age_hours."""
    if not cache_dir.exists():
        return []
    cutoff = time.time() - max_age_hours * 3600
    return [
        f
        for f in cache_dir.rglob("*.spc")
        if f.is_file() and f.stat().st_mtime < cutoff
    ]


def find_cache_files_for_url(cache_dir: Path, url: str) -> List[Path]:
    """Return cache files whose contents identify the requested feed URL."""
    tokens = _candidate_tokens(url)
    matched: set[Path] = set()
    for path in _cache_files(cache_dir):
        if not path.is_file() or path.suffix not in {".spc", ".html"}:
            continue
        if _file_contains_any(path, tokens):
            matched.add(path)
            if path.suffix == ".spc":
                matched.add(path.with_suffix(".html"))
            elif path.suffix == ".html":
                matched.add(path.with_suffix(".spc"))
    return sorted(p for p in matched if p.exists())


def delete_cache_files(files: Iterable[Path]) -> int:
    """Delete cache files and return the number actually removed."""
    count = 0
    for path in sorted(set(files)):
        try:
            path.unlink(missing_ok=True)
            count += 1
        except OSError:
            continue
    return count


def clear_stale_caches(cache_dir: Path, max_age_hours: int = 24) -> int:
    """Delete stale .spc cache files and their paired .html files."""
    targets: set[Path] = set()
    for spc in find_stale_caches(cache_dir, max_age_hours):
        targets.add(spc)
        targets.add(spc.with_suffix(".html"))
    return delete_cache_files(p for p in targets if p.exists())


def inspect_spc_cache(path: Path, max_cache_seconds: int = 3600) -> dict:
    """Inspect a SimplePie cache file for empty feeds and oversized TTLs."""
    info = {
        "exists": False,
        "size": 0,
        "has_items": False,
        "cache_expiration_time": None,
        "mtime": None,
        "ttl_seconds": None,
        "is_empty_feed": False,
        "is_oversized_ttl": False,
    }
    try:
        data = path.read_bytes()
        mtime = path.stat().st_mtime
    except OSError:
        return info

    has_items = (b's:4:"item";' in data) or (b's:5:"entry";' in data)
    match = re.search(rb's:21:"cache_expiration_time";i:(\d+)', data)
    expiration = int(match.group(1)) if match else None
    ttl_seconds = float(expiration) - mtime if expiration is not None else None
    info.update(
        {
            "exists": True,
            "size": len(data),
            "has_items": has_items,
            "cache_expiration_time": expiration,
            "mtime": mtime,
            "ttl_seconds": ttl_seconds,
            "is_empty_feed": not has_items,
            "is_oversized_ttl": (
                ttl_seconds is not None and ttl_seconds > max_cache_seconds
            ),
        }
    )
    return info


def find_empty_or_oversized_ttl_caches(
    cache_dir: Path, url: str, max_cache_seconds: int = 3600
) -> List[Path]:
    """Return empty or oversized-TTL cache files (plus paired .html) for a feed."""
    targets: set[Path] = set()
    for path in find_cache_files_for_url(cache_dir, url):
        if path.suffix != ".spc":
            continue
        info = inspect_spc_cache(path, max_cache_seconds=max_cache_seconds)
        if info["is_empty_feed"] or info["is_oversized_ttl"]:
            targets.add(path)
            html = path.with_suffix(".html")
            if html.exists():
                targets.add(html)
    return sorted(targets)


def read_freshrss_cache_duration_max(config_path: Path) -> int | None:
    """Read limits.cache_duration_max from a FreshRSS config.php, if unambiguous."""
    try:
        text = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    matches = list(_CACHE_DURATION_MAX_RE.finditer(text))
    if len(matches) != 1:
        return None
    return int(matches[0].group(1))


def ensure_freshrss_cache_duration_max(
    config_path: Path, max_seconds: int = 3600
) -> bool:
    """Converge a single oversized cache_duration_max to max_seconds atomically."""
    if max_seconds < 60:
        raise ValueError("max_seconds must be at least 60")
    try:
        text = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    matches = list(_CACHE_DURATION_MAX_RE.finditer(text))
    if len(matches) != 1:
        return False
    match = matches[0]
    if int(match.group(1)) <= max_seconds:
        return False

    new_text = text[: match.start(1)] + str(max_seconds) + text[match.end(1) :]
    tmp_path: str | None = None
    try:
        mode = stat.S_IMODE(config_path.stat().st_mode)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(config_path.parent),
            prefix=f".{config_path.name}.",
            suffix=".tmp",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, config_path)
    except OSError:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    return True


def zero_state_path(state_dir: Path, source_name: str) -> Path:
    """Return the persistent zero-result state path for a source."""
    return state_dir / f"{source_name}_zero_state.json"


def record_zero_result(
    state_dir: Path, source_name: str, date: str | None = None
) -> int:
    """Record one zero-result day and return the consecutive zero-day count."""
    today = date or datetime.date.today().isoformat()
    path = zero_state_path(state_dir, source_name)
    previous = {}
    if path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            previous = {}

    last_date = previous.get("last_zero_date", "")
    count = int(previous.get("consecutive_zero_days", 0) or 0)
    yesterday = (
        datetime.date.fromisoformat(today) - datetime.timedelta(days=1)
    ).isoformat()

    if last_date == today:
        new_count = max(count, 1)
    elif last_date == yesterday:
        new_count = count + 1
    else:
        new_count = 1

    state_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"last_zero_date": today, "consecutive_zero_days": new_count},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return new_count


def reset_zero_result(state_dir: Path, source_name: str) -> None:
    """Clear zero-result state when a source successfully returns items."""
    try:
        zero_state_path(state_dir, source_name).unlink(missing_ok=True)
    except OSError:
        pass


def refresh_freshrss(
    container: str = DEFAULT_FRESHRSS_CONTAINER,
) -> subprocess.CompletedProcess:
    """Trigger FreshRSS feed refresh inside the container."""
    return subprocess.run(
        [
            "docker",
            "exec",
            container,
            "php",
            "/var/www/FreshRSS/app/actualize_script.php",
        ],
        text=True,
    )
