"""A follower armed by another session does not keep an ended session alive.

A session id outlives its harness process: the id is recorded in run pointers
and follower registrations, and nothing removes it. So a session that ended can
still look attended: another session arms ``crew follow --session <gone>`` in
its name, that follower renews the gone session's lease on every wait pass, and
the lost-session derivation reads the renewal as the session being heard. The
gone session's reviews are never retired, its implement work is never raised
where the lead can act on it, and its finished runs are never reported as
forgotten.

These cases pin the reading the plan's §1 asks for: a session whose own harness
process is not alive is not heard, whatever follower or renewed lease carries
in its name. A second session whose harness is alive and whose follower
delivers to a file keeps its work and reads as attended, so the rule is a check
on the session's own harness rather than on delivery mode: a live session that
follows into a file is not lost.

The negative control is the base revision itself: with the ended session's
harness record naming a pid that is gone and its lease renewed a moment ago,
the base reads the session attended, leaves its review queued and raises no
decision.
"""

from __future__ import annotations

# ruff: noqa: F811 - the fixture is imported and also named as each test's parameter.
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import forgotten_runs as forgotten
from reckon.crew import harness_sessions, lost_sessions, queue_admission, runs
from reckon.crew.follower_registration import (
    _write_watch_record,
    follower_lock_path,
    renew_follower_lease,
)
from reckon.crew.runs import pointer_path, run_dir
from tests.test_a_queued_run_is_admitted import (  # noqa: F401 - fixture
    PROJECT,
    _config_for,
    _launcher,
    _queue,
    admit_repo,
)

#: The session whose harness has ended. Another session's follower renews its
#: lease in its name, which is the case this file measures.
ENDED_SESSION = "0f4fa699-2444-4d93-b978-9931302ff6f8"

#: A session whose harness process is alive and whose follower delivers to a
#: file. It must keep its work and read attended.
LIVE_SESSION = "b0a1c2d3-1111-4a2b-9c3d-livesession"

#: The pid of the process that armed the proxy follower, so the registration
#: names a different session's process rather than the ended session's own.
PROXY_ARMER_SESSION = "f11e82bb-2222-4a2b-9c3d-othersession"

HOURS_AGED = 80.0

#: A pid this host cannot hold, the suite's convention for a process that has
#: ended: the suite reads it as ended on every host that runs it.
DEAD_PID = 2_147_483_647


def _record_session(session: str, *, pid: int) -> None:
    """One harness record, as the process that owns the session left it."""
    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{session}.json").write_text(
        json.dumps({"sessionId": session, "name": session, "pid": pid}),
        encoding="utf-8",
    )


def _spawn_sleeper() -> subprocess.Popen:
    """A live process standing in for the session that armed the follower."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _proxy_follower(
    project: str,
    session: str,
    *,
    follower_pid: int,
    armer_pid: int,
) -> Any:
    """Register a follower in a session's name, armed by another process.

    The registration is the shape a ``crew follow --session <gone> > file``
    leaves: a held lock, a record naming a live follower whose consumer is a
    live process of a different session, delivery to a file, and a lease
    renewed now -- the lease is what the lost-session derivation reads.
    """
    path = follower_lock_path(project, session)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    _write_watch_record(
        handle,
        {
            "project": project,
            "session": session,
            "pid": follower_pid,
            "parent_pid": armer_pid,
            "delivery": "file",
            "started_at": datetime.now(tz=UTC).isoformat(),
            "host": socket.gethostname(),
        },
    )
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    renew_follower_lease(project, session, now=time.time())
    return handle


def _queued(
    repository: Path,
    run_id: str,
    *,
    session: str,
    role: str,
    node_id: str,
) -> dict[str, Any]:
    runs.queue_dispatch(
        _queue(repository, node_id=node_id, run_id=run_id, session=session)
    )
    stamp = (datetime.now(tz=UTC) - timedelta(hours=HOURS_AGED)).isoformat()

    def rewrite(current: dict[str, Any]) -> dict[str, Any]:
        current["session"] = session
        current["role"] = role
        node = current.setdefault("node", {})
        node["role"] = role
        current["created_at"] = stamp
        current["queued_at"] = stamp
        return current

    record = runs._mutate_pointer(run_id, rewrite)
    _age(run_id)
    return record


def _finished(
    repository: Path, run_id: str, *, session: str, node_id: str
) -> dict[str, Any]:
    """One finished run the session never promoted."""
    runs.queue_dispatch(
        _queue(repository, node_id=node_id, run_id=run_id, session=session)
    )
    stamp = (datetime.now(tz=UTC) - timedelta(hours=HOURS_AGED)).isoformat()
    directory = run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    stream = directory / "stream.jsonl"
    stream.write_text('{"type":"assistant"}\n', encoding="utf-8")
    manifest = directory / "manifest.md"
    manifest.write_text(f"node: {run_id}\nstatus: complete\n", encoding="utf-8")

    def rewrite(current: dict[str, Any]) -> dict[str, Any]:
        current["session"] = session
        current["phase"] = "complete"
        current["manifest_path"] = str(manifest)
        current["log_path"] = str(stream)
        current["created_at"] = stamp
        return current

    record = runs._mutate_pointer(run_id, rewrite)
    _age(run_id)
    return record


def _age(run_id: str) -> None:
    """Move a run's pointer, stream and directory one age into the past."""
    stamp = time.time() - HOURS_AGED * 3600.0
    directory = run_dir(run_id)
    touched = [pointer_path(run_id), directory]
    stream = directory / "stream.jsonl"
    if stream.exists():
        touched.append(stream)
    manifest = directory / "manifest.md"
    if manifest.exists():
        touched.append(manifest)
    for path in touched:
        os.utime(path, (stamp, stamp))


@pytest.fixture()
def proxy_follower(admit_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A gone session kept 'alive' by another session's follower, and a live one."""
    sessions = tmp_path / "harness-sessions"
    monkeypatch.setenv(harness_sessions.HARNESS_SESSIONS_DIR_ENV, str(sessions))
    _record_session(ENDED_SESSION, pid=DEAD_PID)
    _record_session(LIVE_SESSION, pid=os.getpid())

    processes = [_spawn_sleeper(), _spawn_sleeper()]
    handles = [
        _proxy_follower(
            PROJECT,
            ENDED_SESSION,
            follower_pid=processes[0].pid,
            armer_pid=processes[1].pid,
        ),
        _proxy_follower(
            PROJECT,
            LIVE_SESSION,
            follower_pid=os.getpid(),
            armer_pid=os.getpid(),
        ),
    ]
    try:
        yield {"processes": processes, "handles": handles}
    finally:
        for handle in handles:
            handle.close()
        for process in processes:
            process.kill()
            process.wait(timeout=10)


def test_a_proxy_follower_does_not_keep_an_ended_session_alive(
    admit_repo: Path, proxy_follower
) -> None:
    """One pass retires the gone session's review and raises its implement work."""
    _queued(
        admit_repo,
        "r-ended-review",
        session=ENDED_SESSION,
        role="review",
        node_id="ended-review",
    )
    _queued(
        admit_repo,
        "r-ended-implement",
        session=ENDED_SESSION,
        role="implement",
        node_id="ended-implement",
    )
    _finished(
        admit_repo, "r-ended-finished", session=ENDED_SESSION, node_id="ended-finished"
    )

    pointers = runs.list_live(project=PROJECT)
    answer = lost_sessions.session_lost(PROJECT, ENDED_SESSION, pointers=pointers)
    assert answer["lost"] is True, (
        "a session whose own harness has ended is not kept alive by a follower "
        f"another session armed in its name: {answer}"
    )
    last_heard = datetime.fromisoformat(answer["last_heard_at"])
    assert datetime.now(tz=UTC) - last_heard > timedelta(hours=72), (
        "the gone session's last-heard instant is its own work, not the lease a "
        f"proxy follower renewed a moment ago: {answer['last_heard_at']}"
    )

    _config, resolve = _config_for()
    recorded: list = []
    result = queue_admission.admit_once(
        config_for=resolve, launcher=_launcher(recorded)
    )

    assert "r-ended-review" in result["retired_lost_session"], result
    assert "r-ended-review" not in [
        pointer["run_id"] for pointer in runs.list_live(project=PROJECT)
    ]

    from reckon.crew import lost_session_work as raised

    decisions = raised.open_decisions()
    assert len(decisions) == 1, decisions
    named = {row["run_id"] for row in decisions[0]["records"]}
    assert "r-ended-implement" in named, named
    assert decisions[0]["lost_session"] == ENDED_SESSION, decisions[0]

    found = forgotten.forgotten_runs(PROJECT)
    assert "r-ended-finished" in [row["run_id"] for row in found], found


def test_a_live_harness_keeps_its_work_however_its_follower_delivers(
    admit_repo: Path, proxy_follower
) -> None:
    """A live session with a file-delivering follower keeps its requests."""
    _queued(
        admit_repo,
        "r-live-review",
        session=LIVE_SESSION,
        role="review",
        node_id="live-review",
    )
    _queued(
        admit_repo,
        "r-live-implement",
        session=LIVE_SESSION,
        role="implement",
        node_id="live-implement",
    )

    answer = lost_sessions.session_lost(PROJECT, LIVE_SESSION)
    assert answer["lost"] is False, answer

    _config, resolve = _config_for()
    result = queue_admission.admit_once(config_for=resolve, launcher=_launcher([]))

    assert "r-live-review" not in result["retired_lost_session"], result
    live = [
        pointer["run_id"]
        for pointer in runs.list_live(project=PROJECT)
        if pointer["session"] == LIVE_SESSION
    ]
    assert "r-live-review" in live, "a live session's review stays queued"
