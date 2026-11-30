"""A launch whose harness rejects the lane's login is classified and recorded.

The fault: a lane's stored login stopped working, so every launch exited before
its first turn with a codex refresh-token refusal or an HTTP 401. The run was
recorded as failed with no reason, the lane kept taking work, and no session was
told. The launcher's failure record named only the exit status, so nothing could
tell a login refusal from a backend that could not be exec'd — two faults whose
remedies have nothing in common.

Each case drives the real spawn-and-reap path with a stand-in harness that
prints the refusal and exits non-zero, so the classification, the durable lane
record and its clearing are exercised end to end rather than asserted about a
hand-built pointer.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import pytest

from reckon import _backends
from reckon.crew import dispatch_launch as dispatch_module
from reckon.crew import lane_login_watch, runs
from reckon.crew.recovery_classification import classify_pointer

CODEX_REFUSAL = (
    "Failed to refresh token: request failed: your refresh token was already "
    "used. Please log out and sign in again"
)
HTTP_401_REFUSAL = "Error: unexpected status 401 Unauthorized: authentication failed"

BACKEND = "codex"
DIALECT = "codex"


@pytest.fixture()
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A temporary crew home and a temporary operator home holding a login."""
    crew = tmp_path / "crew-home"
    crew.mkdir()
    operator = tmp_path / "operator-home"
    (operator / ".codex").mkdir(parents=True)
    credential = operator / ".codex" / "auth.json"
    credential.write_text('{"token": "before"}\n', encoding="utf-8")
    monkeypatch.setenv("RECKON_HOME", str(crew))
    monkeypatch.setenv("HOME", str(operator))
    return crew, operator


def _pointer(run_id: str, directory: Path) -> dict:
    return {
        "run_id": run_id,
        "project": "sample",
        "phase": "working",
        "backend": BACKEND,
        "dialect": DIALECT,
        "launch": "cli",
        "pid": None,
        "worktree": str(directory),
        "manifest_path": str(directory / "manifest.md"),
        "log_path": str(directory / "stream.jsonl"),
        "stderr_path": str(directory / "stderr.log"),
        "node": {"id": "node-login", "plan": "fixture"},
    }


def _stub_harness(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _launch_and_reap(tmp_path: Path, body: str) -> tuple[str, Path, dict]:
    """Spawn one stand-in harness the way dispatch does, and reap it to a stop."""
    run_id = f"r-lane-login-{uuid.uuid4().hex[:8]}"
    directory = runs.run_dir(run_id)
    directory.mkdir(parents=True)
    runs._write_json(runs.pointer_path(run_id), _pointer(run_id, directory))

    harness = _stub_harness(tmp_path / f"{run_id}-harness", body)
    plan = dispatch_module.resolve_launch_executable(
        _backends.LaunchPlan(
            backend=BACKEND,
            dialect=DIALECT,
            argv=[str(harness)],
            cwd=str(directory),
            stdin_text="",
            environment={},
            final_message_path=None,
            resumed_session=None,
        )
    )
    prompt = directory / "prompt.txt"
    prompt.write_text("do the work\n", encoding="utf-8")
    dispatch_module._spawn(
        plan,
        log_path=directory / "stream.jsonl",
        stderr_path=directory / "stderr.log",
        prompt_path=prompt,
    )
    record = _drain_reaper(run_id, directory)
    return run_id, directory, record


def _drain_reaper(run_id: str, directory: Path, timeout: float = 20.0) -> dict:
    """Reap until the pointer carries the reaper's account of the child.

    A background reaper thread may be the one that consumes the child, so the
    wait is on the pointer the reap writes rather than on the process map the
    reap empties before it writes.
    """
    deadline = time.monotonic() + timeout
    record = runs.read_pointer(run_id)
    while time.monotonic() < deadline:
        dispatch_module._reap_launched_workers()
        record = runs.read_pointer(run_id)
        if record.get("launch_failures") or record.get("wait_status"):
            return record
        time.sleep(0.05)
    return record


def _refusal_body(line: str) -> str:
    # Exit 1 without writing the stream, exactly as a harness does when its
    # login is rejected before the first turn.
    return f"#!/bin/sh\nprintf '%s\\n' \"{line}\" >&2\nexit 1\n"


def _assert_classified(record: dict, refusal: str) -> dict:
    failures = list(record.get("launch_failures") or ())
    assert len(failures) == 1
    failure = failures[0]
    assert failure["kind"] == lane_login_watch.LANE_LOGIN_FAILURE_KIND
    assert failure["lane_login_refusal"]
    assert (
        refusal.split(":", maxsplit=1)[0].casefold()
        in failure["lane_login_refusal"].casefold()
    )
    assert record["phase"] == dispatch_module.LAUNCH_FAILED_PHASE
    return failure


def test_a_codex_refresh_refusal_marks_the_lane_login_dead(homes) -> None:
    _crew, operator = homes
    run_id, _directory, record = _launch_and_reap(
        operator.parent / "harness", _refusal_body(CODEX_REFUSAL)
    )

    failure = _assert_classified(record, CODEX_REFUSAL)
    assert "refresh token was already used" in failure["lane_login_refusal"]

    # The durable record names the lane, the refusal and the run it killed.
    state = lane_login_watch.login_state(BACKEND)
    assert state is not None
    assert state["refusal"] == failure["lane_login_refusal"]
    assert state["run_id"] == run_id
    assert lane_login_watch.login_is_dead(BACKEND) is True


def test_an_http_401_refusal_marks_the_lane_login_dead(homes) -> None:
    _crew, operator = homes
    _run_id, _directory, record = _launch_and_reap(
        operator.parent / "harness", _refusal_body(HTTP_401_REFUSAL)
    )

    _assert_classified(record, HTTP_401_REFUSAL)
    assert "401" in failure_refusal(record)
    assert lane_login_watch.login_is_dead(BACKEND) is True


def failure_refusal(record: dict) -> str:
    return str(
        (record.get("launch_failures") or [{}])[0].get("lane_login_refusal") or ""
    )


def test_the_failed_launch_is_no_node_failure_and_no_picker_outcome(homes) -> None:
    """The refusal is the lane's, so the node is not charged for it."""
    _crew, operator = homes
    _run_id, _directory, record = _launch_and_reap(
        operator.parent / "harness", _refusal_body(CODEX_REFUSAL)
    )

    classification = classify_pointer(record)
    assert classification["classification"] == "launch-failed"
    assert classification["classification"] != "failed"

    # The run was never promoted, so no ledger row was written for the picker
    # to read an outcome from; the pointer carries neither a gate verdict nor a
    # node outcome.
    assert record.get("gate") is None
    assert record.get("outcome") is None
    assert record["phase"] == dispatch_module.LAUNCH_FAILED_PHASE


def test_replacing_the_credential_releases_the_lane(homes) -> None:
    _crew, operator = homes
    _launch_and_reap(operator.parent / "harness", _refusal_body(CODEX_REFUSAL))
    assert lane_login_watch.login_is_dead(BACKEND) is True

    credential = operator / ".codex" / "auth.json"
    credential.write_text('{"token": "after the operator signed in again"}\n')

    assert lane_login_watch.login_is_dead(BACKEND) is False


def test_a_launch_that_writes_its_first_turn_releases_the_lane(homes) -> None:
    _crew, operator = homes
    lane_login_watch.mark_login_dead(
        BACKEND, refusal=CODEX_REFUSAL, run_id="r-before", dialect=DIALECT
    )
    assert lane_login_watch.login_is_dead(BACKEND) is True

    body = "#!/bin/sh\nprintf '%s\\n' '{\"type\": \"assistant\"}'\nexit 0\n"
    _launch_and_reap(operator.parent / "harness", body)

    assert lane_login_watch.login_is_dead(BACKEND) is False
