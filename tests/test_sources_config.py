"""Contract for the pack-aware config loader.

Two modes, decided by the file handed in:

* a file carrying a non-empty ``sources`` list is used verbatim (legacy /
  override) -- this is what the 18 ``SOURCES_JSON`` monkeypatch sites in the
  suite rely on, and it is also the rollback lever;
* a file without ``sources`` merges ``config/packs/*.json`` beside it and then
  applies the local subscription.

Every failure raises. A silently empty source list is the exact failure mode
this whole feature exists to prevent.
"""

from __future__ import annotations

import json

import pytest

from sources_config import (
    PackError,
    SubscriptionError,
    apply_subscription,
    load_config,
    load_subscription,
)


def _source(name: str, **extra) -> dict:
    return {
        "name": name,
        "display_name": name,
        "category": "papers",
        "type": "rss",
        "url": f"https://example.test/{name}.rss",
        "note": f"{name} feed",
        "verified_at": "2026-11-29",
        **extra,
    }


def _pack(tmp_path, filename: str, pack: str, sources: list, **meta) -> None:
    packs = tmp_path / "config" / "packs"
    packs.mkdir(parents=True, exist_ok=True)
    payload = {
        "pack": pack,
        "level": meta.pop("level", "general"),
        "disciplines": meta.pop("disciplines", "all"),
        "sources": sources,
        **meta,
    }
    (packs / filename).write_text(json.dumps(payload), encoding="utf-8")


def _base(tmp_path, **extra) -> str:
    config = tmp_path / "config"
    config.mkdir(parents=True, exist_ok=True)
    path = config / "sources.json"
    path.write_text(
        json.dumps({"version": 1, "defaults": {"lookback_hours": 24}, **extra}),
        encoding="utf-8",
    )
    return str(path)


# ---------------------------------------------------------------------------
# legacy / override mode
# ---------------------------------------------------------------------------


def test_inline_sources_are_returned_verbatim(tmp_path):
    """A file with a sources list bypasses packs and subscription entirely."""
    inline = [_source("nature"), _source("wrr")]
    path = _base(tmp_path, sources=inline)
    _pack(tmp_path, "journals.json", "journals", [_source("ignored")])

    cfg = load_config(path)

    assert [s["name"] for s in cfg["sources"]] == ["nature", "wrr"]


def test_legacy_mode_ignores_subscription(tmp_path, monkeypatch):
    """Override mode must not filter: monkeypatched tests own their source list."""
    path = _base(tmp_path, sources=[_source("nature")])
    sub = tmp_path / "subscription.json"
    sub.write_text(json.dumps({"packs": ["nothing-like-this"]}), encoding="utf-8")
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(sub))

    cfg = load_config(path)

    assert [s["name"] for s in cfg["sources"]] == ["nature"]


def test_legacy_mode_preserves_other_top_level_keys(tmp_path):
    path = _base(
        tmp_path,
        sources=[_source("nature")],
        prompt_templates={"one_line_summary": "x"},
        discord_channels={"papers": "#paper"},
    )

    cfg = load_config(path)

    assert cfg["defaults"] == {"lookback_hours": 24}
    assert cfg["prompt_templates"] == {"one_line_summary": "x"}
    assert cfg["discord_channels"] == {"papers": "#paper"}


# ---------------------------------------------------------------------------
# pack mode
# ---------------------------------------------------------------------------


def test_pack_mode_merges_every_pack_file(tmp_path):
    path = _base(tmp_path)
    _pack(tmp_path, "journals.json", "journals", [_source("nature")])
    _pack(tmp_path, "code.json", "code", [_source("github_trending", category="code")])

    cfg = load_config(path)

    assert sorted(s["name"] for s in cfg["sources"]) == ["github_trending", "nature"]


def test_pack_metadata_is_injected_onto_each_source(tmp_path):
    path = _base(tmp_path)
    _pack(
        tmp_path,
        "institution-dlut.json",
        "institution/dlut",
        [_source("dlut_scidep", category="resource")],
        level="institution",
        disciplines=["工学"],
    )

    source = load_config(path)["sources"][0]

    assert source["pack"] == "institution/dlut"
    assert source["level"] == "institution"
    assert source["disciplines"] == ["工学"]


def test_source_level_override_wins_over_pack_default(tmp_path):
    path = _base(tmp_path)
    _pack(
        tmp_path,
        "journals.json",
        "journals",
        [_source("nature", disciplines=["理学"])],
        disciplines="all",
    )

    assert load_config(path)["sources"][0]["disciplines"] == ["理学"]


def test_existing_source_fields_survive_the_merge(tmp_path):
    path = _base(tmp_path)
    original = _source("nature", lookback_hours=48, max_articles=10)
    _pack(tmp_path, "journals.json", "journals", [original])

    merged = load_config(path)["sources"][0]

    for key, value in original.items():
        assert merged[key] == value


def test_empty_sources_list_also_selects_pack_mode(tmp_path):
    path = _base(tmp_path, sources=[])
    _pack(tmp_path, "journals.json", "journals", [_source("nature")])

    assert [s["name"] for s in load_config(path)["sources"]] == ["nature"]


def test_wrong_typed_inline_sources_raises(tmp_path):
    """A malformed list is a config error, not a licence to enter pack mode."""
    path = _base(tmp_path, sources="not-a-list")
    _pack(tmp_path, "journals.json", "journals", [_source("nature")])

    with pytest.raises(PackError, match="sources"):
        load_config(path)


def test_explicit_null_sources_raises(tmp_path):
    """`null` is present and malformed; it must not fail open into every pack."""
    path = _base(tmp_path, sources=None)
    _pack(tmp_path, "journals.json", "journals", [_source("nature")])

    with pytest.raises(PackError, match="sources"):
        load_config(path)


@pytest.mark.parametrize("bad_defaults", [None, [], "x", 0])
def test_malformed_defaults_does_not_leak_a_non_config_error(tmp_path, bad_defaults):
    """Callers catch ConfigError; an AttributeError would escape their handlers."""
    path = _base(tmp_path, defaults=bad_defaults)
    _pack(tmp_path, "journals.json", "journals", [_source("nature")])

    assert [s["name"] for s in load_config(path)["sources"]] == ["nature"]


def test_catalog_mode_ignores_the_local_subscription(tmp_path, monkeypatch):
    """Docs / cache-clear / backfill address sources; a personal subscription
    must not make a source look nonexistent to them."""
    path = _base(tmp_path)
    _pack(tmp_path, "journals.json", "journals", [_source("nature")])
    _pack(tmp_path, "code.json", "code", [_source("github_trending", category="code")])
    sub = tmp_path / "subscription.json"
    sub.write_text(json.dumps({"packs": ["code"]}), encoding="utf-8")
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(sub))

    assert len(load_config(path)["sources"]) == 1
    assert len(load_config(path, subscribed=False)["sources"]) == 2


def test_a_pack_with_no_sources_raises(tmp_path):
    """An empty pack would otherwise look exactly like a quiet day."""
    path = _base(tmp_path)
    _pack(tmp_path, "empty.json", "empty", [])

    with pytest.raises(PackError, match="empty"):
        load_config(path)


# ---------------------------------------------------------------------------
# pack validation -- every failure raises, never returns []
# ---------------------------------------------------------------------------


def test_missing_packs_directory_raises(tmp_path):
    path = _base(tmp_path)

    with pytest.raises(PackError, match="packs"):
        load_config(path)


def test_duplicate_source_name_across_packs_raises(tmp_path):
    path = _base(tmp_path)
    _pack(tmp_path, "a.json", "a", [_source("nature")])
    _pack(tmp_path, "b.json", "b", [_source("nature")])

    with pytest.raises(PackError, match="nature"):
        load_config(path)


@pytest.mark.parametrize("missing", ["note", "verified_at"])
def test_source_missing_required_provenance_raises(tmp_path, missing):
    path = _base(tmp_path)
    source = _source("nature")
    del source[missing]
    _pack(tmp_path, "journals.json", "journals", [source])

    with pytest.raises(PackError, match=missing):
        load_config(path)


def test_malformed_pack_file_raises_naming_the_file(tmp_path):
    path = _base(tmp_path)
    packs = tmp_path / "config" / "packs"
    packs.mkdir(parents=True)
    (packs / "broken.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(PackError, match="broken.json"):
        load_config(path)


def test_pack_with_invalid_level_raises(tmp_path):
    path = _base(tmp_path)
    _pack(tmp_path, "journals.json", "journals", [_source("nature")], level="galaxy")

    with pytest.raises(PackError, match="level"):
        load_config(path)


def test_source_level_override_is_validated_too(tmp_path):
    path = _base(tmp_path)
    _pack(tmp_path, "journals.json", "journals", [_source("nature", level="galaxy")])

    with pytest.raises(PackError, match="level"):
        load_config(path)


def test_source_disciplines_override_must_be_list_or_all(tmp_path):
    """A bare string is an easy authoring mistake that would silently drop the source."""
    path = _base(tmp_path)
    _pack(
        tmp_path, "journals.json", "journals", [_source("nature", disciplines="工学")]
    )

    with pytest.raises(PackError, match="disciplines"):
        load_config(path)


def test_nested_disciplines_list_raises_rather_than_crashing_later(tmp_path):
    path = _base(tmp_path)
    _pack(
        tmp_path,
        "journals.json",
        "journals",
        [_source("nature", disciplines=[["工学"]])],
    )

    with pytest.raises(PackError, match="disciplines"):
        load_config(path)


@pytest.mark.parametrize("bad_name", [["x"], {"a": 1}, "   ", 7])
def test_non_string_or_blank_source_name_raises_pack_error(tmp_path, bad_name):
    path = _base(tmp_path)
    _pack(
        tmp_path,
        "journals.json",
        "journals",
        [{"name": bad_name, "note": "n", "verified_at": "2026-11-29"}],
    )

    with pytest.raises(PackError):
        load_config(path)


def test_duplicate_pack_id_across_files_raises(tmp_path):
    path = _base(tmp_path)
    _pack(tmp_path, "a.json", "same", [_source("nature")])
    _pack(tmp_path, "b.json", "same", [_source("wrr")])

    with pytest.raises(PackError, match="same"):
        load_config(path)


def test_pack_id_is_stripped_so_subscription_matches(tmp_path):
    path = _base(tmp_path)
    _pack(tmp_path, "journals.json", "  journals  ", [_source("nature")])

    cfg = load_config(path)

    assert cfg["sources"][0]["pack"] == "journals"
    assert len(apply_subscription(cfg, {"packs": ["journals"]})["sources"]) == 1


# ---------------------------------------------------------------------------
# subscription resolution
# ---------------------------------------------------------------------------


def test_absent_subscription_means_all_packs(tmp_path, monkeypatch):
    monkeypatch.delenv("DAILYINFO_SUBSCRIPTION", raising=False)

    assert load_subscription() is None


def test_env_var_subscription_wins_over_data_root(tmp_path, monkeypatch):
    import paths

    data_root_file = paths.WORKSPACE_ROOT / "subscription.json"
    data_root_file.parent.mkdir(parents=True, exist_ok=True)
    data_root_file.write_text(
        json.dumps({"packs": ["from-data-root"]}), encoding="utf-8"
    )
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"packs": ["from-env"]}), encoding="utf-8")
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(override))

    assert load_subscription()["packs"] == ["from-env"]


def test_data_root_subscription_is_read_when_no_env(tmp_path, monkeypatch):
    import paths

    monkeypatch.delenv("DAILYINFO_SUBSCRIPTION", raising=False)
    target = paths.WORKSPACE_ROOT / "subscription.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"packs": ["journals"]}), encoding="utf-8")

    assert load_subscription()["packs"] == ["journals"]


def test_malformed_subscription_raises_not_silent_all_enabled(tmp_path, monkeypatch):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(bad))

    with pytest.raises(SubscriptionError, match="bad.json"):
        load_subscription()


def test_subscription_with_wrong_type_raises(tmp_path, monkeypatch):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"packs": "journals"}), encoding="utf-8")
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(bad))

    with pytest.raises(SubscriptionError, match="packs"):
        load_subscription()


def test_subscription_with_unknown_key_raises(tmp_path, monkeypatch):
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps({"packs": ["journals"], "keywords": ["x"]}), encoding="utf-8"
    )
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(bad))

    with pytest.raises(SubscriptionError, match="keywords"):
        load_subscription()


def test_env_var_pointing_at_missing_file_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(tmp_path / "nope.json"))

    with pytest.raises(SubscriptionError, match="nope.json"):
        load_subscription()


# ---------------------------------------------------------------------------
# apply_subscription
# ---------------------------------------------------------------------------


def _cfg_with_packs() -> dict:
    return {
        "version": 1,
        "defaults": {},
        "sources": [
            {**_source("nature"), "pack": "journals", "disciplines": "all"},
            {
                **_source("dlut_scidep", category="resource"),
                "pack": "institution/dlut",
                "disciplines": ["工学"],
            },
            {
                **_source("med_journal"),
                "pack": "institution/med",
                "disciplines": ["医学"],
            },
        ],
    }


def test_none_subscription_keeps_every_source():
    cfg = _cfg_with_packs()

    assert len(apply_subscription(cfg, None)["sources"]) == 3


def test_pack_selection_drops_unlisted_packs():
    result = apply_subscription(_cfg_with_packs(), {"packs": ["institution/dlut"]})

    assert [s["name"] for s in result["sources"]] == ["dlut_scidep"]


def test_empty_pack_list_enables_nothing():
    assert apply_subscription(_cfg_with_packs(), {"packs": []})["sources"] == []


def test_absent_packs_key_means_all_packs():
    """No 'packs' key = every pack participates; disciplines still apply."""
    result = apply_subscription(_cfg_with_packs(), {})

    assert len(result["sources"]) == 3


def test_absent_packs_key_still_honours_disciplines():
    result = apply_subscription(_cfg_with_packs(), {"disciplines": ["工学"]})

    assert {s["name"] for s in result["sources"]} == {"nature", "dlut_scidep"}


def test_discipline_all_always_passes():
    result = apply_subscription(_cfg_with_packs(), {"disciplines": ["医学"]})

    names = {s["name"] for s in result["sources"]}
    assert "nature" in names  # disciplines == "all"
    assert "med_journal" in names
    assert "dlut_scidep" not in names


def test_discipline_intersection_is_required():
    result = apply_subscription(_cfg_with_packs(), {"disciplines": ["工学", "医学"]})

    assert {s["name"] for s in result["sources"]} == {
        "nature",
        "dlut_scidep",
        "med_journal",
    }


def test_empty_disciplines_list_keeps_only_all_packs():
    """`disciplines: []` intersects nothing, matching the `packs: []` semantic."""
    result = apply_subscription(_cfg_with_packs(), {"disciplines": []})

    assert [s["name"] for s in result["sources"]] == ["nature"]


def test_apply_subscription_validates_types_when_called_directly():
    with pytest.raises(SubscriptionError, match="packs"):
        apply_subscription(_cfg_with_packs(), {"packs": "journals"})


def test_unknown_pack_in_subscription_raises_listing_known_packs():
    with pytest.raises(SubscriptionError, match="journls"):
        apply_subscription(_cfg_with_packs(), {"packs": ["journls"]})


def test_apply_subscription_does_not_mutate_its_input():
    cfg = _cfg_with_packs()
    before = json.dumps(cfg, sort_keys=True)

    apply_subscription(cfg, {"packs": ["institution/dlut"]})

    assert json.dumps(cfg, sort_keys=True) == before


def test_returned_sources_are_copies_not_aliases():
    """A caller normalising a returned source must not reach back into the input."""
    cfg = _cfg_with_packs()

    result = apply_subscription(cfg, None)
    result["sources"][0]["name"] = "changed"

    assert cfg["sources"][0]["name"] == "nature"


def test_disabled_sources_are_not_resurrected_by_subscription():
    """`enabled` is an independent gate; pack selection must not override it."""
    cfg = _cfg_with_packs()
    cfg["sources"][1]["enabled"] = False

    result = apply_subscription(cfg, {"packs": ["institution/dlut"]})

    assert result["sources"][0]["enabled"] is False


def test_pack_mode_applies_subscription_end_to_end(tmp_path, monkeypatch):
    path = _base(tmp_path)
    _pack(tmp_path, "journals.json", "journals", [_source("nature")])
    _pack(
        tmp_path,
        "institution-dlut.json",
        "institution/dlut",
        [_source("dlut_scidep", category="resource")],
        level="institution",
        disciplines=["工学"],
    )
    sub = tmp_path / "subscription.json"
    sub.write_text(json.dumps({"packs": ["institution/dlut"]}), encoding="utf-8")
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(sub))

    cfg = load_config(path)

    assert [s["name"] for s in cfg["sources"]] == ["dlut_scidep"]


def test_the_shipped_example_is_loadable(monkeypatch):
    """A copyable example that the validator rejects is worse than none."""
    from pathlib import Path

    example = (
        Path(__file__).resolve().parents[1] / "config" / "subscription.example.json"
    )
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(example))

    subscription = load_subscription()

    assert set(subscription) <= {"packs", "disciplines"}


def test_the_shipped_example_names_real_packs():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    example = json.loads(
        (root / "config" / "subscription.example.json").read_text(encoding="utf-8")
    )
    cfg = load_config(root / "config" / "sources.json")

    assert set(example["packs"]) <= {s["pack"] for s in cfg["sources"]}
