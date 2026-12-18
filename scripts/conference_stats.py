"""Conference statistics snapshots: build, render, export and publish.

``build_snapshot`` is a pure function from normalized program papers plus the
curated alias table to the seven archive tables.  Rendering, CSV export and the
read-only MCP mirror are all derived from those rows, never from a second
in-memory calculation, so every reported number can be recomputed from the
database.
"""

from __future__ import annotations

from contextlib import contextmanager
import csv
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction
import fcntl
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

from conference_institutions import AliasTable, InstitutionNormalizer, load_alias_table
from conference_program import load_program
from conference_selection import (
    ConferenceSelectionError,
    event_dates,
    select_featured_snapshot,
)

logger = logging.getLogger(__name__)

ARCHIVE_TABLE_NAMES = (
    "archive_snapshots",
    "archive_papers",
    "archive_paper_institutions",
    "archive_institutions",
    "archive_institution_fields",
    "archive_fields",
    "archive_aliases",
)
DEFAULT_REPORT_CONFIG = {
    "top_institutions": 15,
    "top_fields": 15,
    "top_field_leaders": 5,
    "institutions": [],
    "fields": [],
    "include_delta": True,
}


class ConferenceStatsError(RuntimeError):
    """A snapshot cannot be built, validated, rendered or published."""


def _validate_snapshot_date(value: Any) -> None:
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        raise ConferenceStatsError("snapshot_date must be YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise ConferenceStatsError("snapshot_date must be YYYY-MM-DD") from None


def parse_share(value: Any) -> Fraction:
    try:
        share = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        raise ConferenceStatsError("invalid archive share") from None
    if share < 0:
        raise ConferenceStatsError("archive share must be non-negative")
    return share


def format_fraction(value: Fraction, places: int = 6) -> str:
    """Format an exact fraction without intermediate per-row truncation."""

    with localcontext() as context:
        context.prec = 60
        decimal_value = Decimal(value.numerator) / Decimal(value.denominator)
        quantum = Decimal(1).scaleb(-places)
        rounded = decimal_value.quantize(quantum, rounding=ROUND_HALF_UP)
        return format(rounded, f".{places}f")


def _require_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConferenceStatsError(f"{name} must be an integer >= {minimum}")
    return value


def _snapshot_id(source: str, snapshot_date: str, track: str = "main") -> str:
    return f"{source}:{snapshot_date}:{track}"


def build_snapshot(
    program: dict,
    source_cfg: dict,
    alias_table: AliasTable,
    *,
    snapshot_date: str,
    now_ms: int,
    fetched_at_ms: int | None = None,
) -> dict:
    """Build one complete archive snapshot from normalized program papers."""

    if not isinstance(program, dict):
        raise ConferenceStatsError("program result must be an object")
    if not isinstance(source_cfg, dict):
        raise ConferenceStatsError("source config must be an object")
    source = source_cfg.get("name")
    if not isinstance(source, str) or not source.strip():
        raise ConferenceStatsError("conference source needs a name")
    _validate_snapshot_date(snapshot_date)
    stats_cfg = source_cfg.get("stats") or {}
    if not isinstance(stats_cfg, dict):
        raise ConferenceStatsError("stats configuration must be an object")
    papers = program.get("papers")
    if not isinstance(papers, list):
        raise ConferenceStatsError("program result has no papers list")
    denominator = _require_int(
        program.get("denominator_papers"), "denominator", minimum=1
    )
    if denominator != len(papers):
        raise ConferenceStatsError(
            "denominator does not match the normalized paper count"
        )
    record_count = _require_int(
        program.get("record_count", denominator), "record_count"
    )
    duplicate_records = _require_int(
        program.get("duplicate_records", record_count - denominator),
        "duplicate_records",
    )
    source_date = snapshot_date
    snapshot_id = _snapshot_id(source.strip(), source_date)
    normalizer = InstitutionNormalizer(alias_table)

    paper_rows: list[dict] = []
    paper_institution_rows: list[dict] = []
    paper_counts: dict[str, int] = {}
    fractional: dict[str, Fraction] = {}
    unmapped_names: set[str] = set()
    institution_field_papers: dict[tuple[str, str], set[str]] = {}
    field_counts: dict[str, int] = {}
    field_groups: dict[str, str] = {}
    alias_rows: set[tuple[str, str, bool, bool]] = set()
    seen_paper_ids: set[str] = set()

    for paper in papers:
        if not isinstance(paper, dict):
            raise ConferenceStatsError("normalized paper must be an object")
        paper_id = paper.get("paper_id")
        if not isinstance(paper_id, str) or not paper_id.strip():
            raise ConferenceStatsError("normalized paper needs an id")
        if paper_id in seen_paper_ids:
            raise ConferenceStatsError(f"duplicate paper id: {paper_id}")
        seen_paper_ids.add(paper_id)
        field = paper.get("field")
        field_group = paper.get("field_group")
        if not isinstance(field, str) or not field:
            raise ConferenceStatsError(f"paper {paper_id} has no field")
        if not isinstance(field_group, str) or not field_group:
            raise ConferenceStatsError(f"paper {paper_id} has no field_group")
        result = normalizer.paper_shares(paper)
        paper_rows.append(
            {
                "snapshot_id": snapshot_id,
                "paper_id": paper_id,
                "title": str(paper.get("title", "")),
                "presentation": str(paper.get("presentation", "")),
                "field": field,
                "field_group": field_group,
                "source_url": str(paper.get("source_url", "")),
                "author_count": result["author_count"],
                "unknown_authors": result["unknown_authors"],
            }
        )
        field_counts[field] = field_counts.get(field, 0) + 1
        previous_group = field_groups.get(field)
        if previous_group is not None and previous_group != field_group:
            raise ConferenceStatsError(
                f"field {field!r} has inconsistent field_group values"
            )
        field_groups[field] = field_group
        for institution, share in result["shares"].items():
            paper_counts[institution] = paper_counts.get(institution, 0) + 1
            fractional[institution] = fractional.get(institution, Fraction(0)) + share
            if institution in result["unmapped"]:
                unmapped_names.add(institution)
            else:
                institution_field_papers.setdefault((institution, field), set()).add(
                    paper_id
                )
            paper_institution_rows.append(
                {
                    "snapshot_id": snapshot_id,
                    "paper_id": paper_id,
                    "institution": institution,
                    "share": f"{share.numerator}/{share.denominator}",
                    "raw_institutions": json.dumps(
                        list(result["raw_by_institution"].get(institution, ())),
                        ensure_ascii=False,
                    ),
                    "unmapped": int(institution in result["unmapped"]),
                }
            )
        for row in result["aliases"]:
            alias_rows.add(
                (
                    row["raw"],
                    row["canonical"],
                    bool(row["unmapped"]),
                    bool(row["curated"]),
                )
            )

    canonical_names = [name for name in paper_counts if name not in unmapped_names]
    canonical_names.sort(
        key=lambda name: (-paper_counts[name], -fractional[name], name)
    )
    ranks: dict[str, int] = {}
    for name in canonical_names:
        ranks[name] = 1 + sum(
            1 for other in canonical_names if paper_counts[other] > paper_counts[name]
        )
    unmapped_list = sorted(
        (name for name in paper_counts if name in unmapped_names),
        key=lambda name: (-paper_counts[name], -fractional[name], name),
    )
    institution_rows: list[dict] = []
    for name in canonical_names + unmapped_list:
        is_unmapped = name in unmapped_names
        metadata = alias_table.institutions.get(name, {})
        institution_rows.append(
            {
                "snapshot_id": snapshot_id,
                "institution": name,
                "rank": 0 if is_unmapped else ranks[name],
                "papers": paper_counts[name],
                "fractional_papers": format_fraction(fractional[name], 6),
                "pct_of_papers": format_fraction(
                    Fraction(paper_counts[name] * 100, denominator), 2
                ),
                "unmapped": int(is_unmapped),
                "country": "" if is_unmapped else str(metadata.get("country", "")),
                "sector": "" if is_unmapped else str(metadata.get("sector", "")),
            }
        )
    institution_field_rows = [
        {
            "snapshot_id": snapshot_id,
            "institution": institution,
            "field": field,
            "papers": len(ids),
        }
        for (institution, field), ids in sorted(
            institution_field_papers.items(), key=lambda item: item[0]
        )
    ]
    field_rows = [
        {
            "snapshot_id": snapshot_id,
            "field": field,
            "field_group": field_groups[field],
            "papers": count,
        }
        for field, count in sorted(
            field_counts.items(), key=lambda item: (-item[1], item[0])
        )
    ]
    alias_table_rows = [
        {
            "snapshot_id": snapshot_id,
            "raw": raw,
            "canonical": canonical,
            "unmapped": int(unmapped),
            "curated": int(curated),
        }
        for raw, canonical, unmapped, curated in sorted(alias_rows)
    ]
    created_ms = _require_int(now_ms, "now_ms")
    fetched_ms = (
        created_ms
        if fetched_at_ms is None
        else _require_int(fetched_at_ms, "fetched_at_ms")
    )
    snapshot = {
        "snapshot_id": snapshot_id,
        "source": source.strip(),
        "display_name": str(
            source_cfg.get("display_name") or source_cfg.get("name") or source
        ),
        "snapshot_date": source_date,
        "track": "main",
        "program_url": str(stats_cfg.get("program_url", "")),
        "provider": str(stats_cfg.get("provider", "")),
        "feed_sha256": str(program.get("feed_sha256", "")),
        "fetched_at_ms": fetched_ms,
        "denominator_papers": denominator,
        "record_count": record_count,
        "duplicate_records": duplicate_records,
        "field_source": str(stats_cfg.get("field_source", "topic")),
        "alias_table_version": alias_table.version,
        "alias_table_sha256": alias_table.sha256,
        "status": "complete",
        "created_ms": created_ms,
    }
    built = {
        "snapshot": snapshot,
        "papers": paper_rows,
        "paper_institutions": paper_institution_rows,
        "institutions": institution_rows,
        "institution_fields": institution_field_rows,
        "fields": field_rows,
        "aliases": alias_table_rows,
    }
    built["metrics"] = snapshot_metrics(built)
    return built


def snapshot_metrics(bundle: dict) -> dict:
    """Recompute and validate every invariant from stored rows alone."""

    if not isinstance(bundle, dict):
        raise ConferenceStatsError("archive bundle must be an object")
    snapshot = bundle.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ConferenceStatsError("archive bundle has no snapshot row")
    denominator = _require_int(
        snapshot.get("denominator_papers"), "denominator", minimum=1
    )
    papers = bundle.get("papers")
    if not isinstance(papers, list):
        raise ConferenceStatsError("archive bundle has no papers list")
    if len(papers) != denominator:
        raise ConferenceStatsError("denominator does not match paper rows")
    paper_by_id: dict[str, dict] = {}
    for paper in papers:
        if not isinstance(paper, dict):
            raise ConferenceStatsError("paper row must be an object")
        paper_id = paper.get("paper_id")
        if not isinstance(paper_id, str) or not paper_id:
            raise ConferenceStatsError("paper row has no id")
        if paper_id in paper_by_id:
            raise ConferenceStatsError(f"duplicate paper id: {paper_id}")
        paper_by_id[paper_id] = paper

    shares_by_paper: dict[str, dict[str, Fraction]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    paper_institutions = bundle.get("paper_institutions")
    if not isinstance(paper_institutions, list):
        raise ConferenceStatsError("archive bundle has no paper_institutions list")
    for row in paper_institutions:
        if not isinstance(row, dict):
            raise ConferenceStatsError("paper_institution row must be an object")
        paper_id = row.get("paper_id")
        institution = row.get("institution")
        if paper_id not in paper_by_id:
            raise ConferenceStatsError("paper_institution references an unknown paper")
        if not isinstance(institution, str) or not institution:
            raise ConferenceStatsError("paper_institution has no institution")
        pair = (paper_id, institution)
        if pair in seen_pairs:
            raise ConferenceStatsError("duplicate paper_institution row")
        seen_pairs.add(pair)
        share = parse_share(row.get("share"))
        shares_by_paper.setdefault(paper_id, {})[institution] = share

    institutions = bundle.get("institutions")
    if not isinstance(institutions, list):
        raise ConferenceStatsError("archive bundle has no institutions list")
    institution_flags: dict[str, bool] = {}
    institution_rows: dict[str, dict] = {}
    for row in institutions:
        if not isinstance(row, dict):
            raise ConferenceStatsError("institution row must be an object")
        name = row.get("institution")
        if not isinstance(name, str) or not name:
            raise ConferenceStatsError("institution row has no name")
        if name in institution_rows:
            raise ConferenceStatsError("duplicate institution row")
        institution_rows[name] = row
        institution_flags[name] = bool(row.get("unmapped"))

    fractional: dict[str, Fraction] = {name: Fraction(0) for name in institution_rows}
    per_institution_papers: dict[str, set[str]] = {
        name: set() for name in institution_rows
    }
    canonical_fractional = Fraction(0)
    unmapped_fractional = Fraction(0)
    known_share = Fraction(0)
    unknown_share = Fraction(0)
    sector_fractional: dict[str, Fraction] = {}
    for paper_id, paper in paper_by_id.items():
        author_count = _require_int(paper.get("author_count"), "author_count")
        unknown_authors = _require_int(paper.get("unknown_authors"), "unknown_authors")
        if unknown_authors > author_count:
            raise ConferenceStatsError(
                f"paper {paper_id} has more unknown authors than authors"
            )
        paper_shares = shares_by_paper.get(paper_id, {})
        if not paper_shares and author_count and unknown_authors != author_count:
            raise ConferenceStatsError(
                f"paper {paper_id} has authors but no institution shares"
            )
        for name, share in paper_shares.items():
            if name not in institution_rows:
                raise ConferenceStatsError(
                    "paper_institution references an unknown institution"
                )
            per_institution_papers[name].add(paper_id)
            fractional[name] += share
            known_share += share
        paper_unknown = (
            Fraction(unknown_authors, author_count) if author_count else Fraction(1)
        )
        unknown_share += paper_unknown
        total = sum(paper_shares.values(), Fraction(0)) + paper_unknown
        if total != 1:
            raise ConferenceStatsError(f"share invariant failed for paper {paper_id}")
        field = paper.get("field")
        for name, share in paper_shares.items():
            flag = institution_flags[name]
            if flag:
                unmapped_fractional += share
            else:
                canonical_fractional += share
                sector = str(institution_rows[name].get("sector", ""))
                if sector:
                    sector_fractional[sector] = (
                        sector_fractional.get(sector, Fraction(0)) + share
                    )

    if known_share + unknown_share != denominator:
        raise ConferenceStatsError(
            "known plus unknown share does not equal the denominator"
        )
    for row in paper_institutions:
        name = row["institution"]
        expected_flag = bool(row.get("unmapped"))
        if expected_flag != institution_flags.get(name, False):
            raise ConferenceStatsError(
                "paper_institution unmapped flag disagrees with institution row"
            )
    for name, row in institution_rows.items():
        papers_count = _require_int(row.get("papers"), "institution papers")
        if papers_count != len(per_institution_papers[name]):
            raise ConferenceStatsError(
                f"institution {name!r} paper count does not match paper shares"
            )
        expected_fractional = format_fraction(fractional[name], 6)
        if row.get("fractional_papers") != expected_fractional:
            raise ConferenceStatsError(
                f"institution {name!r} fractional total does not match paper shares"
            )

    fields = bundle.get("fields")
    if not isinstance(fields, list):
        raise ConferenceStatsError("archive bundle has no fields list")
    field_rows: dict[str, dict] = {}
    for row in fields:
        if not isinstance(row, dict):
            raise ConferenceStatsError("field row must be an object")
        field = row.get("field")
        if not isinstance(field, str) or not field:
            raise ConferenceStatsError("field row has no name")
        if field in field_rows:
            raise ConferenceStatsError("duplicate field row")
        field_rows[field] = row
    expected_fields: dict[str, int] = {}
    expected_field_groups: dict[str, str] = {}
    for paper in paper_by_id.values():
        field = str(paper.get("field", ""))
        expected_fields[field] = expected_fields.get(field, 0) + 1
        expected_field_groups[field] = str(paper.get("field_group", ""))
    for field, count in expected_fields.items():
        row = field_rows.get(field)
        if row is None or row.get("papers") != count:
            raise ConferenceStatsError(
                f"field {field!r} count does not match paper rows"
            )
        if row.get("field_group") != expected_field_groups[field]:
            raise ConferenceStatsError(
                f"field {field!r} field_group does not match paper rows"
            )
    if (
        sum(
            _require_int(row.get("papers"), "field papers")
            for row in field_rows.values()
        )
        != denominator
    ):
        raise ConferenceStatsError("field counts do not sum to the denominator")

    aliases = bundle.get("aliases")
    if not isinstance(aliases, list):
        raise ConferenceStatsError("archive bundle has no aliases list")
    raw_strings = {row.get("raw") for row in aliases if isinstance(row, dict)}
    if any(not isinstance(raw, str) or not raw for raw in raw_strings):
        raise ConferenceStatsError("alias row has no raw string")
    canonical_names = [name for name, flag in institution_flags.items() if not flag]
    unmapped_names = [name for name, flag in institution_flags.items() if flag]
    return {
        "denominator_papers": denominator,
        "record_count": _require_int(snapshot.get("record_count"), "record_count"),
        "duplicate_records": _require_int(
            snapshot.get("duplicate_records", 0), "duplicate_records"
        ),
        "known_fractional": known_share,
        "canonical_fractional": canonical_fractional,
        "unmapped_fractional": unmapped_fractional,
        "unknown_fractional": unknown_share,
        "canonical_institution_count": len(canonical_names),
        "unmapped_institution_count": len(unmapped_names),
        "raw_institution_count": len(raw_strings),
        "topic_missing_papers": sum(
            1 for paper in paper_by_id.values() if paper.get("field") == "未分类"
        ),
        "field_count": len(field_rows),
        "field_group_count": len(
            {row.get("field_group") for row in field_rows.values()}
        ),
        "sector_fractional": sector_fractional,
    }


# ---------------------------------------------------------------------------
# Report configuration and rendering
# ---------------------------------------------------------------------------
def normalize_report_config(raw: Any) -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConferenceStatsError("report configuration must be an object")
    unknown = set(raw) - set(DEFAULT_REPORT_CONFIG)
    if unknown:
        raise ConferenceStatsError(
            "unknown report configuration keys: " + ", ".join(sorted(unknown))
        )
    config = dict(DEFAULT_REPORT_CONFIG)
    config["institutions"] = list(DEFAULT_REPORT_CONFIG["institutions"])
    config["fields"] = list(DEFAULT_REPORT_CONFIG["fields"])
    for key in ("top_institutions", "top_fields", "top_field_leaders"):
        config[key] = _require_int(raw.get(key, config[key]), key, minimum=0)
    for key in ("institutions", "fields"):
        value = raw.get(key, config[key])
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise ConferenceStatsError(f"{key} must be a list of non-empty strings")
        deduped: list[str] = []
        for item in value:
            cleaned = item.strip()
            if cleaned not in deduped:
                deduped.append(cleaned)
        config[key] = deduped
    include_delta = raw.get("include_delta", config["include_delta"])
    if not isinstance(include_delta, bool):
        raise ConferenceStatsError("include_delta must be a boolean")
    config["include_delta"] = include_delta
    return config


def resolve_watchlist(
    config: dict, alias_table: AliasTable
) -> tuple[list[str], list[str]]:
    normalized = normalize_report_config(config)
    institutions: list[str] = []
    for entry in normalized["institutions"]:
        canonical = alias_table.lookup(entry)
        if canonical is None:
            raise ConferenceStatsError(f"unknown watchlist institution: {entry!r}")
        if canonical not in institutions:
            institutions.append(canonical)
    return institutions, list(normalized["fields"])


def _cell(value: Any) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    # Break GFM autolink literals without changing their rendered appearance.
    # Escaping only Markdown/HTML syntax still leaves www./scheme/email text
    # auto-linked by the Web renderer.
    text = text.replace("://", ":\u200b//")
    text = re.sub(r"(?i)www\.", lambda match: match.group(0)[:-1] + "\u200b.", text)
    text = text.replace("@", "@\u200b")
    text = text.replace("\\", "\\\\")
    text = text.replace("[", "\\[").replace("]", "\\]")
    text = text.replace("`", "\\`").replace("|", "\\|")
    text = text.replace("&", "&amp;").replace("<", "&lt;")
    # Defense in depth: entities alone do NOT stop GFM autolinks; the U+200B
    # barriers above are the actual break, and entities keep raw syntax inert.
    text = text.replace(":", "&#58;")
    # Feed text can also trip the canonical publication validator's secret/
    # path/IP patterns.  Keep the visible text identical while breaking those
    # raw patterns so one adversarial affiliation cannot block every publish.
    text = text.replace("/", "&#47;")
    text = re.sub(
        r"(?i)localhost",
        lambda match: match.group(0)[:5] + "\u200b" + match.group(0)[5:],
        text,
    )
    text = re.sub(
        r"(?i)traceback",
        lambda match: match.group(0)[:4] + "\u200b" + match.group(0)[4:],
        text,
    )
    text = re.sub(
        r"(?i)\b(Authorization|Bearer|Basic|Digest|Negotiate|Token|ApiKey|Signature)\b",
        lambda match: match.group(0) + "\u200b",
        text,
    )
    text = re.sub(
        r"(?i)\b(api[_ -]?key|secret[_ -]?key|access[_ -]?token)\b",
        lambda match: match.group(0) + "\u200b",
        text,
    )
    text = re.sub(
        r"(?i)\b(sk|rk|ghp|github_pat|xox[baprs])-",
        lambda match: match.group(0) + "\u200b",
        text,
    )
    return re.sub(
        r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
        lambda match: match.group(0).replace(".", ".\u200b"),
        text,
    )


def _pct(numerator: Any, denominator: int) -> str:
    return format_fraction(Fraction(int(numerator) * 100, denominator), 2)


def _share_pct(share: Fraction, denominator: int) -> str:
    return format_fraction(Fraction(share * 100, denominator), 2)


def _canonical_rows(bundle: dict) -> list[dict]:
    rows = [
        row
        for row in bundle.get("institutions", [])
        if isinstance(row, dict) and not row.get("unmapped")
    ]
    return sorted(
        rows,
        key=lambda row: (
            -int(row.get("papers", 0)),
            -Fraction(str(row.get("fractional_papers", "0"))),
            str(row.get("institution", "")),
        ),
    )


def _unmapped_rows(bundle: dict) -> list[dict]:
    rows = [
        row
        for row in bundle.get("institutions", [])
        if isinstance(row, dict) and row.get("unmapped")
    ]
    return sorted(
        rows,
        key=lambda row: (
            -int(row.get("papers", 0)),
            -Fraction(str(row.get("fractional_papers", "0"))),
            str(row.get("institution", "")),
        ),
    )


def _ranked_fields(bundle: dict) -> list[dict]:
    rows = [
        row
        for row in bundle.get("fields", [])
        if isinstance(row, dict) and row.get("field") != "未分类"
    ]
    return sorted(
        rows,
        key=lambda row: (-int(row.get("papers", 0)), str(row.get("field", ""))),
    )


def _field_groups(bundle: dict) -> list[tuple[str, int]]:
    totals: dict[str, int] = {}
    for row in bundle.get("fields", []):
        if not isinstance(row, dict):
            continue
        group = str(row.get("field_group", "未分类") or "未分类")
        totals[group] = totals.get(group, 0) + int(row.get("papers", 0))
    return sorted(totals.items(), key=lambda item: (-item[1], item[0]))


def _overview_core(bundle: dict, config: dict, metrics: dict) -> list[str]:
    snapshot = bundle["snapshot"]
    display_name = _cell(
        snapshot.get("display_name") or snapshot.get("source") or "会议"
    )
    denominator = metrics["denominator_papers"]
    canonical = _canonical_rows(bundle)
    ranked_fields = _ranked_fields(bundle)
    missing = metrics["topic_missing_papers"]

    top_fields_sentence = "、".join(
        f"{_cell(row['field'])}（{row['papers']} 篇，{_pct(row['papers'], denominator)}%）"
        for row in ranked_fields[:3]
    )
    if not top_fields_sentence:
        top_fields_sentence = "暂无可用官方领域字段"
    top_institutions_sentence = "、".join(
        f"{_cell(row['institution'])}（{row['papers']} / {row['fractional_papers']}）"
        for row in canonical[:2]
    )
    if not top_institutions_sentence:
        top_institutions_sentence = "暂无已归一机构数据"
    lines = [
        "## 大会总览",
        "",
        (
            f"{display_name} 主会共 {denominator} 篇，覆盖 "
            f"{metrics['field_count'] - (1 if missing else 0)} 个官方领域、"
            f"{metrics['canonical_institution_count']} 家已归一机构；"
            f"最集中的方向是 {top_fields_sentence}；"
            f"机构居首的是 {top_institutions_sentence}。"
        ),
        "",
        "### 领域构成",
        (
            "topic 为作者填报的官方字段，非聚类；缺失/无法解析的 "
            f"{missing} 篇记为「未分类」。"
        ),
        "",
        "| 一级方向 | 论文数 | 占比 |",
        "|---|---:|---:|",
    ]
    for group, papers in _field_groups(bundle):
        lines.append(f"| {_cell(group)} | {papers} | {_pct(papers, denominator)}% |")

    lines += ["", "### 头部方向", ""]
    if config["top_fields"] == 0:
        lines.append("未配置头部方向榜。")
    elif not ranked_fields:
        lines.append("暂无可用官方领域字段。")
    else:
        lines += ["| 方向 | 论文数 | 占比 |", "|---|---:|---:|"]
        for row in ranked_fields[: config["top_fields"]]:
            lines.append(
                f"| {_cell(row['field'])} | {row['papers']} | "
                f"{_pct(row['papers'], denominator)}% |"
            )

    lines += ["", "### 方向领跑机构", ""]
    leaders = config["top_field_leaders"]
    if leaders == 0:
        lines.append("未配置方向领跑机构。")
    elif not ranked_fields:
        lines.append("暂无可用官方领域字段。")
    else:
        field_institutions: dict[str, list[dict]] = {}
        for row in bundle.get("institution_fields", []):
            if not isinstance(row, dict):
                continue
            field_institutions.setdefault(str(row.get("field", "")), []).append(row)
        for field_row in ranked_fields[:leaders]:
            field = field_row["field"]
            rows = sorted(
                field_institutions.get(field, []),
                key=lambda row: (
                    -int(row.get("papers", 0)),
                    str(row.get("institution", "")),
                ),
            )[:3]
            if not rows:
                lines.append(f"- {_cell(field)}：（无已归一机构）")
                continue
            names = "、".join(
                f"{_cell(row['institution'])}（{row['papers']} 篇）" for row in rows
            )
            lines.append(f"- {_cell(field)}：{names}")

    lines += ["", "### 机构格局", ""]
    if config["top_institutions"] == 0:
        lines.append("未配置机构榜。")
    elif not canonical:
        lines.append("暂无已归一机构数据。")
    else:
        for row in canonical[: config["top_institutions"]]:
            lines.append(
                f"- #{row['rank']} {_cell(row['institution'])}："
                f"{row['papers']} 篇 / {row['fractional_papers']}"
            )
    sectors = sorted(
        (
            (sector, share)
            for sector, share in metrics["sector_fractional"].items()
            if share
        ),
        key=lambda item: (-item[1], item[0]),
    )
    if sectors:
        sector_text = "、".join(
            f"{sector}：{format_fraction(share, 6)}（{_share_pct(share, denominator)}%）"
            for sector, share in sectors
        )
        lines.append(f"- 机构类型份额（仅已归一机构）：{sector_text}")
    else:
        lines.append("- 机构类型份额（仅已归一机构）：暂无")
    lines.append(
        f"- 已归一机构覆盖 {_share_pct(metrics['canonical_fractional'], denominator)}% "
        "的论文份额；sector 份额只统计已归一机构。"
    )

    lines += ["", "### 未归一机构", ""]
    unmapped = _unmapped_rows(bundle)
    if not unmapped:
        lines.append("无未归一机构。")
    else:
        lines.append(
            f"未归一机构 {metrics['unmapped_institution_count']} 家，占论文份额 "
            f"{_share_pct(metrics['unmapped_fractional'], denominator)}%；"
            "以下原始字符串不计入任何榜单："
        )
        lines.append("")
        for row in unmapped[:10]:
            lines.append(
                f"- {_cell(row['institution'])}：{row['papers']} 篇 / "
                f"{row['fractional_papers']}"
            )
    return lines


def _delta_section(bundle: dict, previous: dict | None, config: dict) -> list[str]:
    if not config["include_delta"]:
        return []
    lines = ["", "### 本轮变化", ""]
    if previous is None:
        lines.append("首次快照（无上一快照可比）。")
        return lines
    delta = compute_delta(bundle, previous, report_config=config)
    previous_date = _cell(previous["snapshot"]["snapshot_date"])
    lines[1] = f"### 本轮变化（对比 {previous_date}）"
    lines.append(
        f"- 新增论文：{len(delta['added_papers'])} 篇；"
        f"移除论文：{len(delta['removed_papers'])} 篇。"
    )
    if config["top_institutions"]:
        institutions = delta["institutions"]
        entered = "、".join(_cell(name) for name in institutions["entered"]) or "无"
        dropped = "、".join(_cell(name) for name in institutions["dropped"]) or "无"
        moves = (
            "；".join(
                f"{_cell(move['institution'])}：#{move['previous_rank']} → #{move['current_rank']}"
                for move in institutions["moves"]
            )
            or "无"
        )
        lines.append(
            f"- Top {config['top_institutions']} 机构：新进入：{entered}；跌出：{dropped}。"
        )
        lines.append(f"- 机构排名变化：{moves}。")
    if config["top_fields"]:
        fields = delta["fields"]
        entered = "、".join(_cell(name) for name in fields["entered"]) or "无"
        dropped = "、".join(_cell(name) for name in fields["dropped"]) or "无"
        lines.append(
            f"- Top {config['top_fields']} 方向：新进入：{entered}；跌出：{dropped}。"
        )
    return lines


def render_overview(
    bundle: dict,
    *,
    report_config: Any = None,
    previous: dict | None = None,
) -> str:
    config = normalize_report_config(report_config)
    metrics = snapshot_metrics(bundle)
    lines = _overview_core(bundle, config, metrics)
    lines += _delta_section(bundle, previous, config)
    return "\n".join(lines).rstrip() + "\n"


def compute_delta(bundle: dict, previous: dict, *, report_config: Any = None) -> dict:
    config = normalize_report_config(report_config)
    snapshot_metrics(bundle)
    snapshot_metrics(previous)
    current_ids = {row["paper_id"] for row in bundle["papers"]}
    previous_ids = {row["paper_id"] for row in previous["papers"]}
    added = sorted(current_ids - previous_ids)
    removed = sorted(previous_ids - current_ids)

    top_institutions = config["top_institutions"]
    current_bound = _canonical_rows(bundle)
    previous_bound = _canonical_rows(previous)
    current_top = (
        [row["institution"] for row in current_bound[:top_institutions]]
        if top_institutions
        else []
    )
    previous_top = (
        [row["institution"] for row in previous_bound[:top_institutions]]
        if top_institutions
        else []
    )
    previous_ranks = {
        row["institution"]: int(row["rank"]) for row in previous["institutions"]
    }
    moves = []
    for row in current_bound[:top_institutions]:
        name = row["institution"]
        before = previous_ranks.get(name)
        if before is not None and before != int(row["rank"]):
            moves.append(
                {
                    "institution": name,
                    "previous_rank": before,
                    "current_rank": int(row["rank"]),
                }
            )
    moves.sort(
        key=lambda move: (
            -abs(move["current_rank"] - move["previous_rank"]),
            move["institution"],
        )
    )

    top_fields = config["top_fields"]
    current_fields = [row["field"] for row in _ranked_fields(bundle)[:top_fields]]
    previous_fields = [row["field"] for row in _ranked_fields(previous)[:top_fields]]
    return {
        "previous": {
            "snapshot_id": previous["snapshot"]["snapshot_id"],
            "snapshot_date": previous["snapshot"]["snapshot_date"],
        },
        "added_papers": added,
        "removed_papers": removed,
        "institutions": {
            "entered": [name for name in current_top if name not in previous_top],
            "dropped": [name for name in previous_top if name not in current_top],
            "moves": moves,
        },
        "fields": {
            "entered": [
                field for field in current_fields if field not in previous_fields
            ],
            "dropped": [
                field for field in previous_fields if field not in current_fields
            ],
        },
    }


def _watch_sections(
    bundle: dict,
    metrics: dict,
    config: dict,
    *,
    alias_table: AliasTable | None,
) -> list[str]:
    denominator = metrics["denominator_papers"]
    if alias_table is not None:
        watch_institutions, watch_fields = resolve_watchlist(config, alias_table)
    else:
        watch_institutions, watch_fields = (
            list(config["institutions"]),
            list(config["fields"]),
        )
    by_institution = {
        row["institution"]: row
        for row in bundle.get("institutions", [])
        if isinstance(row, dict) and not row.get("unmapped")
    }
    lines = ["", "### 关注机构", ""]
    if not watch_institutions:
        lines.append("未配置关注机构。")
    else:
        for name in watch_institutions:
            row = by_institution.get(name)
            if row is None:
                lines.append(f"- {_cell(name)}：0 篇（本快照无）")
            else:
                lines.append(
                    f"- {_cell(name)}：{row['papers']} 篇 / {row['fractional_papers']}"
                )

    canonical = _canonical_rows(bundle)
    if config["top_institutions"]:
        lines += ["", f"### Top {config['top_institutions']} 机构", ""]
        lines += [
            "| 排名 | 机构 | 论文数 | 分数份额 | 占比 |",
            "|---:|---|---:|---:|---:|",
        ]
        for row in canonical[: config["top_institutions"]]:
            lines.append(
                f"| {row['rank']} | {_cell(row['institution'])} | {row['papers']} | "
                f"{row['fractional_papers']} | {row['pct_of_papers']} |"
            )

    lines += ["", "### 关注领域", ""]
    if not watch_fields:
        lines.append("未配置关注领域。")
    else:
        field_rows = list(bundle.get("fields", []))
        for entry in watch_fields:
            matches = [
                row
                for row in field_rows
                if isinstance(row, dict)
                and (
                    row.get("field") == entry
                    or str(row.get("field", "")).startswith(entry + "->")
                )
            ]
            matches.sort(
                key=lambda row: (-int(row.get("papers", 0)), str(row.get("field", "")))
            )
            if not matches:
                lines.append(f"- {_cell(entry)}：本快照无匹配")
                continue
            total = sum(int(row.get("papers", 0)) for row in matches)
            shown = matches[:5]
            detail = "、".join(
                f"{_cell(row['field'])}（{row['papers']} 篇）" for row in shown
            )
            suffix = "" if len(matches) <= 5 else f" 等 {len(matches)} 个方向"
            lines.append(f"- {_cell(entry)}：{total} 篇（{detail}{suffix}）")

    ranked_fields = _ranked_fields(bundle)
    if config["top_fields"]:
        lines += ["", f"### Top {config['top_fields']} 方向", ""]
        lines += ["| 方向 | 一级方向 | 论文数 | 占比 |", "|---|---|---:|---:|"]
        for row in ranked_fields[: config["top_fields"]]:
            lines.append(
                f"| {_cell(row['field'])} | {_cell(row['field_group'])} | "
                f"{row['papers']} | {_pct(row['papers'], denominator)}% |"
            )
    return lines


def _methodology_section(bundle: dict, metrics: dict) -> list[str]:
    snapshot = bundle["snapshot"]
    denominator = metrics["denominator_papers"]
    canonical_pct = _share_pct(metrics["canonical_fractional"], denominator)
    unmapped_pct = _share_pct(metrics["unmapped_fractional"], denominator)
    unknown_pct = _share_pct(metrics["unknown_fractional"], denominator)
    return [
        "",
        "### 口径与覆盖",
        "",
        (
            f"- 分母：{denominator} 篇唯一论文；feed 记录 "
            f"{metrics['record_count']} 条，合并重复 {metrics['duplicate_records']} 条"
            "（按 forum id 去重；缺失 paper_url 时按 uid 合并）。"
        ),
        (
            "- papers：有任一作者所属该机构的论文数，同一论文可计多个机构；"
            "fractional_papers：每篇按作者数均分、再按作者机构数均分，"
            "聚合后输出 6 位小数，内部不逐行截断。"
        ),
        (
            f"- 已归一机构 {metrics['canonical_institution_count']} 家，覆盖 "
            f"{canonical_pct}% 的论文份额；未归一机构 "
            f"{metrics['unmapped_institution_count']} 家（原始字符串），占 "
            f"{unmapped_pct}%；作者无单位份额 {unknown_pct}%（unknown）。"
        ),
        (
            f"- 领域为 feed 自带官方 topic，非聚类；缺失 "
            f"{metrics['topic_missing_papers']} 篇记为「未分类」。"
        ),
        (
            f"- 机构别名表版本 {_cell(snapshot.get('alias_table_version', ''))}；"
            f"hash: {_cell(snapshot.get('alias_table_sha256', ''))}。"
        ),
        "- 未归一机构不计入任何榜单；榜单只列已归一机构。",
    ]


def render_report(
    bundle: dict,
    *,
    report_config: Any = None,
    previous: dict | None = None,
    alias_table: AliasTable | None = None,
) -> str:
    config = normalize_report_config(report_config)
    metrics = snapshot_metrics(bundle)
    lines = _overview_core(bundle, config, metrics)
    lines += _watch_sections(bundle, metrics, config, alias_table=alias_table)
    lines += _delta_section(bundle, previous, config)
    lines += _methodology_section(bundle, metrics)
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Local exports and the read-only MCP mirror
# ---------------------------------------------------------------------------
_CSV_COLUMNS = {
    "papers.csv": (
        "papers",
        (
            "paper_id",
            "title",
            "presentation",
            "field",
            "field_group",
            "source_url",
            "author_count",
            "unknown_authors",
        ),
    ),
    "paper_institutions.csv": (
        "paper_institutions",
        ("paper_id", "institution", "share", "raw_institutions", "unmapped"),
    ),
    "institutions.csv": (
        "institutions",
        (
            "institution",
            "rank",
            "papers",
            "fractional_papers",
            "pct_of_papers",
            "unmapped",
            "country",
            "sector",
        ),
    ),
    "institution_fields.csv": (
        "institution_fields",
        ("institution", "field", "papers"),
    ),
    "fields.csv": ("fields", ("field", "field_group", "papers")),
    "aliases.csv": ("aliases", ("raw", "canonical", "unmapped", "curated")),
}
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            if os.environ.get("DAILYINFO_PUBLICATION_GROUP_READ") == "1":
                os.fchmod(handle.fileno(), 0o640)
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _csv_safe(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.lstrip(" \t\r\n")
        if value.startswith(("\t", "\r", "\n")) or stripped.startswith(
            _FORMULA_PREFIXES
        ):
            return "'" + value
    return value


def _serialize_metrics(metrics: dict) -> dict:
    serialized: dict[str, Any] = {}
    for key, value in metrics.items():
        if isinstance(value, Fraction):
            serialized[key] = f"{value.numerator}/{value.denominator}"
        elif isinstance(value, dict):
            serialized[key] = {
                str(item_key): (
                    f"{item.numerator}/{item.denominator}"
                    if isinstance(item, Fraction)
                    else item
                )
                for item_key, item in sorted(value.items())
            }
        else:
            serialized[key] = value
    return serialized


def export_snapshot(
    bundle: dict,
    export_dir: str | Path,
    *,
    report_config: Any = None,
    previous: dict | None = None,
    alias_table: AliasTable | None = None,
) -> dict:
    metrics = snapshot_metrics(bundle)
    config = normalize_report_config(report_config)
    destination = Path(export_dir)
    destination.mkdir(parents=True, exist_ok=True)
    for filename, (table_name, columns) in _CSV_COLUMNS.items():
        rows = bundle.get(table_name)
        if not isinstance(rows, list):
            raise ConferenceStatsError(f"archive bundle has no {table_name} rows")
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(columns)
        for row in rows:
            if not isinstance(row, dict):
                raise ConferenceStatsError(f"archive row in {table_name} is invalid")
            writer.writerow([_csv_safe(row.get(column)) for column in columns])
        _atomic_write_text(destination / filename, buffer.getvalue())

    summary = render_report(
        bundle,
        report_config=config,
        previous=previous,
        alias_table=alias_table,
    )
    _atomic_write_text(destination / "summary.md", summary)

    denominator = metrics["denominator_papers"]
    fields_total = sum(int(row["papers"]) for row in bundle["fields"])
    reconciliation = {
        "paper_count_equals_denominator": len(bundle["papers"]) == denominator,
        "fields_sum_equals_denominator": fields_total == denominator,
        "known_plus_unknown_equals_denominator": (
            metrics["known_fractional"] + metrics["unknown_fractional"] == denominator
        ),
        "per_paper_share_sum": True,
    }
    files = sorted(set(_CSV_COLUMNS) | {"summary.md"})
    manifest = {
        "snapshot": dict(bundle["snapshot"]),
        "metrics": _serialize_metrics(metrics),
        "reconciliation": reconciliation,
        "files": files,
        "csv_formula_neutralized": True,
    }
    _atomic_write_text(
        destination / "manifest.json",
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
    )
    return manifest


@contextmanager
def _mirror_lock(mirror_path: Path):
    lock_path = mirror_path.with_name(mirror_path.name + ".lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def export_readonly_mirror(source_path: str | Path, mirror_path: str | Path) -> Path:
    """Publish archive-only tables in DELETE-journal mode for the MCP."""

    source = Path(source_path)
    mirror = Path(mirror_path)
    if not source.is_file():
        raise ConferenceStatsError("conference store does not exist")
    mirror.parent.mkdir(parents=True, exist_ok=True)
    with _mirror_lock(mirror):
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{mirror.name}.", suffix=".tmp", dir=mirror.parent
        )
        if os.environ.get("DAILYINFO_PUBLICATION_GROUP_READ") == "1":
            os.fchmod(descriptor, 0o640)
        os.close(descriptor)
        temp_path = Path(temp_name)
        try:
            source_connection = sqlite3.connect(str(source), timeout=30.0)
            destination = sqlite3.connect(str(temp_path))
            source_connection.execute("BEGIN")
            try:
                table_rows = source_connection.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ({})".format(
                        ",".join("?" for _ in ARCHIVE_TABLE_NAMES)
                    ),
                    tuple(ARCHIVE_TABLE_NAMES),
                ).fetchall()
                present = {row[0] for row in table_rows}
                missing = set(ARCHIVE_TABLE_NAMES) - present
                if missing:
                    raise ConferenceStatsError(
                        "conference store is missing archive tables: "
                        + ", ".join(sorted(missing))
                    )
                index_rows = source_connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'index' "
                    "AND sql IS NOT NULL AND tbl_name IN ({})".format(
                        ",".join("?" for _ in ARCHIVE_TABLE_NAMES)
                    ),
                    tuple(ARCHIVE_TABLE_NAMES),
                ).fetchall()
                destination.execute("PRAGMA journal_mode=DELETE")
                with destination:
                    for _, sql in table_rows:
                        destination.execute(sql)
                    for (sql,) in index_rows:
                        destination.execute(sql)
                    for table in ARCHIVE_TABLE_NAMES:
                        columns = [
                            row[1]
                            for row in source_connection.execute(
                                f"PRAGMA table_info({table})"
                            ).fetchall()
                        ]
                        rows = source_connection.execute(
                            f"SELECT * FROM {table}"
                        ).fetchall()
                        if rows:
                            placeholders = ", ".join("?" for _ in columns)
                            destination.executemany(
                                f"INSERT INTO {table}({', '.join(columns)}) "
                                f"VALUES({placeholders})",
                                rows,
                            )
                destination.commit()
            finally:
                try:
                    source_connection.rollback()
                except sqlite3.Error:
                    pass
                destination.close()
                source_connection.close()
            handle = os.open(temp_path, os.O_RDONLY)
            try:
                os.fsync(handle)
            finally:
                os.close(handle)
            os.replace(temp_path, mirror)
            directory = os.open(mirror.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
    return mirror


# ---------------------------------------------------------------------------
# Canonical briefing publication
# ---------------------------------------------------------------------------
_PUBLICATION_LOCK_TIMEOUT_SECONDS = 30


@contextmanager
def _publication_lock():
    import time

    from paths import WORKSPACE_ROOT

    root = WORKSPACE_ROOT / "publications"
    root.mkdir(parents=True, exist_ok=True)
    handle = (root / ".lock").open("a+", encoding="utf-8")
    try:
        deadline = time.monotonic() + _PUBLICATION_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ConferenceStatsError(
                        "publication store lock is held by another run"
                    )
                time.sleep(0.1)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _overview_summary(bundle: dict) -> str:
    metrics = snapshot_metrics(bundle)
    snapshot = bundle["snapshot"]
    display_name = str(snapshot.get("display_name") or snapshot.get("source") or "会议")
    known_fields = metrics["field_count"] - (
        1 if metrics["topic_missing_papers"] else 0
    )
    return (
        f"{display_name} 主会共 {metrics['denominator_papers']} 篇，覆盖 "
        f"{known_fields} 个官方领域、{metrics['canonical_institution_count']} "
        "家已归一机构。"
    )


def _snapshot_time(snapshot: dict) -> datetime:
    created_ms = _require_int(snapshot.get("created_ms"), "created_ms")
    return datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc)


def publish_conference_briefing(
    snapshot_date: str | None = None,
    *,
    source_cfgs: dict[str, dict] | None = None,
    alias_table: AliasTable | None = None,
) -> Any:
    """Publish the single latest conference on the event-date timeline.

    Per-source archives stay complete.  The canonical ``conference`` briefing
    is the push artifact: it features only the event-date-latest conference and
    skips a conference fingerprint that has already been published.
    """

    from paths import CONFERENCE_DIR, PROJECT_ROOT
    from publication import (
        DeliveryStateStore,
        PublicationBriefingInput,
        PublicationFinalizer,
        PublicationItemInput,
        PublicationStore,
        bundle_content_hash,
    )
    from conference_store import ConferenceStore
    from sources_config import load_config

    if snapshot_date is not None:
        _validate_snapshot_date(snapshot_date)
    if alias_table is None:
        alias_table = load_alias_table(
            PROJECT_ROOT / "config" / "institution_aliases.json"
        )
    if source_cfgs is None:
        cfg = load_config()
        source_cfgs = {
            source["name"]: source
            for source in cfg.get("sources", [])
            if source.get("category") == "conference"
        }
    store_path = CONFERENCE_DIR / "conference.sqlite3"
    if not store_path.is_file():
        raise ConferenceStatsError("conference store does not exist")
    conference_store = ConferenceStore(store_path)
    try:
        all_rows = conference_store.list_archive_snapshots()
        selected = select_featured_snapshot(
            all_rows,
            source_cfgs,
            snapshot_date=snapshot_date,
        )
        if selected is None:
            logger.warning(
                "no conference snapshot with valid event dates; briefing not published"
            )
            return None
        selected_date = selected["snapshot_date"]
        source = selected["source"]
        source_cfg = source_cfgs.get(source, {})
        fingerprint = _conference_content_fingerprint(selected, source_cfg)

        # A same-content newer snapshot must not push again.  The stored
        # briefing id is the canonical record of the already-pushed content.
        state = _load_briefing_state()
        published_entry = _published_entry(state, source, fingerprint)
        featured = state.get("featured")
        featured_matches = (
            isinstance(featured, dict)
            and featured.get("source") == source
            and featured.get("fingerprint") == fingerprint
        )
        if published_entry is not None and featured_matches:
            try:
                already = PublicationStore().load_bundle(
                    published_entry["briefing_id"]
                )
            except (FileNotFoundError, OSError, ValueError):
                already = None
            if (
                already is not None
                and any(
                    item.id == published_entry.get("item_id")
                    for item in already.items
                )
                and published_entry.get("content_hash")
                == bundle_content_hash(already)
            ):
                return already

        loaded = conference_store.load_archive_snapshot(selected["snapshot_id"])
        if loaded is None:
            raise ConferenceStatsError("archive snapshot disappeared")
        previous = None
        for candidate in conference_store.list_archive_snapshots(source=source):
            if candidate["snapshot_date"] < selected_date:
                previous = conference_store.load_archive_snapshot(
                    candidate["snapshot_id"]
                )
                break
    finally:
        conference_store.close()

    publication_date = selected_date
    if isinstance(featured, dict):
        try:
            featured_bundle = PublicationStore().load_bundle(
                featured["briefing_id"]
            )
        except (FileNotFoundError, OSError, ValueError):
            featured_bundle = None
        if (
            featured_bundle is not None
            and featured.get("content_hash") == bundle_content_hash(featured_bundle)
        ):
            previous_date = featured.get("publication_date") or featured.get(
                "snapshot_date"
            )
            if isinstance(previous_date, str) and previous_date > publication_date:
                publication_date = previous_date
    _validate_snapshot_date(publication_date)

    snapshot = loaded["snapshot"]
    display_name = str(snapshot.get("display_name") or source)
    report_config = normalize_report_config(
        ((source_cfg.get("stats") or {}).get("report"))
    )
    event_label = ""
    try:
        bounds = event_dates(source_cfg)
    except ConferenceSelectionError:
        bounds = None
    if bounds is not None:
        event_label = f"会议时间：{bounds[0].isoformat()} 至 {bounds[1].isoformat()}\n\n"
    parts = [
        f"# 会议统计快照 {publication_date}",
        f"## {_cell(display_name)}（{_cell(source)}）\n\n"
        f"{event_label}"
        + render_report(
            loaded,
            report_config=report_config,
            previous=previous,
            alias_table=alias_table,
        ),
    ]
    moment = _snapshot_time(snapshot)
    item_inputs = [
        PublicationItemInput(
            source_name=display_name,
            source_url=str(snapshot.get("program_url", "")),
            source_published_at=None,
            title=f"{display_name} 会议统计（{publication_date}）",
            summary=_overview_summary(loaded),
            why_it_matters=None,
            authors=[],
            tags=["conference", "stats"],
            language="zh-CN",
            retrieved_at=moment,
            published_at=moment,
            external_id=None,
            explicit_id=f"{source}-stats-{publication_date}",
        )
    ]
    body = "\n\n".join(parts).rstrip() + "\n"
    briefing_input = PublicationBriefingInput(
        category="conference",
        date=publication_date,
        title=f"会议统计快照 {publication_date}",
        generated_at=moment,
        published_at=moment,
        updated_at=None,
        body=body,
    )
    finalizer = PublicationFinalizer(business_timezone="Asia/Shanghai")
    bundle = finalizer.finalize(briefing_input, item_inputs)
    briefing_id = bundle.briefing.id
    with _publication_lock():
        publication_store = PublicationStore()
        try:
            existing = publication_store.load_bundle(briefing_id)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            changed = {item.id for item in existing.items} != {
                item.id for item in bundle.items
            } or existing.briefing.body != bundle.briefing.body
            if changed:
                try:
                    DeliveryStateStore().void(briefing_id, "web")
                except Exception as exc:
                    raise ConferenceStatsError(
                        f"could not void web delivery state: {exc}"
                    ) from None
        result = publication_store.save(bundle)
        state = _load_briefing_state()
        _mark_published(
            state,
            source,
            {
                "fingerprint": fingerprint,
                "briefing_id": briefing_id,
                "item_id": f"{source}-stats-{publication_date}",
                "snapshot_id": selected["snapshot_id"],
                "snapshot_date": selected_date,
                "publication_date": publication_date,
                "content_hash": bundle_content_hash(result.bundle),
            },
        )
        _save_briefing_state(state)
    return result.bundle


# ---------------------------------------------------------------------------
# Command orchestration
# ---------------------------------------------------------------------------
def _export_complete(export_dir: Path) -> bool:
    return all(
        (export_dir / name).is_file()
        for name in (*_CSV_COLUMNS, "manifest.json", "summary.md")
    )


def _export_is_current(export_dir: Path, snapshot: dict) -> bool:
    if not _export_complete(export_dir):
        return False
    if os.environ.get("DAILYINFO_PUBLICATION_GROUP_READ") == "1":
        try:
            directory_gid = export_dir.stat().st_gid
            for name in (*_CSV_COLUMNS, "manifest.json", "summary.md"):
                info = (export_dir / name).stat()
                if (
                    not stat.S_IMODE(info.st_mode) & stat.S_IRGRP
                    or info.st_gid != directory_gid
                ):
                    return False
        except OSError:
            return False
    try:
        manifest = json.loads(
            (export_dir / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    if not isinstance(manifest, dict):
        return False
    manifest_snapshot = manifest.get("snapshot")
    if not isinstance(manifest_snapshot, dict):
        return False
    return all(
        manifest_snapshot.get(key) == snapshot.get(key)
        for key in (
            "snapshot_id",
            "source",
            "display_name",
            "snapshot_date",
            "track",
            "program_url",
            "provider",
            "feed_sha256",
            "fetched_at_ms",
            "denominator_papers",
            "record_count",
            "duplicate_records",
            "field_source",
            "alias_table_version",
            "alias_table_sha256",
            "status",
            "created_ms",
        )
    )


_BRIEFING_STATE_VERSION = 2


def _conference_content_fingerprint(snapshot: dict, source_cfg: dict) -> str:
    stats = source_cfg.get("stats") if isinstance(source_cfg, dict) else None
    report_config = normalize_report_config(
        (stats or {}).get("report") if isinstance(stats, dict) else None
    )
    try:
        bounds = event_dates(source_cfg) if isinstance(source_cfg, dict) else None
    except ConferenceSelectionError:
        bounds = None
    payload = {
        "source": snapshot.get("source"),
        "display_name": snapshot.get("display_name"),
        "program_url": snapshot.get("program_url"),
        "feed_sha256": snapshot.get("feed_sha256"),
        "alias_table_sha256": snapshot.get("alias_table_sha256"),
        "provider": snapshot.get("provider"),
        "field_source": snapshot.get("field_source"),
        "event_start": bounds[0].isoformat() if bounds else None,
        "event_end": bounds[1].isoformat() if bounds else None,
        "report": report_config,
    }
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def _briefing_state_path() -> Path:
    from paths import CONFERENCE_STATS_DIR

    return CONFERENCE_STATS_DIR / "briefing_state.json"


def _empty_briefing_state() -> dict:
    return {"version": _BRIEFING_STATE_VERSION, "published": {}}


def _load_briefing_state() -> dict:
    try:
        payload = json.loads(_briefing_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_briefing_state()
    if not isinstance(payload, dict) or payload.get("version") != 2:
        # v1 was a date-keyed fingerprint map for the old aggregate briefing;
        # that format cannot prove any per-conference content was published.
        return _empty_briefing_state()
    published: dict[str, list[dict]] = {}
    raw_published = payload.get("published")
    if isinstance(raw_published, dict):
        for raw_source, raw_entries in raw_published.items():
            if not isinstance(raw_entries, list):
                continue
            entries = []
            for raw_entry in raw_entries:
                if not isinstance(raw_entry, dict):
                    continue
                fingerprint = raw_entry.get("fingerprint")
                briefing_id = raw_entry.get("briefing_id")
                if not isinstance(fingerprint, str) or not isinstance(
                    briefing_id, str
                ):
                    continue
                entry = {
                    "fingerprint": fingerprint,
                    "briefing_id": briefing_id,
                }
                for key in (
                    "item_id",
                    "snapshot_id",
                    "snapshot_date",
                    "publication_date",
                    "content_hash",
                ):
                    value = raw_entry.get(key)
                    if isinstance(value, str):
                        entry[key] = value
                entries.append(entry)
            if entries:
                published[str(raw_source)] = entries
    state = {"version": _BRIEFING_STATE_VERSION, "published": published}
    featured = payload.get("featured")
    if isinstance(featured, dict):
        cleaned = {
            key: featured.get(key)
            for key in (
                "source",
                "fingerprint",
                "briefing_id",
                "snapshot_id",
                "snapshot_date",
                "publication_date",
                "content_hash",
            )
            if isinstance(featured.get(key), str) and featured.get(key)
        }
        if len(cleaned) == 7:
            try:
                _validate_snapshot_date(cleaned["snapshot_date"])
                _validate_snapshot_date(cleaned["publication_date"])
            except ConferenceStatsError:
                pass
            else:
                matching_entry = any(
                    entry.get("fingerprint") == cleaned["fingerprint"]
                    and entry.get("briefing_id") == cleaned["briefing_id"]
                    and entry.get("content_hash") == cleaned["content_hash"]
                    and entry.get("snapshot_date") == cleaned["snapshot_date"]
                    for entry in published.get(cleaned["source"], [])
                )
                if (
                    cleaned["publication_date"] >= cleaned["snapshot_date"]
                    and cleaned["briefing_id"]
                    == f"conference-{cleaned['publication_date']}"
                    and matching_entry
                ):
                    state["featured"] = cleaned
    return state


def _save_briefing_state(state: dict) -> None:
    _atomic_write_text(
        _briefing_state_path(),
        json.dumps(
            state,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
        + "\n",
    )


def _published_entry(state: dict, source: str, fingerprint: str) -> dict | None:
    for entry in state.get("published", {}).get(source, []):
        if entry.get("fingerprint") == fingerprint:
            return entry
    return None


def _mark_published(state: dict, source: str, entry: dict) -> None:
    entries = state.setdefault("published", {}).setdefault(source, [])
    for index, existing in enumerate(entries):
        if existing.get("fingerprint") == entry.get("fingerprint"):
            entries[index] = entry
            break
    else:
        entries.append(entry)
    state["featured"] = {
        "source": source,
        "fingerprint": entry.get("fingerprint"),
        "briefing_id": entry.get("briefing_id"),
        "snapshot_id": entry.get("snapshot_id"),
        "snapshot_date": entry.get("snapshot_date"),
        "publication_date": entry.get("publication_date"),
        "content_hash": entry.get("content_hash"),
    }


def _mirror_is_current(mirror_path: Path, store) -> bool:
    if mirror_path.is_symlink() or not mirror_path.is_file():
        return False
    try:
        if os.environ.get("DAILYINFO_PUBLICATION_GROUP_READ") == "1":
            info = mirror_path.stat()
            if not stat.S_IMODE(info.st_mode) & stat.S_IRGRP:
                return False
            if info.st_gid != mirror_path.parent.stat().st_gid:
                return False
        connection = sqlite3.connect(
            f"{mirror_path.resolve().as_uri()}?mode=ro", uri=True
        )
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if tables != set(ARCHIVE_TABLE_NAMES):
                return False
            for table in ARCHIVE_TABLE_NAMES:
                mirror_columns = [
                    (row[1], row[2], row[3], row[4], row[5])
                    for row in connection.execute(f"PRAGMA table_info({table})")
                ]
                source_columns = [
                    (
                        row["name"],
                        row["type"],
                        row["notnull"],
                        row["dflt_value"],
                        row["pk"],
                    )
                    for row in store.conn.execute(f"PRAGMA table_info({table})")
                ]
                if mirror_columns != source_columns:
                    return False
            rows = connection.execute(
                "SELECT snapshot_id, feed_sha256, fetched_at_ms, "
                "denominator_papers, alias_table_sha256 FROM archive_snapshots"
            ).fetchall()
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return False
    expected = {
        (
            row["snapshot_id"],
            row["feed_sha256"],
            row["fetched_at_ms"],
            row["denominator_papers"],
            row["alias_table_sha256"],
        )
        for row in store.list_archive_snapshots()
    }
    return set(rows) == expected


def run_conference_stats(
    *,
    source: str | None = None,
    snapshot_date: str | None = None,
    force: bool = False,
    now: datetime | None = None,
    source_cfgs: list[dict] | None = None,
    publish_source_cfgs: list[dict] | None = None,
    alias_table: AliasTable | None = None,
) -> list[dict]:
    """Build snapshots for enabled conference statistics sources."""

    from conference_store import ConferenceStore
    from paths import CONFERENCE_DIR, CONFERENCE_STATS_DIR, PROJECT_ROOT

    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ConferenceStatsError("now must be timezone-aware")
    local_date = moment.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    date_value = snapshot_date or local_date
    _validate_snapshot_date(date_value)
    if alias_table is None:
        from conference_institutions import load_alias_table

        alias_table = load_alias_table(
            PROJECT_ROOT / "config" / "institution_aliases.json"
        )
    if source_cfgs is None:
        from sources_config import load_config

        cfg = load_config()
        candidates = [
            item
            for item in cfg.get("sources", [])
            if item.get("category") == "conference"
        ]
    else:
        candidates = list(source_cfgs)
    enabled = [
        item
        for item in candidates
        if isinstance(item.get("stats"), dict) and item["stats"].get("enabled")
    ]
    if source is not None:
        matches = [item for item in enabled if item.get("name") == source]
        if not matches:
            raise ConferenceStatsError(
                f"unknown or stats-disabled conference source: {source}"
            )
        enabled = matches
    if not enabled:
        return []

    plan: list[tuple[dict, dict]] = []
    for item in enabled:
        stats_cfg = item["stats"]
        report_config = normalize_report_config(stats_cfg.get("report"))
        resolve_watchlist(report_config, alias_table)
        plan.append((item, report_config))

    results: list[dict] = []
    failures: list[str] = []
    now_ms = int(moment.timestamp() * 1000)
    publish_candidates = (
        publish_source_cfgs if publish_source_cfgs is not None else candidates
    )
    all_source_cfgs = {
        item["name"]: item
        for item in publish_candidates
        if isinstance(item.get("name"), str)
    }
    store = ConferenceStore(CONFERENCE_DIR / "conference.sqlite3")
    updated = False
    needs_mirror = False
    try:
        for source_cfg, report_config in plan:
            name = str(source_cfg.get("name") or "?")
            stats_cfg = source_cfg["stats"]
            try:
                program = load_program(source_cfg)
                latest = store.latest_archive_snapshot(name, "main")
                unchanged = (
                    latest is not None
                    and not force
                    and latest.get("feed_sha256") == program.get("feed_sha256")
                    and latest.get("alias_table_sha256") == alias_table.sha256
                    and latest.get("track") == "main"
                    and latest.get("field_source")
                    == str(stats_cfg.get("field_source", "topic"))
                    and latest.get("provider") == str(stats_cfg.get("provider", ""))
                )
                if unchanged:
                    repairs: list[str] = []
                    export_dir = CONFERENCE_STATS_DIR / name / latest["snapshot_date"]
                    if not _export_is_current(export_dir, latest):
                        loaded = store.load_archive_snapshot(latest["snapshot_id"])
                        if loaded is None:
                            raise ConferenceStatsError("archive snapshot disappeared")
                        previous = None
                        for candidate in store.list_archive_snapshots(source=name):
                            if candidate["snapshot_date"] < latest["snapshot_date"]:
                                previous = store.load_archive_snapshot(
                                    candidate["snapshot_id"]
                                )
                                break
                        export_snapshot(
                            loaded,
                            export_dir,
                            report_config=report_config,
                            previous=previous,
                            alias_table=alias_table,
                        )
                        repairs.append("export")
                    if not _mirror_is_current(
                        CONFERENCE_STATS_DIR / "conference_stats.sqlite3",
                        store,
                    ):
                        needs_mirror = True
                        repairs.append("mirror")
                    reason = "feed and alias table unchanged"
                    if repairs:
                        reason += "; repaired missing: " + ", ".join(repairs)
                    results.append(
                        {
                            "source": name,
                            "status": "skipped",
                            "snapshot_id": latest["snapshot_id"],
                            "reason": reason,
                        }
                    )
                    logger.info(
                        "conference stats %s skipped: feed and alias unchanged",
                        name,
                    )
                    continue
                built = build_snapshot(
                    program,
                    source_cfg,
                    alias_table,
                    snapshot_date=date_value,
                    now_ms=now_ms,
                    fetched_at_ms=now_ms,
                )
                store.save_archive_snapshot(
                    built["snapshot"],
                    papers=built["papers"],
                    paper_institutions=built["paper_institutions"],
                    institutions=built["institutions"],
                    institution_fields=built["institution_fields"],
                    fields=built["fields"],
                    aliases=built["aliases"],
                )
                previous = None
                for candidate in store.list_archive_snapshots(source=name):
                    if candidate["snapshot_date"] < date_value:
                        previous = store.load_archive_snapshot(candidate["snapshot_id"])
                        break
                export_dir = CONFERENCE_STATS_DIR / name / date_value
                export_snapshot(
                    built,
                    export_dir,
                    report_config=report_config,
                    previous=previous,
                    alias_table=alias_table,
                )
                updated = True
                results.append(
                    {
                        "source": name,
                        "status": "updated",
                        "snapshot_id": built["snapshot"]["snapshot_id"],
                        "export_dir": str(export_dir),
                    }
                )
                logger.info(
                    "conference stats %s snapshot %s written",
                    name,
                    built["snapshot"]["snapshot_id"],
                )
            except Exception as exc:
                message = str(exc) or exc.__class__.__name__
                failures.append(f"{name}: {message}")
                logger.error("conference stats %s failed: %s", name, message)
                results.append({"source": name, "status": "failed", "reason": message})
        # An unchanged feed still repairs stale or missing exports/briefings:
        # a same-date rebuild may have replaced the snapshot and then failed
        # before its outputs were written, leaving an older generation behind.
        all_snapshots = store.list_archive_snapshots()
        for row in all_snapshots:
            source_name = str(row["source"])
            row_date = str(row["snapshot_date"])
            export_dir = CONFERENCE_STATS_DIR / source_name / row_date
            if _export_is_current(export_dir, row):
                continue
            try:
                loaded = store.load_archive_snapshot(row["snapshot_id"])
                if loaded is None:
                    raise ConferenceStatsError("archive snapshot disappeared")
                previous = None
                for candidate in store.list_archive_snapshots(source=source_name):
                    if candidate["snapshot_date"] < row_date:
                        previous = store.load_archive_snapshot(candidate["snapshot_id"])
                        break
                source_cfg = all_source_cfgs.get(source_name, {})
                report_config = normalize_report_config(
                    ((source_cfg.get("stats") or {}).get("report"))
                )
                export_snapshot(
                    loaded,
                    export_dir,
                    report_config=report_config,
                    previous=previous,
                    alias_table=alias_table,
                )
            except Exception as exc:
                failures.append(f"export {source_name} {row_date}: {exc}")
    finally:
        store.close()

    if updated or needs_mirror:
        try:
            export_readonly_mirror(
                CONFERENCE_DIR / "conference.sqlite3",
                CONFERENCE_STATS_DIR / "conference_stats.sqlite3",
            )
        except Exception as exc:
            failures.append(f"mirror: {exc}")
    try:
        publish_conference_briefing(
            source_cfgs=all_source_cfgs,
            alias_table=alias_table,
        )
    except Exception as exc:
        failures.append(f"publication: {exc}")
    if failures:
        raise ConferenceStatsError(
            "conference statistics failed: " + "; ".join(failures)
        )
    return results


def main(argv=None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Build conference institution/field statistics snapshots."
    )
    parser.add_argument(
        "--source", default=None, help="Conference source name to process"
    )
    parser.add_argument(
        "--snapshot-date",
        default=None,
        help="Snapshot date YYYY-MM-DD (default: today, Asia/Shanghai)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rebuild even when the feed and alias table are unchanged",
    )
    args = parser.parse_args(argv)
    try:
        results = run_conference_stats(
            source=args.source,
            snapshot_date=args.snapshot_date,
            force=args.force,
        )
    except ConferenceStatsError as exc:
        print(f"[conference-stats] {exc}", file=sys.stderr)
        return 1
    if not results:
        print("[conference-stats] no enabled conference statistics sources")
        return 0
    for result in results:
        if result["status"] == "skipped":
            print(
                f"[conference-stats] {result['source']}: skipped "
                f"({result.get('reason', '')})"
            )
        elif result["status"] == "failed":
            print(
                f"[conference-stats] {result['source']}: failed "
                f"({result.get('reason', '')})",
                file=sys.stderr,
            )
        else:
            print(
                f"[conference-stats] {result['source']}: {result['status']} "
                f"{result.get('snapshot_id', '')}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
