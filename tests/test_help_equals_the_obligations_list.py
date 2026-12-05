"""A run reads help exactly when the session owes an action on it.

The pane's help figure is the coordinator's work list, so it must say the same
thing as the obligations view. Measured on one stream: 38 rows went to help, 33
of them review runs, and every one checked needed nothing -- the review had
finished and its own manifest was still being written for its attempt, which
read as an unreadable delivery. Three of the five implement rows were the same
gap or a pointer whose work had already landed. The help counter read up to six
hours while the obligations list showed nothing outstanding.

The endpoint is one equality: a run is help exactly when the obligations list
carries an action for it. Four runs are planted in one crew home -- a review
whose manifest is caught mid-write while its filed record is complete, a landed
implement run whose pointer survives its landing, a run blocked on an
out-of-scope path, and a working run -- and only the blocked run may be help.

Everything the classifier reads is isolated under the test's own home; the real
pointer directory is asserted untouched.
"""

from __future__ import annotations

import json
import socket
import subprocess
import time
from pathlib import Path

import pytest

from reckon import run_store
from reckon.crew import obligations, recovery, runs
from reckon.crew import review as review_module
from reckon.crew import ticker as ticker_module
from reckon.crew.recovery import _fleet_counts
from reckon.crew.recovery_watch import FLEET_SETTLED_STATES, FLEET_UNPROMOTED_STATES
from tests.helpers.git import git as _git

PROJECT = "help-equals-obligations-fixture"
SESSION = "help-equals-obligations-session"

REVIEW_RUN = "r-20261130T090000000001-review-of-the-subject"
SUBJECT_RUN = "r-20261130T080000000001-the-reviewed-delivery"
LANDED_RUN = "r-20261130T080000000002-a-landed-delivery"
BLOCKED_RUN = "r-20261130T090000000002-a-blocked-delivery"
WORKING_RUN = "r-20261130T090000000003-a-working-delivery"

DISPATCHED_AT = "2026-11-30T09:00:00+00:00"

# A body with no ``key: value`` line at all, of the shape a manifest presents
# between a rewrite's truncate and its write: nothing a reader can parse.
MID_WRITE_BODY = "# manifest\n\nstill writing the status line\n"


@pytest.fixture(autouse=True)
def real_pointer_directory_is_not_a_fixture_target():
    """No case may reach the workstation's real crew pointer directory."""
    real_live = Path.home() / ".config" / "reckon" / "crew" / "live"
    before = set(real_live.glob("*.json")) if real_live.exists() else set()
    yield
    after = set(real_live.glob("*.json")) if real_live.exists() else set()
    assert after == before


@pytest.fixture()
def repository(home: Path) -> Path:
    """A real repository with one seed commit and its mount registered."""
    root = home.parent / "repo"
    root.mkdir(parents=True, exist_ok=True)
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed the help fixture"),
    ):
        _git(root, *arguments)
    return root


@pytest.fixture()
def gone_pid() -> int:
    """A pid this test owned and reaped, so the process table answers gone."""
    child = subprocess.Popen(["sleep", "300"])  # noqa: S603, S607
    child.terminate()
    child.wait()
    return child.pid


@pytest.fixture()
def live_pid() -> int:
    """A process that stays alive for the length of one case."""
    child = subprocess.Popen(["sleep", "300"])  # noqa: S603, S607
    yield child.pid
    child.terminate()
    child.wait()


def _run_tree(home: Path, run_id: str) -> Path:
    """A run's own worktree path; no case needs it to exist."""
    tree = home.parent / "worktrees" / run_id
    tree.mkdir(parents=True, exist_ok=True)
    return tree


def _pointer(
    run_id: str,
    repository: Path,
    home: Path,
    *,
    role: str = "implement",
    phase: str = "working",
    manifest_text: str | None = None,
    pid: int | None = None,
    write_paths: list[str] | None = None,
) -> dict:
    manifest = home.parent / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    if manifest_text is not None:
        manifest.write_text(manifest_text, encoding="utf-8")
    record = {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repository),
        "worktree": str(_run_tree(home, run_id)),
        "base_sha": _git(repository, "rev-parse", "HEAD"),
        "phase": phase,
        "role": role,
        "launch": "in-harness",
        "created_at": DISPATCHED_AT,
        "dispatched_at": DISPATCHED_AT,
        "manifest_path": "manifest_path_placeholder",
        "launcher_host": socket.gethostname(),
        "node": {
            "id": run_id,
            "plan": "fixture-plan",
            "section": "fixture-section",
            "role": role,
            "time_budget": "20m",
            "write_paths": write_paths or ["seed.txt"],
        },
    }
    record["manifest_path"] = str(manifest)
    record["pid"] = pid
    runs._write_json(runs.pointer_path(run_id), record)
    return record


def _store_complete_review(*, review_run: str, subject: str, head: str) -> None:
    """File the review ``review_run`` wrote for ``subject`` at ``head``."""
    emitted = "\n".join(
        f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
    )
    record = review_module.parse_review(emitted)
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": subject,
            "review_run_id": review_run,
            "reviewed_base_sha": head,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(record)


def _plant_review_mid_write(repository: Path, home: Path, *, pid: int) -> dict:
    """A review whose manifest a reader meets mid-write; its record is filed."""
    head = _git(repository, "rev-parse", "HEAD")
    path = review_module.review_path(PROJECT, SUBJECT_RUN, reviewed_head_sha=head)
    _store_complete_review(review_run=REVIEW_RUN, subject=SUBJECT_RUN, head=head)
    # The reviewer's supervisor recorded its exit, so the run has ended and its
    # filed record is the whole of what it owes.
    run_directory = runs.run_dir(REVIEW_RUN)
    run_directory.mkdir(parents=True, exist_ok=True)
    (run_directory / "exit.json").write_text(
        json.dumps({"run_id": REVIEW_RUN, "exit_code": 0}), encoding="utf-8"
    )
    return _pointer(
        REVIEW_RUN,
        repository,
        home,
        role="review",
        phase="working",
        manifest_text=MID_WRITE_BODY,
        pid=pid,
        write_paths=[str(path)],
    )


def _plant_landed(repository: Path, home: Path) -> dict:
    """An implement run whose row is in the store and whose pointer survives."""
    head = _git(repository, "rev-parse", "HEAD")
    run_store.append(
        PROJECT,
        {
            "run_id": LANDED_RUN,
            "project": PROJECT,
            "session": SESSION,
            "role": "implement",
            "plan": "fixture-plan",
            "node": "fixture-section",
            "commits": [head],
            "promoted_by": "fixture",
            "completed_at": "2026-11-30T10:00:00+00:00",
        },
    )
    return _pointer(
        LANDED_RUN,
        repository,
        home,
        phase="complete",
        manifest_text=f"node: landed\nstatus: complete\ncommits: [{head}]\n",
    )


def _plant_blocked(repository: Path, home: Path) -> dict:
    return _pointer(
        BLOCKED_RUN,
        repository,
        home,
        manifest_text=(
            "node: blocked\nstatus: blocked\n"
            "blockers: [write scope exceeded: src/other.py]\n"
        ),
    )


def _plant_working(repository: Path, home: Path, *, pid: int) -> dict:
    return _pointer(WORKING_RUN, repository, home, pid=pid)


def _pane_rows() -> dict[str, dict]:
    """The pane's reading of every live pointer, as the producer draws it."""
    rows: dict[str, dict] = {}
    for pointer in obligations._live_pointers(PROJECT):
        run_id = str(pointer.get("run_id") or "")
        row = recovery.classify_pointer(dict(pointer), now_seconds=time.time())
        verdict = row.get("fleet_verdict") or {}
        rows[run_id] = {
            **row,
            "run_id": run_id,
            "state": str(verdict.get("state") or ""),
            "role": str(pointer.get("role") or "")
            or str((pointer.get("node") or {}).get("role") or ""),
            "delivery": row.get("delivery"),
        }
    return rows


def _help_runs(rows: dict[str, dict]) -> set[str]:
    """The runs the pane counts as help, read from its own bucket partition."""
    return {
        run_id
        for run_id, row in rows.items()
        if ticker_module._bucket_of(row["state"]) == ticker_module._HELP_CELL
    }


def _actionable_run_ids() -> set[str]:
    """The runs the obligations list carries an action for."""
    result = obligations.obligations(PROJECT, SESSION)
    return {
        str(item.get("run_id"))
        for item in result.get("obligations") or ()
        if item.get("run_id")
    }


def test_only_the_blocked_run_is_help(
    repository: Path, home: Path, gone_pid: int, live_pid: int
) -> None:
    _plant_review_mid_write(repository, home, pid=gone_pid)
    _plant_landed(repository, home)
    _plant_blocked(repository, home)
    _plant_working(repository, home, pid=live_pid)

    rows = _pane_rows()
    help_runs = _help_runs(rows)
    counts = _fleet_counts(rows)

    # The run whose manifest is mid-write has filed its record, so it is a
    # delivered review and owes no action.
    assert rows[REVIEW_RUN]["classification"] != "unreadable", rows[REVIEW_RUN]
    # The landed run's pointer survives its landing; the store's row settles it,
    # and a head no branch carries yet still reads as delivered, never as help.
    assert rows[LANDED_RUN]["state"] in (
        *FLEET_SETTLED_STATES,
        *FLEET_UNPROMOTED_STATES,
    ), rows[LANDED_RUN]
    # The working run is alive, not owed anything.
    assert rows[WORKING_RUN]["state"] in {
        "dispatched",
        "starting",
        "working",
        "running",
    }, rows[WORKING_RUN]

    # One figure and one list, and they say the same thing.
    assert help_runs == {BLOCKED_RUN}, (help_runs, rows)
    assert counts["blocked"] == len(_actionable_run_ids()), (
        counts,
        _actionable_run_ids(),
    )