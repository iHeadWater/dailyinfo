"""Venue program-feed providers and normalization for conference statistics.

The program feed is a whole-conference dataset, not an RSS stream: it carries
decisions, tracks, topics and each author's affiliation.  It is therefore
fetched directly by a provider, sitting beside (not inside) the FreshRSS
``rss`` collection path.  Only provider implementations listed in
``SUPPORTED_PROVIDERS`` may run; an unknown provider fails closed instead of
guessing a format.
"""

from __future__ import annotations

from html import unescape
import hashlib
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests

DEFAULT_TIMEOUT_SECONDS = 60
MAX_FEED_BYTES = 64 * 1024 * 1024
PROVIDER_VIRTUAL_PROGRAM_JSON = "virtual_program_json"
SUPPORTED_PROVIDERS = (PROVIDER_VIRTUAL_PROGRAM_JSON,)
_DECISION_TOKEN_RE = re.compile(r"\(([^()]*)\)\s*$")
_EVENT_ALIAS_FORUM_RE = re.compile(r"^\d{4}-[A-Za-z]+--\d+-[0-9a-fA-F]+$")
_DEFAULT_DECISIONS = {
    "accept (oral)": "oral",
    "accept (spotlight)": "spotlight",
    "accept (poster)": "poster",
}
_DEFAULT_EVENTTYPES = {"oral": "oral", "spotlight": "spotlight", "poster": "poster"}
_DEFAULT_PRIORITY = ("oral", "spotlight", "poster")
MAX_PROGRAM_RECORDS = 200_000
MAX_AUTHORS_PER_PAPER = 2_000
MAX_TITLE_CHARS = 2_000
MAX_FIELD_CHARS = 1_024
MAX_AFFILIATION_CHARS = 1_000
MAX_UID_CHARS = 512
MAX_PAPER_URL_CHARS = 2_048
MAX_FORUM_ID_CHARS = 256
MAX_DECISION_CHARS = 512
MAX_AUTHOR_NAME_CHARS = 512


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


class ProgramFeedError(RuntimeError):
    """The feed could not be fetched, parsed or validated."""


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return unescape(value).strip()


def _presentation_rules(
    stats_cfg: dict,
) -> tuple[dict[str, str], dict[str, str], tuple[str, ...]]:
    raw = stats_cfg.get("presentation")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ProgramFeedError("stats.presentation must be an object")
    decisions = dict(_DEFAULT_DECISIONS)
    eventtypes = dict(_DEFAULT_EVENTTYPES)
    for target, default in (("decisions", decisions), ("eventtypes", eventtypes)):
        provided = raw.get(target, {})
        if provided is None:
            provided = {}
        if not isinstance(provided, dict):
            raise ProgramFeedError(f"stats.presentation.{target} must be an object")
        for key, value in provided.items():
            if not isinstance(key, str) or not key.strip():
                raise ProgramFeedError(
                    f"stats.presentation.{target} keys must be non-empty strings"
                )
            if not isinstance(value, str) or not value.strip():
                raise ProgramFeedError(
                    f"stats.presentation.{target} values must be non-empty strings"
                )
            default[key.strip().lower()] = value.strip().lower()
    priority = raw.get("priority", _DEFAULT_PRIORITY)
    if (
        not isinstance(priority, (list, tuple))
        or not priority
        or not all(isinstance(item, str) and item.strip() for item in priority)
    ):
        raise ProgramFeedError(
            "stats.presentation.priority must be a non-empty list of labels"
        )
    normalized_priority = tuple(item.strip().lower() for item in priority)
    if len(set(normalized_priority)) != len(normalized_priority):
        raise ProgramFeedError("stats.presentation.priority contains duplicates")
    return decisions, eventtypes, normalized_priority


def _decision_label(
    decision: Any, decisions: dict[str, str], priority: tuple[str, ...]
) -> str:
    if not isinstance(decision, str) or not decision.strip():
        raise ProgramFeedError("accepted record has no decision")
    text = decision.strip()
    lowered = text.lower()
    if lowered in decisions:
        label = decisions[lowered]
    else:
        match = _DECISION_TOKEN_RE.search(lowered)
        token = match.group(1).strip() if match else ""
        if token in decisions:
            label = decisions[token]
        elif token in priority:
            label = token
        else:
            raise ProgramFeedError(f"unknown presentation label for decision {text!r}")
    if label not in priority:
        raise ProgramFeedError(
            f"presentation label {label!r} is not listed in priority"
        )
    return label


def _eventtype_label(
    eventtype: Any, eventtypes: dict[str, str], priority: tuple[str, ...]
) -> str | None:
    if not isinstance(eventtype, str) or not eventtype.strip():
        return None
    lowered = eventtype.strip().lower()
    if lowered in eventtypes:
        label = eventtypes[lowered]
    elif lowered in priority:
        label = lowered
    else:
        return None
    if label not in priority:
        raise ProgramFeedError(
            f"eventtype presentation label {label!r} is not listed in priority"
        )
    return label


def _paper_presentation(
    record: dict,
    decisions: dict[str, str],
    eventtypes: dict[str, str],
    priority: tuple[str, ...],
) -> str:
    decision = _decision_label(record.get("decision"), decisions, priority)
    eventtype = _eventtype_label(record.get("eventtype"), eventtypes, priority)
    candidates = [decision]
    if eventtype is not None:
        candidates.append(eventtype)
    return min(candidates, key=lambda label: priority.index(label))


def fetch_program_feed(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_FEED_BYTES,
) -> bytes:
    """Fetch one program feed; config owns the URL, never a request argument."""

    if not isinstance(url, str) or not url.strip():
        raise ProgramFeedError("program feed URL is required")
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ProgramFeedError("program feed URL must be an https URL")
    try:
        response = requests.get(
            url.strip(),
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        )
    except Exception as exc:  # requests exceptions must not leak headers/URLs
        raise ProgramFeedError(
            f"program feed request failed ({exc.__class__.__name__})"
        ) from None
    try:
        status = getattr(response, "status_code", 0)
        if not isinstance(status, int) or status < 200 or status >= 300:
            raise ProgramFeedError(f"program feed request failed with HTTP {status}")
        headers = getattr(response, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            declared = headers.get("Content-Length") or headers.get("content-length")
            try:
                if declared is not None and int(declared) > max_bytes:
                    raise ProgramFeedError(f"program feed exceeds {max_bytes} bytes")
            except (TypeError, ValueError):
                pass
        try:
            iter_content = getattr(response, "iter_content", None)
            if callable(iter_content):
                chunks: list[bytes] = []
                total = 0
                for chunk in iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    if not isinstance(chunk, (bytes, bytearray)):
                        raise ProgramFeedError("program feed response has no body")
                    total += len(chunk)
                    if total > max_bytes:
                        raise ProgramFeedError(
                            f"program feed exceeds {max_bytes} bytes"
                        )
                    chunks.append(bytes(chunk))
                return b"".join(chunks)
            content = getattr(response, "content", None)
            if content is None:
                text = getattr(response, "text", "")
                if not isinstance(text, str):
                    raise ProgramFeedError("program feed response has no body")
                content = text.encode(getattr(response, "encoding", None) or "utf-8")
            if not isinstance(content, (bytes, bytearray)):
                raise ProgramFeedError("program feed response has no body")
            raw = bytes(content)
            if len(raw) > max_bytes:
                raise ProgramFeedError(f"program feed exceeds {max_bytes} bytes")
            return raw
        except ProgramFeedError:
            raise
        except Exception as exc:
            raise ProgramFeedError(
                f"program feed read failed ({exc.__class__.__name__})"
            ) from None
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def parse_program_feed(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ProgramFeedError("program feed is not valid JSON") from None
    if not isinstance(data, dict):
        raise ProgramFeedError("program feed must be a JSON object")
    if not isinstance(data.get("results"), list):
        raise ProgramFeedError("program feed has no results list")
    return data


def normalize_program(data: dict, stats_cfg: dict) -> dict:
    """Filter, dedupe and normalize a venue program feed.

    Author names never leave this function: the normalized paper only keeps
    each author's affiliation list so downstream tables cannot leak PII.
    """

    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ProgramFeedError("program feed has no results list")
    if len(data["results"]) > MAX_PROGRAM_RECORDS:
        raise ProgramFeedError("program feed has too many records")
    if not isinstance(stats_cfg, dict):
        raise ProgramFeedError("stats configuration must be an object")
    tracks = stats_cfg.get("main_tracks")
    if (
        not isinstance(tracks, list)
        or not tracks
        or not all(isinstance(track, str) and track.strip() for track in tracks)
    ):
        raise ProgramFeedError("stats.main_tracks must be a non-empty list")
    track_urls = {track.strip() for track in tracks}
    accepted_prefix = stats_cfg.get("accepted_prefix", "Accept")
    if not isinstance(accepted_prefix, str) or not accepted_prefix.strip():
        raise ProgramFeedError("stats.accepted_prefix must be a non-empty string")
    accepted_prefix = accepted_prefix.strip().lower()
    if stats_cfg.get("field_source", "topic") != "topic":
        raise ProgramFeedError("stats.field_source must be 'topic'")
    decisions, eventtypes, priority = _presentation_rules(stats_cfg)

    accepted_rows: list[dict] = []
    accepted_records = 0
    for item in data["results"]:
        if not isinstance(item, dict):
            raise ProgramFeedError("program feed record is not an object")
        source_url = item.get("sourceurl")
        if not isinstance(source_url, str) or source_url.strip() not in track_urls:
            continue
        decision = item.get("decision")
        if not isinstance(decision, str) or not decision.strip().lower().startswith(
            accepted_prefix
        ):
            continue
        if len(decision) > MAX_DECISION_CHARS:
            raise ProgramFeedError("accepted record has an overlong decision")
        accepted_records += 1
        paper_url = item.get("paper_url")
        stripped_url = ""
        forum_id = ""
        alias_forum = False
        if isinstance(paper_url, str) and paper_url.strip():
            stripped_url = paper_url.strip()
            if len(stripped_url) > MAX_PAPER_URL_CHARS:
                raise ProgramFeedError("accepted record has an overlong paper_url")
            parsed_url = urlsplit(stripped_url)
            if (
                parsed_url.scheme.lower() not in {"http", "https"}
                or not parsed_url.netloc
            ):
                raise ProgramFeedError("accepted record has an invalid paper_url")
            ids = parse_qs(parsed_url.query).get("id") or []
            forum_id = ids[0].strip() if ids else ""
            if len(forum_id) > MAX_FORUM_ID_CHARS:
                raise ProgramFeedError("accepted record has an overlong forum id")
            if not forum_id:
                raise ProgramFeedError(
                    "accepted record is missing forum id in paper_url"
                )
            if _has_control_chars(forum_id):
                raise ProgramFeedError("accepted record has an invalid forum id")
            if _EVENT_ALIAS_FORUM_RE.fullmatch(forum_id):
                # Virtual sites expose an extra Oral event row whose paper_url
                # uses a synthetic event id (e.g. 2026-Oral--11330-7ac2ef22)
                # and the same uid as the real poster row.  It is an event
                # alias, not a second paper.
                alias_forum = True
                forum_id = ""
        uid_raw = item.get("uid")
        uid = uid_raw.strip() if isinstance(uid_raw, str) else ""
        if len(uid) > MAX_UID_CHARS:
            raise ProgramFeedError("accepted record has an overlong uid")
        if _has_control_chars(uid):
            raise ProgramFeedError("accepted record has an invalid uid")
        if not forum_id and not uid:
            raise ProgramFeedError("accepted record is missing forum id")
        accepted_rows.append(
            {
                "item": item,
                "forum_id": forum_id,
                "uid": uid,
                "source_url": stripped_url,
                "real_forum": bool(forum_id),
                "alias_forum": alias_forum,
            }
        )

    if not accepted_rows:
        raise ProgramFeedError("program feed has no accepted main-track records")

    # Oral and poster event rows can describe the same paper.  Some event rows
    # omit paper_url entirely (observed on the live NeurIPS feed), so union by
    # forum id *and* the per-paper uid before considering a row a new paper.
    parents = list(range(len(accepted_rows)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    by_forum: dict[str, int] = {}
    for index, entry in enumerate(accepted_rows):
        if entry["forum_id"]:
            if entry["forum_id"] in by_forum:
                union(index, by_forum[entry["forum_id"]])
            else:
                by_forum[entry["forum_id"]] = index
    by_uid: dict[str, list[int]] = {}
    for index, entry in enumerate(accepted_rows):
        if entry["uid"]:
            by_uid.setdefault(entry["uid"], []).append(index)
    for indices in by_uid.values():
        distinct_forums = {
            accepted_rows[index]["forum_id"]
            for index in indices
            if accepted_rows[index]["forum_id"]
        }
        if len(distinct_forums) > 1:
            # A uid collision across different forum papers: keep those papers
            # separate.  A row without a real forum id (missing paper_url or a
            # virtual event alias) cannot be attached to one of them, and must
            # not become a uid-only phantom paper.
            if any(not accepted_rows[index]["forum_id"] for index in indices):
                raise ProgramFeedError(
                    "accepted record uid matches multiple forum papers"
                )
            continue
        for other in indices[1:]:
            union(indices[0], other)
    grouped: dict[int, list[dict]] = {}
    for index, entry in enumerate(accepted_rows):
        grouped.setdefault(find(index), []).append(entry)

    papers: list[dict] = []
    for entries in grouped.values():
        forum_ids = sorted(
            {entry["forum_id"] for entry in entries if entry["forum_id"]}
        )
        if len(forum_ids) > 1:
            raise ProgramFeedError(
                "inconsistent duplicate records for one paper: different forum ids"
            )
        if forum_ids:
            paper_id = forum_ids[0]
        else:
            uids = sorted({entry["uid"] for entry in entries if entry["uid"]})
            if len(uids) != 1:
                raise ProgramFeedError("accepted record is missing forum id")
            paper_id = uids[0]
        if not forum_ids and any(entry.get("alias_forum") for entry in entries):
            raise ProgramFeedError(
                "accepted record uses a virtual event alias without a real forum id"
            )
        titles: list[str] = []
        signatures: list[list[tuple[str, str]]] = []
        affiliations_by_row: list[list[list[str]]] = []
        field_candidates: list[tuple[str, str, int]] = []
        presentations: list[str] = []
        for row_index, entry in enumerate(entries):
            row = entry["item"]
            title = _clean_text(row.get("name"))
            if not title:
                title = _clean_text(row.get("title"))
            if len(title) > MAX_TITLE_CHARS:
                raise ProgramFeedError(f"paper {paper_id} title is too long")
            titles.append(title)
            raw_topic = row.get("topic")
            topic = raw_topic.strip() if isinstance(raw_topic, str) else ""
            if len(topic) > MAX_FIELD_CHARS:
                raise ProgramFeedError(f"paper {paper_id} topic is too long")
            if topic and topic.casefold() != "none":
                event_label = _eventtype_label(
                    row.get("eventtype"), eventtypes, priority
                )
                field_candidates.append((event_label or "", topic, row_index))
            authors = row.get("authors")
            if authors is None:
                authors = []
            if not isinstance(authors, list):
                raise ProgramFeedError(f"paper {paper_id} authors must be a list")
            if len(authors) > MAX_AUTHORS_PER_PAPER:
                raise ProgramFeedError(f"paper {paper_id} has too many authors")
            affiliations: list[list[str]] = []
            signature: list[tuple[str, str]] = []
            for author in authors:
                if not isinstance(author, dict):
                    raise ProgramFeedError(f"paper {paper_id} has an invalid author")
                name = _clean_text(author.get("fullname"))
                if len(name) > MAX_AUTHOR_NAME_CHARS:
                    raise ProgramFeedError(f"paper {paper_id} author name is too long")
                if _has_control_chars(name):
                    raise ProgramFeedError(
                        f"paper {paper_id} has an invalid author name"
                    )
                institution = _clean_text(author.get("institution"))
                if len(institution) > MAX_AFFILIATION_CHARS:
                    raise ProgramFeedError(f"paper {paper_id} affiliation is too long")
                affiliations.append([institution] if institution else [])
                signature.append((name, institution))
            signatures.append(signature)
            affiliations_by_row.append(affiliations)
            presentations.append(
                _paper_presentation(row, decisions, eventtypes, priority)
            )
        if not any(titles):
            raise ProgramFeedError(f"paper {paper_id} has no title")
        chosen_presentation = min(
            presentations, key=lambda label: priority.index(label)
        )
        winning_rows = [
            index
            for index, presentation in enumerate(presentations)
            if presentation == chosen_presentation
        ]
        winning_titles = {titles[index] for index in winning_rows if titles[index]}
        if len(winning_titles) > 1:
            raise ProgramFeedError(
                f"inconsistent duplicate records for paper {paper_id}: title"
            )
        if winning_titles:
            title = next(titles[index] for index in winning_rows if titles[index])
        else:
            fallback_titles = {title for title in titles if title}
            if len(fallback_titles) > 1:
                raise ProgramFeedError(
                    f"inconsistent duplicate records for paper {paper_id}: title"
                )
            title = next(title for title in titles if title)
        winning_signatures = [
            (index, signatures[index]) for index in winning_rows if signatures[index]
        ]
        if len({tuple(signature) for _, signature in winning_signatures}) > 1:
            raise ProgramFeedError(
                f"inconsistent duplicate records for paper {paper_id}: authors"
            )
        if winning_signatures:
            author_index = winning_signatures[0][0]
        else:
            all_signatures = [
                (index, signatures[index])
                for index in range(len(entries))
                if signatures[index]
            ]
            if len({tuple(signature) for _, signature in all_signatures}) > 1:
                raise ProgramFeedError(
                    f"inconsistent duplicate records for paper {paper_id}: authors"
                )
            author_index = all_signatures[0][0] if all_signatures else None
        if author_index is None:
            chosen_affiliations = affiliations_by_row[-1] if affiliations_by_row else []
        else:
            chosen_affiliations = affiliations_by_row[author_index]
        # Duplicate event rows occasionally disagree on topic (observed on the
        # live NeurIPS feed).  Prefer the row whose eventtype itself matches
        # the winning presentation; otherwise keep feed order.  This is
        # deterministic and never injects a fabricated topic.
        field_candidates.sort(
            key=lambda candidate: (
                0 if candidate[0] == chosen_presentation else 1,
                candidate[2],
            )
        )
        field = field_candidates[0][1] if field_candidates else "未分类"
        if field == "未分类":
            field_group = "未分类"
        else:
            group = field.split("->", 1)[0].strip()
            field_group = group or "未分类"
        source_urls = [
            entry["source_url"] for entry in entries if entry.get("source_url")
        ]
        real_sources = [
            entry["source_url"]
            for entry in entries
            if entry.get("real_forum") and entry.get("source_url")
        ]
        source_url = (
            real_sources[0] if real_sources else (source_urls[0] if source_urls else "")
        )
        papers.append(
            {
                "paper_id": paper_id,
                "title": title,
                "presentation": chosen_presentation,
                "field": field,
                "field_group": field_group,
                "source_url": source_url,
                # Each author contributes one affiliation list.  Authors with
                # no recorded institution keep an empty list so the share
                # denominator can account for them as unknown.
                "author_affiliations": chosen_affiliations,
            }
        )
    papers.sort(key=lambda paper: paper["paper_id"])

    return {
        "papers": papers,
        "record_count": accepted_records,
        "duplicate_records": accepted_records - len(papers),
        "denominator_papers": len(papers),
    }


def load_program(source_cfg: dict, *, fetcher=None) -> dict:
    """Dispatch the configured provider and return normalized papers plus hash."""

    if not isinstance(source_cfg, dict):
        raise ProgramFeedError("source config must be an object")
    stats = source_cfg.get("stats")
    if not isinstance(stats, dict):
        raise ProgramFeedError("stats configuration is required")
    provider = stats.get("provider")
    if provider not in SUPPORTED_PROVIDERS:
        raise ProgramFeedError(f"unsupported program provider: {provider!r}")
    url = stats.get("program_url")
    if not isinstance(url, str) or not url.strip():
        raise ProgramFeedError("stats.program_url is required")
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ProgramFeedError("stats.program_url must be an https URL")
    if not isinstance(stats.get("main_tracks"), list) or not stats.get("main_tracks"):
        raise ProgramFeedError("stats.main_tracks must be a non-empty list")
    fetch = fetcher or fetch_program_feed
    raw = fetch(url.strip())
    if not isinstance(raw, (bytes, bytearray)):
        raise ProgramFeedError("program feed fetcher must return bytes")
    raw = bytes(raw)
    data = parse_program_feed(raw)
    result = normalize_program(data, stats)
    result["feed_sha256"] = hashlib.sha256(raw).hexdigest()
    return result
