"""Every delivered run of one session gets its review composed by the reflex.

Reproduced from temporary-divertor's records of 1 December. Five delivered runs
of one session — field-line-tracing §3 and design-checks §1 to §4 — raised
"review overdue" and the coordinator dispatched each review by hand. Three of
the five (field-line-tracing §3, design-checks §2 and §3) archived a reason that names
the defect plainly: each was delivered by a resumed attempt, its coordinator's
hold named the head that resume replaced, the new head was delivered, and the
review refusal kept reading the hold's *presence* rather than asking whether it
still covered the delivery. For field-line-tracing §3 the held head was
``173e971b`` and the delivered head ``e0c0f967``; design-checks §3 held
``3c5a8436`` and delivered ``72bd29c2``. A hold the resume took defers the
landing of the revision it names and nothing else — ``resume.covers_delivery``
already reads it that way — so the review of the corrected head was owed by a
run whose own record said nothing would review it until the hold was released,
and nothing released it before promotion.

This case delivers five runs of one session in a row, each carrying the shape
the records show, and drives the reflex's own pass after each delivery. Every
run must have a review composed within the reflex's window, and the duty the
run would raise must not be ``review-missing``. At the base revision the
refusal fires on the held-and-superseded head, so no review is composed for any
of the five and the first assertion fails.
"""

from __future__ import annotations

import importlib
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import (
    obligations,
    recovery,
    resumption,
    runs,
    stage_receipts,
)
from reckon.crew import review as review_module
from tests.helpers.git import git as _git

dispatch_module = importlib.import_module("reckon.crew.dispatch")

PROJECT = "delivered-review-fixture"
SESSION = "temporary-divertor-fixture"
#: The five delivered runs, in the order the session delivered them.
RUN_IDS = (
    "r-fixture-field-line-tracing-s3",
    "r-fixture-design-checks-s1",
    "r-fixture-design-checks-s2",
    "r-fixture-design-checks-s3",
    "r-fixture-design-checks-s4",
)
#: The reflex's window: the follower's sweep cadence.
WINDOW_SECONDS = int(resumption.DEFAULT_SWEEP_SECONDS)

CONFIG = {
    "default_backend": "alpha",
    "local_backend": "alpha",
    "backends": {
        "alpha": {
            "launch": "cli",
            "command": "codex",
            "model": "some-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "session_reuse": True,
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}, "review": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


def _commit(repository: Path, paths: dict[str, str], message: str) -> str:
    for name, body in paths.items():
        target = repository / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    subprocess.run(
        ["git", "add", *paths], cwd=repository, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    return _git(repository, "rev-parse", "HEAD")


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A repository, an isolated crew home and the delivered head to review."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    repo = tmp_path / "repo"
    repo.mkdir()
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(repo, *arguments)
    seed = _commit(repo, {"seed.txt": "seed\n"}, "chore: seed")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    delivered = _commit(
        repo,
        {
            "pkg/mod.py": "VALUE = 1\n",
            "docs/plans/fixture-plan.html": (
                '<meta name="docs-project" content="' + PROJECT + '">'
                '<meta name="reckon-type" content="plan">'
                '<meta name="plan-slug" content="fixture-plan">'
                '<h2 id="s2">Every delivered run gets its review composed</h2>'
            ),
        },
        "feat: the delivered change every run carries",
    )
    (config_home / "mounts.json").write_text(
        '{"' + PROJECT + '": "' + str(repo / "docs") + '"}'
    )
    monkeypatch.setattr(
        review_module,
        "review_store_root",
        lambda base_dir=None: config_home / "reviews",
    )
    return {
        "tmp": tmp_path,
        "config_home": config_home,
        "repo": repo,
        "seed": seed,
        "delivered": delivered,
    }


def _write_delivered_run(
    world: dict, run_id: str, *, held_head: str, delivered_head: str
) -> dict:
    """One delivered run whose coordinator hold names the head it replaced.

    The pointer carries the shape the 1 December records show: attempt 2 of a
    resume, the hold naming the pre-resume head, and the manifest the resumed
    attempt wrote after it, reading complete at the new head.
    """
    config_home = world["config_home"]
    repo = world["repo"]
    manifest = config_home / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: {run_id}\nstatus: complete\ncommits: [{delivered_head}]\n",
        encoding="utf-8",
    )
    resumed_at = datetime.now(UTC) - timedelta(hours=1)
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repo),
        "worktree": str(repo),
        "base_sha": world["seed"],
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "phase": "working",
        "attempt": 2,
        "attempt_kind": "resume",
        "attempt_started_at": resumed_at.isoformat(),
        "resume_superseded_head": {
            "head": held_head,
            "at": resumed_at.isoformat(),
        },
        "delivery_hold": {
            "by": "coordinator",
            "at": resumed_at.isoformat(),
            "head": held_head,
            "reason": (
                "a coordinator is resuming this delivered run to steer its "
                "result: the landing waits until that resume's attempt is judged"
            ),
        },
        "manifest_path": str(manifest),
        "node": {
            "id": run_id,
            "plan": "fixture-plan",
            "write_paths": ["pkg/mod.py"],
        },
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    stage_receipts.note_delivery({"run_id": run_id, "to_state": "completed_unpromoted"})
    return pointer


def _drive_the_reflex_pass(world: dict, *, monkeypatch: pytest.MonkeyPatch) -> dict:
    """The follower's own sweep: the pass every delivered run must be composed by."""
    repo = world["repo"]
    worktrees = world["tmp"] / "worktrees"

    def prepare(_repo, session, worker, base):
        path = worktrees / str(session) / str(worker)
        path.mkdir(parents=True, exist_ok=True)
        return {
            "path": str(path),
            "base": base,
            "base_sha": _git(repo, "rev-parse", "HEAD"),
        }

    monkeypatch.setattr(dispatch_module, "_create_worktree", prepare)
    with runs.follower_claim(PROJECT, SESSION, delivery="stream"):
        return resumption.sweep(
            PROJECT,
            session=SESSION,
            config=CONFIG,
            launcher=lambda *a, **k: os.getpid(),
        )


def _request_lag_seconds(run_id: str) -> float | None:
    """The interval from the run's delivery to the reflex's request, or None."""
    instants: dict[str, str] = {}
    for row in stage_receipts.read_receipts(run_id):
        stage = str(row.get("stage") or "")
        at = row.get("at")
        if stage in {"delivery_recorded", "review_requested"} and at:
            instants.setdefault(stage, str(at))
    if "delivery_recorded" not in instants or "review_requested" not in instants:
        return None
    return (
        datetime.fromisoformat(instants["review_requested"])
        - datetime.fromisoformat(instants["delivery_recorded"])
    ).total_seconds()


def _duty_kinds_for(monkeypatch: pytest.MonkeyPatch, run_ids: tuple[str, ...]) -> dict:
    """The duty kind the obligations view raises for each run, if any."""
    monkeypatch.setattr(
        obligations,
        "_classified_rows",
        lambda _project: [
            recovery.classify_pointer(runs.read_pointer(run_id)) for run_id in run_ids
        ],
    )
    result = obligations.obligations(PROJECT, SESSION)
    kinds: dict[str, list[str]] = {run_id: [] for run_id in run_ids}
    for item in result["obligations"]:
        run_id = str(item.get("run_id") or "")
        if run_id in kinds:
            kinds[run_id].append(str(item.get("kind") or ""))
    return kinds


def test_five_delivered_runs_in_a_row_each_get_their_review(
    world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five deliveries, five reflex passes, five reviews, none missing."""
    for run_id in RUN_IDS:
        # Each run's hold names the head its resume replaced; the delivered
        # head is the repository's newest commit, as it was on 1 December, so
        # the hold has stopped covering what the run carries by the time the
        # reflex's pass reads it.
        _write_delivered_run(
            world,
            run_id,
            held_head=world["seed"],
            delivered_head=world["delivered"],
        )
        report = _drive_the_reflex_pass(world, monkeypatch=monkeypatch)
        assert not report.get("error"), report
        recorded = runs.read_pointer(run_id).get("review_dispatch") or {}
        assert str(recorded.get("status") or "") == "dispatched", (
            f"run {run_id} was delivered and its reflex pass composed no review: "
            f"{recorded or report.get('reviews')}"
        )
        assert runs.pointer_path(str(recorded.get("run_id") or "")).exists()
        lag = _request_lag_seconds(run_id)
        assert lag is not None, f"the reflex requested no review for {run_id} at all"
        assert lag <= WINDOW_SECONDS, (
            f"the review for {run_id} was requested {lag:.0f}s after delivery, "
            f"outside the reflex's {WINDOW_SECONDS}s window"
        )

    # A review composed lands a dispatch the obligations reader honours, so no
    # run of the five may still raise review-missing.
    kinds = _duty_kinds_for(monkeypatch, RUN_IDS)
    missing = {
        run_id: kind for run_id, kind in kinds.items() if "review-missing" in kind
    }
    assert not missing, missing


def test_the_hold_that_covers_the_delivered_head_still_withholds_the_review(
    world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard survives the repair: a hold naming this delivery still defers.

    A coordinator that holds the run *at the head it delivered* means the
    correction is still to come, so composing a review of that head would be
    the double-review the hold exists to prevent. This case keeps the hold and
    moves nothing, and shows the reflex still composing nothing.
    """
    run_id = RUN_IDS[0]
    _write_delivered_run(
        world,
        run_id,
        held_head=world["delivered"],
        delivered_head=world["delivered"],
    )

    _drive_the_reflex_pass(world, monkeypatch=monkeypatch)

    recorded = runs.read_pointer(run_id).get("review_dispatch") or {}
    assert str(recorded.get("status") or "") == "held", recorded
