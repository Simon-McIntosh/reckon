"""The obligations list never asks for work already done.

A duty is derived from records a run leaves behind: a refused promotion, a
stale claim, a launch failure. A record outlives the state it was written
about, so a run that has landed, one that is working again, and one a
coordinator has discarded each kept raising a duty whose printed command could
only fail or repeat a decision already taken. One project saw
``promotion-failed`` for two landed runs, a claim hold for a run that was
working, and ``launch-failed`` for a run discarded as told.

Four facts are measured here, each through the view a coordinator reads. A
landed run whose head the primary branch already carries is listed nowhere,
whatever its refused promotion record still says. A run whose worker is alive
is listed nowhere, though its pointer still carries the claim record that held
it before it launched and a refusal from an earlier attempt. A run carrying a
discard marker raises nothing, though its launch failure is still on disk. And
a run refused for a reason nobody has answered still raises its duty, and the
command the list prints for it is accepted as printed.

The declared negative control is the base revision, where the landed run is
listed as ``promotion-failed``.
"""

from __future__ import annotations

import json
import os
import shlex
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import cli
from reckon.crew import obligations, promotion, promotion_requests, runs
from tests.helpers.git import git as _git

PROJECT = "done-work-fixture"
SESSION = "done-work-session"

LANDED_RUN = "r-landed-with-refused-promotion"
WORKING_RUN = "r-working-with-stale-claim"
DISCARDED_RUN = "r-discarded-after-launch-failure"
REFUSED_RUN = "r-genuinely-refused"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pid_the_kernel_cannot_issue() -> int:
    """A pid no process holds, so a fixture's liveness reads the same anywhere."""
    try:
        ceiling = int(Path("/proc/sys/kernel/pid_max").read_text().strip())
    except (OSError, ValueError):
        ceiling = 2**22
    return ceiling + 1024


def _pointer(run_id: str, repository: Path, **fields: object) -> None:
    record: dict[str, object] = {
        "run_id": run_id,
        "project": PROJECT,
        "repo": str(repository),
        "session": SESSION,
        "created_at": _now(),
        "attempt_started_at": datetime.now(UTC).isoformat(),
        "attempt": 1,
        "node": {
            "id": run_id,
            "plan": "done-work-plan",
            "section": "s59",
            "write_paths": [],
        },
    }
    record.update(fields)
    runs._write_json(runs.pointer_path(run_id), record)


def _run_dir(run_id: str) -> Path:
    directory = runs.run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _refused_promotion(run_id: str) -> None:
    """A promotion refused on an earlier attempt, and never answered since."""
    directory = runs.crew_home() / "promotion-requests"
    directory.mkdir(parents=True, exist_ok=True)
    runs._write_json(
        directory / f"{run_id}.json",
        {
            "ok": True,
            "run_id": run_id,
            "request_id": f"{run_id}-refused",
            "kind": "complete",
            "phase": promotion_requests.FAILED,
            "project": PROJECT,
            "session": SESSION,
            "node": run_id,
            "plan": "done-work-plan",
            "requested_at": _now(),
            "finished_at": _now(),
            "error": "no passing gate arm was recorded",
            "options": {"gate": "passed"},
        },
    )


def _duties() -> list[dict]:
    return obligations.obligations(PROJECT, SESSION)["obligations"]


def _duties_for(run_id: str) -> list[dict]:
    return [item for item in _duties() if item.get("run_id") == run_id]


@pytest.fixture()
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(home / "mounts.json"))
    return home


@pytest.fixture()
def repository(tmp_path: Path, config_home: Path) -> Path:
    """A checkout the project's landed heads move, registered as its mount."""
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed the done-work fixture"),
    ):
        _git(root, *arguments)
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _detached_worktree(repository: Path, name: str) -> tuple[Path, str, str]:
    """A run's tree holding a commit the primary branch may then take."""
    base = _git(repository, "rev-parse", "HEAD")
    tree = repository.parent / name
    _git(repository, "worktree", "add", "-q", "--detach", str(tree), "HEAD")
    (tree / "delivered.txt").write_text("delivered\n", encoding="utf-8")
    _git(tree, "add", "--", "delivered.txt")
    _git(tree, "commit", "-q", "-m", "test: deliver the run's work")
    return tree, _git(tree, "rev-parse", "HEAD"), base


def test_a_landed_run_is_listed_nowhere(repository: Path) -> None:
    """A run whose head main carries owes no duty, refused promotion or not."""
    tree, delivered, base = _detached_worktree(repository, "landed-tree")
    _git(repository, "merge", "-q", delivered)
    run = _run_dir(LANDED_RUN)
    (run / "manifest.md").write_text(
        f"---\nstatus: complete\ncommits:\n  - {delivered}\n---\n",
        encoding="utf-8",
    )
    _pointer(
        LANDED_RUN,
        repository,
        phase="complete",
        worktree=str(tree),
        head=delivered,
        base_sha=base,
    )
    _refused_promotion(LANDED_RUN)

    from reckon.crew.recovery_classification import _head_on_primary_branch

    # The fixture really is landed: the branch reaches the delivered head, and
    # the refusal's record really is still refused.
    assert (
        _head_on_primary_branch(repository, delivered, datetime.now(UTC).timestamp())
        is True
    ), "the fixture's head is not on the primary branch"

    assert _duties_for(LANDED_RUN) == [], (
        "a landed run was asked for work the branch already carries: "
        f"{_duties_for(LANDED_RUN)}"
    )


def test_a_working_run_is_listed_nowhere(repository: Path) -> None:
    """A run whose worker is alive owes nothing, though old records survive it."""
    run = _run_dir(WORKING_RUN)
    (run / "manifest.md").write_text(
        "---\nstatus: working\n---\ncarrying the node\n", encoding="utf-8"
    )
    # A delivered head the primary branch has not taken, so nothing but the live
    # worker can settle this refusal: a head main already carried would settle
    # it as landed and leave the working settlement unread.
    tree, delivered, base = _detached_worktree(repository, "working-tree")
    # The claim record that held this request before the run launched, and a
    # refusal from an earlier attempt, are both still on disk.
    _pointer(
        WORKING_RUN,
        repository,
        phase="working",
        role="implement",
        pid=os.getpid(),
        worktree=str(tree),
        head=delivered,
        base_sha=base,
        queue_hold={
            "verdict": "held-on-claim",
            "reason": "a live run holds docs/state/x.json",
            "recorded_at": _now(),
            "holder": {"run_id": "r-a-peer", "path": "docs/state/x.json"},
        },
        failure={
            "kind": (
                "DirectoryClaimConflict: the write path 'docs/state' overlaps "
                "the live claim 'docs/state/x.json' held by run 'r-a-peer'"
            )
        },
        failure_at=_now(),
    )
    _refused_promotion(WORKING_RUN)

    # The fixture really is working: the recorded process is this one.
    assert runs.record_process_alive(runs.read_pointer(WORKING_RUN)) is True

    # The refusal is put to the duty builder directly. A row is raised there
    # from the request alone, so the working settlement is what keeps it from
    # existing -- not a later filter hiding a row already built.
    raised = promotion_requests.failure_obligations(PROJECT, SESSION)
    assert [item for item in raised if item.get("run_id") == WORKING_RUN] == [], (
        f"a working run's refusal was raised as a duty: {raised}"
    )

    assert _duties_for(WORKING_RUN) == [], (
        f"a working run was asked for work it is doing: {_duties_for(WORKING_RUN)}"
    )


def test_a_discarded_run_is_listed_nowhere(repository: Path) -> None:
    """A run a coordinator discarded raises no duty, though its failure stays."""
    run = _run_dir(DISCARDED_RUN)
    (run / "stderr.log").write_text(
        "srun: error: Unable to allocate resources: Connection refused\n",
        encoding="utf-8",
    )
    _pointer(
        DISCARDED_RUN,
        repository,
        phase="launch-failed",
        pid=_pid_the_kernel_cannot_issue(),
        launch_failures=[
            {
                "recorded_at": _now(),
                "kind": "launch-failed",
                "backend": "srun",
                "exit_status": 97,
                "stderr_tail": (
                    "srun: error: Unable to allocate resources: Connection refused\n"
                ),
            }
        ],
    )
    runs._write_json(
        promotion.discard_spool_path(DISCARDED_RUN),
        {"run_id": DISCARDED_RUN, "reason": "discarded as told"},
    )

    # The fixture really is the discarded state: the marker is on disk.
    assert promotion.discard_recorded(DISCARDED_RUN) is True

    assert _duties_for(DISCARDED_RUN) == [], (
        f"a discarded run was asked to discard again: {_duties_for(DISCARDED_RUN)}"
    )


@pytest.mark.parametrize("marker", ["run-directory", "shared-spool"])
def test_a_discarded_run_raises_no_duty_on_the_served_payload(
    repository: Path, marker: str
) -> None:
    """The served hook payload drops a discarded run, as the crew view does.

    A station publishes its payload without the obligations derivation, so the
    drop that view applies is not carried in what the hook reads. Without the
    same drop here a coordinator who has already discarded a run is asked for
    it again on the surface a turn actually reads. Both places a departure can
    be recorded are driven, because the hook reads the markers itself rather
    than through the crew: a discard of a request that never had a run
    directory lands in the shared spool, and one of a run that had a directory
    lands in that directory.
    """
    from reckon.hooks import coordinator_obligations as hook

    _run_dir(DISCARDED_RUN)
    _pointer(
        DISCARDED_RUN,
        repository,
        phase="launch-failed",
        pid=_pid_the_kernel_cannot_issue(),
    )
    path = (
        promotion.discard_record_path(DISCARDED_RUN)
        if marker == "run-directory"
        else promotion.discard_spool_path(DISCARDED_RUN)
    )
    runs._write_json(path, {"run_id": DISCARDED_RUN, "reason": "discarded as told"})
    payload = {
        "obligations": [
            {
                "run_id": DISCARDED_RUN,
                "kind": "launch-failed",
                "age_seconds": 600,
                "reason": "the run never started",
                "next_command": f"reckon crew discard {DISCARDED_RUN}",
            },
            {
                "run_id": REFUSED_RUN,
                "kind": "promotion-failed",
                "age_seconds": 120,
                "reason": "the promotion was refused",
                "next_command": f"reckon crew show {REFUSED_RUN}",
            },
        ],
        "summary": {"count": 2, "oldest_age_seconds": 600},
    }

    # The fixture really is the discarded state: the marker is on disk.
    assert promotion.discard_recorded(DISCARDED_RUN) is True

    served = hook.recheck_worktree_held_rows(payload, project=PROJECT)

    served_ids = [str(item.get("run_id") or "") for item in served["obligations"]]
    assert DISCARDED_RUN not in served_ids, (
        f"a discarded run's duty reached the served payload: {served['obligations']}"
    )
    assert REFUSED_RUN in served_ids, served["obligations"]
    assert served["summary"]["count"] == 1, served["summary"]
    assert served["summary"]["oldest_age_seconds"] == 120, served["summary"]


def test_a_genuine_refusal_still_raises_a_command_that_runs(repository: Path) -> None:
    """A refusal nobody answered keeps its duty, and its command is accepted."""
    tree, delivered, base = _detached_worktree(repository, "refused-tree")
    run = _run_dir(REFUSED_RUN)
    (run / "manifest.md").write_text(
        f"---\nstatus: complete\ncommits:\n  - {delivered}\n---\n",
        encoding="utf-8",
    )
    _pointer(
        REFUSED_RUN,
        repository,
        phase="complete",
        worktree=str(tree),
        head=delivered,
        base_sha=base,
        pid=_pid_the_kernel_cannot_issue(),
    )
    _refused_promotion(REFUSED_RUN)

    duties = _duties_for(REFUSED_RUN)
    assert duties, "a genuine refusal raised no duty"
    assert duties[0]["kind"] == "promotion-failed", duties[0]
    command = str(duties[0]["next_command"])
    arguments = shlex.split(command)
    assert arguments[:2] == ["reckon", "crew"], command

    result = CliRunner().invoke(cli.main, arguments[1:])

    assert result.exit_code == 0, (
        f"the command the duty printed was refused: {command!r}: {result.output}"
    )
