"""The funding ledger and the 申报与截止 briefing.

The ledger exists so a notice keeps resurfacing until its deadline passes.
These tests pin that, plus the one place funding differs from every other
pipeline: re-running must RE-RENDER, because the day count changes daily.
"""

from __future__ import annotations

import datetime
import json

import pytest

from funding_ledger import (
    LedgerError,
    count_stale_undated,
    is_expired,
    load_ledger,
    render,
    save_ledger,
    upsert,
)

TODAY = datetime.date(2026, 11, 11)


def _record(**over) -> dict:
    base = {
        "title": "国家科技专家库专家征集",
        "source": "most_tztg",
        "notice_type": "专家征集",
        "deadline": "2026-11-20",
        "deadline_kind": "official",
        "summary": "各单位推荐专家",
    }
    base.update(over)
    return base


def _url(n: str = "a") -> str:
    return f"https://example.test/{n}"


# ---------------------------------------------------------------------------
# load / save
# ---------------------------------------------------------------------------


def test_a_missing_ledger_is_empty(tmp_path):
    assert load_ledger(tmp_path / "nope.json") == {}


def test_the_default_ledger_lives_under_the_funding_directory(tmp_path, monkeypatch):
    import paths

    funding_dir = tmp_path / "funding"
    monkeypatch.setattr(paths, "FUNDING_DIR", funding_dir)

    save_ledger({_url(): _record(first_seen="2026-11-05")})

    assert (funding_dir / "funding_notices.json").is_file()


def test_the_ledger_lock_blocks_a_second_writer(tmp_path):
    from funding_ledger import LedgerLockTimeout, ledger_lock

    path = tmp_path / "ledger.json"

    with ledger_lock(path, timeout=1):
        with pytest.raises(LedgerLockTimeout):
            with ledger_lock(path, timeout=0.1):
                pass

    with ledger_lock(path, timeout=0.1):
        pass


def test_a_saved_ledger_is_group_readable_for_the_mcp(tmp_path):
    import stat

    path = tmp_path / "ledger.json"
    save_ledger({_url(): _record()}, path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_a_saved_ledger_round_trips(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = {_url(): _record(first_seen="2026-11-05")}

    save_ledger(ledger, path)

    assert load_ledger(path) == ledger


def test_a_corrupt_ledger_raises_naming_the_path(tmp_path):
    path = tmp_path / "ledger.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(LedgerError, match="ledger.json"):
        load_ledger(path)


def test_a_non_object_ledger_raises(tmp_path):
    path = tmp_path / "ledger.json"
    path.write_text("[]", encoding="utf-8")

    with pytest.raises(LedgerError):
        load_ledger(path)


def test_a_non_object_entry_raises(tmp_path):
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps({_url(): "oops"}), encoding="utf-8")

    with pytest.raises(LedgerError):
        load_ledger(path)


def test_saving_replaces_rather_than_appends(tmp_path):
    path = tmp_path / "ledger.json"
    save_ledger({_url("a"): _record()}, path)
    save_ledger({_url("b"): _record()}, path)

    assert set(load_ledger(path)) == {_url("b")}


# ---------------------------------------------------------------------------
# upsert
# ---------------------------------------------------------------------------


def test_a_new_url_records_first_seen():
    ledger = upsert({}, _url(), _record(), "2026-11-11")

    assert ledger[_url()]["first_seen"] == "2026-11-11"
    assert ledger[_url()]["deadline"] == "2026-11-20"


def test_a_known_url_keeps_its_original_first_seen():
    """first_seen anchors the retrospective; drifting it makes it meaningless."""
    ledger = upsert({}, _url(), _record(), "2026-11-05")

    ledger = upsert(ledger, _url(), _record(deadline="2026-11-25"), "2026-11-11")

    assert ledger[_url()]["first_seen"] == "2026-11-05"
    assert ledger[_url()]["deadline"] == "2026-11-25"
    assert ledger[_url()]["extracted_at"] == "2026-11-11"


def test_upsert_does_not_mutate_its_input():
    ledger = {_url(): _record(first_seen="2026-11-05")}
    before = json.dumps(ledger, sort_keys=True)

    upsert(ledger, _url(), _record(deadline="2026-12-01"), "2026-11-11")

    assert json.dumps(ledger, sort_keys=True) == before


def test_upsert_returns_a_new_mapping():
    ledger = {}

    result = upsert(ledger, _url(), _record(), "2026-11-11")

    assert result is not ledger
    assert ledger == {}


def test_an_entry_without_a_url_is_rejected():
    with pytest.raises(ValueError):
        upsert({}, "", _record(), "2026-11-11")


# ---------------------------------------------------------------------------
# expiry — a deadline is valid THROUGH its own date
# ---------------------------------------------------------------------------


def test_a_deadline_is_still_live_on_its_own_day():
    assert not is_expired(_record(deadline="2026-11-11"), TODAY)


def test_a_deadline_expires_the_next_day():
    assert is_expired(_record(deadline="2026-11-10"), TODAY)


def test_an_undated_notice_never_expires():
    assert not is_expired(_record(deadline=None), TODAY)


def test_expiry_matches_the_existing_recruitment_helper():
    """datasource._is_expired_deadline owns this convention; do not drift."""
    import datasource

    fixed = datetime.datetime(2026, 11, 11, 12, 0)
    original = datasource.NOW
    datasource.NOW = fixed
    try:
        # Straddle the boundary: with a live clock every date is in the past
        # and the comparison proves nothing.
        for iso, expected in (
            ("2026-11-10", True),
            ("2026-11-11", False),
            ("2026-11-12", False),
        ):
            midnight = datetime.datetime.fromisoformat(iso)
            assert datasource._is_expired_deadline(midnight) is expected, iso
            assert is_expired(_record(deadline=iso), fixed.date()) is expected, iso
    finally:
        datasource.NOW = original


# ---------------------------------------------------------------------------
# retention — nothing is pruned
# ---------------------------------------------------------------------------


def test_an_expired_notice_survives_a_save_and_upsert_round_trip(tmp_path):
    """Retention must hold through real operations, not a literal dict."""
    path = tmp_path / "ledger.json"
    old = _url("old")
    ledger = {old: _record(deadline="2020-01-01", first_seen="2019-12-01")}
    save_ledger(ledger, path)

    reloaded = load_ledger(path)
    reloaded = upsert(reloaded, _url("new"), _record(), "2026-11-11")
    save_ledger(reloaded, path)

    final = load_ledger(path)
    assert old in final
    assert final[old]["first_seen"] == "2019-12-01"
    assert "2020-01-01" not in render(final, TODAY)


def test_an_undated_notice_keeps_appearing_without_a_date_to_age_from():
    ledger = {_url(): _record(deadline=None)}

    assert "未标注截止" in render(ledger, TODAY)
    assert "未标注截止" in render(ledger, TODAY + datetime.timedelta(days=60))


# ---------------------------------------------------------------------------
# undated ageing — a guide with no deadline must still stop resurfacing
# ---------------------------------------------------------------------------


def test_an_undated_notice_older_than_the_aging_window_stops_rendering():
    ledger = {_url(): _record(deadline=None, published="2026-10-01")}

    assert "未标注截止" not in render(ledger, TODAY)


def test_an_undated_notice_inside_the_aging_window_still_renders():
    ledger = {_url(): _record(deadline=None, published="2026-10-12")}  # 30 days

    assert "未标注截止" in render(ledger, TODAY)


def test_an_undated_notice_at_31_days_is_stale():
    ledger = {_url(): _record(deadline=None, published="2026-10-11")}  # 31 days

    assert "未标注截止" not in render(ledger, TODAY)


@pytest.mark.parametrize("status", ["failed", "skipped"])
def test_an_unread_notice_is_not_aged_out(status):
    """A failed or skipped extraction never learned the deadline; ageing it
    would hide a notice that still needs a human to check the source."""
    ledger = {
        _url(): _record(deadline=None, published="2026-10-01", extract_status=status)
    }

    assert "未标注截止" in render(ledger, TODAY)


def test_an_old_undated_backlog_item_is_stale_on_first_sight():
    """FreshRSS imports a new feed's backlog as if it were new; an undated
    backfill is archive, not a current notice, even on its first_seen day."""
    ledger = {
        _url(): _record(deadline=None, published="2026-10-01", first_seen="2026-11-11")
    }

    assert "未标注截止" not in render(ledger, TODAY)


def test_a_stale_undated_notice_survives_save_and_load(tmp_path):
    path = tmp_path / "ledger.json"
    save_ledger({_url(): _record(deadline=None, published="2026-10-01")}, path)

    loaded = load_ledger(path)

    assert _url() in loaded
    assert "未标注截止" not in render(loaded, TODAY)


def test_count_stale_undated_counts_only_aged_undated_ok_records():
    ledger = {
        _url("stale"): _record(deadline=None, published="2026-10-01"),
        _url("fresh"): _record(deadline=None, published="2026-11-01"),
        _url("dated"): _record(deadline="2026-12-20", published="2026-01-01"),
        _url("failed"): _record(
            deadline=None, published="2026-10-01", extract_status="failed"
        ),
    }

    assert count_stale_undated(ledger, TODAY) == 1


def test_the_aging_window_falls_back_to_first_seen():
    """Legacy rows predate the published field; first_seen is the only clock."""
    ledger = {_url(): _record(deadline=None, first_seen="2026-10-01")}

    assert "未标注截止" not in render(ledger, TODAY)


def test_a_dated_notice_is_not_aged_out_by_its_publish_date():
    """Only an undated notice needs the proxy clock; a deadline is the truth."""
    ledger = {_url(): _record(deadline="2026-12-20", published="2026-01-01")}

    assert "截止 2026-12-20" in render(ledger, TODAY)


def test_a_stale_undated_notice_stays_in_the_ledger_for_the_retrospective():
    """Ageing belongs to rendering, not to storage."""
    ledger = {_url(): _record(deadline=None, published="2026-10-01")}

    assert "未标注截止" not in render(ledger, TODAY)
    assert _url() in ledger


def test_collect_records_the_source_publish_date():
    from funding_ledger import collect

    items = [
        {
            "url": _url(),
            "title": "通知",
            "date": "2026-11-01",
            "content": "正文",
            "source": "most_tztg",
        }
    ]

    def fake_extract(body, **kw):
        return {"notice_type": "申报指南", "deadline": None, "summary": "x"}

    ledger, _ = collect({}, items, "2026-11-11", extract=fake_extract)

    assert ledger[_url()]["published"] == "2026-11-01"


@pytest.mark.parametrize("bad", ["11-01", "", None, 20261101])
def test_collect_ignores_an_invalid_publish_date(bad):
    from funding_ledger import collect

    items = [
        {"url": _url(), "title": "通知", "date": bad, "content": "正文", "source": "s"}
    ]

    def fake_extract(body, **kw):
        return {"notice_type": "申报指南", "deadline": None, "summary": "x"}

    ledger, _ = collect({}, items, "2026-11-11", extract=fake_extract)

    assert "published" not in ledger[_url()]


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------


def test_rendered_notices_keep_their_lines_on_the_web():
    """CommonMark folds single newlines; the briefing needs hard breaks."""
    ledger = {_url(): _record(summary="申请人提交材料")}

    lines = render(ledger, TODAY).split("\n")

    title_line = next(line for line in lines if line.startswith("- "))
    when_line = next(line for line in lines if "截止 2026-11-20" in line)
    assert title_line.endswith("  ")
    assert when_line.endswith("  ")


def test_render_sorts_by_deadline_ascending():
    # Inserted latest-first on purpose: without a sort the output would be wrong.
    ledger = {
        _url("late"): _record(title="晚", deadline="2026-12-25"),
        _url("soon"): _record(title="早", deadline="2026-12-20"),
    }
    # Same section, inserted latest-first: only a real sort puts 早 first.
    assert list(ledger)[0] == _url("late")

    out = render(ledger, TODAY)

    assert out.index("早") < out.index("晚")


def test_undated_notices_sort_last_in_their_own_section():
    # Undated inserted first: without a sort it would render first.
    ledger = {
        _url("none"): _record(title="无日期", deadline=None),
        _url("dated"): _record(title="有日期", deadline="2026-12-20"),
    }
    assert list(ledger)[0] == _url("none")

    out = render(ledger, TODAY)

    # Sectioning, not _sort_key, is what puts undated last — assert that.
    assert out.index("## 其他申报信号") < out.index("## 未标注截止")
    assert out.index("有日期") < out.index("无日期")


def test_a_notice_due_within_fourteen_days_is_flagged():
    out = render({_url(): _record(deadline="2026-11-20")}, TODAY)

    # "⚠" alone is satisfied by the section heading; pin the per-notice flag.
    assert "- ⚠ [" in out
    assert "剩 9 天" in out
    soon = out.split("## 其他申报信号")[0]
    assert "国家科技专家库专家征集" in soon


def test_a_distant_notice_is_not_flagged():
    out = render({_url(): _record(deadline="2026-12-20")}, TODAY)

    assert "⚠" not in out.split("## 其他申报信号")[1]


def test_a_notice_due_today_says_today():
    out = render({_url(): _record(deadline="2026-11-11")}, TODAY)

    assert "今天" in out


def test_the_day_count_decrements_across_days():
    ledger = {_url(): _record(deadline="2026-11-20")}

    assert "剩 9 天" in render(ledger, TODAY)
    assert "剩 8 天" in render(ledger, TODAY + datetime.timedelta(days=1))


def test_an_expired_notice_is_not_rendered():
    ledger = {_url(): _record(deadline="2026-11-01", title="已过期")}

    assert "已过期" not in render(ledger, TODAY)


def test_an_empty_ledger_renders_an_explicit_empty_state():
    out = render({}, TODAY)

    assert "申报与截止" in out
    assert out.strip() != "# 申报与截止 - 2026-11-11"
    assert "📭" in out


def test_render_is_stable_for_notices_sharing_a_deadline():
    ledger = {
        _url("b"): _record(title="B", source="nsfc_zntg", deadline="2026-11-20"),
        _url("a"): _record(title="A", source="most_tztg", deadline="2026-11-20"),
    }

    assert render(ledger, TODAY) == render(dict(reversed(list(ledger.items()))), TODAY)


def test_render_carries_the_type_and_the_source():
    out = render({_url(): _record()}, TODAY)

    assert "[专家征集]" in out
    assert "most_tztg" in out


# ---------------------------------------------------------------------------
# review findings: types, malformed input, and merge policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [123, "   ", "", None, []])
def test_a_non_string_or_blank_url_is_rejected(bad):
    """URL is the sole dedup key; a non-str key round-trips as str and duplicates."""
    with pytest.raises(ValueError):
        upsert({}, bad, _record(), "2026-11-11")


def test_a_url_is_stripped_before_use():
    ledger = upsert({}, "  https://example.test/a  ", _record(), "2026-11-11")

    assert "https://example.test/a" in ledger


def test_a_failed_extraction_does_not_erase_a_known_deadline():
    """extract_notice returns _empty() on any model failure; merging that verbatim
    would downgrade a live flagged notice into a permanent undated one."""
    ledger = upsert({}, _url(), _record(deadline="2026-11-20"), "2026-11-05")

    ledger = upsert(
        ledger, _url(), {"deadline": None, "notice_type": "其他"}, "2026-11-11"
    )

    assert ledger[_url()]["deadline"] == "2026-11-20"


def test_a_caller_cannot_override_an_established_first_seen():
    """Only a RE-write is protected; a first insert may backfill (see below)."""
    ledger = upsert({}, _url(), _record(), "2026-11-05")

    ledger = upsert(ledger, _url(), _record(first_seen="1999-01-01"), "2026-11-11")

    assert ledger[_url()]["first_seen"] == "2026-11-05"


def test_a_first_seen_can_be_supplied_on_first_insert():
    """Backfilling history must be possible; only re-writes are protected."""
    ledger = upsert({}, _url(), {"first_seen": "2026-10-01"}, "2026-11-11")

    assert ledger[_url()]["first_seen"] == "2026-10-01"


@pytest.mark.parametrize("bad", [["oops"], "oops", 42, None])
def test_render_skips_a_malformed_record_instead_of_crashing(bad):
    ledger = {_url("bad"): bad, _url("ok"): _record(title="正常")}

    out = render(ledger, TODAY)

    assert "正常" in out


def test_upsert_tolerates_a_malformed_previous_entry():
    ledger = {_url(): "oops"}

    result = upsert(ledger, _url(), _record(), "2026-11-11")

    assert result[_url()]["deadline"] == "2026-11-20"


def test_render_accepts_an_iso_string_today():
    """run_pipelines.DATE is a Beijing ISO string; datasource.NOW is a datetime."""
    ledger = {_url(): _record(deadline="2026-11-20")}

    assert "剩 9 天" in render(ledger, "2026-11-11")


def test_render_accepts_a_datetime_today():
    import datasource

    ledger = {_url(): _record(deadline="2026-11-20")}

    assert render(ledger, datasource.NOW)


def test_the_rendered_notice_carries_its_url():
    out = render({_url(): _record()}, TODAY)

    assert _url() in out


def test_an_internal_deadline_is_labelled():
    out = render({_url(): _record(deadline_kind="internal")}, TODAY)

    assert "校内" in out


def test_a_soon_notice_at_the_fourteen_day_boundary_is_flagged():
    ledger = {_url(): _record(deadline="2026-11-25")}  # exactly 14 days

    assert "- ⚠ [" in render(ledger, TODAY)


def test_a_fifteen_day_notice_is_not_flagged():
    ledger = {_url(): _record(deadline="2026-11-26")}  # 15 days

    assert "- ⚠ [" not in render(ledger, TODAY)


def test_an_invalid_deadline_string_is_treated_as_undated():
    ledger = {_url(): _record(deadline="2026-11-2O")}

    assert "未标注截止" in render(ledger, TODAY)


def test_a_failed_save_leaves_the_previous_ledger_intact(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    save_ledger({_url("a"): _record()}, path)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("funding_ledger.os.replace", boom)
    with pytest.raises(OSError):
        save_ledger({_url("b"): _record()}, path)

    assert set(load_ledger(path)) == {_url("a")}
    assert not list(tmp_path.glob(".ledger.json.*.tmp"))


# ---------------------------------------------------------------------------
# the dedup contract: the ledger, not a skip-check, prevents duplicate calls
# ---------------------------------------------------------------------------


def _items(n: int) -> list[dict]:
    return [
        {
            "url": _url(str(i)),
            "title": f"通知{i}",
            "content": f"正文{i}",
            "source": "most_tztg",
        }
        for i in range(n)
    ]


def test_collect_calls_the_extractor_only_for_unseen_urls():
    from funding_ledger import collect

    seen = []

    def fake_extract(body, **kw):
        seen.append(body)
        return {"notice_type": "专家征集", "deadline": "2026-11-20", "summary": "x"}

    ledger, calls = collect({}, _items(3), "2026-11-11", extract=fake_extract)

    assert len(ledger) == 3
    assert calls == 3
    assert len(seen) == 3


def test_a_second_run_on_the_same_day_calls_the_model_zero_times():
    """funding must RE-RENDER but must not re-extract. This is the opposite of
    the other pipelines' skip-if-today's-file-exists behaviour."""
    from funding_ledger import collect

    calls = []

    def fake_extract(body, **kw):
        calls.append(body)
        return {"notice_type": "专家征集", "deadline": "2026-11-20"}

    ledger, _ = collect({}, _items(3), "2026-11-11", extract=fake_extract)
    ledger, again = collect(ledger, _items(3), "2026-11-11", extract=fake_extract)

    assert again == 0
    assert len(calls) == 3


def test_a_later_day_still_re_renders_with_a_smaller_day_count():
    from funding_ledger import collect

    def fake_extract(body, **kw):
        return {"notice_type": "专家征集", "deadline": "2026-11-20"}

    ledger, _ = collect({}, _items(1), "2026-11-11", extract=fake_extract)
    ledger, calls = collect(ledger, _items(1), "2026-11-12", extract=fake_extract)

    assert calls == 0
    assert "剩 8 天" in render(ledger, "2026-11-12")


def test_only_the_new_url_is_extracted_on_a_later_day():
    from funding_ledger import collect

    seen = []

    def fake_extract(body, **kw):
        seen.append(body)
        return {"notice_type": "专家征集", "deadline": "2026-11-20"}

    ledger, _ = collect({}, _items(2), "2026-11-11", extract=fake_extract)
    ledger, calls = collect(ledger, _items(3), "2026-11-12", extract=fake_extract)

    assert calls == 1
    assert seen[-1] == "正文2"


def test_collect_preserves_first_seen_across_days():
    from funding_ledger import collect

    def fake_extract(body, **kw):
        return {"notice_type": "专家征集", "deadline": "2026-11-20"}

    ledger, _ = collect({}, _items(1), "2026-11-05", extract=fake_extract)
    ledger, _ = collect(ledger, _items(1), "2026-11-11", extract=fake_extract)

    assert ledger[_url("0")]["first_seen"] == "2026-11-05"


def test_a_failed_extraction_is_retried_on_the_next_run():
    from funding_ledger import collect

    def failing(body, **kw):
        return {
            "notice_type": "其他",
            "deadline": None,
            "deadline_kind": None,
            "summary": "",
            "extract_status": "failed",
        }

    def working(body, **kw):
        return {
            "notice_type": "申报指南",
            "deadline": "2026-11-20",
            "deadline_kind": "official",
            "summary": "申请人提交材料",
            "extract_status": "ok",
        }

    ledger, _ = collect({}, _items(1), "2026-11-11", extract=failing)
    assert ledger[_url("0")]["extract_status"] == "failed"

    ledger, calls = collect(ledger, _items(1), "2026-11-12", extract=working)

    assert calls == 1
    assert ledger[_url("0")]["deadline"] == "2026-11-20"
    assert ledger[_url("0")]["extract_status"] == "ok"


def test_retry_stops_after_the_attempt_limit():
    from funding_ledger import MAX_EXTRACT_ATTEMPTS, collect

    def failing(body, **kw):
        return {
            "notice_type": "其他",
            "deadline": None,
            "deadline_kind": None,
            "summary": "",
            "extract_status": "failed",
        }

    ledger = {}
    call_counts = []
    for day in range(MAX_EXTRACT_ATTEMPTS + 1):
        ledger, calls = collect(
            ledger, _items(1), f"2026-11-{11 + day:02d}", extract=failing
        )
        call_counts.append(calls)

    assert call_counts == [1] * MAX_EXTRACT_ATTEMPTS + [0]
    assert ledger[_url("0")]["extract_attempts"] == MAX_EXTRACT_ATTEMPTS


def test_a_legitimate_null_deadline_is_never_retried():
    from funding_ledger import collect

    calls = []

    def ok_without_deadline(body, **kw):
        calls.append(body)
        return {
            "notice_type": "立项公示",
            "deadline": None,
            "deadline_kind": None,
            "summary": "公示名单",
            "extract_status": "ok",
        }

    ledger, _ = collect({}, _items(1), "2026-11-11", extract=ok_without_deadline)
    ledger, calls_next = collect(
        ledger, _items(1), "2026-11-12", extract=ok_without_deadline
    )

    assert calls_next == 0
    assert len(calls) == 1


def test_a_skipped_body_does_not_count_as_a_model_call():
    from funding_ledger import collect

    def skipped(body, **kw):
        return {
            "notice_type": "其他",
            "deadline": None,
            "deadline_kind": None,
            "summary": "",
            "extract_status": "skipped",
        }

    ledger, calls = collect({}, _items(1), "2026-11-11", extract=skipped)

    assert calls == 0
    assert ledger[_url("0")]["extract_status"] == "skipped"


def test_collect_skips_an_item_without_a_url():
    from funding_ledger import collect

    def fake_extract(body, **kw):
        raise AssertionError("must not be called")

    ledger, calls = collect(
        {}, [{"title": "无链接"}], "2026-11-11", extract=fake_extract
    )

    assert calls == 0
    assert ledger == {}
