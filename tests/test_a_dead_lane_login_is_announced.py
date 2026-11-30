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
from reckon.crew import lane_login_watch, queue_admission, runs
from reckon.crew.recovery_classification import classify_pointer
from tests.test_a_queued_run_is_admitted import (  # noqa: F401 - fixture
    _config_for,
    _launcher,
    _queue,
    admit_repo,
)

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


# --- the routing half: a lane recorded login-dead takes no new work ---

#: The lane the admission fixtures queue work on.
LANE = "clive"


@pytest.fixture()
def dead_lane(admit_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A queued-work fleet whose lane login is recorded dead.

    The lane's credential is a real file under a temporary operator home, so
    the record carries a fingerprint whose change is what clears it: replacing
    the file is the stand-in for the operator signing in again.
    """
    operator = tmp_path / "operator-home"
    (operator / ".codex").mkdir(parents=True)
    credential = operator / ".codex" / "auth.json"
    credential.write_text('{"token": "before"}\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(operator))
    lane_login_watch.mark_login_dead(
        LANE,
        refusal=CODEX_REFUSAL,
        run_id="r-killed",
        dialect=DIALECT,
    )
    assert lane_login_watch.login_is_dead(LANE) is True
    return credential


def _held_detail(result: dict, run_id: str) -> str:
    """The hold reason a pass recorded for one request."""
    return str((result.get("hold_detail") or {}).get(run_id) or "")


def test_a_dispatch_to_a_dead_lane_is_held_with_the_dead_login_named(
    admit_repo: Path, dead_lane: Path
) -> None:
    """A queued request on a lane whose login died is held, not launched.

    The lane cannot authenticate, so admitting the request would stage a launch
    that exits before its first turn. The pass leaves it queued and names the
    dead login in the hold, so a coordinator reading it knows which credential
    to renew.
    """
    _, resolve = _config_for()
    runs.queue_dispatch(_queue(admit_repo, node_id="routed", run_id="r-routed"))
    recorded: list = []

    result = queue_admission.admit_once(
        config_for=resolve, launcher=_launcher(recorded)
    )

    assert result["launched"] == []
    assert recorded == []
    assert "r-routed" in result["held"]
    detail = _held_detail(result, "r-routed")
    assert "dead login" in detail
    assert "refresh token" in detail.casefold()
    pointer = runs.read_pointer("r-routed")
    assert pointer["phase"] == "queued"
    assert "dead login" in str(pointer.get("reason") or "")


def test_replacing_the_credential_releases_the_held_request(
    admit_repo: Path, dead_lane: Path
) -> None:
    """Renewing the lane's login lets the held request launch on the next pass.

    The hold is re-asked on every pass, so nothing has to clear it by hand: the
    record reads its credential changed, the pass records no hold, and the
    request goes to the launcher.
    """
    _, resolve = _config_for()
    runs.queue_dispatch(_queue(admit_repo, node_id="released", run_id="r-released"))
    held = queue_admission.admit_once(config_for=resolve, launcher=_launcher([]))
    assert "r-released" in held["held"]

    dead_lane.write_text('{"token": "after the operator signed in again"}\n')

    recorded: list = []
    result = queue_admission.admit_once(
        config_for=resolve, launcher=_launcher(recorded)
    )

    assert lane_login_watch.login_is_dead(LANE) is False
    assert result["launched"] == ["r-released"]
    assert recorded
    assert runs.read_pointer("r-released")["phase"] != "queued"


def test_the_killed_run_is_requeued_after_the_credential_is_replaced(
    admit_repo: Path, dead_lane: Path
) -> None:
    """The run the dead login killed is re-queued and released with the lane.

    A launch the reaper marked ``launch-failed`` is written back as a queued
    request by the next pass. While the lane is dead that request is held with
    the dead login named; once the credential is replaced the hold names it no
    more, so the request is free to launch without a coordinator acting.
    """
    _, resolve = _config_for()
    request = _queue(admit_repo, node_id="killed", run_id="r-killed")
    pointer = dict(request)
    pointer["phase"] = "launch-failed"
    pointer["admit_request"] = request
    pointer["launch_failures"] = [{"kind": "launch-failed"}]
    runs._write_json(runs.pointer_path("r-killed"), pointer)

    first = queue_admission.admit_once(config_for=resolve, launcher=_launcher([]))
    assert "r-killed" in first["requeued"]
    assert "r-killed" in first["held"]
    assert "dead login" in _held_detail(first, "r-killed")
    assert runs.read_pointer("r-killed")["phase"] == "queued"

    dead_lane.write_text('{"token": "renewed"}\n')

    second = queue_admission.admit_once(config_for=_config_for()[1], launcher=_launcher([]))
    assert "dead login" not in _held_detail(second, "r-killed")
    assert "dead login" not in str(
        runs.read_pointer("r-killed").get("reason") or ""
    )


def test_the_picker_routes_away_from_a_dead_login_lane(
    homes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lane recorded login-dead is excluded from the picker's candidates.

    The picker offers only lanes it can launch onto; a dead lane would exit
    before its first turn. Its candidate carries the dead login as a reason and
    is therefore not offered, while a live lane beside it stays offered, so the
    pick routes the work away from the dead login rather than to it.
    """
    from reckon.crew import routing
    from reckon.crew.node import TaskNode
    from reckon.crew.picker import snapshot
    from reckon.crew.picker.types import PickRequest

    lane_login_watch.mark_login_dead(
        "clive", refusal=CODEX_REFUSAL, run_id="r-x", dialect=DIALECT
    )
    config = {
        "local_backend": "nobody",
        "roles": {"implement": {}},
        "backends": {"clive": {"model": "m-a"}, "live": {"model": "m-b"}},
    }
    monkeypatch.setattr(snapshot, "estimated_context_tokens", lambda *a, **k: 0)
    monkeypatch.setattr(snapshot, "_fit", lambda *a, **k: [])
    monkeypatch.setattr(
        snapshot,
        "_serving_observation",
        lambda backend: {"status": "served", "detail": ""},
    )
    monkeypatch.setattr(
        routing, "_estimated_hours", lambda *a, **k: (None, "unavailable")
    )
    request = PickRequest(
        project="p",
        node=TaskNode(
            id="pick-node",
            goal="pick a lane",
            plan="one",
            role="implement",
            spec_level="exact",
            done_when="a lane is picked",
            write_paths=[],
        ),
        session="s",
    )

    candidates = snapshot.candidates(
        request,
        config,
        tmp_path,
        records=[],
        budget_snapshot={"backends": [], "groups": []},
        verdict_inputs={},
        cached_only=True,
    )
    by_name = {candidate.backend: candidate for candidate in candidates}

    dead = by_name["clive"]
    assert dead.reasons
    assert any(reason.startswith("lane-login-dead") for reason in dead.reasons)
    assert "dead login" in " ".join(dead.reasons)
    assert by_name["live"].reasons == []
