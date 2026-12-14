"""A resume follows its backend's launcher when the recorded path has moved.

A run pointer records the absolute path its first launch resolved. A launcher
installed elsewhere is not at that path any more, so a resume that fed the
recorded path back into its composition refused — the recorded path was trusted
for a fact that only the flight layer can answer now — while the flight layer
resolved the same backend to its new path and queued requests were unaffected.

A resume therefore launches the command the flight layer resolves for the run's
backend now, exactly as a fresh launch does, and records both the path the
pointer carried and the command it actually launched. A backend the flight layer
resolves nowhere is still refused, and the refusal names the recorded path and
every search path it consulted. A pointer whose recorded path still resolves is
launched from that path, unchanged.

Two further properties are checked here. Resolving the moved launcher is not a
licence to launch anything: a backend with no executable anywhere is refused in
the same file. And no real pointer directory is read or written — every path the
fixture touches is under the temporary crew home it sets as ``RECKON_HOME``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import reckon.crew.dispatch_sessions as dispatch_sessions_module
from reckon import _backends, crew
from reckon.crew import recovery
from reckon.crew.dispatch_launch import LaunchResolutionError

PROJECT = "sample"
RUN = "r-a-resume-follows-a-moved-launcher"
BACKEND = "clive"
STUB = "clive"

# The recorded path names an install that is no longer there. It is absolute,
# as a recorded command always is, and it is under the fixture's own tree so a
# test can never resolve it by accident.
MOVED_LAUNCHER = "clive-at-the-old-prefix"


@pytest.fixture()
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, Path]:
    """A run whose recorded launcher has moved, plus the flight layer that
    resolves the same backend to a stub in this fixture's own directory."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))

    bindir = tmp_path / "bin"
    bindir.mkdir()
    binary = bindir / STUB
    binary.write_text("#!/bin/sh\nexec cat\n", encoding="utf-8")
    binary.chmod(0o755)

    config = {
        "default_backend": BACKEND,
        "local_backend": BACKEND,
        "backends": {
            BACKEND: {
                "launch": "cli",
                "command": str(binary),
                "sandbox": "worktree-full",
                "time_budget": "25m",
                "session_reuse": True,
            }
        },
        "roles": {"implement": {}},
        "budget": {
            "utilisation_ceiling_pct": 100,
            "resume_reserve_pct": 5,
            "exhausted_statuses": [],
        },
        "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
    }

    repo = tmp_path / "repo"
    repo.mkdir()
    worktree = tmp_path / "tree"
    worktree.mkdir()
    old_prefix = tmp_path / "old-prefix"
    old_prefix.mkdir()

    directory = crew.run_dir(RUN)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "stream.jsonl").write_text(
        json.dumps(
            {
                "type": "system",
                "subtype": "init",
                "session_id": "clive-session",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (directory / "prompt.txt").write_text("carry the node home\n", encoding="utf-8")
    (directory / recovery.EXIT_RECORD_NAME).write_text(
        json.dumps({"run_id": RUN, "exit_code": 0}), encoding="utf-8"
    )
    manifest = tmp_path / "manifest.md"
    manifest.write_text("node: moved-launcher\nstatus: waiting\n", encoding="utf-8")

    pointer = {
        "run_id": RUN,
        "project": PROJECT,
        "repo": str(repo),
        "worktree": str(worktree),
        "launch": "cli",
        "backend": BACKEND,
        "dialect": BACKEND,
        "role": "implement",
        "pid": None,
        "pid_start_time": None,
        "session_id": "clive-session",
        "session_harness": BACKEND,
        "attempt": 1,
        "base_sha": "HEAD",
        "log_path": str(directory / "stream.jsonl"),
        "manifest_path": str(manifest),
        "prompt_path": str(directory / "prompt.txt"),
        "phase": "blocked",
        "command": str(old_prefix / MOVED_LAUNCHER),
        "agent": {"dialect": BACKEND},
        "node": {
            "id": "moved-launcher-node",
            "goal": "resume after the launcher moved",
            "plan": "fixture",
            "section": "resume",
            "spec_level": "guided",
            "done_when": "the resumed launch uses the flight layer's command",
            "role": "implement",
            "time_budget": "25m",
            "write_paths": ["package/target.py"],
        },
    }
    crew._write_json(crew.pointer_path(RUN), pointer)

    monkeypatch.setattr(dispatch_sessions_module, "FENCE_WORKERS", False)
    monkeypatch.setattr(dispatch_sessions_module, "process_alive", lambda pid: False)
    monkeypatch.setattr(
        dispatch_sessions_module, "_budget_verdict", lambda **kwargs: {"held": False}
    )
    yield config, binary

    landed = [
        path
        for path in (
            Path.home() / ".config" / "reckon" / "crew" / "runs" / RUN,
            Path.home() / ".config" / "reckon" / "crew" / "live" / f"{RUN}.json",
        )
        if path.exists()
    ]
    assert not landed, f"the real crew home carries this file's run paths: {landed}"


def _resume(config: dict) -> _backends.LaunchPlan:
    return dispatch_sessions_module.resume_plan(RUN, "carry on", config=config)  # type: ignore[arg-type]


def test_the_recorded_path_no_longer_resolving_still_resumes(
    run: tuple[dict, Path],
) -> None:
    """The stale recorded path is replaced by the flight layer's command."""
    config, binary = run
    pointer = crew.read_pointer(RUN)
    stale = str(pointer["command"])

    plan = _resume(config)

    # The launch runs the command the flight layer resolves, never the path the
    # pointer recorded.
    assert plan.argv[0] == str(binary), plan.argv[:1]
    assert plan.argv[0] != stale

    # The run record keeps the recorded path beside the one it launched, so a
    # moved launcher is visible afterwards.
    record = crew.read_pointer(RUN)
    assert record["command"] == stale
    assert record["launched_command"] == str(binary)


def test_a_backend_that_resolves_nowhere_is_still_refused(
    run: tuple[dict, Path], tmp_path: Path
) -> None:
    config, _ = run
    # The flight layer names a command no directory holds, and the recorded
    # path is gone, so there is nothing left to launch.
    config["backends"][BACKEND]["command"] = "clive-no-such-command"
    stale = str(crew.read_pointer(RUN)["command"])

    with pytest.raises(LaunchResolutionError) as refused:
        _resume(config)

    message = str(refused.value)
    assert "cannot be resolved on the PATH" in message
    assert stale in message


def test_a_recorded_path_that_still_resolves_resumes_as_before(
    run: tuple[dict, Path],
) -> None:
    """A pointer whose recorded path exists is launched from that path."""
    config, binary = run
    record = crew.read_pointer(RUN)
    record["command"] = str(binary)
    crew._write_json(crew.pointer_path(RUN), record)

    plan = _resume(config)

    assert plan.argv[0] == str(binary)
    after = crew.read_pointer(RUN)
    assert after["command"] == str(binary)
    assert after["launched_command"] == str(binary)
