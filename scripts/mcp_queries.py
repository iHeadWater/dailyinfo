"""Transport-independent read-only queries with an explicit visibility policy."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, ROUND_HALF_UP, localcontext
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Callable, TypeVar

from .publication.delivery import DeliveryStateStore
from .publication.models import CANONICAL_CATEGORIES
from .publication.serialization import (
    briefing_to_dict,
    bundle_content_hash,
    datetime_to_iso,
    item_to_dict,
)
from .publication.store import CorruptPublicationError, PublicationStore
from .publication.validation import validate_category, validate_id
from .conference_selection import select_featured_snapshot

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_CONFERENCE_MIRROR_BYTES = 256 * 1024 * 1024
MAX_RESPONSE_BYTES = 256 * 1024
# Asia/Shanghai has no DST; a fixed offset avoids depending on tzdata in the
# read-only container, mirroring the myopenclaw digest.
_CST = timezone(timedelta(hours=8))
T = TypeVar("T")


class QueryError(ValueError):
    """A public error code, deliberately without paths or stored content."""


class _BoundedStore(PublicationStore):
    def __init__(self, root):
        super().__init__(root)
        self._item_indexes = ContextVar("mcp_item_indexes", default=None)

    @contextmanager
    def read_snapshot(self):
        token = self._item_indexes.set({})
        try:
            yield
        finally:
            self._item_indexes.reset(token)

    def _find_item_records(self, item_id, category=None):
        indexes = self._item_indexes.get()
        if indexes is None:
            return super()._find_item_records(item_id, category)
        if category is not None:
            validate_category(category)
        if category not in indexes:
            base = self.root / "items"
            if category is not None:
                base = base / category
            records = {}
            for path in base.rglob("*.json"):
                if not path.exists():
                    continue
                item = self._read_item(path)
                if category is not None and item.category != category:
                    raise CorruptPublicationError("Item category mismatch")
                records.setdefault(item.id, []).append((item, path))
            indexes[category] = records
        return indexes[category].get(item_id, [])

    def _read_json(self, path: Path):
        with path.open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise CorruptPublicationError("canonical file exceeds read limit")
        return json.loads(raw)


def _digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _page(cursor, scope, version, total):
    if cursor is None:
        return 0
    try:
        if not isinstance(cursor, str) or len(cursor) > 1024:
            raise ValueError
        value = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if value["scope"] != _digest(scope):
            raise ValueError
        offset = value["offset"]
        if type(offset) is not int or offset < 0 or offset > total:
            raise ValueError
        if value["version"] != version:
            raise QueryError("STALE_CURSOR")
        return offset
    except QueryError:
        raise
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise QueryError("INVALID_CURSOR") from None


def _cursor(scope, version, offset):
    raw = json.dumps(
        {"scope": _digest(scope), "version": version, "offset": offset}
    ).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _limit(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise QueryError("INVALID_ARGUMENT")


def _day(value):
    if value is None:
        return None
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise QueryError("INVALID_ARGUMENT") from None


class ReadOnlyQueries:
    def __init__(
        self,
        root: Path,
        allowed_sinks=("discord",),
        *,
        visibility="delivered",
        funding_dir=None,
        conference_stats_dir=None,
        conference_source_cfgs=None,
    ):
        self.root = Path(root)
        if visibility not in {"delivered", "generated"}:
            raise ValueError("Invalid content visibility")
        self.visibility = visibility
        self.allowed_sinks = tuple(allowed_sinks)
        if not self.allowed_sinks or set(self.allowed_sinks) - {"discord", "web"}:
            raise ValueError("Invalid configured delivery channels")
        self.store = _BoundedStore(self.root / "publications")
        self.deliveries = DeliveryStateStore(self.root / "deliveries")
        self.funding_dir = Path(funding_dir) if funding_dir is not None else None
        self.conference_stats_dir = (
            Path(conference_stats_dir) if conference_stats_dir is not None else None
        )
        self.conference_source_cfgs = (
            dict(conference_source_cfgs)
            if conference_source_cfgs is not None
            else None
        )

    def _signature(self):
        """Observe existing files only; unlike a producer, never create a lock."""
        entries = []
        directories = (
            ("publications", "deliveries")
            if self.visibility == "delivered"
            else ("publications",)
        )
        for name in directories:
            base = self.root / name
            if base.is_symlink():
                raise OSError("symlinked data directory")
            if not base.exists():
                continue
            for path in base.rglob("*"):
                if path.is_symlink():
                    raise OSError("symlinked data entry")
                if not path.is_file() or path.suffix not in {".json", ".md"}:
                    continue
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                    raise OSError("unsupported data entry")
                entries.append(
                    (
                        str(path.relative_to(self.root)),
                        # 不要用 st_ino：Docker Desktop 的 virtiofs 绑定挂载在容器内
                        # stat 同一文件会返回不同 inode，于是两次签名必然不相等，
                        # 每次只读查询都退化成 CONTENT_CHANGED（2026-11-15 实测）。
                        info.st_mtime_ns,
                        info.st_size,
                    )
                )
                if len(entries) > 100000:
                    raise OSError("catalog exceeds scan limit")
        if self.conference_stats_dir is not None:
            base = self.conference_stats_dir
            if base.is_symlink() or (base.exists() and not base.is_dir()):
                raise OSError("invalid conference statistics directory")
            mirror = base / "conference_stats.sqlite3"
            if mirror.exists() or mirror.is_symlink():
                if mirror.is_symlink():
                    raise OSError("symlinked conference mirror")
                info = mirror.stat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_size > MAX_CONFERENCE_MIRROR_BYTES
                ):
                    raise OSError("invalid conference mirror")
                entries.append(
                    (
                        "conference_stats/conference_stats.sqlite3",
                        info.st_mtime_ns,
                        info.st_size,
                    )
                )
        return sorted(entries)

    def _consistent(self, operation: Callable[[], T]) -> T:
        for _ in range(2):
            try:
                before = self._signature()
                with self.store.read_snapshot():
                    result = operation()
                if before == self._signature():
                    if (
                        len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
                        > MAX_RESPONSE_BYTES
                    ):
                        raise QueryError("CONTENT_TOO_LARGE")
                    return result
            except QueryError:
                raise
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                raise QueryError("CONTENT_UNAVAILABLE") from None
        raise QueryError("CONTENT_CHANGED")

    def _sink(self, sink):
        if self.visibility == "generated":
            if sink is not None:
                raise QueryError("INVALID_ARGUMENT")
            return None
        sink = sink or self.allowed_sinks[0]
        if sink not in self.allowed_sinks:
            raise QueryError("INVALID_ARGUMENT")
        return sink

    def _identity(self, identity):
        try:
            validate_id(identity)
        except ValueError:
            raise QueryError("INVALID_ARGUMENT") from None

    def _delivery(self, identity, sink):
        if self.visibility == "generated":
            return {"content_state": "generated", "sink": None, "delivered_at": None}
        state = self.deliveries.load(identity, sink)
        if state is None or state.status != "success":
            return None
        return {
            "content_state": "delivered",
            "sink": sink,
            "delivered_at": datetime_to_iso(state.delivered_at),
        }

    def _bundle(self, identity, sink):
        delivery = self._delivery(identity, sink)
        if delivery is None:
            raise QueryError("NOT_FOUND")
        try:
            bundle = self.store.load_bundle(identity)
        except FileNotFoundError:
            raise QueryError("NOT_FOUND") from None
        return bundle, delivery

    def list_briefings(
        self,
        date_from=None,
        date_to=None,
        categories=None,
        sink=None,
        limit=20,
        cursor=None,
    ):
        start, end = _day(date_from), _day(date_to)
        if start and end and start > end:
            raise QueryError("INVALID_ARGUMENT")
        if categories is not None and (
            not isinstance(categories, list)
            or any(c not in CANONICAL_CATEGORIES for c in categories)
        ):
            raise QueryError("INVALID_ARGUMENT")
        _limit(limit, 100)
        sink = self._sink(sink)
        selected = sorted(set(categories)) if categories is not None else None
        scope = ["briefings", self.visibility, start, end, selected, sink]

        def read():
            rows = []
            for briefing in self.store.list_briefings(categories=selected):
                day = briefing.date.isoformat()
                if (start and day < start) or (end and day > end):
                    continue
                delivery = self._delivery(briefing.id, sink)
                if delivery:
                    rows.append(
                        {
                            "id": briefing.id,
                            "date": day,
                            "category": briefing.category,
                            "title": briefing.title,
                            "item_count": len(briefing.item_ids),
                            **delivery,
                        }
                    )
            rows.sort(key=lambda row: (row["date"], row["id"]), reverse=True)
            version = _digest(rows)
            offset = _page(cursor, scope, version, len(rows))
            next_offset = offset + limit
            return {
                "briefings": rows[offset:next_offset],
                "total": len(rows),
                "sink": sink,
                "visibility": self.visibility,
                "next_cursor": (
                    _cursor(scope, version, next_offset)
                    if next_offset < len(rows)
                    else None
                ),
            }

        return self._consistent(read)

    def get_briefing(self, briefing_id, sink=None, limit=12000, cursor=None):
        self._identity(briefing_id)
        _limit(limit, 20000)
        sink = self._sink(sink)
        scope = ["body", self.visibility, briefing_id, sink]

        def read():
            bundle, delivery = self._bundle(briefing_id, sink)
            version = bundle_content_hash(bundle)
            value = briefing_to_dict(bundle.briefing)
            body = value.pop("body")
            offset = _page(cursor, scope, version, len(body))
            next_offset = offset + limit
            return {
                **value,
                **delivery,
                "body": body[offset:next_offset],
                "body_total_chars": len(body),
                "content_version": version,
                "next_cursor": (
                    _cursor(scope, version, next_offset)
                    if next_offset < len(body)
                    else None
                ),
            }

        return self._consistent(read)

    # ------------------------------------------------------------------
    # funding notices (generated-only, backed by the producer's ledger)
    # ------------------------------------------------------------------

    def list_funding_notices(
        self,
        deadline_within_days=None,
        include_expired=False,
        include_undated=True,
        limit=100,
        cursor=None,
        as_of=None,
    ):
        if self.visibility != "generated":
            raise QueryError("NOT_FOUND")
        if self.funding_dir is None:
            raise QueryError("CONTENT_UNAVAILABLE")
        _limit(limit, 500)
        if deadline_within_days is not None and (
            type(deadline_within_days) is not int or deadline_within_days < 0
        ):
            raise QueryError("INVALID_ARGUMENT")
        if type(include_expired) is not bool or type(include_undated) is not bool:
            raise QueryError("INVALID_ARGUMENT")

        today = self._funding_today(as_of)
        ledger = self._read_funding_ledger()
        rows = self._funding_rows(
            ledger,
            today,
            deadline_within_days,
            include_expired,
            include_undated,
        )
        version = _digest(rows)
        scope = [
            "funding",
            today.isoformat(),
            deadline_within_days,
            include_expired,
            include_undated,
        ]
        offset = _page(cursor, scope, version, len(rows))
        next_offset = offset + limit
        result = {
            "today": today.isoformat(),
            "notices": rows[offset:next_offset],
            "total": len(rows),
            "next_cursor": (
                _cursor(scope, version, next_offset)
                if next_offset < len(rows)
                else None
            ),
        }
        if (
            len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
            > MAX_RESPONSE_BYTES
        ):
            raise QueryError("CONTENT_TOO_LARGE")
        return result

    def _funding_today(self, as_of):
        if as_of is None:
            return datetime.now(_CST).date()
        if isinstance(as_of, datetime):
            if as_of.tzinfo is None or as_of.utcoffset() is None:
                raise QueryError("INVALID_ARGUMENT")
            return as_of.astimezone(_CST).date()
        if isinstance(as_of, date):
            return as_of
        if isinstance(as_of, str):
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of):
                    raise ValueError
                return date.fromisoformat(as_of)
            except ValueError:
                raise QueryError("INVALID_ARGUMENT") from None
        raise QueryError("INVALID_ARGUMENT")

    def _read_funding_ledger(self):
        from .funding_ledger import LEDGER_NAME

        path = self.funding_dir / LEDGER_NAME
        for _ in range(2):
            try:
                if path.is_symlink():
                    raise OSError("symlinked funding ledger")
                before = path.stat()
                if not stat.S_ISREG(before.st_mode):
                    raise OSError("funding ledger is not a regular file")
                raw = path.read_bytes()
                if len(raw) > MAX_FILE_BYTES:
                    raise QueryError("CONTENT_TOO_LARGE")
                data = json.loads(raw)
                after = path.stat()
            except QueryError:
                raise
            except (OSError, ValueError, UnicodeError):
                raise QueryError("CONTENT_UNAVAILABLE") from None
            if (before.st_mtime_ns, before.st_size) == (
                after.st_mtime_ns,
                after.st_size,
            ):
                if not isinstance(data, dict):
                    raise QueryError("CONTENT_UNAVAILABLE")
                return data
        raise QueryError("CONTENT_CHANGED")

    def _funding_rows(
        self,
        ledger,
        today,
        deadline_within_days,
        include_expired,
        include_undated,
    ):
        from .funding_ledger import is_stale_undated
        from .publication.validation import validate_public_source_url

        rows = []
        for url, record in ledger.items():
            if not isinstance(url, str) or not isinstance(record, dict):
                raise QueryError("CONTENT_UNAVAILABLE")
            try:
                validate_public_source_url(url)
            except ValueError:
                raise QueryError("CONTENT_UNAVAILABLE") from None
            deadline = self._funding_deadline(record.get("deadline"))
            days_left = (deadline - today).days if deadline is not None else None
            if days_left is not None and days_left < 0 and not include_expired:
                continue
            if (
                days_left is None
                and is_stale_undated(record, today)
                and not include_expired
            ):
                continue
            if days_left is None and not include_undated:
                continue
            if deadline_within_days is not None and (
                days_left is None or days_left < 0 or days_left > deadline_within_days
            ):
                continue
            rows.append(
                {
                    "url": url,
                    "title": self._funding_text(record.get("title")),
                    "source": self._funding_text(record.get("source")),
                    "notice_type": self._funding_text(
                        record.get("notice_type"), default="其他"
                    ),
                    "deadline": deadline.isoformat() if deadline else None,
                    "deadline_kind": self._funding_kind(record.get("deadline_kind")),
                    "days_left": days_left,
                    "summary": self._funding_text(record.get("summary")),
                    "first_seen": self._funding_optional_text(record.get("first_seen")),
                    "published": self._funding_optional_text(record.get("published")),
                    "extract_status": self._funding_status(
                        record.get("extract_status")
                    ),
                }
            )
        rows.sort(
            key=lambda row: (
                row["deadline"] is None,
                row["deadline"] or "9999-12-31",
                row["title"],
                row["url"],
            )
        )
        return rows

    @staticmethod
    def _funding_text(value, *, default=""):
        if value is None:
            return default
        if not isinstance(value, str):
            raise QueryError("CONTENT_UNAVAILABLE")
        return value

    @staticmethod
    def _funding_optional_text(value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise QueryError("CONTENT_UNAVAILABLE")
        return value

    @staticmethod
    def _funding_kind(value):
        if value is None:
            return None
        if value not in {"internal", "official"}:
            raise QueryError("CONTENT_UNAVAILABLE")
        return value

    @staticmethod
    def _funding_status(value):
        if value is None:
            return "ok"
        if value not in {"ok", "failed", "skipped"}:
            raise QueryError("CONTENT_UNAVAILABLE")
        return value

    @staticmethod
    def _funding_deadline(value):
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise QueryError("CONTENT_UNAVAILABLE")
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise QueryError("CONTENT_UNAVAILABLE") from None

    def get_item(self, briefing_id, item_id, sink=None):
        self._identity(briefing_id)
        self._identity(item_id)
        sink = self._sink(sink)

        def read():
            bundle, delivery = self._bundle(briefing_id, sink)
            for item in bundle.items:
                if item.id == item_id:
                    value = item_to_dict(item)
                    # Other memberships may refer to briefings not yet delivered.
                    value["briefing_ids"] = [briefing_id]
                    return {"briefing_id": briefing_id, "item": value, **delivery}
            raise QueryError("NOT_FOUND")

        return self._consistent(read)

    # ------------------------------------------------------------------
    # Conference statistics (generated-only, read-only archive mirror)
    # ------------------------------------------------------------------
    def _conference_require_generated(self):
        if self.visibility != "generated":
            raise QueryError("NOT_FOUND")

    @staticmethod
    def _conference_meta(snapshot):
        return {
            "snapshot_id": snapshot["snapshot_id"],
            "source": snapshot["source"],
            "display_name": snapshot["display_name"],
            "snapshot_date": snapshot["snapshot_date"],
            "track": snapshot["track"],
            "denominator_papers": snapshot["denominator_papers"],
            "record_count": snapshot["record_count"],
            "duplicate_records": snapshot["duplicate_records"],
            "provider": snapshot["provider"],
            "program_url": snapshot["program_url"],
            "feed_sha256": snapshot["feed_sha256"],
        }

    @staticmethod
    def _conference_institution_payload(row):
        return {
            "rank": row["rank"],
            "institution": row["institution"],
            "papers": row["papers"],
            "fractional_papers": row["fractional_papers"],
            "pct_of_papers": row["pct_of_papers"],
            "unmapped": bool(row["unmapped"]),
            "country": row["country"],
            "sector": row["sector"],
        }

    @contextmanager
    def _conference_connection(self):
        if self.conference_stats_dir is None:
            raise QueryError("CONTENT_UNAVAILABLE")
        directory = self.conference_stats_dir
        if directory.is_symlink() or not directory.is_dir():
            raise QueryError("CONTENT_UNAVAILABLE")
        path = directory / "conference_stats.sqlite3"
        fd = None
        connection = None
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size > MAX_CONFERENCE_MIRROR_BYTES
            ):
                raise QueryError("CONTENT_UNAVAILABLE")
            fd_path = (
                f"/dev/fd/{fd}" if os.path.exists("/dev/fd") else f"/proc/self/fd/{fd}"
            )
            connection = sqlite3.connect(
                f"file:{fd_path}?mode=ro&immutable=1", uri=True, timeout=5.0
            )
        except QueryError:
            raise
        except (OSError, sqlite3.Error):
            raise QueryError("CONTENT_UNAVAILABLE") from None
        finally:
            if connection is None and fd is not None:
                os.close(fd)
                fd = None
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        except QueryError:
            raise
        except sqlite3.Error:
            raise QueryError("CONTENT_UNAVAILABLE") from None
        finally:
            connection.close()
            if fd is not None:
                os.close(fd)

    def _conference_source_configs(self):
        if self.conference_source_cfgs is None:
            try:
                from .sources_config import load_config

                config_path = Path(__file__).resolve().parents[1] / "config" / "sources.json"
                cfg = load_config(config_path, subscribed=False)
                self.conference_source_cfgs = {
                    source["name"]: source
                    for source in cfg.get("sources", [])
                    if isinstance(source, dict)
                    and source.get("category") == "conference"
                    and isinstance(source.get("name"), str)
                }
            except Exception:
                self.conference_source_cfgs = {}
        return self.conference_source_cfgs

    def _resolve_conference_snapshot(self, connection, source, snapshot_date):
        clauses = []
        params = []
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if snapshot_date is not None:
            clauses.append("snapshot_date = ?")
            params.append(snapshot_date)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = connection.execute(
            "SELECT * FROM archive_snapshots" + where,
            params,
        ).fetchall()
        snapshot = select_featured_snapshot(
            [dict(row) for row in rows],
            self._conference_source_configs(),
            source=source,
            snapshot_date=snapshot_date,
        )
        if snapshot is None:
            raise QueryError("NOT_FOUND")
        return snapshot

    @staticmethod
    def _conference_delta(connection, snapshot, canonical, fields):
        previous_row = connection.execute(
            "SELECT * FROM archive_snapshots WHERE source = ? "
            "AND snapshot_date < ? ORDER BY snapshot_date DESC, "
            "fetched_at_ms DESC LIMIT 1",
            (snapshot["source"], snapshot["snapshot_date"]),
        ).fetchone()
        if previous_row is None:
            return {
                "previous_snapshot_date": None,
                "first_snapshot": True,
                "added_papers": 0,
                "removed_papers": 0,
                "top_institutions_entered": [],
                "top_institutions_dropped": [],
                "top_fields_entered": [],
                "top_fields_dropped": [],
            }
        previous = dict(previous_row)
        added_papers = connection.execute(
            "SELECT COUNT(*) FROM archive_papers current "
            "WHERE current.snapshot_id = ? AND NOT EXISTS ("
            "SELECT 1 FROM archive_papers prior WHERE prior.snapshot_id = ? "
            "AND prior.paper_id = current.paper_id)",
            (snapshot["snapshot_id"], previous["snapshot_id"]),
        ).fetchone()[0]
        removed_papers = connection.execute(
            "SELECT COUNT(*) FROM archive_papers prior "
            "WHERE prior.snapshot_id = ? AND NOT EXISTS ("
            "SELECT 1 FROM archive_papers current WHERE current.snapshot_id = ? "
            "AND current.paper_id = prior.paper_id)",
            (previous["snapshot_id"], snapshot["snapshot_id"]),
        ).fetchone()[0]
        previous_institutions = [
            row["institution"]
            for row in connection.execute(
                "SELECT institution FROM archive_institutions "
                "WHERE snapshot_id = ? AND unmapped = 0 ORDER BY papers DESC, "
                "CAST(fractional_papers AS REAL) DESC, institution ASC LIMIT 10",
                (previous["snapshot_id"],),
            )
        ]
        previous_fields = [
            row["field"]
            for row in connection.execute(
                "SELECT field FROM archive_fields WHERE snapshot_id = ? "
                "AND field != '未分类' ORDER BY papers DESC, field ASC LIMIT 10",
                (previous["snapshot_id"],),
            )
        ]
        current_top_institutions = [row["institution"] for row in canonical[:10]]
        current_top_fields = [
            row["field"] for row in fields if row["field"] != "未分类"
        ][:10]
        return {
            "previous_snapshot_date": previous["snapshot_date"],
            "first_snapshot": False,
            "added_papers": int(added_papers),
            "removed_papers": int(removed_papers),
            "top_institutions_entered": [
                name
                for name in current_top_institutions
                if name not in previous_institutions
            ],
            "top_institutions_dropped": [
                name
                for name in previous_institutions
                if name not in current_top_institutions
            ],
            "top_fields_entered": [
                field for field in current_top_fields if field not in previous_fields
            ],
            "top_fields_dropped": [
                field for field in previous_fields if field not in current_top_fields
            ],
        }

    def conference_overview(self, source=None, snapshot_date=None):
        source = _conf_text(source, "source")
        snapshot_date = _day(snapshot_date)
        self._conference_require_generated()

        def read():
            with self._conference_connection() as connection:
                snapshot = self._resolve_conference_snapshot(
                    connection, source, snapshot_date
                )
                snapshot_id = snapshot["snapshot_id"]
                connection.create_aggregate("fraction_sum", 1, _FractionSum)
                field_count = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM archive_fields WHERE snapshot_id = ?",
                        (snapshot_id,),
                    ).fetchone()[0]
                )
                topic_missing_papers = int(
                    connection.execute(
                        "SELECT COALESCE(SUM(papers), 0) FROM archive_fields "
                        "WHERE snapshot_id = ? AND field = '未分类'",
                        (snapshot_id,),
                    ).fetchone()[0]
                )
                fields = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT field, field_group, papers FROM archive_fields "
                        "WHERE snapshot_id = ? ORDER BY papers DESC, field ASC "
                        "LIMIT 200",
                        (snapshot_id,),
                    )
                ]
                field_groups = [
                    (row["field_group"], int(row["papers"]))
                    for row in connection.execute(
                        "SELECT field_group, SUM(papers) AS papers "
                        "FROM archive_fields WHERE snapshot_id = ? "
                        "GROUP BY field_group "
                        "ORDER BY SUM(papers) DESC, field_group ASC LIMIT 200",
                        (snapshot_id,),
                    )
                ]
                canonical = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT * FROM archive_institutions WHERE snapshot_id = ? "
                        "AND unmapped = 0 ORDER BY rank ASC, papers DESC, "
                        "CAST(fractional_papers AS REAL) DESC, institution ASC "
                        "LIMIT 10",
                        (snapshot_id,),
                    )
                ]
                unmapped_rows = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT * FROM archive_institutions WHERE snapshot_id = ? "
                        "AND unmapped = 1 ORDER BY papers DESC, "
                        "CAST(fractional_papers AS REAL) DESC, institution ASC "
                        "LIMIT 10",
                        (snapshot_id,),
                    )
                ]
                counts = {
                    bool(row["unmapped"]): int(row["count"])
                    for row in connection.execute(
                        "SELECT unmapped, COUNT(*) AS count "
                        "FROM archive_institutions WHERE snapshot_id = ? "
                        "GROUP BY unmapped",
                        (snapshot_id,),
                    )
                }
                canonical_count = counts.get(False, 0)
                unmapped_count = counts.get(True, 0)
                denominator = int(snapshot["denominator_papers"])
                total_by_flag = {
                    bool(row["unmapped"]): _conf_fraction(row["total"])
                    for row in connection.execute(
                        "SELECT i.unmapped AS unmapped, "
                        "fraction_sum(pi.share) AS total "
                        "FROM archive_paper_institutions pi JOIN "
                        "archive_institutions i ON i.snapshot_id = pi.snapshot_id "
                        "AND i.institution = pi.institution "
                        "WHERE pi.snapshot_id = ? GROUP BY i.unmapped",
                        (snapshot_id,),
                    )
                }
                canonical_fractional = total_by_flag.get(False, Fraction(0))
                unmapped_fractional = total_by_flag.get(True, Fraction(0))
                sector_fractional = {
                    row["sector"]: _conf_fraction(row["total"])
                    for row in connection.execute(
                        "SELECT i.sector AS sector, "
                        "fraction_sum(pi.share) AS total "
                        "FROM archive_paper_institutions pi JOIN "
                        "archive_institutions i ON i.snapshot_id = pi.snapshot_id "
                        "AND i.institution = pi.institution "
                        "WHERE pi.snapshot_id = ? AND i.unmapped = 0 "
                        "AND i.sector != '' GROUP BY i.sector",
                        (snapshot_id,),
                    )
                }
                known_fractional = canonical_fractional + unmapped_fractional
                if known_fractional > denominator:
                    raise QueryError("CONTENT_UNAVAILABLE")
                unknown_fractional = Fraction(denominator) - known_fractional
                field_items = [
                    {
                        "field": row["field"],
                        "field_group": row["field_group"],
                        "papers": int(row["papers"]),
                        "pct_of_papers": _conf_pct(int(row["papers"]), denominator),
                    }
                    for row in fields
                ]
                field_group_items = [
                    {
                        "field_group": group,
                        "papers": papers,
                        "pct_of_papers": _conf_pct(papers, denominator),
                    }
                    for group, papers in field_groups
                ]
                return {
                    **self._conference_meta(snapshot),
                    "canonical_institution_count": canonical_count,
                    "unmapped_institution_count": unmapped_count,
                    "field_count": field_count,
                    "topic_missing_papers": topic_missing_papers,
                    "fractional_totals": {
                        "known": _conf_format(known_fractional),
                        "canonical": _conf_format(canonical_fractional),
                        "unmapped": _conf_format(unmapped_fractional),
                        "unknown": _conf_format(unknown_fractional),
                    },
                    "fields": field_items,
                    "field_groups": field_group_items,
                    "top_institutions": [
                        self._conference_institution_payload(row)
                        for row in canonical[:10]
                    ],
                    "sectors": {
                        sector: {
                            "fractional": _conf_format(share),
                            "pct_of_denominator": _conf_share_pct(share, denominator),
                        }
                        for sector, share in sorted(
                            sector_fractional.items(),
                            key=lambda item: (-item[1], item[0]),
                        )
                    },
                    "unmapped": {
                        "institution_count": unmapped_count,
                        "fractional": _conf_format(unmapped_fractional),
                        "pct_of_denominator": _conf_share_pct(
                            unmapped_fractional, denominator
                        ),
                        "top": [
                            {
                                "institution": row["institution"],
                                "papers": int(row["papers"]),
                                "fractional_papers": row["fractional_papers"],
                            }
                            for row in unmapped_rows
                        ],
                    },
                    "delta": self._conference_delta(
                        connection, snapshot, canonical, fields
                    ),
                }

        return self._consistent(read)

    def list_conference_institutions(
        self,
        query=None,
        field=None,
        limit=50,
        cursor=None,
        source=None,
        snapshot_date=None,
        unmapped=False,
    ):
        query = _conf_text(query, "query")
        field = _conf_text(field, "field")
        source = _conf_text(source, "source")
        snapshot_date = _day(snapshot_date)
        if type(unmapped) is not bool:
            raise QueryError("INVALID_ARGUMENT")
        _limit(limit, 200)
        self._conference_require_generated()

        def read():
            with self._conference_connection() as connection:
                snapshot = self._resolve_conference_snapshot(
                    connection, source, snapshot_date
                )
                snapshot_id = snapshot["snapshot_id"]
                connection.create_function("casefold", 1, _conf_casefold)
                clauses = ["i.snapshot_id = ?", "i.unmapped = ?"]
                params = [snapshot_id, 1 if unmapped else 0]
                if field is not None:
                    clauses.append(
                        "EXISTS (SELECT 1 FROM archive_paper_institutions pi "
                        "JOIN archive_papers p ON p.snapshot_id = pi.snapshot_id "
                        "AND p.paper_id = pi.paper_id "
                        "WHERE pi.snapshot_id = i.snapshot_id "
                        "AND pi.institution = i.institution AND p.field = ?)"
                    )
                    params.append(field)
                if query is not None:
                    clauses.append("casefold(i.institution) LIKE ? ESCAPE '\\'")
                    params.append(_conf_like(query.casefold()))
                where = " AND ".join(clauses)
                total = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM archive_institutions i WHERE " + where,
                        params,
                    ).fetchone()[0]
                )
                version = _digest(
                    [
                        snapshot["snapshot_id"],
                        snapshot["feed_sha256"],
                        snapshot["created_ms"],
                        total,
                    ]
                )
                scope = [
                    "conference-institutions",
                    snapshot_id,
                    query,
                    field,
                    unmapped,
                ]
                offset = _page(cursor, scope, version, total)
                next_offset = offset + limit
                order = (
                    "i.papers DESC, CAST(i.fractional_papers AS REAL) DESC, "
                    "i.institution ASC"
                    if unmapped
                    else "i.rank ASC, i.papers DESC, "
                    "CAST(i.fractional_papers AS REAL) DESC, i.institution ASC"
                )
                payload = [
                    self._conference_institution_payload(row)
                    for row in connection.execute(
                        "SELECT i.* FROM archive_institutions i WHERE "
                        + where
                        + " ORDER BY "
                        + order
                        + " LIMIT ? OFFSET ?",
                        [*params, limit, offset],
                    )
                ]
                return {
                    **self._conference_meta(snapshot),
                    "institutions": payload,
                    "total": total,
                    "next_cursor": (
                        _cursor(scope, version, next_offset)
                        if next_offset < total
                        else None
                    ),
                }

        return self._consistent(read)

    def get_conference_institution(
        self,
        institution,
        limit=20,
        source=None,
        snapshot_date=None,
    ):
        institution = _conf_text(institution, "institution")
        source = _conf_text(source, "source")
        snapshot_date = _day(snapshot_date)
        _limit(limit, 100)
        self._conference_require_generated()

        def read():
            with self._conference_connection() as connection:
                snapshot = self._resolve_conference_snapshot(
                    connection, source, snapshot_date
                )
                snapshot_id = snapshot["snapshot_id"]
                row = connection.execute(
                    "SELECT * FROM archive_institutions WHERE snapshot_id = ? "
                    "AND institution = ? AND unmapped = 0",
                    (snapshot_id, institution),
                ).fetchone()
                if row is None:
                    raise QueryError("NOT_FOUND")
                row = dict(row)
                fields = [
                    {"field": item["field"], "papers": item["papers"]}
                    for item in connection.execute(
                        "SELECT field, papers FROM archive_institution_fields "
                        "WHERE snapshot_id = ? AND institution = ? "
                        "ORDER BY papers DESC, field ASC LIMIT 500",
                        (snapshot_id, institution),
                    )
                ]
                papers = [
                    {
                        "paper_id": item["paper_id"],
                        "title": item["title"],
                        "field": item["field"],
                        "field_group": item["field_group"],
                        "presentation": item["presentation"],
                        "source_url": item["source_url"],
                    }
                    for item in connection.execute(
                        "SELECT p.paper_id, p.title, p.field, p.field_group, "
                        "p.presentation, p.source_url "
                        "FROM archive_paper_institutions pi JOIN archive_papers p "
                        "ON p.snapshot_id = pi.snapshot_id "
                        "AND p.paper_id = pi.paper_id "
                        "WHERE pi.snapshot_id = ? AND pi.institution = ? "
                        "AND pi.unmapped = 0 ORDER BY p.paper_id ASC LIMIT ?",
                        (snapshot_id, institution, limit),
                    )
                ]
                return {
                    **self._conference_meta(snapshot),
                    "institution": self._conference_institution_payload(row),
                    "fields": fields,
                    "papers": papers,
                    "papers_total": row["papers"],
                }

        return self._consistent(read)

    def list_conference_fields(
        self,
        query=None,
        limit=50,
        cursor=None,
        source=None,
        snapshot_date=None,
    ):
        query = _conf_text(query, "query")
        source = _conf_text(source, "source")
        snapshot_date = _day(snapshot_date)
        _limit(limit, 200)
        self._conference_require_generated()

        def read():
            with self._conference_connection() as connection:
                snapshot = self._resolve_conference_snapshot(
                    connection, source, snapshot_date
                )
                snapshot_id = snapshot["snapshot_id"]
                denominator = int(snapshot["denominator_papers"])
                connection.create_function("casefold", 1, _conf_casefold)
                clauses = ["f.snapshot_id = ?"]
                params = [snapshot_id]
                if query is not None:
                    clauses.append(
                        "(casefold(f.field) LIKE ? ESCAPE '\\' "
                        "OR casefold(f.field_group) LIKE ? ESCAPE '\\')"
                    )
                    needle = _conf_like(query.casefold())
                    params.extend([needle, needle])
                where = " AND ".join(clauses)
                total = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM archive_fields f WHERE " + where,
                        params,
                    ).fetchone()[0]
                )
                version = _digest(
                    [
                        snapshot["snapshot_id"],
                        snapshot["feed_sha256"],
                        snapshot["created_ms"],
                        total,
                    ]
                )
                scope = ["conference-fields", snapshot_id, query]
                offset = _page(cursor, scope, version, total)
                next_offset = offset + limit
                rows = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT f.field, f.field_group, f.papers "
                        "FROM archive_fields f WHERE "
                        + where
                        + " ORDER BY f.papers DESC, f.field ASC LIMIT ? OFFSET ?",
                        [*params, limit, offset],
                    )
                ]
                payload = [
                    {
                        "field": row["field"],
                        "field_group": row["field_group"],
                        "papers": int(row["papers"]),
                        "pct_of_papers": _conf_pct(int(row["papers"]), denominator),
                    }
                    for row in rows
                ]
                return {
                    **self._conference_meta(snapshot),
                    "fields": payload,
                    "total": total,
                    "next_cursor": (
                        _cursor(scope, version, next_offset)
                        if next_offset < total
                        else None
                    ),
                }

        return self._consistent(read)

    def get_conference_field(
        self,
        field,
        limit=20,
        source=None,
        snapshot_date=None,
    ):
        field = _conf_text(field, "field")
        source = _conf_text(source, "source")
        snapshot_date = _day(snapshot_date)
        _limit(limit, 100)
        self._conference_require_generated()

        def read():
            with self._conference_connection() as connection:
                snapshot = self._resolve_conference_snapshot(
                    connection, source, snapshot_date
                )
                snapshot_id = snapshot["snapshot_id"]
                denominator = int(snapshot["denominator_papers"])
                row = connection.execute(
                    "SELECT field, field_group, papers FROM archive_fields "
                    "WHERE snapshot_id = ? AND field = ?",
                    (snapshot_id, field),
                ).fetchone()
                if row is None:
                    raise QueryError("NOT_FOUND")
                row = dict(row)
                institutions = [
                    {
                        "institution": item["institution"],
                        "papers": item["papers"],
                    }
                    for item in connection.execute(
                        "SELECT institution, papers FROM archive_institution_fields "
                        "WHERE snapshot_id = ? AND field = ? "
                        "ORDER BY papers DESC, institution ASC LIMIT ?",
                        (snapshot_id, field, limit),
                    )
                ]
                papers = [
                    {
                        "paper_id": item["paper_id"],
                        "title": item["title"],
                        "field": item["field"],
                        "field_group": item["field_group"],
                        "presentation": item["presentation"],
                        "source_url": item["source_url"],
                    }
                    for item in connection.execute(
                        "SELECT paper_id, title, field, field_group, presentation, "
                        "source_url FROM archive_papers WHERE snapshot_id = ? "
                        "AND field = ? ORDER BY paper_id ASC LIMIT ?",
                        (snapshot_id, field, limit),
                    )
                ]
                return {
                    **self._conference_meta(snapshot),
                    "field": {
                        "field": row["field"],
                        "field_group": row["field_group"],
                        "papers": int(row["papers"]),
                        "pct_of_papers": _conf_pct(int(row["papers"]), denominator),
                    },
                    "institutions": institutions,
                    "papers": papers,
                    "papers_total": row["papers"],
                }

        return self._consistent(read)

    def search_conference_papers(
        self,
        query=None,
        field=None,
        institution=None,
        presentation=None,
        limit=20,
        cursor=None,
        source=None,
        snapshot_date=None,
    ):
        query = _conf_text(query, "query")
        field = _conf_text(field, "field")
        institution = _conf_text(institution, "institution")
        presentation = _conf_text(presentation, "presentation")
        source = _conf_text(source, "source")
        snapshot_date = _day(snapshot_date)
        _limit(limit, 100)
        self._conference_require_generated()

        def read():
            with self._conference_connection() as connection:
                snapshot = self._resolve_conference_snapshot(
                    connection, source, snapshot_date
                )
                snapshot_id = snapshot["snapshot_id"]
                clauses = ["p.snapshot_id = ?"]
                params = [snapshot_id]
                if field is not None:
                    clauses.append("p.field = ?")
                    params.append(field)
                if presentation is not None:
                    clauses.append("lower(p.presentation) = ?")
                    params.append(presentation.casefold())
                if query is not None:
                    clauses.append("lower(p.title) LIKE ? ESCAPE '\\'")
                    params.append(_conf_like(query.casefold()))
                if institution is not None:
                    clauses.append(
                        "EXISTS (SELECT 1 FROM archive_paper_institutions pi "
                        "WHERE pi.snapshot_id = p.snapshot_id "
                        "AND pi.paper_id = p.paper_id AND pi.institution = ?)"
                    )
                    params.append(institution)
                total = connection.execute(
                    "SELECT COUNT(*) FROM archive_papers p WHERE "
                    + " AND ".join(clauses),
                    params,
                ).fetchone()[0]
                version = _digest(
                    [
                        snapshot["snapshot_id"],
                        snapshot["feed_sha256"],
                        snapshot["alias_table_sha256"],
                        snapshot["created_ms"],
                        total,
                    ]
                )
                scope = [
                    "conference-papers",
                    snapshot_id,
                    query,
                    field,
                    institution,
                    presentation,
                ]
                offset = _page(cursor, scope, version, total)
                next_offset = offset + limit
                page = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT p.paper_id, p.title, p.field, p.field_group, "
                        "p.presentation, p.source_url, p.author_count, "
                        "p.unknown_authors FROM archive_papers p WHERE "
                        + " AND ".join(clauses)
                        + " ORDER BY p.paper_id ASC LIMIT ? OFFSET ?",
                        [*params, limit, offset],
                    )
                ]
                ids = [row["paper_id"] for row in page]
                institutions_by_paper = {}
                if ids:
                    placeholders = ", ".join("?" for _ in ids)
                    for item in connection.execute(
                        "SELECT paper_id, institution, unmapped, share "
                        "FROM archive_paper_institutions WHERE snapshot_id = ? "
                        "AND paper_id IN (" + placeholders + ") "
                        "ORDER BY paper_id ASC, institution ASC",
                        [snapshot_id, *ids],
                    ):
                        institutions_by_paper.setdefault(item["paper_id"], []).append(
                            {
                                "institution": item["institution"],
                                "unmapped": bool(item["unmapped"]),
                                "share": item["share"],
                            }
                        )
                papers = []
                for row in page:
                    papers.append(
                        {
                            **row,
                            "institutions": institutions_by_paper.get(
                                row["paper_id"], []
                            ),
                        }
                    )
                return {
                    **self._conference_meta(snapshot),
                    "papers": papers,
                    "total": total,
                    "next_cursor": (
                        _cursor(scope, version, next_offset)
                        if next_offset < total
                        else None
                    ),
                }

        return self._consistent(read)


def _conf_casefold(value):
    return value.casefold() if isinstance(value, str) else ""


def _conf_text(value, name, *, maximum=256):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise QueryError("INVALID_ARGUMENT")
    return value.strip()


def _conf_fraction(value):
    try:
        result = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        raise QueryError("CONTENT_UNAVAILABLE") from None
    if result < 0:
        raise QueryError("CONTENT_UNAVAILABLE")
    return result


def _conf_format(value, places=6):
    with localcontext() as context:
        context.prec = 60
        decimal_value = Decimal(value.numerator) / Decimal(value.denominator)
        quantum = Decimal(1).scaleb(-places)
        rounded = decimal_value.quantize(quantum, rounding=ROUND_HALF_UP)
        return format(rounded, f".{places}f")


def _conf_pct(count, denominator):
    return _conf_format(Fraction(int(count) * 100, denominator), 2)


def _conf_share_pct(share, denominator):
    return _conf_format(Fraction(share * 100, denominator), 2)


class _FractionSum:
    """SQLite aggregate keeping exact fractional sums without materializing rows."""

    def __init__(self):
        self.value = Fraction(0)

    def step(self, value):
        if value is not None:
            self.value += _conf_fraction(value)

    def finalize(self):
        return f"{self.value.numerator}/{self.value.denominator}"


def _conf_like(value):
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%"
