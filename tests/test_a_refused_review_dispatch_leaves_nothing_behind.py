"""A review dispatch's answer matches what it wrote.

A coordinator that runs ``crew review --run`` reads one document: it says the
review is queued, or it says the dispatch was refused. A router hold queues the
owed review on purpose, and the queued pointer is then real state the admission
pass will launch. An answer that reported ``dispatched: false`` with
``error: lane-paused`` at exit 1 while that pointer stood told the coordinator
nothing had been dispatched, so the owed review went unowned. The same shape
reached a full roster. A shut gate is the other half: nothing is queued, and
nothing may be left behind — no live pointer, no run root, no claim.

A review pointer that reaches ``starting`` and never spawns a worker is state
nobody is coming back for. It held the head it claimed until a coordinator
discarded it by hand, so it is retired on the sweep once the stranded-launch
bound has passed, naming why.

The negative controls fail at the base revision: the held dispatch answered
refused while its queued pointer existed, and the withheld ``starting`` pointer
was still ``starting`` after the bound.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import cli
from reckon.crew import review as review_module
from reckon.crew import runs

dispatch_module = importlib.import_module("reckon.crew.dispatch")
admission_module = importlib.import_module("reckon.crew.dispatch_admission")
obligations_module = importlib.import_module("reckon.crew.obligations")
recovery_review_dispatch = importlib.import_module(
    "reckon.crew.recovery_review_dispatch"
)

PROJECT = "refused-review-dispatch"
SESSION = "refused-review-fixture"
LOCAL_BACKEND = "clive"
STRANDED_BOUND_SECONDS = 900

CONFIG = {
    "default_backend": LOCAL_BACKEND,
    "local_backend": LOCAL_BACKEND,
    "backends": {
        LOCAL_BACKEND: {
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


def _git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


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
    """A repository, an isolated crew home and a delivered implement run."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    flight_file = config_home / "flight.yaml"
    flight_file.write_text(
        "version: 1\n"
        "default_backend: clive\n"
        "local_backend: clive\n"
        "backends:\n"
        "  clive:\n"
        "    launch: cli\n"
        "    command: codex\n"
        "    model: some-model\n"
        "    effort: high\n"
        "    sandbox: worktree-full\n"
        "    session_reuse: true\n"
        "    time_budget: 25m\n"
        "roles:\n"
        "  implement: {}\n"
        "  review: {}\n"
        "fences:\n"
        "  time_budget: 25m\n"
        "  needs_help_after_failures: 2\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RECKON_FLIGHT_CONFIG", str(flight_file))
    repo = tmp_path / "repo"
    repo.mkdir()
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(repo, *arguments)
    _commit(repo, {"seed.txt": "seed\n"}, "chore: seed")
    delivered = _commit(
        repo,
        {
            "pkg/mod.py": "VALUE = 1\n",
            "docs/plans/fixture-plan.html": (
                '<meta name="docs-project" content="' + PROJECT + '">'
                '<meta name="reckon-type" content="plan">'
                '<meta name="plan-slug" content="fixture-plan">'
                '<meta name="plan-status" content="active">'
                '<h2 id="s1">The delivered change</h2>'
            ),
        },
        "feat: the delivered change",
    )
    (config_home / "mounts.json").write_text(
        '{"' + PROJECT + '": "' + str(repo / "docs") + '"}'
    )
    monkeypatch.setattr(
        review_module,
        "review_store_root",
        lambda base_dir=None: config_home / "reviews",
    )
    monkeypatch.setattr(
        obligations_module, "_utc_now", lambda: datetime(2026, 11, 22, tzinfo=UTC)
    )
    return {"tmp": tmp_path, "config_home": config_home, "repo": repo, "delivered": delivered}


def _write_run(world: dict, *, run_id: str, head: str) -> dict:
    """One complete, unpromoted implement run whose worktree is the repo."""
    repo = world["repo"]
    manifest = world["config_home"] / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: {run_id}\nstatus: complete\ncommits: [{head}]\n", encoding="utf-8"
    )
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repo),
        "worktree": str(repo),
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "manifest_path": str(manifest),
        "node": {
            "id": run_id,
            "plan": "fixture-plan",
            "section": "s1",
            "write_paths": ["pkg/mod.py"],
        },
    }
    runs.run_dir(run_id).mkdir(parents=True, exist_ok=True)
    runs._write_json(runs.pointer_path(run_id), pointer)
    return pointer


def _payload(outcome) -> dict:
    text = outcome.stdout.strip()
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(text.splitlines()[-1])


def _review_cli(run_id: str):
    return CliRunner().invoke(
        cli.main, ["crew", "review", "--project", PROJECT, "--run", run_id]
    )



def _queued_review_ids() -> list[str]:
    """Live pointers in the queued phase for this project, other than the run."""
    return [
        str(pointer.get("run_id") or "")
        for pointer in runs.list_live(project=PROJECT)
        if str(pointer.get("phase") or "") == "queued"
    ]


def _patch_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the launch a router hold that stores its own queued request.

    The hold reaches the reflex exactly as the dispatch raises it: no queued
    record on the exception, so the reflex stores the request through its own
    queueing path and the pointer the answer names is one it wrote.
    """

    def hold(**kwargs):
        raise admission_module.LaneHeld(
            {"held": True, "state": "held", "detail": "the router grants 0 slots"}
        )

    monkeypatch.setattr(dispatch_module, "dispatch", hold)


def _review_claim_paths() -> list[Path]:
    from reckon.crew.dispatch_claims import NODE_DISPATCH_CLAIM_DIRECTORY

    from reckon.crew.run_paths import crew_home

    root = crew_home() / NODE_DISPATCH_CLAIM_DIRECTORY
    if not root.is_dir():
        return []
    return sorted(root.glob("review-*.json"))


def test_a_held_dispatch_answers_queued_naming_its_queued_pointer(
    world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A router hold stores the request, and the answer names the queued run."""
    run_id = "r-held"
    _write_run(world, run_id=run_id, head=world["delivered"])
    _patch_hold(monkeypatch)

    outcome = _review_cli(run_id)

    payload = _payload(outcome)
    assert outcome.exit_code == 0, outcome.output
    assert payload.get("ok") is True, payload
    assert payload.get("queued") is True, payload
    queued_ids = _queued_review_ids()
    assert payload.get("run_id") in queued_ids, (payload, queued_ids)
    assert payload.get("phase") == "queued", payload
    # The queued pointer the answer names is real, on disk, and still there.
    queued_pointer = runs.read_pointer(str(payload["run_id"]))
    assert str(queued_pointer.get("phase") or "") == "queued", queued_pointer


def test_a_shut_gate_answers_refused_and_leaves_nothing_behind(
    world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused gate queues nothing, so no pointer, run root or claim survives."""
    run_id = "r-shut"
    _write_run(world, run_id=run_id, head=world["delivered"])

    def paused(**kwargs):
        raise admission_module.LanePaused(
            {"state": "paused", "reason": "the gate is paused for maintenance"}
        )

    monkeypatch.setattr(dispatch_module, "dispatch", paused)
    live_before = {str(p.get("run_id") or "") for p in runs.list_live(project=PROJECT)}
    roots_before = set(os.listdir(runs.runs_dir())) if runs.runs_dir().is_dir() else set()

    outcome = _review_cli(run_id)

    payload = _payload(outcome)
    assert outcome.exit_code != 0, outcome.output
    assert payload.get("error") == "lane-paused", payload
    assert not payload.get("queued"), payload
    live_after = {str(p.get("run_id") or "") for p in runs.list_live(project=PROJECT)}
    assert live_after == live_before, (live_before, live_after)
    roots_after = set(os.listdir(runs.runs_dir())) if runs.runs_dir().is_dir() else set()
    assert roots_after == roots_before, roots_after
    # The reviewed run keeps its own directory, but nothing the refused
    # dispatch composed into it survives: no brief for a review nothing will
    # launch, and no record directory for a reviewer that was never started.
    reviewed_root = runs.run_dir(run_id)
    left = list(reviewed_root.iterdir())
    assert not (reviewed_root / "review-brief.md").exists(), left
    assert not (reviewed_root / "review-records").exists(), left
    assert _review_claim_paths() == []


def test_a_full_roster_answers_queued_naming_its_queued_pointer(
    world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full roster queues the review instead of refusing it."""
    run_id = "r-roster"
    _write_run(world, run_id=run_id, head=world["delivered"])

    def full(**kwargs):
        raise admission_module.RosterFull(
            "the roster is full", occupancy=4, limit=4, occupying=["a", "b", "c", "d"]
        )

    monkeypatch.setattr(dispatch_module, "dispatch", full)

    outcome = _review_cli(run_id)

    payload = _payload(outcome)
    assert outcome.exit_code == 0, outcome.output
    assert payload.get("queued") is True, payload
    assert payload.get("run_id"), payload
    queued_pointer = runs.read_pointer(str(payload["run_id"]))
    assert str(queued_pointer.get("phase") or "") == "queued", queued_pointer


def test_no_live_producer_answers_queued_naming_its_queued_pointer(
    world: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project with no producer queues the review rather than dropping it."""
    from reckon.crew.node import WatcherRequired

    run_id = "r-producer"
    _write_run(world, run_id=run_id, head=world["delivered"])

    def no_watcher(**kwargs):
        raise WatcherRequired(
            PROJECT,
            {"watcher_live": False, "ensure_line": "reckon crew watch --project " + PROJECT},
        )

    monkeypatch.setattr(dispatch_module, "dispatch", no_watcher)

    outcome = _review_cli(run_id)

    payload = _payload(outcome)
    assert outcome.exit_code == 0, outcome.output
    assert payload.get("queued") is True, payload
    assert payload.get("run_id"), payload
    queued_pointer = runs.read_pointer(str(payload["run_id"]))
    assert str(queued_pointer.get("phase") or "") == "queued", queued_pointer


def _write_starting_review(world: dict, *, reviewed: str, head: str, age: float) -> str:
    """A review pointer that reached ``starting`` and spawned no worker."""
    review_run_id = f"r-review-of-{reviewed}"
    pointer = {
        "run_id": review_run_id,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(world["repo"]),
        "phase": "starting",
        "role": "review",
        "reviewed_run_id": reviewed,
        "created_at": datetime.fromtimestamp(
            time.time() - age, tz=UTC
        ).isoformat(),
        "node": {"id": f"review-of-{reviewed}", "write_paths": []},
    }
    runs._write_json(runs.pointer_path(review_run_id), pointer)
    return review_run_id


def test_a_withheld_starting_pointer_is_retired_after_the_bound(
    world: dict,
) -> None:
    """A review launch that spawned no worker is retired, naming why."""
    reviewed = "r-reviewed"
    head = world["delivered"]
    _write_run(world, run_id=reviewed, head=head)
    review_run_id = _write_starting_review(
        world, reviewed=reviewed, head=head, age=STRANDED_BOUND_SECONDS + 120
    )

    retired = recovery_review_dispatch.retire_withheld_reviews(
        PROJECT, now_seconds=time.time()
    )

    assert [row["run_id"] for row in retired] == [review_run_id], retired
    assert "never spawned a worker" in retired[0]["reason"], retired[0]
    assert not runs.pointer_path(review_run_id).exists()
    marker = (
        importlib.import_module("reckon.crew.promotion").discard_record_path(
            review_run_id
        )
    )
    spool = importlib.import_module("reckon.crew.promotion").discard_spool_path(
        review_run_id
    )
    assert marker.is_file() or spool.is_file()


def test_a_young_starting_pointer_is_left_alone(world: dict) -> None:
    """A launch that is merely young is in flight, not stranded."""
    reviewed = "r-reviewed-young"
    head = world["delivered"]
    _write_run(world, run_id=reviewed, head=head)
    review_run_id = _write_starting_review(
        world, reviewed=reviewed, head=head, age=30
    )

    retired = recovery_review_dispatch.retire_withheld_reviews(
        PROJECT, now_seconds=time.time()
    )

    assert retired == []
    assert runs.pointer_path(review_run_id).exists()