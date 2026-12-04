"""A follower claims the inode readers find at its registration path."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from itertools import permutations

import pytest
from click.testing import CliRunner

from reckon import crew_follow_commands
from reckon.crew import follower_registration as registrations
from reckon.crew import runs
from reckon.crew.dispatch_watch import _watcher_delivery_admission
from reckon.crew.node import WatcherRequired

PROJECT = "replacement-fixture"
SESSION = "session-replaced"

_FOLLOWER = """
import json
import sys
from reckon.crew.follower_registration import (
    _FollowerRegistration, renew_follower_lease,
)

claim = _FollowerRegistration(sys.argv[1], sys.argv[2], delivery="stream")
pause = sys.argv[3] == "pause"
open_claim = claim._open

def open_then_pause():
    global pause
    handle = open_claim()
    if pause:
        pause = False
        print(json.dumps({"opened": True}), flush=True)
        assert json.loads(sys.stdin.readline())["action"] == "continue"
    return handle

claim._open = open_then_pause
try:
    for line in sys.stdin:
        action = json.loads(line)["action"]
        if action == "exit":
            break
        assert action == "acquire"
        held = claim.acquire()
        if held:
            renew_follower_lease(sys.argv[1], sys.argv[2])
        print(json.dumps({"held": held}), flush=True)
finally:
    claim.release("ended")
"""


@contextmanager
def _follower(*, pause=False):
    """Keep a real follower alive with a socket consuming its output."""
    reader, writer = socket.socketpair()
    reader.settimeout(10)
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _FOLLOWER,
            PROJECT,
            SESSION,
            "pause" if pause else "run",
        ],
        stdin=writer,
        stdout=writer,
        stderr=subprocess.PIPE,
    )
    writer.close()
    stream = reader.makefile("rw")

    def command(action):
        stream.write(json.dumps({"action": action}) + "\n")
        stream.flush()

    def receive():
        return json.loads(stream.readline())

    try:
        yield process, command, receive
    finally:
        if process.poll() is None:
            command("exit")
        stream.close()
        reader.close()
        _, error = process.communicate(timeout=10)
        assert process.returncode == 0, error.decode()


def _assert_dispatch_admitted(pid):
    state = registrations.follower_state(PROJECT, SESSION)
    assert state["live"], state
    assert state["follower"]["pid"] == pid, state
    assert (
        _watcher_delivery_admission(
            PROJECT,
            {
                "watcher_live": True,
                "session_attached": state["live"],
                "session_follower_released": state["released"],
            },
            session=SESSION,
            launch_kind="cli",
        )
        is None
    )


@pytest.mark.parametrize("order", list(permutations(("exit", "start", "sweep"))))
def test_replacement_survives_every_exit_start_sweep_order(home, order):
    with _follower() as (old, old_command, old_receive):
        old_command("acquire")
        assert old_receive() == {"held": True}
        _assert_dispatch_admitted(old.pid)
        path = registrations.follower_lock_path(PROJECT, SESSION)
        moment = time.time()
        stale = moment - registrations.FOLLOWER_REGISTRY_STALE_SECONDS - 60
        os.utime(path, (stale, stale))
        with _follower() as (replacement, command, receive):
            for action in order:
                if action == "exit":
                    old_command("exit")
                    old.wait(timeout=10)
                elif action == "start":
                    command("acquire")
                    assert receive()["held"] is (old.poll() is not None)
                else:
                    removed = registrations.sweep_released_followers(
                        PROJECT, now=moment
                    )
                    assert bool(removed) is (
                        order
                        in (("exit", "sweep", "start"), ("start", "exit", "sweep"))
                    )
            command("acquire")
            assert receive() == {"held": True}
            registrations.sweep_released_followers(PROJECT, now=moment)
            _assert_dispatch_admitted(replacement.pid)


def test_a_sweep_between_open_and_lock_is_retried(home):
    with _follower() as (old, old_command, old_receive):
        old_command("acquire")
        assert old_receive() == {"held": True}
        old_command("exit")
        old.wait(timeout=10)
    path = registrations.follower_lock_path(PROJECT, SESSION)
    moment = time.time()
    stale = moment - registrations.FOLLOWER_REGISTRY_STALE_SECONDS - 60
    os.utime(path, (stale, stale))
    with _follower(pause=True) as (replacement, command, receive):
        command("acquire")
        assert receive() == {"opened": True}
        removed = registrations.sweep_released_followers(PROJECT, now=moment)
        assert [row["session"] for row in removed] == [SESSION]
        command("continue")
        assert receive() == {"held": True}
        _assert_dispatch_admitted(replacement.pid)


def test_the_stream_poll_repairs_a_detached_held_registration(home, monkeypatch):
    """The wait pass verifies held claims as well as retrying blocked ones."""
    monkeypatch.setattr(runs, "delivery_mode", lambda: "stream")
    monkeypatch.setattr(
        crew_follow_commands, "_hand_off_from_follower", lambda *a: False
    )
    monkeypatch.setattr(
        crew_follow_commands, "_station_subscriber_for", lambda *a, **k: None
    )
    monkeypatch.setattr(
        crew_follow_commands, "_follower_reloader_for", lambda *a, **k: None
    )

    def stream(project, *, registration, on_poll, **kwargs):
        assert registration.held
        path = registrations.follower_lock_path(PROJECT, SESSION)
        path.unlink()
        assert registrations.follower_state(PROJECT, SESSION)["live"] is False
        on_poll({})
        _assert_dispatch_admitted(os.getpid())
        return iter(())

    monkeypatch.setattr(crew_follow_commands, "_follow_watch_lines", stream)
    result = CliRunner().invoke(
        crew_follow_commands.crew_follow,
        ["--project", PROJECT, "--session", SESSION, "--json"],
    )
    assert result.exit_code == 0, result.exception


def test_missing_registration_really_refuses_dispatch(home):
    with pytest.raises(WatcherRequired, match="has no registered follower"):
        _watcher_delivery_admission(
            PROJECT,
            {"watcher_live": True},
            session=SESSION,
            launch_kind="cli",
        )
