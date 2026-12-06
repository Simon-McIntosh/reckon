# ruff: noqa: F811 - imported pytest fixture is injected by name.

"""A session's own harness decides attendance, independently of its follower."""

from __future__ import annotations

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

from reckon.crew import (
    forgotten_runs,
    harness_sessions,
    lost_session_work,
    lost_sessions,
    queue_admission,
    runs,
)
from reckon.crew.follower_registration import (
    _FollowerRegistration,
    _write_watch_record,
    follower_lock_path,
    follower_state,
    renew_follower_lease,
)
from tests.test_a_lost_sessions_reviews_retire import _age_pointer, _queued_review
from tests.test_a_queued_run_is_admitted import (
    PROJECT,
    _config_for,
    _lane_document,
    _launcher,
    _queue,
    admit_repo,  # noqa: F401
)

ENDED = "ended-coordinator"
ACTIVE = "active-coordinator"
AGE_SECONDS = 80 * 3600
ENDED_SESSION = "0f4fa699-2444-4d93-b978-9931302ff6f8"
LIVE_SESSION = "b0a1c2d3-1111-4a2b-9c3d-livesession"


@pytest.fixture
def proxy_fleet(admit_repo, tmp_path, monkeypatch, request):
    """An ended harness with a proxy, and a live harness delivering to a file."""
    for name in (
        "RECKON_FOLLOWER_OWNER",
        "RECKON_SESSION_HOST_SETTLE",
        "RECKON_FOLLOWER_IMAGE_COMMIT",
        "RECKON_FOLLOWER_SOURCE_ROOT",
    ):
        monkeypatch.delenv(name, raising=False)
    stamp = time.time() - AGE_SECONDS
    absent_pid = int(Path("/proc/sys/kernel/pid_max").read_text().strip()) + 4096
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    monkeypatch.setenv("RECKON_HARNESS_SESSIONS_DIR", str(harness_dir))
    separate_processes = getattr(request, "param", None) == "processes"
    ended, active = (
        (ENDED_SESSION, LIVE_SESSION) if separate_processes else (ENDED, ACTIVE)
    )
    for session, pid in ((ended, absent_pid), (active, os.getpid())):
        identities = {
            role: (
                f"r-{'ended' if session == ended else 'live'}-{role}"
                if separate_processes
                else f"{role}-{session}"
            )
            for role in ("review", "implement", "finished")
        }
        (harness_dir / f"{session}.json").write_text(
            json.dumps({"sessionId": session, "pid": pid, "name": session})
        )
        _queued_review(admit_repo, run_id=identities["review"], session=session)
        runs.queue_dispatch(
            _queue(
                admit_repo,
                run_id=identities["implement"],
                node_id=f"implement-{session}",
                session=session,
            )
        )
        directory = runs.run_dir(identities["finished"])
        directory.mkdir(parents=True)
        stream = directory / "stream.jsonl"
        stream.write_text('{"type":"assistant"}\n')
        manifest = directory / "manifest.md"
        manifest.write_text(f"node: {identities['finished']}\nstatus: complete\n")
        pointer = {
            "run_id": identities["finished"],
            "project": PROJECT,
            "session": session,
            "node": {
                "id": "finished",
                "plan": "plan-a",
                "section": "dispatch",
                "role": "implement",
            },
            "phase": "complete",
            "pid": absent_pid,
            "launcher_host": socket.gethostname(),
            "created_at": datetime.fromtimestamp(stamp, UTC).isoformat(),
            "log_path": str(stream),
            "manifest_path": str(manifest),
            "repo": str(admit_repo),
            "worktree": str(admit_repo),
            "base_sha": "",
        }
        runs._write_json(runs.pointer_path(pointer["run_id"]), pointer)
        for run_id in identities.values():
            _age_pointer(run_id, session=session, age_hours=AGE_SECONDS / 3600)
        for path in (stream, manifest, runs.pointer_path(pointer["run_id"])):
            os.utime(path, (stamp, stamp))

    registrations = []
    handles = []
    processes = []
    try:
        if separate_processes:
            processes = [_spawn_sleeper(), _spawn_sleeper()]
            handles.append(
                _proxy_follower(
                    PROJECT,
                    ended,
                    follower_pid=processes[0].pid,
                    armer_pid=processes[1].pid,
                )
            )
            handles.append(
                _proxy_follower(
                    PROJECT, active, follower_pid=os.getpid(), armer_pid=os.getpid()
                )
            )
            assert all(process.poll() is None for process in processes)
            assert processes[0].pid != processes[1].pid != os.getpid()
        else:
            registrations = [
                _FollowerRegistration(PROJECT, ended, delivery="stream"),
                _FollowerRegistration(PROJECT, active, delivery="file"),
            ]
            for registration in registrations:
                assert registration.acquire()
                os.utime(registration._handle.name, (stamp, stamp))
                renew_follower_lease(PROJECT, registration.session)
            assert follower_state(PROJECT, ended)["live"] is True
        assert follower_state(PROJECT, active)["live"] is False
        addresses = harness_sessions.addresses([ended, active])
        assert addresses[ended]["reachable"] is False
        assert addresses[active]["reachable"] is True
        # A proxy can carry the ended id in both of the fallback readings.
        monkeypatch.setattr(
            lost_sessions,
            "live_process_sessions",
            lambda *_args, **_kw: {ended, active},
        )
        monkeypatch.setattr(
            lost_sessions,
            "live_census_pairs",
            lambda: {(PROJECT, ended), (PROJECT, active)},
        )
        yield admit_repo
    finally:
        for registration in registrations:
            registration.release()
        for handle in handles:
            handle.close()
        for process in processes:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def test_a_proxy_cannot_prevent_retirement_and_the_lead_decision(proxy_fleet):
    config, resolve = _config_for()
    config["roles"]["review"] = {}
    config["backends"]["clive"]["lane_document"] = str(
        _lane_document(proxy_fleet.parent, worker_slots=0)
    )
    result = queue_admission.admit_once(
        config_for=resolve,
        launcher=lambda *_a, **_kw: pytest.fail("no launch expected"),
    )
    assert result["retired_lost_session"] == [f"review-{ENDED}"], result
    assert not runs.pointer_path(f"review-{ENDED}").exists()
    assert runs.pointer_path(f"review-{ACTIVE}").exists()
    assert runs.pointer_path(f"implement-{ACTIVE}").exists()
    decisions = lost_session_work.open_decisions()
    assert [row["lost_session"] for row in decisions] == [ENDED]
    assert {row["run_id"] for row in decisions[0]["records"]} == {
        f"implement-{ENDED}",
        f"finished-{ENDED}",
    }


def test_the_ended_sessions_unattended_age_ignores_proxy_renewals(proxy_fleet):
    now = time.time()
    pointers = runs.list_live(project=PROJECT)
    ended = [p for p in pointers if p["session"] == ENDED]
    active = [p for p in pointers if p["session"] == ACTIVE]
    for pointer in ended:
        os.utime(runs.pointer_path(pointer["run_id"]), (now, now))
        if pointer.get("log_path"):
            os.utime(pointer["log_path"], (now, now))
    first = runs._unattended_seconds(PROJECT, ENDED, now_seconds=now, pointers=ended)
    renew_follower_lease(PROJECT, ENDED, now=now + 3600)
    later = runs._unattended_seconds(
        PROJECT, ENDED, now_seconds=now + 3600, pointers=ended
    )
    assert first >= AGE_SECONDS - 60
    assert later == pytest.approx(first + 3600)
    assert (
        runs._unattended_seconds(PROJECT, ACTIVE, now_seconds=now, pointers=active) == 0
    )
    assert lost_sessions.session_lost(PROJECT, ACTIVE, pointers=active)["lost"] is False


def test_the_forgotten_sweep_finds_only_the_ended_sessions_run(proxy_fleet):
    rows = forgotten_runs.forgotten_runs(PROJECT)
    assert [row["run_id"] for row in rows] == [f"finished-{ENDED}"]
    assert rows[0]["unattended_seconds"] >= AGE_SECONDS - 60


def test_the_watcher_sweeps_the_ended_owner_despite_the_proxy(proxy_fleet, monkeypatch):
    from reckon.crew import resumption

    visited = []

    def sweep(_project, *, session, **_kwargs):
        visited.append(session)
        return {}

    monkeypatch.setattr(resumption, "sweep", sweep)
    report = runs.sweep_unfollowed_sessions(
        PROJECT, pointers=runs.list_live(project=PROJECT)
    )
    assert visited == [ENDED]
    assert [row["session"] for row in report["swept"]] == [ENDED]
    assert [row["session"] for row in report["skipped"]] == [ACTIVE]


def test_a_process_carrying_another_session_does_not_attend_this_one(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RECKON_HARNESS_SESSIONS_DIR", str(tmp_path / "harness"))
    monkeypatch.setattr(
        lost_sessions, "live_process_sessions", lambda _sessions: {ACTIVE}
    )
    monkeypatch.setattr(lost_sessions, "live_census_pairs", set)
    assert lost_sessions.session_attended(PROJECT, ACTIVE) is True
    assert lost_sessions.session_attended(PROJECT, ENDED) is None
    old = datetime.fromtimestamp(time.time() - AGE_SECONDS, UTC).isoformat()
    answer = lost_sessions.session_lost(
        PROJECT,
        ENDED,
        pointers=[{"created_at": old}],
        live_sessions={ACTIVE},
        census_pairs=set(),
    )
    assert answer["lost"] is True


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


@pytest.mark.parametrize("proxy_fleet", ["processes"], indirect=True)
def test_a_proxy_follower_does_not_keep_an_ended_session_alive(
    admit_repo: Path, proxy_fleet
) -> None:
    """One pass retires the gone session's review and raises its implement work."""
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

    found = forgotten_runs.forgotten_runs(PROJECT)
    assert "r-ended-finished" in [row["run_id"] for row in found], found


@pytest.mark.parametrize("proxy_fleet", ["processes"], indirect=True)
def test_a_live_harness_keeps_its_work_however_its_follower_delivers(
    admit_repo: Path, proxy_fleet
) -> None:
    """A live session with a file-delivering follower keeps its requests."""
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
