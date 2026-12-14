"""A resume chooses its launcher by the executable, not by the spelling.

A run pointer records the command its first launch resolved. Usually that is an
absolute path, but a record may carry a bare command — the name the host's
search path resolves — while the flight layer names the same binary by its
absolute path. The two spell the same launcher, so a resume of that run is not a
launcher move: it launches that executable and records no move.

The distinction is drawn between executables, not between strings. Comparing the
recorded command and the flight layer's command as text makes the bare-command
case read as a move, and a resume then replaces one spelling of a binary with
another for no reason. When the flight layer does resolve the backend to a
different executable, that is a move and the flight layer's command is launched.

No real pointer directory is read or written — every path the fixture touches is
under the temporary crew home it sets as ``RECKON_HOME``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import reckon.crew.dispatch_sessions as dispatch_sessions_module
from reckon import _backends, crew
from reckon.crew import recovery

PROJECT = "sample"
RUN = "r-a-resume-chooses-its-launcher-by-executable"
BACKEND = "clive"
# A bare name no host install answers: the fixture's own search path must
# find it, so the case cannot pass by resolving the operator's launcher.
STUB = "clive-at-a-fixture-search-path"


@pytest.fixture()
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, Path, Path]:
    """A run whose recorded command is a bare name for a stub the flight layer
    also names by absolute path, plus a second stub at another path."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))

    bindir = tmp_path / "bin"
    bindir.mkdir()
    binary = bindir / STUB
    binary.write_text("#!/bin/sh\nexec cat\n", encoding="utf-8")
    binary.chmod(0o755)

    other_bindir = tmp_path / "other-bin"
    other_bindir.mkdir()
    other = other_bindir / STUB
    other.write_text("#!/bin/sh\nexec cat\n", encoding="utf-8")
    other.chmod(0o755)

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

    directory = crew.run_dir(RUN)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "stream.jsonl").write_text(
        json.dumps({"type": "system", "session_id": "clive-session"}) + "\n",
        encoding="utf-8",
    )
    (directory / "prompt.txt").write_text("carry the node home\n", encoding="utf-8")
    (directory / recovery.EXIT_RECORD_NAME).write_text(
        json.dumps({"run_id": RUN, "exit_code": 0}), encoding="utf-8"
    )
    manifest = tmp_path / "manifest.md"
    manifest.write_text("node: launcher-edges\nstatus: waiting\n", encoding="utf-8")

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
        # The recorded command is the bare name a search path resolves, not an
        # absolute path. The search path is the one the record itself carries.
        "command": STUB,
        "backend_search_path": [str(bindir)],
        "agent": {"dialect": BACKEND},
        "node": {
            "id": "launcher-edges-node",
            "goal": "resume without treating a spelling difference as a move",
            "plan": "fixture",
            "section": "resume",
            "spec_level": "guided",
            "done_when": "the resumed launch is chosen by executable",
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
    yield config, binary, other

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
    return dispatch_sessions_module.resume_plan(  # type: ignore[arg-type]
        RUN, "carry on", config=config
    )


def test_a_bare_recorded_command_is_not_a_launcher_move(
    run: tuple[dict, Path, Path],
) -> None:
    """The bare name and the flight layer's absolute path are one launcher."""
    config, binary, _ = run

    plan = _resume(config)

    # The stub runs, and it is the one both spellings name.
    assert plan.argv[0] == str(binary), plan.argv[:1]

    record = crew.read_pointer(RUN)
    # The recorded spelling stands and the launched command resolves to the
    # same executable, so the run names no move.
    assert record["command"] == STUB
    assert record["launched_command"] == str(binary)
    assert record["launcher_moved"] is False


def test_a_second_stub_at_another_path_is_a_launcher_move(
    run: tuple[dict, Path, Path],
) -> None:
    """A flight layer resolving a different executable moves the launcher."""
    config, binary, other = run
    config["backends"][BACKEND]["command"] = str(other)

    plan = _resume(config)

    assert plan.argv[0] == str(other), plan.argv[:1]
    assert plan.argv[0] != str(binary)

    record = crew.read_pointer(RUN)
    assert record["command"] == STUB
    assert record["launched_command"] == str(other)
    assert record["launcher_moved"] is True
