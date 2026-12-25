"""Tests for ``scripts/run_pipelines.py``."""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime

import pytest

from conftest import FIXTURES_DIR, FakeResponse, read_fixture


def test_save_writes_under_briefings_dir(monkeypatch):
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    full = rp.save("papers", "demo.md", "hello world")

    path = BRIEFINGS_DIR / "papers" / "demo.md"
    assert path.exists()
    assert path.read_text(encoding="utf-8") == "hello world"
    assert full == str(path)


def test_already_pushed_within_detects_recent_file():
    import run_pipelines as rp
    from paths import PUSHED_DIR

    category_dir = PUSHED_DIR / "papers"
    category_dir.mkdir(parents=True, exist_ok=True)
    target = category_dir / "foo_briefing_2024-01-01.md"
    target.write_text("content", encoding="utf-8")

    assert rp._already_pushed_within("foo", "papers", lookback_hours=48) is True


def test_already_pushed_within_false_for_old_file():
    import run_pipelines as rp
    from paths import PUSHED_DIR

    category_dir = PUSHED_DIR / "papers"
    category_dir.mkdir(parents=True, exist_ok=True)
    target = category_dir / "foo_briefing_old.md"
    target.write_text("content", encoding="utf-8")

    # Backdate mtime past the lookback window.
    long_ago = time.time() - 72 * 3600
    import os

    os.utime(target, (long_ago, long_ago))

    assert rp._already_pushed_within("foo", "papers", lookback_hours=24) is False


def test_already_pushed_within_false_when_dir_missing():
    import run_pipelines as rp

    assert rp._already_pushed_within("ghost", "nope", lookback_hours=24) is False


def test_already_pushed_within_ignores_other_source_prefix():
    import run_pipelines as rp
    from paths import PUSHED_DIR

    category_dir = PUSHED_DIR / "papers"
    category_dir.mkdir(parents=True, exist_ok=True)
    (category_dir / "other_briefing_2024-01-01.md").write_text("x", encoding="utf-8")

    assert rp._already_pushed_within("foo", "papers", lookback_hours=24) is False


def _write_env(tmp_path, contents: str):
    env_path = tmp_path / ".env"
    env_path.write_text(contents, encoding="utf-8")
    return env_path


def test_get_freshrss_user_reads_env_file(tmp_path, monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "ENV_FILE", _write_env(tmp_path, "FRESHRSS_USER=alice\n"))

    assert rp._get_freshrss_user() == "alice"


def test_get_freshrss_user_falls_back_to_sources_json(tmp_path, monkeypatch):
    import run_pipelines as rp

    _write_env(tmp_path, "")  # no FRESHRSS_USER line
    sources = tmp_path / "sources.json"
    sources.write_text('{"defaults": {"freshrss_user": "from-json"}}', encoding="utf-8")

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(rp, "SOURCES_JSON", str(sources))

    assert rp._get_freshrss_user() == "from-json"


def test_every_source_prompt_template_resolves():
    """No source may reference a prompt template the real config lacks.

    Renaming or deleting a template while a source still names it would
    otherwise surface only at run time, as an easily-missed SKIP log line.
    A ``use_content`` source must name one, and it may only use the
    placeholders the deep-content path substitutes.
    """
    import re
    from pathlib import Path

    from sources_config import load_config

    cfg_path = Path(__file__).parent.parent / "config" / "sources.json"
    cfg = load_config(cfg_path)

    templates = set(cfg["prompt_templates"])
    missing = {
        source["prompt_template"]
        for source in cfg["sources"]
        if source.get("prompt_template") and source["prompt_template"] not in templates
    }
    assert missing == set()

    # The deep-content path skips sources without a template, so a
    # ``use_content`` source must name one.
    unkeyed = sorted(
        source["name"]
        for source in cfg["sources"]
        if source.get("use_content") and not source.get("prompt_template")
    )
    assert unkeyed == []

    # That path substitutes only {content} and {date}; any other placeholder
    # would reach the model as literal text.
    used = {
        (source["name"], placeholder)
        for source in cfg["sources"]
        if source.get("use_content") and source.get("prompt_template")
        for placeholder in re.findall(
            r"\{(\w+)\}", cfg["prompt_templates"][source["prompt_template"]]
        )
    }
    assert {ph for _, ph in used} <= {"content", "date"}, used


def test_one_line_summary_forbids_title_translation():
    """Paper titles must stay in the source language; only summaries are Chinese.

    The model occasionally translates English titles when the template asks
    for a Chinese briefing without an explicit keep-original-title rule.
    """
    import json
    from pathlib import Path

    cfg_path = Path(__file__).parent.parent / "config" / "sources.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    tmpl = cfg["prompt_templates"]["one_line_summary"]

    assert "不要翻译标题" in tmpl
    assert "原始标题" in tmpl


def test_issue_sources_are_configured():
    """Sources requested in GitHub issues must land in the live catalog."""
    from pathlib import Path

    from sources_config import load_config

    cfg_path = Path(__file__).parent.parent / "config" / "sources.json"
    cfg = load_config(cfg_path)
    by_name = {source["name"]: source for source in cfg["sources"]}

    comms = by_name["comms_earth_env"]
    assert comms["category"] == "papers"
    assert comms["url"] == "https://www.nature.com/commsenv.rss"
    assert comms["type"] == "rss"

    agu = by_name["agu_advances"]
    assert agu["category"] == "papers"
    assert agu["url"] == (
        "https://agupubs.onlinelibrary.wiley.com/feed/2576604x/most-recent"
    )

    weekly = by_name["ruanyf_weekly"]
    assert weekly["category"] == "code"
    assert weekly["type"] == "rss"
    assert weekly["use_content"] is True
    assert weekly["prompt_template"] == "ruanyf_weekly"
    assert weekly["title_contains"] == "科技爱好者周刊"
    assert "ruanyf_weekly" in cfg["prompt_templates"]


def test_get_freshrss_user_falls_back_to_env_user(tmp_path, monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(rp, "SOURCES_JSON", str(tmp_path / "missing.json"))
    monkeypatch.setenv("USER", "fallback-user")

    assert rp._get_freshrss_user() == "fallback-user"


def test_resolve_fallback_model_reads_the_dotenv_file(tmp_path, monkeypatch):
    """.env.example presents this as a .env entry, so .env must be honoured."""
    import run_pipelines as rp

    _write_env(tmp_path, "DAILYINFO_FALLBACK_MODEL=glm-from-dotenv\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("DAILYINFO_FALLBACK_MODEL", raising=False)

    assert rp._resolve_fallback_model(None) == "glm-from-dotenv"


def test_resolve_fallback_model_prefers_the_environment(tmp_path, monkeypatch):
    import run_pipelines as rp

    _write_env(tmp_path, "DAILYINFO_FALLBACK_MODEL=glm-from-dotenv\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("DAILYINFO_FALLBACK_MODEL", "glm-from-env")

    assert rp._resolve_fallback_model(None) == "glm-from-env"


def test_load_glm_key_from_env_var_when_no_dotenv(tmp_path, monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))  # empty dir → no .env
    monkeypatch.setenv("GLM_API_KEY", "sk-test-env")

    assert rp.load_glm_key() == "sk-test-env"


def test_load_glm_key_returns_empty_when_missing(tmp_path, monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("GLM_API_KEY", raising=False)

    assert rp.load_glm_key() == ""


def test_load_glm_key_prefers_dotenv_over_env(tmp_path, monkeypatch):
    import run_pipelines as rp

    _write_env(tmp_path, "GLM_API_KEY=sk-from-dotenv\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GLM_API_KEY", "sk-from-env")

    assert rp.load_glm_key() == "sk-from-dotenv"


def test_load_glm_key_skips_placeholder_values(tmp_path, monkeypatch):
    import run_pipelines as rp

    _write_env(tmp_path, "GLM_API_KEY=your_api_key_here\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GLM_API_KEY", "sk-real")

    assert rp.load_glm_key() == "sk-real"


def test_has_real_briefing_today_detects_existing_content():
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    today = rp.DATE  # the code dates files in Asia/Shanghai
    cat_dir = BRIEFINGS_DIR / "papers"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / f"foo_briefing_{today}.md").write_text(
        "# Foo\n\nReal AI summary content.\n", encoding="utf-8"
    )

    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()
    assert rp._has_real_briefing_today("foo", "papers") is True


def test_has_real_briefing_today_false_for_placeholder_only():
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    today = rp.DATE  # the code dates files in Asia/Shanghai
    cat_dir = BRIEFINGS_DIR / "papers"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / f"foo_briefing_{today}.md").write_text(
        f"# Foo - {today}\n\n📭 过去 24 小时无新内容\n", encoding="utf-8"
    )

    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()
    assert rp._has_real_briefing_today("foo", "papers") is False


@pytest.mark.parametrize(
    "marker",
    ["⚠️ 获取失败", "⚠️ AI 生成失败", "⚠️ 以下文章 AI 摘要生成失败"],
)
def test_has_real_briefing_today_false_for_failure_placeholders(marker):
    """Failure notices are regenerable, exactly like the no-content notice.

    The skip check used to recognize only the 📭 notice, so a fetch-failure
    placeholder counted as a real briefing: after a network outage a plain
    re-run skipped every failed source and the category could not be
    repaired without per-source --force.
    """
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    today = rp.DATE  # the code dates files in Asia/Shanghai
    cat_dir = BRIEFINGS_DIR / "papers"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / f"foo_briefing_{today}.md").write_text(
        f"# Foo - {today}\n\n{marker}\n", encoding="utf-8"
    )

    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()
    assert rp._has_real_briefing_today("foo", "papers") is False


def test_has_real_briefing_today_false_when_dir_missing():
    import run_pipelines as rp

    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()
    assert rp._has_real_briefing_today("ghost", "nope") is False


def test_has_real_briefing_today_detects_archived_file_in_pushed():
    """After ``dailyinfo push`` moves files to PUSHED_DIR, a re-run of the
    pipeline should still see the briefing and skip regeneration."""
    import run_pipelines as rp
    from paths import PUSHED_DIR

    today = rp.DATE  # the code dates files in Asia/Shanghai
    cat_dir = PUSHED_DIR / "papers"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / f"foo_briefing_{today}.md").write_text(
        "# Foo\n\nArchived real content.\n", encoding="utf-8"
    )

    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()
    assert rp._has_real_briefing_today("foo", "papers") is True


def test_has_real_briefing_today_false_when_neither_dir_has_file():
    """Both BRIEFINGS_DIR and PUSHED_DIR empty for this source → not skipped."""
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR, PUSHED_DIR

    today = rp.DATE  # the code dates files in Asia/Shanghai
    for base in (BRIEFINGS_DIR, PUSHED_DIR):
        cat_dir = base / "papers"
        cat_dir.mkdir(parents=True, exist_ok=True)
        # Unrelated source present in both dirs — must not trigger a skip.
        (cat_dir / f"other_briefing_{today}.md").write_text("other", encoding="utf-8")

    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()
    assert rp._has_real_briefing_today("foo", "papers") is False


def test_has_real_briefing_today_force_all_bypasses_skip():
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    today = rp.DATE  # the code dates files in Asia/Shanghai
    cat_dir = BRIEFINGS_DIR / "papers"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / f"foo_briefing_{today}.md").write_text("real", encoding="utf-8")

    rp.FORCE_ALL = True
    rp.FORCE_SOURCES = set()
    try:
        assert rp._has_real_briefing_today("foo", "papers") is False
    finally:
        rp.FORCE_ALL = False


def test_has_real_briefing_today_force_named_source_bypasses_skip():
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    today = rp.DATE  # the code dates files in Asia/Shanghai
    cat_dir = BRIEFINGS_DIR / "papers"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / f"foo_briefing_{today}.md").write_text("real", encoding="utf-8")
    (cat_dir / f"bar_briefing_{today}.md").write_text("real", encoding="utf-8")

    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = {"foo"}
    try:
        assert rp._has_real_briefing_today("foo", "papers") is False
        assert rp._has_real_briefing_today("bar", "papers") is True
    finally:
        rp.FORCE_SOURCES = set()


def test_resolve_fallback_model_explicit_arg_wins(monkeypatch):
    import run_pipelines as rp

    monkeypatch.setenv("DAILYINFO_FALLBACK_MODEL", "from-env/model")
    assert rp._resolve_fallback_model("explicit/model") == "explicit/model"


def test_resolve_fallback_model_env_override(monkeypatch):
    import run_pipelines as rp

    monkeypatch.setenv("DAILYINFO_FALLBACK_MODEL", "from-env/model")
    assert rp._resolve_fallback_model(None) == "from-env/model"


def test_resolve_fallback_model_default(tmp_path, monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))  # no .env to read
    monkeypatch.delenv("DAILYINFO_FALLBACK_MODEL", raising=False)
    assert rp._resolve_fallback_model(None) == rp.DEFAULT_FALLBACK_MODEL


def test_process_regular_source_records_zero_state_for_empty_rss(rss_db, monkeypatch):
    import run_pipelines as rp
    from datasource import RSSDataSource
    from paths import STATE_DIR

    ds = RSSDataSource(
        {
            "name": "arxiv_cs_ai",
            "type": "rss",
            "category": "arxiv",
            "url": "https://rss.arxiv.org/rss/cs.AI",
        },
        {},
        db=rss_db,
    )
    monkeypatch.setattr(ds, "fetch", lambda: [])

    saved = rp._process_regular_source(
        ds,
        ds.config,
        "deepseek-v4-flash",
        {"one_line_summary": "summarize {article_list}"},
        "one_line_summary",
    )

    assert saved == 1
    assert (STATE_DIR / "arxiv_cs_ai_zero_state.json").exists()


def test_process_regular_source_resets_zero_state_when_rss_recovers(
    rss_db, monkeypatch
):
    import run_pipelines as rp
    from datasource import Item, RSSDataSource
    from freshrss_cache import record_zero_result
    from paths import STATE_DIR

    record_zero_result(STATE_DIR, "arxiv_cs_ai", rp.DATE)
    ds = RSSDataSource(
        {
            "name": "arxiv_cs_ai",
            "display_name": "arXiv CS.AI",
            "type": "rss",
            "category": "arxiv",
            "url": "https://rss.arxiv.org/rss/cs.AI",
        },
        {},
        db=rss_db,
    )
    monkeypatch.setattr(
        ds,
        "fetch",
        lambda: [
            Item(
                title="Recovered Paper",
                date=rp.DATE,
                url="https://arxiv.org/abs/1",
            )
        ],
    )
    monkeypatch.setattr(
        rp,
        "call_ai",
        lambda *args, **kwargs: (
            "## arXiv CS.AI 今日简报\n\n" "1. **Recovered Paper**\n" "   > 中文摘要。\n"
        ),
    )

    saved = rp._process_regular_source(
        ds,
        ds.config,
        "deepseek-v4-flash",
        {"one_line_summary": "summarize {article_list}"},
        "one_line_summary",
    )

    assert saved == 1
    assert not (STATE_DIR / "arxiv_cs_ai_zero_state.json").exists()


def test_process_deep_content_source_skips_without_a_template(
    monkeypatch, fake_call_ai
):
    """A use_content source with no resolvable template saves nothing.

    The skip must not mark the items as seen: once the template is configured
    the same articles are still eligible.
    """
    import run_pipelines as rp
    from datasource import Item

    committed = []

    class _DeepDS:
        name = "demo_ai"
        category = "ai_news"

        def fetch(self):
            return [Item(title="t", date="2026-09-28", content="x" * 200)]

        def commit_seen(self, items):
            committed.append(items)

    monkeypatch.setattr(rp, "log", lambda *_: None)

    saved = rp._process_deep_content_source(_DeepDS(), {"name": "demo_ai"}, "stub", {})

    assert saved == 0
    assert committed == []


class _StubAIResponse:
    """Tiny stand-in for Zhipu GLM JSON responses used by call_ai tests."""

    def __init__(self, content: str = "", finish_reason: str = "stop"):
        self._payload = {
            "choices": [
                {
                    "message": {"content": content},
                    "finish_reason": finish_reason,
                }
            ]
        }

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


def _install_call_ai_stubs(monkeypatch, responses, logs):
    """Queue ``responses`` for successive requests.post calls and capture logs."""
    import run_pipelines as rp

    monkeypatch.setattr(rp, "_get_glm_key", lambda: "sk-test")
    monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-test-ds")
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))

    iterator = iter(responses)

    def fake_post(url, *args, **kwargs):
        return next(iterator)

    monkeypatch.setattr(rp.requests, "post", fake_post)


def test_call_ai_returns_primary_content_on_first_success(monkeypatch):
    import run_pipelines as rp

    logs: list[str] = []
    _install_call_ai_stubs(
        monkeypatch,
        [_StubAIResponse(content="hello world", finish_reason="stop")],
        logs,
    )

    assert rp.call_ai("prompt", model="primary/model", max_tokens=1200) == "hello world"


def test_call_ai_requires_max_tokens(monkeypatch):
    """An implicit 1200-token budget silently truncated reasoning-heavy calls.

    Every caller must choose a budget; omitting it is a loud TypeError.
    """
    import run_pipelines as rp

    logs: list[str] = []
    _install_call_ai_stubs(
        monkeypatch,
        [_StubAIResponse(content="unused", finish_reason="stop")],
        logs,
    )

    with pytest.raises(TypeError):
        rp.call_ai("prompt")

    # tests/check_providers.py reads the first positional default as the model.
    assert rp.call_ai.__defaults__[0] == "deepseek-flash"


def test_call_ai_falls_back_after_primary_empty_responses(monkeypatch):
    import run_pipelines as rp

    logs: list[str] = []
    responses = [
        _StubAIResponse(content="", finish_reason="length"),
        _StubAIResponse(content="", finish_reason="content_filter"),
        _StubAIResponse(content="", finish_reason="error"),
        _StubAIResponse(content="fallback reply", finish_reason="stop"),
    ]
    _install_call_ai_stubs(monkeypatch, responses, logs)

    result = rp.call_ai(
        "prompt",
        model="primary/model",
        max_tokens=1200,
        fallback_model="fallback/model",
    )
    assert result == "fallback reply"
    joined = "\n".join(logs)
    assert "finish_reason=length" in joined
    assert "switching to fallback fallback/model" in joined
    assert "primary/model attempt 3/3" in joined


def test_call_ai_treats_length_finish_as_incomplete(monkeypatch):
    import run_pipelines as rp

    logs: list[str] = []
    responses = [
        _StubAIResponse(content="1. **Half", finish_reason="length"),
        _StubAIResponse(content="", finish_reason="length"),
        _StubAIResponse(content="", finish_reason="length"),
        _StubAIResponse(content="fallback complete", finish_reason="stop"),
    ]
    _install_call_ai_stubs(monkeypatch, responses, logs)

    result = rp.call_ai(
        "prompt",
        model="primary/model",
        max_tokens=1200,
        fallback_model="fallback/model",
    )

    assert result == "fallback complete"
    assert "finish_reason=length" in "\n".join(logs)


def test_call_ai_raises_when_both_models_empty(monkeypatch):
    import run_pipelines as rp

    logs: list[str] = []
    responses = [_StubAIResponse(content="", finish_reason="error")] * 5
    _install_call_ai_stubs(monkeypatch, responses, logs)

    with pytest.raises(ValueError) as excinfo:
        rp.call_ai(
            "prompt",
            model="primary/model",
            max_tokens=1200,
            fallback_model="fallback/model",
        )
    assert "primary/model" in str(excinfo.value)
    assert "fallback/model" in str(excinfo.value)


def test_validate_briefing_content_rejects_missing_items():
    import run_pipelines as rp

    content = "1. **A**\n   > 摘要。\n\n2. **B**\n   > 摘要。"

    with pytest.raises(rp.BriefingGenerationError):
        rp.validate_briefing_content(content, expected_count=3)


def test_validate_briefing_content_accepts_title_matches_without_numbering():
    import run_pipelines as rp

    content = (
        "## Briefing\n\n"
        "**Alpha Paper**\n摘要。\n\n"
        "**Beta Paper**\n摘要。\n\n"
        "**Gamma Paper**\n摘要。\n"
    )

    rp.validate_briefing_content(
        content,
        expected_count=3,
        expected_titles=["Alpha Paper", "Beta Paper", "Gamma Paper"],
    )


def test_validate_briefing_content_rejects_cutoff_markdown():
    import run_pipelines as rp

    with pytest.raises(rp.BriefingGenerationError):
        rp.validate_briefing_content("1. **A**\n   > 摘要。\n\n2. **N", 2)


def test_generate_regular_briefings_splits_incomplete_batch(monkeypatch):
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "demo", "display_name": "Demo", "category": "papers"},
        {"lookback_hours": 24},
    )
    items = [Item(title=f"Paper {i}", date="2026-04-25") for i in range(4)]
    calls = []

    def fake_call_ai(prompt, model="stub", max_tokens=0, **kwargs):
        count = prompt.count(". Paper")
        calls.append(count)
        if count > 2:
            return "1. **Paper 0**\n   > 摘要。"
        return "\n\n".join(f"{i + 1}. **Paper {i}**\n   > 摘要。" for i in range(count))

    monkeypatch.setattr(rp, "call_ai", fake_call_ai)
    monkeypatch.setattr(rp, "log", lambda *_: None)

    out = rp._generate_regular_briefings(
        ds,
        items,
        "请总结 {count} 篇 {display_name}：\n{article_list}\n{date}",
        "stub",
    )

    assert calls == [4, 2, 2]
    assert len(out) == 2
    # Each element is now (content, batch_items) tuple
    for content, batch_items in out:
        assert isinstance(content, str)
        assert isinstance(batch_items, list)


def test_generate_regular_briefings_returns_batch_items_for_tracking(monkeypatch):
    """_generate_regular_briefings returns (content, batch_items) so callers
    can commit_seen only for successfully processed items."""
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "track_test", "display_name": "Track", "category": "papers"},
        {"lookback_hours": 24},
    )
    batch_a = [Item(title=f"Paper {i}", date="2026-04-25") for i in range(2)]
    batch_b = [Item(title=f"Paper {i}", date="2026-04-25") for i in range(2, 4)]

    def fake_call_ai(prompt, model="stub", max_tokens=0, **kwargs):
        return "1. **Paper A**\n   > 摘要。\n\n2. **Paper B**\n   > 摘要。"

    monkeypatch.setattr(rp, "call_ai", fake_call_ai)
    monkeypatch.setattr(rp, "log", lambda *_: None)

    out = rp._generate_regular_briefings(
        ds,
        batch_a + batch_b,
        "请总结 {count} 篇 {display_name}：\n{article_list}\n{date}",
        "stub",
    )

    # All items should be tracked in their respective tuples
    all_items = []
    for content, batch_items in out:
        all_items.extend(batch_items)
    assert len(all_items) == 4


def test_make_placeholder_briefing_format():
    """Placeholder briefing contains titles and links for failed items."""
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "test_ph", "display_name": "Test Placeholder", "category": "papers"},
        {"lookback_hours": 24},
    )
    items = [
        Item(title="Alpha Paper", date="2026-04-25", url="https://doi.org/10.1/a"),
        Item(title="Beta Paper", date="2026-04-25", url="https://doi.org/10.1/b"),
    ]

    result = rp._make_placeholder_briefing(ds, items)
    assert "Test Placeholder" in result
    assert "⚠️" in result
    assert "Alpha Paper" in result
    assert "Beta Paper" in result
    assert "https://doi.org/10.1/a" in result
    assert "https://doi.org/10.1/b" in result


def test_make_placeholder_briefing_handles_no_url():
    """Items without a URL should not crash the placeholder generator."""
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "no_url", "display_name": "No URL", "category": "papers"},
        {"lookback_hours": 24},
    )
    items = [Item(title="No Link", date="2026-04-25")]
    result = rp._make_placeholder_briefing(ds, items)
    assert "No Link" in result
    assert "查看原文" not in result


def test_retry_failed_items_succeeds_on_second_try(monkeypatch):
    """Phase 2 retries failed items with smaller batches; items that succeed
    on retry should be returned with their batch_items."""
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "retry_ok", "display_name": "Retry OK", "category": "papers"},
        {"lookback_hours": 24},
    )
    failed_items = [
        Item(title=f"Failed {i}", date="2026-04-25", url=f"https://doi.org/f{i}")
        for i in range(3)
    ]

    call_count = 0

    def fake_call_ai(prompt, model="stub", max_tokens=0, **kwargs):
        nonlocal call_count
        call_count += 1
        count = prompt.count(". Failed")
        return "\n\n".join(f"{i+1}. **Failed {i}**\n   > 摘要。" for i in range(count))

    monkeypatch.setattr(rp, "call_ai", fake_call_ai)
    monkeypatch.setattr(rp, "log", lambda *_: None)

    results = rp._retry_failed_items(
        ds,
        failed_items,
        "请总结 {count} 篇 {display_name}：\n{article_list}\n{date}",
        "stub",
    )

    assert len(results) == 1
    content, batch_items = results[0]
    assert len(batch_items) == 3
    assert "Failed 0" in content


def test_retry_failed_items_falls_back_to_placeholder(monkeypatch):
    """Phase 2 items that still fail should get placeholder content,
    and their batch_items should still be returned for commit_seen."""
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "retry_fail", "display_name": "Retry Fail", "category": "papers"},
        {"lookback_hours": 24},
    )
    failed_items = [
        Item(title=f"Lost {i}", date="2026-04-25", url=f"https://doi.org/l{i}")
        for i in range(2)
    ]

    def fake_call_ai(prompt, model="stub", max_tokens=0, **kwargs):
        raise rp.BriefingGenerationError("always fails")

    monkeypatch.setattr(rp, "call_ai", fake_call_ai)
    logs = []
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))

    results = rp._retry_failed_items(
        ds,
        failed_items,
        "请总结 {count} 篇 {display_name}：\n{article_list}\n{date}",
        "stub",
    )

    assert len(results) == 1
    content, batch_items = results[0]
    assert "⚠️" in content  # placeholder
    assert "Lost 0" in content
    assert len(batch_items) == 2  # returned for commit_seen


def test_retry_failed_items_returns_empty_for_no_failures():
    """No failed items → empty result, no AI calls."""
    import run_pipelines as rp
    from datasource import RSSDataSource

    ds = RSSDataSource(
        {"name": "empty", "display_name": "Empty", "category": "papers"},
        {"lookback_hours": 24},
    )
    results = rp._retry_failed_items(ds, [], "template", "model")
    assert results == []


def test_merge_briefing_parts_single_part_passthrough():
    """A single part should be returned as-is."""
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "single", "display_name": "Single Source", "category": "papers"},
        {"lookback_hours": 24},
    )
    content = (
        "## 📚 Single Source 今日简报 (2026-05-14) - 2篇文章\n\n1. **A**\n2. **B**"
    )
    items = [Item(title="A", date="2026-05-14"), Item(title="B", date="2026-05-14")]

    merged, all_items = rp._merge_briefing_parts(ds, [(content, items)])
    assert merged == content
    assert all_items == items


def test_merge_briefing_parts_empty_returns_empty():
    """No parts → empty string and empty list."""
    import run_pipelines as rp
    from datasource import RSSDataSource

    ds = RSSDataSource(
        {"name": "empty", "display_name": "Empty", "category": "papers"},
        {"lookback_hours": 24},
    )
    merged, all_items = rp._merge_briefing_parts(ds, [])
    assert merged == ""
    assert all_items == []


def test_merge_briefing_parts_merges_multiple_parts():
    """Multiple parts merge under one header with sequential numbering.

    Text outside the numbered list stays where the model put it.  The
    batch-level highlight section this merge used to collect and relocate
    under one synthesized heading is gone from the prompts, so a
    highlight-looking tail is just part of its batch's block now.
    """
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "multi", "display_name": "Multi Source", "category": "papers"},
        {"lookback_hours": 24},
    )

    part1_content = (
        "## 📚 Multi Source 今日简报 (2026-05-14) - 2篇文章\n\n"
        "1. **Alpha**\n   > 摘要A\n\n"
        "2. **Beta**\n   > 摘要B\n\n"
        "🔭 **Today's Highlight**\n亮点1"
    )
    part2_content = (
        "## 📚 Multi Source 今日简报 (2026-05-14) - 2篇文章\n\n"
        "1. **Gamma**\n   > 摘要C\n\n"
        "2. **Delta**\n   > 摘要D"
    )
    items1 = [
        Item(title="Alpha", date="2026-05-14"),
        Item(title="Beta", date="2026-05-14"),
    ]
    items2 = [
        Item(title="Gamma", date="2026-05-14"),
        Item(title="Delta", date="2026-05-14"),
    ]

    merged, all_items = rp._merge_briefing_parts(
        ds, [(part1_content, items1), (part2_content, items2)]
    )

    # Should have one header with total count
    assert "4篇文章" in merged
    assert merged.count("## 📚") == 1  # only one header

    # Articles should be renumbered 1-4
    assert "1. **Alpha**" in merged
    assert "2. **Beta**" in merged
    assert "3. **Gamma**" in merged
    assert "4. **Delta**" in merged

    # Should NOT have duplicate "1." entries
    assert merged.count("1. **") == 1

    # No relocation and no synthesized highlight heading: part1's tail stays
    # ahead of part2's articles, exactly once.
    assert "🔭 **今日研究亮点汇总**" not in merged
    assert merged.count("🔭 **Today's Highlight**") == 1
    assert merged.index("亮点1") < merged.index("3. **Gamma**")

    # All items returned
    assert len(all_items) == 4


def test_merge_briefing_parts_joins_plain_parts():
    """Single-article parts (placeholder-style content) still merge."""
    import run_pipelines as rp
    from datasource import Item, RSSDataSource

    ds = RSSDataSource(
        {"name": "plain", "display_name": "Plain Source", "category": "papers"},
        {"lookback_hours": 24},
    )

    part1 = (
        "## 📚 Plain Source 今日简报 (2026-05-14) - 1篇文章\n\n"
        "1. **Paper A**\n   > 摘要"
    )
    part2 = (
        "## 📚 Plain Source 今日简报 (2026-05-14) - 1篇文章\n\n"
        "1. **Paper B**\n   > 摘要"
    )
    items1 = [Item(title="Paper A", date="2026-05-14")]
    items2 = [Item(title="Paper B", date="2026-05-14")]

    merged, all_items = rp._merge_briefing_parts(ds, [(part1, items1), (part2, items2)])

    assert "2篇文章" in merged
    assert "1. **Paper A**" in merged
    assert "2. **Paper B**" in merged
    assert len(all_items) == 2


def _make_dlut_news_sources_json(path, templates_extra=None):
    """Write a minimal sources.json with two dlut_news group sources + one recruitment source."""
    now = datetime.now()
    fresh_day = now.strftime("%d")
    fresh_ym = now.strftime("%Y-%m")
    html = (
        read_fixture("dlut_news_snippet.html")
        .replace("{FRESH_DAY}", fresh_day)
        .replace("{FRESH_YM}", fresh_ym)
        .replace("{OLD_DAY}", "01")
        .replace("{OLD_YM}", "2020-01")
    )
    # write html to a known path so fake_requests can serve it
    (path.parent / "dlut_zhxw.html").write_text(html, encoding="utf-8")
    (path.parent / "dlut_xsky.html").write_text(html, encoding="utf-8")

    import json

    data = {
        "defaults": {"lookback_hours": 48, "model": "stub/model"},
        "prompt_templates": {
            "university_news_unified": "Unified news: {items}",
            "recruitment": "Recruitment: {items}",
        },
        "sources": [
            {
                "name": "dlut_zhxw",
                "display_name": "大连理工大学 - 综合新闻",
                "category": "resource",
                "enabled": True,
                "news_group": "dlut_notices",
                "section": "综合新闻",
                "url": "https://news.dlut.test/zhxw.htm",
                "base_url": "https://news.dlut.test/",
                "selector": "li.bg-mask",
                "fields": {
                    "title": "h4 a",
                    "url": "h4 a[href]",
                    "date_day": "time > span",
                    "date_ym": "time",
                },
                "date_format": "dlut_news",
                "max_items": 10,
                "type": "scrape",
            },
            {
                "name": "dlut_xsky",
                "display_name": "大连理工大学 - 学术科研",
                "category": "resource",
                "enabled": True,
                "news_group": "dlut_notices",
                "section": "学术科研",
                "url": "https://news.dlut.test/xsky.htm",
                "base_url": "https://news.dlut.test/",
                "selector": "li.bg-mask",
                "fields": {
                    "title": "h4 a",
                    "url": "h4 a[href]",
                    "date_day": "time > span",
                    "date_ym": "time",
                },
                "date_format": "dlut_news",
                "max_items": 10,
                "type": "scrape",
            },
        ],
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return html


def test_pipeline_resource_unified_news_saves_single_file(
    monkeypatch, tmp_path, fake_requests, fake_call_ai
):
    """8 news sources → 1 dlut_notices_briefing file, recruitment untouched."""
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    sources_json = tmp_path / "sources.json"
    html = _make_dlut_news_sources_json(sources_json)

    monkeypatch.setattr(rp, "SOURCES_JSON", str(sources_json))
    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()

    fake_requests.register("https://news.dlut.test/zhxw.htm", FakeResponse(200, html))
    fake_requests.register("https://news.dlut.test/xsky.htm", FakeResponse(200, html))

    rp.run_pipeline_resource()

    today = rp.DATE  # the code dates files in Asia/Shanghai
    unified = BRIEFINGS_DIR / "resource" / f"dlut_notices_briefing_{today}.md"
    assert unified.exists(), "expected unified briefing file"
    body = unified.read_text(encoding="utf-8")
    assert "大连理工大学通知与资源" in body
    assert "[AI-SUMMARY]" in body

    # Individual source files must NOT exist
    for name in ("dlut_zhxw", "dlut_xsky"):
        assert not (
            BRIEFINGS_DIR / "resource" / f"{name}_briefing_{today}.md"
        ).exists(), f"{name} individual file should not exist"


def test_pipeline_resource_unified_news_idempotent(
    monkeypatch, fake_requests, fake_call_ai
):
    """Second run on same day skips unified news generation."""
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    monkeypatch.setattr(rp, "SOURCES_JSON", str(FIXTURES_DIR / "sources_min.json"))
    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()

    today = rp.DATE  # the code dates files in Asia/Shanghai
    resource_dir = BRIEFINGS_DIR / "resource"
    resource_dir.mkdir(parents=True, exist_ok=True)
    existing = resource_dir / f"dlut_notices_briefing_{today}.md"
    existing.write_text("# 大连理工大学通知与资源\n\nReal content.\n", encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise AssertionError("network should not be hit when skipping")

    import requests

    monkeypatch.setattr(requests, "get", boom)

    saved = rp.run_pipeline_resource()

    assert saved == 0
    assert existing.read_text(encoding="utf-8").startswith("# 大连理工大学通知与资源")


def test_pipeline_resource_url_dedup_across_sections(
    monkeypatch, tmp_path, fake_requests, fake_call_ai
):
    """Same URL appearing in two sections should only appear once in prompt."""
    import json
    import run_pipelines as rp

    from datetime import datetime

    now = datetime.now()
    fresh_day = now.strftime("%d")
    fresh_ym = now.strftime("%Y-%m")
    html = (
        read_fixture("dlut_news_snippet.html")
        .replace("{FRESH_DAY}", fresh_day)
        .replace("{FRESH_YM}", fresh_ym)
        .replace("{OLD_DAY}", "01")
        .replace("{OLD_YM}", "2020-01")
    )

    sources_json = tmp_path / "sources.json"
    sources_json.write_text(
        json.dumps(
            {
                "defaults": {"lookback_hours": 48, "model": "stub/model"},
                "prompt_templates": {"university_news_unified": "Unified: {items}"},
                "sources": [
                    {
                        "name": "src_a",
                        "display_name": "Section A",
                        "category": "resource",
                        "enabled": True,
                        "news_group": "dlut_notices",
                        "section": "综合新闻",
                        "url": "https://dlut.test/a",
                        "base_url": "https://dlut.test/",
                        "selector": "li.bg-mask",
                        "fields": {
                            "title": "h4 a",
                            "url": "h4 a[href]",
                            "date_day": "time > span",
                            "date_ym": "time",
                        },
                        "date_format": "dlut_news",
                        "max_items": 10,
                        "type": "scrape",
                    },
                    {
                        "name": "src_b",
                        "display_name": "Section B",
                        "category": "resource",
                        "enabled": True,
                        "news_group": "dlut_notices",
                        "section": "学术科研",
                        "url": "https://dlut.test/b",
                        "base_url": "https://dlut.test/",
                        "selector": "li.bg-mask",
                        "fields": {
                            "title": "h4 a",
                            "url": "h4 a[href]",
                            "date_day": "time > span",
                            "date_ym": "time",
                        },
                        "date_format": "dlut_news",
                        "max_items": 10,
                        "type": "scrape",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(rp, "SOURCES_JSON", str(sources_json))
    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()

    # Both sections return the same URL → should be deduped to 1 item total
    fake_requests.register("https://dlut.test/a", FakeResponse(200, html))
    fake_requests.register("https://dlut.test/b", FakeResponse(200, html))

    prompts_seen = []

    def capture_ai(prompt, **kwargs):
        prompts_seen.append(prompt)
        return "[AI-SUMMARY]"

    monkeypatch.setattr(rp, "call_ai", capture_ai)

    rp.run_pipeline_resource()

    assert prompts_seen, "AI should have been called"
    # The same URL should not appear twice in the prompt
    url_occurrences = prompts_seen[0].count("info/1234.htm")
    assert (
        url_occurrences <= 1
    ), f"duplicate URL in prompt: appeared {url_occurrences} times"


def test_pipeline_code_smoke(monkeypatch, fake_requests, fake_call_ai):
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    monkeypatch.setattr(rp, "SOURCES_JSON", str(FIXTURES_DIR / "sources_min.json"))

    fake_requests.register(
        "https://github.com/trending",
        FakeResponse(status=200, text=read_fixture("github_trending.html")),
    )

    saved = rp.run_pipeline_code()

    assert saved == 1
    today = rp.DATE  # the code dates files in Asia/Shanghai
    out_file = BRIEFINGS_DIR / "code" / f"github_trending_briefing_{today}.md"
    assert out_file.exists()
    body = out_file.read_text(encoding="utf-8")
    assert body.startswith("# GitHub Trending")
    assert "[AI-SUMMARY]" in body


def test_pipeline_code_skips_when_briefing_already_exists(
    monkeypatch, fake_requests, fake_call_ai
):
    """If today's briefing is already saved, pipeline 2 should not re-fetch or re-call AI."""
    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    monkeypatch.setattr(rp, "SOURCES_JSON", str(FIXTURES_DIR / "sources_min.json"))

    today = rp.DATE  # the code dates files in Asia/Shanghai
    code_dir = BRIEFINGS_DIR / "code"
    code_dir.mkdir(parents=True, exist_ok=True)
    existing = code_dir / f"github_trending_briefing_{today}.md"
    existing.write_text("# GitHub Trending\n\nreal content.\n", encoding="utf-8")

    # Register a response that would fail the test if actually fetched.
    def _boom(*args, **kwargs):
        raise AssertionError("network should not be hit when skipping")

    import requests

    monkeypatch.setattr(requests, "get", _boom)

    rp.FORCE_ALL = False
    rp.FORCE_SOURCES = set()
    saved = rp.run_pipeline_code()

    assert saved == 0
    # File stays intact (not overwritten).
    assert existing.read_text(encoding="utf-8").startswith("# GitHub Trending")


def test_pipeline_code_skips_when_fetch_fails(monkeypatch, fake_requests, fake_call_ai):
    """When the scraper raises after retries, pipeline writes a placeholder file."""
    import requests

    import run_pipelines as rp
    from paths import BRIEFINGS_DIR

    monkeypatch.setattr(rp, "SOURCES_JSON", str(FIXTURES_DIR / "sources_min.json"))

    def boom(*args, **kwargs):
        raise requests.RequestException("boom")

    monkeypatch.setattr(requests, "get", boom)

    saved = rp.run_pipeline_code()
    assert saved == 1
    today = rp.DATE  # the code dates files in Asia/Shanghai
    placeholder = BRIEFINGS_DIR / "code" / f"github_trending_briefing_{today}.md"
    assert placeholder.exists()
    assert "⚠️ 获取失败" in placeholder.read_text(encoding="utf-8")


# -----------------------------------------------------------------
# _filter_sources helper
# -----------------------------------------------------------------


def test_filter_sources_by_category_and_type():
    """_filter_sources returns enabled sources matching category and types."""
    import run_pipelines as rp

    cfg = {
        "sources": [
            {"name": "nature", "type": "rss", "category": "papers", "enabled": True},
            {"name": "science", "type": "rss", "category": "papers", "enabled": True},
            {
                "name": "arxiv_cs_ai",
                "type": "rss",
                "category": "arxiv",
                "enabled": True,
            },
            {
                "name": "latent_space",
                "type": "rss",
                "category": "ai_news",
                "enabled": True,
            },
            {"name": "skxjz", "type": "scrape", "category": "papers", "enabled": True},
            {
                "name": "disabled_source",
                "type": "rss",
                "category": "papers",
                "enabled": False,
            },
        ]
    }

    # Filter papers RSS
    result = rp._filter_sources(cfg, "papers", "rss")
    names = [s["name"] for s in result]
    assert "nature" in names
    assert "science" in names
    assert "arxiv_cs_ai" not in names
    assert "skxjz" not in names  # scrape, not rss
    assert "disabled_source" not in names

    # Filter papers scrape+api
    result = rp._filter_sources(cfg, "papers", "scrape", "api")
    assert [s["name"] for s in result] == ["skxjz"]

    # Filter arxiv RSS
    result = rp._filter_sources(cfg, "arxiv", "rss")
    assert [s["name"] for s in result] == ["arxiv_cs_ai"]

    # Filter empty category
    result = rp._filter_sources(cfg, "code", "rss")
    assert result == []


# ---------------------------------------------------------------------------
# DeepSeek API key loading
# ---------------------------------------------------------------------------


def test_load_deepseek_key_from_env_var_when_no_dotenv(tmp_path, monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))  # empty dir → no .env
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-test")

    assert rp.load_deepseek_key() == "sk-deepseek-test"


def test_load_deepseek_key_exits_when_missing(tmp_path, monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    with pytest.raises(SystemExit):
        rp.load_deepseek_key()


def test_load_deepseek_key_prefers_dotenv_over_env(tmp_path, monkeypatch):
    import run_pipelines as rp

    _write_env(tmp_path, "DEEPSEEK_API_KEY=sk-from-dotenv\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-env")

    assert rp.load_deepseek_key() == "sk-from-dotenv"


def test_load_deepseek_key_skips_placeholder_values(tmp_path, monkeypatch):
    import run_pipelines as rp

    _write_env(tmp_path, "DEEPSEEK_API_KEY=your_api_key_here\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real")

    assert rp.load_deepseek_key() == "sk-real"


# ---------------------------------------------------------------------------
# Dual-provider call_ai — DeepSeek primary, Zhipu GLM fallback
# ---------------------------------------------------------------------------


def test_call_ai_uses_deepseek_primary_glm_fallback(tmp_path, monkeypatch):
    """Primary calls api.deepseek.com (3 tries), fallback calls open.bigmodel.cn."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")

    import run_pipelines as rp

    logs: list[str] = []
    calls: list[tuple[str, dict]] = []

    def fake_post(url, *args, **kwargs):
        calls.append((url, kwargs.get("json") or {}))
        if "deepseek" in url:
            raise rp.requests.RequestException("deepseek transient error")
        return _StubAIResponse(content="glm fallback reply", finish_reason="stop")

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))  # no .env to read
    monkeypatch.setattr(rp, "_get_glm_key", lambda: "sk-glm")
    monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-ds")
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))
    monkeypatch.setattr(rp.requests, "post", fake_post)

    result = rp.call_ai("summarise", max_tokens=1200)

    assert result == "glm fallback reply"
    deepseek_calls = [u for u, _ in calls if "deepseek" in u]
    glm_calls = [(u, body) for u, body in calls if "bigmodel.cn" in u]
    assert len(deepseek_calls) == 3, f"expected 3 deepseek attempts, got {calls}"
    assert len(glm_calls) == 1, f"expected 1 glm attempt, got {calls}"
    assert glm_calls[0][1]["model"] == "glm-5.3-flash", glm_calls[0][1]
    # GLM always thinks and bills thinking against max_tokens — the fallback
    # must ask for the cheap level; the primary must not receive the field.
    assert glm_calls[0][1]["reasoning_effort"] == "low", glm_calls[0][1]
    primary_bodies = [body for u, body in calls if "deepseek" in u]
    assert all("reasoning_effort" not in b for b in primary_bodies), primary_bodies
    assert "switching to fallback" in "\n".join(logs)


def test_call_ai_skips_fallback_when_glm_key_missing(monkeypatch):
    """No GLM_API_KEY disables the fallback instead of firing a tokenless request."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")
    monkeypatch.delenv("GLM_API_KEY", raising=False)

    import run_pipelines as rp

    call_urls: list[str] = []

    def fake_post(url, *args, **kwargs):
        call_urls.append(url)
        raise rp.requests.RequestException("deepseek transient error")

    monkeypatch.setattr(rp, "_get_glm_key", lambda: "")
    monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-ds")
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rp, "log", lambda msg: None)
    monkeypatch.setattr(rp.requests, "post", fake_post)

    with pytest.raises(ValueError) as excinfo:
        rp.call_ai("summarise", max_tokens=1200)

    assert "GLM_API_KEY not configured" in str(excinfo.value)
    assert len(call_urls) == 3, f"fallback must not fire, got {call_urls}"
    assert all("bigmodel.cn" not in u for u in call_urls)


# ---------------------------------------------------------------------------
# Credential loading — placeholder rejection on every source
# ---------------------------------------------------------------------------


def test_load_glm_key_rejects_env_placeholder(tmp_path, monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))  # empty dir → no .env
    monkeypatch.setenv("GLM_API_KEY", "your_glm_key_here")

    assert rp.load_glm_key() == ""


def test_load_deepseek_key_rejects_env_placeholder(tmp_path, monkeypatch):
    """The literal is the one .env.example actually ships, not a tidy variant."""
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-your_deepseek_key_here")

    with pytest.raises(SystemExit):
        rp.load_deepseek_key()


def test_load_deepseek_key_rejects_dotenv_placeholder(tmp_path, monkeypatch):
    """Same shipped literal, reached through the .env branch."""
    import run_pipelines as rp

    _write_env(tmp_path, "DEEPSEEK_API_KEY=sk-your_deepseek_key_here\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    with pytest.raises(SystemExit):
        rp.load_deepseek_key()


def test_load_glm_key_rejects_dotenv_placeholder(tmp_path, monkeypatch):
    """The same rejection, reached through the .env branch."""
    import run_pipelines as rp

    _write_env(tmp_path, "GLM_API_KEY=sk-your_glm_key_here\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("GLM_API_KEY", raising=False)

    assert rp.load_glm_key() == ""


def test_load_glm_key_rejects_a_literal_that_only_contains_the_marker(
    tmp_path, monkeypatch
):
    """The shipped GLM placeholder starts with your_, so it cannot tell the two
    predicates apart. This literal only contains the marker -- and can."""
    import run_pipelines as rp

    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))  # empty dir -> no .env
    monkeypatch.setenv("GLM_API_KEY", "sk-your_glm_key_here")

    assert rp.load_glm_key() == ""


def test_manual_parse_reads_the_value_not_the_whole_line(tmp_path, monkeypatch):
    """A real key trailed by a comment mentioning your_ must not be rejected."""
    import sys

    import run_pipelines as rp

    _write_env(tmp_path, "DEEPSEEK_API_KEY=sk-real-value  # was your_api_key_here\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setitem(sys.modules, "dotenv", None)  # force the ImportError path

    assert rp.load_deepseek_key() == "sk-real-value"


def test_manual_parse_reads_the_glm_value_not_the_whole_line(tmp_path, monkeypatch):
    """Same fix on the GLM loader, which has its own copy of the parser."""
    import sys

    import run_pipelines as rp

    _write_env(tmp_path, "GLM_API_KEY=sk-real-glm  # was your_glm_key_here\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("GLM_API_KEY", raising=False)
    monkeypatch.setitem(sys.modules, "dotenv", None)

    assert rp.load_glm_key() == "sk-real-glm"


# ---------------------------------------------------------------------------
# Error logging — credential redaction and response-body excerpt
# ---------------------------------------------------------------------------


def test_call_ai_redacts_credential_from_error_log(monkeypatch):
    """A credential echoed inside an exception must never reach the log."""
    import run_pipelines as rp

    logs: list[str] = []
    monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-super-secret")
    monkeypatch.setattr(rp, "_get_glm_key", lambda: "")
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))

    def fake_post(url, *args, **kwargs):
        raise rp.requests.exceptions.InvalidHeader(
            "Invalid leading whitespace, reserved character(s), or return "
            "character(s) in header value: 'Bearer sk-super-secret'"
        )

    monkeypatch.setattr(rp.requests, "post", fake_post)

    with pytest.raises(ValueError):
        rp.call_ai("prompt", max_tokens=1200)

    assert logs, "expected at least one logged attempt"
    assert "sk-super-secret" not in "\n".join(logs)


# ---------------------------------------------------------------------------
# Fallback model id — migration warning
# ---------------------------------------------------------------------------


def test_warns_when_fallback_model_looks_like_openrouter(monkeypatch):
    import run_pipelines as rp

    logs: list[str] = []
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))

    rp._warn_if_fallback_looks_like_openrouter("moonshotai/kimi-k2.5")

    assert any("OpenRouter" in m for m in logs), logs


def test_no_warning_for_native_glm_model(monkeypatch):
    import run_pipelines as rp

    logs: list[str] = []
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))

    rp._warn_if_fallback_looks_like_openrouter("glm-5.3-flash")

    assert logs == []


def test_main_wires_its_startup_warnings(monkeypatch):
    """Pin the call sites: a helper nothing calls is a helper that does nothing.

    Both states of the key are exercised, so nesting one warning inside the
    other's condition cannot pass.
    """
    import sys

    import run_pipelines as rp

    monkeypatch.setattr(
        rp, "_resolve_fallback_model", lambda explicit: "moonshotai/kimi-k2.5"
    )
    for name in (
        "run_pipeline_papers",
        "run_pipeline_ai_news",
        "run_pipeline_arxiv",
        "run_pipeline_code",
        "run_pipeline_resource",
    ):
        monkeypatch.setattr(rp, name, lambda: 0)
    monkeypatch.setattr(sys, "argv", ["run_pipelines.py", "--pipeline", "1"])

    for key in ("", "sk-glm"):
        logs: list[str] = []
        monkeypatch.setattr(rp, "log", lambda msg, _l=logs: _l.append(msg))
        monkeypatch.setattr(rp, "_get_glm_key", lambda k=key: k)

        rp.main()

        joined = "\n".join(logs)
        assert "OpenRouter" in joined, (key, joined)
        if not key:
            assert "GLM_API_KEY" in joined, joined


def test_call_ai_redacts_the_provider_supplied_finish_reason(monkeypatch):
    """finish_reason is provider-controlled text and also reaches the log."""
    import run_pipelines as rp

    logs: list[str] = []
    monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-super-secret")
    monkeypatch.setattr(rp, "_get_glm_key", lambda: "")
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))
    monkeypatch.setattr(
        rp.requests,
        "post",
        lambda *a, **k: _StubAIResponse(
            content="", finish_reason="sk-super-secret\u2028[WARN] forged"
        ),
    )

    with pytest.raises(ValueError):
        rp.call_ai("prompt", max_tokens=1200)

    joined = "\n".join(logs)
    assert "finish_reason=" in joined, joined
    assert "sk-super-secret" not in joined, joined
    assert all(len(m.splitlines()) == 1 for m in logs), logs


def test_call_ai_redacts_and_flattens_the_fallback_finish_reason(monkeypatch):
    """The fallback loop's incomplete-response log is its own site."""
    import run_pipelines as rp

    logs: list[str] = []
    monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-ds")
    monkeypatch.setattr(rp, "_get_glm_key", lambda: "sk-glm-secret")
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))

    def fake_post(url, *args, **kwargs):
        if "deepseek" in url:
            raise rp.requests.RequestException("deepseek transient error")
        return _StubAIResponse(
            content="", finish_reason="sk-glm-secret\u2028[WARN] forged"
        )

    monkeypatch.setattr(rp.requests, "post", fake_post)

    with pytest.raises(ValueError):
        rp.call_ai("prompt", max_tokens=1200)

    joined = "\n".join(logs)
    assert "attempt 1/2" in joined, joined
    assert "sk-glm-secret" not in joined, joined
    assert all(len(m.splitlines()) == 1 for m in logs), logs


def test_call_ai_logs_the_provider_error_message_without_a_finish_reason(
    monkeypatch,
):
    """That branch was dead while finish_reason was pre-coerced to "unknown"."""
    import run_pipelines as rp

    class _Raw:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [{"message": {"content": ""}}],
                "error": {"message": "model not found"},
            }

    logs: list[str] = []
    monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-ds")
    monkeypatch.setattr(rp, "_get_glm_key", lambda: "")
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rp, "log", lambda msg, _l=logs: _l.append(msg))
    monkeypatch.setattr(rp.requests, "post", lambda *a, **k: _Raw())

    with pytest.raises(ValueError):
        rp.call_ai("prompt", max_tokens=1200)

    assert "finish_reason=model not found" in "\n".join(logs), logs


def test_call_ai_survives_a_malformed_provider_response(monkeypatch):
    """A provider can return a non-string finish_reason or a non-dict error.

    These fields feed the log line, so a bad type must not abort the call on
    its first attempt -- the retry ladder and the fallback still have a job.
    """
    import run_pipelines as rp

    class _Raw:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    payloads = [
        {"choices": [{"message": {"content": ""}, "finish_reason": 7}]},
        {"choices": [{"message": {"content": ""}}], "error": "boom"},
        {"choices": [{"message": {"content": ""}}], "error": {"message": 12345}},
    ]

    for payload in payloads:
        logs: list[str] = []
        monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-ds")
        monkeypatch.setattr(rp, "_get_glm_key", lambda: "")
        monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
        monkeypatch.setattr(rp, "log", lambda msg, _l=logs: _l.append(msg))
        monkeypatch.setattr(rp.requests, "post", lambda *a, _p=payload, **k: _Raw(_p))

        with pytest.raises(ValueError):  # not TypeError/AttributeError
            rp.call_ai("prompt", max_tokens=1200)

        assert logs, payload


def test_call_ai_redacts_glm_credential_from_error_log(monkeypatch):
    """The fallback loop guards the GLM key; that needs its own regression test."""
    import run_pipelines as rp

    logs: list[str] = []
    monkeypatch.setattr(rp, "_get_deepseek_key", lambda: "sk-ds")
    monkeypatch.setattr(rp, "_get_glm_key", lambda: "sk-glm-super-secret")
    monkeypatch.setattr(rp.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))

    def fake_post(url, *args, **kwargs):
        if "deepseek" in url:
            raise rp.requests.RequestException("deepseek transient error")
        raise rp.requests.exceptions.InvalidHeader(
            "Invalid leading whitespace, reserved character(s), or return "
            "character(s) in header value: 'Bearer sk-glm-super-secret'"
        )

    monkeypatch.setattr(rp.requests, "post", fake_post)

    with pytest.raises(ValueError):
        rp.call_ai("prompt", max_tokens=1200)

    joined = "\n".join(logs)
    assert "switching to fallback" in joined
    # Assert the attempt was logged at all, so deleting the log line cannot
    # satisfy the absence check below by logging nothing.
    assert "attempt 1/2" in joined, joined
    assert "sk-glm-super-secret" not in joined, joined


def test_read_dotenv_value_manual_branch(tmp_path, monkeypatch):
    """The python-dotenv-free path, which had no coverage at all."""
    import sys

    import run_pipelines as rp

    _write_env(tmp_path, "DAILYINFO_FALLBACK_MODEL=glm-manual\n")
    monkeypatch.setattr(rp, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setitem(sys.modules, "dotenv", None)

    assert rp._read_dotenv_value("DAILYINFO_FALLBACK_MODEL") == "glm-manual"


def test_only_the_deep_content_prompt_keeps_markdown_in_the_summary(monkeypatch):
    """The JSON envelope is strict everywhere, but only the deep-content call
    carries the Markdown that shapes the digest on Discord and the Web."""
    import json
    from types import SimpleNamespace

    import run_pipelines as rp
    from datasource import Item as PipelineItem
    from publication import PublicationRunCollector
    from publication.pipeline import MARKDOWN_SUMMARY_CONTRACT

    prompts: list[str] = []

    def capturing_call_ai(prompt, **_kwargs):
        prompts.append(prompt)
        # A literal newline inside the JSON string: only the deep-content
        # path is allowed to accept it (allow_literal_newlines).
        return (
            '{"items":[{"source_ref":"item-0001",'
            '"summary":"## 🧠 模型进展\n- 第一条\n- 第二条",'
            '"why_it_matters":null,"tags":[]}]}'
        )

    def strict_call_ai(prompt, **_kwargs):
        prompts.append(prompt)
        return json.dumps(
            {
                "items": [
                    {
                        "source_ref": "item-0001",
                        "summary": "一句话摘要",
                        "why_it_matters": None,
                        "tags": [],
                    }
                ]
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(rp, "call_ai", capturing_call_ai)
    monkeypatch.setattr(rp, "PUBLICATION_INTEGRATION", True)

    digest_item = PipelineItem(
        title="AI newsletter item",
        date=rp.DATE,
        url="https://news.smol.ai/p/item-1",
        content="Long raw newsletter content.",
    )
    digest_ds = SimpleNamespace(
        name="latent_space",
        category="ai_news",
        fetch=lambda: [digest_item],
        commit_seen=lambda values: None,
    )
    collector = PublicationRunCollector("ai_news")
    rp._process_deep_content_source_publication(
        digest_ds,
        {"prompt_template": "latent_space_ainews"},
        "stub/model",
        {"latent_space_ainews": "总结：{content}"},
        collector,
    )

    assert len(prompts) == 1
    assert MARKDOWN_SUMMARY_CONTRACT in prompts[0]
    assert "no prose and no Markdown" not in prompts[0]
    # The sectioned Markdown survives the JSON round-trip into the body.
    assert "## 🧠 模型进展\n- 第一条\n- 第二条" in collector.body

    prompts.clear()
    monkeypatch.setattr(rp, "call_ai", strict_call_ai)
    paper_item = PipelineItem(
        title="A paper",
        date=rp.DATE,
        url="https://example.org/paper/1",
        content="raw source content",
    )
    paper_ds = SimpleNamespace(
        name="fixture_papers",
        category="papers",
        display_name="Fixture Papers",
        lookback_hours=24,
        _total_before_filter=1,
        fetch=lambda: [paper_item],
        get_batches=lambda values: [values],
        format_items=lambda values: values[0].title,
        commit_seen=lambda values: None,
    )
    rp._process_regular_source(
        paper_ds,
        {},
        "stub/model",
        {"one_line_summary": "Summarize {count}: {article_list}"},
        "one_line_summary",
        PublicationRunCollector("papers"),
    )

    assert len(prompts) == 1
    assert "no prose and no Markdown" in prompts[0]
    assert MARKDOWN_SUMMARY_CONTRACT not in prompts[0]


def test_the_deep_content_retry_keeps_markdown_in_the_summary(monkeypatch):
    """The retry rides the same relaxed contract as the first call: a digest
    that only arrived on the retry must not be rejected by a stricter parse."""
    from types import SimpleNamespace

    import run_pipelines as rp
    from datasource import Item as PipelineItem
    from paths import BRIEFINGS_DIR
    from publication import PublicationRunCollector

    calls = {"n": 0}

    def flaky_call_ai(prompt, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return "1. legacy markdown, not the JSON contract"
        return (
            '{"items":[{"source_ref":"item-0001",'
            '"summary":"## 🧠 模型进展\n- 第一条","why_it_matters":null,"tags":[]}]}'
        )

    monkeypatch.setattr(rp, "call_ai", flaky_call_ai)
    item = PipelineItem(
        title="AI newsletter item",
        date=rp.DATE,
        url="https://news.smol.ai/p/item-1",
        content="Long raw content.",
    )
    ds = SimpleNamespace(
        name="latent_space",
        category="ai_news",
        display_name="Latent Space",
        fetch=lambda: [item],
        commit_seen=lambda values: None,
    )
    collector = PublicationRunCollector("ai_news")

    assert (
        rp._process_deep_content_source_publication(ds, {}, "stub/model", {}, collector)
        == 1
    )

    retry_file = (
        BRIEFINGS_DIR / "ai_news" / f"latent_space_briefing_{rp.DATE}_retry1.md"
    )
    assert retry_file.exists()
    assert "## 🧠 模型进展\n- 第一条" in retry_file.read_text(encoding="utf-8")
    assert not (
        BRIEFINGS_DIR / "ai_news" / f"latent_space_briefing_{rp.DATE}_failed1.md"
    ).exists()


def test_conference_sources_respect_enabled_and_source_filter(monkeypatch):
    import run_pipelines as rp

    cfg = {
        "sources": [
            {"name": "a", "category": "conference", "type": "api", "enabled": True},
            {"name": "b", "category": "conference", "type": "api", "enabled": False},
            {"name": "c", "category": "conference", "type": "api"},
            {"name": "d", "category": "papers", "type": "rss", "enabled": True},
        ]
    }
    monkeypatch.setattr(rp, "SOURCE_FILTER", set())
    assert [s["name"] for s in rp._conference_sources(cfg)] == ["a", "c"]

    monkeypatch.setattr(rp, "SOURCE_FILTER", {"c"})
    assert [s["name"] for s in rp._conference_sources(cfg)] == ["c"]


def test_conference_stats_sources_include_stats_only_and_respect_filter(monkeypatch):
    import run_pipelines as rp

    cfg = {
        "sources": [
            {
                "name": "openreview_iclr_2027",
                "category": "conference",
                "type": "api",
                "enabled": True,
            },
            {
                "name": "iclr_2026_stats",
                "category": "conference",
                "type": "api",
                "enabled": True,
                "stats_only": True,
                "stats": {"enabled": True},
            },
            {
                "name": "icml_2026_stats",
                "category": "conference",
                "type": "api",
                "enabled": True,
                "stats_only": True,
                "stats": {"enabled": False},
            },
        ]
    }
    monkeypatch.setattr(rp, "SOURCE_FILTER", set())
    assert [s["name"] for s in rp._conference_sources(cfg)] == ["openreview_iclr_2027"]
    assert [s["name"] for s in rp._conference_stats_sources(cfg)] == ["iclr_2026_stats"]

    monkeypatch.setattr(rp, "SOURCE_FILTER", {"iclr_2026_stats"})
    assert rp._conference_sources(cfg) == []
    assert [s["name"] for s in rp._conference_stats_sources(cfg)] == ["iclr_2026_stats"]


def test_run_pipeline_conference_runs_stats_only_sources_without_review_sync(
    monkeypatch,
):
    import run_pipelines as rp
    import conference_stats

    cfg = {
        "sources": [
            {
                "name": "openreview_iclr_2027",
                "category": "conference",
                "type": "api",
                "enabled": True,
            },
            {
                "name": "iclr_2026_stats",
                "category": "conference",
                "type": "api",
                "enabled": True,
                "stats_only": True,
                "stats": {"enabled": True},
            },
        ]
    }
    monkeypatch.setattr(rp, "_load_sources", lambda: (cfg, {}, {}))
    monkeypatch.setattr(rp, "SOURCE_FILTER", {"iclr_2026_stats"})
    monkeypatch.setattr(rp, "_conference_credentials_present", lambda: True)

    def fail_review_sync(*_args, **_kwargs):
        raise AssertionError("stats-only source must not run review sync")

    monkeypatch.setattr(rp, "sync_source", fail_review_sync)
    monkeypatch.setattr(rp, "OpenReviewRuntime", fail_review_sync)
    calls = []
    monkeypatch.setattr(
        conference_stats,
        "run_conference_stats",
        lambda **kwargs: calls.append(kwargs)
        or [
            {
                "source": "iclr_2026_stats",
                "status": "updated",
                "snapshot_id": "iclr_2026_stats:2026-12-15:main",
            }
        ],
    )

    assert rp.run_pipeline_conference() == 1
    assert calls and [item["name"] for item in calls[0]["source_cfgs"]] == [
        "iclr_2026_stats"
    ]
    assert [item["name"] for item in calls[0]["publish_source_cfgs"]] == [
        "openreview_iclr_2027",
        "iclr_2026_stats",
    ]


def test_main_exits_zero_for_a_successful_stats_only_conference_run(monkeypatch):
    import sys

    import run_pipelines as rp
    import conference_stats

    cfg = {
        "sources": [
            {
                "name": "iclr_2026_stats",
                "category": "conference",
                "type": "api",
                "enabled": True,
                "stats_only": True,
                "stats": {"enabled": True},
            }
        ]
    }
    monkeypatch.setattr(rp, "_load_sources", lambda: (cfg, {}, {}))
    monkeypatch.setattr(rp, "SOURCE_FILTER", set())
    monkeypatch.setattr(rp, "_conference_credentials_present", lambda: True)
    monkeypatch.setattr(rp, "_get_glm_key", lambda: "")
    monkeypatch.setattr(
        rp, "_warn_if_fallback_looks_like_openrouter", lambda _model: None
    )
    monkeypatch.setattr(rp, "log", lambda _message: None)
    monkeypatch.setattr(sys, "argv", ["run_pipelines.py", "--pipeline", "6"])
    monkeypatch.setattr(
        conference_stats,
        "run_conference_stats",
        lambda **_kwargs: [
            {
                "source": "iclr_2026_stats",
                "status": "updated",
                "snapshot_id": "iclr_2026_stats:2026-12-15:main",
            }
        ],
    )

    assert rp.main() == 0


def test_run_pipeline_conference_counts_clean_sources(monkeypatch):
    from types import SimpleNamespace

    import run_pipelines as rp
    from conference_sync import SourceResult

    cfg = {
        "sources": [
            {"name": "a", "category": "conference", "type": "api", "enabled": True},
            {"name": "b", "category": "conference", "type": "api", "enabled": True},
        ]
    }
    monkeypatch.setattr(rp, "_load_sources", lambda: (cfg, {}, {}))
    monkeypatch.setattr(
        rp,
        "ConferenceStore",
        lambda *_args, **_kwargs: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        rp,
        "OpenReviewRuntime",
        lambda _cfg: SimpleNamespace(
            provider=lambda _cfg: object(),
            close=lambda: None,
        ),
    )
    seen = []

    def fake_sync(**kwargs):
        seen.append((kwargs["source_cfg"]["name"], kwargs.get("call_ai")))
        return SourceResult(source=kwargs["source_cfg"]["name"], outcome="NOT_DUE")

    monkeypatch.setattr(rp, "sync_source", fake_sync)
    monkeypatch.setattr(rp, "SOURCE_FILTER", set())
    monkeypatch.setattr(rp, "_conference_credentials_present", lambda: True)

    assert rp.run_pipeline_conference() == 2
    assert [name for name, _ in seen] == ["a", "b"]
    assert all(callback is rp.call_ai for _, callback in seen)


def test_run_pipeline_conference_raises_when_a_source_fails(monkeypatch):
    from types import SimpleNamespace

    import run_pipelines as rp
    from conference_sync import SourceResult

    cfg = {
        "sources": [
            {"name": "a", "category": "conference", "type": "api", "enabled": True}
        ]
    }
    monkeypatch.setattr(rp, "_load_sources", lambda: (cfg, {}, {}))
    monkeypatch.setattr(
        rp,
        "ConferenceStore",
        lambda *_args, **_kwargs: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        rp,
        "OpenReviewRuntime",
        lambda _cfg: SimpleNamespace(
            provider=lambda _cfg: object(),
            close=lambda: None,
        ),
    )
    monkeypatch.setattr(
        rp,
        "sync_source",
        lambda **_kwargs: SourceResult(source="a", outcome="AUTH_REQUIRED", fatal=True),
    )
    monkeypatch.setattr(rp, "SOURCE_FILTER", set())
    monkeypatch.setattr(rp, "_conference_credentials_present", lambda: True)

    with pytest.raises(RuntimeError, match="AUTH_REQUIRED"):
        rp.run_pipeline_conference()


def test_run_pipeline_conference_returns_zero_without_sources(monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "_load_sources", lambda: ({"sources": []}, {}, {}))
    monkeypatch.setattr(rp, "SOURCE_FILTER", set())

    assert rp.run_pipeline_conference() == 0


def test_run_pipeline_conference_skips_without_credentials(monkeypatch):
    import run_pipelines as rp

    cfg = {
        "sources": [
            {"name": "a", "category": "conference", "type": "api", "enabled": True}
        ]
    }
    monkeypatch.setattr(rp, "_load_sources", lambda: (cfg, {}, {}))
    monkeypatch.setattr(rp, "SOURCE_FILTER", set())
    monkeypatch.setattr(rp, "_conference_credentials_present", lambda: False)

    assert rp.run_pipeline_conference() == 0


def test_run_pipeline_conference_runs_stats_without_credentials(monkeypatch):
    import run_pipelines as rp
    import conference_stats

    cfg = {
        "sources": [
            {
                "name": "openreview_neurips_2026",
                "category": "conference",
                "type": "api",
                "enabled": True,
                "stats": {"enabled": True},
            },
            {
                "name": "openreview_icml_2026",
                "category": "conference",
                "type": "api",
                "enabled": True,
                "stats": {"enabled": True},
            },
        ]
    }
    monkeypatch.setattr(rp, "_load_sources", lambda: (cfg, {}, {}))
    monkeypatch.setattr(rp, "SOURCE_FILTER", {"openreview_neurips_2026"})
    monkeypatch.setattr(rp, "_conference_credentials_present", lambda: False)
    calls = []
    monkeypatch.setattr(
        conference_stats,
        "run_conference_stats",
        lambda **kwargs: calls.append(kwargs)
        or [
            {
                "source": "openreview_neurips_2026",
                "status": "updated",
                "snapshot_id": "openreview_neurips_2026:2026-12-15:main",
            }
        ],
    )

    assert rp.run_pipeline_conference() == 0
    assert calls and [item["name"] for item in calls[0]["source_cfgs"]] == [
        "openreview_neurips_2026"
    ]
    assert [item["name"] for item in calls[0]["publish_source_cfgs"]] == [
        "openreview_neurips_2026",
        "openreview_icml_2026",
    ]


def test_conference_credentials_accept_email_or_legacy_username(monkeypatch):
    import run_pipelines as rp

    monkeypatch.setattr(rp, "_read_env_value", lambda _key: "")
    for key in (
        "OPENREVIEW_EMAIL",
        "OPENREVIEW_USERNAME",
        "OPENREVIEW_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("OPENREVIEW_EMAIL", "user@example.com")
    monkeypatch.setenv("OPENREVIEW_PASSWORD", "secret")
    assert rp._conference_credentials_present() is True

    monkeypatch.delenv("OPENREVIEW_EMAIL")
    monkeypatch.setenv("OPENREVIEW_USERNAME", "legacy@example.com")
    assert rp._conference_credentials_present() is True

    monkeypatch.delenv("OPENREVIEW_PASSWORD")
    assert rp._conference_credentials_present() is False


def test_pipeline_registry_includes_funding():
    import run_pipelines as rp

    assert rp.DEFAULT_PIPELINES == (1, 2, 3, 4, 5, 6, 7)
    assert rp.pipeline_registry()[7] is rp.run_pipeline_funding


_ARXIV_FEED = "https://rss.arxiv.org/rss/cs.AI"
_SPC_MTIME = 1_700_000_000.0


def _arxiv_rss_source(rss_db):
    from datasource import RSSDataSource

    return RSSDataSource(
        {
            "name": "arxiv_cs_ai",
            "display_name": "arXiv CS.AI",
            "type": "rss",
            "category": "arxiv",
            "url": _ARXIV_FEED,
        },
        {},
        db=rss_db,
    )


def _write_feed_cache(
    cache_dir,
    *,
    stem: str,
    url: str = _ARXIV_FEED,
    item: bool = False,
    ttl_seconds: int = 3600,
):
    cache_dir.mkdir(parents=True, exist_ok=True)
    spc = cache_dir / f"{stem}.spc"
    html = cache_dir / f"{stem}.html"
    parts = [url]
    if item:
        parts.append('s:4:"item";')
    expiration = int(_SPC_MTIME) + ttl_seconds
    parts.append(f's:21:"cache_expiration_time";i:{expiration};')
    spc.write_text(" ".join(parts), encoding="utf-8")
    html.write_text("<rss>cached</rss>", encoding="utf-8")
    os.utime(spc, (_SPC_MTIME, _SPC_MTIME))
    return spc, html


def test_publication_empty_rss_heals_empty_spc_cache(rss_db, monkeypatch):
    import run_pipelines as rp
    from paths import FRESHRSS_DATA, STATE_DIR
    from publication import PublicationRunCollector

    ds = _arxiv_rss_source(rss_db)
    monkeypatch.setattr(ds, "fetch", lambda: [])
    committed = []
    monkeypatch.setattr(ds, "commit_seen", lambda items: committed.append(list(items)))
    logs = []
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))
    spc, html = _write_feed_cache(FRESHRSS_DATA / "cache", stem="empty")

    rp._process_regular_source_publication(
        ds,
        ds.config,
        "deepseek-v4-flash",
        {"one_line_summary": "summarize {article_list}"},
        "one_line_summary",
        PublicationRunCollector("arxiv"),
    )

    assert not spc.exists()
    assert not html.exists()
    assert any("[WARN]" in msg and "cleared" in msg for msg in logs)
    assert committed == []
    assert not (STATE_DIR / "arxiv_cs_ai_seen.json").exists()


def test_publication_empty_rss_heals_oversized_ttl_cache(rss_db, monkeypatch):
    import run_pipelines as rp
    from paths import FRESHRSS_DATA
    from publication import PublicationRunCollector

    ds = _arxiv_rss_source(rss_db)
    monkeypatch.setattr(ds, "fetch", lambda: [])
    committed = []
    monkeypatch.setattr(ds, "commit_seen", lambda items: committed.append(list(items)))
    logs = []
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))
    spc, html = _write_feed_cache(
        FRESHRSS_DATA / "cache", stem="oversized", item=True, ttl_seconds=86397
    )

    rp._process_regular_source_publication(
        ds,
        ds.config,
        "deepseek-v4-flash",
        {"one_line_summary": "summarize {article_list}"},
        "one_line_summary",
        PublicationRunCollector("arxiv"),
    )

    assert not spc.exists()
    assert not html.exists()
    assert any("[WARN]" in msg and "cleared" in msg for msg in logs)
    assert committed == []


def test_publication_empty_rss_keeps_healthy_weekend_cache(rss_db, monkeypatch):
    import run_pipelines as rp
    from paths import FRESHRSS_DATA
    from publication import PublicationRunCollector

    ds = _arxiv_rss_source(rss_db)
    monkeypatch.setattr(ds, "fetch", lambda: [])
    monkeypatch.setattr(rp, "log", lambda *_: None)
    spc, html = _write_feed_cache(
        FRESHRSS_DATA / "cache", stem="healthy", item=True, ttl_seconds=3600
    )

    rp._process_regular_source_publication(
        ds,
        ds.config,
        "deepseek-v4-flash",
        {"one_line_summary": "summarize {article_list}"},
        "one_line_summary",
        PublicationRunCollector("arxiv"),
    )

    assert spc.exists()
    assert html.exists()


def test_legacy_empty_rss_heals_empty_spc_cache(rss_db, monkeypatch):
    import run_pipelines as rp
    from paths import FRESHRSS_DATA

    monkeypatch.setattr(rp, "PUBLICATION_INTEGRATION", False)
    ds = _arxiv_rss_source(rss_db)
    monkeypatch.setattr(ds, "fetch", lambda: [])
    logs = []
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))
    spc, html = _write_feed_cache(FRESHRSS_DATA / "cache", stem="legacy-empty")

    rp._process_regular_source(
        ds,
        ds.config,
        "deepseek-v4-flash",
        {"one_line_summary": "summarize {article_list}"},
        "one_line_summary",
    )

    assert not spc.exists()
    assert not html.exists()
    assert any("[WARN]" in msg and "cleared" in msg for msg in logs)


def test_category_pipeline_warns_on_oversized_cache_duration_max(tmp_path, monkeypatch):
    import run_pipelines as rp
    from paths import FRESHRSS_DATA

    config_path = FRESHRSS_DATA / "config.php"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    original = "        'cache_duration_max' => 86400,\n"
    config_path.write_text(original, encoding="utf-8")

    db_path = tmp_path / "freshrss.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE feed (id INTEGER PRIMARY KEY, url TEXT)")
    conn.execute(
        "CREATE TABLE entry ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " id_feed INTEGER, title TEXT, link TEXT, content TEXT, date INTEGER,"
        " lastSeen INTEGER)"
    )
    conn.commit()
    conn.close()

    logs = []
    monkeypatch.setattr(rp, "FRESHRSS_DB", str(db_path))
    monkeypatch.setattr(rp, "FRESHRSS_DATA", FRESHRSS_DATA)
    monkeypatch.setattr(rp, "_load_sources", lambda: ({"sources": []}, {}, {}))
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))

    rp._run_category_pipeline("arxiv")

    assert any(
        "[WARN]" in msg and "cache_duration_max" in msg and "3600" in msg
        for msg in logs
    )
    assert config_path.read_text(encoding="utf-8") == original


def test_heal_rss_cache_warn_names_only_deleted_files(rss_db, monkeypatch):
    from pathlib import Path

    import run_pipelines as rp
    from paths import FRESHRSS_DATA
    from publication import PublicationRunCollector

    ds = _arxiv_rss_source(rss_db)
    monkeypatch.setattr(ds, "fetch", lambda: [])
    logs = []
    monkeypatch.setattr(rp, "log", lambda msg: logs.append(msg))
    spc, html = _write_feed_cache(FRESHRSS_DATA / "cache", stem="partial")
    original_unlink = Path.unlink

    def selective_unlink(self, *args, **kwargs):
        if self == html:
            raise OSError("simulated undeletable cache file")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", selective_unlink)

    rp._process_regular_source_publication(
        ds,
        ds.config,
        "deepseek-v4-flash",
        {"one_line_summary": "summarize {article_list}"},
        "one_line_summary",
        PublicationRunCollector("arxiv"),
    )

    warn = next(msg for msg in logs if "[WARN]" in msg and "cleared" in msg)
    assert not spc.exists()
    assert html.exists()
    assert spc.name in warn
    assert html.name not in warn
