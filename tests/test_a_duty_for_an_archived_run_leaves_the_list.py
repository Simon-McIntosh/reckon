"""A discarded run's duty leaves the list once its directory is archived.

A discard records its departure in the run's own directory, so the obligations
read drops the duty the run's leftover record still raises. The run's directory
is later moved under the archive by the terminal cleanup, and the record moves
with it -- out of the live directory a prompt-path reader walks. A station can
still hold an answer computed before the move, so the stop hook re-settles that
answer against the fleet as it reads now, and the departure must be read where
it actually sits.

Discarding and archiving are not the same decision, so archiving alone must not
hide a duty: a run that ended without being discarded keeps the duty its record
carries, whether its directory is live or archived. Both facts are driven
through the served payload a turn reads.

The declared negative control is the base revision, where the archived discard
marker is never read and the first run's duty survives.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import promotion, runs, terminal_cleanup
from tests.helpers.git import git as _git

PROJECT = "archived-discard-fixture"
SESSION = "archived-discard-session"

DISCARDED_RUN = "r-20261201T020000000001-archived-discard-a"
ARCHIVED_RUN = "r-20261201T020000000002-archived-blocked-b"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pid_the_kernel_cannot_issue() -> int:
    """A pid no process holds, so a fixture's liveness reads the same anywhere."""
    try:
        ceiling = int(Path("/proc/sys/kernel/pid_max").read_text().strip())
    except (OSError, ValueError):
        ceiling = 2**22
    return ceiling + 1024


def _run_dir(run_id: str) -> Path:
    directory = runs.run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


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
            "plan": "archived-discard-plan",
            "section": "s85",
            "write_paths": [],
        },
    }
    record.update(fields)
    runs._write_json(runs.pointer_path(run_id), record)


def _blocked_duty(run_id: str) -> dict[str, object]:
    return {
        "run_id": run_id,
        "kind": "blocked",
        "age_seconds": 900,
        "reason": "the run is blocked on a figure review",
        "next_command": f"reckon crew show {run_id}",
    }


def _payload(*run_ids: str) -> dict[str, object]:
    return {
        "obligations": [_blocked_duty(run_id) for run_id in run_ids],
        "summary": {"count": len(run_ids), "oldest_age_seconds": 900},
    }


@pytest.fixture()
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(home / "mounts.json"))
    return home


@pytest.fixture()
def repository(tmp_path: Path, config_home: Path) -> Path:
    """A checkout the fixture's runs record as their repository."""
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed the archived-discard fixture"),
    ):
        _git(root, *arguments)
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _archive(run_id: str, repository: Path) -> Path:
    """Drive the cleanup that retires a run's directory into the archive."""
    archived = terminal_cleanup.archive_ended_run(
        {"run_id": run_id, "repo": str(repository)}, {}
    )
    assert archived.get("run_archived"), archived
    return Path(str(archived["run_archived"]))


def test_an_archived_discard_leaves_the_served_list(repository: Path) -> None:
    """A discarded run raises no duty after its record moves under the archive."""
    from reckon.hooks import coordinator_obligations as hook

    _run_dir(DISCARDED_RUN)
    _pointer(
        DISCARDED_RUN,
        repository,
        phase="blocked",
        pid=_pid_the_kernel_cannot_issue(),
    )
    discarded = promotion.discard(DISCARDED_RUN)
    assert discarded["pointer_removed"] is True, discarded

    # The discard marker is where the crew reads it before the move.
    assert promotion.discard_recorded(DISCARDED_RUN) is True

    live = runs.runs_dir() / DISCARDED_RUN
    archive = _archive(DISCARDED_RUN, repository)

    # The fixture is the state the section names: the directory moved, and the
    # discard record now sits under the archive rather than the live directory.
    assert not live.exists(), f"the run directory did not leave the live set: {live}"
    assert (archive / promotion.DISCARD_RECORD_NAME).is_file(), (
        f"the discard record is not under the archive: {archive}"
    )
    assert promotion.discard_recorded(DISCARDED_RUN) is True

    served = hook.recheck_worktree_held_rows(_payload(DISCARDED_RUN), project=PROJECT)

    served_ids = [str(item.get("run_id") or "") for item in served["obligations"]]
    assert DISCARDED_RUN not in served_ids, (
        "an archived discard's duty reached the served payload: "
        f"{served['obligations']}"
    )
    assert served["summary"]["count"] == 0, served["summary"]


def test_an_archived_run_that_was_not_discarded_keeps_its_duty(
    repository: Path,
) -> None:
    """Archiving alone hides nothing: a run nobody discarded keeps its duty."""
    from reckon.hooks import coordinator_obligations as hook

    _run_dir(ARCHIVED_RUN)
    _pointer(
        ARCHIVED_RUN, repository, phase="blocked", pid=_pid_the_kernel_cannot_issue()
    )
    # The run ended without a discard decision; its pointer goes the way any
    # landed or reaped run's does.
    runs.pointer_path(ARCHIVED_RUN).unlink()

    assert promotion.discard_recorded(ARCHIVED_RUN) is False

    archive = _archive(ARCHIVED_RUN, repository)

    assert not (archive / promotion.DISCARD_RECORD_NAME).exists(), (
        f"a run nobody discarded carries a discard record: {archive}"
    )

    payload = _payload(ARCHIVED_RUN)
    served = hook.recheck_worktree_held_rows(payload, project=PROJECT)

    served_ids = [str(item.get("run_id") or "") for item in served["obligations"]]
    assert ARCHIVED_RUN in served_ids, (
        "a blocked run that was archived but not discarded lost its duty: "
        f"{served['obligations']}"
    )
    assert served["summary"]["count"] == 1, served["summary"]
    assert served["summary"]["oldest_age_seconds"] == 900, served["summary"]
