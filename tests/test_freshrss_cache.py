"""Tests for FreshRSS SimplePie cache utilities."""

from __future__ import annotations

import inspect
import json
import os
import stat

import pytest

_ARXIV_AI = "https://rss.arxiv.org/rss/cs.AI"
_ARXIV_LG = "https://rss.arxiv.org/rss/cs.LG"
_MTIME = 1_700_000_000.0


def _spc_payload(
    *,
    url: str = _ARXIV_AI,
    item: bool = False,
    entry: bool = False,
    expiration: int | None = None,
) -> str:
    """Build a SimplePie-like serialized cache body."""
    parts = [url]
    if item:
        parts.append('s:4:"item";')
    if entry:
        parts.append('s:5:"entry";')
    if expiration is not None:
        parts.append(f's:21:"cache_expiration_time";i:{expiration};')
    return " ".join(parts)


def _write_spc(path, body: str, mtime: float | None = None):
    path.write_text(body, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_find_cache_files_for_url_matches_feed_and_pair(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    spc = cache_dir / "abc.spc"
    html = cache_dir / "abc.html"
    other = cache_dir / "other.spc"

    spc.write_text("https://rss.arxiv.org/rss/cs.AI", encoding="utf-8")
    html.write_text("<rss>cached</rss>", encoding="utf-8")
    other.write_text("https://www.nature.com/nature.rss", encoding="utf-8")

    result = find_cache_files_for_url(cache_dir, "https://rss.arxiv.org/rss/cs.AI")

    assert result == [html, spc]


def test_find_cache_files_for_url_recurses_nested_cache_dirs(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    nested = tmp_path / "cache" / "feeds"
    nested.mkdir(parents=True)
    spc = nested / "nested.spc"
    spc.write_text("serialized rss.arxiv.org/rss/cs.AI cache", encoding="utf-8")

    assert find_cache_files_for_url(
        tmp_path / "cache", "https://rss.arxiv.org/rss/cs.AI"
    ) == [spc]


def test_delete_cache_files_returns_removed_count(tmp_path):
    from freshrss_cache import delete_cache_files

    first = tmp_path / "a.spc"
    second = tmp_path / "a.html"
    first.write_text("x", encoding="utf-8")
    second.write_text("x", encoding="utf-8")

    assert delete_cache_files([first, second]) == 2
    assert not first.exists()
    assert not second.exists()


def test_record_zero_result_counts_consecutive_days(tmp_path):
    from freshrss_cache import record_zero_result

    assert record_zero_result(tmp_path, "arxiv_cs_ai", "2026-06-27") == 1
    assert record_zero_result(tmp_path, "arxiv_cs_ai", "2026-06-28") == 2
    assert record_zero_result(tmp_path, "arxiv_cs_ai", "2026-06-28") == 2

    state = json.loads((tmp_path / "arxiv_cs_ai_zero_state.json").read_text())
    assert state == {
        "last_zero_date": "2026-06-28",
        "consecutive_zero_days": 2,
    }


def test_record_zero_result_resets_after_gap(tmp_path):
    from freshrss_cache import record_zero_result

    assert record_zero_result(tmp_path, "arxiv_cs_ai", "2026-06-20") == 1
    assert record_zero_result(tmp_path, "arxiv_cs_ai", "2026-06-25") == 1


def test_reset_zero_result_removes_state(tmp_path):
    from freshrss_cache import record_zero_result, reset_zero_result

    record_zero_result(tmp_path, "arxiv_cs_ai", "2026-06-27")
    reset_zero_result(tmp_path, "arxiv_cs_ai")

    assert not (tmp_path / "arxiv_cs_ai_zero_state.json").exists()


def test_default_freshrss_container_name_matches_compose():
    from freshrss_cache import DEFAULT_FRESHRSS_CONTAINER, refresh_freshrss

    assert DEFAULT_FRESHRSS_CONTAINER == "dailyinfo-freshrss"
    assert (
        inspect.signature(refresh_freshrss).parameters["container"].default
        == "dailyinfo-freshrss"
    )


def test_find_cache_files_for_url_does_not_match_sibling_feed_on_same_host(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    ai_spc = cache_dir / "ai.spc"
    lg_spc = cache_dir / "lg.spc"
    ai_spc.write_text(_ARXIV_AI, encoding="utf-8")
    lg_spc.write_text(_ARXIV_LG, encoding="utf-8")

    result = find_cache_files_for_url(cache_dir, _ARXIV_AI)

    assert result == [ai_spc]
    assert lg_spc not in result


def test_find_cache_files_for_url_does_not_prefix_match_cs_ai(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    exact = cache_dir / "exact.spc"
    ai2 = cache_dir / "ai2.spc"
    extra = cache_dir / "extra.spc"
    exact.write_text(_ARXIV_AI, encoding="utf-8")
    ai2.write_text("https://rss.arxiv.org/rss/cs.AI2", encoding="utf-8")
    extra.write_text("https://rss.arxiv.org/rss/cs.AI_extra", encoding="utf-8")

    result = find_cache_files_for_url(cache_dir, _ARXIV_AI)

    assert result == [exact]
    assert ai2 not in result
    assert extra not in result


def test_find_cache_files_for_url_matches_http_feed_url(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    spc = cache_dir / "http.spc"
    spc.write_text("http://rss.arxiv.org/rss/cs.AI", encoding="utf-8")

    assert find_cache_files_for_url(cache_dir, "http://rss.arxiv.org/rss/cs.AI") == [
        spc
    ]


def test_find_cache_files_for_url_falls_back_to_netloc_only_for_empty_path(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    host_only = cache_dir / "host.spc"
    host_only.write_text("rss.arxiv.org", encoding="utf-8")

    assert find_cache_files_for_url(cache_dir, "https://rss.arxiv.org") == [host_only]
    assert find_cache_files_for_url(cache_dir, "https://rss.arxiv.org/") == [host_only]
    assert find_cache_files_for_url(cache_dir, _ARXIV_AI) == []


def test_inspect_spc_cache_empty_rss_feed(tmp_path):
    from freshrss_cache import inspect_spc_cache

    spc = tmp_path / "empty.spc"
    _write_spc(
        spc,
        _spc_payload(expiration=int(_MTIME) + 3600),
        mtime=_MTIME,
    )

    info = inspect_spc_cache(spc, max_cache_seconds=3600)

    assert info["exists"] is True
    assert info["has_items"] is False
    assert info["is_empty_feed"] is True


def test_inspect_spc_cache_healthy_rss_feed(tmp_path):
    from freshrss_cache import inspect_spc_cache

    spc = tmp_path / "rss.spc"
    _write_spc(
        spc,
        _spc_payload(item=True, expiration=int(_MTIME) + 3600),
        mtime=_MTIME,
    )

    info = inspect_spc_cache(spc, max_cache_seconds=3600)

    assert info["has_items"] is True
    assert info["is_empty_feed"] is False
    assert info["is_oversized_ttl"] is False


def test_inspect_spc_cache_healthy_atom_feed(tmp_path):
    from freshrss_cache import inspect_spc_cache

    spc = tmp_path / "atom.spc"
    _write_spc(
        spc,
        _spc_payload(entry=True, expiration=int(_MTIME) + 3600),
        mtime=_MTIME,
    )

    info = inspect_spc_cache(spc, max_cache_seconds=3600)

    assert info["has_items"] is True
    assert info["is_empty_feed"] is False
    assert info["is_oversized_ttl"] is False


def test_inspect_spc_cache_oversized_ttl(tmp_path):
    from freshrss_cache import inspect_spc_cache

    spc = tmp_path / "oversized.spc"
    _write_spc(
        spc,
        _spc_payload(item=True, expiration=int(_MTIME) + 86397),
        mtime=_MTIME,
    )

    info = inspect_spc_cache(spc, max_cache_seconds=3600)

    assert info["is_oversized_ttl"] is True


def test_inspect_spc_cache_missing_or_unreadable_file(tmp_path):
    from freshrss_cache import inspect_spc_cache

    missing = inspect_spc_cache(tmp_path / "missing.spc", max_cache_seconds=3600)
    unreadable_dir = tmp_path / "dir.spc"
    unreadable_dir.mkdir()
    unreadable = inspect_spc_cache(unreadable_dir, max_cache_seconds=3600)

    for info in (missing, unreadable):
        assert info["exists"] is False
        assert info["has_items"] is False
        assert info["is_empty_feed"] is False
        assert info["is_oversized_ttl"] is False
        assert info["cache_expiration_time"] is None
        assert info["ttl_seconds"] is None


def test_inspect_spc_cache_missing_expiration_field(tmp_path):
    from freshrss_cache import inspect_spc_cache

    spc = tmp_path / "no-exp.spc"
    _write_spc(spc, _spc_payload(item=True), mtime=_MTIME)

    info = inspect_spc_cache(spc, max_cache_seconds=3600)

    assert info["cache_expiration_time"] is None
    assert info["ttl_seconds"] is None
    assert info["is_oversized_ttl"] is False


def test_find_empty_or_oversized_ttl_caches_returns_empty_pair(tmp_path):
    from freshrss_cache import find_empty_or_oversized_ttl_caches

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    spc = cache_dir / "empty.spc"
    html = cache_dir / "empty.html"
    _write_spc(
        spc,
        _spc_payload(expiration=int(_MTIME) + 3600),
        mtime=_MTIME,
    )
    html.write_text("<rss></rss>", encoding="utf-8")

    result = find_empty_or_oversized_ttl_caches(
        cache_dir, _ARXIV_AI, max_cache_seconds=3600
    )

    assert result == [html, spc]


def test_find_empty_or_oversized_ttl_caches_returns_oversized_pair(tmp_path):
    from freshrss_cache import find_empty_or_oversized_ttl_caches

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    spc = cache_dir / "old.spc"
    html = cache_dir / "old.html"
    _write_spc(
        spc,
        _spc_payload(item=True, expiration=int(_MTIME) + 86397),
        mtime=_MTIME,
    )
    html.write_text("<rss>cached</rss>", encoding="utf-8")

    result = find_empty_or_oversized_ttl_caches(
        cache_dir, _ARXIV_AI, max_cache_seconds=3600
    )

    assert result == [html, spc]


def test_find_empty_or_oversized_ttl_caches_skips_healthy_cache(tmp_path):
    from freshrss_cache import find_empty_or_oversized_ttl_caches

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    spc = cache_dir / "healthy.spc"
    html = cache_dir / "healthy.html"
    _write_spc(
        spc,
        _spc_payload(item=True, expiration=int(_MTIME) + 3600),
        mtime=_MTIME,
    )
    html.write_text("<rss>cached</rss>", encoding="utf-8")

    result = find_empty_or_oversized_ttl_caches(
        cache_dir, _ARXIV_AI, max_cache_seconds=3600
    )

    assert result == []


def test_find_empty_or_oversized_ttl_caches_ignores_sibling_feed(tmp_path):
    from freshrss_cache import find_empty_or_oversized_ttl_caches

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    sibling = cache_dir / "lg.spc"
    sibling_html = cache_dir / "lg.html"
    _write_spc(
        sibling,
        _spc_payload(url=_ARXIV_LG, expiration=int(_MTIME) + 3600),
        mtime=_MTIME,
    )
    sibling_html.write_text("<rss></rss>", encoding="utf-8")

    result = find_empty_or_oversized_ttl_caches(
        cache_dir, _ARXIV_AI, max_cache_seconds=3600
    )

    assert result == []
    assert sibling.exists()
    assert sibling_html.exists()


def test_read_freshrss_cache_duration_max_accepts_quoted_keys(tmp_path):
    from freshrss_cache import read_freshrss_cache_duration_max

    single = tmp_path / "single.php"
    double = tmp_path / "double.php"
    missing_key = tmp_path / "missing-key.php"
    single.write_text("        'cache_duration_max' => 86400,\n", encoding="utf-8")
    double.write_text('        "cache_duration_max" => 86400,\n', encoding="utf-8")
    missing_key.write_text("        'cache_duration_min' => 60,\n", encoding="utf-8")

    assert read_freshrss_cache_duration_max(single) == 86400
    assert read_freshrss_cache_duration_max(double) == 86400
    assert read_freshrss_cache_duration_max(missing_key) is None
    assert read_freshrss_cache_duration_max(tmp_path / "absent.php") is None


def test_ensure_freshrss_cache_duration_max_rewrites_and_preserves_mode(tmp_path):
    from freshrss_cache import ensure_freshrss_cache_duration_max

    config = tmp_path / "config.php"
    original = (
        "<?php\n"
        "return array(\n"
        "    'limits' => array(\n"
        "        'cache_duration_min' => 60,\n"
        "        'cache_duration_max' => 86400,\n"
        "        'timeout' => 10,\n"
        "    ),\n"
        ");\n"
    )
    config.write_text(original, encoding="utf-8")
    config.chmod(0o664)

    changed = ensure_freshrss_cache_duration_max(config, max_seconds=3600)

    assert changed is True
    rewritten = config.read_text(encoding="utf-8")
    assert "'cache_duration_max' => 3600" in rewritten
    assert "86400" not in rewritten
    assert "'cache_duration_min' => 60" in rewritten
    assert "'timeout' => 10" in rewritten
    assert stat.S_IMODE(config.stat().st_mode) == 0o664


def test_ensure_freshrss_cache_duration_max_is_idempotent(tmp_path):
    from freshrss_cache import ensure_freshrss_cache_duration_max

    config = tmp_path / "config.php"
    original = "        'cache_duration_max' => 3600,\n"
    config.write_text(original, encoding="utf-8")

    changed = ensure_freshrss_cache_duration_max(config, max_seconds=3600)

    assert changed is False
    assert config.read_text(encoding="utf-8") == original


def test_ensure_freshrss_cache_duration_max_missing_or_unmatched_is_safe(tmp_path):
    from freshrss_cache import ensure_freshrss_cache_duration_max

    unmatched = tmp_path / "unmatched.php"
    unmatched.write_text("<?php\nreturn array();\n", encoding="utf-8")
    ambiguous = tmp_path / "ambiguous.php"
    ambiguous.write_text(
        "'cache_duration_max' => 86400,\n'cache_duration_max' => 7200,\n",
        encoding="utf-8",
    )

    assert ensure_freshrss_cache_duration_max(tmp_path / "absent.php") is False
    assert ensure_freshrss_cache_duration_max(unmatched) is False
    assert unmatched.read_text(encoding="utf-8") == "<?php\nreturn array();\n"
    assert ensure_freshrss_cache_duration_max(ambiguous) is False
    assert "86400" in ambiguous.read_text(encoding="utf-8")
    assert "7200" in ambiguous.read_text(encoding="utf-8")


def test_ensure_freshrss_cache_duration_max_rejects_too_small_limit(tmp_path):
    from freshrss_cache import ensure_freshrss_cache_duration_max

    config = tmp_path / "config.php"
    config.write_text("'cache_duration_max' => 86400,\n", encoding="utf-8")

    with pytest.raises(ValueError):
        ensure_freshrss_cache_duration_max(config, max_seconds=59)


def test_find_cache_files_for_url_keeps_query_string_distinct(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    https_spc = cache_dir / "https.spc"
    http_spc = cache_dir / "http.spc"
    other_spc = cache_dir / "other.spc"
    bare_spc = cache_dir / "bare.spc"
    https_spc.write_text("https://latent.space/feed?section=ainews", encoding="utf-8")
    http_spc.write_text("http://latent.space/feed?section=ainews", encoding="utf-8")
    other_spc.write_text("https://latent.space/feed?section=other", encoding="utf-8")
    bare_spc.write_text("https://latent.space/feed", encoding="utf-8")

    result = find_cache_files_for_url(
        cache_dir, "https://latent.space/feed?section=ainews"
    )

    assert https_spc in result
    assert http_spc in result
    assert other_spc not in result
    assert bare_spc not in result


def test_find_cache_files_for_url_does_not_cross_match_wiley_query(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    target = cache_dir / "wiley-a.spc"
    sibling = cache_dir / "wiley-b.spc"
    target.write_text(
        "https://onlinelibrary.wiley.com/action/showFeed?jc=19448007&type=etoc&feed=rss",
        encoding="utf-8",
    )
    sibling.write_text(
        "https://onlinelibrary.wiley.com/action/showFeed?jc=23335084&type=etoc&feed=rss",
        encoding="utf-8",
    )

    result = find_cache_files_for_url(
        cache_dir,
        "https://onlinelibrary.wiley.com/action/showFeed?jc=19448007&type=etoc&feed=rss",
    )

    assert result == [target]
    assert sibling not in result


def test_find_cache_files_for_url_does_not_match_query_or_subpath_suffix(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    exact = cache_dir / "exact.spc"
    http_exact = cache_dir / "http.spc"
    query = cache_dir / "query.spc"
    comments = cache_dir / "comments.spc"
    exact.write_text("https://example.com/feed", encoding="utf-8")
    http_exact.write_text("http://example.com/feed", encoding="utf-8")
    query.write_text("https://example.com/feed?section=ainews", encoding="utf-8")
    comments.write_text("https://example.com/feed/comments", encoding="utf-8")

    result = find_cache_files_for_url(cache_dir, "https://example.com/feed")

    assert exact in result
    assert http_exact in result
    assert query not in result
    assert comments not in result


def test_find_empty_or_oversized_ttl_caches_ignores_other_query_section(tmp_path):
    from freshrss_cache import find_empty_or_oversized_ttl_caches

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    other = cache_dir / "other.spc"
    other_html = cache_dir / "other.html"
    _write_spc(
        other,
        _spc_payload(
            url="https://latent.space/feed?section=other",
            expiration=int(_MTIME) + 3600,
        ),
        mtime=_MTIME,
    )
    other_html.write_text("<rss></rss>", encoding="utf-8")

    result = find_empty_or_oversized_ttl_caches(
        cache_dir,
        "https://latent.space/feed?section=ainews",
        max_cache_seconds=3600,
    )

    assert result == []
    assert other.exists()
    assert other_html.exists()


_HESS = "https://hess.copernicus.org/articles/xml/rss2_0.xml"
_NHESS = "https://nhess.copernicus.org/articles/xml/rss2_0.xml"
_HESS_TOKEN = "hess.copernicus.org/articles/xml/rss2_0.xml"


def test_find_cache_files_for_url_does_not_match_hess_host_prefixes(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    hess = cache_dir / "hess.spc"
    nhess = cache_dir / "nhess.spc"
    sub = cache_dir / "sub.spc"
    hyphen = cache_dir / "hyphen.spc"
    hess.write_text(_HESS, encoding="utf-8")
    nhess.write_text(_NHESS, encoding="utf-8")
    sub.write_text(
        "https://sub.hess.copernicus.org/articles/xml/rss2_0.xml", encoding="utf-8"
    )
    hyphen.write_text(
        "https://my-hess.copernicus.org/articles/xml/rss2_0.xml", encoding="utf-8"
    )

    result = find_cache_files_for_url(cache_dir, _HESS)

    assert result == [hess]
    assert nhess not in result
    assert sub not in result
    assert hyphen not in result


def test_find_cache_files_for_url_matches_hess_token_at_start_or_delimiter(tmp_path):
    from freshrss_cache import find_cache_files_for_url

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    byte0 = cache_dir / "byte0.spc"
    spaced = cache_dir / "spaced.spc"
    quoted = cache_dir / "quoted.spc"
    slashed = cache_dir / "slashed.spc"
    byte0.write_text(_HESS_TOKEN, encoding="utf-8")
    spaced.write_text(f"serialized {_HESS_TOKEN}", encoding="utf-8")
    quoted.write_text(f'"{_HESS_TOKEN}"', encoding="utf-8")
    slashed.write_text(f"/{_HESS_TOKEN}", encoding="utf-8")

    result = find_cache_files_for_url(cache_dir, _HESS)

    assert result == sorted([byte0, spaced, quoted, slashed])


def test_find_empty_or_oversized_ttl_caches_ignores_nhess_empty_feed(tmp_path):
    from freshrss_cache import find_empty_or_oversized_ttl_caches

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    nhess = cache_dir / "nhess.spc"
    nhess_html = cache_dir / "nhess.html"
    _write_spc(
        nhess,
        _spc_payload(url=_NHESS, expiration=int(_MTIME) + 3600),
        mtime=_MTIME,
    )
    nhess_html.write_text("<rss></rss>", encoding="utf-8")

    result = find_empty_or_oversized_ttl_caches(
        cache_dir, _HESS, max_cache_seconds=3600
    )

    assert result == []
    assert nhess.exists()
    assert nhess_html.exists()
