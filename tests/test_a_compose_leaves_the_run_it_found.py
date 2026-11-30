"""A compose that finds a live review run leaves that run's files as they were.

A plan review is composed under the plan's review node, so a second compose of
the same plan meets the first review's live pointer. The compose answers with
that run when it still stands, and is refused naming it when it has finished
but has not been accepted; neither answer is the composition's own leftovers,
so neither may write anything into the found run's directory. The canonical
exit record lives there and is what the review's acceptance reads, so a compose
that retired it would leave a finished review that nothing can accept as ended.

The two cases are the two answers the endpoint names. One compose finds a
review still working and returns its run id. The other finds a review whose
manifest reads complete, so the run has finished while its pointer still lives,
and the dispatch is refused naming that run. After each, every file in the
run's directory is byte-identical to before, and no file has been added or
removed.

The third case covers the half that is not a compose at all: preparing a new
attempt of the run. The canonical exit record is the surface the run's readers
answer its end from, so it is cleared before a new supervisor starts. When its
content differs from the attempt receipt already filed — the case a stop
creates, which writes the canonical record afresh while the attempt's receipt
keeps the supervisor's earlier sighting — clearing it without filing that
content loses the run's account of how it ended.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import dispatch_launch, plan_review, recovery_review_dispatch, runs

PROJECT = "plan-review-compose-fixture"
SESSION = "coordinator-session"
PLAN = "fixture-plan"
REVIEW_RUN_ID = "r-20261130T123059663857-plan-review-of-fixture-plan"
VERSION = 4
EXITED_AT = "2026-11-30T12:45:19Z"

PLAN_HTML = (
    "<!doctype html><html><head>"
    '<meta charset="utf-8">'
    '<meta name="docs-project" content="{project}">'
    '<meta name="reckon-type" content="plan">'
    '<meta name="plan-slug" content="{slug}">'
    '<meta name="plan-version" content="{version}">'
    '<meta name="plan-modified" content="2026-11-13">'
    "</head><body>"
    '<h2 id="s1">§1 First section</h2>'
    "<p>The first section.</p>"
    "</body></html>"
)


def _plan_text() -> str:
    return PLAN_HTML.format(project=PROJECT, slug=PLAN, version=VERSION)


def _worker_config() -> dict[str, Any]:
    worker = {
        "launch": "cli",
        "command": "codex",
        "model": "some-model",
        "effort": "high",
        "sandbox": "worktree-full",
        "time_budget": "20m",
    }
    return {
        "default_backend": "worker",
        "local_backend": "worker",
        "backends": {"worker": worker},
        "roles": {"review": {"backend": "worker", "execution_capable": True}},
        "fences": {"time_budget": "20m", "needs_help_after_failures": 2},
    }


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    return config_home


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    plans = root / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / f"{PLAN}.html").write_text(_plan_text(), encoding="utf-8")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt", "docs/plans/" + PLAN + ".html"),
        ("commit", "-q", "-m", "chore: seed the compose fixture"),
    ):
        done = subprocess.run(
            ["git", *arguments], cwd=root, capture_output=True, check=False
        )
        assert done.returncode == 0, done.stderr.decode()
    return root


def _plan_path(repository: Path) -> Path:
    return repository / "docs" / "plans" / f"{PLAN}.html"


def _live_review(repository: Path, *, manifest_status: str | None) -> Path:
    """One plan review of the plan, live, with both of its exit receipts."""
    directory = plan_review.review_report_directory(PROJECT, PLAN, REVIEW_RUN_ID)
    directory.mkdir(parents=True, exist_ok=True)
    plan_review.write_review_sidecar(
        directory,
        project=PROJECT,
        plan_slug=PLAN,
        plan_version=VERSION,
        reviewed_blob_sha="0" * 40,
        document=_plan_text(),
        rubric="content",
        report_path=directory / "report.md",
    )
    run_directory = runs.run_dir(REVIEW_RUN_ID)
    run_directory.mkdir(parents=True, exist_ok=True)
    receipt = {
        "run_id": REVIEW_RUN_ID,
        "attempt": 1,
        "exit_code": 0,
        "exited_at": EXITED_AT,
        "recorded_by": "supervisor",
    }
    (run_directory / "exit.json").write_text(json.dumps(receipt), encoding="utf-8")
    (run_directory / "attempt-1-exit.json").write_text(
        json.dumps(receipt, sort_keys=True), encoding="utf-8"
    )
    (run_directory / "worker.json").write_text(
        json.dumps({"run_id": REVIEW_RUN_ID, "attempt": 1}), encoding="utf-8"
    )
    if manifest_status is not None:
        (run_directory / "manifest.md").write_text(
            f"node: plan-review-of-{PLAN}\nstatus: {manifest_status}\n",
            encoding="utf-8",
        )
    pointer: dict[str, Any] = {
        "run_id": REVIEW_RUN_ID,
        "project": PROJECT,
        "session": SESSION,
        "phase": "working",
        "subject": "plan",
        "plan_slug": PLAN,
        "plan_path": str(_plan_path(repository)),
        "repo": str(repository),
        "role": "review",
        "created_at": "2026-11-30T12:37:12Z",
        "node": {
            "id": "plan-review-of-" + PLAN,
            "plan": "",
            "section": "",
            "role": "review",
            "time_budget": "20m",
            "write_paths": [str(directory)],
        },
        "manifest_path": str(run_directory / "manifest.md"),
    }
    runs._write_json(runs.pointer_path(REVIEW_RUN_ID), pointer)
    return run_directory


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _compose(repository: Path) -> dict[str, Any]:
    """Compose the plan's content review exactly as ``crew review`` does."""
    subject = {
        "subject": "plan",
        "project": PROJECT,
        "plan_slug": PLAN,
        "plan_path": str(_plan_path(repository)),
        "repo": str(repository),
        "session": SESSION,
        "rubric": "content",
        "local": True,
        "run_id": runs.new_run_id("plan-review-of-" + PLAN),
    }
    return recovery_review_dispatch.dispatch_review_for_run(
        subject, config=_worker_config(), dry_run=False
    )


def _assert_untouched(run_directory: Path, before: dict[str, bytes]) -> None:
    after = _snapshot(run_directory)
    assert after == before, {
        "removed": sorted(set(before) - set(after)),
        "added": sorted(set(after) - set(before)),
        "changed": sorted(
            name for name in before if name in after and before[name] != after[name]
        ),
    }


def test_a_compose_that_answered_with_the_live_run_leaves_it_untouched(
    crew_home: Path, repository: Path
) -> None:
    """A review still working answers the compose, and the answer writes nothing."""
    run_directory = _live_review(repository, manifest_status=None)
    before = _snapshot(run_directory)

    report = _compose(repository)

    assert report.get("review_run_id") == REVIEW_RUN_ID, report
    assert report.get("dispatched") is False, report
    _assert_untouched(run_directory, before)


def test_a_compose_refused_for_the_live_run_leaves_it_untouched(
    crew_home: Path, repository: Path
) -> None:
    """A finished review's live pointer refuses the compose, and nothing is retired."""
    run_directory = _live_review(repository, manifest_status="complete")
    before = _snapshot(run_directory)

    report = _compose(repository)

    reason = str(report.get("reason") or report.get("lane_gate", {}).get("reason"))
    assert REVIEW_RUN_ID in reason, report
    assert report.get("dispatched") is False, report
    _assert_untouched(run_directory, before)
    assert (run_directory / "exit.json").is_file(), (
        "the compose retired the run's canonical exit record"
    )


def test_preparing_a_new_attempt_keeps_the_canonical_exit_record(
    crew_home: Path, repository: Path
) -> None:
    """A later account of a finished attempt survives the next attempt's launch."""
    run_directory = _live_review(repository, manifest_status="complete")
    attempt_receipt = json.loads(
        (run_directory / "attempt-1-exit.json").read_text(encoding="utf-8")
    )
    canonical = {
        "run_id": REVIEW_RUN_ID,
        "attempt": 1,
        "exit_code": 0,
        "exited_at": EXITED_AT,
        "recorded_by": "crew-stop",
        "stream_records_seen": 4235,
    }
    (run_directory / "exit.json").write_text(json.dumps(canonical), encoding="utf-8")

    dispatch_launch._prepare_attempt_records(
        run_directory,
        run_id=REVIEW_RUN_ID,
        attempt=2,
        attempt_kind="resume",
        attempt_started_at="2026-11-30T13:44:00Z",
    )

    filed = {
        str(path.relative_to(run_directory)): json.loads(
            path.read_text(encoding="utf-8")
        )
        for path in sorted(run_directory.glob("*.json"))
    }
    assert canonical in filed.values(), (
        "the canonical exit record's content survives nowhere in the run directory"
    )
    assert not (run_directory / "exit.json").exists(), (
        "the retired canonical record is still the current attempt's surface"
    )
    assert (
        json.loads((run_directory / "attempt-1-exit.json").read_text(encoding="utf-8"))
        == attempt_receipt
    ), "the attempt's own receipt was overwritten"
