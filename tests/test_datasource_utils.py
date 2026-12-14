"""Tests for pure helpers in ``scripts/datasource.py``."""

from __future__ import annotations

import sqlite3

import pytest


def test_strip_html_removes_script_and_style():
    from datasource import strip_html

    text = (
        "<p>Hello</p><script>alert('x')</script>"
        "<style>body{color:red}</style>"
        "<p>World &amp; friends</p>"
    )
    out = strip_html(text)
    assert "alert" not in out
    assert "color:red" not in out
    assert "Hello" in out
    assert "World & friends" in out


def test_strip_html_collapses_whitespace_and_br():
    from datasource import strip_html

    out = strip_html("foo<br/>bar<br/>baz\n\n\n\nqux")
    assert "foo" in out and "bar" in out and "qux" in out
    assert "\n\n\n" not in out


def test_fetch_detail_text_extracts_the_article_body(fake_requests):
    from conftest import read_fixture
    from datasource import fetch_detail_text

    url = "http://scidep.dlut.edu.cn/info/1025/78113.htm"
    fake_requests.register(
        url, fake_requests.Response(text=read_fixture("gov/detail_dlut.html"))
    )

    text = fetch_detail_text(url)

    assert "2026 年 11 月 11日" in text
    assert "乡村振兴" in text
    # Navigation outside the article body must not become model input.
    assert "科研系统" not in text
    assert "成果转化平台" not in text


def test_fetch_detail_text_refuses_a_page_without_the_article_container(
    fake_requests,
):
    from datasource import fetch_detail_text

    url = "http://scidep.dlut.edu.cn/info/1025/1.htm"
    fake_requests.register(
        url,
        fake_requests.Response(text="<html><body>导航 2026-01-01</body></html>"),
    )

    with pytest.raises(ValueError):
        fetch_detail_text(url)


def test_fetch_detail_text_rejects_a_login_page(fake_requests):
    from datasource import fetch_detail_text

    url = "http://scidep.dlut.edu.cn/info/1025/2.htm"
    fake_requests.register(
        url,
        fake_requests.Response(
            text="<html><body>统一身份认证</body></html>",
            url="https://sso.dlut.edu.cn/cas/login?service=x",
        ),
    )

    with pytest.raises(ValueError, match="login"):
        fetch_detail_text(url)


def test_fetch_detail_text_caps_the_body(monkeypatch):
    from conftest import read_fixture
    import datasource

    url = "http://scidep.dlut.edu.cn/info/1025/78113.htm"
    html = read_fixture("gov/detail_dlut.html")

    class _FakeResponse:
        def __init__(self, text):
            self.text = text
            self.encoding = "utf-8"
            self.apparent_encoding = "utf-8"
            self.url = ""

        def raise_for_status(self):
            return None

    def fake_get(*args, **kwargs):
        return _FakeResponse(html)

    monkeypatch.setattr(datasource.requests, "get", fake_get)

    text = datasource.fetch_detail_text(url, max_chars=300)

    assert len(text) <= 300 + len("\n\n[... content truncated ...]")
    assert text.endswith("[... content truncated ...]")


def test_strip_html_preserves_paragraph_breaks():
    from datasource import strip_html

    out = strip_html("<p>line one</p><p>line two</p>")
    assert "line one" in out
    assert "line two" in out


def test_build_feed_url_map_and_resolve_feed_id():
    from datasource import build_feed_url_map, resolve_feed_id

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE feed (id INTEGER PRIMARY KEY, url TEXT)")
    conn.execute("INSERT INTO feed VALUES (1, 'https://example.com/a?x=1')")
    conn.execute("INSERT INTO feed VALUES (2, 'https://example.com/b')")
    conn.execute("INSERT INTO feed VALUES (3, 'https://escaped.com/c?foo=1&amp;bar=2')")
    conn.commit()

    full_map, base_map = build_feed_url_map(conn)

    assert resolve_feed_id("https://example.com/a?x=1", full_map, base_map) == 1
    assert resolve_feed_id("https://example.com/a?x=999", full_map, base_map) == 1
    assert resolve_feed_id("https://example.com/b", full_map, base_map) == 2
    assert resolve_feed_id("https://escaped.com/c?foo=1&bar=2", full_map, base_map) == 3
    assert resolve_feed_id("https://unknown.test/", full_map, base_map) is None
    assert resolve_feed_id("", full_map, base_map) is None


def test_build_feed_url_map_prefers_the_richest_duplicate():
    from datasource import build_feed_url_map, resolve_feed_id

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE feed (id INTEGER PRIMARY KEY, url TEXT)")
    conn.execute("CREATE TABLE entry (id INTEGER PRIMARY KEY, id_feed INTEGER)")
    conn.execute("INSERT INTO feed VALUES (1, 'https://example.com/feed')")
    conn.execute("INSERT INTO feed VALUES (2, 'https://example.com/feed')")
    conn.execute("INSERT INTO entry VALUES (1, 1)")
    conn.execute("INSERT INTO entry VALUES (2, 1)")
    conn.execute("INSERT INTO entry VALUES (3, 2)")
    conn.commit()

    full_map, base_map = build_feed_url_map(conn)

    assert full_map["https://example.com/feed"] == 1
    assert resolve_feed_id("https://example.com/feed", full_map, base_map) == 1


def test_date_parser_standard():
    from datasource import _parse_date_standard

    assert _parse_date_standard("2024-01-15").strftime("%Y-%m-%d") == "2024-01-15"
    assert _parse_date_standard("  2024-01-15  ").strftime("%Y-%m-%d") == "2024-01-15"
    assert _parse_date_standard("not a date") is None


def test_date_parser_dlut_news():
    from datasource import _parse_date_dlut_news

    dt = _parse_date_dlut_news("<span>07</span><em>2024-03</em>")
    assert dt.strftime("%Y-%m-%d") == "2024-03-07"
    assert _parse_date_dlut_news("no match") is None


def test_date_parser_dlut_future():
    from datasource import _parse_date_dlut_future

    dt = _parse_date_dlut_future("<b>05</b> 2024-06")
    assert dt.strftime("%Y-%m-%d") == "2024-06-05"
    assert _parse_date_dlut_future("<em>nothing here</em>") is None


def test_date_parser_dlut_scidep():
    from datasource import _parse_date_dlut_scidep

    dt = _parse_date_dlut_scidep("<div>17</div> 2023-11")
    assert dt.strftime("%Y-%m-%d") == "2023-11-17"


def test_date_parser_dlut_recruitment_accepts_string_datetime():
    from datasource import _parse_date_dlut_recruitment

    dt = _parse_date_dlut_recruitment("2024-05-20 09:30:00")
    assert dt.strftime("%Y-%m-%d") == "2024-05-20"


def test_beijing_now_ignores_utc_host_timezone(monkeypatch):
    import datetime
    import os
    import time

    import datasource

    real_datetime = datetime.datetime
    instant = real_datetime(2026, 5, 26, 23, 44, tzinfo=datetime.timezone.utc)

    class FrozenDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is not None
            return instant.astimezone(tz)

    previous_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "UTC")
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        monkeypatch.setattr(datasource.datetime, "datetime", FrozenDateTime)

        now = datasource._now_beijing()
        monkeypatch.setattr(datasource, "NOW", now)

        assert now == real_datetime(2026, 5, 27, 7, 44)
        assert now.tzinfo is None
        assert datasource._is_expired_deadline(real_datetime(2026, 5, 26, 0, 0)) is True
    finally:
        if previous_tz is None:
            monkeypatch.delenv("TZ")
        else:
            monkeypatch.setenv("TZ", previous_tz)
        if hasattr(time, "tzset"):
            time.tzset()


def test_dlut_recruitment_deadline_expiry_rules(monkeypatch):
    import datetime

    import datasource
    from datasource import _is_expired_deadline

    monkeypatch.setattr(datasource, "NOW", datetime.datetime(2026, 5, 27, 7, 44, 0))

    assert _is_expired_deadline(datetime.datetime(2026, 5, 26, 0, 0, 0)) is True
    assert _is_expired_deadline(datetime.datetime(2026, 5, 27, 0, 0, 0)) is False
    assert _is_expired_deadline(datetime.datetime(2026, 5, 27, 7, 43, 0)) is True
    assert _is_expired_deadline(datetime.datetime(2026, 5, 27, 7, 45, 0)) is False


def test_item_dataclass_defaults():
    from datasource import Item

    a = Item(title="T", date="2024-01-01")
    b = Item(title="T2", date="2024-01-02")
    a.extra["k"] = "v"
    # Ensure each instance has its own ``extra`` dict (field(default_factory=dict))
    assert b.extra == {}
    assert a.extra == {"k": "v"}
    assert a.url == "" and a.content == ""


@pytest.mark.parametrize(
    "parser_name, value",
    [
        ("_parse_date_dlut_news", "no span no match"),
        ("_parse_date_dlut_future", ""),
        ("_parse_date_dlut_scidep", ""),
        ("_parse_date_dlut_recruitment", ""),
    ],
)
def test_date_parsers_return_none_on_invalid_input(parser_name, value):
    import datasource

    parser = getattr(datasource, parser_name)
    assert parser(value) is None
