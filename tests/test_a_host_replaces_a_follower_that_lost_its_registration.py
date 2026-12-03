"""A session host replaces a follower whose registration has gone.

Dispatch admits a run only while its session holds a live follower
registration, and the session host answers a follow request by doing nothing
when it already runs a child for the pair. A child that kept running after its
registration was released therefore deadlocked the two: dispatch refused the
session as unwatched, a hand-armed follower handed the pair to the host and
exited, and the host, still counting its old child, started nothing. Measured
on 3 December: an imas-codex follower ten days old, alive and reading the
station, with no registration, while every dispatch for the session refused.

The cases drive ``SessionHost.handle`` with a stub host whose children are pids
the case hands out, a clock the case moves, and a stated registration.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from reckon.crew import session_host

PROJECT = "proj"
SESSION = "sess-owner"


class StubHost(session_host.SessionHost):
    """A host whose children are pids this case hands out and stops on demand."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.spawned: list[int] = []
        self.stopped: list[int] = []
        self._next_pid = 9_000

    def _spawn(self, child: session_host._Child) -> int | None:
        self._next_pid += 1
        self.spawned.append(self._next_pid)
        return self._next_pid

    def _poll_exit(self, child: session_host._Child) -> int | None:
        return None

    def _stop_child(self, child: session_host._Child) -> None:
        if child.pid is not None:
            self.stopped.append(child.pid)
        child.pid = None


@pytest.fixture(autouse=True)
def isolated_crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "crew-home"))


def _host(tmp_path: Path, now: list[float]) -> StubHost:
    return StubHost(
        owner={"pid": os.getpid(), "start_time": "a-state-time-for-the-stub"},
        follower_argv=["a-stub-follower"],
        environ={
            session_host.STATE_DIR_ENV: str(tmp_path / "state"),
            session_host.LOG_DIR_ENV: str(tmp_path / "log"),
            session_host.POLL_ENV: "0.05",
            session_host.BACKOFF_ENV: "0.0",
        },
        clock=lambda: now[0],
        live_view=lambda project, session: None,
    )


def _request(host: StubHost) -> None:
    host.handle(
        json.dumps({"project": PROJECT, "session": SESSION, "owner_checked": True})
    )


def _registration(monkeypatch: pytest.MonkeyPatch, registered: bool) -> None:
    monkeypatch.setattr(
        session_host,
        "follower_state",
        lambda project, session: {"registered": registered, "live": registered},
    )


def test_a_request_replaces_a_child_with_no_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    host = _host(tmp_path, now)
    _registration(monkeypatch, True)
    _request(host)
    assert host.spawned == [9_001]

    now[0] += session_host.REGISTRATION_GRACE_SECONDS + 1
    _registration(monkeypatch, False)
    _request(host)

    assert host.stopped == [9_001], "the unregistered child was not stopped"
    assert host.spawned == [9_001, 9_002], "no replacement follower was started"
    assert host._children[(PROJECT, SESSION)].pid == 9_002


def test_a_registered_child_is_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    host = _host(tmp_path, now)
    _registration(monkeypatch, True)
    _request(host)
    now[0] += session_host.REGISTRATION_GRACE_SECONDS + 1
    _request(host)

    assert host.stopped == []
    assert host.spawned == [9_001]


def test_a_child_still_starting_is_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    host = _host(tmp_path, now)
    _registration(monkeypatch, False)
    _request(host)
    now[0] += 1.0
    _request(host)

    assert host.stopped == []
    assert host.spawned == [9_001]


def test_a_tick_replaces_a_child_with_no_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch the admission service makes sends the host no request.

    So the host checks its running children itself, once per grace, and
    replaces one whose pair has lost its registration.
    """
    now = [1_000.0]
    host = _host(tmp_path, now)
    _registration(monkeypatch, True)
    _request(host)

    now[0] += session_host.REGISTRATION_GRACE_SECONDS + 1
    _registration(monkeypatch, False)
    host.tick()

    assert host.stopped == [9_001], "the unregistered child was not stopped"
    assert host.spawned == [9_001, 9_002], "no replacement follower was started"


def test_a_tick_leaves_a_registered_child_and_checks_once_per_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    host = _host(tmp_path, now)
    _registration(monkeypatch, True)
    checks: list[int | None] = []
    real_check = host._child_is_not_delivering

    def counted_check(child: session_host._Child) -> bool:
        checks.append(child.pid)
        return real_check(child)

    monkeypatch.setattr(host, "_child_is_not_delivering", counted_check)
    _request(host)
    now[0] += session_host.REGISTRATION_GRACE_SECONDS + 1
    host.tick()
    now[0] += 1.0
    host.tick()

    assert host.stopped == []
    assert host.spawned == [9_001]
    assert len(checks) == 1, f"the registration was read on every tick: {checks}"
