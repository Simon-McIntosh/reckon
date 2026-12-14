"""A resume launches the flight layer's launcher when the recorded one remains.

A run pointer records the absolute path its first launch resolved. When a
launcher is installed elsewhere, the old path can still exist — the install left
a binary behind — while the flight layer now resolves the same backend to the
new one. Trusting the recorded path because it resolves launches the launcher
the run has been moved off, which is the defect this file covers: a recorded
path that exists is not a statement that it is still the command to launch.

A resume therefore follows the flight layer whenever its resolution for the
backend differs from the recorded command's, and keeps the recorded command only
when the two resolve to the same executable. The run record keeps naming both,
the path the pointer carried and the command actually launched.

No real pointer directory is read or written — every path the fixture touches
is under the temporary crew home it sets as ``RECKON_HOME``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import reckon.crew.dispatch_sessions as dispatch_sessions_module
from reckon import _backends, crew
from reckon.crew import recovery

PROJECT = "sample"
RUN = "r-a-resume-follows-a-launcher-left-behind"
BACKEND = "clive"

# Two installs of the same backend. Both paths exist, so the recorded one
# resolves; only the flight layer's declaration says which is current.
RECORDED_STUB = "clive-at-the-old-prefix"
CURRENT_STUB = "clive-at-the-new-prefix"


@pytest.fixture()
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, Path, Path]:
    """A run whose recorded launcher still exists, beside a flight layer that
    resolves the same backend to a second stub in this fixture's directory."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))

    bindir = tmp_path / "bin"
    bindir.mkdir()
    recorded = bindir / RECORDED_STUB
    recorded.write_text("#!/bin/sh\nexec cat\n", encoding="utf-8")
    recorded.chmod(0o755)
    current = bindir / CURRENT_STUB
    current.write_text("#!/bin/sh\nexec cat\n", encoding="utf-8")
    current.chmod(0o755)

    config = {
        "default_backend": BACKEND,
        "local_backend": BACKEND,
        "backends": {
            BACKEND: {
                "launch": "cli",
                "command": str(current),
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

    directory = crew.run_dir(RUN)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "stream.jsonl").write_text(
        json.dumps(
            {
                "type": "system",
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
    manifest.write_text(
        "node: launcher-left-behind\nstatus: waiting\n", encoding="utf-8"
    )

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
        "command": str(recorded),
        "agent": {"dialect": BACKEND},
        "node": {
            "id": "launcher-left-behind-node",
            "goal": "resume after the launcher was reinstalled beside the old one",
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
    yield config, recorded, current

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


def test_a_recorded_path_that_still_exists_follows_the_flight_layer(
    run: tuple[dict, Path, Path],
) -> None:
    """The flight layer's launcher wins even though the recorded one resolves."""
    config, recorded, current = run

    plan = _resume(config)

    # The launch runs the flight layer's command, never the recorded path the
    # pointer carries, even though that path is an executable stub that exists.
    assert recorded.exists()
    assert plan.argv[0] == str(current), plan.argv[:1]
    assert plan.argv[0] != str(recorded)

    # The run record keeps the recorded path beside the command it launched.
    record = crew.read_pointer(RUN)
    assert record["command"] == str(recorded)
    assert record["launched_command"] == str(current)


def test_a_flight_layer_resolving_the_recorded_path_resumes_as_before(
    run: tuple[dict, Path, Path],
) -> None:
    """When both resolve to the same executable the recorded command stands."""
    config, recorded, _ = run
    config["backends"][BACKEND]["command"] = str(recorded)

    plan = _resume(config)

    assert plan.argv[0] == str(recorded)
    record = crew.read_pointer(RUN)
    assert record["command"] == str(recorded)
    assert record["launched_command"] == str(recorded)
