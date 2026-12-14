"""WebPublisher for the DailyInfo Publication Contract v1.

The publisher synchronizes one canonical briefing into a configured local
``dailyinfo-web`` checkout.  It deliberately owns only generated content,
while the Web repository remains responsible for schema validation, Astro,
RSS, sitemap, and Pages deployment.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from .delivery import sanitize_error
from .models import Item, PublicationBundle
from .serialization import briefing_to_dict, item_to_dict
from .validation import validate_bundle

logger = logging.getLogger(__name__)

WEB_SINK = "web"
DEFAULT_WEB_REMOTE = "git@github.com:iHeadWater/dailyinfo-web.git"
DEFAULT_WEB_BRANCH = "main"
# The site is a rolling seven-day intelligence digest, not an archive.  The
# window is applied by the publisher itself (see ``_plan_retention``); 0 turns
# the sweep off entirely.
DEFAULT_WEB_WINDOW_DAYS = 7
# Canonical briefing Markdown uses two trailing spaces for hard line breaks
# (the funding notices rely on them).  git's default whitespace lint rejects
# every such line, so the content checks below disable only that rule.
GIT_WHITESPACE_ARGS = ("-c", "core.whitespace=-trailing-space")
DEFAULT_WEB_VALIDATION_COMMANDS = (
    ("npm", "run", "validate"),
    ("npm", "run", "test"),
    ("npm", "run", "check"),
    ("npm", "run", "build"),
)
_WEB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

# The editorial calendar every sink shares with the pipelines (run_pipelines
# dates in Asia/Shanghai).  The Web site groups Items into days by the date
# prefix of ``published_at``, so the representation has to speak this calendar.
WEB_CONTENT_TIMEZONE = ZoneInfo("Asia/Shanghai")

# The shared-Briefing protocol.  dailyinfo-web's sync publisher writes into the
# same ``YYYY/MM/DD/{category}.md`` files, fencing its section with these
# markers and claiming every ``dailyinfo-…`` id (its own ITEM_FILE_RE marks
# its item files the same way).  Retention mirrors its ``pruneBriefing``:
# remove this publisher's part, keep theirs verbatim, delete the file only
# once nothing else is left.
_SYNC_SECTION_RE = re.compile(
    r"<!-- dailyinfo-sync:start -->.*?<!-- dailyinfo-sync:end -->", re.DOTALL
)
_FOREIGN_ID_PREFIX = "dailyinfo-"
_FOREIGN_ITEM_FILE_RE = re.compile(r"^dailyinfo-.*-\d{4}-\d{2}-\d{2}\.md$")
_DATE_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


class WebPublishError(RuntimeError):
    """Raised internally when a Web publication transaction cannot complete."""

    def __init__(
        self,
        message: str,
        *,
        external_ref: Optional[str] = None,
        committed: bool = False,
    ) -> None:
        super().__init__(message)
        self.external_ref = external_ref
        self.committed = committed


class WebPublishBusy(WebPublishError):
    """Another publication run holds the lock."""


@dataclass(frozen=True)
class WebPublishConfig:
    """Configuration for one persistent local Web checkout."""

    repo_path: Path
    expected_remote: str = DEFAULT_WEB_REMOTE
    expected_branch: str = DEFAULT_WEB_BRANCH
    window_days: int = DEFAULT_WEB_WINDOW_DAYS
    managed_items_dir: Path = Path("src/content/items/generated")
    managed_briefings_dir: Path = Path("src/content/briefings/generated")
    validation_commands: tuple[tuple[str, ...], ...] = DEFAULT_WEB_VALIDATION_COMMANDS
    timeout_seconds: float = 300.0
    run_lock_timeout_seconds: float = 600.0
    lock_path: Optional[Path] = None

    def __post_init__(self) -> None:
        repo_path = Path(self.repo_path).expanduser().resolve()
        object.__setattr__(self, "repo_path", repo_path)
        for field_name in ("managed_items_dir", "managed_briefings_dir"):
            value = Path(getattr(self, field_name))
            if value.is_absolute() or ".." in value.parts:
                raise ValueError(f"{field_name} must be a relative path")
            object.__setattr__(self, field_name, value)
        if not self.expected_remote.strip():
            raise ValueError("expected_remote must be non-empty")
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", self.expected_branch):
            raise ValueError("expected_branch contains unsupported characters")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if (
            not isinstance(self.run_lock_timeout_seconds, (int, float))
            or isinstance(self.run_lock_timeout_seconds, bool)
            or self.run_lock_timeout_seconds <= 0
        ):
            raise ValueError("run_lock_timeout_seconds must be positive")
        if not isinstance(self.window_days, int) or self.window_days < 0:
            raise ValueError("window_days must be a non-negative integer")
        if self.lock_path is None:
            lock_path = (
                repo_path.parent / f".{repo_path.name}.dailyinfo-web.publish.lock"
            )
            object.__setattr__(self, "lock_path", lock_path)
        else:
            object.__setattr__(
                self, "lock_path", Path(self.lock_path).expanduser().resolve()
            )

    @classmethod
    def from_env(cls) -> "WebPublishConfig":
        repo_value = _read_config_value("DAILYINFO_WEB_REPO")
        if not repo_value:
            raise WebPublishError(
                "DAILYINFO_WEB_REPO is required; configure the local dailyinfo-web checkout"
            )
        return cls(
            repo_path=Path(repo_value),
            expected_remote=(
                _read_config_value("DAILYINFO_WEB_REMOTE") or DEFAULT_WEB_REMOTE
            ),
            expected_branch=(
                _read_config_value("DAILYINFO_WEB_BRANCH") or DEFAULT_WEB_BRANCH
            ),
            window_days=_read_window_days(),
        )


def _read_window_days() -> int:
    """Parse ``DAILYINFO_WEB_WINDOW_DAYS``; empty means the default window."""

    raw = _read_config_value("DAILYINFO_WEB_WINDOW_DAYS")
    if not raw:
        return DEFAULT_WEB_WINDOW_DAYS
    try:
        value = int(raw)
    except ValueError as exc:
        raise WebPublishError(
            f"DAILYINFO_WEB_WINDOW_DAYS must be a non-negative integer, got {raw!r}"
        ) from exc
    if value < 0:
        raise WebPublishError(
            f"DAILYINFO_WEB_WINDOW_DAYS must be a non-negative integer, got {raw!r}"
        )
    return value


def _read_config_value(key: str) -> str:
    value = os.environ.get(key, "").strip()
    if value:
        return value
    try:
        from paths import ENV_FILE
    except ImportError:
        from scripts.paths import ENV_FILE

    if not ENV_FILE.exists():
        return ""
    try:
        with ENV_FILE.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line.startswith(f"{key}="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError as exc:
        raise WebPublishError(f"cannot read DailyInfo config: {sanitize_error(exc)}")
    return ""


class _PublishLock:
    """An exclusive lock whose wait is bounded and opt-in.

    The per-briefing lock fails fast (timeout 0).  The run lock waits so a
    manual re-publish queues behind a scheduled run instead of recording a
    competing delivery failure.
    """

    def __init__(self, path: Path, *, timeout: float = 0.0) -> None:
        self.path = path
        self.timeout = timeout
        self._handle = None

    def __enter__(self) -> "_PublishLock":
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open("a+", encoding="utf-8")
        except OSError as exc:
            raise WebPublishError(
                f"cannot acquire Web publication lock: {sanitize_error(exc)}"
            ) from exc
        deadline = time.monotonic() + max(0.0, self.timeout)
        while True:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if self.timeout <= 0 or time.monotonic() >= deadline:
                    self._handle.close()
                    self._handle = None
                    raise WebPublishBusy(
                        "another Web publication is already in progress"
                    ) from None
                time.sleep(0.1)
            except OSError as exc:
                self._handle.close()
                self._handle = None
                raise WebPublishError(
                    f"cannot acquire Web publication lock: {sanitize_error(exc)}"
                ) from exc

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self._handle is None:
            return
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            # Closing the descriptor releases the lock anyway; a release
            # failure must not turn a completed publish into a false failure.
            logger.warning("failed to release Web publication lock", exc_info=True)
        finally:
            try:
                self._handle.close()
            except OSError:
                logger.warning("failed to close Web publication lock", exc_info=True)
            self._handle = None


def _yaml_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        # JSON string literals are valid YAML double-quoted scalars and give us
        # deterministic escaping without adding a Python YAML dependency.
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_yaml_value(item) for item in value) + "]"
    raise WebPublishError(f"unsupported Web frontmatter value: {type(value).__name__}")


def _frontmatter(data: Mapping[str, Any]) -> str:
    lines = ["---"]
    for key, value in data.items():
        if isinstance(value, Mapping):
            lines.append(f"{key}:")
            for child_key, child_value in value.items():
                lines.append(f"  {child_key}: {_yaml_value(child_value)}")
        else:
            lines.append(f"{key}: {_yaml_value(value)}")
    lines.append("---")
    return "\n".join(lines)


def _content_time(value: Optional[str]) -> Optional[str]:
    """Re-express an ISO 8601 timestamp in the content timezone.

    The site files an Item under the day named by the *date prefix* of
    ``published_at`` (dailyinfo-web ``itemsOnDate``), and the pipeline's
    editorial day is Asia/Shanghai -- the briefing ``date``.  The production
    window runs before 08:00 Shanghai, when UTC is still the previous day, so
    a UTC representation would file a whole briefing's Items one day before
    the Briefing itself and leave the site's latest day empty.  Only the
    representation changes; the instant is preserved.
    """

    if not isinstance(value, str) or not value:
        return value
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(text).astimezone(WEB_CONTENT_TIMEZONE).isoformat()


def serialize_web_item(
    item: Item, *, briefing_ids: Optional[Sequence[str]] = None
) -> str:
    """Render an Item to the Web Markdown/frontmatter representation.

    ``briefing_ids`` overrides the membership list; the publisher passes the
    union with what the checkout already records (see ``_serialize_item``).
    """

    raw = item_to_dict(item)
    source = {
        "name": raw["source"]["name"],
        "url": raw["source"]["url"],
    }
    if raw["source"].get("external_id") is not None:
        source["external_id"] = raw["source"]["external_id"]
    data: dict[str, Any] = {
        "schema_version": raw["schema_version"],
        "id": raw["id"],
        "category": raw["category"],
        "title": raw["title"],
        "source": source,
        "authors": raw["authors"],
        "source_published_at": _content_time(raw["source_published_at"]),
        "retrieved_at": _content_time(raw["retrieved_at"]),
        "published_at": _content_time(raw["published_at"]),
    }
    if raw["updated_at"] is not None:
        data["updated_at"] = _content_time(raw["updated_at"])
    data.update(
        {
            "summary": raw["summary"],
            "why_it_matters": raw["why_it_matters"],
            "tags": raw["tags"],
            "language": raw["language"],
            "briefing_ids": (
                list(briefing_ids) if briefing_ids is not None else raw["briefing_ids"]
            ),
        }
    )
    return _frontmatter(data) + "\n"


def serialize_web_briefing(publication: PublicationBundle) -> str:
    """Render a Briefing with canonical metadata and its Markdown body."""

    raw = briefing_to_dict(publication.briefing)
    data: dict[str, Any] = {
        "schema_version": raw["schema_version"],
        "id": raw["id"],
        "category": raw["category"],
        "date": raw["date"],
        "title": raw["title"],
        "generated_at": _content_time(raw["generated_at"]),
        "published_at": _content_time(raw["published_at"]),
    }
    if raw["updated_at"] is not None:
        data["updated_at"] = _content_time(raw["updated_at"])
    data["item_ids"] = raw["item_ids"]
    body = publication.briefing.body.rstrip("\n") + "\n"
    return _frontmatter(data) + "\n" + body


def _decode_scalar(value: str) -> Any:
    value = value.strip()
    if value == "null":
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value.strip('"').strip("'")


def _read_frontmatter(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WebPublishError(
            f"cannot read managed Web content {path.name}: {sanitize_error(exc)}"
        ) from exc
    if not text.startswith("---\n"):
        raise WebPublishError(f"managed Web content has no frontmatter: {path.name}")
    end = text.find("\n---", 4)
    if end < 0:
        raise WebPublishError(
            f"managed Web content has unterminated frontmatter: {path.name}"
        )
    return text[4:end]


def _frontmatter_field(path: Path, field: str) -> Any:
    frontmatter = _read_frontmatter(path)
    match = re.search(rf"^{re.escape(field)}:\s*(.*)$", frontmatter, re.MULTILINE)
    if match is None:
        raise WebPublishError(f"managed Web content is missing {field}: {path.name}")
    value = match.group(1).strip()
    if value:
        return _decode_scalar(value)
    # The generated representation uses inline JSON arrays.  The fallback
    # handles hand-authored multiline YAML lists without guessing scalars.
    values = []
    found = False
    for line in frontmatter[match.end() :].splitlines():
        if not line.strip():
            continue
        if not re.match(r"^\s+-\s+", line):
            break
        values.append(_decode_scalar(re.sub(r"^\s+-\s+", "", line)))
        found = True
    if found:
        return values
    return None


def _split_frontmatter_text(text: str) -> Optional[tuple[str, str]]:
    """Split managed Markdown into (frontmatter, body); None when it has none.

    Boundaries match ``_read_frontmatter``; unlike that helper this one is
    tolerant because retention reads files it did not just write.
    """

    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    body = text[end + 4 :]
    if body.startswith("\n"):
        body = body[1:]
    return text[4:end], body


def _replace_frontmatter_field(frontmatter: str, field: str, values: list) -> str:
    """Replace one inline frontmatter field, leaving the rest byte-identical."""

    rendered = _yaml_value(values)
    pattern = re.compile(rf"^{re.escape(field)}: .*$", re.MULTILINE)
    if pattern.search(frontmatter) is None:
        raise WebPublishError(f"managed Web content is missing {field}")
    return pattern.sub(lambda _match: f"{field}: {rendered}", frontmatter, count=1)


def _parse_date_prefix(value: Any, field_name: str, path: Path) -> date:
    """Read the ``YYYY-MM-DD`` prefix the site files content under."""

    match = _DATE_PREFIX_RE.match(value) if isinstance(value, str) else None
    if match is None:
        raise WebPublishError(
            f"managed Web content has an unusable {field_name}: {path.name}"
        )
    return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _briefing_path_parts(path: Path) -> Optional[tuple[str, str, str, str]]:
    """Split ``…/YYYY/MM/DD/{category}.md``; None for any other layout."""

    if path.suffix != ".md":
        return None
    parts = path.parts
    if len(parts) < 4:
        return None
    year, month, day = parts[-4], parts[-3], parts[-2]
    if not (
        len(year) == 4
        and len(month) == 2
        and len(day) == 2
        and year.isdigit()
        and month.isdigit()
        and day.isdigit()
    ):
        return None
    return year, month, day, path.stem


def _briefing_date_from_path(path: Path) -> Optional[date]:
    parts = _briefing_path_parts(path)
    if parts is None:
        return None
    year, month, day, _ = parts
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def _briefing_id_from_path(path: Path) -> Optional[str]:
    """The canonical Briefing id (``{category}-{date}``) a managed path names."""

    parts = _briefing_path_parts(path)
    if parts is None:
        return None
    year, month, day, category = parts
    return f"{category}-{year}-{month}-{day}"


class WebPublisher:
    """Synchronize one canonical briefing to a persistent Web checkout."""

    sink = WEB_SINK

    def __init__(
        self,
        config: Optional[WebPublishConfig] = None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        publication_store: Optional[Any] = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        self.config = config or WebPublishConfig.from_env()
        self.clock = clock
        self.publication_store = publication_store
        self.runner = runner
        self._last_external_ref: Optional[str] = None
        self._remote_needs_push = False
        self._commit_created = False
        # One briefing file backs many recorded memberships; the worktree does
        # not change within a publish transaction, so the read is cached.
        self._membership_claims: dict[str, Optional[frozenset[str]]] = {}

    def run_lock(self) -> _PublishLock:
        """Serialise whole publish runs, not just one briefing transaction.

        The run lock is a separate file from ``config.lock_path`` so the
        per-briefing lock inside :meth:`publish` never contends with itself.
        """
        return _PublishLock(
            self.config.lock_path.with_name(self.config.lock_path.name + ".run"),
            timeout=self.config.run_lock_timeout_seconds,
        )

    def publish(self, publication: PublicationBundle):
        """Return a briefing-level ``PublishResult`` without leaking secrets."""

        from .publishers import PublishResult

        validate_bundle(publication)
        attempted_at = self.clock()
        if attempted_at.tzinfo is None or attempted_at.utcoffset() is None:
            raise ValueError("publisher clock must return a timezone-aware datetime")
        self._last_external_ref = None
        self._remote_needs_push = False
        self._commit_created = False
        # The worktree can change between transactions -- the fetch and
        # fast-forward below run inside the next one -- so the membership
        # reads are cached per transaction, not per publisher.
        self._membership_claims = {}
        try:
            with _PublishLock(self.config.lock_path):
                external_ref = self._publish_locked(publication)
            return PublishResult(
                sink=self.sink,
                publication_id=publication.briefing.id,
                status="success",
                attempted_at=attempted_at,
                external_ref=external_ref,
            )
        except WebPublishError as exc:
            return PublishResult(
                sink=self.sink,
                publication_id=publication.briefing.id,
                status="failed",
                attempted_at=attempted_at,
                external_ref=exc.external_ref or self._last_external_ref,
                error=sanitize_error(exc),
            )

    def _publish_locked(self, publication: PublicationBundle) -> str:
        self._validate_and_sync_repo()
        desired = self._desired_files(publication)
        originals = {
            path: path.read_bytes() if path.exists() else None for path in desired
        }
        changed: list[Path] = []
        retention_deletions: list[Path] = []
        try:
            for path, content in desired.items():
                if path.exists() and not path.is_file():
                    raise WebPublishError(
                        f"managed Web path is not a file: {path.name}"
                    )
                old = originals[path]
                if old == content:
                    continue
                self._atomic_write(path, content)
                changed.append(path)

            # Retention runs on the state the site will see (the publication's
            # own files are already on disk) and rides the same transaction:
            # the prune is committed and pushed together with the publish, or
            # rolls back with it.
            retention_rewrites, retention_deletions = self._plan_retention(
                publication, set(desired)
            )
            for path, content in retention_rewrites.items():
                # A rewritten path may be one the publication just wrote; the
                # rollback snapshot must stay the pre-transaction bytes.
                if path not in originals:
                    originals[path] = path.read_bytes() if path.exists() else None
                current = path.read_bytes() if path.exists() else None
                desired[path] = content
                if current == content:
                    continue
                self._atomic_write(path, content)
                if path not in changed:
                    changed.append(path)
            for path in retention_deletions:
                originals[path] = path.read_bytes()
                path.unlink()
                changed.append(path)

            owned = [*desired, *retention_deletions]
            self._assert_owned_worktree(owned)
            self._run_web_gates()
            self._assert_owned_worktree(owned)
            self._run_git(
                (*GIT_WHITESPACE_ARGS, "diff", "--check"), stage="git diff check"
            )

            if not changed:
                head = self._git_stdout(("rev-parse", "HEAD"), stage="read HEAD")
                self._last_external_ref = head
                if self._remote_needs_push:
                    try:
                        self._run_git(
                            ("push", "origin", self.config.expected_branch),
                            stage="push pending Web publication",
                        )
                    except WebPublishError as exc:
                        raise WebPublishError(
                            str(exc), external_ref=head, committed=True
                        ) from exc
                self._assert_clean()
                logger.info(
                    "publication_id=%s category=%s sink=web action=noop item_count=%d commit=%s",
                    publication.briefing.id,
                    publication.briefing.category,
                    len(publication.items),
                    head,
                )
                return head

            relative_paths = [self._relative(path) for path in owned]
            self._run_git(("add", "--", *relative_paths), stage="stage Web content")
            staged = self._git_stdout(
                ("diff", "--cached", "--name-only"), stage="inspect staged Web content"
            )
            staged_paths = {line for line in staged.splitlines() if line}
            expected_paths = set(relative_paths)
            if not staged_paths.issubset(expected_paths):
                raise WebPublishError("Web transaction staged an unexpected path")
            if not staged_paths:
                raise WebPublishError(
                    "Web transaction expected changes but staged none"
                )
            self._run_git(
                (*GIT_WHITESPACE_ARGS, "diff", "--cached", "--check"),
                stage="staged Web diff check",
            )
            subject = f"publish({publication.briefing.category}): {publication.briefing.date.isoformat()}"
            pruned = len(retention_rewrites) + len(retention_deletions)
            body = (
                f"Publication-ID: {publication.briefing.id}\n"
                f"Schema-Version: {publication.schema_version}"
            )
            if pruned:
                body += f"\nPruned-Paths: {pruned}"
            self._run_git(
                (
                    "-c",
                    "user.name=DailyInfo Bot",
                    "-c",
                    "user.email=dailyinfo-bot@users.noreply.github.com",
                    "commit",
                    "-m",
                    subject,
                    "-m",
                    body,
                ),
                stage="commit Web publication",
            )
            self._commit_created = True
            commit_sha = self._git_stdout(
                ("rev-parse", "HEAD"), stage="read Web commit"
            )
            self._last_external_ref = commit_sha
            try:
                self._run_git(
                    ("push", "origin", self.config.expected_branch),
                    stage="push Web publication",
                )
            except WebPublishError as exc:
                raise WebPublishError(
                    str(exc), external_ref=commit_sha, committed=True
                ) from exc
            self._assert_clean()
            logger.info(
                "publication_id=%s category=%s sink=web action=commit item_count=%d pruned=%d commit=%s",
                publication.briefing.id,
                publication.briefing.category,
                len(publication.items),
                pruned,
                commit_sha,
            )
            return commit_sha
        except WebPublishError:
            self._cleanup_transaction(desired, originals, changed, retention_deletions)
            raise
        except Exception as exc:
            self._cleanup_transaction(desired, originals, changed, retention_deletions)
            raise WebPublishError(
                f"Web publication failed: {sanitize_error(exc)}"
            ) from exc

    def _desired_files(self, publication: PublicationBundle) -> dict[Path, bytes]:
        item_files: dict[Path, bytes] = {}
        for item in publication.items:
            self._validate_web_id(item.id, "Item.id")
            for briefing_id in item.briefing_ids:
                self._validate_web_id(briefing_id, "Item.briefing_ids")
            path = self._item_path(item.category, item.id)
            item_files[path] = self._serialize_item(
                item, path, claimed_by=publication.briefing.id
            ).encode("utf-8")

        self._validate_web_id(publication.briefing.id, "Briefing.id")
        for item_id in publication.briefing.item_ids:
            self._validate_web_id(item_id, "Briefing.item_ids")
        briefing_path = self._briefing_path(publication)
        old_item_ids = set()
        if briefing_path.exists():
            raw_ids = _frontmatter_field(briefing_path, "item_ids")
            if not isinstance(raw_ids, list) or not all(
                isinstance(value, str) for value in raw_ids
            ):
                raise WebPublishError(
                    f"managed briefing item_ids is invalid: {briefing_path.name}"
                )
            old_item_ids = set(raw_ids)
        current_item_ids = set(publication.briefing.item_ids)
        removed_ids = old_item_ids - current_item_ids
        for item_id in sorted(removed_ids):
            if self.publication_store is None:
                raise WebPublishError(
                    "briefing update removed an Item; PublicationStore is required to reconcile relationships"
                )
            try:
                item = self.publication_store.load_item(
                    item_id, publication.briefing.category
                )
            except Exception as exc:
                raise WebPublishError(
                    f"cannot load removed Item {item_id}: {sanitize_error(exc)}"
                ) from exc
            item_path = self._item_path(item.category, item.id)
            item_files[item_path] = self._serialize_item(
                item, item_path, excluding=publication.briefing.id
            ).encode("utf-8")

        self._check_managed_identity_conflicts(publication)
        item_files[briefing_path] = serialize_web_briefing(publication).encode("utf-8")
        return item_files

    def _serialize_item(
        self,
        item: Item,
        path: Path,
        *,
        claimed_by: Optional[str] = None,
        excluding: Optional[str] = None,
    ) -> str:
        """Render an Item, keeping every resolvable Briefing it belongs to.

        ``briefing_ids`` is the cross-repository membership record, validated
        bidirectionally by the site (the publication-v1 contract in
        dailyinfo-web, ``docs/contracts/publication-v1.md`` §7 and §11.7): a
        Briefing's ``item_ids`` and its Items' ``briefing_ids`` must agree.
        The checkout is its durable home -- ``PublicationStore.save`` unions
        membership within its own data root, but content published from an
        earlier root exists only in the checkout, and content whose publish
        failed never reached it at all.

        ``claimed_by`` is the Briefing this publish asserts membership in;
        its file is being written in this transaction, so the claim is true
        by construction.  ``excluding`` is the Briefing whose item list is
        being reconciled away from the Item -- that membership must go.  Every
        other member is kept only while it still resolves in the checkout,
        wherever it came from: one whose Briefing file is gone, or no longer
        lists the Item, is exactly the state the site rejects closed on every
        retry, and this is the only place it can heal.
        """
        membership = set(item.briefing_ids)
        if claimed_by is not None:
            membership.add(claimed_by)
        if path.exists():
            membership |= set(self._recorded_briefing_ids(path))
        if excluding is not None:
            membership.discard(excluding)
        kept = sorted(
            briefing_id
            for briefing_id in membership
            if briefing_id == claimed_by
            or self._briefing_still_claims(briefing_id, item.id)
        )
        dropped = membership - set(kept)
        if dropped:
            logger.warning(
                "dropping unresolvable briefing membership %s from %s",
                ", ".join(sorted(dropped)),
                path.name,
            )
        return serialize_web_item(item, briefing_ids=kept)

    def _recorded_briefing_ids(self, path: Path) -> list[str]:
        """The membership an existing checkout file records."""

        existing = _frontmatter_field(path, "briefing_ids")
        if existing is None:
            return []
        if not isinstance(existing, list) or not all(
            isinstance(value, str) for value in existing
        ):
            raise WebPublishError(f"managed Item briefing_ids is invalid: {path.name}")
        return existing

    def _briefing_still_claims(self, briefing_id: str, item_id: str) -> bool:
        """Whether a recorded membership still resolves in the checkout."""

        if briefing_id not in self._membership_claims:
            self._membership_claims[briefing_id] = self._read_briefing_claims(
                briefing_id
            )
        claims = self._membership_claims[briefing_id]
        return claims is not None and item_id in claims

    def _read_briefing_claims(self, briefing_id: str) -> Optional[frozenset[str]]:
        """The ``item_ids`` a Briefing file records, or None when unresolvable."""

        parts = briefing_id.rsplit("-", 3)
        if len(parts) != 4 or not all(_WEB_ID_RE.fullmatch(part) for part in parts):
            return None
        category, year, month, day = parts
        path = (
            self.config.repo_path
            / self.config.managed_briefings_dir
            / year
            / month
            / day
            / f"{category}.md"
        )
        if not path.exists():
            return None
        try:
            recorded = _frontmatter_field(path, "item_ids")
        except WebPublishError:
            return None
        if not isinstance(recorded, list) or not all(
            isinstance(value, str) for value in recorded
        ):
            return None
        return frozenset(recorded)

    @staticmethod
    def _validate_web_id(value: str, field_name: str) -> None:
        if not _WEB_ID_RE.fullmatch(value):
            raise WebPublishError(
                f"{field_name} cannot be represented by the Web contract; "
                "stable IDs must match [a-z0-9][a-z0-9._-]*"
            )

    def _check_managed_identity_conflicts(self, publication: PublicationBundle) -> None:
        incoming = {item.id: item.category for item in publication.items}
        for path in self._managed_item_paths():
            item_id = _frontmatter_field(path, "id")
            category = _frontmatter_field(path, "category")
            if not isinstance(item_id, str) or not isinstance(category, str):
                raise WebPublishError(f"managed Item identity is invalid: {path.name}")
            if item_id in incoming and category != incoming[item_id]:
                raise WebPublishError(
                    f"Web Item identity migration rejected: {item_id} ({category} -> {incoming[item_id]})"
                )

    def _managed_item_paths(self) -> list[Path]:
        root = self.config.repo_path / self.config.managed_items_dir
        if not root.exists():
            return []
        return sorted(path for path in root.rglob("*.md") if path.is_file())

    def _item_path(self, category: str, item_id: str) -> Path:
        return (
            self.config.repo_path
            / self.config.managed_items_dir
            / category
            / f"{item_id}.md"
        )

    def _briefing_path(self, publication: PublicationBundle) -> Path:
        date = publication.briefing.date
        return (
            self.config.repo_path
            / self.config.managed_briefings_dir
            / f"{date.year:04d}"
            / f"{date.month:02d}"
            / f"{date.day:02d}"
            / f"{publication.briefing.category}.md"
        )

    # ------------------------------------------------------------------
    # Rolling retention window
    # ------------------------------------------------------------------

    def _retention_cutoff(self) -> Optional[date]:
        """The oldest date the site keeps, anchored to the newest content.

        Anchoring to the wall clock instead would let a collection outage
        slide the window forward and empty a public site; content the store
        actually holds cannot do that.  ``window_days`` of 0 disables the
        sweep, and without a store there is no content anchor to trust.
        """

        if self.config.window_days <= 0 or self.publication_store is None:
            return None
        try:
            briefings = self.publication_store.list_briefings()
        except Exception as exc:
            raise WebPublishError(
                f"cannot read the canonical store for Web retention: {sanitize_error(exc)}"
            ) from exc
        if not briefings:
            return None
        newest = max(briefing.date for briefing in briefings)
        return newest - timedelta(days=self.config.window_days - 1)

    def _plan_retention(
        self, publication: PublicationBundle, reserved: set[Path]
    ) -> tuple[dict[Path, bytes], list[Path]]:
        """Plan the (rewrites, deletions) that fall out of the window.

        Runs after the publication's own files are on disk, so membership is
        read from the state the site will actually see.  ``reserved`` holds
        every path the transaction is already writing (the publication's own
        files and its reconciliation writes): those are never deleted -- a
        deliberate backfill of an old date must not delete itself, and a
        reconciled file must stay for the rollback to restore -- though their
        references are still reconciled against the surviving Briefings.
        """

        cutoff = self._retention_cutoff()
        if cutoff is None:
            return {}, []
        rewrites: dict[Path, bytes] = {}
        deletions: list[Path] = []
        surviving_ids: dict[Path, tuple[str, ...]] = {}
        briefing_root = self.config.repo_path / self.config.managed_briefings_dir
        if briefing_root.exists():
            for path in sorted(briefing_root.rglob("*.md")):
                if not path.is_file() or path in reserved:
                    continue
                briefing_date = _briefing_date_from_path(path)
                if briefing_date is None or briefing_date >= cutoff:
                    continue
                outcome, content, remaining = self._prune_briefing_file(path)
                if outcome == "deleted":
                    deletions.append(path)
                elif outcome == "rewritten":
                    rewrites[path] = content
                    surviving_ids[path] = remaining

        # An Item is only ever referenced by a Briefing that survives, so the
        # claim set has to reflect the post-prune briefing state below -- and
        # a rewritten Briefing claims only what it still lists, not what its
        # path exists to suggest.
        claims_by_briefing: dict[str, frozenset[str]] = {}
        if briefing_root.exists():
            deleted = set(deletions)
            for path in sorted(briefing_root.rglob("*.md")):
                if not path.is_file() or path in deleted:
                    continue
                briefing_id = _briefing_id_from_path(path)
                if briefing_id is None:
                    continue
                if path in surviving_ids:
                    ids = surviving_ids[path]
                else:
                    ids = self._briefing_item_ids(path) or ()
                claims_by_briefing[briefing_id] = frozenset(ids)
        claims: set[str] = set()
        for ids in claims_by_briefing.values():
            claims.update(ids)

        items_root = self.config.repo_path / self.config.managed_items_dir
        if items_root.exists():
            for path in sorted(items_root.rglob("*.md")):
                if not path.is_file():
                    continue
                if _FOREIGN_ITEM_FILE_RE.match(path.name):
                    # Another publisher's item file; its own sweep owns it.
                    continue
                item_id, published_at, briefing_ids = self._read_item_fields(path)
                expired = (
                    _parse_date_prefix(published_at, "published_at", path) < cutoff
                )
                if expired and item_id not in claims and path not in reserved:
                    deletions.append(path)
                    continue
                live_refs = [
                    ref
                    for ref in briefing_ids
                    if item_id in claims_by_briefing.get(ref, frozenset())
                ]
                if live_refs != briefing_ids:
                    rewrites[path] = self._strip_item_membership(path, live_refs)
        return rewrites, deletions

    def _prune_briefing_file(
        self, path: Path
    ) -> tuple[str, Optional[bytes], tuple[str, ...]]:
        """Remove this publisher's part of an expired shared Briefing file.

        Returns ``("untouched", None, ())`` when the file carries nothing of
        ours, ``("deleted", None, ())`` when nothing else is left in it, and
        ``("rewritten", content, remaining_ids)`` otherwise -- the other
        publisher's marked sections and ``dailyinfo-…`` ids stay verbatim.
        Unreadable frontmatter is treated as foreign rather than as an error:
        retention reads files this publisher did not just write.
        """

        try:
            item_ids = _frontmatter_field(path, "item_ids")
        except WebPublishError as exc:
            logger.warning(
                "web retention: leaving %s alone (%s)", path.name, sanitize_error(exc)
            )
            return "untouched", None, ()
        if item_ids is None:
            item_ids = []
        if not isinstance(item_ids, list) or not all(
            isinstance(value, str) for value in item_ids
        ):
            logger.warning(
                "web retention: leaving %s alone (item_ids is not a list of strings)",
                path.name,
            )
            return "untouched", None, ()
        split = _split_frontmatter_text(path.read_text(encoding="utf-8"))
        if split is None:
            return "untouched", None, ()
        frontmatter, body = split
        foreign_blocks = [match.group(0) for match in _SYNC_SECTION_RE.finditer(body)]
        our_body = _SYNC_SECTION_RE.sub("", body).strip()
        our_ids = [
            value for value in item_ids if not value.startswith(_FOREIGN_ID_PREFIX)
        ]
        foreign_ids = [
            value for value in item_ids if value.startswith(_FOREIGN_ID_PREFIX)
        ]
        if not our_body and not our_ids:
            return "untouched", None, ()
        remaining_body = "\n\n".join(foreign_blocks)
        if not remaining_body and not foreign_ids:
            return "deleted", None, ()
        new_frontmatter = _replace_frontmatter_field(
            frontmatter, "item_ids", foreign_ids
        )
        rendered = f"---\n{new_frontmatter}\n---\n"
        if remaining_body:
            rendered += f"{remaining_body}\n"
        return "rewritten", rendered.encode("utf-8"), tuple(foreign_ids)

    @staticmethod
    def _briefing_item_ids(path: Path) -> Optional[tuple[str, ...]]:
        """Item ids a managed Briefing lists; None when it cannot be read."""

        try:
            values = _frontmatter_field(path, "item_ids")
        except WebPublishError:
            return None
        if values is None:
            return ()
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            return None
        return tuple(values)

    @staticmethod
    def _read_item_fields(path: Path) -> tuple[str, Any, list[str]]:
        item_id = _frontmatter_field(path, "id")
        if not isinstance(item_id, str):
            raise WebPublishError(f"managed Web Item identity is invalid: {path.name}")
        published_at = _frontmatter_field(path, "published_at")
        briefing_ids = _frontmatter_field(path, "briefing_ids")
        if briefing_ids is None:
            briefing_ids = []
        if not isinstance(briefing_ids, list) or not all(
            isinstance(value, str) for value in briefing_ids
        ):
            raise WebPublishError(
                f"managed Web Item membership is invalid: {path.name}"
            )
        return item_id, published_at, briefing_ids

    @staticmethod
    def _strip_item_membership(path: Path, refs: list[str]) -> bytes:
        """Rewrite ``briefing_ids`` in place; every other byte is preserved."""

        split = _split_frontmatter_text(path.read_text(encoding="utf-8"))
        if split is None:
            raise WebPublishError(f"managed Web Item has no frontmatter: {path.name}")
        frontmatter, body = split
        new_frontmatter = _replace_frontmatter_field(
            frontmatter, "briefing_ids", list(refs)
        )
        return f"---\n{new_frontmatter}\n---\n{body}".encode("utf-8")

    def _validate_and_sync_repo(self) -> None:
        repo = self.config.repo_path
        if not repo.is_dir():
            raise WebPublishError(f"configured Web repo does not exist: {repo.name}")
        if not (repo / ".git").exists():
            raise WebPublishError("configured Web path is not a Git checkout")
        top = self._git_stdout(
            ("rev-parse", "--show-toplevel"), stage="validate Web checkout"
        )
        if Path(top).resolve() != repo:
            raise WebPublishError("configured Web path is not the Git checkout root")
        branch = self._git_stdout(
            ("branch", "--show-current"), stage="validate Web branch"
        )
        if branch != self.config.expected_branch:
            raise WebPublishError(
                f"Web checkout branch mismatch: expected {self.config.expected_branch}, got {branch or 'detached'}"
            )
        remote = self._git_stdout(
            ("remote", "get-url", "origin"), stage="validate Web remote"
        )
        if remote != self.config.expected_remote:
            raise WebPublishError(
                "Web checkout origin remote does not match configuration"
            )
        self._assert_clean()

        self._run_git(
            ("fetch", "origin", self.config.expected_branch), stage="fetch Web branch"
        )
        remote_ref = f"refs/remotes/origin/{self.config.expected_branch}"
        remote_head = self._git_stdout(
            ("rev-parse", remote_ref), stage="read Web remote"
        )
        local_head = self._git_stdout(("rev-parse", "HEAD"), stage="read Web HEAD")
        if local_head == remote_head:
            self._remote_needs_push = False
            return
        if self._is_ancestor(local_head, remote_head):
            self._run_git(
                ("pull", "--ff-only", "origin", self.config.expected_branch),
                stage="fast-forward Web checkout",
            )
            self._assert_clean()
            self._remote_needs_push = False
            return
        if self._is_ancestor(remote_head, local_head):
            subjects = self._git_stdout(
                ("log", "--format=%s", f"{remote_ref}..HEAD"),
                stage="inspect local Web commits",
            ).splitlines()
            if not subjects or not all(
                subject.startswith("publish(") or subject.startswith("publish:")
                for subject in subjects
            ):
                raise WebPublishError(
                    "Web checkout is ahead of origin with non-publisher commits"
                )
            self._remote_needs_push = True
            return
        raise WebPublishError(
            "Web checkout and origin have diverged; manual reconcile required"
        )

    def _run_web_gates(self) -> None:
        for command in self.config.validation_commands:
            self._run_process(command, stage=f"Web validation ({command[0]})")

    def _run_process(
        self, command: Sequence[str], *, stage: str, check: bool = True
    ) -> subprocess.CompletedProcess:
        try:
            result = self.runner(
                list(command),
                cwd=str(self.config.repo_path),
                capture_output=True,
                text=True,
                timeout=self.config.timeout_seconds,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WebPublishError(f"{stage} failed: {sanitize_error(exc)}") from exc
        if check and result.returncode != 0:
            detail = result.stderr or result.stdout or "command failed"
            raise WebPublishError(f"{stage} failed: {sanitize_error(detail)}")
        return result

    def _run_git(
        self, args: Sequence[str], *, stage: str, check: bool = True
    ) -> subprocess.CompletedProcess:
        return self._run_process(("git", *args), stage=stage, check=check)

    def _git_stdout(self, args: Sequence[str], *, stage: str) -> str:
        return (self._run_git(args, stage=stage).stdout or "").strip()

    def _is_ancestor(self, older: str, newer: str) -> bool:
        result = self._run_git(
            ("merge-base", "--is-ancestor", older, newer),
            stage="inspect Web history",
            check=False,
        )
        return result.returncode == 0

    def _assert_clean(self) -> None:
        status = self._git_status()
        if status:
            raise WebPublishError("Web checkout must be clean")

    def _assert_owned_worktree(self, owned: Iterable[Path]) -> None:
        status = self._git_status()
        if not status:
            return
        allowed = {self._relative(path) for path in owned}
        actual = set()
        for line in status.splitlines():
            if len(line) < 4:
                raise WebPublishError("Web checkout returned malformed Git status")
            actual.add(line[3:].strip().strip('"'))
        if not actual.issubset(allowed):
            raise WebPublishError(
                "Web transaction detected an unexpected worktree change"
            )

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.config.repo_path).as_posix()

    def _git_status(self) -> str:
        result = self._run_git(
            ("status", "--porcelain=v1", "--untracked-files=all"),
            stage="inspect Web checkout",
        )
        # Preserve the two leading porcelain status columns.  Calling
        # ``strip()`` here would turn `` M path`` into ``M path`` and make
        # the path parser drop its first character.
        return (result.stdout or "").rstrip("\r\n")

    @staticmethod
    def _atomic_write(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_name = None
        try:
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
            try:
                dir_fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except OSError:
            if temp_name is not None:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
            raise

    def _cleanup_transaction(
        self,
        desired: Mapping[Path, bytes],
        originals: Mapping[Path, Optional[bytes]],
        changed: Iterable[Path],
        deletions: Sequence[Path] = (),
    ) -> None:
        # A push failure leaves an auditable local publisher commit in place;
        # only pre-commit failures are eligible for file rollback.
        if self._commit_created:
            return
        if self._last_external_ref is not None:
            try:
                subjects = self._git_stdout(
                    ("show", "-s", "--format=%s", self._last_external_ref),
                    stage="inspect Web transaction",
                )
            except WebPublishError:
                subjects = ""
            if subjects.startswith("publish(") or subjects.startswith("publish:"):
                return
        try:
            staged = self._run_git(
                ("diff", "--cached", "--name-only"),
                stage="inspect staged rollback",
                check=False,
            )
            if staged.returncode == 0 and staged.stdout:
                self._run_git(
                    (
                        "reset",
                        "--",
                        *[self._relative(path) for path in [*desired, *deletions]],
                    ),
                    stage="unstage Web transaction",
                    check=False,
                )
            for path in changed:
                original = originals[path]
                current = path.read_bytes() if path.exists() else None
                # A deletion's expected state is absence; a written file's is
                # its content.  Both were recorded by the transaction.
                expected = desired.get(path)
                if current != expected:
                    raise WebPublishError(
                        "Web transaction changed unexpectedly; refusing unsafe rollback"
                    )
                if original is None:
                    path.unlink()
                else:
                    self._atomic_write(path, original)
        except WebPublishError:
            raise
        except OSError as exc:
            raise WebPublishError(
                f"Web transaction rollback failed: {sanitize_error(exc)}"
            ) from exc


__all__ = [
    "DEFAULT_WEB_BRANCH",
    "DEFAULT_WEB_REMOTE",
    "DEFAULT_WEB_VALIDATION_COMMANDS",
    "DEFAULT_WEB_WINDOW_DAYS",
    "WEB_SINK",
    "WebPublishConfig",
    "WebPublisher",
    "WebPublishError",
    "serialize_web_briefing",
    "serialize_web_item",
]
