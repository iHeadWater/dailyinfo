"""Institution alias resolution and fractional attribution.

The alias table is hand-curated configuration.  Anything not in it is kept as
its cleaned raw string with ``unmapped=True`` so statistics stay auditable
instead of silently merging similar-looking institutions; unmapped rows are
excluded from rankings by the renderer.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from html import unescape
import hashlib
import json
from pathlib import Path
import re
from typing import Any

_SUBUNIT_PREFIX_RE = re.compile(
    r"^(?:department|school|college|faculty|institute|center|centre|laboratory|"
    r"lab|division|group|unit|program|programme|chair)\b",
    re.IGNORECASE,
)
_COMPOSITE_SPLIT_RE = re.compile(r"\s*(?:,|;|&)\s*")


class AliasTableError(ValueError):
    """The curated alias configuration is malformed or contradictory."""


@dataclass(frozen=True)
class ResolvedInstitution:
    canonical: str
    unmapped: bool
    curated: bool


def clean_institution(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = unescape(value).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


@dataclass(frozen=True)
class AliasTable:
    version: str
    sha256: str
    institutions: dict[str, dict[str, Any]]
    exact: dict[str, str]
    folded: dict[str, str]

    def lookup(self, value: str) -> str | None:
        cleaned = clean_institution(value)
        if not cleaned:
            return None
        canonical = self.exact.get(cleaned)
        if canonical is not None:
            return canonical
        return self.folded.get(cleaned.casefold())


def load_alias_table(path: str | Path) -> AliasTable:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AliasTableError("cannot read institution alias table") from exc
    if not isinstance(payload, dict):
        raise AliasTableError("alias table must be a JSON object")
    version = payload.get("version")
    if not isinstance(version, str) or not version.strip():
        raise AliasTableError("alias table needs a non-empty version")
    entries = payload.get("institutions")
    if not isinstance(entries, list):
        raise AliasTableError("alias table institutions must be a list")
    institutions: dict[str, dict[str, Any]] = {}
    exact: dict[str, str] = {}
    folded: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise AliasTableError("alias table institution entries must be objects")
        canonical = clean_institution(entry.get("canonical"))
        if not canonical:
            raise AliasTableError("alias table entry needs a canonical name")
        if canonical in institutions:
            raise AliasTableError(f"duplicate canonical institution: {canonical}")
        aliases = entry.get("aliases", [])
        if aliases is None:
            aliases = []
        if not isinstance(aliases, list) or not all(
            isinstance(alias, str) for alias in aliases
        ):
            raise AliasTableError(f"aliases for {canonical} must be a list of strings")
        country = entry.get("country", "")
        sector = entry.get("sector", "")
        if not isinstance(country, str) or not isinstance(sector, str):
            raise AliasTableError(f"country/sector for {canonical} must be strings")
        raw_names = [
            canonical,
            *(alias for alias in aliases if clean_institution(alias)),
        ]
        seen_for_entry: set[str] = set()
        for raw_name in raw_names:
            cleaned_name = clean_institution(raw_name)
            if not cleaned_name or cleaned_name in seen_for_entry:
                continue
            seen_for_entry.add(cleaned_name)
            previous = exact.get(cleaned_name)
            if previous is not None and previous != canonical:
                raise AliasTableError(
                    f"alias {cleaned_name!r} maps to multiple institutions"
                )
            exact[cleaned_name] = canonical
            folded_key = cleaned_name.casefold()
            previous = folded.get(folded_key)
            if previous is not None and previous != canonical:
                raise AliasTableError(
                    f"alias {cleaned_name!r} maps to multiple institutions"
                )
            folded[folded_key] = canonical
        institutions[canonical] = {
            "country": country.strip(),
            "sector": sector.strip(),
            "aliases": tuple(
                clean_institution(alias)
                for alias in aliases
                if clean_institution(alias)
            ),
        }
    digest = hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    return AliasTable(
        version=version.strip(),
        sha256=digest,
        institutions=institutions,
        exact=exact,
        folded=folded,
    )


class InstitutionNormalizer:
    """Resolve raw affiliation strings and compute per-paper shares."""

    def __init__(self, table: AliasTable):
        self.table = table
        self._cache: dict[str, tuple[ResolvedInstitution, ...]] = {}

    def resolve(self, raw: str) -> list[ResolvedInstitution]:
        cleaned = clean_institution(raw)
        if not cleaned:
            return []
        cached = self._cache.get(cleaned)
        if cached is not None:
            return list(cached)
        resolved = self._resolve_cleaned(cleaned)
        self._cache[cleaned] = tuple(resolved)
        return list(resolved)

    def _resolve_cleaned(self, cleaned: str) -> list[ResolvedInstitution]:
        table = self.table
        canonical = table.lookup(cleaned)
        if canonical is not None:
            return [ResolvedInstitution(canonical, False, True)]

        parts = [part.strip() for part in cleaned.split(",")]
        if len(parts) >= 2 and _SUBUNIT_PREFIX_RE.match(parts[0]):
            remainder = ", ".join(part for part in parts[1:] if part)
            canonical = table.lookup(remainder)
            if canonical is not None:
                # Derived by the documented subunit rule, not a direct table hit.
                return [ResolvedInstitution(canonical, False, False)]

        segments = [segment.strip() for segment in _COMPOSITE_SPLIT_RE.split(cleaned)]
        if len(segments) >= 2 and all(segments):
            resolved: list[ResolvedInstitution] = []
            seen: set[str] = set()
            for segment in segments:
                canonical = table.lookup(segment)
                if canonical is None:
                    resolved = []
                    break
                if canonical not in seen:
                    seen.add(canonical)
                    # Derived by the documented composite-split rule.
                    resolved.append(ResolvedInstitution(canonical, False, False))
            if resolved:
                return resolved

        return [ResolvedInstitution(cleaned, True, False)]

    def paper_shares(self, paper: dict) -> dict:
        affiliations = paper.get("author_affiliations") or []
        if not isinstance(affiliations, list):
            raise ValueError("author_affiliations must be a list")
        author_count = len(affiliations)
        shares: dict[str, Fraction] = {}
        unmapped: set[str] = set()
        raw_by_institution: dict[str, set[str]] = {}
        alias_rows: set[tuple[str, str, bool, bool]] = set()
        unknown_authors = 0
        for raw_list in affiliations:
            if not isinstance(raw_list, (list, tuple)):
                raise ValueError("each author affiliation entry must be a list")
            names: list[str] = []
            for raw in raw_list:
                cleaned = clean_institution(raw)
                if not cleaned:
                    continue
                for item in self.resolve(cleaned):
                    if item.canonical not in names:
                        names.append(item.canonical)
                    if item.unmapped:
                        unmapped.add(item.canonical)
                    raw_by_institution.setdefault(item.canonical, set()).add(cleaned)
                    alias_rows.add(
                        (cleaned, item.canonical, item.unmapped, item.curated)
                    )
            if not names:
                unknown_authors += 1
                continue
            share = Fraction(1, author_count * len(names))
            for name in names:
                shares[name] = shares.get(name, Fraction(0)) + share
        unknown_share = (
            Fraction(unknown_authors, author_count) if author_count else Fraction(1)
        )
        return {
            "paper_id": paper.get("paper_id", ""),
            "shares": shares,
            "unmapped": unmapped,
            "raw_by_institution": {
                name: tuple(sorted(raws)) for name, raws in raw_by_institution.items()
            },
            "aliases": [
                {
                    "raw": raw,
                    "canonical": canonical,
                    "unmapped": unmapped_flag,
                    "curated": curated,
                }
                for raw, canonical, unmapped_flag, curated in sorted(alias_rows)
            ],
            "author_count": author_count,
            "unknown_authors": unknown_authors,
            "unknown_share": unknown_share,
        }
