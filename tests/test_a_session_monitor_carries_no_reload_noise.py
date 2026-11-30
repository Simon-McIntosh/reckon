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
from reckon.crew import follower_reload, station_store

REPO_ROOT = Path(__file__).resolve().parents[1]

OLD = "0" * 40
NEW = "1" * 40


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
