import hashlib
import json

import pytest

from conference_program import (
    ProgramFeedError,
    fetch_program_feed,
    load_program,
    normalize_program,
)

PROGRAM_URL = "https://neurips.cc/static/virtual/data/neurips-2026-orals-posters.json"
MAIN_TRACK = "https://openreview.net/group?id=NeurIPS.cc/2026/Conference"


def _stats(**overrides):
    stats = {
        "provider": "virtual_program_json",
        "program_url": PROGRAM_URL,
        "main_tracks": [MAIN_TRACK],
        "accepted_prefix": "Accept",
        "field_source": "topic",
    }
    stats.update(overrides)
    return stats


def _author(*, name="Alice", institution="Tsinghua University"):
    author = {"fullname": name}
    if institution is not None:
        author["institution"] = institution
    return author


def _record(
    forum_id="paper-1",
    *,
    title="Paper 1",
    topic="Deep Learning->Large Language Models",
    decision="Accept (poster)",
    eventtype="Poster",
    track=MAIN_TRACK,
    authors=None,
    paper_url=None,
    uid=None,
):
    record = {
        "name": title,
        "decision": decision,
        "eventtype": eventtype,
        "sourceurl": track,
        "topic": topic,
        "paper_url": (
            f"https://openreview.net/forum?id={forum_id}"
            if paper_url is None
            else paper_url
        ),
        "authors": authors if authors is not None else [_author()],
    }
    if uid is not None:
        record["uid"] = uid
    return record


def test_load_program_fetches_feed_hashes_raw_bytes_and_drops_author_names(
    fake_requests,
):
    feed = {
        "results": [
            _record("p1", title="One", authors=[_author(name="Alice")]),
            _record("p2", title="Two", topic=None, authors=[_author(name="Bob")]),
        ]
    }
    text = json.dumps(feed)
    fake_requests.register(PROGRAM_URL, fake_requests.Response(text=text))

    result = load_program({"name": "neurips", "stats": _stats()})

    assert result["denominator_papers"] == 2
    assert result["record_count"] == 2
    assert result["duplicate_records"] == 0
    assert result["feed_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    by_id = {p["paper_id"]: p for p in result["papers"]}
    assert by_id["p2"]["field"] == "未分类"
    assert by_id["p2"]["field_group"] == "未分类"
    assert by_id["p1"]["author_affiliations"] == [["Tsinghua University"]]
    assert "Alice" not in json.dumps(result, ensure_ascii=False)


def test_normalize_program_filters_track_and_decision_then_dedupes_oral_poster():
    paper = "Kfprdb9Erf"
    feed = {
        "results": [
            _record(paper, decision="Accept (oral)", eventtype="Oral"),
            _record(paper, decision="Accept (oral)", eventtype="Poster"),
            _record(
                "poster-only",
                title="Poster only",
                topic=None,
                authors=[
                    _author(institution="Xi&#x27;an Jiaotong University"),
                    _author(institution=None),
                ],
            ),
            _record(
                "ed-track", track="https://openreview.net/group?id=NeurIPS.cc/2026/E&D"
            ),
            _record("rejected", decision=None),
        ]
    }

    result = normalize_program(feed, _stats())

    assert result["record_count"] == 3
    assert result["duplicate_records"] == 1
    assert result["denominator_papers"] == 2
    papers = {p["paper_id"]: p for p in result["papers"]}
    assert set(papers) == {paper, "poster-only"}
    assert papers[paper]["presentation"] == "oral"
    assert papers[paper]["field_group"] == "Deep Learning"
    assert papers["poster-only"]["field"] == "未分类"
    assert papers["poster-only"]["author_affiliations"] == [
        ["Xi'an Jiaotong University"],
        [],
    ]


def test_normalize_program_rejects_accepted_record_without_forum_identity():
    feed = {"results": [_record("x", paper_url="")]}

    with pytest.raises(ProgramFeedError, match="forum"):
        normalize_program(feed, _stats())


def test_missing_paper_url_merges_by_uid_with_its_poster_row():
    uid = "a6bb4faacdff9dcdcb6f6e22bc51eac9"
    feed = {
        "results": [
            _record(
                "5ZEdikiayy",
                title="Targeted Review",
                topic="Applications->Everything Else",
                decision="Accept (oral)",
                eventtype="Poster",
                uid=uid,
            ),
            _record(
                "",
                title="Targeted Review",
                topic=None,
                decision="Accept (oral)",
                eventtype="Oral",
                paper_url="",
                uid=uid,
            ),
        ]
    }

    result = normalize_program(feed, _stats())

    assert result["record_count"] == 2
    assert result["duplicate_records"] == 1
    assert result["denominator_papers"] == 1
    paper = result["papers"][0]
    assert paper["paper_id"] == "5ZEdikiayy"
    assert paper["presentation"] == "oral"
    assert paper["field"] == "Applications->Everything Else"
    assert paper["source_url"] == ("https://openreview.net/forum?id=5ZEdikiayy")


def test_conflicting_duplicate_topics_resolve_to_the_oral_event_row():
    feed = {
        "results": [
            _record(
                "TJXYYcODy8",
                title="FLIP",
                topic="Deep Learning->Theory",
                decision="Accept (oral)",
                eventtype="Oral",
            ),
            _record(
                "TJXYYcODy8",
                title="FLIP",
                topic="Deep Learning->Robustness",
                decision="Accept (oral)",
                eventtype="Poster",
            ),
        ]
    }

    result = normalize_program(feed, _stats())

    assert result["denominator_papers"] == 1
    paper = result["papers"][0]
    assert paper["presentation"] == "oral"
    assert paper["field"] == "Deep Learning->Theory"


def test_virtual_event_alias_forum_id_merges_with_real_forum_and_keeps_real_url():
    alias_url = "https://openreview.net/forum?id=2026-Oral--11330-7ac2ef22"
    real_url = "https://openreview.net/forum?id=hXNApWLBZG"
    for results in (
        [
            _record(
                "2026-Oral--11330-7ac2ef22",
                title="Same Paper",
                topic=None,
                decision="Accept (Oral)",
                eventtype="Oral",
                paper_url=alias_url,
                uid="shared-paper-uid",
            ),
            _record(
                "hXNApWLBZG",
                title="Same Paper",
                topic="Deep Learning->Large Language Models",
                decision="Accept (Oral)",
                eventtype="Poster",
                paper_url=real_url,
                uid="shared-paper-uid",
            ),
        ],
        [
            _record(
                "hXNApWLBZG",
                title="Same Paper",
                topic="Deep Learning->Large Language Models",
                decision="Accept (Oral)",
                eventtype="Poster",
                paper_url=real_url,
                uid="shared-paper-uid",
            ),
            _record(
                "2026-Oral--11330-7ac2ef22",
                title="Same Paper",
                topic=None,
                decision="Accept (Oral)",
                eventtype="Oral",
                paper_url=alias_url,
                uid="shared-paper-uid",
            ),
        ],
    ):
        result = normalize_program({"results": results}, _stats())

        assert result["record_count"] == 2
        assert result["duplicate_records"] == 1
        assert result["denominator_papers"] == 1
        paper = result["papers"][0]
        assert paper["paper_id"] == "hXNApWLBZG"
        assert paper["source_url"] == real_url
        assert paper["presentation"] == "oral"
        assert paper["title"] == "Same Paper"
        assert paper["field"] == "Deep Learning->Large Language Models"


def test_duplicate_event_rows_take_title_and_authors_from_winning_presentation():
    for results in (
        [
            _record(
                "same-paper",
                title="Final title",
                topic=None,
                decision="Accept (spotlight)",
                eventtype="Oral",
                authors=[_author(name="Alice", institution="Tsinghua University")],
            ),
            _record(
                "same-paper",
                title="Earlier title",
                topic="Applications->Robotics",
                decision="Accept (spotlight)",
                eventtype="Poster",
                authors=[_author(name="Bob", institution="Google")],
            ),
        ],
        [
            _record(
                "same-paper",
                title="Earlier title",
                topic="Applications->Robotics",
                decision="Accept (spotlight)",
                eventtype="Poster",
                authors=[_author(name="Bob", institution="Google")],
            ),
            _record(
                "same-paper",
                title="Final title",
                topic=None,
                decision="Accept (spotlight)",
                eventtype="Oral",
                authors=[_author(name="Alice", institution="Tsinghua University")],
            ),
        ],
    ):
        result = normalize_program({"results": results}, _stats())

        assert result["denominator_papers"] == 1
        paper = result["papers"][0]
        assert paper["presentation"] == "oral"
        assert paper["title"] == "Final title"
        assert paper["author_affiliations"] == [["Tsinghua University"]]
        assert paper["field"] == "Applications->Robotics"


def test_conflicting_metadata_with_same_winning_presentation_still_fails():
    feed = {
        "results": [
            _record(
                "same-paper",
                title="Title A",
                decision="Accept (oral)",
                eventtype="Oral",
                authors=[_author(name="Alice", institution="Tsinghua University")],
            ),
            _record(
                "same-paper",
                title="Title B",
                decision="Accept (oral)",
                eventtype="Oral",
                authors=[_author(name="Bob", institution="Google")],
            ),
        ]
    }

    with pytest.raises(ProgramFeedError, match="inconsistent"):
        normalize_program(feed, _stats())


def test_alias_row_with_a_duplicate_uid_fails_instead_of_becoming_a_phantom_paper():
    feed = {
        "results": [
            _record("real-a", title="Paper A", uid="shared-uid"),
            _record("real-b", title="Paper B", uid="shared-uid"),
            _record(
                "2026-Oral--1-a",
                title="Phantom alias",
                uid="shared-uid",
            ),
        ]
    }

    with pytest.raises(ProgramFeedError, match="multiple forum papers"):
        normalize_program(feed, _stats())


def test_alias_only_record_without_a_real_forum_fails():
    feed = {
        "results": [
            _record(
                "2026-Oral--1-a",
                title="Alias only",
                uid="unique-uid",
                paper_url="https://openreview.net/forum?id=2026-Oral--1-a",
            )
        ]
    }

    with pytest.raises(ProgramFeedError, match="alias"):
        normalize_program(feed, _stats())


def test_uid_only_accepted_record_uses_the_uid_as_its_identifier():
    feed = {
        "results": [
            _record(
                "",
                title="UID only",
                paper_url="",
                uid="abcdef123456",
            )
        ]
    }

    result = normalize_program(feed, _stats())

    assert result["denominator_papers"] == 1
    paper = result["papers"][0]
    assert paper["paper_id"] == "abcdef123456"
    assert paper["source_url"] == ""


def test_present_paper_url_without_an_id_does_not_fall_back_to_uid():
    feed = {
        "results": [
            _record(
                "ignored",
                title="Bad URL",
                paper_url="https://example.com/paper",
                uid="abcdef123456",
            )
        ]
    }

    with pytest.raises(ProgramFeedError, match="forum id in paper_url"):
        normalize_program(feed, _stats())


def test_normalize_program_rejects_conflicting_duplicate_authors():
    feed = {
        "results": [
            _record(
                "same",
                title="Same title",
                authors=[_author(name="Alice")],
            ),
            _record(
                "same",
                title="Same title",
                authors=[_author(name="Bob")],
            ),
        ]
    }

    with pytest.raises(ProgramFeedError, match="inconsistent"):
        normalize_program(feed, _stats())


def test_same_uid_with_different_forum_ids_is_not_merged():
    feed = {
        "results": [
            _record("forum-one", title="Paper One", uid="shared-uid"),
            _record("forum-two", title="Paper Two", uid="shared-uid"),
        ]
    }

    result = normalize_program(feed, _stats())

    assert result["denominator_papers"] == 2
    assert [paper["paper_id"] for paper in result["papers"]] == [
        "forum-one",
        "forum-two",
    ]


def test_normalize_program_rejects_conflicting_duplicate_titles():
    feed = {
        "results": [
            _record("same", title="Title A"),
            _record("same", title="Title B"),
        ]
    }

    with pytest.raises(ProgramFeedError, match="inconsistent"):
        normalize_program(feed, _stats())


def test_presentation_mapping_is_configurable_for_other_virtual_feeds():
    feed = {
        "results": [
            _record("regular", decision="Accept (regular)", eventtype="Poster"),
            _record("spotlight", decision="Accept (spotlight)", eventtype="Oral"),
            _record(
                "spotlight",
                decision="Accept (spotlight)",
                eventtype="Poster",
            ),
        ]
    }

    with pytest.raises(ProgramFeedError, match="presentation"):
        normalize_program(feed, _stats())

    stats = _stats(
        presentation={
            "decisions": {"accept (regular)": "poster"},
        }
    )
    result = normalize_program(feed, stats)
    papers = {p["paper_id"]: p for p in result["papers"]}
    assert papers["regular"]["presentation"] == "poster"
    assert papers["spotlight"]["presentation"] == "oral"
    assert result["denominator_papers"] == 2


def test_normalize_program_rejects_empty_accepted_set():
    feed = {"results": [_record("x", decision=None)]}

    with pytest.raises(ProgramFeedError, match="no accepted"):
        normalize_program(feed, _stats())


@pytest.mark.parametrize(
    "stats, message",
    [
        (_stats(provider="other"), "provider"),
        (_stats(program_url="http://neurips.cc/feed.json"), "https"),
        (_stats(main_tracks=[]), "main_tracks"),
    ],
)
def test_load_program_rejects_unknown_provider_and_bad_config(stats, message):
    with pytest.raises(ProgramFeedError, match=message):
        load_program({"name": "neurips", "stats": stats})


def test_fetch_program_feed_rejects_oversized_and_http_urls(fake_requests):
    fake_requests.register(PROGRAM_URL, fake_requests.Response(text="0123456789"))

    with pytest.raises(ProgramFeedError, match="exceeds"):
        fetch_program_feed(PROGRAM_URL, max_bytes=5)
    with pytest.raises(ProgramFeedError, match="https"):
        fetch_program_feed("http://neurips.cc/feed.json")


def test_load_program_rejects_invalid_json(fake_requests):
    fake_requests.register(PROGRAM_URL, fake_requests.Response(text="{not-json"))

    with pytest.raises(ProgramFeedError, match="JSON"):
        load_program({"name": "neurips", "stats": _stats()})


def test_fetch_program_feed_streams_caps_and_disables_redirects(monkeypatch):
    import conference_program

    captured = {}

    class Response:
        status_code = 200
        headers = {}

        def __init__(self):
            self.closed = False

        def iter_content(self, chunk_size=1):
            yield b"12345678"
            yield b"90"

        def close(self):
            self.closed = True

    response = Response()

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return response

    monkeypatch.setattr(conference_program.requests, "get", fake_get)
    with pytest.raises(ProgramFeedError, match="exceeds"):
        fetch_program_feed("https://example.com/feed.json", max_bytes=5)

    assert captured["stream"] is True
    assert captured["allow_redirects"] is False
    assert response.closed is True


def test_fetch_program_feed_rejects_redirect_status(monkeypatch):
    import conference_program

    class Response:
        status_code = 302
        headers = {}

        def iter_content(self, chunk_size=1):
            yield b""

        def close(self):
            pass

    monkeypatch.setattr(
        conference_program.requests, "get", lambda *_args, **_kwargs: Response()
    )
    with pytest.raises(ProgramFeedError, match="HTTP 302"):
        fetch_program_feed("https://example.com/feed.json")


def test_normalize_program_bounds_record_and_author_counts(monkeypatch):
    import conference_program

    monkeypatch.setattr(conference_program, "MAX_AUTHORS_PER_PAPER", 2)
    feed = {"results": [_record("p1", authors=[_author() for _ in range(3)])]}
    with pytest.raises(ProgramFeedError, match="too many authors"):
        normalize_program(feed, _stats())

    monkeypatch.setattr(conference_program, "MAX_PROGRAM_RECORDS", 1)
    feed = {"results": [_record("p1"), _record("p2")]}
    with pytest.raises(ProgramFeedError, match="too many records"):
        normalize_program(feed, _stats())


def test_normalize_program_bounds_overlong_text_fields():
    import conference_program

    feed = {
        "results": [
            _record(
                "long-topic",
                topic="x" * (conference_program.MAX_FIELD_CHARS + 1),
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="topic"):
        normalize_program(feed, _stats())

    feed = {
        "results": [
            _record(
                "long-affiliation",
                authors=[
                    _author(
                        institution="y" * (conference_program.MAX_AFFILIATION_CHARS + 1)
                    )
                ],
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="affiliation"):
        normalize_program(feed, _stats())

    feed = {
        "results": [
            _record(
                "long-title",
                title="z" * (conference_program.MAX_TITLE_CHARS + 1),
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="title"):
        normalize_program(feed, _stats())


def test_normalize_program_bounds_identity_and_url_lengths():
    import conference_program

    feed = {
        "results": [
            _record(
                "p1",
                paper_url="",
                uid="u" * (conference_program.MAX_UID_CHARS + 1),
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="uid"):
        normalize_program(feed, _stats())

    feed = {
        "results": [
            _record(
                "p1",
                paper_url="https://openreview.net/forum?id="
                + "x" * (conference_program.MAX_PAPER_URL_CHARS + 1),
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="paper_url"):
        normalize_program(feed, _stats())

    feed = {
        "results": [
            _record(
                "x" * (conference_program.MAX_FORUM_ID_CHARS + 1),
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="forum id"):
        normalize_program(feed, _stats())


def test_normalize_program_rejects_overlong_decision_and_author_name():
    feed = {
        "results": [
            _record(
                "p1",
                decision="Accept (" + "x" * 600 + ")",
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="overlong decision"):
        normalize_program(feed, _stats())

    feed = {
        "results": [
            _record(
                "p1",
                authors=[_author(name="n" * 600)],
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="author name"):
        normalize_program(feed, _stats())


def test_normalize_program_rejects_control_chars_in_identity():
    feed = {
        "results": [
            _record(
                "p1",
                paper_url="",
                uid="u\nFAKE",
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="invalid uid"):
        normalize_program(feed, _stats())

    feed = {
        "results": [
            _record(
                "p1",
                paper_url="https://openreview.net/forum?id=bad%0Aid",
            )
        ]
    }
    with pytest.raises(ProgramFeedError, match="invalid forum id"):
        normalize_program(feed, _stats())
