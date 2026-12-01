"""A review that finishes after its subject landed still promotes itself.

A run review files its record inside the directory of the run it reviewed, and
that directory is renamed into the crew home's archive when the reviewed run is
promoted. A review whose worker outlives its subject therefore stores its record
under a path the dispatch declared against the *live* directory, and every
reader that resolves that declaration has to follow it into the archive. The
review's own promotion reads the record both to decide whether it may land and
to file it into the committed store, so a reader that stops at the live path
refuses the promotion for a record it cannot read and leaves the review's
pointer for a coordinator to retire by hand.

The fixture runs a temporary crew home and repository and asserts afterwards
that the workstation's real crew pointer directory is untouched.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from reckon import _plan_html, ledger
from reckon.crew import recovery, review_records, terminal_cleanup
from reckon.crew import review as review_module
from reckon.crew import runs as runs_module
from reckon.crew.runs import _write_json, crew_home, pointer_path, run_dir
from tests.helpers.git import git as _git

PROJECT = "landed-review-fixture"
PLAN = "landed-review-target"
REVIEWED_RUN = "r-20261012T120000000001-reviewed-run"
REVIEW_RUN = "r-20261012T130000000000-review-of-reviewed-run"
REVIEW_NODE_ID = f"review-of-{REVIEWED_RUN}"
REVIEWED_BASE = "b" * 40
REVIEWED_HEAD = "a" * 40


def _write_resource(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    bare = (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{state['slug']}</title>"
        '</head><body><main class="plan-doc"></main></body></html>\n'
    )
    path.write_text(_plan_html.write_state(bare, state), encoding="utf-8")


@pytest.fixture(autouse=True)
def real_crew_home_is_not_a_fixture_target() -> None:
    """No fixture may reach the workstation's real crew pointer directory."""
    live = Path.home() / ".config" / "reckon" / "crew" / "live"
    assert not (live / f"{REVIEW_RUN}.json").exists()
    assert not (live / f"{REVIEWED_RUN}.json").exists()
    yield
    assert not (live / f"{REVIEW_RUN}.json").exists()
    assert not (live / f"{REVIEWED_RUN}.json").exists()


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> Path:
    """A committed repository whose docs directory is the project's mount."""
    assert crew_home().is_relative_to(isolated_reckon_home)
    root = tmp_path / "repo"
    _write_resource(
        root / "docs" / "plans" / f"{PLAN}.html",
        {
            "type": "plan",
            "slug": PLAN,
            "title": "Landed Review Target",
            "status": "active",
            "version": 0,
            "comments": {},
        },
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "worker@example.invalid")
    _git(root, "config", "user.name", "Worker")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "seed.txt", "docs")
    _git(root, "commit", "-q", "-m", "chore: seed repository")
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}),
        encoding="utf-8",
    )
    return root


def _declared_record_path() -> Path:
    """The head-keyed record path a run review's dispatch declares.

    It sits inside the *reviewed* run's own ``review-records`` directory, which
    is where the composer names it and which the archive later carries away.
    """
    return Path(
        review_module.run_review_record_paths(
            runs_module.runs_dir() / REVIEWED_RUN,
            REVIEWED_RUN,
            reviewed_head_sha=REVIEWED_HEAD,
        )[-1]
    )


def _store_review_record(path: Path) -> Path:
    """Write a complete parsed review record at ``path`` and return it."""
    record = {
        "status": "parsed",
        "project": PROJECT,
        "reviewed_run_id": REVIEWED_RUN,
        "review_run_id": REVIEW_RUN,
        "reviewed_base_sha": REVIEWED_BASE,
        "reviewed_head_sha": REVIEWED_HEAD,
        "scores": dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20),
        "total": 20 * len(review_module.REVIEW_DIMENSIONS),
        "findings": [],
        "timestamp": "2026-10-12T13:00:00Z",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _write_review_pointer(repository: Path, tmp_path: Path, record_path: Path) -> None:
    manifest = tmp_path / "manifests" / f"{REVIEW_RUN}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: review-of-reviewed-run\n"
        "status: complete\n"
        "checkpoint: the review record is stored\n",
        encoding="utf-8",
    )
    node: dict = {
        "id": REVIEW_NODE_ID,
        "plan": PLAN,
        "section": "s2",
        "time_budget": "25m",
        "role": "review",
        "write_paths": [str(record_path)],
    }
    pointer: dict = {
        "run_id": REVIEW_RUN,
        "project": PROJECT,
        "repo": str(repository),
        "launch": "in-harness",
        "role": "review",
        "backend": "native",
        "created_at": "2026-10-12T13:00:00Z",
        "manifest_path": str(manifest),
        "node": node,
    }
    _write_json(pointer_path(REVIEW_RUN), pointer)


def _write_review_exit_record() -> None:
    directory = Path(run_dir(REVIEW_RUN))
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "exit.json").write_text(
        json.dumps({"run_id": REVIEW_RUN, "exit_code": 0}),
        encoding="utf-8",
    )


def _archive_subject_run() -> Path:
    """Rename the reviewed run's directory into the crew home's archive."""
    live = runs_module.runs_dir() / REVIEWED_RUN
    destination = terminal_cleanup.archive_dir(REVIEWED_RUN)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(live), str(destination))
    return destination


def test_a_review_of_a_promoted_archived_run_promotes_itself(
    repository: Path, tmp_path: Path
) -> None:
    """The record is read where the archived subject now keeps its records."""
    declared = _store_review_record(_declared_record_path())
    archived = _archive_subject_run()
    archived_record = archived / "review-records" / declared.name
    assert archived_record.is_file(), "fixture must archive the stored record"
    assert not declared.exists(), "the live record path must be gone"

    _write_review_pointer(repository, tmp_path, declared)
    _write_review_exit_record()

    report = recovery.dispatch_awaiting_reviews(
        project=PROJECT, launcher=lambda *args, **kwargs: 0
    )

    assert report["self_promoted"] == [REVIEW_RUN], report
    assert report["review_self_refused"] == [], report
    assert not pointer_path(REVIEW_RUN).exists()
    [row] = ledger.runs(PROJECT, root=repository)
    assert row["run_id"] == REVIEW_RUN
    assert row["promoted_by"] == "review-self"
    # The review's record is stored in the committed store the promotion
    # files it into, keyed by the review run that produced it.
    committed = review_records.committed_record_paths_by_review_run(
        PROJECT, root=repository
    )
    assert committed.get(REVIEW_RUN), committed
    # The subject's own copy survived the archive.
    assert archived_record.is_file()
