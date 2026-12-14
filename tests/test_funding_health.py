"""Per-source zero-result tracking for the funding pipeline.

A government column that silently stops returning rows is the failure this
feature exists to surface.  Only successful fetches that return zero rows count
toward the streak; a fetch exception is a pipeline failure, not a quiet feed.
"""

from __future__ import annotations

from funding_health import (
    failure_warnings,
    record_failure,
    record_result,
    warning_markdown,
    warnings,
)


def _state_after(days: list[int]) -> dict:
    state: dict = {}
    for offset, count in enumerate(days):
        day = f"2026-11-{20 + offset:02d}"
        state = record_result(state, "nsfc_tzsm", count, day)
    return state


def test_three_consecutive_zero_days_raise_a_warning():
    state = _state_after([0, 0])

    assert warnings(state) == []

    state = record_result(state, "nsfc_tzsm", 0, "2026-11-22")

    assert warnings(state) == [("nsfc_tzsm", 3)]
    assert "nsfc_tzsm" in warning_markdown(state)


def test_health_state_round_trips(tmp_path):
    from funding_health import load_state, save_state

    path = tmp_path / "source_health.json"
    state = {"nsfc_tzsm": {"consecutive_zero_days": 2, "last_zero_date": "2026-11-21"}}

    save_state(state, path)

    assert load_state(path) == state


def test_a_corrupt_health_state_raises_naming_the_path(tmp_path):
    import pytest

    from funding_health import HealthError, load_state

    path = tmp_path / "source_health.json"
    path.write_text("not json", encoding="utf-8")

    with pytest.raises(HealthError, match=str(path)):
        load_state(path)


def test_record_result_rejects_a_negative_count():
    import pytest

    with pytest.raises(ValueError):
        record_result({}, "nsfc_tzsm", -1, "2026-11-20")


def test_record_failure_rejects_an_empty_name():
    import pytest

    with pytest.raises(ValueError):
        record_failure({}, "  ", "2026-11-20")


def test_repeated_fetch_failures_raise_a_warning():
    state: dict = {}
    for day in ("2026-11-20", "2026-11-21", "2026-11-22"):
        state = record_failure(state, "nsfc_tzsm", day)

    assert failure_warnings(state) == [("nsfc_tzsm", 3)]
    assert "抓取失败" in warning_markdown(state)


def test_a_successful_fetch_resets_the_failure_streak():
    state = record_failure({}, "nsfc_tzsm", "2026-11-20")
    state = record_failure(state, "nsfc_tzsm", "2026-11-21")
    state = record_result(state, "nsfc_tzsm", 5, "2026-11-22")

    assert failure_warnings(state) == []


def test_an_empty_success_resets_the_failure_streak():
    state = record_failure({}, "nsfc_tzsm", "2026-11-19")
    state = record_failure(state, "nsfc_tzsm", "2026-11-20")
    state = record_failure(state, "nsfc_tzsm", "2026-11-21")
    assert failure_warnings(state) == [("nsfc_tzsm", 3)]

    state = record_result(state, "nsfc_tzsm", 0, "2026-11-22")

    assert failure_warnings(state) == []


def test_a_failure_resets_the_zero_result_streak():
    state = record_result({}, "nsfc_tzsm", 0, "2026-11-19")
    state = record_result(state, "nsfc_tzsm", 0, "2026-11-20")
    state = record_result(state, "nsfc_tzsm", 0, "2026-11-21")
    assert warnings(state) == [("nsfc_tzsm", 3)]

    state = record_failure(state, "nsfc_tzsm", "2026-11-22")

    assert warnings(state) == []


def test_a_same_day_rerun_does_not_double_count():
    state = _state_after([0])
    state = record_result(state, "nsfc_tzsm", 0, "2026-11-20")

    assert warnings(state) == []


def test_a_non_empty_result_resets_the_streak():
    state = _state_after([0, 0, 0])
    assert warnings(state) == [("nsfc_tzsm", 3)]

    state = record_result(state, "nsfc_tzsm", 4, "2026-11-23")

    assert warnings(state) == []


def test_saved_health_state_is_group_readable_for_the_mcp(tmp_path):
    import stat

    from funding_health import save_state

    path = tmp_path / "source_health.json"
    save_state({"nsfc_tzsm": {"consecutive_zero_days": 1}}, path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_an_empty_state_renders_nothing():
    assert warning_markdown({}) == ""
