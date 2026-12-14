"""Tests for :class:`scripts.datasource.RSSDataSource`."""

from __future__ import annotations

import datetime
import time

import pytest

DEFAULTS = {"lookback_hours": 24}


def _make_rss(config, rss_db):
    from datasource import DataSource, build_feed_url_map

    full_map, base_map = build_feed_url_map(rss_db)
    return DataSource.create(
        config, DEFAULTS, db=rss_db, full_map=full_map, base_map=base_map
    )


def test_fetch_title_only_respects_cutoff(rss_db):
    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        rss_db,
    )

    items = ds.fetch()
    titles = [it.title for it in items]
    assert "Stale Title" not in titles
    assert all(t.startswith("Fresh Title ") for t in titles)
    assert len(titles) == 5


def test_fetch_preserves_rss_guid_and_source_publication_timestamp(rss_db):
    rss_db.execute("ALTER TABLE entry ADD COLUMN guid TEXT")
    rss_db.execute("UPDATE entry SET guid=? WHERE id=?", ("feed-guid-0", 1))
    rss_db.commit()

    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        rss_db,
    )

    item = next(item for item in ds.fetch() if item.title == "Fresh Title 0")
    raw_timestamp = rss_db.execute(
        "SELECT date FROM entry WHERE id=?", (1,)
    ).fetchone()[0]

    assert item.extra["guid"] == "feed-guid-0"
    assert item.extra["source_published_at"] == datetime.datetime.fromtimestamp(
        raw_timestamp, datetime.timezone.utc
    )


def test_fetch_respects_max_articles(rss_db):
    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
            "max_articles": 2,
        },
        rss_db,
    )

    items = ds.fetch()
    assert len(items) == 2


def test_fetch_base_url_match_ignores_query(rss_db):
    """Feed 2's URL has a query string — resolver should match the base URL."""
    ds = _make_rss(
        {
            "name": "newsfeed",
            "type": "rss",
            "category": "ai_news",
            "url": "https://news.example.com/rss",
        },
        rss_db,
    )
    items = ds.fetch()
    assert items == []  # no entries for feed 2 but resolver should still find it


def test_title_contains_keeps_only_matching_entries(rss_db):
    """A literal title substring drops mixed-in posts before the item limit."""
    now = int(time.time())
    rss_db.execute(
        "INSERT INTO entry(id_feed, title, link, content, date, lastSeen)"
        " VALUES (?,?,?,?,?,?)",
        (
            1,
            "科技爱好者周刊（第 416 期）：编程已经面目全非",
            "https://example.com/weekly/416",
            "",
            now,
            now,
        ),
    )
    rss_db.execute(
        "INSERT INTO entry(id_feed, title, link, content, date, lastSeen)"
        " VALUES (?,?,?,?,?,?)",
        (
            1,
            "How to make a PINN",
            "https://example.com/other",
            "",
            now - 30,
            now - 30,
        ),
    )
    rss_db.commit()

    ds = _make_rss(
        {
            "name": "ruanyf_weekly",
            "type": "rss",
            "category": "code",
            "url": "https://example.com/feed.xml",
            "title_contains": "科技爱好者周刊",
        },
        rss_db,
    )

    assert [item.title for item in ds.fetch()] == [
        "科技爱好者周刊（第 416 期）：编程已经面目全非"
    ]


def test_title_contains_applies_on_the_use_content_path(rss_db):
    """The deep-content LIMIT 3 window must count matching titles only."""
    now = int(time.time())
    body = "<p>" + ("word " * 40) + "</p>"
    rss_db.execute(
        "INSERT INTO entry(id_feed, title, link, content, date, lastSeen)"
        " VALUES (?,?,?,?,?,?)",
        (3, "Other tech essay", "https://deep.example.com/essay", body, now, now),
    )
    rss_db.execute(
        "INSERT INTO entry(id_feed, title, link, content, date, lastSeen)"
        " VALUES (?,?,?,?,?,?)",
        (
            3,
            "科技爱好者周刊（第 415 期）：城市",
            "https://deep.example.com/weekly",
            body,
            now - 10,
            now - 10,
        ),
    )
    rss_db.commit()

    ds = _make_rss(
        {
            "name": "ruanyf_weekly",
            "type": "rss",
            "category": "code",
            "url": "https://deep.example.com/rss",
            "use_content": True,
            "title_contains": "科技爱好者周刊",
        },
        rss_db,
    )

    assert [item.title for item in ds.fetch()] == ["科技爱好者周刊（第 415 期）：城市"]


def test_fetch_returns_empty_for_unknown_url(rss_db):
    ds = _make_rss(
        {
            "name": "ghost",
            "type": "rss",
            "category": "papers",
            "url": "https://nope.example.com/",
        },
        rss_db,
    )
    assert ds.fetch() == []


def test_fetch_use_content_filters_and_truncates(rss_db):
    ds = _make_rss(
        {
            "name": "deep",
            "type": "rss",
            "category": "ai_news",
            "url": "https://deep.example.com/rss",
            "use_content": True,
        },
        rss_db,
    )

    items = ds.fetch()
    titles = [it.title for it in items]
    assert "Deep Short" not in titles  # filtered: <100 chars
    assert "Deep Normal" in titles
    assert "Deep Long" in titles

    long_item = next(it for it in items if it.title == "Deep Long")
    assert len(long_item.content) <= 12100
    assert long_item.content.endswith("[... content truncated ...]")


def test_use_content_per_source_cap_overrides_default(rss_db):
    """A source's ``max_content_chars`` replaces the 12000 default."""
    ds = _make_rss(
        {
            "name": "deep",
            "type": "rss",
            "category": "ai_news",
            "url": "https://deep.example.com/rss",
            "use_content": True,
            "max_content_chars": 500,
        },
        rss_db,
    )

    items = ds.fetch()
    marker = "\n\n[... content truncated ...]"
    for title in ("Deep Long", "Deep Normal"):
        item = next(it for it in items if it.title == title)
        assert item.content.endswith(marker)
        assert len(item.content.removesuffix(marker)) <= 500

    # The prose entry must be cut just before a space -- the word-boundary
    # branch -- not at the cap // 2 floor.
    from datasource import strip_html

    normal = next(it for it in items if it.title == "Deep Normal")
    body = normal.content.removesuffix(marker)
    raw = rss_db.execute(
        "SELECT content FROM entry WHERE title = ?", ("Deep Normal",)
    ).fetchone()["content"]
    assert strip_html(raw)[len(body)] == " "


def test_use_content_larger_cap_keeps_content_untouched(rss_db):
    """Raising the cap lets longer content through without truncation."""
    ds = _make_rss(
        {
            "name": "deep",
            "type": "rss",
            "category": "ai_news",
            "url": "https://deep.example.com/rss",
            "use_content": True,
            "max_content_chars": 30000,
        },
        rss_db,
    )

    items = ds.fetch()
    long_item = next(it for it in items if it.title == "Deep Long")
    assert long_item.content == "A" * 20000


def test_use_content_rejects_unparsable_cap(rss_db):
    """A bad max_content_chars must fail at construction, not mid-fetch."""
    with pytest.raises(ValueError, match="max_content_chars"):
        _make_rss(
            {
                "name": "deep",
                "type": "rss",
                "category": "ai_news",
                "url": "https://deep.example.com/rss",
                "use_content": True,
                "max_content_chars": "huge",
            },
            rss_db,
        )


def test_use_content_rejects_cap_under_the_content_filter(rss_db):
    """Caps near the silent-drop boundary (~142) are rejected with a margin:
    below it the cap // 2 cut plus marker falls under the 100-char filter."""
    with pytest.raises(ValueError, match="max_content_chars"):
        _make_rss(
            {
                "name": "deep",
                "type": "rss",
                "category": "ai_news",
                "url": "https://deep.example.com/rss",
                "use_content": True,
                "max_content_chars": 100,
            },
            rss_db,
        )


def test_use_content_default_cap_is_unchanged(rss_db):
    """Without the new key the historical cap still applies.

    "Deep Long" contains no spaces, so the word-boundary search misses and
    the 10000 floor (cap - 2000) sets the cut — the pre-existing behaviour.
    """
    ds = _make_rss(
        {
            "name": "deep",
            "type": "rss",
            "category": "ai_news",
            "url": "https://deep.example.com/rss",
            "use_content": True,
        },
        rss_db,
    )

    items = ds.fetch()
    long_item = next(it for it in items if it.title == "Deep Long")
    assert long_item.content == "A" * 10000 + "\n\n[... content truncated ...]"


def test_get_batches_splits_and_caps(rss_db):
    from datasource import Item

    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
            "max_articles_per_batch": 2,
            "max_batches": 3,
        },
        rss_db,
    )

    items = [Item(title=f"t{i}", date="2024-01-01") for i in range(10)]
    batches = ds.get_batches(items)
    assert len(batches) == 3  # capped
    assert [len(b) for b in batches] == [2, 2, 2]


def test_get_batches_honours_the_default_batch_size(rss_db):
    """The documented default must reach a source that does not set its own.

    Every source in config/sources.json relies on it -- none sets
    max_articles_per_batch -- and the value never reached them, so each source
    sent its entire article list in a single AI call.
    """
    from datasource import DataSource, Item, build_feed_url_map

    full_map, base_map = build_feed_url_map(rss_db)
    ds = DataSource.create(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        {"lookback_hours": 24, "max_articles_per_batch": 4},
        db=rss_db,
        full_map=full_map,
        base_map=base_map,
    )

    items = [Item(title=f"t{i}", date="2024-01-01") for i in range(10)]

    assert [len(b) for b in ds.get_batches(items)] == [4, 4, 2]


def test_a_source_still_overrides_the_default_batch_size(rss_db):
    from datasource import DataSource, Item, build_feed_url_map

    full_map, base_map = build_feed_url_map(rss_db)
    ds = DataSource.create(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
            "max_articles_per_batch": 3,
        },
        {"lookback_hours": 24, "max_articles_per_batch": 4},
        db=rss_db,
        full_map=full_map,
        base_map=base_map,
    )

    items = [Item(title=f"t{i}", date="2024-01-01") for i in range(10)]

    assert [len(b) for b in ds.get_batches(items)] == [3, 3, 3, 1]


def test_get_batches_without_limit_returns_single_batch(rss_db):
    from datasource import Item

    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        rss_db,
    )
    items = [Item(title="only", date="2024-01-01")]
    batches = ds.get_batches(items)
    assert batches == [items]


def test_format_items_numbered_title_list(rss_db):
    from datasource import Item

    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        rss_db,
    )
    items = [
        Item(title="Alpha", date="2024-01-01"),
        Item(title="Beta", date="2024-01-02"),
    ]
    assert ds.format_items(items) == "1. Alpha\n2. Beta"


def test_fetch_no_db_returns_empty():
    from datasource import RSSDataSource

    ds = RSSDataSource(
        {"name": "x", "url": "https://x.test/", "category": "papers"},
        DEFAULTS,
        db=None,
    )
    assert ds.fetch() == []


def test_seen_dedup_filters_already_processed(rss_db):
    """Items whose URLs are already in seen should be filtered out."""
    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        rss_db,
    )
    # First fetch returns all fresh items
    items = ds.fetch()
    assert len(items) == 5

    # Mark all as seen
    ds.commit_seen(items)
    assert len(ds._seen) == 5

    # Second fetch should filter all of them out
    items2 = ds.fetch()
    assert items2 == []


def test_use_content_window_follows_last_seen_not_date(rss_db):
    """The use_content cutoff applies to lastSeen, not to the publication date.

    FreshRSS refreshes an entry's lastSeen on every poll for as long as the
    entry stays in the feed, so an entry published weeks ago still counts as
    recent. That is what makes a skipped run harmless: the entry stays visible
    until it drops out of the feed, and _filter_seen -- not the cutoff -- is
    what stops it being pushed twice.

    Filtering on `date` instead would look reasonable and would silently drop
    anything the pipeline missed on publication day.
    """
    now = int(time.time())
    rss_db.execute(
        "INSERT INTO entry(id_feed, title, link, content, date, lastSeen)"
        " VALUES (?,?,?,?,?,?)",
        (
            2,
            "Published Long Ago Still In Feed",
            "https://news.example.com/a/old",
            "<p>published a week ago, still in the feed</p>" + ("word " * 30),
            now - 7 * 24 * 3600,  # publication date: a week ago
            now - 60,  # lastSeen: refreshed by the latest poll
        ),
    )
    rss_db.commit()

    ds = _make_rss(
        {
            "name": "feed2_lastseen",
            "type": "rss",
            "category": "ai_news",
            "url": "https://news.example.com/rss?format=xml",
            "use_content": True,
        },
        rss_db,
    )

    # Returned despite the week-old date, because lastSeen is fresh.
    items = ds.fetch()
    assert [it.title for it in items] == ["Published Long Ago Still In Feed"]

    # Re-push is prevented by seen state, not by the window.
    ds.commit_seen(items)
    assert ds.fetch() == []


def test_commit_seen_only_records_provided_items(rss_db):
    """commit_seen should only mark the items passed to it, not all fetched items."""
    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        rss_db,
    )
    items = ds.fetch()
    assert len(items) == 5

    # Only commit first 2 items (simulating partial success)
    ds.commit_seen(items[:2])
    assert len(ds._seen) == 2

    # Re-fetch: 3 uncommitted items should come through
    items2 = ds.fetch()
    assert len(items2) == 3


def test_commit_seen_empty_list_is_harmless(rss_db):
    """commit_seen([]) should not fail and should not affect existing seen state."""
    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        rss_db,
    )
    items = ds.fetch()
    ds.commit_seen(items[:1])
    assert len(ds._seen) == 1

    ds.commit_seen([])  # no-op
    assert len(ds._seen) == 1


def test_seen_never_expires(rss_db):
    """60-day-old seen records should still participate in dedup and not be cleaned."""
    from datasource import Item

    ds = _make_rss(
        {
            "name": "test_feed1",
            "type": "rss",
            "category": "papers",
            "url": "https://example.com/feed.xml",
        },
        rss_db,
    )
    old_date = (datetime.date.today() - datetime.timedelta(days=60)).isoformat()
    old_url = "https://old-paper.com/1"

    ds._seen = {old_url: old_date}
    ds._save_seen()

    # Simulate _filter_seen after fetch: old URL should still be blocked
    items = [
        Item(title="Old Paper", url=old_url, date=datetime.date.today().isoformat())
    ]
    filtered = ds._filter_seen(items)
    assert len(filtered) == 0, "60-day-old URL should still be filtered by dedup"

    # commit_seen should not purge old records
    new_items = [
        Item(
            title="New Paper",
            url="https://new.com/1",
            date=datetime.date.today().isoformat(),
        )
    ]
    ds.commit_seen(new_items)
    assert old_url in ds._seen, "commit_seen should not purge old records"
    assert len(ds._seen) == 2  # old + new both present


def _deep_feed_with(entry_count: int):
    """A FreshRSS-like DB whose deep feed holds `entry_count` usable bodies.

    The shared `rss_db` fixture only has three deep entries, so it cannot
    distinguish a cap of 3 from a cap of 25.
    """
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE feed (id INTEGER PRIMARY KEY, url TEXT)")
    conn.execute(
        "CREATE TABLE entry ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " id_feed INTEGER, title TEXT, link TEXT, content TEXT, date INTEGER,"
        " lastSeen INTEGER)"
    )
    conn.execute("INSERT INTO feed(id, url) VALUES (1, 'https://many.example.com/rss')")
    now = int(time.time())
    for i in range(entry_count):
        conn.execute(
            "INSERT INTO entry(id_feed, title, link, content, date, lastSeen)"
            " VALUES (?,?,?,?,?,?)",
            (
                1,
                f"Notice {i}",
                f"https://many.example.com/n/{i}",
                "<p>body</p>" + ("text " * 60),
                now - (i + 1) * 60,
                now - (i + 1) * 60,
            ),
        )
    conn.commit()
    return conn


def test_use_content_default_cap_stays_three():
    """The AINews digest fuse: one long article a day, three is headroom."""
    db = _deep_feed_with(10)
    ds = _make_rss(
        {
            "name": "many",
            "type": "rss",
            "category": "ai_news",
            "url": "https://many.example.com/rss",
            "use_content": True,
        },
        db,
    )

    assert len(ds.fetch()) == 3


def test_use_content_cap_is_configurable():
    """A notice column carries 25 items; the digest's fuse must not cap it."""
    db = _deep_feed_with(10)
    ds = _make_rss(
        {
            "name": "many",
            "type": "rss",
            "category": "funding",
            "url": "https://many.example.com/rss",
            "use_content": True,
            "max_content_items": 25,
        },
        db,
    )

    assert len(ds.fetch()) == 10


def test_use_content_cap_keeps_the_newest_entries():
    """Raising the cap must not change which end of the window is taken."""
    db = _deep_feed_with(10)
    ds = _make_rss(
        {
            "name": "many",
            "type": "rss",
            "category": "funding",
            "url": "https://many.example.com/rss",
            "use_content": True,
            "max_content_items": 4,
        },
        db,
    )

    assert [it.title for it in ds.fetch()] == [
        "Notice 0",
        "Notice 1",
        "Notice 2",
        "Notice 3",
    ]


@pytest.mark.parametrize("bad", [0, -1, "many", None, 3.7, True])
def test_use_content_cap_rejects_unusable_values(bad):
    """A silently ignored cap would look like the old hard-coded behaviour."""
    db = _deep_feed_with(10)
    with pytest.raises(ValueError, match="max_content_items"):
        _make_rss(
            {
                "name": "many",
                "type": "rss",
                "category": "funding",
                "url": "https://many.example.com/rss",
                "use_content": True,
                "max_content_items": bad,
            },
            db,
        )
