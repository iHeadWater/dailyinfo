"""DataSource abstraction layer — each source type handles its own fetching."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import datetime
import html as html_lib
import json
import os
import pathlib
import re
import requests
import time
import unicodedata
from typing import Optional
from zoneinfo import ZoneInfo

from url_guards import is_login_url

_BEIJING_TZ = ZoneInfo("Asia/Shanghai")


def _now_beijing() -> datetime.datetime:
    """Return the current Beijing wall-clock time as a naive datetime.

    Source dates are parsed as naive datetimes representing local Beijing
    time, so keeping the current time naive avoids mixing aware and naive
    values while making the intended timezone independent of the host.
    """
    return datetime.datetime.now(_BEIJING_TZ).replace(tzinfo=None)


NOW = _now_beijing()


def _resolve_state_dir() -> pathlib.Path:
    override = os.environ.get("DAILYINFO_DATA_ROOT", "")
    root = (
        pathlib.Path(override).expanduser()
        if override
        else pathlib.Path.home() / ".myagentdata" / "dailyinfo"
    )
    return root / "state"


_STATE_DIR = _resolve_state_dir()


# ---------------------------------------------------------------------------
# Item — standardized output from any DataSource
# ---------------------------------------------------------------------------
@dataclass
class Item:
    title: str
    date: str  # YYYY-MM-DD
    url: str = ""
    content: str = ""  # populated by deep-content sources (e.g. AINews digests)
    extra: dict = field(
        default_factory=dict
    )  # source-specific fields (stars, likes, …)


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------
def strip_html(text: str) -> str:
    text = re.sub(r"<script[^>]*>[\s\S]*?</script>", "", text, flags=re.I)
    text = re.sub(r"<style[^>]*>[\s\S]*?</style>", "", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(
        r"</?(?:p|div|h[1-6]|li|tr|td|th|blockquote)[^>]*>", "\n", text, flags=re.I
    )
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


DETAIL_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
)
_DETAIL_BODY_START = re.compile(r"<div[^>]*\bid=[\"']vsb_content[\"'][^>]*>", re.I)
_DETAIL_BODY_END = re.compile(r"<div[^>]*\bid=[\"']div_vote_id[\"']", re.I)
_TRUNCATION_MARKER = "\n\n[... content truncated ...]"


def fetch_detail_text(url: str, *, max_chars: int = 12000, timeout: int = 20) -> str:
    """Fetch one notice detail page and return its article body as plain text.

    The site wraps the article in ``#vsb_content``; the surrounding page holds
    navigation and unrelated links, whose dates would otherwise reach the
    deadline extractor and look like candidate deadlines.
    """
    if not isinstance(url, str) or not url.strip().lower().startswith(
        ("http://", "https://")
    ):
        raise ValueError("detail URL must be an absolute http(s) URL")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 100:
        raise ValueError("max_chars must be an integer >= 100")
    resp = requests.get(url, timeout=timeout, headers={"User-Agent": DETAIL_USER_AGENT})
    resp.encoding = resp.apparent_encoding or "utf-8"
    resp.raise_for_status()
    final_url = resp.url or url
    if is_login_url(final_url):
        raise ValueError("detail page is a login page; cannot read the notice body")
    html = resp.text
    start = _DETAIL_BODY_START.search(html)
    if start is None:
        # A whole-page fallback would feed navigation dates to the deadline
        # extractor, which could then anchor a wrong deadline. Fail closed.
        raise ValueError("detail page has no #vsb_content article body")
    end = _DETAIL_BODY_END.search(html, start.end())
    html = html[start.end() : end.start() if end else len(html)]
    text = strip_html(html)
    if len(text) > max_chars:
        cut = max(
            text.rfind(" ", 0, max_chars),
            text.rfind("\n", 0, max_chars),
            max_chars - 500,
            max_chars // 2,
        )
        text = text[:cut] + _TRUNCATION_MARKER
    return text


def _normalise_filter_text(value: str) -> str:
    """Normalise a title for keyword matching (NFKC, casefold, whitespace)."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"\s+", " ", text).strip()


def _keyword_matches(text: str, keyword: str) -> bool:
    """Return True when *keyword* occurs in an already-normalised *text*.

    Chinese keywords are matched as substrings; pure-ASCII keywords get word
    boundaries so ``ai`` does not match ``said``.
    """
    kw = _normalise_filter_text(keyword)
    if not kw:
        return False
    if kw.isascii() and re.fullmatch(r"[a-z0-9 ._+-]+", kw):
        return re.search(rf"(?<!\w){re.escape(kw)}(?:s|es)?(?!\w)", text) is not None
    return kw in text


def _normalise_url(url: str) -> str:
    """Normalise a feed URL for tolerant matching."""
    u = html_lib.unescape(url).strip()
    u = re.sub(r"^https?://", "", u)  # strip scheme
    u = u.rstrip("/")  # strip trailing slash
    return u


def build_feed_url_map(db) -> tuple[dict, dict]:
    """Build url→feed_id maps from FreshRSS DB for fast lookup.

    A URL can have more than one ``feed`` row: historical re-subscriptions left
    duplicates whose entry histories differ. Prefer the row with the most
    entries, otherwise the last-inserted duplicate would silently hide older
    items from the pipeline.
    """
    has_entry = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entry'"
    ).fetchone()
    if has_entry:
        rows = db.execute(
            "SELECT f.id, f.url, COUNT(e.id) AS entry_count "
            "FROM feed f LEFT JOIN entry e ON e.id_feed = f.id "
            "GROUP BY f.id ORDER BY entry_count DESC, f.id ASC"
        ).fetchall()
    else:
        rows = [(fid, url, 0) for fid, url in db.execute("SELECT id, url FROM feed")]

    full_map, base_map = {}, {}
    for fid, url, _entry_count in rows:
        clean = html_lib.unescape(url)
        full_map.setdefault(clean, fid)
        base = clean.split("?")[0]
        base_map.setdefault(base, fid)
        # normalised key for tolerant matching (no scheme, no trailing slash)
        base_map.setdefault(_normalise_url(base), fid)
    return full_map, base_map


def resolve_feed_id(url: str, full_map: dict, base_map: dict) -> Optional[int]:
    if not url:
        return None
    clean = html_lib.unescape(url)
    # exact match
    fid = full_map.get(clean)
    if fid:
        return fid
    # base URL (strip query params)
    base = clean.split("?")[0]
    fid = base_map.get(base)
    if fid:
        return fid
    # tolerant match (ignore scheme + trailing slash)
    fid = base_map.get(_normalise_url(base))
    if fid:
        return fid
    return None


# ---------------------------------------------------------------------------
# Date parsers (DLUT site variants)
# ---------------------------------------------------------------------------
def _parse_date_dlut_news(date_html: str) -> Optional[datetime.datetime]:
    day_m = re.search(r"<span>(\d+)</span>", date_html)
    ym_m = re.search(r"(\d{4}-\d{2})", date_html)
    if day_m and ym_m:
        try:
            return datetime.datetime.strptime(
                f"{ym_m.group(1)}-{day_m.group(1).zfill(2)}", "%Y-%m-%d"
            )
        except ValueError:
            pass
    return None


def _parse_date_standard(date_str: str) -> Optional[datetime.datetime]:
    date_str = re.sub(r"<[^>]+>", "", date_str).strip()
    try:
        return datetime.datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        pass
    try:
        if re.match(r"^\d{1,2}-\d{1,2}$", date_str):
            dt = datetime.datetime.strptime(f"{NOW.year}-{date_str}", "%Y-%m-%d")
            return dt.replace(year=NOW.year - 1) if dt > NOW else dt
    except ValueError:
        pass
    return None


def _parse_date_dlut_future(date_html: str) -> Optional[datetime.datetime]:
    cleaned = re.sub(r"<[^>]+>", " ", date_html).strip()
    m = re.search(r"(\d{1,2})\s+(\d{4})[.\-](\d{2})", cleaned)
    if m:
        try:
            return datetime.datetime(int(m.group(2)), int(m.group(3)), int(m.group(1)))
        except ValueError:
            pass
    m = re.search(r"(\d{4})[.\-](\d{2})\s+(\d{1,2})", cleaned)
    if m:
        try:
            return datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    return None


def _parse_date_dlut_scidep(date_html: str) -> Optional[datetime.datetime]:
    cleaned = re.sub(r"<[^>]+>", " ", date_html).strip()
    m = re.search(r"(\d{1,2})\s+(\d{4})-(\d{2})", cleaned)
    if m:
        try:
            return datetime.datetime(int(m.group(2)), int(m.group(3)), int(m.group(1)))
        except ValueError:
            pass
    return None


def _parse_date_dlut_recruitment(date_val) -> Optional[datetime.datetime]:
    if isinstance(date_val, str) and " " in date_val and len(date_val) > 10:
        try:
            return datetime.datetime.strptime(date_val[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    cleaned = re.sub(r"<[^>]+>", " ", str(date_val)).strip()
    md_m = re.search(r"(\d{2})-(\d{2})", cleaned)
    yyyy_m = re.search(r"(\d{4})", cleaned)
    if md_m and yyyy_m:
        try:
            return datetime.datetime.strptime(
                f"{yyyy_m.group(1)}-{md_m.group(1)}-{md_m.group(2)}", "%Y-%m-%d"
            )
        except ValueError:
            pass
    if md_m:
        try:
            dt = datetime.datetime.strptime(
                f"{NOW.year}-{md_m.group(1)}-{md_m.group(2)}", "%Y-%m-%d"
            )
            return dt.replace(year=NOW.year - 1) if dt > NOW else dt
        except ValueError:
            pass
    return None


def _is_expired_deadline(deadline_dt: Optional[datetime.datetime]) -> bool:
    """Return True when a recruitment deadline has passed in Beijing-date terms.

    The DLUT API represents many deadlines as ``YYYY-MM-DD 00:00:00`` even
    though users understand that as an all-day deadline. Treat midnight
    deadlines as valid through that calendar date, and expired starting the
    next day.
    """
    if not deadline_dt:
        return False
    if deadline_dt.time() == datetime.time(0, 0):
        return deadline_dt.date() < NOW.date()
    return deadline_dt <= NOW


_DATE_PARSERS = {
    "dlut_news": _parse_date_dlut_news,
    "standard": _parse_date_standard,
    "dlut_future": _parse_date_dlut_future,
    "dlut_scidep": _parse_date_dlut_scidep,
    "dlut_recruitment": _parse_date_dlut_recruitment,
}

# A listing item's metadata must stay inside its own <a>; the aside menu's
# SSO link sits in a separate <li> and must not absorb a notice's date/title.
_SAME_ANCHOR_GAP = r"(?:(?!</a>)[\s\S])*?"


# ---------------------------------------------------------------------------
# DataSource base class
# ---------------------------------------------------------------------------
class DataSource(ABC):
    def __init__(self, config: dict, defaults: dict):
        self.config = config
        self.defaults = defaults
        self.name: str = config["name"]
        self.display_name: str = config.get("display_name", self.name)
        self.category: str = config.get("category", "general")
        self.lookback_hours: int = config.get("lookback_hours") or defaults.get(
            "lookback_hours", 24
        )
        self._cutoff_dt = NOW - datetime.timedelta(hours=self.lookback_hours)
        self._cutoff_ts = int(time.time()) - self.lookback_hours * 3600
        self._seen: dict[str, str] = self._load_seen()
        self._total_before_filter: int = 0
        self.filtered_out: list[Item] = []

    # --- seen-links dedup ---
    def _seen_path(self) -> pathlib.Path:
        return _STATE_DIR / f"{self.name}_seen.json"

    def _load_seen(self) -> dict[str, str]:
        p = self._seen_path()
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _save_seen(self) -> None:
        _STATE_DIR.mkdir(parents=True, exist_ok=True)
        self._seen_path().write_text(
            json.dumps(self._seen, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _filter_seen(self, items: list[Item]) -> list[Item]:
        self._total_before_filter = len(items)
        return [it for it in items if it.url not in self._seen]

    def _apply_keyword_filter(self, items: list[Item]) -> list[Item]:
        """Drop items that fail the configured include/exclude keyword rules.

        Filtering before ``_filter_seen`` means a dropped item is not committed
        as seen: editing the keyword lists can bring it back on a later run.
        """
        include = self.config.get("include_keywords") or []
        exclude = self.config.get("exclude_keywords") or []
        self.filtered_out = []
        if not include and not exclude:
            return items
        kept: list[Item] = []
        for item in items:
            text = _normalise_filter_text(item.title)
            if include and not any(_keyword_matches(text, kw) for kw in include):
                self.filtered_out.append(item)
                continue
            if exclude and any(_keyword_matches(text, kw) for kw in exclude):
                self.filtered_out.append(item)
                continue
            kept.append(item)
        return kept

    def _finish_fetch(self, items: list[Item]) -> list[Item]:
        """Apply keyword filters, then the seen-link dedup."""
        total = len(items)
        items = self._apply_keyword_filter(items)
        items = self._filter_seen(items)
        # Keep the pre-filter count so the pipeline can report how many items
        # the source returned, not just how many survived both filters.
        self._total_before_filter = total
        return items

    def commit_seen(self, items: list[Item]) -> None:
        """Record item URLs as processed. Called after briefing is saved."""
        today = datetime.date.today().isoformat()
        for it in items:
            if it.url and it.url not in self._seen:
                self._seen[it.url] = today
        self._save_seen()

    @abstractmethod
    def fetch(self) -> list[Item]:
        """Fetch and return items filtered to the lookback window."""
        ...

    def format_items(self, items: list[Item]) -> str:
        """Default formatting: numbered [date] title list."""
        return "\n".join(
            f"{i+1}. [{item.date}] {item.title}" for i, item in enumerate(items)
        )

    def get_batches(self, items: list[Item]) -> list[list[Item]]:
        """Split items into batches; override in subclasses for finer control."""
        batch_size = self.config.get("max_articles_per_batch")
        if not batch_size:
            return [items]
        return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]

    def commit_cursor(self) -> None:
        """Persist cursor after a successful briefing save. No-op for most sources."""

    @staticmethod
    def create(config: dict, defaults: dict, **ctx) -> "DataSource":
        """Factory: instantiate the correct subclass for config['type'].

        The per-source config is layered over ``defaults`` before dispatch.
        Subclasses read settings straight out of the dict they are handed --
        ``max_articles_per_batch`` among them, from two different places -- so
        a documented default that never reaches them is not a default. Every
        source in config/sources.json relies on that default and none sets it,
        which is how each one came to send its whole article list in a single
        AI call and truncate.
        """
        merged = {**defaults, **config}
        t = merged.get("type") or merged.get("source_type", "scrape")
        if t == "rss":
            return RSSDataSource(
                merged,
                defaults,
                db=ctx.get("db"),
                full_map=ctx.get("full_map", {}),
                base_map=ctx.get("base_map", {}),
            )
        if t == "api":
            return APIDataSource(merged, defaults)
        return ScrapeDataSource(merged, defaults)


# ---------------------------------------------------------------------------
# RSSDataSource — reads from FreshRSS SQLite
# ---------------------------------------------------------------------------
class RSSDataSource(DataSource):
    def __init__(self, config, defaults, db=None, full_map=None, base_map=None):
        super().__init__(config, defaults)
        self._db = db
        self._full_map = full_map or {}
        self._base_map = base_map or {}
        self.use_content: bool = config.get("use_content", False)
        self.max_articles: Optional[int] = config.get("max_articles")
        self.max_articles_per_batch: Optional[int] = config.get(
            "max_articles_per_batch"
        )
        self.max_batches: int = config.get("max_batches", 1000)
        raw_cap = config.get("max_content_chars", 12000)
        try:
            raw_cap = int(raw_cap)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(
                f"{self.name}: max_content_chars must be an integer, got {raw_cap!r}"
            ) from None
        if raw_cap < 200:
            # Safety margin above the silent-drop boundary (~142): below it
            # the cap // 2 cut plus marker falls under the 100-char filter
            # and every item would be dropped without a log line.
            raise ValueError(
                f"{self.name}: max_content_chars must be >= 200, got {raw_cap}"
            )
        self.max_content_chars: int = raw_cap
        # The deep-content window started as a token fuse for the AINews digest
        # (one long article a day). A notice column carries 25 short items, so
        # the count is per-source; the default keeps the digest's behaviour.
        raw_items = config.get("max_content_items", 3)
        if isinstance(raw_items, bool) or not isinstance(raw_items, (int, str)):
            # int() would silently floor 3.7 and turn True into 1.
            raise ValueError(
                f"{self.name}: max_content_items must be an integer, got {raw_items!r}"
            )
        try:
            raw_items = int(raw_items)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(
                f"{self.name}: max_content_items must be an integer, got {raw_items!r}"
            ) from None
        if raw_items < 1:
            raise ValueError(
                f"{self.name}: max_content_items must be >= 1, got {raw_items}"
            )
        self.max_content_items: int = raw_items

    def fetch(self) -> list[Item]:
        if not self._db:
            return []
        url = self.config.get("url", "")
        fid = resolve_feed_id(url, self._full_map, self._base_map)
        if not fid:
            available = list(self._full_map.values())[:5]
            sample_urls = [k for k, v in self._full_map.items() if v in available]
            print(
                f"  [WARN] resolve_feed_id: no match for {self.name!r} "
                f"(url={url!r}). DB has {len(self._full_map)} feeds. "
                f"Sample DB urls: {sample_urls[:5]}",
                flush=True,
            )
            return []

        entry_columns = {
            row[1] for row in self._db.execute("PRAGMA table_info(entry)").fetchall()
        }
        guid_select = (
            "guid AS feed_guid" if "guid" in entry_columns else "NULL AS feed_guid"
        )
        where_sql, where_params = self._entry_filters(fid)

        if self.use_content:
            rows = self._db.execute(
                f"SELECT title, content, link, date, {guid_select} FROM entry "
                f"{where_sql} ORDER BY date DESC LIMIT ?",
                [*where_params, self.max_content_items],
            ).fetchall()
            items = []
            for row in rows:
                plain = strip_html(row["content"] or "")
                if len(plain) > self.max_content_chars:
                    # Cut on the last word boundary inside the cap, floored so a
                    # small cap still keeps a useful body: at most 2000 below
                    # the cap and never less than half of it.
                    cut = max(
                        plain.rfind(" ", 0, self.max_content_chars),
                        self.max_content_chars - 2000,
                        self.max_content_chars // 2,
                    )
                    plain = plain[:cut] + "\n\n[... content truncated ...]"
                if len(plain) < 100:
                    continue
                extra = self._rss_extra(row["feed_guid"])
                extra["source_published_at"] = self._rss_source_time(row["date"])
                items.append(
                    Item(
                        title=row["title"] or "",
                        date=datetime.datetime.fromtimestamp(
                            row["date"], _BEIJING_TZ
                        ).strftime("%Y-%m-%d"),
                        url=row["link"] or "",
                        content=plain,
                        extra=extra,
                    )
                )
            return self._filter_seen(items)

        rows = self._db.execute(
            f"SELECT title, link, date, {guid_select} FROM entry "
            f"{where_sql} ORDER BY date DESC",
            where_params,
        ).fetchall()
        entries = list(rows)
        if self.max_articles and len(entries) > self.max_articles:
            entries = entries[: self.max_articles]
        items = []
        for row in entries:
            source_time = self._rss_source_time(row["date"])
            items.append(
                Item(
                    title=row["title"] or "",
                    date=source_time.astimezone(_BEIJING_TZ).strftime("%Y-%m-%d"),
                    url=row["link"] or "",
                    extra={
                        **self._rss_extra(row["feed_guid"]),
                        "source_published_at": source_time,
                    },
                )
            )
        return self._filter_seen(items)

    def _entry_filters(self, fid: int) -> tuple[str, list]:
        """Build the shared SQL WHERE clause for FreshRSS entry fetches.

        ``title_contains`` is a literal substring match (``instr``), so a
        weekly mixed into a broader blog feed can drop non-matching posts
        before the lookback/limit window is applied.
        """
        clause = "WHERE id_feed=? AND lastSeen>?"
        params: list = [fid, self._cutoff_ts]
        needle = (self.config.get("title_contains") or "").strip()
        if needle:
            clause += " AND instr(title, ?) > 0"
            params.append(needle)
        return clause, params

    @staticmethod
    def _rss_source_time(value) -> datetime.datetime:
        try:
            return datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
        except (TypeError, ValueError, OSError) as exc:
            raise ValueError("RSS entry date is not a valid source timestamp") from exc

    @staticmethod
    def _rss_extra(guid) -> dict:
        if guid is None:
            return {}
        value = str(guid).strip()
        return {"guid": value} if value else {}

    def get_batches(self, items: list[Item]) -> list[list[Item]]:
        """Split items into AI-processing batches respecting max_articles_per_batch."""
        if not self.max_articles_per_batch:
            return [items]
        batches = [
            items[i : i + self.max_articles_per_batch]
            for i in range(0, len(items), self.max_articles_per_batch)
        ]
        return batches[: self.max_batches]

    def format_items(self, items: list[Item]) -> str:
        return "\n".join(f"{i+1}. {item.title}" for i, item in enumerate(items))


# ---------------------------------------------------------------------------
# ScrapeDataSource — HTML scraping (GitHub Trending + DLUT sites)
# ---------------------------------------------------------------------------
class ScrapeDataSource(DataSource):
    def fetch(self) -> list[Item]:
        if self.name == "github_trending":
            return self._finish_fetch(self._fetch_github())
        if self.name == "chinawater":
            return self._finish_fetch(self._fetch_chinawater_journal())
        if self.name == "skxjz":
            return self._finish_fetch(self._fetch_skxjz_journal())
        resp = requests.get(
            self.config["url"],
            timeout=20,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
            },
        )
        resp.encoding = resp.apparent_encoding or "utf-8"
        if self.name == "skxjz":
            return self._finish_fetch(self._parse_skxjz(resp.text))
        return self._finish_fetch(self._parse_dlut_html(resp.text))

    # --- GitHub Trending ---
    def _fetch_github(self) -> list[Item]:
        resp = requests.get(
            "https://github.com/trending?since=daily",
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
            },
            timeout=30,
        )
        resp.raise_for_status()
        articles = re.findall(
            r'<article\s+class="Box-row[^"]*">([\s\S]*?)</article>', resp.text
        )
        if not articles:
            articles = re.findall(r"<article[^>]*>([\s\S]*?)</article>", resp.text)
        items = []
        for art in articles[:25]:
            name_m = re.search(
                r'<h2[^>]*>\s*<a[^>]+href="(/[^"]+)"[^>]*>([\s\S]*?)</a>', art
            )
            if not name_m:
                continue
            repo_path = name_m.group(1).strip().lstrip("/")
            repo_name = (
                re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", name_m.group(2))).strip()
                or repo_path
            )
            desc_m = re.search(r"<p[^>]*>([\s\S]*?)</p>", art)
            description = (
                strip_html(desc_m.group(1)).strip() if desc_m else "No description"
            )
            lang_m = re.search(r'itemprop="programmingLanguage"[^>]*>([^<]+)', art)
            stars_m = re.search(r"([\d,]+)\s*stars\s*today", art)
            total_m = re.findall(r'href="/[^"]+/stargazers"[^>]*>\s*([\d,]+)', art)
            items.append(
                Item(
                    title=description,
                    date=NOW.strftime("%Y-%m-%d"),
                    url=f"https://github.com/{repo_path}",
                    extra={
                        "full_name": repo_path,
                        "name": repo_name,
                        "language": lang_m.group(1).strip() if lang_m else "",
                        "stars": total_m[0].replace(",", "") if total_m else "0",
                        "stars_today": (
                            stars_m.group(1).replace(",", "") if stars_m else "0"
                        ),
                    },
                )
            )
        return items

    def _fetch_skxjz_journal(self) -> list[Item]:
        """水科学进展 (skxjz.nhri.cn) — fetch current issue list, then get real
        online-publication date from the first article page for _cutoff_dt filtering."""
        base_url = "http://skxjz.nhri.cn"
        hdrs = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
        }

        resp = requests.get(self.config["url"], headers=hdrs, timeout=20)
        resp.encoding = resp.apparent_encoding or "utf-8"

        max_items = self.config.get("max_items", 30)
        rgx = re.compile(
            r'class="article-list-title[^"]*"[^>]*>[\s\S]*?'
            r"<a\s+href=['\"](?P<path>/article/doi/[^'\"]+)['\"][^>]*>\s*(?P<title>[\s\S]*?)\s*</a>",
            re.I,
        )
        raw_items: list[tuple[str, str]] = []
        for m in rgx.finditer(resp.text):
            title = re.sub(r"<[^>]+>", "", m.group("title")).strip()
            if not title:
                continue
            raw_items.append((m.group("path"), title))
            if len(raw_items) >= max_items:
                break

        if not raw_items:
            return []

        # Fetch first article page to get real online-publication date
        pub_date = NOW.strftime("%Y-%m-%d")
        source_pub_date: Optional[str] = None
        try:
            detail_resp = requests.get(
                base_url + raw_items[0][0], headers=hdrs, timeout=15
            )
            detail_resp.encoding = "utf-8"
            date_m = re.search(
                r"online[^0-9]*(\d{4}-\d{2}-\d{2})", detail_resp.text, re.I
            )
            if date_m:
                pub_date = date_m.group(1)
                source_pub_date = pub_date
        except Exception:
            pass

        pub_dt = datetime.datetime.strptime(pub_date, "%Y-%m-%d")
        if pub_dt.date() < self._cutoff_dt.date():
            return []

        return [
            Item(
                title=title,
                date=pub_date,
                url=base_url + path,
                extra=(
                    {"source_published_at": source_pub_date} if source_pub_date else {}
                ),
            )
            for path, title in raw_items
        ]

    def _fetch_chinawater_journal(self) -> list[Item]:
        """《中国水利》期刊 (slzg.cbpt.cnki.net) — three-step:
        1. index page → current issue year/issue + UUID params
        2. guokan_list → article list
        3. first article page → real publication date for _cutoff_dt filtering
        """
        base = "https://slzg.cbpt.cnki.net"
        hdrs = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
        }

        index_resp = requests.get(
            f"{base}/portal/journal/portal/client/index", headers=hdrs, timeout=20
        )
        index_resp.encoding = "utf-8"

        issue_matches = re.findall(r"(\d{4})年(\d+)期", index_resp.text)
        if not issue_matches:
            return []
        year, issue = max(issue_matches, key=lambda m: (int(m[0]), int(m[1])))

        uuid_m = re.search(
            r"guokan_list\?year=\d+&issue=\d+&yearId=([^&\"']+)&issueId=([^&\"']+)",
            index_resp.text,
        )
        if not uuid_m:
            return []
        year_id, issue_id = uuid_m.group(1), uuid_m.group(2)

        list_resp = requests.get(
            f"{base}/portal/journal/portal/client/guokan_list"
            f"?year={year}&issue={issue}&yearId={year_id}&issueId={issue_id}",
            headers=hdrs,
            timeout=20,
        )
        list_resp.encoding = "utf-8"

        paper_rgx = re.compile(
            r'href=["\'](?:' + re.escape(base) + r")?"
            r'(/portal/journal/portal/client/paper/([a-f0-9]{32}))["\'][^>]*>'
            r"([^<]{3,200})</a>",
            re.I,
        )
        max_items = self.config.get("max_items", 20)
        raw_items: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for m in paper_rgx.finditer(list_resp.text):
            path, hash_id, raw_title = m.group(1), m.group(2), m.group(3).strip()
            title = html_lib.unescape(raw_title).strip()
            if not title or hash_id in seen:
                continue
            seen.add(hash_id)
            raw_items.append((path, hash_id, title))
            if len(raw_items) >= max_items:
                break

        if not raw_items:
            return []

        # Fetch first article page to get the real publication date
        pub_date = NOW.strftime("%Y-%m-%d")
        source_pub_date: Optional[str] = None
        try:
            detail_resp = requests.get(
                f"{base}{raw_items[0][0]}", headers=hdrs, timeout=15
            )
            detail_resp.encoding = "utf-8"
            date_m = re.search(r"出版时间[：:]\s*(\d{4}-\d{2}-\d{2})", detail_resp.text)
            if date_m:
                pub_date = date_m.group(1)
                source_pub_date = pub_date
        except Exception:
            pass

        pub_dt = datetime.datetime.strptime(pub_date, "%Y-%m-%d")
        if pub_dt.date() < self._cutoff_dt.date():
            return []

        return [
            Item(
                title=title,
                date=pub_date,
                url=f"{base}{path}",
                extra=(
                    {"source_published_at": source_pub_date} if source_pub_date else {}
                ),
            )
            for path, _, title in raw_items
        ]

    def format_items(self, items: list[Item]) -> str:
        if self.name == "github_trending":
            lines = []
            for i, item in enumerate(items):
                e = item.extra
                lang = f' [{e["language"]}]' if e.get("language") else ""
                lines.append(
                    f'{i+1}. **{e.get("full_name", item.title)}**{lang} '
                    f'(total {e.get("stars",0)}, +{e.get("stars_today",0)} today) - {item.title}\n'
                    f"   {item.url}"
                )
            return "\n".join(lines)
        return super().format_items(items)

    # --- DLUT HTML parsing ---
    def _parse_dlut_html(self, page_html: str) -> list[Item]:
        name = self.name
        base_url = self.config.get("base_url", "")
        max_items = self.config.get("max_items", 10)
        date_format = self.config.get("date_format", "standard")
        date_parser = _DATE_PARSERS.get(date_format, _parse_date_standard)
        cutoff = self._cutoff_dt
        items = []

        if date_format == "dlut_news":
            rgx = re.compile(
                r'<li[^>]*class=["\'][^"\']*bg-mask[^"\']*["\'][^>]*>'
                r"[\s\S]*?<time[^>]*>([\s\S]*?)</time>"
                r'[\s\S]*?<h4>\s*<a[^>]+href=["\']([^"\']+)["\'][^>]*>([^<]+)</a>'
                r"[\s\S]*?</li>",
                re.I,
            )
            for m in rgx.finditer(page_html):
                time_html, href, title_raw = m.group(1), m.group(2), m.group(3)
                dt = date_parser(time_html)
                if dt and dt < cutoff:
                    continue
                url = href if href.startswith("http") else base_url + href.lstrip("./")
                items.append(
                    Item(
                        title=title_raw.strip()[:100],
                        date=dt.strftime("%Y-%m-%d") if dt else "unknown",
                        url=url,
                        extra=(
                            {"source_published_at": dt.strftime("%Y-%m-%d")}
                            if dt
                            else {}
                        ),
                    )
                )
                if len(items) >= max_items:
                    break

        elif name == "dlut_sche":
            rgx = re.compile(
                r'<li[^>]*style[^>]*>\s*<a[^>]+href=["\']([^"\']+)["\'][^>]*>([^<]+)</a>'
                r'\s*<span[^>]*class=["\'][^"\']*date[^"\']*["\'][^>]*>([^<]+)</span>',
                re.I,
            )
            for m in rgx.finditer(page_html):
                href, title, date_raw = (
                    m.group(1),
                    m.group(2).strip(),
                    m.group(3).strip(),
                )
                dt = date_parser(date_raw)
                if dt and dt < cutoff:
                    continue
                url = href if href.startswith("http") else base_url + href.lstrip("./")
                items.append(
                    Item(
                        title=title,
                        date=dt.strftime("%Y-%m-%d") if dt else date_raw,
                        url=url,
                        extra=(
                            {"source_published_at": dt.strftime("%Y-%m-%d")}
                            if dt
                            else {}
                        ),
                    )
                )
                if len(items) >= max_items:
                    break

        elif name == "dlut_futureschool":
            rgx = re.compile(
                r"<li[^>]*>"
                r'[\s\S]*?<div[^>]*class=["\'][^"\']*time[^"\']*["\'][^>]*>([\s\S]*?)</div>'
                r'[\s\S]*?<a[^>]+href=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*name[^"\']*["\'][^>]*>'
                r"\s*([^<]+?)\s*</a>[\s\S]*?</li>",
                re.I,
            )
            for m in rgx.finditer(page_html):
                date_html_inner, href, title = (
                    m.group(1),
                    m.group(2),
                    m.group(3).strip(),
                )
                dt = date_parser(date_html_inner)
                if dt and dt < cutoff:
                    continue
                url = href if href.startswith("http") else base_url + href.lstrip("./")
                items.append(
                    Item(
                        title=title,
                        date=dt.strftime("%Y-%m-%d") if dt else "unknown",
                        url=url,
                        extra=(
                            {"source_published_at": dt.strftime("%Y-%m-%d")}
                            if dt
                            else {}
                        ),
                    )
                )
                if len(items) >= max_items:
                    break

        elif name == "dlut_scidep":
            rgx = re.compile(
                r'<li[^>]*>\s*<a[^>]+href=["\']([^"\']+)["\'][^>]*>'
                + _SAME_ANCHOR_GAP
                + r'<div[^>]*class=["\'][^"\']*tz-ul-date[^"\']*["\'][^>]*>('
                + _SAME_ANCHOR_GAP
                + r")</div>"
                + _SAME_ANCHOR_GAP
                + r'<div[^>]*class=["\'][^"\']*tz-ul-tt[^"\']*["\'][^>]*>([^<]+)</div>'
                + _SAME_ANCHOR_GAP
                + r"</a>\s*</li>",
                re.I,
            )
            for m in rgx.finditer(page_html):
                href, date_html_inner, title = (
                    m.group(1),
                    m.group(2),
                    m.group(3).strip(),
                )
                dt = date_parser(date_html_inner)
                if dt and dt < cutoff:
                    continue
                url = href if href.startswith("http") else base_url + href.lstrip("./")
                items.append(
                    Item(
                        title=title,
                        date=dt.strftime("%Y-%m-%d") if dt else "unknown",
                        url=url,
                        extra=(
                            {"source_published_at": dt.strftime("%Y-%m-%d")}
                            if dt
                            else {}
                        ),
                    )
                )
                if len(items) >= max_items:
                    break

        elif name == "dlut_gs":
            # 研究生院“重要通知”：
            # <LI><A href="...">标题</A><SPAN class="date">[日期]</SPAN><DIV class="cb"></DIV></LI>
            # The list page has unclosed <LI> elements in its navigation, so the
            # match is bounded by the notice's own </LI> and a tag-free title.
            rgx = re.compile(
                r"<li[^>]*>\s*<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>([^<]+)</a>"
                r"\s*<span[^>]*class=[\"'][^\"']*date[^\"']*[\"'][^>]*>\s*"
                r"\[?(\d{4}-\d{2}-\d{2})\]?\s*</span>[\s\S]*?</li>",
                re.I,
            )
            for m in rgx.finditer(page_html):
                href, title_raw, date_raw = m.group(1), m.group(2), m.group(3)
                title = html_lib.unescape(re.sub(r"<[^>]+>", "", title_raw)).strip()
                if not title:
                    continue
                dt = date_parser(date_raw)
                if dt and dt < cutoff:
                    continue
                url = href if href.startswith("http") else base_url + href.lstrip("./")
                items.append(
                    Item(
                        title=title,
                        date=dt.strftime("%Y-%m-%d") if dt else date_raw,
                        url=url,
                        extra=(
                            {"source_published_at": dt.strftime("%Y-%m-%d")}
                            if dt
                            else {}
                        ),
                    )
                )
                if len(items) >= max_items:
                    break

        elif name == "dlut_teach":
            # 教务处“通知公告”：列表里的可见文本会被截断，完整标题在 title 属性。
            rgx = re.compile(
                r"<li[^>]*>\s*<a[^>]+href=[\"']([^\"']+)[\"'][^>]*"
                r"\btitle=[\"']([^\"']+)[\"'][^>]*>[\s\S]*?</a>"
                r"\s*<span[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</span>[\s\S]*?</li>",
                re.I,
            )
            for m in rgx.finditer(page_html):
                href, title_raw, date_raw = m.group(1), m.group(2), m.group(3)
                title = html_lib.unescape(title_raw).strip()
                if not title:
                    continue
                dt = date_parser(date_raw)
                if dt and dt < cutoff:
                    continue
                url = href if href.startswith("http") else base_url + href.lstrip("./")
                items.append(
                    Item(
                        title=title,
                        date=dt.strftime("%Y-%m-%d") if dt else date_raw,
                        url=url,
                        extra=(
                            {"source_published_at": dt.strftime("%Y-%m-%d")}
                            if dt
                            else {}
                        ),
                    )
                )
                if len(items) >= max_items:
                    break

        return items


# ---------------------------------------------------------------------------
# APIDataSource — REST API sources (HuggingFace + DLUT recruitment)
# ---------------------------------------------------------------------------
class APIDataSource(DataSource):
    def __init__(self, config: dict, defaults: dict):
        super().__init__(config, defaults)
        self._pending_cursor: Optional[dict] = None

    def _load_cursor(self) -> Optional[dict]:
        cursor_file = _STATE_DIR / f"{self.name}_cursor.json"
        if cursor_file.exists():
            try:
                return json.loads(cursor_file.read_text())
            except Exception:
                return None
        return None

    def commit_cursor(self) -> None:
        if self._pending_cursor is None:
            return
        _STATE_DIR.mkdir(parents=True, exist_ok=True)
        cursor_file = _STATE_DIR / f"{self.name}_cursor.json"
        cursor_file.write_text(json.dumps(self._pending_cursor))
        self._pending_cursor = None

    def fetch(self) -> list[Item]:
        method = self.config.get("method", "GET").upper()
        params = self.config.get("params", {})
        if method == "POST":
            if self.config.get("paginate"):
                return self._finish_fetch(self._fetch_dlut_paginated(params))
            resp = requests.post(self.config["url"], data=params, timeout=20)
        else:
            params_str = {k: str(v) for k, v in params.items()}
            headers = dict(self.config.get("headers", {}))
            headers["User-Agent"] = "DailyInfo-Bot/1.0"
            resp = requests.get(
                self.config["url"], params=params_str, headers=headers, timeout=30
            )
        resp.raise_for_status()
        data = resp.json()

        if self.name.startswith("huggingface_"):
            return self._finish_fetch(self._parse_huggingface(data))
        if self.config.get("parser") == "crossref":
            return self._finish_fetch(self._parse_crossref(data))
        return self._finish_fetch(self._parse_dlut_api(data))

    def _fetch_dlut_paginated(self, base_params: dict) -> list[Item]:
        """Paginate DLUT POST API.

        Uses cursor-based fetching when a saved cursor exists (no time window,
        no duplicates). Falls back to lookback_hours on first run or reset.
        """
        cursor = self._load_cursor()
        max_items = self.config.get("max_items", 100)
        all_items: list[Item] = []
        page = 1
        max_pages = 20

        while page <= max_pages:
            params = {**base_params, "pageNo": page}
            resp = requests.post(self.config["url"], data=params, timeout=20)
            resp.raise_for_status()
            api_data = resp.json()

            obj = api_data.get("object", {}) if isinstance(api_data, dict) else {}
            data_list = obj.get("list", []) if isinstance(obj, dict) else []
            last_page = obj.get("lastPage", True)

            new_items, should_stop = self._parse_dlut_api_rows(data_list, cursor=cursor)
            all_items.extend(new_items)

            if should_stop or last_page or (max_items and len(all_items) >= max_items):
                break
            page += 1

        result = all_items[:max_items] if max_items else all_items

        # Stage the cursor — only written to disk when commit_cursor() is called
        # (i.e. after run_pipelines confirms the briefing was saved successfully).
        if result:
            newest = result[0]  # API returns newest first
            self._pending_cursor = {
                "last_id": newest.extra.get("item_id", ""),
                "last_time": newest.extra.get("item_time", newest.date),
            }

        return result

    @staticmethod
    def _crossref_date(row: dict) -> Optional[datetime.datetime]:
        """Return the best date for deciding whether a Crossref item is new."""
        for key in (
            "published-online",
            "created",
            "deposited",
            "indexed",
            "published",
            "published-print",
            "issued",
        ):
            value = row.get(key) or {}
            parts = (value.get("date-parts") or [[]])[0]
            try:
                if len(parts) >= 3:
                    return datetime.datetime(parts[0], parts[1], parts[2])
                if len(parts) >= 2:
                    return datetime.datetime(parts[0], parts[1], 1)
                if len(parts) >= 1:
                    return datetime.datetime(parts[0], 1, 1)
            except (ValueError, TypeError):
                continue
        return None

    def _parse_crossref(self, api_data: dict) -> list[Item]:
        """Crossref REST API (/works) — returns English titles with publication dates."""
        rows = api_data.get("message", {}).get("items", [])
        max_items = self.config.get("max_items", 20)
        items: list[Item] = []
        for row in rows:
            titles = row.get("title") or []
            title = titles[0] if titles else ""
            if not title:
                continue
            dt = self._crossref_date(row)
            if dt and dt < self._cutoff_dt:
                continue
            source_dt = self._crossref_publication_date(row)
            items.append(
                Item(
                    title=title,
                    date=dt.strftime("%Y-%m-%d") if dt else NOW.strftime("%Y-%m-%d"),
                    url=row.get("URL", ""),
                    extra={
                        "doi": row.get("DOI", ""),
                        **(
                            {"source_published_at": source_dt.strftime("%Y-%m-%d")}
                            if source_dt
                            else {}
                        ),
                    },
                )
            )
            if len(items) >= max_items:
                break

        chinese_title_url = self.config.get("chinese_title_url", "")
        if chinese_title_url and items:
            self._enrich_chinese_titles(items, chinese_title_url)

        return items

    @staticmethod
    def _crossref_publication_date(row: dict) -> Optional[datetime.datetime]:
        """Return only Crossref publication fields, not deposit/index times."""
        for key in ("published-online", "published", "published-print", "issued"):
            value = row.get(key) or {}
            parts = (value.get("date-parts") or [[]])[0]
            try:
                if len(parts) >= 3:
                    return datetime.datetime(parts[0], parts[1], parts[2])
                if len(parts) >= 2:
                    return datetime.datetime(parts[0], parts[1], 1)
                if len(parts) >= 1:
                    return datetime.datetime(parts[0], 1, 1)
            except (ValueError, TypeError):
                continue
        return None

    _CHINESE_TITLE_RGX = re.compile(
        r'<meta[^>]+name=["\']twitter:title["\'][^>]+content=["\']([^"\']+)["\']',
        re.I,
    )

    def _enrich_chinese_titles(self, items: list[Item], url_template: str) -> None:
        """Fetch Chinese titles from per-article pages and replace English titles in-place."""
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
        }
        for item in items:
            doi = item.extra.get("doi", "")
            if not doi:
                continue
            url = url_template.format(doi=doi)
            try:
                resp = requests.get(url, headers=headers, timeout=15)
                if resp.ok:
                    m = self._CHINESE_TITLE_RGX.search(resp.text)
                    if m:
                        item.title = html_lib.unescape(m.group(1)).strip()
            except Exception:
                pass

    def _parse_huggingface(self, data) -> list[Item]:
        extract = self.config.get("extract", {})
        field_map = extract.get("fields", {})
        max_items = self.config.get("max_items", 25)
        if not isinstance(data, list):
            data = []
        items = []
        for row in data[:max_items]:
            extracted = {out_k: row.get(src_k) for out_k, src_k in field_map.items()}
            repo_id = (
                row.get("id") or extracted.get("repo_id") or extracted.get("name", "")
            )
            extracted["repo_id"] = str(repo_id).strip() if repo_id else ""
            name = extracted.get("name", "") or extracted["repo_id"]
            items.append(
                Item(
                    title=name,
                    date=NOW.strftime("%Y-%m-%d"),
                    url=f"https://huggingface.co/{name}",
                    extra=extracted,
                )
            )
        return items

    def _parse_dlut_api_rows(
        self, data_list: list, cursor: Optional[dict] = None
    ) -> tuple[list[Item], bool]:
        """Process a list of rows from a DLUT API page.

        Returns (new_items, should_stop).

        Cursor mode (cursor provided): stop when the previously-seen item is
        reached (matched by ID, or by timestamp as fallback). No time window.

        Lookback mode (no cursor): stop when an item older than the lookback
        cutoff is encountered (original behaviour).
        """
        extract = self.config.get("extract", {})
        field_map = extract.get("fields", {})
        list_url = self.config.get("list_url", self.config.get("url", ""))
        items: list[Item] = []
        should_stop = False

        cursor_id = (cursor or {}).get("last_id", "")
        cursor_time_str = (cursor or {}).get("last_time", "")
        cursor_dt: Optional[datetime.datetime] = None
        if cursor_time_str:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    cursor_dt = datetime.datetime.strptime(cursor_time_str[:19], fmt)
                    break
                except ValueError:
                    pass

        for row in data_list:
            if not isinstance(row, dict):
                continue
            title = row.get(field_map.get("title", "title"), "").strip()
            date_val = row.get(field_map.get("date", "date"), "")
            deadline_val = row.get(field_map.get("deadline", "deadline"), "")
            item_id = row.get("id", "")
            item_id = str(item_id).strip() if item_id is not None else ""
            if not title:
                continue
            dt: Optional[datetime.datetime] = None
            if isinstance(date_val, str) and date_val:
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
                    try:
                        dt = datetime.datetime.strptime(date_val[:19], fmt)
                        break
                    except ValueError:
                        pass
            if cursor:
                # Cursor mode: stop at the previously-seen item
                if cursor_id and item_id == cursor_id:
                    should_stop = True
                    break
                if cursor_dt and dt and dt < cursor_dt:
                    # Fallback: timestamp strictly before cursor → already seen
                    should_stop = True
                    break
            else:
                # Lookback mode: skip items older than the time cutoff
                if dt and dt < self._cutoff_dt:
                    should_stop = True
                    continue

            deadline_dt = _parse_date_dlut_recruitment(deadline_val)
            if _is_expired_deadline(deadline_dt):
                continue

            source_published_at = self._dlut_source_published_at(
                row, field_map, date_val, dt
            )
            items.append(
                Item(
                    title=title[:100],
                    date=(
                        dt.strftime("%Y-%m-%d")
                        if dt
                        else (date_val[:10] if date_val else "unknown")
                    ),
                    url=list_url,
                    extra={
                        "item_id": item_id,
                        "item_time": date_val,
                        **(
                            {
                                "source_published_at": source_published_at.strftime(
                                    "%Y-%m-%d"
                                )
                            }
                            if source_published_at
                            else {}
                        ),
                        "deadline": (
                            deadline_dt.strftime("%Y-%m-%d")
                            if deadline_dt
                            else (deadline_val[:10] if deadline_val else "")
                        ),
                    },
                )
            )

        return items, should_stop

    @staticmethod
    def _parse_api_datetime(value) -> Optional[datetime.datetime]:
        if isinstance(value, datetime.datetime):
            return value
        if not isinstance(value, str) or not value.strip():
            return None
        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
            "%Y/%m/%d",
            "%Y-%m-%dT%H:%M:%S",
        ):
            try:
                return datetime.datetime.strptime(value[:19], fmt)
            except ValueError:
                pass
        return None

    def _dlut_source_published_at(
        self, row: dict, field_map: dict, date_val, parsed_date
    ) -> Optional[datetime.datetime]:
        explicit_field = field_map.get("source_published_at")
        if explicit_field:
            return self._parse_api_datetime(row.get(explicit_field))
        date_field = field_map.get("date", "date").lower()
        if any(token in date_field for token in ("publish", "created", "create")):
            return parsed_date
        for key in (
            "publishTime",
            "publishDate",
            "publishedAt",
            "published_at",
            "createTime",
            "createdAt",
        ):
            source_date = self._parse_api_datetime(row.get(key))
            if source_date is not None:
                return source_date
        return None

    def _parse_dlut_api(self, api_data) -> list[Item]:
        max_items = self.config.get("max_items", 10)
        data_list: list = []
        if isinstance(api_data, dict):
            if "object" in api_data and isinstance(api_data["object"], dict):
                data_list = api_data["object"].get("list", [])
            elif "list" in api_data:
                data_list = api_data["list"]
        elif isinstance(api_data, list):
            data_list = api_data

        items, _ = self._parse_dlut_api_rows(data_list)
        return items[:max_items] if max_items else items

    def format_items(self, items: list[Item]) -> str:
        if self.name == "huggingface_models":
            return "\n".join(
                f'{i+1}. **{item.extra.get("name","")}**'
                f'{" ("+item.extra["task"]+")" if item.extra.get("task") else ""}'
                f' - likes {item.extra.get("likes",0)}, downloads {item.extra.get("downloads",0)}'
                for i, item in enumerate(items)
            )
        if self.name == "huggingface_datasets":
            return "\n".join(
                f'{i+1}. **{item.extra.get("name","")}**'
                f' - likes {item.extra.get("likes",0)}, downloads {item.extra.get("downloads",0)}'
                for i, item in enumerate(items)
            )
        if self.name == "huggingface_spaces":
            return "\n".join(
                f'{i+1}. **{item.extra.get("name","")}**'
                f'{" ["+item.extra["sdk"]+"]" if item.extra.get("sdk") else ""}'
                f' - likes {item.extra.get("likes",0)}'
                for i, item in enumerate(items)
            )
        if self.name.startswith("dlut_") and any(
            item.extra.get("deadline") for item in items
        ):
            return "\n".join(
                f"{i+1}. [{item.date}] {item.title}"
                f"{' | 截止: ' + item.extra['deadline'] if item.extra.get('deadline') else ''}"
                for i, item in enumerate(items)
            )
        return super().format_items(items)
