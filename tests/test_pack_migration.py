"""The pack split must be a mechanical move, not a rewrite.

`tests/fixtures/sources_pre_split.json` is a snapshot of the `sources` array
taken from `config/sources.json` BEFORE the split. This compares the loader's
output against that snapshot, so it checks the migration against old data rather
than against the new code -- a dropped or altered field cannot pass by having
the assertion loosened to match it.

Only the deliberately added keys are ignored: `pack`, `level`, `disciplines`
(injected from the pack) and `note` / `verified_at` (required provenance).
"""

from __future__ import annotations

import json
from pathlib import Path

from sources_config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = Path(__file__).parent / "fixtures" / "sources_pre_split.json"
INJECTED = {"pack", "level", "disciplines", "note", "verified_at"}

# Issue #106 adds an opt-in statistics block to the finished NeurIPS 2026
# source.  No other migrated source may gain fields.
ALLOWED_NEW_FIELDS = {"openreview_neurips_2026": {"stats"}}

# Phase 6 moves exactly one source into the funding pipeline.  The values are
# (old, new): the old value must still match the snapshot, so a second drift in
# any other direction is still a migration bug.
PHASE6_OVERRIDES = {
    "dlut_scidep": {
        "category": ("resource", "funding"),
        "fetch_detail": (None, True),
    },
}


def _snapshot() -> list[dict]:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def _loaded_by_name() -> dict[str, dict]:
    cfg = load_config(REPO_ROOT / "config" / "sources.json")
    return {source["name"]: source for source in cfg["sources"]}


def _migrated_names() -> set[str]:
    """The 62 sources A moved. Later tasks add sources; those are not A's concern."""
    return {source["name"] for source in _snapshot()}


def _migrated_by_name() -> dict[str, dict]:
    names = _migrated_names()
    return {n: s for n, s in _loaded_by_name().items() if n in names}


def test_every_pre_split_source_is_still_present():
    expected = {source["name"] for source in _snapshot()}
    actual = set(_loaded_by_name())

    # Subset: a later task may add sources. Losing one is still a failure.
    assert expected <= actual, {"missing": sorted(expected - actual)}


# category -> (pack id, level, disciplines, expected count)
EXPECTED_PACKS = {
    "papers": ("journals", "general", "all", 39),
    "ai_news": ("ai_news", "general", "all", 1),
    "code": ("code", "general", "all", 5),
    "arxiv": ("arxiv", "general", "all", 1),
    "conference": ("conference", "general", "all", 3),
    "resource": ("institution/dlut", "institution", ["工学"], 13),
}


def test_each_source_lands_in_the_pack_its_category_maps_to():
    """`pack` drives subscription, so a misfiled source is enabled by the wrong one.

    Field equality alone cannot catch this: moving a papers source into the code
    pack leaves its `category` and every original field untouched.
    """
    loaded = _loaded_by_name()
    misplaced = []
    for source in _snapshot():
        expected_pack = EXPECTED_PACKS[source["category"]][0]
        actual = loaded[source["name"]]["pack"]
        if actual != expected_pack:
            misplaced.append(f"{source['name']}: {actual} != {expected_pack}")
    assert misplaced == [], misplaced


def test_pack_sizes_match_the_split():
    counts: dict[str, int] = {}
    for source in _migrated_by_name().values():
        counts[source["pack"]] = counts.get(source["pack"], 0) + 1

    assert counts == {pack: n for pack, _, _, n in EXPECTED_PACKS.values()}


def test_pack_level_and_disciplines_are_the_intended_tags():
    """A wrong `disciplines: "all"` on the institution pack would defeat filtering."""
    loaded = _loaded_by_name()
    wrong = []
    for source in _snapshot():
        pack, level, disciplines, _ = EXPECTED_PACKS[source["category"]]
        merged = loaded[source["name"]]
        if merged["level"] != level:
            wrong.append(f"{source['name']}.level: {merged['level']} != {level}")
        if merged["disciplines"] != disciplines:
            wrong.append(
                f"{source['name']}.disciplines: {merged['disciplines']} != {disciplines}"
            )
    assert wrong == [], wrong


def test_migrated_provenance_is_marked_as_bulk_not_hand_verified():
    """note/verified_at were filled mechanically; that must stay visible."""
    loaded = _loaded_by_name()
    bad = []
    for source in _snapshot():
        merged = loaded[source["name"]]
        expected_note = source.get("display_name") or source["name"]
        if merged["note"] != expected_note:
            bad.append(f"{source['name']}.note: {merged['note']!r}")
        if merged["verified_at"] != "2026-11-29":
            bad.append(f"{source['name']}.verified_at: {merged['verified_at']!r}")
    assert bad == [], bad

    migrated_packs = {pack for pack, _, _, _ in EXPECTED_PACKS.values()}
    for path in sorted((REPO_ROOT / "config" / "packs").glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("pack") in migrated_packs:
            assert "bulk-migrated" in payload.get("provenance", ""), path.name


def test_source_count_is_unchanged():
    assert len(_migrated_by_name()) == len(_snapshot()) == 62


def test_every_original_field_survives_with_the_same_value():
    loaded = _loaded_by_name()
    drift = []
    for original in _snapshot():
        merged = loaded[original["name"]]
        overrides = PHASE6_OVERRIDES.get(original["name"], {})
        for key, value in original.items():
            if key in INJECTED:
                continue
            if key in overrides and value != overrides[key][0]:
                drift.append(
                    f"{original['name']}.{key}: snapshot {value!r} does not "
                    f"match the Phase 6 old value {overrides[key][0]!r}"
                )
                continue
            expected = overrides[key][1] if key in overrides else value
            if key not in merged:
                drift.append(f"{original['name']}.{key}: dropped")
            elif merged[key] != expected or type(merged[key]) is not type(expected):
                # Type check too: `True == 1` in Python, so `enabled: true`
                # silently becoming `enabled: 1` would otherwise pass.
                drift.append(
                    f"{original['name']}.{key}: expected {expected!r}, "
                    f"got {merged[key]!r}"
                )
    assert drift == [], drift


def test_no_original_field_was_invented():
    """A source may only gain the injected keys, nothing else."""
    loaded = _loaded_by_name()
    extra = []
    for original in _snapshot():
        merged = loaded[original["name"]]
        allowed = set(PHASE6_OVERRIDES.get(original["name"], {})) | (
            ALLOWED_NEW_FIELDS.get(original["name"], set())
        )
        added = set(merged) - set(original) - INJECTED - allowed
        if added:
            extra.append(f"{original['name']}: {sorted(added)}")
    assert extra == [], extra


def test_neurips_source_carries_the_opt_in_stats_config():
    stats = _loaded_by_name()["openreview_neurips_2026"]["stats"]

    assert stats["enabled"] is True
    assert stats["provider"] == "virtual_program_json"
    assert stats["program_url"] == (
        "https://neurips.cc/static/virtual/data/" "neurips-2026-orals-posters.json"
    )
    assert stats["main_tracks"] == [
        "https://openreview.net/group?id=NeurIPS.cc/2026/Conference"
    ]
    assert stats["accepted_prefix"] == "Accept"


def test_the_seven_disabled_sources_stay_disabled():
    loaded = _loaded_by_name()
    disabled = sorted(
        name for name, source in loaded.items() if source.get("enabled") is False
    )

    assert disabled == [
        "dlut_futureschool",
        "dlut_hzjl",
        "dlut_rcpy",
        "dlut_sche",
        "dlut_xsky",
        "dlut_yxfc",
        "dlut_zhxw",
    ]


def test_category_membership_is_unchanged():
    expected: dict[str, list[str]] = {}
    for source in _snapshot():
        expected.setdefault(source["category"], []).append(source["name"])
    for name, overrides in PHASE6_OVERRIDES.items():
        if "category" not in overrides:
            continue
        old, new = overrides["category"]
        expected[old].remove(name)
        expected.setdefault(new, []).append(name)

    actual: dict[str, list[str]] = {}
    for name, source in _migrated_by_name().items():
        actual.setdefault(source["category"], []).append(name)

    assert {k: sorted(v) for k, v in actual.items()} == {
        k: sorted(v) for k, v in expected.items()
    }


def test_shared_settings_match_the_pre_split_snapshot():
    """Compare against the OLD file, not the current one.

    Comparing the loader to a raw read of the same file is true by construction
    and cannot detect a template or default lost during the split.
    """
    before = json.loads(
        (
            Path(__file__).parent / "fixtures" / "shared_settings_pre_split.json"
        ).read_text(encoding="utf-8")
    )
    cfg = load_config(REPO_ROOT / "config" / "sources.json")

    assert cfg["version"] == before["version"]
    # Every pre-split template must survive unchanged. A later task may ADD one
    # (funding_notice), so this is a subset check, not equality.
    for key, value in before["prompt_templates"].items():
        assert cfg["prompt_templates"].get(key) == value, key
    assert cfg["discord_channels"] == before["discord_channels"]
    # `source_order` is the one deliberate addition.
    added = set(cfg["defaults"]) - set(before["defaults"])
    assert added == {"source_order"}, added
    for key, value in before["defaults"].items():
        assert cfg["defaults"][key] == value, key


def test_shared_settings_stay_in_sources_json():
    """defaults / prompt_templates / discord_channels are not moved into packs."""
    raw = json.loads(
        (REPO_ROOT / "config" / "sources.json").read_text(encoding="utf-8")
    )
    cfg = load_config(REPO_ROOT / "config" / "sources.json")

    for key in ("version", "defaults", "prompt_templates", "discord_channels"):
        assert cfg[key] == raw[key]


def test_dlut_scidep_is_tagged_into_the_institution_pack():
    source = _loaded_by_name()["dlut_scidep"]

    assert source["pack"] == "institution/dlut"
    assert source["level"] == "institution"


def test_dlut_scidep_moves_into_the_funding_pipeline():
    source = _loaded_by_name()["dlut_scidep"]

    assert source["category"] == "funding"
    assert source["fetch_detail"] is True


def test_catalog_tools_see_every_source_despite_a_subscription(monkeypatch, tmp_path):
    """A personal subscription must not make a source look nonexistent.

    `cache-clear --source arxiv_cs_ai` and the docs catalog address sources; they
    do not collect from them.
    """
    sub = tmp_path / "subscription.json"
    sub.write_text(json.dumps({"packs": ["institution/dlut"]}), encoding="utf-8")
    monkeypatch.setenv("DAILYINFO_SUBSCRIPTION", str(sub))

    path = REPO_ROOT / "config" / "sources.json"
    collected = {s["name"] for s in load_config(path)["sources"]}
    catalog = {s["name"] for s in load_config(path, subscribed=False)["sources"]}

    assert "arxiv_cs_ai" not in collected
    assert _migrated_names() <= catalog


def test_source_order_matches_the_pre_split_list():
    """Packs load in filename order; the catalog must not be reordered by that."""
    cfg = load_config(REPO_ROOT / "config" / "sources.json")

    names = _migrated_names()
    migrated_order = [s["name"] for s in cfg["sources"] if s["name"] in names]

    assert migrated_order == [s["name"] for s in _snapshot()]


def test_a_source_absent_from_source_order_is_still_loaded(tmp_path):
    """The order list is a display concern; it must never drop a new source."""
    import json as _json

    config = tmp_path / "config"
    (config / "packs").mkdir(parents=True)
    (config / "sources.json").write_text(
        _json.dumps({"defaults": {"source_order": ["b"]}}), encoding="utf-8"
    )
    (config / "packs" / "p.json").write_text(
        _json.dumps(
            {
                "pack": "p",
                "level": "general",
                "disciplines": "all",
                "sources": [
                    {"name": n, "note": "n", "verified_at": "2026-11-29"}
                    for n in ("a", "b")
                ],
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(config / "sources.json")

    assert [s["name"] for s in cfg["sources"]] == ["b", "a"]
