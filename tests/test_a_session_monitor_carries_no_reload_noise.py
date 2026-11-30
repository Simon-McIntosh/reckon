"""A session host's monitor carries only rows the session must act on.

A session host's standard error is the stream its Claude session reads as a
monitor, but the host reuses the station's image reloader, which writes every
reload decision there. Reload decisions are routine: on 29--30 November 17 of
the 21 lines in one session's monitor over 6.5 hours were the host's own reload
progress, and the lead read a "does not import" deferral as a broken build.
This node moves each reload decision to the log file the host already keeps for
its children's stderr, and leaves the monitor for the one thing it is for: a
failure the session must act on, as one line naming the action.

The case drives a real :class:`SessionHost` and a real
:class:`~reckon.crew.session_host._HostReloader`, so the note it proves absent
from the monitor is the one the station's own reloader emits, not a stand-in.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from reckon import checkout_trust
from reckon.crew import follower_reload, runs, station_store

REPO_ROOT = Path(__file__).resolve().parents[1]

OLD = "0" * 40
NEW = "1" * 40
NEWER = "2" * 40


def _module():
    from importlib import import_module

    return import_module("reckon.crew.session_host")


def _owner(module) -> dict:
    return {
        "pid": os.getpid(),
        "start_time": module.process_start_time(os.getpid()),
    }


def _environ(tmp_path: Path) -> dict[str, str]:
    return {
        "RECKON_SESSION_HOST_STATE_DIR": str(tmp_path / "state"),
        "RECKON_SESSION_HOST_LOG_DIR": str(tmp_path / "logs"),
    }


def _reloading_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A host whose reloader defers one image, then re-executes onto it.

    The station's materialise-prove-exec sequence is steered so the first
    replacement finds the image unproved and the second proves it. The exec is
    captured rather than performed, so the case observes the decision the host
    made without replacing the test process.
    """
    module = _module()
    runtime_root = tmp_path / "runtime"
    image = runtime_root / "reload-trees" / "key" / NEW
    image.mkdir(parents=True)
    proofs = [([], "the image does not import"), (["reckon"], "")]
    monkeypatch.setattr(checkout_trust, "source_code_identity", lambda *a, **k: NEW)
    monkeypatch.setattr(
        checkout_trust,
        "materialize_committed_tree",
        lambda root, revision, *, active_root=None: (
            image,
            [],
            [],
            os.open(os.devnull, os.O_RDONLY),
        ),
    )
    monkeypatch.setattr(
        checkout_trust,
        "reckon_imports",
        lambda root: proofs.pop(0) if proofs else (["reckon"], ""),
    )
    monkeypatch.setattr(follower_reload, "image_reexec_environment", lambda *a, **k: {})
    monkeypatch.setattr(
        station_store, "runtime_root_source", lambda **k: (runtime_root, "test")
    )
    execs: list[str] = []
    monkeypatch.setattr(os, "execve", lambda path, argv, env: execs.append("exec"))

    environ = _environ(tmp_path)
    reloader = module._HostReloader(REPO_ROOT, environ=environ)
    reloader._station.identity = OLD
    host = module.SessionHost(owner=_owner(module), environ=environ, reloader=reloader)
    return host, execs


def _log_text(host) -> str:
    path = host._log_path
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_reload_decisions_stay_off_the_monitor_and_reach_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A deferral and a re-exec write to the log file, never to stdout or stderr.

    The host is put through one deferred reload, while the image is unproved,
    then a second pass that proves and re-executes onto it. Every decision the
    reloader makes is read back from the log file; the monitor stream holds
    none of them.
    """
    host, execs = _reloading_host(tmp_path, monkeypatch)

    host.maybe_reload()
    host.maybe_reload()

    captured = capsys.readouterr()
    monitor = captured.out + captured.err
    log = _log_text(host)

    assert execs == ["exec"], "the re-execution onto the proved image did not run"
    assert "station-reload:" not in monitor, monitor
    assert "station-reload: deferred" in log, log
    assert f"station-reload: re-executing from {OLD} onto {NEW}" in log, log


def test_a_follower_reload_writes_its_log_and_leaves_the_monitor_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A follower's deferral and re-execution never reach its own streams.

    The follower's standard output is the stream its reader watches for
    delivered rows, so a reload decision drawn there is the noise this node
    exists to remove. The reloader is driven through one deferred reload, while
    the new image does not import, and then a second pass that proves the next
    image and re-executes onto it. Neither decision may appear in the captured
    stdout or stderr; the follower's log file carries both, and an ordinary row
    written through the same row writer still reaches stdout.
    """
    from reckon.crew_follow_commands import _echo_follow_line

    project = "reload-noise-fixture"
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    stamp = [NEW]
    monkeypatch.setattr(runs, "follower_code_stamp", lambda: stamp[0])
    monkeypatch.setattr(
        checkout_trust, "tracked_reckon_tree_is_dirty", lambda root: (False, "")
    )
    image = tmp_path / "reload-trees" / NEWER
    image.mkdir(parents=True)
    monkeypatch.setattr(
        checkout_trust,
        "materialize_committed_tree",
        lambda root, revision, *, active_root=None: (
            image,
            [],
            [],
            os.open(os.devnull, os.O_RDONLY),
        ),
    )
    proofs = [([], "the new image does not import"), (["reckon"], "")]
    monkeypatch.setattr(
        checkout_trust,
        "reckon_imports",
        lambda root: proofs.pop(0) if proofs else (["reckon"], ""),
    )
    from importlib import import_module

    dispatch_module = import_module("reckon.crew.dispatch")
    monkeypatch.setattr(
        dispatch_module, "_export_launched_workers_for_reexec", lambda: None
    )
    monkeypatch.setattr(follower_reload, "image_reexec_environment", lambda *a, **k: {})
    execs: list[str] = []
    monkeypatch.setattr(os, "execve", lambda path, argv, env: execs.append("exec"))
    clock = [1000.0]
    monkeypatch.setattr(follower_reload.time, "monotonic", lambda: clock[0])

    reloader = follower_reload._FollowerReloader(project, None)
    reloader.code_stamp = OLD

    reloader.poll({})
    assert execs == [], "the follower re-executed onto an image that does not import"

    stamp[0] = NEWER
    clock[0] += runs.FOLLOWER_FRESHNESS_SECONDS + 1
    reloader.poll({})

    captured = capsys.readouterr()
    monitor = captured.out + captured.err

    assert execs == ["exec"], "the re-execution onto the proved image did not run"
    assert "deferred its reload" not in monitor, monitor
    assert "re-executing from" not in monitor, monitor

    log_path = follower_reload.follower_reload_log_path(project)
    log = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    assert "deferred its reload: the new image does not import" in log, log
    assert f"re-executing from {OLD} onto {NEWER}" in log, log

    # The rows this follower exists to deliver are untouched: one written
    # through the same row writer reaches standard output as before.
    _echo_follow_line("run r-1 moved working -> delivered")
    rows = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert rows == ["run r-1 moved working -> delivered"], rows


def test_an_unstartable_follower_is_one_line_naming_the_action(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The failure a session must read reaches its stream as one actionable line.

    A host that cannot start its follower has nothing to show and the session
    has to act, so this is the case the noise rule is carved out for: exactly
    one line on standard error, naming the fix and where to read the detail.
    """
    module = _module()
    host = module.SessionHost(
        owner=_owner(module),
        environ=_environ(tmp_path),
        follower_argv=["/nonexistent-reckon-follower-xyz"],
    )
    child = module._Child(project="alpha", session="sess")

    host._spawn(child)

    captured = capsys.readouterr()
    assert captured.out == "", captured.out
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1, captured.err
    assert "cannot start the follower for alpha/sess" in lines[0], lines[0]
    assert str(host._log_path) in lines[0], "the line does not say where to look"
