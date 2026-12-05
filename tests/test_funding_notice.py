"""Turning a notice body into {type, deadline}.

Two layers, tested separately on purpose:

* the **validation** layer takes a model response and decides what to accept.
  A stubbed model proves this layer works; it cannot prove the model is right.
* the **extraction** layer wires prompt -> call_ai -> validation, and is checked
  against recorded responses for the three real notices.

Every trap below was observed in a saved real page, not invented.
"""

from __future__ import annotations

import json

import pytest
from conftest import read_fixture

from funding_notice import (
    NOTICE_TYPES,
    extract_notice,
    parse_notice_response,
)


def _body(name: str) -> str:
    """The real notice text, stripped the way datasource.strip_html does it."""
    import html
    import re

    raw = read_fixture(f"gov/{name}.html")
    raw = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", "", raw, flags=re.I)
    # strip_html ends with unescape; the module requires entity-decoded text.
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw)))


def _response(**over) -> str:
    payload = {
        "notice_type": "申报指南",
        "deadline": "2026-11-11",
        "deadline_kind": "internal",
        "summary": "意向申报人提交材料",
    }
    payload.update(over)
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# validation layer — what we accept from the model
# ---------------------------------------------------------------------------


def test_a_well_formed_response_is_accepted():
    result = parse_notice_response(_response(), body=_body("detail_dlut"))

    assert result["notice_type"] == "申报指南"
    assert result["deadline"] == "2026-11-11"
    assert result["deadline_kind"] == "internal"


def test_a_json_code_fence_is_stripped():
    raw = "```json\n" + _response() + "\n```"

    assert (
        parse_notice_response(raw, body=_body("detail_dlut"))["deadline"]
        == "2026-11-11"
    )


@pytest.mark.parametrize("raw", ["", "   ", "not json", "{", "[]", '"a string"'])
def test_an_unusable_response_yields_no_deadline(raw):
    """A parse failure must not invent a date or raise into the pipeline."""
    result = parse_notice_response(raw, body=_body("detail_dlut"))

    assert result["deadline"] is None
    assert result["notice_type"] == "其他"


def test_an_unknown_notice_type_becomes_other():
    result = parse_notice_response(
        _response(notice_type="招标公告"), body=_body("detail_dlut")
    )

    assert result["notice_type"] == "其他"
    assert "其他" in NOTICE_TYPES


@pytest.mark.parametrize(
    "bad", ["2026-13-45", "下周三", "", "2026/11/11", "20261111", None, 20261111]
)
def test_an_unparseable_deadline_becomes_none(bad):
    result = parse_notice_response(_response(deadline=bad), body=_body("detail_dlut"))

    assert result["deadline"] is None


def test_an_invalid_deadline_kind_is_dropped_not_guessed():
    result = parse_notice_response(
        _response(deadline_kind="校内"), body=_body("detail_dlut")
    )

    assert result["deadline"] == "2026-11-11"
    assert result["deadline_kind"] is None


def test_a_missing_deadline_kind_is_not_defaulted_to_internal():
    raw = json.dumps({"notice_type": "申报指南", "deadline": "2026-11-11"})

    assert (
        parse_notice_response(raw, body=_body("detail_dlut"))["deadline_kind"] is None
    )


# ---------------------------------------------------------------------------
# the anti-fabrication anchor: the date must appear in the body
# ---------------------------------------------------------------------------


def test_a_date_absent_from_the_body_is_rejected():
    """The model hallucinated a date. Nothing in the page supports it."""
    result = parse_notice_response(
        _response(deadline="2027-03-15"), body=_body("detail_dlut")
    )

    assert result["deadline"] is None


def test_a_spaced_date_in_the_body_still_anchors():
    """DLUT writes `2026 年 11 月 11日`; a strict regex would miss it."""
    result = parse_notice_response(
        _response(deadline="2026-11-11"), body=_body("detail_dlut")
    )

    assert result["deadline"] == "2026-11-11"


@pytest.mark.parametrize(
    "name,expected",
    [
        ("detail_nsfc", "2026-10-31"),
        ("detail_most", "2026-11-20"),
        ("detail_dlut", "2026-11-11"),
    ],
)
def test_the_three_verified_deadlines_are_accepted(name, expected):
    result = parse_notice_response(_response(deadline=expected), body=_body(name))

    assert result["deadline"] == expected


# ---------------------------------------------------------------------------
# the seven traps
#
# Honesty note: every trap date DOES appear in the body, so the fabrication
# anchor cannot reject them — distinguishing "1956年1月1日及以后出生" from a real
# deadline is a semantic judgement only the model can make. These tests therefore
# pin two things we CAN verify:
#   (a) the prompt actually carries the rule for each trap, and
#   (b) given the correct answer, we keep it intact.
# They do NOT claim to catch a model that picks the wrong date. That is checked
# end-to-end against recorded responses, not by a stub.
# ---------------------------------------------------------------------------


TRAP_RULES = {
    "发布日期": "发布日期",
    "落款日期": "落款日期",
    "年龄线": "出生年龄线",
    "项目起始日": "项目起始日期",
    "区间取B": "截止是 B",
    "校内优先": "取校内那个",
    "不编造": "不要推测",
}


@pytest.mark.parametrize("label,fragment", sorted(TRAP_RULES.items()))
def test_every_trap_has_a_rule_that_reaches_the_model(label, fragment):
    """A rule that lives only in our code cannot stop the model picking wrong."""
    seen = {}

    def fake_call(prompt, **kw):
        seen["prompt"] = prompt
        return _response()

    extract_notice(_body("detail_dlut"), call=fake_call)

    assert fragment in seen["prompt"], label


@pytest.mark.parametrize(
    "name,expected,kind",
    [
        ("detail_nsfc", "2026-10-31", "official"),
        ("detail_most", "2026-11-20", "official"),
        ("detail_dlut", "2026-11-11", "internal"),
    ],
)
def test_the_correct_answer_survives_validation_unchanged(name, expected, kind):
    result = parse_notice_response(
        _response(deadline=expected, deadline_kind=kind), body=_body(name)
    )

    assert result["deadline"] == expected
    assert result["deadline_kind"] == kind
    assert result["extract_status"] == "ok"


def test_a_null_deadline_from_the_model_stays_null():
    result = parse_notice_response(_response(deadline=None), body=_body("detail_nsfc"))

    assert result["deadline"] is None
    assert result["deadline_kind"] is None


def test_a_null_deadline_clears_the_kind_too():
    """`deadline: null` with `kind: internal` would render a phantom deadline."""
    result = parse_notice_response(
        _response(deadline=None, deadline_kind="internal"), body=_body("detail_dlut")
    )

    assert result["deadline"] is None
    assert result["deadline_kind"] is None


# ---------------------------------------------------------------------------
# extraction layer — prompt wiring, injected call
# ---------------------------------------------------------------------------


def test_extract_sends_the_body_and_the_template_rules():
    seen = {}

    def fake_call(prompt, **kw):
        seen["prompt"] = prompt
        return _response()

    result = extract_notice(_body("detail_dlut"), call=fake_call)

    assert result["deadline"] == "2026-11-11"
    assert "2026" in seen["prompt"]
    # The anti-fabrication rule must reach the model, not just live in our code.
    assert "不要推测" in seen["prompt"] or "不要编造" in seen["prompt"]


def test_extract_passes_the_generous_budget_with_a_model():
    """Reasoning tokens are billed against max_tokens.

    The 1200-token default made DeepSeek spend the whole budget before
    emitting content on every long notice (3 empty attempts, then GLM
    fallback). The extraction layer must ask for the measured 64k budget.
    """
    seen = {}

    def fake_call(prompt, **kw):
        seen.update(kw)
        return _response()

    extract_notice(_body("detail_dlut"), call=fake_call, model="deepseek-flash")

    assert seen["model"] == "deepseek-flash"
    assert seen["max_tokens"] == 64000


def test_extract_passes_the_generous_budget_without_a_model():
    """The no-model branch must forward only the budget, never model="".

    call_ai's own default model would be overridden by an empty string.
    """
    seen = {}

    def fake_call(prompt, **kw):
        seen.update(kw)
        return _response()

    extract_notice(_body("detail_dlut"), call=fake_call)

    assert "model" not in seen
    assert seen["max_tokens"] == 64000


def test_extract_honours_an_explicit_token_budget():
    seen = {}

    def fake_call(prompt, **kw):
        seen.update(kw)
        return _response()

    extract_notice(_body("detail_dlut"), call=fake_call, max_tokens=2345)

    assert seen["max_tokens"] == 2345


def test_extract_never_raises_when_the_call_fails():
    def boom(prompt, **kw):
        raise RuntimeError("model unavailable")

    result = extract_notice(_body("detail_dlut"), call=boom)

    assert result["deadline"] is None
    assert result["notice_type"] == "其他"
    assert result["extract_status"] == "failed"


def test_a_configured_template_is_used_when_supplied():
    seen = {}

    def fake_call(prompt, **kw):
        seen["prompt"] = prompt
        return _response()

    extract_notice(
        _body("detail_dlut"),
        call=fake_call,
        template="CUSTOM PREFIX\n\n{content}\n\nCUSTOM SUFFIX",
    )

    assert "CUSTOM PREFIX" in seen["prompt"]
    assert "CUSTOM SUFFIX" in seen["prompt"]


def test_a_model_failure_records_the_error_class():
    def boom(prompt, **kw):
        raise TimeoutError("model timed out")

    result = extract_notice(_body("detail_dlut"), call=boom)

    assert result["extract_status"] == "failed"
    assert result["extract_error"] == "TimeoutError"


def test_an_unparseable_response_records_the_parse_error():
    result = parse_notice_response("not json", body=_body("detail_dlut"))

    assert result["extract_status"] == "failed"
    assert result["extract_error"] == "parse"


def test_extract_on_an_empty_body_does_not_call_the_model():
    calls = []

    def fake_call(prompt, **kw):
        calls.append(prompt)
        return _response()

    result = extract_notice("", call=fake_call)

    assert calls == []
    assert result["deadline"] is None
    assert result["extract_status"] == "skipped"


# ---------------------------------------------------------------------------
# anchor bypasses found by adversarial review — each must be closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["2099-10-31", "2027-10-31", "1999-10-31"])
def test_a_wrong_year_with_a_matching_month_day_is_rejected(bad):
    """The body says 2026年10月31日. Same month/day, different year is a hallucination."""
    assert (
        parse_notice_response(_response(deadline=bad), body=_body("detail_nsfc"))[
            "deadline"
        ]
        is None
    )


def test_the_anchor_is_not_disabled_by_a_missing_body():
    """`body=""` used to skip the check entirely — unverifiable must mean reject."""
    assert parse_notice_response(_response(deadline="2099-12-31"))["deadline"] is None


def test_an_iso_string_inside_a_longer_number_does_not_anchor():
    """`编号2026-11-1100` is an ID, not a date."""
    assert (
        parse_notice_response(
            _response(deadline="2026-11-11"), body="编号2026-11-1100"
        )["deadline"]
        is None
    )


@pytest.mark.parametrize(
    "body",
    [
        "请于2026/11/11前提交",
        "请于2026.11.11前提交",
        "请于2026年11月11号前提交",
        "请于２０２６年１１月１１日前提交",
    ],
)
def test_common_date_writings_still_anchor(body):
    """Rejecting a real deadline is also a failure — under-reporting misses calls."""
    assert (
        parse_notice_response(_response(deadline="2026-11-11"), body=body)["deadline"]
        == "2026-11-11"
    )


def test_a_rejected_deadline_does_not_leak_through_the_summary():
    result = parse_notice_response(
        _response(deadline="2027-03-15", summary="请于2027年3月15日前提交材料"),
        body=_body("detail_dlut"),
    )

    assert result["deadline"] is None
    assert "2027" not in result["summary"]


def test_a_deeply_nested_response_degrades_instead_of_crashing():
    assert parse_notice_response("[" * 5000 + "]" * 5000, body="x")["deadline"] is None


@pytest.mark.parametrize("bad_body", [b"bytes", 123, {"a": 1}, None])
def test_a_non_string_body_degrades_instead_of_crashing(bad_body):
    assert parse_notice_response(_response(), body=bad_body)["deadline"] is None


def test_extract_does_not_propagate_a_validation_crash():
    def fake_call(prompt, **kw):
        return "[" * 5000 + "]" * 5000

    assert extract_notice(_body("detail_dlut"), call=fake_call)["deadline"] is None


def test_the_deployed_template_and_the_module_rules_agree():
    """The config template is what the pipeline sends; a second copy drifted once."""
    import json
    from pathlib import Path

    from funding_notice import _RULES

    root = Path(__file__).resolve().parents[1]
    cfg = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
    deployed = cfg["prompt_templates"]["funding_notice"]

    for clause in _RULES.splitlines():
        clause = clause.strip()
        if clause and clause[0].isdigit():
            assert clause in deployed, clause


def test_the_prompt_tells_the_model_about_spaces_inside_dates():
    seen = {}

    def fake_call(prompt, **kw):
        seen["prompt"] = prompt
        return _response()

    extract_notice(_body("detail_dlut"), call=fake_call)

    assert "空格" in seen["prompt"]


def test_the_prompt_does_not_suppress_published_office_contacts():
    """Issue #102 forbids storing OUR contacts, not a notice's public ones.

    A named officer with an office line tells an applicant who to call. An
    earlier draft stripped these; that was a misreading and was reverted.
    """
    from funding_notice import _RULES

    assert "不要输出任何人名" not in _RULES
    seen = {}

    def fake_call(prompt, **kw):
        seen["prompt"] = prompt
        return _response()

    extract_notice(_body("detail_dlut"), call=fake_call)

    assert "不要输出任何人名" not in seen["prompt"]


def test_a_summary_carrying_an_office_contact_is_kept():
    body = _body("detail_dlut")
    summary = "申报前联系市科技局联系人1 0XXX-XXXXXXXX 确认方向"
    result = parse_notice_response(
        _response(deadline="2026-11-11", summary=summary), body=body
    )

    assert result["deadline"] == "2026-11-11"
    assert "0XXX-XXXXXXXX" in result["summary"]


# ---------------------------------------------------------------------------
# round-2 findings: false rejects introduced by the boundary fix, and the
# summary leak on the null-deadline path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "请于2026-11-11 17:00前提交",
        "请于2026/11/11 17:00前提交",
        "请于2026.11.11 17:00前提交",
        "请于2026年11月11日 17:00前提交",
    ],
)
def test_a_date_followed_by_a_time_anchors_in_every_separator(body):
    """`2026-11-11 17:00` is a common writing; only 日/号 had the exemption."""
    assert (
        parse_notice_response(_response(deadline="2026-11-11"), body=body)["deadline"]
        == "2026-11-11"
    )


@pytest.mark.parametrize(
    "body",
    [
        "联系电话1XXXXXXXXXX 2026年11月11日截止",
        "17:00 2026年11月11日截止",
        "电话 0XXX-XXXXXXXX 2026-11-11 截止",
    ],
)
def test_a_preceding_number_separated_by_a_space_does_not_block(body):
    """Whitespace removal must not turn an unrelated token into a digit prefix."""
    assert (
        parse_notice_response(_response(deadline="2026-11-11"), body=body)["deadline"]
        == "2026-11-11"
    )


@pytest.mark.parametrize(
    "body,iso",
    [
        ("2026-1-5截止", "2026-01-05"),
        ("2026年01月05号截止", "2026-01-05"),
        ("2026–11–11截止", "2026-11-11"),
    ],
)
def test_more_real_date_writings_anchor(body, iso):
    assert parse_notice_response(_response(deadline=iso), body=body)["deadline"] == iso


def test_a_fabricated_iso_date_in_the_summary_is_dropped():
    result = parse_notice_response(
        _response(deadline=None, summary="请于 2099-01-01 前提交"),
        body=_body("detail_dlut"),
    )

    assert result["summary"] == ""


def test_a_summary_date_that_appears_in_the_body_survives():
    result = parse_notice_response(
        _response(deadline="2026-11-11", summary="请于 2026-11-11 前提交"),
        body=_body("detail_dlut"),
    )

    assert "2026-11-11" in result["summary"]


def test_a_fabricated_date_in_the_summary_is_dropped_even_when_deadline_is_null():
    """The null-deadline path never checked the summary at all."""
    result = parse_notice_response(
        _response(deadline=None, summary="请于2099年1月1日前提交材料"),
        body="请于2026年11月11日前提交",
    )

    assert result["deadline"] is None
    assert "2099" not in result["summary"]


def test_a_useful_summary_survives_a_null_deadline():
    result = parse_notice_response(
        _response(deadline=None, summary="各单位组织推荐专家"),
        body="请于2026年11月11日前提交",
    )

    assert result["summary"] == "各单位组织推荐专家"


def test_an_id_delimited_by_letters_does_not_anchor():
    assert (
        parse_notice_response(
            _response(deadline="2026-11-11"), body="ISBN-2026-11-11-X"
        )["deadline"]
        is None
    )


def test_the_deployed_template_has_no_contact_suppression_clause():
    """The removed clause lived in the CONFIG, not in _RULES — guard the config."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    cfg = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
    deployed = cfg["prompt_templates"]["funding_notice"]

    assert "不要输出任何人名" not in deployed
    assert "电话、邮箱" not in deployed


def test_the_deployed_template_has_no_extra_numbered_clauses():
    """One-directional agreement let the config carry a clause _RULES lacked."""
    import json

    re_mod = __import__("re")
    from pathlib import Path

    from funding_notice import _RULES

    root = Path(__file__).resolve().parents[1]
    cfg = json.loads((root / "config" / "sources.json").read_text(encoding="utf-8"))
    deployed = cfg["prompt_templates"]["funding_notice"]

    def clauses(text):
        return set(re_mod.findall(r"^\d+\. .*", text, re_mod.M))

    assert clauses(deployed) == clauses(_RULES)


def test_extract_really_sends_the_body():
    """`"2026" in prompt` was satisfied by _RULES alone."""
    seen = {}

    def fake_call(prompt, **kw):
        seen["prompt"] = prompt
        return _response()

    body = _body("detail_dlut")
    extract_notice(body, call=fake_call)

    distinctive = "科技惠民"
    assert distinctive in body
    assert distinctive in seen["prompt"]


@pytest.mark.parametrize("body", ["X2026-11-11", "12026年11月11日", "v2026年11月11日"])
def test_an_alphanumeric_prefix_does_not_anchor(body):
    """The left boundary guard had no test; disabling it changed nothing."""
    assert (
        parse_notice_response(_response(deadline="2026-11-11"), body=body)["deadline"]
        is None
    )
