"""Pack-aware loading of the source configuration.

``config/sources.json`` holds the shared settings (``version``, ``defaults``,
``prompt_templates``, ``discord_channels``); the sources themselves live in
``config/packs/*.json``, one file per pack, so contributing a source touches one
small file instead of a shared list.

Two modes, decided by the file handed to :func:`load_config`:

* a file carrying a non-empty ``sources`` list is returned verbatim -- no pack
  merge, no subscription filtering. Restoring a pre-split ``sources.json`` is
  therefore a rollback that needs no code change.
* a file without ``sources`` (or with an empty list) merges the pack directory
  beside it and applies the local subscription.

A ``sources`` value that is present but not a list is a config error, not a
licence to enter pack mode.

``run_pipelines._get_freshrss_user`` is the one reader that still opens the file
raw: it runs at import time and only needs ``defaults.freshrss_user``, which
never moves into a pack. Every other consumer goes through this loader.

A suite override that writes ``{"sources": []}`` therefore enters pack mode, not
legacy mode. Where such a test stubs the summary out, that is invisible; where it
does not, the missing pack directory surfaces through the caller's own error
handling.

A file cannot carry both inline sources and packs: precedence would be ambiguous
and nothing needs it.

Every failure raises. Returning an empty source list would look exactly like a
quiet day, which is the failure mode this feature exists to prevent.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

LEVELS = ("general", "industry", "region", "institution")
_SUBSCRIPTION_KEYS = ("packs", "disciplines")
_REQUIRED_SOURCE_PROVENANCE = ("note", "verified_at")


class ConfigError(RuntimeError):
    """Base class for configuration loading failures."""


class PackError(ConfigError):
    """A pack file is missing, malformed, or violates the pack contract."""


class SubscriptionError(ConfigError):
    """The local subscription file is malformed or names something unknown."""


def _read_json(path: Path, error: type[ConfigError]) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise error(f"{path}: cannot read configuration: {exc}") from exc
    if not isinstance(data, dict):
        raise error(f"{path}: top level must be an object, got {type(data).__name__}")
    return data


def _validate_disciplines(value: Any, where: str) -> None:
    if value == "all":
        return
    if not isinstance(value, list) or not all(
        isinstance(d, str) and d.strip() for d in value
    ):
        raise PackError(
            f"{where}: 'disciplines' must be \"all\" or a list of non-empty strings"
        )


def _validate_pack(path: Path, payload: dict) -> list[dict]:
    """Return the pack's sources with pack metadata injected."""
    pack = payload.get("pack")
    if not isinstance(pack, str) or not pack.strip():
        raise PackError(f"{path}: 'pack' must be a non-empty string")
    pack = pack.strip()
    level = payload.get("level")
    if level not in LEVELS:
        raise PackError(f"{path}: 'level' must be one of {LEVELS}, got {level!r}")
    _validate_disciplines(payload.get("disciplines"), str(path))
    disciplines = payload["disciplines"]
    sources = payload.get("sources")
    if not isinstance(sources, list):
        raise PackError(f"{path}: 'sources' must be a list")
    if not sources:
        # An empty pack loads as zero sources, indistinguishable from a quiet
        # day -- the exact silent failure this module exists to prevent.
        raise PackError(f"{path}: pack {pack!r} declares no sources")

    merged: list[dict] = []
    for source in sources:
        if not isinstance(source, dict):
            raise PackError(f"{path}: every source must be an object")
        name = source.get("name")
        if not isinstance(name, str) or not name.strip():
            raise PackError(f"{path}: every source needs a non-empty string 'name'")
        for key in _REQUIRED_SOURCE_PROVENANCE:
            value = source.get(key)
            if not isinstance(value, str) or not value.strip():
                raise PackError(f"{path}: source {name!r} is missing '{key}'")
        source_level = source.get("level", level)
        if source_level not in LEVELS:
            raise PackError(
                f"{path}: source {name!r} 'level' must be one of {LEVELS}, "
                f"got {source_level!r}"
            )
        source_disciplines = source.get("disciplines", disciplines)
        _validate_disciplines(source_disciplines, f"{path}: source {name!r}")
        merged.append(
            {
                **source,
                "pack": pack,
                "level": source_level,
                "disciplines": source_disciplines,
            }
        )
    return merged


def _load_packs(config_dir: Path) -> list[dict]:
    packs_dir = config_dir / "packs"
    if not packs_dir.is_dir():
        raise PackError(f"{packs_dir}: packs directory is missing")
    # Case-insensitive suffix check: Path.glob is case-sensitive on Linux but
    # not on Windows, so a pack committed as .JSON would load locally and
    # vanish in CI.
    files = sorted(
        p for p in packs_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json"
    )
    if not files:
        raise PackError(f"{packs_dir}: no pack files found")
    nested = sorted(p.name for p in packs_dir.iterdir() if p.is_dir())
    if nested:
        raise PackError(
            f"{packs_dir}: nested directories {nested} are not loaded; pack files "
            "must sit directly in this directory (use a dashed filename)"
        )

    sources: list[dict] = []
    seen: dict[str, Path] = {}
    pack_ids: dict[str, Path] = {}
    for path in files:
        payload = _read_json(path, PackError)
        pack_id = payload.get("pack")
        if isinstance(pack_id, str) and pack_id.strip() in pack_ids:
            raise PackError(
                f"{path}: pack {pack_id.strip()!r} is already declared in "
                f"{pack_ids[pack_id.strip()]}"
            )
        if isinstance(pack_id, str):
            pack_ids[pack_id.strip()] = path
        for source in _validate_pack(path, payload):
            name = source["name"]
            if name in seen:
                raise PackError(
                    f"{path}: source {name!r} is already declared in {seen[name]}"
                )
            seen[name] = path
            sources.append(source)
    return _in_declared_order(sources, config_dir)


def _in_declared_order(sources: list[dict], config_dir: Path) -> list[dict]:
    """Order merged sources by ``defaults.source_order`` when it is present.

    Splitting one list into pack files would otherwise reorder the generated
    source catalog, because packs load in filename order. The list is a display
    concern only: it never adds or removes a source, and names it does not know
    sort after the known ones (alphabetically among themselves) so a new pack
    still shows up.
    """
    shared = config_dir / "sources.json"
    try:
        defaults = _read_json(shared, ConfigError).get("defaults")
    except ConfigError:
        return sources
    # A malformed `defaults` must not turn into an AttributeError here: callers
    # catch ConfigError, not arbitrary exceptions.
    if not isinstance(defaults, dict):
        return sources
    declared = defaults.get("source_order")
    if not isinstance(declared, list) or not declared:
        return sources
    rank = {name: i for i, name in enumerate(declared) if isinstance(name, str)}
    return sorted(sources, key=lambda s: (rank.get(s["name"], len(rank)), s["name"]))


def load_subscription() -> Optional[dict]:
    """Resolve the local subscription, or None when every pack is enabled.

    Order: ``DAILYINFO_SUBSCRIPTION`` (env var or ``.env``) ->
    ``WORKSPACE_ROOT/subscription.json``. An explicitly configured file that
    cannot be read raises rather than silently falling back to "all enabled".
    """
    from paths import WORKSPACE_ROOT, _read_env_value

    override = (
        os.environ.get("DAILYINFO_SUBSCRIPTION", "")
        or _read_env_value("DAILYINFO_SUBSCRIPTION")
    ).strip()
    if override:
        return _validate_subscription(Path(override).expanduser())

    default = Path(WORKSPACE_ROOT) / "subscription.json"
    if not default.exists():
        return None
    return _validate_subscription(default)


def _validate_subscription(path: Path) -> dict:
    payload = _read_json(path, SubscriptionError)
    unknown = sorted(set(payload) - set(_SUBSCRIPTION_KEYS))
    if unknown:
        raise SubscriptionError(
            f"{path}: unknown keys {unknown}; supported keys are "
            f"{list(_SUBSCRIPTION_KEYS)}"
        )
    for key in _SUBSCRIPTION_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise SubscriptionError(
                f"{path}: '{key}' must be a list of non-empty strings"
            )
    return payload


def _passes_disciplines(source: dict, wanted: Optional[list]) -> bool:
    if wanted is None:
        return True
    declared = source.get("disciplines")
    if declared == "all":
        return True
    if not isinstance(declared, list):
        return False
    return bool(set(declared) & set(wanted))


def _validate_selection(subscription: dict) -> None:
    """Type-check a subscription handed straight to apply_subscription."""
    for key in _SUBSCRIPTION_KEYS:
        if key not in subscription:
            continue
        value = subscription[key]
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise SubscriptionError(
                f"'{key}' must be a list of non-empty strings, got {value!r}"
            )


def apply_subscription(cfg: dict, subscription: Optional[dict]) -> dict:
    """Return a new cfg keeping only the subscribed sources. Never mutates."""
    sources = cfg.get("sources", [])
    if subscription is None:
        return {**cfg, "sources": [dict(s) for s in sources]}

    _validate_selection(subscription)
    available = {s.get("pack") for s in sources if s.get("pack")}
    packs = subscription.get("packs")
    if packs is not None:
        unknown = sorted(set(packs) - available)
        if unknown:
            raise SubscriptionError(
                f"unknown packs {unknown}; available packs are {sorted(available)}"
            )
    wanted_disciplines = subscription.get("disciplines")

    kept = [
        dict(source)
        for source in sources
        if (packs is None or source.get("pack") in packs)
        and _passes_disciplines(source, wanted_disciplines)
    ]
    return {**cfg, "sources": kept}


def load_config(sources_json: Any = None, *, subscribed: bool = True) -> dict:
    """Return the merged configuration, shaped like the pre-split file.

    Each source gains ``pack``, ``level`` and ``disciplines`` in pack mode.

    ``subscribed=False`` skips the local subscription and returns the whole
    catalog. Use it for tools that describe or address sources rather than
    collect from them -- the docs catalog, ``cache-clear``, backfill -- so a
    user's personal subscription cannot make a source look nonexistent.
    """
    if sources_json is None:
        from paths import PROJECT_ROOT

        sources_json = Path(PROJECT_ROOT) / "config" / "sources.json"
    path = Path(sources_json).resolve()
    cfg = _read_json(path, ConfigError)

    if "sources" in cfg:
        inline = cfg["sources"]
        if not isinstance(inline, list):
            # A malformed value is a config error, not a licence to enter pack
            # mode. `in` rather than `is not None`: an explicit null is present
            # and malformed, and must not fail open into every pack.
            raise PackError(
                f"{path}: 'sources' must be a list, got {type(inline).__name__}"
            )
        if inline:
            return cfg

    cfg["sources"] = _load_packs(path.parent)
    return apply_subscription(cfg, load_subscription() if subscribed else None)
