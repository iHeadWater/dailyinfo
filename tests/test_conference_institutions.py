from fractions import Fraction
import hashlib
import json

import pytest

from conference_institutions import (
    AliasTableError,
    InstitutionNormalizer,
    load_alias_table,
)


def _alias_payload():
    return {
        "version": "test-1",
        "institutions": [
            {
                "canonical": "Google",
                "aliases": ["Google Research", "DeepMind"],
                "country": "US",
                "sector": "industry",
            },
            {
                "canonical": "Tsinghua University",
                "aliases": ["THU"],
                "country": "CN",
                "sector": "academia",
            },
            {
                "canonical": "Inria",
                "aliases": ["INRIA"],
                "country": "FR",
                "sector": "academia",
            },
            {
                "canonical": "Ecole Normale Superieure",
                "aliases": ["ENS"],
                "country": "FR",
                "sector": "academia",
            },
            {
                "canonical": "University of Freiburg",
                "aliases": [],
                "country": "DE",
                "sector": "academia",
            },
            {
                "canonical": "University of Fribourg",
                "aliases": [],
                "country": "CH",
                "sector": "academia",
            },
        ],
    }


def _write_alias(tmp_path, payload=None):
    path = tmp_path / "institution_aliases.json"
    path.write_text(
        json.dumps(payload if payload is not None else _alias_payload()),
        encoding="utf-8",
    )
    return path


def _normalizer(tmp_path):
    return InstitutionNormalizer(load_alias_table(_write_alias(tmp_path)))


def test_load_alias_table_hashes_canonical_json_and_rejects_conflicts(tmp_path):
    table = load_alias_table(_write_alias(tmp_path))
    payload = _alias_payload()
    expected = hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()

    assert table.version == "test-1"
    assert table.sha256 == expected
    assert table.institutions["Google"]["country"] == "US"
    assert table.institutions["Google"]["sector"] == "industry"

    bad = _alias_payload()
    bad["institutions"][1]["aliases"] = ["Google Research"]
    with pytest.raises(AliasTableError, match="alias"):
        load_alias_table(_write_alias(tmp_path, bad))

    bad = _alias_payload()
    bad["institutions"].append(dict(bad["institutions"][0]))
    with pytest.raises(AliasTableError, match="canonical"):
        load_alias_table(_write_alias(tmp_path, bad))


def test_resolve_exact_case_whitespace_entity_and_alias(tmp_path):
    normalizer = _normalizer(tmp_path)

    for raw in ("Google", "google", "  GOOGLE  ", "Google Research"):
        resolved = normalizer.resolve(raw)
        assert [(item.canonical, item.unmapped, item.curated) for item in resolved] == [
            ("Google", False, True)
        ]
    resolved = normalizer.resolve("Huawei Noah&#x27;s Ark Lab")
    assert resolved[0].canonical == "Huawei Noah's Ark Lab"
    assert resolved[0].unmapped is True
    assert resolved[0].curated is False
    assert normalizer.resolve("   ") == []
    assert normalizer.resolve("University of Freiburg")[0].canonical == (
        "University of Freiburg"
    )
    assert normalizer.resolve("University of Fribourg")[0].canonical == (
        "University of Fribourg"
    )


def test_subunit_and_composite_rules_with_unmapped_whole_string(tmp_path):
    normalizer = _normalizer(tmp_path)

    subunit = normalizer.resolve("Department of Computer Science, Tsinghua University")
    assert [item.canonical for item in subunit] == ["Tsinghua University"]
    assert not any(item.curated for item in subunit)

    composite = normalizer.resolve("Inria, Ecole Normale Superieure")
    assert [item.canonical for item in composite] == [
        "Inria",
        "Ecole Normale Superieure",
    ]
    assert all(not item.unmapped for item in composite)
    assert not any(item.curated for item in composite)

    unmapped = normalizer.resolve("Cisco, University of Hawaii")
    assert [(item.canonical, item.unmapped) for item in unmapped] == [
        ("Cisco, University of Hawaii", True)
    ]

    duplicate = normalizer.resolve("Google & Google Research")
    assert [item.canonical for item in duplicate] == ["Google"]


def test_paper_shares_split_by_author_and_institution_and_track_unknown(tmp_path):
    normalizer = _normalizer(tmp_path)

    paper = {
        "paper_id": "p1",
        "author_affiliations": [
            ["Inria, Ecole Normale Superieure"],
            [],
        ],
    }
    result = normalizer.paper_shares(paper)

    assert result["shares"] == {
        "Inria": Fraction(1, 4),
        "Ecole Normale Superieure": Fraction(1, 4),
    }
    assert result["unknown_share"] == Fraction(1, 2)
    assert result["unknown_authors"] == 1
    assert result["author_count"] == 2
    assert result["unmapped"] == set()
    assert sum(result["shares"].values()) + result["unknown_share"] == 1
    assert result["raw_by_institution"]["Inria"] == ("Inria, Ecole Normale Superieure",)
    assert {
        (row["raw"], row["canonical"], row["unmapped"], row["curated"])
        for row in result["aliases"]
    } == {
        ("Inria, Ecole Normale Superieure", "Inria", False, False),
        ("Inria, Ecole Normale Superieure", "Ecole Normale Superieure", False, False),
    }


def test_paper_shares_keep_unmapped_as_separate_institutions(tmp_path):
    normalizer = _normalizer(tmp_path)

    result = normalizer.paper_shares(
        {
            "paper_id": "p2",
            "author_affiliations": [
                ["Some Unknown Lab"],
                ["Some Unknown Lab"],
            ],
        }
    )

    assert result["shares"] == {"Some Unknown Lab": Fraction(1, 1)}
    assert result["unmapped"] == {"Some Unknown Lab"}
    assert result["unknown_share"] == Fraction(0)
    assert result["unknown_authors"] == 0
    assert result["aliases"] == [
        {
            "raw": "Some Unknown Lab",
            "canonical": "Some Unknown Lab",
            "unmapped": True,
            "curated": False,
        }
    ]


def test_paper_shares_dedupe_aliases_per_author_and_handle_no_authors(tmp_path):
    normalizer = _normalizer(tmp_path)

    result = normalizer.paper_shares(
        {
            "paper_id": "p3",
            "author_affiliations": [["Google", "Google Research"]],
        }
    )
    assert result["shares"] == {"Google": Fraction(1, 1)}
    assert result["raw_by_institution"]["Google"] == (
        "Google",
        "Google Research",
    )

    empty = normalizer.paper_shares({"paper_id": "p4", "author_affiliations": []})
    assert empty["shares"] == {}
    assert empty["unknown_share"] == Fraction(1)
    assert empty["author_count"] == 0
    assert empty["unknown_authors"] == 0
