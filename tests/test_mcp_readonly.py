"""Read-only MCP queries must never expose unpublished content or write state."""

from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

import pytest

from publication import PublicationStore
from publication.delivery import DeliveryState, DeliveryStateStore
from publication.serialization import deserialize_bundle
from scripts.mcp_queries import QueryError, ReadOnlyQueries

FIXTURE = Path(__file__).parent / "fixtures/publication_v1/bundle.json"

_CONFERENCE_SOURCE_CFGS = {
    "openreview_neurips_2026": {
        "name": "openreview_neurips_2026",
        "stats": {
            "enabled": True,
            "event_start": "2026-12-06",
            "event_end": "2026-12-12",
        },
    },
    "openreview_icml_2026": {
        "name": "openreview_icml_2026",
        "stats": {
            "enabled": True,
            "event_start": "2026-07-06",
            "event_end": "2026-07-11",
        },
    },
    "iclr_2026_stats": {
        "name": "iclr_2026_stats",
        "stats": {
            "enabled": True,
            "event_start": "2026-04-23",
            "event_end": "2026-04-27",
        },
    },
    "icml_2026_stats": {
        "name": "icml_2026_stats",
        "stats": {
            "enabled": True,
            "event_start": "2026-07-06",
            "event_end": "2026-07-11",
        },
    },
}


def seed(
    root, *, day="2026-08-27", category="papers", sink="discord", status="success"
):
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    identity = f"{category}-{day}"
    data["briefing"].update(id=identity, category=category, date=day)
    for item in data["items"]:
        item.update(
            id=item["id"] + "-" + day, category=category, briefing_ids=[identity]
        )
    data["briefing"]["item_ids"] = [item["id"] for item in data["items"]]
    bundle = deserialize_bundle(json.dumps(data))
    PublicationStore(root / "publications").save(bundle)
    if status is not None:
        now = datetime(2026, 8, 28, tzinfo=timezone.utc)
        DeliveryStateStore(root / "deliveries").save(
            DeliveryState(
                schema_version=1,
                briefing_id=identity,
                sink=sink,
                status=status,
                attempt_count=1,
                first_attempted_at=now,
                last_attempted_at=now,
                delivered_at=now if status == "success" else None,
            )
        )
    return bundle


def fingerprint(root):
    return {
        str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


def test_large_briefing_reads_each_item_a_bounded_number_of_times(
    tmp_path, monkeypatch
):
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    template = data["items"][0]
    data["items"] = []
    for number in range(80):
        item = deepcopy(template)
        item["id"] = f"large-item-{number}"
        data["items"].append(item)
    data["briefing"]["item_ids"] = [item["id"] for item in data["items"]]
    bundle = deserialize_bundle(json.dumps(data))
    store = PublicationStore(tmp_path / "publications")
    store.save(bundle)
    queries = ReadOnlyQueries(tmp_path, visibility="generated")
    original = queries.store._read_item
    reads = 0

    def counted(path):
        nonlocal reads
        reads += 1
        return original(path)

    monkeypatch.setattr(queries.store, "_read_item", counted)
    assert queries.get_briefing(bundle.briefing.id)["body"] == bundle.briefing.body
    assert reads <= 3 * len(bundle.items)
    bundle.briefing.body = "Updated after the first request"
    store.save(bundle)
    assert queries.get_briefing(bundle.briefing.id)["body"] == bundle.briefing.body


def test_queries_are_read_only_and_filter_actual_delivery(tmp_path):
    root = tmp_path / "catalog"
    visible = seed(root)
    seed(root, day="2026-08-28", status=None)
    seed(root, day="2026-08-29", status="failed")
    seed(root, day="2026-08-30", sink="web")
    before = fingerprint(root)
    queries = ReadOnlyQueries(root)
    result = queries.list_briefings()
    assert [b["id"] for b in result["briefings"]] == [visible.briefing.id]
    assert queries.get_briefing(visible.briefing.id)["body"] == visible.briefing.body
    assert (
        queries.get_item(visible.briefing.id, visible.items[0].id)["item"]["title"]
        == visible.items[0].title
    )
    assert before == fingerprint(root)
    for day in ("2026-08-28", "2026-08-29", "2026-08-30"):
        with pytest.raises(QueryError, match="NOT_FOUND"):
            queries.get_briefing(f"papers-{day}")
    with pytest.raises(QueryError, match="INVALID_ARGUMENT"):
        queries.list_briefings(sink="web")


def test_date_category_and_stable_pagination(tmp_path):
    seed(tmp_path, day="2026-08-26")
    seed(tmp_path, day="2026-08-27", category="arxiv")
    seed(tmp_path, day="2026-08-28")
    queries = ReadOnlyQueries(tmp_path)
    first = queries.list_briefings(limit=1)
    assert first["briefings"][0]["date"] == "2026-08-28"
    second = queries.list_briefings(limit=1, cursor=first["next_cursor"])
    assert second["briefings"][0]["category"] == "arxiv"
    assert (
        len(
            queries.list_briefings(date_from="2026-08-27", categories=["papers"])[
                "briefings"
            ]
        )
        == 1
    )
    with pytest.raises(QueryError, match="INVALID_CURSOR"):
        queries.list_briefings(categories=["arxiv"], cursor=first["next_cursor"])
    seed(tmp_path, day="2026-08-29")
    with pytest.raises(QueryError, match="STALE_CURSOR"):
        queries.list_briefings(cursor=first["next_cursor"])


@pytest.mark.parametrize(
    "arguments",
    [
        {"date_from": "2026-02-30"},
        {"date_from": "20260827"},
        {"date_from": "2026-09-01", "date_to": "2026-08-01"},
        {"categories": ["weekly"]},
        {"limit": 0},
        {"limit": 101},
        {"cursor": "../../secret"},
        {"sink": "all"},
    ],
)
def test_invalid_inputs_are_rejected(tmp_path, arguments):
    with pytest.raises(QueryError):
        ReadOnlyQueries(tmp_path).list_briefings(**arguments)


def test_item_membership_and_briefing_paths(tmp_path):
    first = seed(tmp_path)
    other = seed(tmp_path, day="2026-08-28")
    queries = ReadOnlyQueries(tmp_path)
    with pytest.raises(QueryError, match="NOT_FOUND"):
        queries.get_item(first.briefing.id, other.items[0].id)
    with pytest.raises(QueryError, match="INVALID_ARGUMENT"):
        queries.get_briefing("../../.env")


def test_body_pagination_detects_changes(tmp_path):
    bundle = seed(tmp_path)
    queries = ReadOnlyQueries(tmp_path)
    one = queries.get_briefing(bundle.briefing.id, limit=30)
    two = queries.get_briefing(
        bundle.briefing.id, cursor=one["next_cursor"], limit=1000
    )
    assert one["body"] + two["body"] == bundle.briefing.body
    changed = deepcopy(bundle)
    changed.briefing.body += "\nNew published content."
    PublicationStore(tmp_path / "publications").save(changed)
    with pytest.raises(QueryError, match="STALE_CURSOR"):
        queries.get_briefing(bundle.briefing.id, cursor=one["next_cursor"])


def test_empty_root_is_not_created(tmp_path):
    root = tmp_path / "absent"
    assert ReadOnlyQueries(root).list_briefings()["briefings"] == []
    assert not root.exists()


def test_generated_mode_reads_without_fabricating_delivery(tmp_path):
    bundle = seed(tmp_path, status=None)
    before = fingerprint(tmp_path)
    queries = ReadOnlyQueries(tmp_path, visibility="generated")
    result = queries.list_briefings()
    assert result["briefings"][0]["id"] == bundle.briefing.id
    assert result["briefings"][0]["content_state"] == "generated"
    assert result["briefings"][0]["sink"] is None
    assert result["briefings"][0]["delivered_at"] is None
    assert queries.get_briefing(bundle.briefing.id)["content_state"] == "generated"
    assert (
        queries.get_item(bundle.briefing.id, bundle.items[0].id)["content_state"]
        == "generated"
    )
    assert fingerprint(tmp_path) == before
    assert not (tmp_path / "deliveries").exists()
    assert ReadOnlyQueries(tmp_path).list_briefings()["briefings"] == []
    with pytest.raises(QueryError, match="INVALID_ARGUMENT"):
        queries.list_briefings(sink="discord")


def test_invalid_visibility_is_not_silently_accepted(tmp_path):
    with pytest.raises(ValueError):
        ReadOnlyQueries(tmp_path, visibility="all")


def test_corrupt_state_is_sanitized(tmp_path):
    seed(tmp_path)
    path = tmp_path / "deliveries/discord/papers-2026-08-27.json"
    path.write_text("secret-private-path-content", encoding="utf-8")
    with pytest.raises(QueryError, match="CONTENT_UNAVAILABLE") as error:
        ReadOnlyQueries(tmp_path).list_briefings()
    assert str(tmp_path) not in str(error.value)
    assert "secret-private" not in str(error.value)


def test_symlinks_do_not_escape_data_root(tmp_path):
    seed(tmp_path)
    path = tmp_path / "publications/items/papers/escape.json"
    path.symlink_to(FIXTURE)
    with pytest.raises(QueryError, match="CONTENT_UNAVAILABLE"):
        ReadOnlyQueries(tmp_path).list_briefings()


def test_concurrent_changes_fail_closed(tmp_path, monkeypatch):
    seed(tmp_path)
    queries = ReadOnlyQueries(tmp_path)
    original = queries.store.list_briefings
    path = next((tmp_path / "publications/briefings").rglob("briefing.json"))

    def change(**kwargs):
        result = original(**kwargs)
        path.write_bytes(path.read_bytes() + b" ")
        return result

    monkeypatch.setattr(queries.store, "list_briefings", change)
    with pytest.raises(QueryError, match="CONTENT_CHANGED"):
        queries.list_briefings()


def test_unstable_inode_does_not_look_like_a_change(tmp_path, monkeypatch):
    """virtiofs 在容器内对同一文件 stat 会返回不同 st_ino，不能被当内容变化。"""
    seed(tmp_path)
    queries = ReadOnlyQueries(tmp_path)
    real_stat = Path.stat

    class _Stat:
        def __init__(self, real, ino):
            self.st_mode = real.st_mode
            self.st_ino = ino
            self.st_mtime_ns = real.st_mtime_ns
            self.st_size = real.st_size

    counter = iter(range(10_000))

    def unstable_stat(self, *args, **kwargs):
        real = real_stat(self, *args, **kwargs)
        if self.name == "briefing.json":
            return _Stat(real, next(counter))
        return real

    monkeypatch.setattr(Path, "stat", unstable_stat)
    assert queries.list_briefings()


# ---------------------------------------------------------------------------
# funding notices
# ---------------------------------------------------------------------------


def _funding_root(tmp_path, records):
    funding = tmp_path / "funding"
    funding.mkdir(parents=True)
    (funding / "funding_notices.json").write_text(
        json.dumps(records, ensure_ascii=False), encoding="utf-8"
    )
    return funding


def _notice(**over):
    record = {
        "title": "关于组织申报 2026 年度项目的通知",
        "source": "nsfc_tzsm",
        "notice_type": "申报指南",
        "deadline": "2026-08-28",
        "deadline_kind": "official",
        "summary": "申请人提交材料",
        "first_seen": "2026-08-20",
        "extracted_at": "2026-08-20",
        "extract_status": "ok",
    }
    record.update(over)
    return record


def test_funding_notices_are_typed_sorted_and_expired_are_hidden(tmp_path):
    base = "https://www.nsfc.gov.cn/publish/portal0/tab442/"
    funding = _funding_root(
        tmp_path,
        {
            base + "sooner": _notice(deadline="2026-08-28", summary="还有一天"),
            base + "later": _notice(deadline="2026-09-01", summary="还有五天"),
            base + "undated": _notice(deadline=None, deadline_kind=None),
            base + "expired": _notice(deadline="2026-08-01"),
        },
    )
    queries = ReadOnlyQueries(tmp_path, visibility="generated", funding_dir=funding)

    result = queries.list_funding_notices(as_of="2026-08-27")

    assert result["today"] == "2026-08-27"
    assert [row["url"].rsplit("/", 1)[-1] for row in result["notices"]] == [
        "sooner",
        "later",
        "undated",
    ]
    assert result["notices"][0]["days_left"] == 1
    assert result["notices"][1]["days_left"] == 5
    assert result["notices"][2]["days_left"] is None
    assert result["notices"][0]["notice_type"] == "申报指南"
    assert result["notices"][0]["extract_status"] == "ok"


def test_funding_filters_by_deadline_window_and_undated_switch(tmp_path):
    base = "https://www.nsfc.gov.cn/publish/portal0/tab442/"
    funding = _funding_root(
        tmp_path,
        {
            base + "sooner": _notice(deadline="2026-08-28"),
            base + "later": _notice(deadline="2026-09-20"),
            base + "undated": _notice(deadline=None, deadline_kind=None),
        },
    )
    queries = ReadOnlyQueries(tmp_path, visibility="generated", funding_dir=funding)

    within = queries.list_funding_notices(as_of="2026-08-27", deadline_within_days=2)
    undated = queries.list_funding_notices(as_of="2026-08-27", include_undated=False)

    assert [row["days_left"] for row in within["notices"]] == [1]
    assert [row["days_left"] for row in undated["notices"]] == [1, 24]


def test_a_stale_undated_notice_is_hidden_unless_expired_are_requested(tmp_path):
    """An undated guide is live only for its ageing window; otherwise every
    nightly consumer re-renders month-old notices as if they were current."""
    base = "https://www.nsfc.gov.cn/publish/portal0/tab442/"
    funding = _funding_root(
        tmp_path,
        {
            base
            + "stale": _notice(
                deadline=None, deadline_kind=None, published="2026-06-01"
            ),
            base
            + "recent": _notice(
                deadline=None, deadline_kind=None, published="2026-08-20"
            ),
        },
    )
    queries = ReadOnlyQueries(tmp_path, visibility="generated", funding_dir=funding)

    result = queries.list_funding_notices(as_of="2026-08-27")

    assert [row["url"].rsplit("/", 1)[-1] for row in result["notices"]] == ["recent"]
    assert result["notices"][0]["published"] == "2026-08-20"

    archived = queries.list_funding_notices(as_of="2026-08-27", include_expired=True)

    assert {row["url"].rsplit("/", 1)[-1] for row in archived["notices"]} == {
        "stale",
        "recent",
    }


def test_funding_tool_is_not_exposed_in_delivered_mode(tmp_path):
    funding = _funding_root(tmp_path, {})
    queries = ReadOnlyQueries(tmp_path, funding_dir=funding)

    with pytest.raises(QueryError, match="NOT_FOUND"):
        queries.list_funding_notices(as_of="2026-08-27")


def test_a_missing_funding_ledger_is_not_an_empty_list(tmp_path):
    queries = ReadOnlyQueries(
        tmp_path, visibility="generated", funding_dir=tmp_path / "funding"
    )

    with pytest.raises(QueryError, match="CONTENT_UNAVAILABLE"):
        queries.list_funding_notices(as_of="2026-08-27")


# ---------------------------------------------------------------------------
# Conference statistics mirror queries
# ---------------------------------------------------------------------------
_CONF_MAIN = "https://openreview.net/group?id=NeurIPS.cc/2026/Conference"


def _conf_author(institution=None):
    author = {"fullname": "Some Author"}
    if institution is not None:
        author["institution"] = institution
    return author


def _conf_record(forum_id, title, *, topic="Vision->Generative", authors=None):
    return {
        "name": title,
        "decision": "Accept (poster)",
        "eventtype": "Poster",
        "sourceurl": _CONF_MAIN,
        "topic": topic,
        "paper_url": f"https://openreview.net/forum?id={forum_id}",
        "authors": authors or [_conf_author("Tsinghua University")],
    }


def _conference_queries(tmp_path):
    from conference_institutions import load_alias_table
    from conference_program import normalize_program
    from conference_stats import build_snapshot, export_readonly_mirror
    from conference_store import ConferenceStore

    alias_payload = {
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
    alias_path = tmp_path / "aliases.json"
    alias_path.write_text(json.dumps(alias_payload), encoding="utf-8")
    table = load_alias_table(alias_path)
    store = ConferenceStore(tmp_path / "conference-source.sqlite3")
    specs = [
        (
            "openreview_neurips_2026",
            "2026-12-15",
            10_000,
            [
                _conf_record(
                    "p1",
                    "Paper One",
                    authors=[_conf_author("Tsinghua University"), _conf_author()],
                ),
                _conf_record(
                    "p2",
                    "Paper Two",
                    authors=[_conf_author("THU"), _conf_author("Some Unknown Lab")],
                ),
                _conf_record(
                    "p3",
                    "Paper Three",
                    topic=None,
                    authors=[
                        _conf_author("Google Research"),
                        _conf_author("Inria, Ecole Normale Superieure"),
                    ],
                ),
            ],
        ),
        (
            "openreview_icml_2026",
            "2026-12-14",
            20_000,
            [_conf_record("old-1", "Old Paper")],
        ),
    ]
    for source, date_value, created_ms, records in specs:
        stats_cfg = {
            "enabled": True,
            "provider": "virtual_program_json",
            "program_url": "https://neurips.cc/static/virtual/data/feed.json",
            "main_tracks": [_CONF_MAIN],
            "accepted_prefix": "Accept",
            "field_source": "topic",
        }
        program = normalize_program({"results": records}, stats_cfg)
        program["feed_sha256"] = source.encode().hex()[:64].ljust(64, "0")
        source_cfg = {
            "name": source,
            "display_name": source,
            "stats": stats_cfg,
        }
        built = build_snapshot(
            program,
            source_cfg,
            table,
            snapshot_date=date_value,
            now_ms=created_ms,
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
    store.close()
    stats_dir = tmp_path / "root" / "conference" / "stats"
    export_readonly_mirror(
        tmp_path / "conference-source.sqlite3",
        stats_dir / "conference_stats.sqlite3",
    )
    return ReadOnlyQueries(
        tmp_path / "root",
        visibility="generated",
        conference_stats_dir=stats_dir,
        conference_source_cfgs=_CONFERENCE_SOURCE_CFGS,
    )


def _conference_queries_with_new_stats_sources(tmp_path):
    from conference_institutions import load_alias_table
    from conference_program import normalize_program
    from conference_stats import build_snapshot, export_readonly_mirror
    from conference_store import ConferenceStore

    _conference_queries(tmp_path)
    table = load_alias_table(tmp_path / "aliases.json")
    store = ConferenceStore(tmp_path / "conference-source.sqlite3")
    specs = [
        (
            "iclr_2026_stats",
            "ICLR 2026",
            "2026-12-16",
            30_000,
            [
                _conf_record(
                    "ip1",
                    "ICLR Paper One",
                    topic="Vision->Generative",
                    authors=[_conf_author("Tsinghua University")],
                ),
                _conf_record(
                    "ip2",
                    "ICLR Paper Two",
                    topic="Vision->Image Generation",
                    authors=[_conf_author("THU"), _conf_author()],
                ),
            ],
        ),
        (
            "icml_2026_stats",
            "ICML 2026",
            "2026-12-14",
            40_000,
            [
                _conf_record(
                    "mp1",
                    "ICML Paper",
                    topic="Language->LLM",
                    authors=[_conf_author("Google Research")],
                )
            ],
        ),
    ]
    for source, display_name, date_value, created_ms, records in specs:
        stats_cfg = {
            "enabled": True,
            "provider": "virtual_program_json",
            "program_url": "https://example.org/conference-feed.json",
            "main_tracks": [_CONF_MAIN],
            "accepted_prefix": "Accept",
            "field_source": "topic",
        }
        program = normalize_program({"results": records}, stats_cfg)
        program["feed_sha256"] = source.encode().hex()[:64].ljust(64, "0")
        source_cfg = {
            "name": source,
            "display_name": display_name,
            "stats": stats_cfg,
        }
        built = build_snapshot(
            program,
            source_cfg,
            table,
            snapshot_date=date_value,
            now_ms=created_ms,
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
    store.close()
    stats_dir = tmp_path / "root" / "conference" / "stats"
    export_readonly_mirror(
        tmp_path / "conference-source.sqlite3",
        stats_dir / "conference_stats.sqlite3",
    )
    return ReadOnlyQueries(
        tmp_path / "root",
        visibility="generated",
        conference_stats_dir=stats_dir,
        conference_source_cfgs=_CONFERENCE_SOURCE_CFGS,
    )


def _assert_no_author_or_local_path(value, tmp_path):
    raw = json.dumps(value, ensure_ascii=False)
    assert "Some Author" not in raw
    assert str(tmp_path) not in raw


def test_conference_queries_default_to_the_latest_single_snapshot(tmp_path):
    queries = _conference_queries(tmp_path)

    overview = queries.conference_overview()
    assert overview["source"] == "openreview_neurips_2026"
    assert overview["snapshot_date"] == "2026-12-15"
    assert overview["track"] == "main"
    assert overview["denominator_papers"] == 3
    assert overview["canonical_institution_count"] == 4
    assert overview["topic_missing_papers"] == 1
    assert overview["delta"]["first_snapshot"] is True
    _assert_no_author_or_local_path(overview, tmp_path)

    icml = queries.conference_overview(source="openreview_icml_2026")
    assert icml["source"] == "openreview_icml_2026"
    assert icml["denominator_papers"] == 1
    by_date = queries.conference_overview(snapshot_date="2026-12-14")
    assert by_date["source"] == "openreview_icml_2026"

    with pytest.raises(QueryError, match="NOT_FOUND"):
        queries.conference_overview(source="missing")
    with pytest.raises(QueryError, match="INVALID_ARGUMENT"):
        queries.conference_overview(snapshot_date="not-a-date")


def test_conference_queries_new_stats_sources_are_isolated_and_keep_defaults(tmp_path):
    queries = _conference_queries_with_new_stats_sources(tmp_path)

    default = queries.conference_overview()
    assert default["source"] == "openreview_neurips_2026"
    assert default["snapshot_date"] == "2026-12-15"
    assert default["denominator_papers"] == 3
    assert (
        queries.conference_overview(snapshot_date="2026-12-14")["source"]
        == "icml_2026_stats"
    )

    neurips = queries.conference_overview(source="openreview_neurips_2026")
    assert neurips["source"] == "openreview_neurips_2026"
    assert neurips["denominator_papers"] == 3
    icml = queries.conference_overview(source="icml_2026_stats")
    assert icml["source"] == "icml_2026_stats"
    assert icml["snapshot_date"] == "2026-12-14"
    assert icml["denominator_papers"] == 1

    iclr_institutions = queries.list_conference_institutions(source="iclr_2026_stats")
    assert {row["institution"] for row in iclr_institutions["institutions"]} == {
        "Tsinghua University"
    }
    icml_institutions = queries.list_conference_institutions(source="icml_2026_stats")
    assert [row["institution"] for row in icml_institutions["institutions"]] == [
        "Google"
    ]
    iclr_fields = queries.list_conference_fields(source="iclr_2026_stats")
    assert {row["field"] for row in iclr_fields["fields"]} == {
        "Vision->Generative",
        "Vision->Image Generation",
    }
    icml_fields = queries.list_conference_fields(source="icml_2026_stats")
    assert [row["field"] for row in icml_fields["fields"]] == ["Language->LLM"]

    iclr_papers = queries.search_conference_papers(source="iclr_2026_stats")
    assert iclr_papers["total"] == 2
    assert {paper["paper_id"] for paper in iclr_papers["papers"]} == {"ip1", "ip2"}
    assert (
        queries.search_conference_papers(source="iclr_2026_stats", query="ICML Paper")[
            "total"
        ]
        == 0
    )
    assert (
        queries.search_conference_papers(source="icml_2026_stats", query="ICLR Paper")[
            "total"
        ]
        == 0
    )
    icml_papers = queries.search_conference_papers(source="icml_2026_stats")
    assert [paper["paper_id"] for paper in icml_papers["papers"]] == ["mp1"]

    first = queries.search_conference_papers(source="iclr_2026_stats", limit=1)
    assert first["next_cursor"]
    second = queries.search_conference_papers(
        source="iclr_2026_stats", limit=1, cursor=first["next_cursor"]
    )
    assert len(second["papers"]) == 1
    assert second["papers"][0]["paper_id"] != first["papers"][0]["paper_id"]
    with pytest.raises(QueryError, match="INVALID_CURSOR"):
        queries.search_conference_papers(
            source="icml_2026_stats", limit=1, cursor=first["next_cursor"]
        )

    _assert_no_author_or_local_path(
        [
            default,
            neurips,
            icml,
            iclr_institutions,
            icml_institutions,
            iclr_fields,
            icml_fields,
            iclr_papers,
            icml_papers,
            second,
        ],
        tmp_path,
    )


def test_conference_explicit_source_still_works_without_event_dates(tmp_path):
    _conference_queries(tmp_path)
    root = tmp_path / "root"
    stats_dir = root / "conference" / "stats"
    queries = ReadOnlyQueries(
        root,
        visibility="generated",
        conference_stats_dir=stats_dir,
        conference_source_cfgs={},
    )

    explicit = queries.conference_overview(source="openreview_neurips_2026")
    assert explicit["source"] == "openreview_neurips_2026"
    with pytest.raises(QueryError, match="NOT_FOUND"):
        queries.conference_overview()


def test_mcp_conference_config_loads_without_scripts_on_sys_path():
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parent.parent
    code = (
        "import sys\n"
        "sys.path = [p for p in sys.path if p not in ('', 'scripts')]\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "from scripts.mcp_queries import ReadOnlyQueries\n"
        "queries = ReadOnlyQueries('/tmp/nonexistent')\n"
        "cfgs = queries._conference_source_configs()\n"
        "assert {'openreview_neurips_2026', 'iclr_2026_stats', 'icml_2026_stats'} <= set(cfgs)\n"
        "assert cfgs['openreview_neurips_2026']['stats']['event_start'] == '2026-12-06'\n"
    )
    subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )


def test_conference_queries_institutions_fields_and_paper_search(tmp_path):
    queries = _conference_queries(tmp_path)

    institutions = queries.list_conference_institutions()
    assert [row["institution"] for row in institutions["institutions"][:2]] == [
        "Tsinghua University",
        "Google",
    ]
    assert institutions["total"] == 4
    assert all(not row["unmapped"] for row in institutions["institutions"])
    unmapped = queries.list_conference_institutions(unmapped=True)
    assert [row["institution"] for row in unmapped["institutions"]] == [
        "Some Unknown Lab"
    ]
    assert unmapped["institutions"][0]["unmapped"] is True
    filtered = queries.list_conference_institutions(field="Vision->Generative")
    assert {row["institution"] for row in filtered["institutions"]} == {
        "Tsinghua University"
    }
    with pytest.raises(QueryError, match="INVALID_ARGUMENT"):
        queries.list_conference_institutions(unmapped="yes")

    detail = queries.get_conference_institution("Tsinghua University")
    assert detail["institution"]["papers"] == 2
    assert detail["fields"] == [{"field": "Vision->Generative", "papers": 2}]
    assert [paper["title"] for paper in detail["papers"]] == [
        "Paper One",
        "Paper Two",
    ]
    with pytest.raises(QueryError, match="NOT_FOUND"):
        queries.get_conference_institution("Some Unknown Lab")
    limited = queries.get_conference_institution("Tsinghua University", limit=1)
    assert len(limited["papers"]) == 1

    fields = queries.list_conference_fields(query="Vision")
    assert [row["field"] for row in fields["fields"]] == ["Vision->Generative"]
    field_detail = queries.get_conference_field("Vision->Generative")
    assert field_detail["field"]["papers"] == 2
    assert [row["institution"] for row in field_detail["institutions"]] == [
        "Tsinghua University"
    ]
    assert len(field_detail["papers"]) == 2
    with pytest.raises(QueryError, match="NOT_FOUND"):
        queries.get_conference_field("Missing Field")

    by_field = queries.search_conference_papers(field="Vision->Generative")
    assert by_field["total"] == 2
    by_institution = queries.search_conference_papers(institution="Inria")
    assert [paper["paper_id"] for paper in by_institution["papers"]] == ["p3"]
    assert {
        entry["institution"] for entry in by_institution["papers"][0]["institutions"]
    } == {"Google", "Inria", "Ecole Normale Superieure"}
    raw = queries.search_conference_papers(institution="Some Unknown Lab")
    assert [paper["paper_id"] for paper in raw["papers"]] == ["p2"]
    assert raw["papers"][0]["institutions"][0]["unmapped"] is True
    oral = queries.search_conference_papers(presentation="oral")
    assert oral["total"] == 0
    title = queries.search_conference_papers(query="two")
    assert [paper["paper_id"] for paper in title["papers"]] == ["p2"]

    first = queries.search_conference_papers(limit=1)
    assert first["total"] == 3 and len(first["papers"]) == 1
    assert first["next_cursor"]
    second = queries.search_conference_papers(limit=1, cursor=first["next_cursor"])
    assert len(second["papers"]) == 1
    assert {first["papers"][0]["paper_id"], second["papers"][0]["paper_id"]} == {
        "p1",
        "p2",
    }
    _assert_no_author_or_local_path(
        [institutions, unmapped, filtered, detail, fields, field_detail, by_field],
        tmp_path,
    )


def test_conference_queries_require_generated_mode_and_a_regular_mirror(tmp_path):
    stats_dir = tmp_path / "root" / "conference" / "stats"
    stats_dir.mkdir(parents=True)
    real = stats_dir / "conference_stats.sqlite3"
    real.write_bytes(b"")
    delivered = ReadOnlyQueries(
        tmp_path / "root", visibility="delivered", conference_stats_dir=stats_dir
    )
    with pytest.raises(QueryError, match="NOT_FOUND"):
        delivered.conference_overview()

    missing = ReadOnlyQueries(
        tmp_path / "root",
        visibility="generated",
        conference_stats_dir=tmp_path / "absent",
    )
    with pytest.raises(QueryError, match="CONTENT_UNAVAILABLE"):
        missing.conference_overview()

    linked_dir = tmp_path / "linked"
    linked_dir.mkdir()
    (linked_dir / "conference_stats.sqlite3").symlink_to(real)
    linked = ReadOnlyQueries(
        tmp_path / "root",
        visibility="generated",
        conference_stats_dir=linked_dir,
    )
    with pytest.raises(QueryError, match="CONTENT_UNAVAILABLE"):
        linked.conference_overview()


def test_mirror_replacement_changes_the_consistency_signature(tmp_path):
    import os

    queries = _conference_queries(tmp_path)
    mirror = tmp_path / "root" / "conference" / "stats" / "conference_stats.sqlite3"
    before = queries._signature()
    stat_result = mirror.stat()
    os.utime(
        mirror,
        ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1_000_000),
    )

    assert queries._signature() != before


def test_conference_queries_reject_a_symlinked_stats_directory(tmp_path):
    real_dir = tmp_path / "real-stats"
    real_dir.mkdir()
    (real_dir / "conference_stats.sqlite3").write_bytes(b"")
    linked_dir = tmp_path / "stats-link"
    linked_dir.symlink_to(real_dir)
    queries = ReadOnlyQueries(
        tmp_path / "root",
        visibility="generated",
        conference_stats_dir=linked_dir,
    )

    with pytest.raises(QueryError, match="CONTENT_UNAVAILABLE"):
        queries.conference_overview()


def test_conference_overview_bounds_the_field_payload(tmp_path):
    queries = _conference_queries(tmp_path)
    mirror = tmp_path / "root" / "conference" / "stats" / "conference_stats.sqlite3"
    connection = sqlite3.connect(str(mirror))
    try:
        snapshot_id = connection.execute(
            "SELECT snapshot_id FROM archive_snapshots WHERE snapshot_date = ?",
            ("2026-12-15",),
        ).fetchone()[0]
        connection.executemany(
            "INSERT INTO archive_fields (snapshot_id, field, field_group, papers) "
            "VALUES (?, ?, 'Extra group', 1)",
            [(snapshot_id, f"Extra field {number:03d}") for number in range(250)],
        )
        connection.commit()
    finally:
        connection.close()

    overview = queries.conference_overview()

    assert overview["field_count"] >= 250
    assert len(overview["fields"]) == 200


def test_conference_field_query_is_unicode_case_insensitive(tmp_path):
    queries = _conference_queries(tmp_path)
    mirror = tmp_path / "root" / "conference" / "stats" / "conference_stats.sqlite3"
    connection = sqlite3.connect(str(mirror))
    try:
        snapshot_id = connection.execute(
            "SELECT snapshot_id FROM archive_snapshots WHERE snapshot_date = ?",
            ("2026-12-15",),
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO archive_fields (snapshot_id, field, field_group, papers) "
            "VALUES (?, 'École Normale', 'Éducation', 1)",
            (snapshot_id,),
        )
        connection.commit()
    finally:
        connection.close()

    result = queries.list_conference_fields(query="école")

    assert result["total"] == 1
    assert result["fields"][0]["field"] == "École Normale"
