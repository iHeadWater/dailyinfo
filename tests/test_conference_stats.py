from fractions import Fraction
import csv
from datetime import datetime, timezone
import json
import os
import re
import shutil
import sqlite3
import stat

import pytest

from conference_institutions import load_alias_table
from conference_program import normalize_program
from conference_stats import (
    ARCHIVE_TABLE_NAMES,
    ConferenceStatsError,
    build_snapshot,
    compute_delta,
    export_readonly_mirror,
    export_snapshot,
    normalize_report_config,
    publish_conference_briefing,
    render_overview,
    render_report,
    resolve_watchlist,
    snapshot_metrics,
)
from conference_store import ConferenceStore
from publication import DeliveryStateStore, DeliveryState, PublicationStore
from publication.delivery import DELIVERY_SCHEMA_VERSION
import conference_stats as stats_module

PROGRAM_URL = "https://neurips.cc/static/virtual/data/neurips-2026-orals-posters.json"
MAIN_TRACK = "https://openreview.net/group?id=NeurIPS.cc/2026/Conference"


def _alias_table(tmp_path):
    payload = {
        "version": "test-1",
        "institutions": [
            {
                "canonical": "Tsinghua University",
                "aliases": ["THU"],
                "country": "CN",
                "sector": "academia",
            },
            {
                "canonical": "Google",
                "aliases": ["Google Research"],
                "country": "US",
                "sector": "industry",
            },
            {
                "canonical": "Inria",
                "aliases": [],
                "country": "FR",
                "sector": "academia",
            },
            {
                "canonical": "Ecole Normale Superieure",
                "aliases": [],
                "country": "FR",
                "sector": "academia",
            },
        ],
    }
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return load_alias_table(path)


def _source_cfg(
    name="openreview_neurips_2026",
    display_name="NeurIPS 2026",
    event_start="2026-12-06",
    event_end="2026-12-12",
):
    return {
        "name": name,
        "display_name": display_name,
        "stats": {
            "enabled": True,
            "provider": "virtual_program_json",
            "event_start": event_start,
            "event_end": event_end,
            "program_url": PROGRAM_URL,
            "main_tracks": [MAIN_TRACK],
            "accepted_prefix": "Accept",
            "field_source": "topic",
        },
    }


def _other_conference_cfg(name, display_name, event_start, event_end):
    return _source_cfg(
        name=name,
        display_name=display_name,
        event_start=event_start,
        event_end=event_end,
    )


def _record(
    forum_id,
    *,
    title,
    topic="Vision->Generative",
    decision="Accept (poster)",
    eventtype="Poster",
    authors=None,
):
    return {
        "name": title,
        "decision": decision,
        "eventtype": eventtype,
        "sourceurl": MAIN_TRACK,
        "topic": topic,
        "paper_url": f"https://openreview.net/forum?id={forum_id}",
        "authors": authors if authors is not None else [],
    }


def _author(institution=None):
    author = {"fullname": "Some Author"}
    if institution is not None:
        author["institution"] = institution
    return author


def _program():
    feed = {
        "results": [
            _record(
                "p1",
                title="Paper One",
                decision="Accept (oral)",
                eventtype="Oral",
                authors=[_author("Tsinghua University"), _author(None)],
            ),
            _record(
                "p1",
                title="Paper One",
                decision="Accept (oral)",
                eventtype="Poster",
                authors=[_author("Tsinghua University"), _author(None)],
            ),
            _record(
                "p2",
                title="Paper Two",
                authors=[_author("THU"), _author("Some Unknown Lab")],
            ),
            _record(
                "p3",
                title="Paper Three",
                topic=None,
                authors=[
                    _author("Google Research"),
                    _author("Inria, Ecole Normale Superieure"),
                ],
            ),
        ]
    }
    program = normalize_program(feed, _source_cfg()["stats"])
    program["feed_sha256"] = "a" * 64
    return program


def _build(tmp_path, **overrides):
    args = {
        "program": _program(),
        "source_cfg": _source_cfg(),
        "alias_table": _alias_table(tmp_path),
        "snapshot_date": "2026-12-15",
        "now_ms": 1_775_000_000_000,
    }
    args.update(overrides)
    return build_snapshot(**args)


def test_build_snapshot_aggregates_dual_counts_unmapped_and_exact_invariants(
    tmp_path,
):
    built = _build(tmp_path)

    snapshot = built["snapshot"]
    assert snapshot["snapshot_id"] == ("openreview_neurips_2026:2026-12-15:main")
    assert snapshot["denominator_papers"] == 3
    assert snapshot["record_count"] == 4
    assert snapshot["duplicate_records"] == 1
    assert snapshot["provider"] == "virtual_program_json"
    assert snapshot["feed_sha256"] == "a" * 64
    assert snapshot["field_source"] == "topic"
    assert snapshot["alias_table_version"] == "test-1"

    institutions = {row["institution"]: row for row in built["institutions"]}
    assert institutions["Tsinghua University"]["papers"] == 2
    assert institutions["Tsinghua University"]["fractional_papers"] == "1.000000"
    assert institutions["Tsinghua University"]["pct_of_papers"] == "66.67"
    assert institutions["Tsinghua University"]["rank"] == 1
    assert institutions["Google"]["papers"] == 1
    assert institutions["Google"]["fractional_papers"] == "0.500000"
    assert institutions["Google"]["rank"] == 2
    assert institutions["Ecole Normale Superieure"]["fractional_papers"] == ("0.250000")
    assert institutions["Inria"]["rank"] == 2
    assert institutions["Some Unknown Lab"]["unmapped"] == 1
    assert institutions["Some Unknown Lab"]["rank"] == 0
    assert [row["institution"] for row in built["institutions"][:2]] == [
        "Tsinghua University",
        "Google",
    ]

    fields = {row["field"]: row for row in built["fields"]}
    assert fields["Vision->Generative"]["papers"] == 2
    assert fields["Vision->Generative"]["field_group"] == "Vision"
    assert fields["未分类"]["papers"] == 1
    assert sum(row["papers"] for row in built["fields"]) == 3

    canonical_fields = {
        (row["institution"], row["field"]): row["papers"]
        for row in built["institution_fields"]
    }
    assert canonical_fields == {
        ("Tsinghua University", "Vision->Generative"): 2,
        ("Google", "未分类"): 1,
        ("Ecole Normale Superieure", "未分类"): 1,
        ("Inria", "未分类"): 1,
    }
    assert all(
        row["institution"] != "Some Unknown Lab" for row in built["institution_fields"]
    )

    paper_institutions = {
        (row["paper_id"], row["institution"]): row
        for row in built["paper_institutions"]
    }
    assert paper_institutions[("p1", "Tsinghua University")]["share"] == "1/2"
    assert paper_institutions[("p3", "Inria")]["share"] == "1/4"
    assert paper_institutions[("p3", "Ecole Normale Superieure")]["share"] == ("1/4")
    assert paper_institutions[("p2", "Some Unknown Lab")]["unmapped"] == 1

    metrics = built["metrics"]
    assert metrics["denominator_papers"] == 3
    assert metrics["canonical_fractional"] == Fraction(2)
    assert metrics["unmapped_fractional"] == Fraction(1, 2)
    assert metrics["known_fractional"] == Fraction(5, 2)
    assert metrics["unknown_fractional"] == Fraction(1, 2)
    assert metrics["known_fractional"] + metrics["unknown_fractional"] == 3
    assert metrics["canonical_institution_count"] == 4
    assert metrics["unmapped_institution_count"] == 1
    assert metrics["topic_missing_papers"] == 1
    assert metrics["sector_fractional"] == {
        "academia": Fraction(3, 2),
        "industry": Fraction(1, 2),
    }
    assert "Some Author" not in json.dumps(built, ensure_ascii=False, default=str)


def test_snapshot_metrics_rejects_a_broken_share_invariant(tmp_path):
    built = _build(tmp_path)
    built["paper_institutions"][0]["share"] = "2/3"

    with pytest.raises(ConferenceStatsError, match="share"):
        snapshot_metrics(built)


def test_build_snapshot_rejects_program_with_inconsistent_denominator(tmp_path):
    program = _program()
    program["denominator_papers"] = 99

    with pytest.raises(ConferenceStatsError, match="denominator"):
        _build(tmp_path, program=program)


def _program_from_records(records):
    program = normalize_program({"results": records}, _source_cfg()["stats"])
    program["feed_sha256"] = "b" * 64
    return program


def _report_config(**overrides):
    config = {
        "top_institutions": 2,
        "top_fields": 2,
        "top_field_leaders": 2,
        "institutions": [],
        "fields": [],
        "include_delta": True,
    }
    config.update(overrides)
    return config


def test_overview_is_deterministic_and_derived_from_the_snapshot(tmp_path):
    built = _build(tmp_path)
    config = _report_config()

    first = render_overview(built, report_config=config)
    second = render_overview(built, report_config=config)

    assert first == second
    assert "NeurIPS 2026 主会共 3 篇" in first
    assert "覆盖 1 个官方领域" in first
    assert "4 家已归一机构" in first
    assert "Vision->Generative（2 篇，66.67%）" in first
    assert "Tsinghua University" in first
    assert "1.000000" in first
    assert "方向领跑机构" in first
    assert "Tsinghua University（2 篇）" in first
    assert "### 未归一机构" in first
    assert "Some Unknown Lab" in first
    assert "首次快照" in first
    assert "Some Author" not in first
    assert str(tmp_path) not in first
    assert "/Users/" not in first


def test_report_includes_watchlists_top_tables_and_coverage_notes(tmp_path):
    table = _alias_table(tmp_path)
    built = _build(tmp_path, alias_table=table)
    config = _report_config(
        institutions=["Tsinghua University", "Google"],
        fields=["Vision"],
        include_delta=False,
    )

    report = render_report(built, report_config=config, alias_table=table)

    assert "### 关注机构" in report
    assert "### Top 2 机构" in report
    assert "| 1 | Tsinghua University | 2 | 1.000000 | 66.67 |" in report
    assert "### 关注领域" in report
    assert "Vision：2 篇" in report
    assert "### Top 2 方向" in report
    assert "### 口径与覆盖" in report
    assert "未归一机构 1 家" in report
    assert "unknown" in report
    assert "本轮变化" not in report
    assert "Some Author" not in report


def test_report_config_validation_and_watchlist_resolution(tmp_path):
    defaults = normalize_report_config(None)
    assert defaults == {
        "top_institutions": 15,
        "top_fields": 15,
        "top_field_leaders": 5,
        "institutions": [],
        "fields": [],
        "include_delta": True,
    }
    with pytest.raises(ConferenceStatsError, match="top_institutions"):
        normalize_report_config({"top_institutions": -1})
    with pytest.raises(ConferenceStatsError, match="institutions"):
        normalize_report_config({"institutions": "Tsinghua"})

    table = _alias_table(tmp_path)
    config = normalize_report_config(
        _report_config(institutions=["THU", "Tsinghua University"], fields=["Vision"])
    )
    institutions, fields = resolve_watchlist(config, table)
    assert institutions == ["Tsinghua University"]
    assert fields == ["Vision"]

    bad = normalize_report_config(_report_config(institutions=["Missing Lab"]))
    with pytest.raises(ConferenceStatsError, match="watchlist"):
        resolve_watchlist(bad, table)


def test_delta_reports_added_papers_and_rank_changes(tmp_path):
    previous_feed = [
        _record(
            "p2",
            title="Paper Two",
            authors=[_author("THU"), _author("Some Unknown Lab")],
        ),
        _record(
            "p3",
            title="Paper Three",
            topic=None,
            authors=[
                _author("Google Research"),
                _author("Inria, Ecole Normale Superieure"),
            ],
        ),
    ]
    previous = _build(
        tmp_path,
        program=_program_from_records(previous_feed),
        snapshot_date="2026-12-14",
        now_ms=1_774_000_000_000,
    )
    current = _build(tmp_path)
    config = _report_config()

    delta = compute_delta(current, previous, report_config=config)

    assert delta["added_papers"] == ["p1"]
    assert delta["removed_papers"] == []
    assert delta["institutions"]["entered"] == []
    assert delta["institutions"]["dropped"] == []
    assert delta["institutions"]["moves"] == [
        {
            "institution": "Google",
            "previous_rank": 1,
            "current_rank": 2,
        }
    ]
    assert delta["fields"]["entered"] == []
    assert delta["fields"]["dropped"] == []

    text = render_overview(current, report_config=config, previous=previous)
    assert "对比 2026-12-14" in text
    assert "新增论文：1 篇；移除论文：0 篇" in text
    assert "Google：#1 → #2" in text
    assert "首次快照" not in text


def test_export_snapshot_writes_deterministic_tables_manifest_and_summary(tmp_path):
    built = _build(tmp_path)
    first_dir = tmp_path / "export-a"
    second_dir = tmp_path / "export-b"
    config = _report_config(include_delta=False)

    export_snapshot(built, first_dir, report_config=config)
    export_snapshot(built, second_dir, report_config=config)

    names = {
        "papers.csv",
        "paper_institutions.csv",
        "institutions.csv",
        "institution_fields.csv",
        "fields.csv",
        "aliases.csv",
        "manifest.json",
        "summary.md",
    }
    assert {path.name for path in first_dir.iterdir()} == names
    for name in names:
        assert (first_dir / name).read_bytes() == (second_dir / name).read_bytes()

    with (first_dir / "papers.csv").open(newline="", encoding="utf-8") as handle:
        papers = list(csv.DictReader(handle))
    assert list(papers[0]) == [
        "paper_id",
        "title",
        "presentation",
        "field",
        "field_group",
        "source_url",
        "author_count",
        "unknown_authors",
    ]
    assert {row["paper_id"] for row in papers} == {"p1", "p2", "p3"}
    assert {row["paper_id"]: row["field"] for row in papers}["p3"] == "未分类"

    with (first_dir / "institutions.csv").open(newline="", encoding="utf-8") as handle:
        institutions = list(csv.DictReader(handle))
    assert institutions[0]["institution"] == "Tsinghua University"
    assert institutions[0]["fractional_papers"] == "1.000000"
    assert institutions[-1]["unmapped"] == "1"

    manifest = json.loads((first_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["snapshot"]["snapshot_id"] == (
        "openreview_neurips_2026:2026-12-15:main"
    )
    assert manifest["metrics"]["known_fractional"] == "5/2"
    assert manifest["metrics"]["unknown_fractional"] == "1/2"
    assert manifest["metrics"]["unmapped_institution_count"] == 1
    assert manifest["reconciliation"]["fields_sum_equals_denominator"] is True
    assert manifest["reconciliation"]["known_plus_unknown_equals_denominator"] is True
    assert manifest["files"] == sorted(names - {"manifest.json"})

    summary = (first_dir / "summary.md").read_text(encoding="utf-8")
    assert "## 大会总览" in summary
    assert "### 口径与覆盖" in summary
    for path in first_dir.iterdir():
        text = path.read_text(encoding="utf-8")
        assert "Some Author" not in text
        assert str(tmp_path) not in text


def test_export_readonly_mirror_has_only_archive_tables_and_no_wal(tmp_path):
    built = _build(tmp_path)
    store = ConferenceStore(tmp_path / "conference.sqlite3")
    store.save_archive_snapshot(
        built["snapshot"],
        papers=built["papers"],
        paper_institutions=built["paper_institutions"],
        institutions=built["institutions"],
        institution_fields=built["institution_fields"],
        fields=built["fields"],
        aliases=built["aliases"],
    )
    store.close()
    mirror = tmp_path / "conference" / "stats" / "conference_stats.sqlite3"

    export_readonly_mirror(tmp_path / "conference.sqlite3", mirror)

    assert mirror.is_file()
    assert not mirror.with_name(mirror.name + "-wal").exists()
    assert not mirror.with_name(mirror.name + "-shm").exists()
    connection = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True)
    try:
        assert (
            connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        )
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert tables == set(ARCHIVE_TABLE_NAMES)
        assert (
            connection.execute("SELECT COUNT(*) FROM archive_papers").fetchone()[0] == 3
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM archive_snapshots").fetchone()[0]
            == 1
        )
    finally:
        connection.close()


def _save_built(tmp_path, built):
    store = ConferenceStore(paths_conference_dir(tmp_path) / "conference.sqlite3")
    store.save_archive_snapshot(
        built["snapshot"],
        papers=built["papers"],
        paper_institutions=built["paper_institutions"],
        institutions=built["institutions"],
        institution_fields=built["institution_fields"],
        fields=built["fields"],
        aliases=built["aliases"],
    )
    store.close()


def paths_conference_dir(tmp_path):
    from paths import CONFERENCE_DIR

    assert str(CONFERENCE_DIR).startswith(str(tmp_path))
    return CONFERENCE_DIR


def _web_success(briefing_id: str):
    attempt = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    state = DeliveryState(
        schema_version=DELIVERY_SCHEMA_VERSION,
        briefing_id=briefing_id,
        sink="web",
        status="success",
        attempt_count=1,
        first_attempted_at=attempt,
        last_attempted_at=attempt,
        delivered_at=attempt,
    )
    DeliveryStateStore().save(state)
    return state


def test_publish_conference_briefing_builds_bundle_and_voids_only_web(tmp_path):
    built = _build(tmp_path)
    _save_built(tmp_path, built)
    source_cfgs = {"openreview_neurips_2026": _source_cfg()}
    table = _alias_table(tmp_path)

    publish_conference_briefing(
        "2026-12-15", source_cfgs=source_cfgs, alias_table=table
    )

    publication = PublicationStore().load_bundle("conference-2026-12-15")
    assert publication.briefing.category == "conference"
    assert [item.id for item in publication.items] == [
        "openreview_neurips_2026-stats-2026-12-15"
    ]
    item = publication.items[0]
    assert item.authors == []
    assert item.language == "zh-CN"
    assert item.source.url == PROGRAM_URL
    assert "NeurIPS 2026 主会共 3 篇" in publication.briefing.body
    assert "Some Author" not in publication.briefing.body

    briefing_id = "conference-2026-12-15"
    state = _web_success(briefing_id)
    assert DeliveryStateStore().load(briefing_id, "web").status == "success"

    changed = _build(
        tmp_path,
        program=_program_from_records(
            [
                _record(
                    "p1",
                    title="Paper One",
                    decision="Accept (oral)",
                    eventtype="Oral",
                    authors=[_author("Tsinghua University"), _author(None)],
                ),
                _record(
                    "p2",
                    title="Paper Two Changed",
                    authors=[_author("THU"), _author("THU")],
                ),
                _record(
                    "p3",
                    title="Paper Three",
                    topic=None,
                    authors=[
                        _author("Google Research"),
                        _author("Inria, Ecole Normale Superieure"),
                    ],
                ),
            ]
        ),
    )
    _save_built(tmp_path, changed)
    publish_conference_briefing(
        "2026-12-15", source_cfgs=source_cfgs, alias_table=table
    )
    web_state = DeliveryStateStore().load(briefing_id, "web")
    assert web_state is not None and web_state.status == "pending"
    assert DeliveryStateStore().load(briefing_id, "discord") is None

    # Republishing unchanged content is not a change and does not void again.
    _web_success(briefing_id)
    publish_conference_briefing(
        "2026-12-15", source_cfgs=source_cfgs, alias_table=table
    )
    assert DeliveryStateStore().load(briefing_id, "web").status == "success"
    assert state.delivered_at is not None


def test_publish_conference_briefing_contains_only_timeline_latest_conference(tmp_path):
    configs = {
        "openreview_neurips_2026": _source_cfg(),
        "iclr_2026_stats": _other_conference_cfg(
            "iclr_2026_stats", "ICLR 2026", "2026-04-23", "2026-04-27"
        ),
        "icml_2026_stats": _other_conference_cfg(
            "icml_2026_stats", "ICML 2026", "2026-07-06", "2026-07-11"
        ),
    }
    for cfg in configs.values():
        _save_built(tmp_path, _build(tmp_path, source_cfg=cfg))

    bundle = publish_conference_briefing(
        "2026-12-15", source_cfgs=configs, alias_table=_alias_table(tmp_path)
    )

    assert [item.id for item in bundle.items] == [
        "openreview_neurips_2026-stats-2026-12-15"
    ]
    assert "NeurIPS 2026 主会共 3 篇" in bundle.briefing.body
    assert "ICLR 2026" not in bundle.briefing.body
    assert "ICML 2026" not in bundle.briefing.body


def test_same_conference_content_on_later_snapshot_is_not_republished(tmp_path):
    configs = {"openreview_neurips_2026": _source_cfg()}
    table = _alias_table(tmp_path)
    _save_built(tmp_path, _build(tmp_path, snapshot_date="2026-12-14"))
    first = publish_conference_briefing(
        source_cfgs=configs, alias_table=table
    )
    assert first.briefing.id == "conference-2026-12-14"

    _save_built(tmp_path, _build(tmp_path, snapshot_date="2026-12-15"))
    again = publish_conference_briefing(source_cfgs=configs, alias_table=table)

    assert again.briefing.id == "conference-2026-12-14"
    with pytest.raises(FileNotFoundError):
        PublicationStore().load_bundle("conference-2026-12-15")


def test_changed_latest_conference_content_is_republished(tmp_path):
    configs = {"openreview_neurips_2026": _source_cfg()}
    table = _alias_table(tmp_path)
    _save_built(tmp_path, _build(tmp_path))
    first = publish_conference_briefing(source_cfgs=configs, alias_table=table)
    old_body = first.briefing.body

    changed = _build(
        tmp_path,
        program=_program_from_records(
            [
                _record(
                    "p1",
                    title="Paper One Changed",
                    decision="Accept (oral)",
                    eventtype="Oral",
                    authors=[_author("Tsinghua University"), _author(None)],
                )
            ]
        ),
    )
    _save_built(tmp_path, changed)
    again = publish_conference_briefing(source_cfgs=configs, alias_table=table)

    assert again.briefing.id == "conference-2026-12-15"
    assert again.briefing.body != old_body
    assert "主会共 1 篇" in again.briefing.body


def test_non_latest_conference_change_does_not_replace_featured_briefing(tmp_path):
    configs = {
        "openreview_neurips_2026": _source_cfg(),
        "iclr_2026_stats": _other_conference_cfg(
            "iclr_2026_stats", "ICLR 2026", "2026-04-23", "2026-04-27"
        ),
    }
    table = _alias_table(tmp_path)
    for cfg in configs.values():
        _save_built(tmp_path, _build(tmp_path, source_cfg=cfg))
    first = publish_conference_briefing(source_cfgs=configs, alias_table=table)
    assert "NeurIPS 2026 主会共 3 篇" in first.briefing.body

    changed_iclr = _build(
        tmp_path,
        source_cfg=configs["iclr_2026_stats"],
        program=_program_from_records(
            [_record("ip1", title="ICLR replacement paper")]
        ),
    )
    _save_built(tmp_path, changed_iclr)
    again = publish_conference_briefing(source_cfgs=configs, alias_table=table)

    assert again.briefing.id == "conference-2026-12-15"
    assert again.briefing.body == first.briefing.body
    assert [item.id for item in again.items] == [
        "openreview_neurips_2026-stats-2026-12-15"
    ]


def test_v1_briefing_state_is_ignored_and_rewritten_as_v2(tmp_path):
    from paths import CONFERENCE_STATS_DIR

    _save_built(tmp_path, _build(tmp_path))
    state_path = CONFERENCE_STATS_DIR / "briefing_state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"version": 1, "dates": {"2026-12-15": "old-fingerprint"}}),
        encoding="utf-8",
    )

    publish_conference_briefing(
        source_cfgs={"openreview_neurips_2026": _source_cfg()},
        alias_table=_alias_table(tmp_path),
    )

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["version"] == 2
    assert "openreview_neurips_2026" in state["published"]


def test_corrupt_briefing_state_is_rebuilt_and_replaced(tmp_path):
    from paths import CONFERENCE_STATS_DIR

    _save_built(tmp_path, _build(tmp_path))
    state_path = CONFERENCE_STATS_DIR / "briefing_state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("not-json", encoding="utf-8")

    bundle = publish_conference_briefing(
        source_cfgs={"openreview_neurips_2026": _source_cfg()},
        alias_table=_alias_table(tmp_path),
    )

    assert bundle.briefing.id == "conference-2026-12-15"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["version"] == 2
    assert state["featured"]["source"] == "openreview_neurips_2026"


def test_publish_conference_briefing_skips_sources_without_event_dates(tmp_path):
    _save_built(tmp_path, _build(tmp_path))
    source = _source_cfg()
    source["stats"].pop("event_start")
    source["stats"].pop("event_end")

    assert (
        publish_conference_briefing(
            source_cfgs={"openreview_neurips_2026": source},
            alias_table=_alias_table(tmp_path),
        )
        is None
    )
    with pytest.raises(FileNotFoundError):
        PublicationStore().load_bundle("conference-2026-12-15")


def test_reverting_conference_content_republishes_previous_content(tmp_path):
    configs = {"openreview_neurips_2026": _source_cfg()}
    table = _alias_table(tmp_path)
    first = _build(tmp_path)
    _save_built(tmp_path, first)
    original = publish_conference_briefing(source_cfgs=configs, alias_table=table)
    original_body = original.briefing.body

    changed = _build(
        tmp_path,
        program=_program_from_records(
            [_record("p1", title="Paper One Changed")]
        ),
    )
    _save_built(tmp_path, changed)
    publish_conference_briefing(source_cfgs=configs, alias_table=table)

    _save_built(tmp_path, first)
    reverted = publish_conference_briefing(source_cfgs=configs, alias_table=table)

    assert reverted.briefing.body == original_body
    assert (
        PublicationStore().load_bundle("conference-2026-12-15").briefing.body
        == original_body
    )


def test_featured_conference_switch_back_republishes_latest_briefing_date(tmp_path):
    source_a = _source_cfg(
        name="source_a",
        display_name="Source A",
        event_start="2026-04-01",
        event_end="2026-04-02",
    )
    source_b = _source_cfg(
        name="source_b",
        display_name="Source B",
        event_start="2026-07-01",
        event_end="2026-07-02",
    )
    configs = {"source_a": source_a, "source_b": source_b}
    table = _alias_table(tmp_path)
    _save_built(tmp_path, _build(tmp_path, source_cfg=source_a, snapshot_date="2026-12-14"))
    publish_conference_briefing("2026-12-14", source_cfgs=configs, alias_table=table)
    _save_built(tmp_path, _build(tmp_path, source_cfg=source_b, snapshot_date="2026-12-15"))
    published_b = publish_conference_briefing(source_cfgs=configs, alias_table=table)
    assert "Source B 主会共 3 篇" in published_b.briefing.body

    source_a["stats"]["event_start"] = "2026-12-01"
    source_a["stats"]["event_end"] = "2026-12-02"
    republished = publish_conference_briefing(source_cfgs=configs, alias_table=table)

    assert republished.briefing.id == "conference-2026-12-15"
    assert "Source A 主会共 3 篇" in republished.briefing.body
    latest = PublicationStore().load_bundle("conference-2026-12-15")
    assert "Source A 主会共 3 篇" in latest.briefing.body


def test_event_date_correction_republishes_briefing_body(tmp_path):
    source = _source_cfg()
    _save_built(tmp_path, _build(tmp_path, source_cfg=source))
    table = _alias_table(tmp_path)
    publish_conference_briefing(
        source_cfgs={"openreview_neurips_2026": source}, alias_table=table
    )

    source["stats"]["event_end"] = "2026-12-13"
    updated = publish_conference_briefing(
        source_cfgs={"openreview_neurips_2026": source}, alias_table=table
    )

    assert "2026-12-06 至 2026-12-13" in updated.briefing.body


def test_display_name_correction_republishes_briefing(tmp_path):
    source = _source_cfg()
    _save_built(tmp_path, _build(tmp_path, source_cfg=source))
    table = _alias_table(tmp_path)
    publish_conference_briefing(
        source_cfgs={"openreview_neurips_2026": source}, alias_table=table
    )

    renamed = _source_cfg(display_name="NeurIPS 2026 Renamed")
    _save_built(tmp_path, _build(tmp_path, source_cfg=renamed))
    updated = publish_conference_briefing(
        source_cfgs={"openreview_neurips_2026": renamed}, alias_table=table
    )

    assert "NeurIPS 2026 Renamed 主会共 3 篇" in updated.briefing.body


@pytest.mark.parametrize("bad_date", ["9999-12-31", "zzz"])
def test_corrupt_featured_publication_date_is_ignored(tmp_path, bad_date):
    from paths import CONFERENCE_STATS_DIR

    configs = {"openreview_neurips_2026": _source_cfg()}
    table = _alias_table(tmp_path)
    _save_built(tmp_path, _build(tmp_path))
    publish_conference_briefing(source_cfgs=configs, alias_table=table)

    state_path = CONFERENCE_STATS_DIR / "briefing_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["featured"]["publication_date"] = bad_date
    state_path.write_text(json.dumps(state), encoding="utf-8")

    _save_built(
        tmp_path,
        _build(
            tmp_path,
            program=_program_from_records(
                [_record("p1", title="Paper One Changed")]
            ),
        ),
    )
    updated = publish_conference_briefing(source_cfgs=configs, alias_table=table)

    assert updated.briefing.id == "conference-2026-12-15"
    assert "主会共 1 篇" in updated.briefing.body
    clean_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert clean_state["featured"]["publication_date"] == "2026-12-15"
    with pytest.raises(FileNotFoundError):
        PublicationStore().load_bundle("conference-9999-12-31")


def test_run_conference_stats_builds_exports_mirror_and_briefing_then_skips(
    tmp_path, monkeypatch
):
    from paths import CONFERENCE_DIR, CONFERENCE_STATS_DIR

    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)

    first = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert first[0]["status"] == "updated"
    assert first[0]["snapshot_id"] == ("openreview_neurips_2026:2026-12-15:main")
    store = ConferenceStore(CONFERENCE_DIR / "conference.sqlite3")
    assert [row["snapshot_id"] for row in store.list_archive_snapshots()] == [
        "openreview_neurips_2026:2026-12-15:main"
    ]
    store.close()
    export_dir = CONFERENCE_STATS_DIR / "openreview_neurips_2026" / "2026-12-15"
    assert (export_dir / "manifest.json").is_file()
    assert (export_dir / "summary.md").is_file()
    mirror = CONFERENCE_STATS_DIR / "conference_stats.sqlite3"
    assert mirror.is_file()
    connection = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True)
    try:
        assert (
            connection.execute("SELECT COUNT(*) FROM archive_snapshots").fetchone()[0]
            == 1
        )
    finally:
        connection.close()
    assert PublicationStore().load_bundle("conference-2026-12-15")

    second = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    assert second[0]["status"] == "skipped"
    store = ConferenceStore(CONFERENCE_DIR / "conference.sqlite3")
    assert len(store.list_archive_snapshots()) == 1
    store.close()

    forced = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
        force=True,
    )
    assert forced[0]["status"] == "updated"


def test_run_conference_stats_rejects_bad_watchlist_before_fetching(
    tmp_path, monkeypatch
):
    table = _alias_table(tmp_path)
    source = _source_cfg()
    source["stats"]["report"] = {"institutions": ["Missing Lab"]}

    def fail_fetch(cfg):
        raise AssertionError("fetch must not run for an invalid watchlist")

    monkeypatch.setattr(stats_module, "load_program", fail_fetch)
    with pytest.raises(ConferenceStatsError, match="watchlist"):
        stats_module.run_conference_stats(
            snapshot_date="2026-12-15",
            source_cfgs=[source],
            alias_table=table,
        )


@pytest.mark.parametrize(
    "raw",
    [
        "=cmd",
        "+cmd",
        "-cmd",
        "@cmd",
        "\tcmd",
        "\rcmd",
        "\ncmd",
        "  =cmd",
        "\t=cmd",
    ],
)
def test_csv_cells_starting_with_formula_syntax_are_neutralized(raw):
    from conference_stats import _csv_safe

    assert _csv_safe(raw) == "'" + raw
    assert _csv_safe("safe") == "safe"


def test_export_neutralizes_formula_payloads_at_the_file_boundary(tmp_path):
    built = _build(tmp_path)
    built["papers"][0]["title"] = '=HYPERLINK("https://evil.example","x")'
    export_dir = tmp_path / "export-formula"

    manifest = export_snapshot(
        built,
        export_dir,
        report_config=_report_config(include_delta=False),
    )

    with (export_dir / "papers.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    row = next(
        item for item in rows if item["paper_id"] == built["papers"][0]["paper_id"]
    )
    assert row["title"].startswith("'=")
    assert manifest["csv_formula_neutralized"] is True


def test_untrusted_feed_text_is_not_live_html_or_markdown(tmp_path):
    program = _program_from_records(
        [
            _record(
                "evil",
                title="Injection",
                topic="[click](https://evil.example/p)",
                authors=[_author('<img src="https://evil.example/pixel">')],
            )
        ]
    )
    built = _build(tmp_path, program=program)
    config = _report_config(include_delta=False)

    for text in (
        render_overview(built, report_config=config),
        render_report(built, report_config=config),
    ):
        assert "<img" not in text
        assert "[click](" not in text
        assert "https://evil.example/p)" not in text
        assert "&lt;img" in text
        assert "&#58;\u200b&#47;&#47;evil.example&#47;p)" in text


def test_cell_breaks_gfm_autolink_literals():
    from conference_stats import _cell

    for raw in (
        "www.evil.example",
        "https://evil.example",
        "HTTP://EVIL.EXAMPLE",
        "evil@evil.example",
    ):
        cell = _cell(raw)
        assert "\u200b" in cell
        assert "://" not in cell
        assert not re.search(r"(?i)www\.", cell)
        assert not re.search(r"[\w.+-]+@[\w.-]+", cell)


def test_adversarial_feed_text_does_not_block_publication(tmp_path):
    table = _alias_table(tmp_path)
    program = _program_from_records(
        [
            _record(
                "p1",
                title="Adversarial",
                topic="Traceback (most recent call last)",
                authors=[
                    _author("/Users/attacker/x"),
                    _author("localhost"),
                    _author("Bearer abcdefghijklmnopqrstuvwx"),
                    _author("api_key=abcdefghijklmnop"),
                    _author("127.0.0.1"),
                ],
            )
        ]
    )
    built = _build(tmp_path, program=program)
    _save_built(tmp_path, built)

    bundle = publish_conference_briefing(
        "2026-12-15",
        source_cfgs={"openreview_neurips_2026": _source_cfg()},
        alias_table=table,
    )

    assert bundle.briefing.id == "conference-2026-12-15"


def test_failed_mirror_export_preserves_the_previous_mirror(tmp_path):
    built = _build(tmp_path)
    store = ConferenceStore(tmp_path / "good.sqlite3")
    store.save_archive_snapshot(
        built["snapshot"],
        papers=built["papers"],
        paper_institutions=built["paper_institutions"],
        institutions=built["institutions"],
        institution_fields=built["institution_fields"],
        fields=built["fields"],
        aliases=built["aliases"],
    )
    store.close()
    mirror = tmp_path / "stats" / "conference_stats.sqlite3"
    export_readonly_mirror(tmp_path / "good.sqlite3", mirror)
    before = mirror.read_bytes()

    bad_source = tmp_path / "bad.sqlite3"
    connection = sqlite3.connect(bad_source)
    connection.execute("CREATE TABLE unrelated (x INTEGER)")
    connection.commit()
    connection.close()

    with pytest.raises(ConferenceStatsError, match="missing archive tables"):
        export_readonly_mirror(bad_source, mirror)
    assert mirror.read_bytes() == before


def test_mirror_export_does_not_mix_snapshot_generations(tmp_path, monkeypatch):
    built = _build(tmp_path)
    source = tmp_path / "source.sqlite3"
    store = ConferenceStore(source)
    store.save_archive_snapshot(
        built["snapshot"],
        papers=built["papers"],
        paper_institutions=built["paper_institutions"],
        institutions=built["institutions"],
        institution_fields=built["institution_fields"],
        fields=built["fields"],
        aliases=built["aliases"],
    )
    store.close()
    single = _build(
        tmp_path,
        program=_program_from_records(
            [
                _record(
                    "p2",
                    title="Paper Two",
                    authors=[_author("THU"), _author("Some Unknown Lab")],
                )
            ]
        ),
    )
    fire_state = {"count": 0}
    real_connect = sqlite3.connect

    class SourceConnection:
        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)
            object.__setattr__(self, "_fired", False)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __setattr__(self, name, value):
            if name.startswith("_"):
                object.__setattr__(self, name, value)
            else:
                setattr(self._inner, name, value)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def execute(self, sql, *args, **kwargs):
            if not self._fired and sql.startswith("SELECT * FROM archive_papers"):
                object.__setattr__(self, "_fired", True)
                fire_state["count"] += 1
                writer = ConferenceStore(source)
                writer.save_archive_snapshot(
                    single["snapshot"],
                    papers=single["papers"],
                    paper_institutions=single["paper_institutions"],
                    institutions=single["institutions"],
                    institution_fields=single["institution_fields"],
                    fields=single["fields"],
                    aliases=single["aliases"],
                )
                writer.close()
            return self._inner.execute(sql, *args, **kwargs)

    def fake_connect(database, *args, **kwargs):
        connection = real_connect(database, *args, **kwargs)
        if str(database) == str(source):
            return SourceConnection(connection)
        return connection

    monkeypatch.setattr(stats_module.sqlite3, "connect", fake_connect)
    mirror = tmp_path / "stats" / "conference_stats.sqlite3"
    export_readonly_mirror(source, mirror)

    assert fire_state["count"] == 1
    connection = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True)
    try:
        denominator = connection.execute(
            "SELECT denominator_papers FROM archive_snapshots"
        ).fetchone()[0]
        paper_count = connection.execute(
            "SELECT COUNT(*) FROM archive_papers"
        ).fetchone()[0]
        assert denominator == paper_count == 3
    finally:
        connection.close()


@pytest.mark.parametrize(
    "group_read,expected",
    [(None, 0o600), ("1", 0o640), ("0", 0o600), ("unexpected", 0o600)],
)
def test_conference_artifacts_honor_the_group_read_policy(
    tmp_path, monkeypatch, group_read, expected
):
    built = _build(tmp_path)
    source = tmp_path / "source.sqlite3"
    store = ConferenceStore(source)
    store.save_archive_snapshot(
        built["snapshot"],
        papers=built["papers"],
        paper_institutions=built["paper_institutions"],
        institutions=built["institutions"],
        institution_fields=built["institution_fields"],
        fields=built["fields"],
        aliases=built["aliases"],
    )
    store.close()
    monkeypatch.delenv("DAILYINFO_PUBLICATION_GROUP_READ", raising=False)
    if group_read is not None:
        monkeypatch.setenv("DAILYINFO_PUBLICATION_GROUP_READ", group_read)
    export_dir = tmp_path / "export"
    mirror = tmp_path / "stats" / "conference_stats.sqlite3"
    previous_umask = os.umask(0o077)
    try:
        export_snapshot(
            built,
            export_dir,
            report_config=_report_config(include_delta=False),
        )
        export_readonly_mirror(source, mirror)
    finally:
        os.umask(previous_umask)

    for path in (
        mirror,
        export_dir / "manifest.json",
        export_dir / "papers.csv",
    ):
        assert stat.S_IMODE(path.stat().st_mode) == expected


def test_partial_source_force_does_not_republish_an_older_conference(
    tmp_path, monkeypatch
):
    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    source_a = _source_cfg(
        name="source_a",
        display_name="Source A",
        event_start="2026-12-06",
        event_end="2026-12-12",
    )
    source_a["stats"]["report"] = {"institutions": ["Tsinghua University"]}
    source_b = _source_cfg(
        name="source_b",
        display_name="Source B",
        event_start="2026-07-06",
        event_end="2026-07-11",
    )
    source_b["stats"]["report"] = {"institutions": []}

    stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[source_a, source_b],
        alias_table=table,
        now=now,
    )
    stats_module.run_conference_stats(
        source="source_b",
        snapshot_date="2026-12-15",
        source_cfgs=[source_a, source_b],
        alias_table=table,
        now=now,
        force=True,
    )

    body = PublicationStore().load_bundle("conference-2026-12-15").briefing.body
    assert "## Source A" in body
    assert "## Source B" not in body
    assert "- Tsinghua University：" in body
    assert "未配置关注机构" not in body


def test_unchanged_rerun_repairs_outputs_after_a_partial_failure(tmp_path, monkeypatch):
    from paths import CONFERENCE_STATS_DIR

    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    real_export = stats_module.export_snapshot
    state = {"fail": True}

    def flaky_export(*args, **kwargs):
        if state["fail"]:
            raise ConferenceStatsError("export failed")
        return real_export(*args, **kwargs)

    monkeypatch.setattr(stats_module, "export_snapshot", flaky_export)
    with pytest.raises(ConferenceStatsError, match="export failed"):
        stats_module.run_conference_stats(
            snapshot_date="2026-12-15",
            source_cfgs=[_source_cfg()],
            alias_table=table,
            now=now,
        )
    export_dir = CONFERENCE_STATS_DIR / "openreview_neurips_2026" / "2026-12-15"
    assert not (export_dir / "manifest.json").exists()

    state["fail"] = False
    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    assert "repaired missing" in result[0]["reason"]
    assert (export_dir / "manifest.json").is_file()
    assert (CONFERENCE_STATS_DIR / "conference_stats.sqlite3").is_file()
    assert PublicationStore().load_bundle("conference-2026-12-15")


def test_unchanged_rerun_repairs_a_stale_mirror(tmp_path, monkeypatch):
    from paths import CONFERENCE_STATS_DIR

    table = _alias_table(tmp_path)
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    program_a = _program()
    program_b = _program_from_records(
        [
            _record(
                "p2",
                title="Paper Two",
                authors=[_author("THU"), _author("Some Unknown Lab")],
            )
        ]
    )
    current = {"program": program_a}
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: current["program"])
    real_mirror_export = stats_module.export_readonly_mirror
    mirror = CONFERENCE_STATS_DIR / "conference_stats.sqlite3"
    stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    current["program"] = program_b

    def fail_mirror(*args, **kwargs):
        raise ConferenceStatsError("mirror failed")

    monkeypatch.setattr(stats_module, "export_readonly_mirror", fail_mirror)
    with pytest.raises(ConferenceStatsError, match="mirror failed"):
        stats_module.run_conference_stats(
            snapshot_date="2026-12-15",
            source_cfgs=[_source_cfg()],
            alias_table=table,
            now=now,
        )
    connection = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True)
    try:
        assert (
            connection.execute("SELECT feed_sha256 FROM archive_snapshots").fetchone()[
                0
            ]
            == program_a["feed_sha256"]
        )
    finally:
        connection.close()

    monkeypatch.setattr(stats_module, "export_readonly_mirror", real_mirror_export)
    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    assert result[0]["status"] == "skipped"
    assert "mirror" in result[0]["reason"]
    connection = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True)
    try:
        assert (
            connection.execute("SELECT feed_sha256 FROM archive_snapshots").fetchone()[
                0
            ]
            == program_b["feed_sha256"]
        )
    finally:
        connection.close()


def test_unchanged_rerun_repairs_an_earlier_missing_briefing(tmp_path, monkeypatch):
    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    real_publish = stats_module.publish_conference_briefing
    state = {"fail": True}

    def flaky_publish(*args, **kwargs):
        if state["fail"]:
            state["fail"] = False
            raise ConferenceStatsError("publish failed")
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(stats_module, "publish_conference_briefing", flaky_publish)
    with pytest.raises(ConferenceStatsError, match="publish failed"):
        stats_module.run_conference_stats(
            snapshot_date="2026-12-14",
            source_cfgs=[_source_cfg()],
            alias_table=table,
            now=now,
        )
    with pytest.raises(FileNotFoundError):
        PublicationStore().load_bundle("conference-2026-12-14")

    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    assert PublicationStore().load_bundle("conference-2026-12-14")


def test_unchanged_rerun_rewrites_exports_and_briefing_for_a_new_store_generation(
    tmp_path, monkeypatch
):
    from paths import CONFERENCE_DIR, CONFERENCE_STATS_DIR

    table = _alias_table(tmp_path)
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    program_a = _program()
    program_b = _program_from_records(
        [
            _record(
                "p2",
                title="Paper Two",
                authors=[_author("THU"), _author("Some Unknown Lab")],
            )
        ]
    )
    current = {"program": program_a}
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: current["program"])
    stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    built_b = _build(tmp_path, program=program_b)
    store = ConferenceStore(CONFERENCE_DIR / "conference.sqlite3")
    store.save_archive_snapshot(
        built_b["snapshot"],
        papers=built_b["papers"],
        paper_institutions=built_b["paper_institutions"],
        institutions=built_b["institutions"],
        institution_fields=built_b["institution_fields"],
        fields=built_b["fields"],
        aliases=built_b["aliases"],
    )
    store.close()
    current["program"] = program_b
    export_dir = CONFERENCE_STATS_DIR / "openreview_neurips_2026" / "2026-12-15"
    old_manifest = json.loads(
        (export_dir / "manifest.json").read_text(encoding="utf-8")
    )
    assert old_manifest["snapshot"]["feed_sha256"] == program_a["feed_sha256"]

    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    manifest = json.loads((export_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["snapshot"]["feed_sha256"] == program_b["feed_sha256"]
    with (export_dir / "papers.csv").open(newline="", encoding="utf-8") as handle:
        assert len(list(csv.DictReader(handle))) == 1
    body = PublicationStore().load_bundle("conference-2026-12-15").briefing.body
    assert "主会共 1 篇" in body
    mirror = CONFERENCE_STATS_DIR / "conference_stats.sqlite3"
    connection = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True)
    try:
        assert (
            connection.execute("SELECT feed_sha256 FROM archive_snapshots").fetchone()[
                0
            ]
            == program_b["feed_sha256"]
        )
    finally:
        connection.close()


def test_unchanged_rerun_repairs_only_the_featured_latest_briefing(tmp_path, monkeypatch):
    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    for snapshot_date in ("2026-12-14", "2026-12-15"):
        _save_built(tmp_path, _build(tmp_path, snapshot_date=snapshot_date))

    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    assert PublicationStore().load_bundle("conference-2026-12-15")
    with pytest.raises(FileNotFoundError):
        PublicationStore().load_bundle("conference-2026-12-14")


def test_unchanged_rerun_self_heals_group_readable_mirror(tmp_path, monkeypatch):
    from paths import CONFERENCE_STATS_DIR

    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    monkeypatch.delenv("DAILYINFO_PUBLICATION_GROUP_READ", raising=False)
    stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    mirror = CONFERENCE_STATS_DIR / "conference_stats.sqlite3"
    assert stat.S_IMODE(mirror.stat().st_mode) == 0o600

    monkeypatch.setenv("DAILYINFO_PUBLICATION_GROUP_READ", "1")
    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    assert "mirror" in result[0]["reason"]
    assert stat.S_IMODE(mirror.stat().st_mode) == 0o640

    connection = sqlite3.connect(str(mirror))
    try:
        connection.execute("DROP TABLE archive_aliases")
        connection.commit()
    finally:
        connection.close()
    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    assert result[0]["status"] == "skipped"
    connection = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True)
    try:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'archive_aliases'"
            ).fetchone()[0]
            == 1
        )
    finally:
        connection.close()


def test_unchanged_rerun_repairs_a_changed_mirror_schema(tmp_path, monkeypatch):
    from paths import CONFERENCE_STATS_DIR

    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    mirror = CONFERENCE_STATS_DIR / "conference_stats.sqlite3"
    connection = sqlite3.connect(str(mirror))
    try:
        connection.execute("ALTER TABLE archive_papers ADD COLUMN rogue TEXT")
        connection.commit()
    finally:
        connection.close()

    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    connection = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True)
    try:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(archive_papers)")
        }
        assert "rogue" not in columns
    finally:
        connection.close()


def test_report_config_change_without_force_republishes_new_render(tmp_path, monkeypatch):
    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    source_v1 = _source_cfg()
    source_v1["stats"]["report"] = {
        "institutions": ["Tsinghua University"],
        "top_institutions": 2,
    }
    stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[source_v1],
        alias_table=table,
        now=now,
    )
    first_body = PublicationStore().load_bundle("conference-2026-12-15").briefing.body

    source_v2 = _source_cfg()
    source_v2["stats"]["report"] = {
        "institutions": [],
        "top_institutions": 5,
    }
    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[source_v2],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    second_body = PublicationStore().load_bundle(
        "conference-2026-12-15"
    ).briefing.body
    assert second_body != first_body
    assert "Ecole Normale Superieure" in second_body


def test_unchanged_rerun_repairs_a_non_latest_missing_export(tmp_path, monkeypatch):
    from paths import CONFERENCE_STATS_DIR

    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    for snapshot_date in ("2026-12-14", "2026-12-15"):
        _save_built(tmp_path, _build(tmp_path, snapshot_date=snapshot_date))

    stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    older_export = CONFERENCE_STATS_DIR / "openreview_neurips_2026" / "2026-12-14"
    assert (older_export / "manifest.json").is_file()

    shutil.rmtree(older_export)
    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    manifest = json.loads((older_export / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["snapshot"]["snapshot_date"] == "2026-12-14"
    assert (older_export / "papers.csv").is_file()


def test_unchanged_rerun_self_heals_group_readable_exports(tmp_path, monkeypatch):
    from paths import CONFERENCE_STATS_DIR

    table = _alias_table(tmp_path)
    monkeypatch.setattr(stats_module, "load_program", lambda cfg: _program())
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    monkeypatch.delenv("DAILYINFO_PUBLICATION_GROUP_READ", raising=False)
    stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )
    export_dir = CONFERENCE_STATS_DIR / "openreview_neurips_2026" / "2026-12-15"
    assert stat.S_IMODE((export_dir / "manifest.json").stat().st_mode) == 0o600

    monkeypatch.setenv("DAILYINFO_PUBLICATION_GROUP_READ", "1")
    result = stats_module.run_conference_stats(
        snapshot_date="2026-12-15",
        source_cfgs=[_source_cfg()],
        alias_table=table,
        now=now,
    )

    assert result[0]["status"] == "skipped"
    for path in (
        export_dir / "manifest.json",
        export_dir / "summary.md",
        export_dir / "papers.csv",
    ):
        assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_non_iso_snapshot_date_is_rejected_before_any_write(tmp_path):
    from paths import CONFERENCE_DIR

    table = _alias_table(tmp_path)
    now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    with pytest.raises(ConferenceStatsError, match="YYYY-MM-DD"):
        stats_module.run_conference_stats(
            snapshot_date="2026-12-1",
            source_cfgs=[_source_cfg()],
            alias_table=table,
            now=now,
        )
    store_path = CONFERENCE_DIR / "conference.sqlite3"
    if store_path.exists():
        connection = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True)
        try:
            assert (
                connection.execute("SELECT COUNT(*) FROM archive_snapshots").fetchone()[
                    0
                ]
                == 0
            )
        finally:
            connection.close()

    with pytest.raises(ConferenceStatsError, match="YYYY-MM-DD"):
        stats_module.publish_conference_briefing(
            "2026-12-1",
            source_cfgs={"openreview_neurips_2026": _source_cfg()},
            alias_table=table,
        )
