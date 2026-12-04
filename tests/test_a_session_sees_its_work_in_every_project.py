"""A session's hooks read every mounted project whose follower names it."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import obligation_snapshot, runs
from reckon.hooks import coordinator_obligations as hook
from reckon.hooks.coordinator_obligations import format_checklist

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "reckon" / "hooks" / "coordinator_obligations.py"
SESSION = "shared-session"
FIRST = "first-project"
SECOND = "second-project"
RUN = "run-needs-attention"


@pytest.fixture()
def projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home = tmp_path / "config"
    home.mkdir()
    roots = {project: tmp_path / project for project in (FIRST, SECOND)}
    for root in roots.values():
        (root / "docs").mkdir(parents=True)
    mounts = home / "mounts.json"
    mounts.write_text(
        json.dumps({key: str(root / "docs") for key, root in roots.items()})
    )
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("CLAUDE_PID", "2147483647")
    return roots


def _publish(project: str, run_id: str = "", *, session: str = SESSION) -> None:
    rows = (
        [
            {
                "kind": "run-held",
                "run_id": run_id,
                "node": "attention-required",
                "age_seconds": 10,
                "next_command": f"reckon crew reconcile --project {project}",
            }
        ]
        if run_id
        else []
    )
    payload = {
        "project": project,
        "session": session,
        "obligations": rows,
        "acknowledged": [],
        "summary": {"count": len(rows), "oldest_age_seconds": 10 if rows else 0},
    }
    now = datetime.now(tz=UTC)
    document = obligation_snapshot.document_for(
        payload,
        computed_at=now,
        stream_offset=0,
        producer={
            "pid": os.getpid(),
            "pid_start_time": obligation_snapshot.process_start_time(os.getpid()),
            "started_at": now.isoformat(),
            "code_stamp": obligation_snapshot.source_code_stamp(),
        },
    )
    obligation_snapshot.write_snapshot(project, session, document)
    held = obligation_snapshot.read_snapshot(project, session)
    assert obligation_snapshot.freshness(held, project=project, session=session) == (
        obligation_snapshot.FRESH
    )
    assert [row["run_id"] for row in held["obligations"]] == (
        [run_id] if run_id else []
    )


def _hook(mode: str, root: Path) -> dict:
    environment = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    completed = subprocess.run(
        [sys.executable, str(HOOK), "--hook", mode],
        input=json.dumps({"session_id": SESSION, "cwd": str(root)}),
        cwd=root,
        capture_output=True,
        text=True,
        env=environment,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == "", completed.stderr
    answer = json.loads(completed.stdout) if completed.stdout else {}
    print(f"{mode} from {root.name}: {json.dumps(answer, sort_keys=True)}")
    return answer


def _text(answer: dict, mode: str) -> str:
    if mode == "prompt":
        return answer.get("hookSpecificOutput", {}).get("additionalContext", "")
    return answer.get("reason", "")


@pytest.mark.parametrize("mode", ["prompt", "stop"])
def test_the_second_projects_item_is_reported_and_labelled(
    projects: dict[str, Path], mode: str
) -> None:
    with ExitStack() as stack:
        for project in projects:
            stack.enter_context(runs.follower_claim(project, SESSION))
        _publish(FIRST)
        _publish(SECOND, RUN)
        first_payload = obligation_snapshot.live_payload(
            obligation_snapshot.read_snapshot(FIRST, SESSION)
        )
        assert "0 outstanding" in format_checklist(first_payload)
        answer = _hook(mode, projects[FIRST])

        text = _text(answer, mode)
        assert RUN in text, f"{mode} omitted the known second-project item: {answer!r}"
        line = next(line for line in text.splitlines() if RUN in line)
        assert SECOND in line, line
        assert "1 outstanding" in text
        if mode == "stop":
            assert answer["decision"] == "block"


def test_a_stop_speaks_once_per_combined_change(projects: dict[str, Path]) -> None:
    with ExitStack() as stack:
        for project in projects:
            stack.enter_context(runs.follower_claim(project, SESSION))
        _publish(FIRST)
        _publish(SECOND, RUN)
        assert _hook("stop", projects[FIRST]).get("decision") == "block"
        assert _hook("stop", projects[FIRST]) == {}
        assert _hook("stop", projects[SECOND]) == {}
        _publish(SECOND, "run-different-attention")
        changed = _hook("stop", projects[FIRST])
        assert changed.get("decision") == "block"
        assert "run-different-attention" in changed["reason"]
        _publish(SECOND)
        assert _hook("stop", projects[FIRST]) == {}
        _publish(SECOND, "run-different-attention")
        assert _hook("stop", projects[FIRST]).get("decision") == "block"


def test_the_project_is_part_of_a_dutys_identity(projects: dict[str, Path]) -> None:
    with ExitStack() as stack:
        for project in projects:
            stack.enter_context(runs.follower_claim(project, SESSION))
        _publish(FIRST)
        _publish(SECOND, RUN)
        assert _hook("stop", projects[FIRST]).get("decision") == "block"
        _publish(FIRST, RUN)
        _publish(SECOND)
        moved = _hook("stop", projects[FIRST])
        assert moved.get("decision") == "block"
        assert FIRST in next(
            line for line in moved["reason"].splitlines() if RUN in line
        )


@pytest.mark.parametrize("mode", ["prompt", "stop"])
def test_one_followed_project_keeps_its_answer(
    projects: dict[str, Path], mode: str
) -> None:
    with runs.follower_claim(FIRST, SESSION):
        _publish(FIRST, RUN)
        _publish(SECOND, "run-unfollowed-project")
        answer = _hook(mode, projects[FIRST])
        assert RUN in _text(answer, mode)
        assert "run-unfollowed-project" not in _text(answer, mode)
        expected = obligation_snapshot.live_payload(
            obligation_snapshot.read_snapshot(FIRST, SESSION)
        )
        age = r"\b\d+(?:d\d+h|h\d+m|m\d+s|s)\b"
        assert re.sub(age, "<age>", _text(answer, mode)) == re.sub(
            age, "<age>", format_checklist(expected)
        )


def test_another_sessions_registration_does_not_add_its_project(
    projects: dict[str, Path],
) -> None:
    with (
        runs.follower_claim(FIRST, SESSION),
        runs.follower_claim(SECOND, "other-session"),
    ):
        _publish(FIRST)
        _publish(SECOND, "run-other-session", session="other-session")
        assert _hook("prompt", projects[FIRST]) == {}
        assert _hook("stop", projects[FIRST]) == {}


@pytest.mark.parametrize("mode", ["prompt", "stop"])
def test_a_session_can_follow_only_the_project_outside_its_directory(
    projects: dict[str, Path], mode: str
) -> None:
    with runs.follower_claim(SECOND, SESSION):
        _publish(SECOND, RUN)
        answer = _hook(mode, projects[FIRST])
        assert RUN in _text(answer, mode)
        assert SECOND in _text(answer, mode)
        if mode == "stop":
            assert answer.get("decision") == "block"


@pytest.mark.parametrize("mode", ["prompt", "stop"])
def test_a_stale_project_does_not_hide_another_projects_known_duty(
    projects: dict[str, Path], mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ExitStack() as stack:
        for project in projects:
            stack.enter_context(runs.follower_claim(project, SESSION))
        _publish(FIRST, RUN)
        _publish(SECOND)
        path = obligation_snapshot.snapshot_path(SECOND, SESSION)
        document = json.loads(path.read_text())
        document["computed_at"] = (
            datetime.now(tz=UTC) - timedelta(hours=1)
        ).isoformat()
        path.write_text(json.dumps(document))
        monkeypatch.setenv("RECKON_STOP_DERIVATION_BUDGET_SECONDS", "0.000001")
        answer = _hook(mode, projects[FIRST])
        text = _text(answer, mode)
        assert RUN in text
        assert SECOND in text and "not current" in text
        if mode == "stop":
            assert answer.get("decision") == "block"


def test_a_retained_combined_answer_speaks_on_state_changes_not_age(
    projects: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    with ExitStack() as stack:
        for project in projects:
            stack.enter_context(runs.follower_claim(project, SESSION))
        _publish(FIRST)
        _publish(SECOND, RUN)
        path = obligation_snapshot.snapshot_path(SECOND, SESSION)
        document = json.loads(path.read_text())
        moment = datetime.now(tz=UTC)
        document["stale"] = {
            "key": "retained-fixture",
            "stored_at": moment.timestamp() - 180,
            "reason": "refresh pending",
        }
        path.write_text(json.dumps(document))
        monkeypatch.setattr(obligation_snapshot, "_utc_now", lambda: moment)
        event = {"session_id": SESSION, "cwd": str(projects[FIRST])}
        hook._prompt(event)
        first = json.loads(capsys.readouterr().out)
        text = _text(first, "prompt")
        assert RUN in text and "retained answer, stale 3m0s old" in text
        monkeypatch.setattr(
            obligation_snapshot, "_utc_now", lambda: moment + timedelta(seconds=1)
        )
        hook._prompt(event)
        assert capsys.readouterr().out == ""
        del document["stale"]
        path.write_text(json.dumps(document))
        hook._prompt(event)
        returned = json.loads(capsys.readouterr().out)
        assert RUN in _text(returned, "prompt")
        assert "retained answer" not in _text(returned, "prompt")


@pytest.mark.parametrize("reading", ["stale", "retained"])
def test_an_empty_combined_answer_keeps_each_projects_freshness_warning(
    projects: dict[str, Path], reading: str
) -> None:
    with ExitStack() as stack:
        for project in projects:
            stack.enter_context(runs.follower_claim(project, SESSION))
        _publish(FIRST)
        _publish(SECOND)
        assert _hook("prompt", projects[FIRST]) == {}
        path = obligation_snapshot.snapshot_path(SECOND, SESSION)
        document = json.loads(path.read_text())
        moment = datetime.now(tz=UTC)
        if reading == "stale":
            document["computed_at"] = (moment - timedelta(hours=1)).isoformat()
            expected = "not current"
        else:
            document["stale"] = {
                "key": "retained-empty-fixture",
                "stored_at": moment.timestamp() - 180,
                "reason": "refresh pending",
            }
            expected = "retained answer, stale"
        path.write_text(json.dumps(document))
        if reading == "stale":
            assert (
                obligation_snapshot.freshness(
                    obligation_snapshot.read_snapshot(SECOND, SESSION),
                    project=SECOND,
                    session=SESSION,
                )
                == obligation_snapshot.STALE_SNAPSHOT
            )
        else:
            assert (
                obligation_snapshot.live_payload(
                    obligation_snapshot.read_snapshot(SECOND, SESSION)
                )["stale"]["reason"]
                == "refresh pending"
            )

        answer = _hook("prompt", projects[FIRST])
        text = _text(answer, "prompt")
        assert expected in text, (
            f"the empty combined answer lost its warning: {answer!r}"
        )
        assert SECOND in text and "0 outstanding" in text
        if reading == "stale":
            assert f"watch --ensure --project {SECOND}" in text
        assert _hook("prompt", projects[FIRST]) == {}
        _publish(SECOND)
        assert _hook("prompt", projects[FIRST]) == {}
        path.write_text(json.dumps(document))
        assert expected in _text(_hook("prompt", projects[FIRST]), "prompt")
