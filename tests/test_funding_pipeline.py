"""The funding pipeline: ledger rows -> canonical items -> daily briefing.

The ledger is the durable record; the canonical bundle is what MCP and the web
publisher read.  These tests pin the contract between the two.
"""

from __future__ import annotations

import datetime

import pytest

from funding_pipeline import (
    build_item_results,
    collect_items,
    prepare_run,
    render_new_lines,
)

TODAY = datetime.date(2026, 12, 1)
URL = "https://www.nsfc.gov.cn/publish/portal0/tab442/info123.htm"


def _record(**over) -> dict:
    record = {
        "title": "关于组织申报 2026 年度项目的通知",
        "source": "国家自然科学基金委 - 通知声明",
        "notice_type": "申报指南",
        "deadline": "2026-12-20",
        "deadline_kind": "official",
        "summary": "申请人需在 12 月 20 日前完成系统提交。",
        "first_seen": "2026-11-25",
        "extracted_at": "2026-11-25",
        "extract_status": "ok",
    }
    record.update(over)
    return record


def test_each_live_notice_becomes_one_canonical_item():
    ledger = {URL: _record()}

    results = build_item_results(ledger, TODAY)

    assert len(results) == 1
    result = results[0]
    assert result.source_name == "funding"
    assert result.raw_item == {
        "url": URL,
        "title": "关于组织申报 2026 年度项目的通知",
    }
    assert result.summary == "申请人需在 12 月 20 日前完成系统提交。"
    assert result.tags == ["申报指南"]
    assert result.retrieved_at.tzinfo is not None


def test_a_failed_extraction_still_yields_a_non_empty_summary():
    ledger = {
        URL: _record(
            summary="",
            deadline=None,
            deadline_kind=None,
            extract_status="failed",
        )
    }

    results = build_item_results(ledger, TODAY)

    assert results[0].summary == "未提取摘要，请查看原文。"


def test_a_stale_undated_notice_is_not_a_canonical_item():
    ledger = {URL: _record(deadline=None, deadline_kind=None, published="2026-09-30")}

    assert build_item_results(ledger, TODAY) == []


def test_a_stale_undated_notice_is_not_rendered_into_the_briefing():
    ledger = {
        URL: _record(
            deadline=None,
            deadline_kind=None,
            published="2026-09-30",
            title="已过期但无截止日的旧指南",
        )
    }

    run = prepare_run(ledger, [], TODAY, extract=lambda body: {})

    assert "已过期但无截止日的旧指南" not in run.full_markdown


def test_collect_items_backfills_published_without_calling_the_model():
    """The feed still lists the notice; its date must reach the ledger even when
    the record was extracted before the date was stored."""
    ledger = {URL: _record(deadline=None, deadline_kind=None)}
    items = [
        {
            "url": URL,
            "title": "关于组织申报 2026 年度项目的通知",
            "content": "正文",
            "source": "国家自然科学基金委",
            "date": "2026-09-30",
        }
    ]

    def extract(body):
        raise AssertionError("an already-extracted notice must not be re-extracted")

    updated, made, new_urls = collect_items(
        ledger, items, TODAY, extract=extract, max_extractions=20
    )

    assert updated[URL]["published"] == "2026-09-30"
    assert made == 0
    assert new_urls == []


def test_backfill_matches_a_feed_url_after_canonicalisation():
    """Analytics parameters and fragments are not identity; the ledger key is
    canonical, so the feed item must be canonicalised before the lookup."""
    ledger = {URL: _record(deadline=None, deadline_kind=None)}
    items = [
        {
            "url": URL + "?utm_source=rss#top",
            "title": "关于组织申报 2026 年度项目的通知",
            "content": "正文",
            "source": "国家自然科学基金委",
            "date": "2026-09-30",
        }
    ]

    def extract(body):
        raise AssertionError("an already-extracted notice must not be re-extracted")

    updated, made, _ = collect_items(ledger, items, TODAY, extract=extract)

    assert updated[URL]["published"] == "2026-09-30"
    assert made == 0


def test_same_day_rerun_renders_only_the_new_notice_lines():
    known_url = URL
    new_url = "https://www.nsfc.gov.cn/publish/portal0/tab442/info456.htm"
    ledger = {
        known_url: _record(),
        new_url: _record(title="同日新增通知", first_seen="2026-12-01"),
    }

    lines = render_new_lines(ledger, [new_url], TODAY)

    assert new_url in lines
    assert known_url not in lines
    assert "同日新增通知" in lines


def test_failed_notices_are_retried_by_the_pipeline():
    ledger = {
        URL: _record(
            summary="",
            deadline=None,
            deadline_kind=None,
            extract_status="failed",
            extract_attempts=1,
        )
    }
    items = [
        {
            "url": URL,
            "title": "关于组织申报 2026 年度项目的通知",
            "content": "正文",
            "source": "国家自然科学基金委",
            "date": "2026-11-25",
        }
    ]
    calls = []

    def extract(body):
        calls.append(body)
        return _record(extract_status="ok")

    updated, made, new_urls = collect_items(
        ledger, items, TODAY, extract=extract, max_extractions=20
    )

    assert made == 1
    assert calls == ["正文"]
    assert updated[URL]["deadline"] == "2026-12-20"
    assert updated[URL]["extract_status"] == "ok"
    assert new_urls == []


def test_health_warnings_appear_in_the_briefing_body():
    ledger = {URL: _record()}
    health = {
        "nsfc_tzsm": {
            "consecutive_zero_days": 3,
            "last_zero_date": "2026-12-01",
        }
    }

    run = prepare_run(ledger, [], TODAY, health_state=health)

    assert "疑似失效" in run.full_markdown
    assert "nsfc_tzsm" in run.full_markdown
    assert URL in run.full_markdown
    assert run.results[0].raw_item["url"] == URL


def test_run_pipeline_funding_writes_the_briefing_and_a_canonical_run(
    monkeypatch, tmp_path
):
    import paths
    import run_pipelines as rp
    from datasource import Item

    monkeypatch.setattr(paths, "FUNDING_DIR", tmp_path / "funding")
    monkeypatch.setattr(rp, "BRIEFINGS_DIR", tmp_path / "briefings")
    monkeypatch.setattr(rp, "DATE", "2026-12-01")
    monkeypatch.setattr(rp, "SOURCE_FILTER", {"nsfc_tzsm"})
    (tmp_path / "funding").mkdir()
    (tmp_path / "funding" / "source_health.json").write_text(
        '{"stale_source": {"consecutive_zero_days": 9},'
        ' "most_tztg": {"consecutive_zero_days": 2}}',
        encoding="utf-8",
    )

    cfg = {
        "sources": [
            {
                "name": "nsfc_tzsm",
                "display_name": "国家自然科学基金委",
                "category": "funding",
                "type": "rss",
                "enabled": True,
                "lookback_hours": 720,
                "prompt_template": "funding_notice",
            },
            {
                "name": "most_tztg",
                "display_name": "科技部",
                "category": "funding",
                "type": "rss",
                "enabled": True,
                "lookback_hours": 720,
                "prompt_template": "funding_notice",
            },
        ]
    }
    monkeypatch.setattr(rp, "_load_sources", lambda: (cfg, {}, {}))

    class FakeDS:
        name = "nsfc_tzsm"
        display_name = "国家自然科学基金委"
        category = "funding"
        lookback_hours = 720

        def fetch(self):
            return [
                Item(
                    title="关于组织申报 2026 年度项目的通知",
                    date="2026-11-30",
                    url="https://www.nsfc.gov.cn/publish/portal0/tab442/info123.htm",
                    content="申请人请于 2026 年 12 月 20 日前提交。",
                )
            ]

    class FakeDB:
        row_factory = None

        def close(self):
            pass

    monkeypatch.setattr(
        rp.DataSource, "create", staticmethod(lambda *a, **kw: FakeDS())
    )
    monkeypatch.setattr(rp, "_ensure_rss_subscriptions", lambda *a, **kw: [])
    monkeypatch.setattr(rp, "build_feed_url_map", lambda db: ({}, {}))
    monkeypatch.setattr(rp.sqlite3, "connect", lambda *a, **kw: FakeDB())
    monkeypatch.setattr(rp, "_published_item_ids", lambda category: set())

    finalized = []
    monkeypatch.setattr(
        rp,
        "_finalize_category_publication",
        lambda category, collector: finalized.append((category, collector)),
    )

    import funding_notice

    def fake_extract(body, **kw):
        return {
            "notice_type": "申报指南",
            "deadline": "2026-12-20",
            "deadline_kind": "official",
            "summary": "申请人提交材料",
            "extract_status": "ok",
        }

    monkeypatch.setattr(funding_notice, "extract_notice", fake_extract)

    saved = rp.run_pipeline_funding()

    briefing = tmp_path / "briefings" / "funding" / "funding_briefing_2026-12-01.md"
    ledger_path = tmp_path / "funding" / "funding_notices.json"
    assert saved == 1
    assert briefing.is_file()
    assert "关于组织申报 2026 年度项目的通知" in briefing.read_text(encoding="utf-8")
    assert ledger_path.is_file()
    assert finalized and finalized[0][0] == "funding"
    assert len(finalized[0][1].results) == 1
    saved_health = (tmp_path / "funding" / "source_health.json").read_text(
        encoding="utf-8"
    )
    assert "stale_source" not in saved_health
    assert "most_tztg" in saved_health
    assert "nsfc_tzsm" in saved_health


def test_collect_items_rejects_an_invalid_extraction_cap():
    with pytest.raises(ValueError):
        collect_items({}, [], TODAY, max_extractions=0)
    with pytest.raises(ValueError):
        collect_items({}, [], TODAY, max_extractions=True)


def test_retrieved_at_falls_back_to_today_for_a_missing_first_seen():
    ledger = {URL: _record(first_seen="not-a-date")}

    results = build_item_results(ledger, TODAY)

    assert results[0].retrieved_at.date() == TODAY


def test_run_pipeline_funding_records_a_fetch_failure(monkeypatch, tmp_path):
    import json

    import paths
    import run_pipelines as rp

    monkeypatch.setattr(paths, "FUNDING_DIR", tmp_path / "funding")
    monkeypatch.setattr(rp, "BRIEFINGS_DIR", tmp_path / "briefings")
    monkeypatch.setattr(rp, "DATE", "2026-12-01")

    cfg = {
        "sources": [
            {
                "name": "nsfc_tzsm",
                "category": "funding",
                "type": "rss",
                "enabled": True,
            }
        ]
    }
    monkeypatch.setattr(rp, "_load_sources", lambda: (cfg, {}, {}))

    class BrokenDS:
        name = "nsfc_tzsm"
        category = "funding"
        lookback_hours = 720

        def fetch(self):
            raise RuntimeError("feed unavailable")

    class FakeDB:
        row_factory = None

        def close(self):
            pass

    monkeypatch.setattr(
        rp.DataSource, "create", staticmethod(lambda *a, **kw: BrokenDS())
    )
    monkeypatch.setattr(rp, "_ensure_rss_subscriptions", lambda *a, **kw: [])
    monkeypatch.setattr(rp, "build_feed_url_map", lambda db: ({}, {}))
    monkeypatch.setattr(rp.sqlite3, "connect", lambda *a, **kw: FakeDB())
    monkeypatch.setattr(rp, "_published_item_ids", lambda category: set())
    monkeypatch.setattr(
        rp, "_finalize_category_publication", lambda category, collector: None
    )

    with pytest.raises(RuntimeError, match="funding sources failed"):
        rp.run_pipeline_funding()

    health = json.loads(
        (tmp_path / "funding" / "source_health.json").read_text(encoding="utf-8")
    )
    assert health["nsfc_tzsm"]["consecutive_failures"] == 1


def test_opening_the_fresh_rss_db_records_a_source_failure(monkeypatch):
    import run_pipelines as rp

    cfg = {
        "sources": [
            {"name": "nsfc_tzsm", "category": "funding", "type": "rss", "enabled": True}
        ]
    }

    def broken_connect(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(rp.sqlite3, "connect", broken_connect)

    db, _full_map, _base_map, failures, health = rp._funding_open_freshrss(
        cfg, cfg["sources"], {}
    )

    assert db is None
    assert failures
    assert health["nsfc_tzsm"]["consecutive_failures"] == 1


def test_warnings_append_to_a_markdown_without_a_newline():
    from funding_pipeline import _insert_warnings

    assert _insert_warnings("heading", "warn") == "heading\n\nwarn\n"
    assert _insert_warnings("heading", "") == "heading"


def test_a_detail_fetch_failure_is_marked_for_retry():
    ledger = {
        URL: _record(
            summary="",
            deadline=None,
            deadline_kind=None,
            extract_status="skipped",
            extract_attempts=0,
        )
    }

    run = prepare_run(ledger, [], TODAY, detail_failures=[URL])

    assert run.ledger[URL]["extract_status"] == "failed"
    assert run.ledger[URL]["extract_attempts"] == 1
    assert run.ledger[URL]["extract_error"] == "detail_fetch"


def test_extraction_is_capped_per_run():
    items = [
        {
            "url": f"https://www.nsfc.gov.cn/publish/portal0/tab442/info{i:03d}.htm",
            "title": f"通知 {i}",
            "content": "正文",
            "source": "国家自然科学基金委",
            "date": "2026-11-30",
        }
        for i in range(25)
    ]
    calls = []

    def extract(body):
        calls.append(body)
        return _record()

    ledger, made, new_urls = collect_items(
        {}, items, TODAY, extract=extract, max_extractions=20
    )

    assert made == 20
    assert len(calls) == 20
    assert len(ledger) == 20
    assert len(new_urls) == 20
    assert len(set(new_urls)) == 20


LOGIN_URL = (
    "https://sso.dlut.edu.cn/cas/login?service=http%3A%2F%2F202.118.69.24"
    "%2FuserAction%21do_casLogin.action"
)


def test_a_login_url_never_enters_the_ledger():
    def extract(body):
        raise AssertionError("a login URL must not reach the model")

    items = [
        {
            "url": LOGIN_URL,
            "title": "关于组织申报 2026 年大连市科技创新基金科技惠民项目的通知",
            "content": "正文",
            "source": "dlut_scidep",
            "date": "2026-12-01",
        }
    ]

    ledger, made, new_urls = collect_items({}, items, TODAY, extract=extract)

    assert ledger == {}
    assert made == 0
    assert new_urls == []


def test_login_records_are_dropped_from_the_ledger():
    ledger = {
        LOGIN_URL: _record(title="登录后可见", deadline=None),
        URL: _record(),
    }

    run = prepare_run(ledger, [], TODAY)

    assert LOGIN_URL not in run.ledger
    assert URL in run.ledger
    assert run.dropped_login_urls == (LOGIN_URL,)
    assert "cas/login" not in run.full_markdown


def test_a_login_link_is_skipped_before_the_detail_fetch(monkeypatch):
    from types import SimpleNamespace

    import run_pipelines as rp

    notice_url = "http://scidep.dlut.edu.cn/content.jsp?wbnewsid=1"

    class _Source:
        def fetch(self):
            return [
                SimpleNamespace(
                    url=LOGIN_URL, title="登录", date="2026-12-01", content=""
                ),
                SimpleNamespace(
                    url=notice_url, title="通知", date="2026-12-01", content=""
                ),
            ]

    monkeypatch.setattr(rp.DataSource, "create", lambda *args, **kwargs: _Source())
    fetched = []
    monkeypatch.setattr(
        rp, "fetch_detail_text", lambda url: fetched.append(url) or "正文"
    )

    items, failure, detail_failures = rp._funding_fetch_source(
        {"name": "dlut_scidep", "fetch_detail": True}, {}, None, {}, {}, {}
    )

    assert failure is None
    assert detail_failures == []
    assert fetched == [notice_url]
    assert [item["url"] for item in items] == [notice_url]
