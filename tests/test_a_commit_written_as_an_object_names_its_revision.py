"""A manifest commit written as an object is read as its revision and subject.

A worker may cite each commit as ``{"sha": "<revision>", "subject": "<line>"}``.
The lander reads the delivered head from the last entry's leading revision, so
an entry kept as the object's JSON text named no revision and every landing of
the run was refused after its review rounds had passed. The parser now spells
the object the way every reader already reads a citation.
"""

from __future__ import annotations

import json

from reckon.crew.queue_landing import _delivered_revision
from reckon.crew.reports import parse_manifest

HEAD = "4c66de6"


def _manifest(commits: str) -> str:
    return f"node: n-s1\nstatus: complete\ncommits: {commits}\n"


def test_an_object_list_reads_as_revisions_with_subjects() -> None:
    commits = json.dumps(
        [
            {"sha": "c1da9f2", "subject": "feat(x): reduce every run"},
            {"sha": HEAD, "subject": "docs(x): quote the focused result"},
        ]
    )
    parsed = parse_manifest(_manifest(commits))["commits"]
    assert parsed == [
        "c1da9f2 feat(x): reduce every run",
        f"{HEAD} docs(x): quote the focused result",
    ]
    assert _delivered_revision(parsed) == HEAD


def test_a_commit_key_names_the_revision_too() -> None:
    commits = json.dumps([{"commit": HEAD, "subject": "fix(x): one"}])
    parsed = parse_manifest(_manifest(commits))["commits"]
    assert _delivered_revision(parsed) == HEAD


def test_an_object_naming_no_revision_keeps_its_text() -> None:
    commits = json.dumps([{"subject": "fix(x): no revision"}])
    parsed = parse_manifest(_manifest(commits))["commits"]
    assert _delivered_revision(parsed) == ""
    assert "no revision" in parsed[-1]


def test_a_plain_list_is_unchanged() -> None:
    parsed = parse_manifest(_manifest(f'["c1da9f2", "{HEAD}"]'))["commits"]
    assert parsed == ["c1da9f2", HEAD]
