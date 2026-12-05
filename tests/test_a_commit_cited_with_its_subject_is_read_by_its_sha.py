"""A commit written as its sha and subject reads as the sha everywhere.

A worker records the commit it delivered the way it reads it in ``git log``::

    92a69d5a8 refactor(imas): read the flux-loop check's inputs from the entry

The manifest check already read the leading token as the revision, but the
promotion path that judges a run's citations handed the whole entry to the
commit lookup, so a citation that resolved passed the check and was refused
hours later as an unresolvable commit. The gate evidence fill read the
manifest's ``commits`` entries raw whenever the run's own range listed no
commit — which is exactly the state of a delivery already merged onto the
primary branch, where ``base..HEAD --not primary`` is empty. Both readers now
resolve the ids an entry carries, and a citation whose leading token names no
commit is refused by the manifest check by value, naming the citation.

The fixtures run a real repository, a real origin and a real pointer under a
temporary configuration home, and the ledger row must record the full sha, so
the promotion is shown to have read the abbreviation as a commit rather than
echoed the entry it was handed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import recovery_review_acceptance, runs
from reckon.crew import review as review_module
from reckon.crew.reports import audit_manifest
from reckon.crew.runs import pointer_path
from tests.helpers.git import git as _git
from tests.test_review_acceptance_promotes import (
    GATE_COMMAND,
    PLAN,
    PROJECT,
    RUN_ID,
    _land_run_commit,
    _store_review,
)
from tests.test_review_acceptance_promotes import (
    repository as _shared_repository_fixture,  # noqa: F401
)


def _resolves(root: Path, revision: str) -> bool:
    """The store's own answer, asked the way the readers ask it."""
    probe = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{revision}^{{commit}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


SUBJECT = "feat: land the run deliverable"

# A citation-shaped value that names no object in any store.
FABRICATED = "a" * 40


@pytest.fixture()
def repository(_shared_repository_fixture: Path) -> Path:  # noqa: F811
    """The acceptance checkout: a real origin, mount and recorded gate."""
    return _shared_repository_fixture


def _gate_log(tmp_path: Path) -> Path:
    """A gate log the manifest check accepts: command header and EXIT line."""
    log = tmp_path / "gate.log"
    log.write_text(f"# command: {GATE_COMMAND}\ngate ran\nEXIT=0\n", encoding="utf-8")
    return log


def _manifest_text(citation: str, log: Path) -> str:
    return (
        "node: cited-with-subject\n"
        "status: complete\n"
        f"commits: {citation}\n"
        "changed_paths: candidate.txt\n"
        f"tests: {GATE_COMMAND}\n"
        f"test_logs:\n  - {log}\n"
    )


def _pointer(
    repository: Path,
    *,
    base: str,
    head: str,
    manifest: Path,
) -> None:
    runs._write_json(
        pointer_path(RUN_ID),
        {
            "run_id": RUN_ID,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(repository),
            "base_sha": base,
            "launch": "in-harness",
            "role": "implement",
            "backend": "native",
            "created_at": "2026-01-01T00:00:00Z",
            "manifest_path": str(manifest),
            "node": {
                "id": "cited-with-subject",
                "plan": PLAN,
                "section": "s2",
                "time_budget": "25m",
                "role": "implement",
                "write_paths": ["candidate.txt"],
            },
        },
    )


def _small_repository(tmp_path: Path) -> Path:
    root = tmp_path / "small-repo"
    root.mkdir()
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "citation-check@example.invalid"),
        ("config", "user.name", "Citation Check"),
        ("config", "commit.gpgsign", "false"),
        ("add", "tracked.txt"),
        ("commit", "-q", "-m", "base"),
    ):
        _git(root, *arguments)
    return root


def test_a_sha_with_its_subject_passes_the_check_and_promotes(
    repository: Path, tmp_path: Path
) -> None:
    """The citation resolves to the full sha on the ledger row."""
    base = _git(repository, "rev-parse", "HEAD")
    head = _land_run_commit(repository)
    abbreviated = head[:8]
    citation = f"{abbreviated} {SUBJECT}"

    # The instrument sees the revision present before the citation is believed.
    assert _resolves(repository, abbreviated)

    manifest_text = _manifest_text(citation, _gate_log(tmp_path))
    audit = audit_manifest(manifest_text, repository=repository)
    assert audit["ok"] is True, audit["findings"]

    manifest = tmp_path / "manifests" / f"{RUN_ID}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(manifest_text, encoding="utf-8")
    _pointer(repository, base=base, head=head, manifest=manifest)
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=head
    )

    report = recovery_review_acceptance.accept_clean_review(runs.read_pointer(RUN_ID))

    assert report is not None, "acceptance declined a clean reviewed delivery"
    assert report["accepted"] is True, report
    assert not pointer_path(RUN_ID).exists()
    [row] = ledger.runs(PROJECT, root=repository)
    assert row["commits"] == [head]
    assert row["promoted_by"] == "review-acceptance"


def test_a_leading_token_that_resolves_to_nothing_is_refused_by_the_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fabricated leading revision is a citation naming nothing."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    root = _small_repository(tmp_path)
    assert not _resolves(root, FABRICATED)

    audit = audit_manifest(
        _manifest_text(f"{FABRICATED} {SUBJECT}", _gate_log(tmp_path)),
        repository=root,
    )

    assert audit["ok"] is False
    assert len(audit["findings"]) == 1, audit["findings"]
    assert FABRICATED in audit["findings"][0]
