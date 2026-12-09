"""A re-review continues from its own writable copy of the prior conversation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from reckon import _backends, crew, ledger
from tests import test_session_resumes_only_its_own_task as sessions
from tests.test_session_resumes_only_its_own_task import repo as session_repo

repo = session_repo


FIRST_TURN = """
import json, os, pathlib, sys
home = pathlib.Path(os.environ[sys.argv[1]])
argv = json.loads(sys.argv[2])
session = None
for flag in ('--resume', 'resume'):
    if flag in argv:
        session = argv[argv.index(flag) + 1]
if session and not list(home.rglob('*' + session + '*.jsonl')):
    sys.exit('No conversation found with session ID: ' + session)
print(json.dumps({'first_turn': True, 'resumed_session': session, 'home': str(home)}))
"""


@pytest.fixture(autouse=True)
def operator_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "operator"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def _config(command: str) -> dict:
    config = json.loads(json.dumps(sessions.CONFIG))
    config["backends"]["alpha"]["command"] = command
    return config


def _transcript(home: Path, command: str, session: str) -> Path:
    relative = (
        Path("sessions/2026/12/09") / f"rollout-{session}.jsonl"
        if command == "codex"
        else Path("projects/-synthetic-project") / f"{session}.jsonl"
    )
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"session_id": session, "message": "review context"}))
    return path


def _dispatch(home: Path, root: Path, command: str, turns: list, node: str) -> dict:
    """Use dispatch's launch argv and environment to exercise conversation lookup."""
    variable = "CODEX_HOME" if command == "codex" else "CLAUDE_CONFIG_DIR"

    def launch(plan, **_kwargs):
        completed = subprocess.run(
            [sys.executable, "-c", FIRST_TURN, variable, json.dumps(plan.argv)],
            cwd=plan.cwd,
            env={**os.environ, **plan.environment},
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        assert completed.returncode == 0, completed.stderr
        turns.append(json.loads(completed.stdout))
        return 999991

    return crew.dispatch(
        node=replace(sessions._node(node, home, role="review"), manifest_path=""),
        project="proj",
        repo=root,
        config=_config(command),
        session=f"coordinator-{len(turns)}",
        member="worker-a",
        launcher=launch,
    )


def _complete(record: dict, command: str) -> None:
    pointer = crew.read_pointer(record["run_id"])
    pointer.update(
        phase="complete",
        session_id=sessions.REVIEW_SESSION,
        session_harness=_backends.dialect_for(
            _config(command)["backends"]["alpha"]
        ).name,
    )
    crew._write_json(crew.pointer_path(record["run_id"]), pointer)


@pytest.mark.parametrize("command", ["claude", "clive", "codex"])
@pytest.mark.parametrize("authority", ["live", "ledger", "archive"])
def test_a_re_review_launches_with_the_prior_session_and_reaches_its_first_turn(
    home: Path, repo: Path, command: str, authority: str
) -> None:
    turns = []
    first = _dispatch(home, repo, command, turns, "plan-review-of-plan-a")
    source_home = Path(turns[-1]["home"])
    transcript = _transcript(source_home, command, sessions.REVIEW_SESSION)
    unrelated = _transcript(source_home, command, sessions.BETA_SESSION)
    before = transcript.read_bytes()
    _complete(first, command)
    if authority != "live":
        ledger.append_run(
            "proj",
            {
                "run_id": first["run_id"],
                "node": "plan-review-of-plan-a",
                "plan": sessions.PLAN,
                "role": "review",
                "session_id": sessions.REVIEW_SESSION,
                "session_harness": _backends.dialect_for(
                    _config(command)["backends"]["alpha"]
                ).name,
                "manifest_path": first["manifest_path"],
                "completed_at": first["created_at"],
            },
            root=repo,
            allow_create=True,
        )
        crew.pointer_path(first["run_id"]).unlink()
        if authority == "archive":
            directory = Path(first["manifest_path"]).parent
            archived = home / "crew/archive/runs" / first["run_id"]
            archived.parent.mkdir(parents=True, exist_ok=True)
            directory.rename(archived)
            transcript = archived / transcript.relative_to(directory)
            unrelated = archived / unrelated.relative_to(directory)
            source_home = archived / source_home.relative_to(directory)

    again = _dispatch(home, repo, command, turns, "plan-review-of-plan-a")

    assert turns[-1]["first_turn"] is True
    assert turns[-1]["resumed_session"] == sessions.REVIEW_SESSION
    assert sessions.REVIEW_SESSION in again["argv"]
    assert again["session_resumed"] is True
    destination_home = Path(turns[-1]["home"])
    assert destination_home != source_home
    copied = destination_home / transcript.relative_to(source_home)
    assert copied.read_bytes() == before
    assert not (destination_home / unrelated.relative_to(source_home)).exists()
    copied.write_text("continued in the new run")
    assert transcript.read_bytes() == before
    _complete(again, command)
    sessions.liveness._write_exit_record(again["run_id"])
    resumed = crew.resume_plan(again["run_id"], "continue", config=_config(command))
    assert sessions.REVIEW_SESSION in resumed.argv
    assert resumed.resumed_session == sessions.REVIEW_SESSION
    variable = "CODEX_HOME" if command == "codex" else "CLAUDE_CONFIG_DIR"
    assert Path(resumed.environment[variable]) == destination_home

    other = _dispatch(home, repo, command, turns, "plan-review-of-plan-b")
    assert turns[-1]["first_turn"] is True
    assert turns[-1]["resumed_session"] is None
    assert other["session_resumed"] is False


@pytest.mark.parametrize("command", ["claude", "clive", "codex"])
def test_a_missing_prior_conversation_starts_fresh_and_records_why(
    home: Path, repo: Path, command: str, operator_home: Path
) -> None:
    turns = []
    first = _dispatch(home, repo, command, turns, "plan-review-of-plan-a")
    source_home = Path(turns[-1]["home"])
    debug = source_home / f"debug-{sessions.REVIEW_SESSION}.txt"
    debug.write_text("A diagnostic naming a session is not its conversation.")
    _complete(first, command)
    operator_store = operator_home / (".codex" if command == "codex" else ".claude")
    stale = _transcript(operator_store, command, sessions.REVIEW_SESSION)
    stale.write_text("stale operator conversation")

    again = _dispatch(home, repo, command, turns, "plan-review-of-plan-a")

    assert turns[-1]["first_turn"] is True
    assert turns[-1]["resumed_session"] is None
    assert sessions.REVIEW_SESSION not in again["argv"]
    assert again["session_id"] is None
    assert again["session_resumed"] is False
    assert again["session_withheld"]["session_id"] == sessions.REVIEW_SESSION
    assert "conversation" in again["session_withheld"]["reason"]
    assert again["session_id_absent"]["reason"] == again["session_withheld"]["reason"]
    destination_home = Path(turns[-1]["home"])
    assert not list(destination_home.rglob("*.jsonl"))
    assert stale.read_text() == "stale operator conversation"
    assert (
        crew.read_pointer(again["run_id"])["session_withheld"]
        == again["session_withheld"]
    )
