"""The `general` pack: national funding agencies, and how they are fetched.

NSFC has a maintained upstream RSSHub route. MOST does not, so it is served by
the private route in `deploy/rsshub-routes/`. Both arrive as RSS with bodies,
which is what makes deadline extraction possible at all.
"""

from __future__ import annotations

import json
from pathlib import Path

from sources_config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
GENERAL = REPO_ROOT / "config" / "packs" / "general.json"


def _general() -> dict:
    return json.loads(GENERAL.read_text(encoding="utf-8"))


def _by_name() -> dict[str, dict]:
    return {s["name"]: s for s in _general()["sources"]}


def test_general_pack_is_a_general_level_all_discipline_pack():
    pack = _general()

    assert pack["pack"] == "general"
    assert pack["level"] == "general"
    # NSFC and MOST fund every discipline; a discipline filter must not drop them.
    assert pack["disciplines"] == "all"


def test_general_pack_carries_both_nsfc_columns_and_most():
    assert set(_by_name()) == {"nsfc_tzsm", "nsfc_zntg", "most_tztg"}


def test_every_general_source_arrives_as_rss_with_a_body():
    """The deadline is only in the body, so a title-only feed cannot work."""
    for name, source in _by_name().items():
        assert source["type"] == "rss", name
        assert source["use_content"] is True, name
        assert source["category"] == "funding", name


def test_general_sources_point_at_the_compose_rsshub_service():
    """Reachable by service name; a public instance returns 403 for gov routes."""
    for name, source in _by_name().items():
        assert source["url"].startswith("http://rsshub:1200/"), name


def test_nsfc_uses_the_upstream_route_and_most_the_private_one():
    sources = _by_name()

    assert "/gov/nsfc/p1/3381/2822/tzsm1.html" in sources["nsfc_tzsm"]["url"]
    assert "/gov/nsfc/p1/3381/2824/zntg.html" in sources["nsfc_zntg"]["url"]
    # `dailyinfo` is the private namespace; `gov` is built-in and would collide.
    assert "/dailyinfo/most/tztg" in sources["most_tztg"]["url"]


def test_general_sources_raise_the_deep_content_cap():
    """A column carries 25 items; the digest's default fuse of 3 would drop 22."""
    for name, source in _by_name().items():
        assert source["max_content_items"] >= 25, name


def test_general_sources_look_back_far_enough_for_a_funding_season():
    """Notices are sparse; a 24h window would miss most of a column."""
    for name, source in _by_name().items():
        assert source["lookback_hours"] >= 720, name


def test_every_general_source_has_provenance():
    for name, source in _by_name().items():
        assert source.get("note"), name
        assert source.get("verified_at"), name


def test_the_pack_loads_through_the_shared_loader():
    cfg = load_config(REPO_ROOT / "config" / "sources.json", subscribed=False)
    funding = {s["name"] for s in cfg["sources"] if s.get("category") == "funding"}

    assert {"nsfc_tzsm", "nsfc_zntg", "most_tztg"} <= funding
