"""The conference slice is deliberately narrow; config is the contract."""

from pathlib import Path

from sources_config import load_config

SOURCES_JSON = Path(__file__).resolve().parents[1] / "config" / "sources.json"


def _config():
    # Sources live in config/packs/; the shared settings stay in sources.json.
    # The loader returns both, so assertions below are unchanged.
    return load_config(SOURCES_JSON)


def _conference_sources():
    return [
        source
        for source in _config()["sources"]
        if source.get("category") == "conference" and not source.get("stats_only")
    ]


def _stats_only_sources():
    return [
        source
        for source in _config()["sources"]
        if source.get("category") == "conference" and source.get("stats_only")
    ]


def test_only_the_three_openreview_venues_are_configured():
    sources = _conference_sources()

    assert [source["name"] for source in sources] == [
        "openreview_iclr_2027",
        "openreview_icml_2027",
        "openreview_neurips_2026",
    ]
    assert [source["venue_id"] for source in sources] == [
        "ICLR.cc/2027/Conference",
        "ICML.cc/2027/Conference",
        "NeurIPS.cc/2026/Conference",
    ]
    assert all(source["type"] == "api" for source in sources)
    assert all(source["provider"] == "openreview" for source in sources)
    assert all(source.get("enabled", True) for source in sources)


def test_iclr_and_icml_2026_are_stats_only_virtual_program_sources():
    sources = {source["name"]: source for source in _stats_only_sources()}

    assert set(sources) == {"iclr_2026_stats", "icml_2026_stats"}
    expected_program_urls = {
        "iclr_2026_stats": (
            "https://iclr.cc/static/virtual/data/iclr-2026-orals-posters.json"
        ),
        "icml_2026_stats": (
            "https://icml.cc/static/virtual/data/icml-2026-orals-posters.json"
        ),
    }
    expected_tracks = {
        "iclr_2026_stats": ["https://openreview.net/group?id=ICLR.cc/2026/Conference"],
        "icml_2026_stats": ["https://openreview.net/group?id=ICML.cc/2026/Conference"],
    }
    for name, source in sources.items():
        assert source["category"] == "conference"
        assert source["type"] == "api"
        assert source["enabled"] is True
        assert "reviews" not in source
        stats = source["stats"]
        assert stats["enabled"] is True
        assert stats["provider"] == "virtual_program_json"
        assert stats["program_url"] == expected_program_urls[name]
        assert stats["main_tracks"] == expected_tracks[name]
        assert stats["accepted_prefix"] == "Accept"
        assert stats["field_source"] == "topic"

    assert sources["iclr_2026_stats"]["display_name"] == "ICLR 2026"
    assert sources["icml_2026_stats"]["display_name"] == "ICML 2026"
    assert sources["icml_2026_stats"]["stats"]["presentation"] == {
        "decisions": {"accept (regular)": "poster"}
    }


def test_stats_sources_carry_official_conference_event_dates():
    sources = {
        source["name"]: source
        for source in _config()["sources"]
        if source.get("category") == "conference"
        and (source.get("stats") or {}).get("enabled")
    }
    assert {
        name: (source["stats"]["event_start"], source["stats"]["event_end"])
        for name, source in sources.items()
    } == {
        "openreview_neurips_2026": ("2026-12-06", "2026-12-12"),
        "iclr_2026_stats": ("2026-04-23", "2026-04-27"),
        "icml_2026_stats": ("2026-07-06", "2026-07-11"),
    }
    assert all(
        "event_start" not in (source.get("stats") or {})
        and "event_end" not in (source.get("stats") or {})
        for source in _conference_sources()
        if not (source.get("stats") or {}).get("enabled")
    )


def test_conference_config_does_not_carry_the_deferred_features():
    forbidden = {"filters", "retrieval", "figures", "prompt_template"}
    for source in _conference_sources():
        assert not forbidden & source.keys(), source["name"]


def test_conference_defaults_are_present():
    defaults = _config()["defaults"]["conference_defaults"]

    assert defaults["public_only"] is True
    assert defaults["page_size"] == 1000
    assert defaults["full_rescan_interval_days"] >= 1
    assert defaults["watermark_overlap_hours"] >= 0
    assert defaults["max_pages_per_run"] > 0
    reviews = defaults["reviews"]
    assert reviews["enabled"] is True
    assert reviews["sample_limit"] == 50
    assert reviews["page_size"] <= 1000
    assert reviews["request_interval_seconds"] > 0
    assert reviews["max_pages_per_run"] > 0


def test_each_enabled_conference_source_has_a_rating_scale():
    for source in _conference_sources():
        options = source.get("reviews", {}).get("rating_options", [])
        assert len(options) >= 2, source["name"]


def test_ai_briefing_defaults_are_bounded():
    defaults = _config()["defaults"]["conference_defaults"]["ai_briefing"]

    assert defaults["enabled"] is True
    assert defaults["include_new_submissions"] is False
    assert 1 <= defaults["max_events_per_briefing"] <= 20
    assert 1 <= defaults["max_batches_per_run"] <= 20
    assert defaults["max_tokens"] > 0
    assert defaults["max_review_chars"] > 0
    assert defaults["max_abstract_chars"] > 0
    assert 1 <= defaults["max_reviews_per_paper"] <= 50
    assert defaults["max_attempts"] >= 1
    assert defaults["seed_limit"] >= 1
