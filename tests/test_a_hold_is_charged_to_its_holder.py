"""A hold is charged to the coordinator session that placed it.

A coordinator may hold another session's delivered run: the hold names who took
it and when, and the landing decision belongs to that holder. The obligations
view charged the row to the session that dispatched the run instead, so the
holder was shown nothing to act on while the dispatcher — which may not release
another coordinator's hold — was told to release it.

Every case runs on a synthesised repository and a temporary configuration home,
so no reader reaches a real checkout or the switchboard's crew home.
"""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import cli
from reckon.crew import resume, runs
from reckon.crew import review as review_module
from tests.helpers.git import git as _git

obligations_module = importlib.import_module("reckon.crew.obligations")

PROJECT = "hold-charge-fixture"
DISPATCHER = "session-alpha"
HOLDER = "session-beta"
RUN = "r-held-delivery"
OBSERVED_AT = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


def _commit(repository: Path, name: str, body: str) -> str:
    (repository / name).parent.mkdir(parents=True, exist_ok=True)
    (repository / name).write_text(body, encoding="utf-8")
    _git(repository, "add", name)
    _git(repository, "commit", "-q", "-m", f"test: {body.strip()}")
    return _git(repository, "rev-parse", "HEAD")


@pytest.fixture()
def held_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """One delivered run dispatched by ``DISPATCHER``, carrying a clean review."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(config_home / "mounts.json"))
    monkeypatch.delenv("RECKON_SESSION_ID", raising=False)
    monkeypatch.delenv("RECKON_CREW_SESSION", raising=False)
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(root, *arguments)
    base = _commit(root, "seed.txt", "seed\n")
    head = _commit(root, "work.txt", "work\n")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    manifest = tmp_path / "manifests" / f"{RUN}.md"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        f"node: delivered\nstatus: complete\ncommits: [{head}]\n",
        encoding="utf-8",
    )
    runs._write_json(
        runs.pointer_path(RUN),
        {
            "run_id": RUN,
            "project": PROJECT,
            "session": DISPATCHER,
            "repo": str(root),
            "worktree": str(root),
            "base_sha": base,
            "process_alive": False,
            "launch": "in-harness",
            "role": "implement",
            "phase": "complete",
            "manifest_path": str(manifest),
            "node": {
                "id": "delivered",
                "plan": "fixture-plan",
                "section": "fixture-section",
                "write_paths": ["work.txt"],
            },
        },
    )
    emitted = "\n".join(
        f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
    )
    record = review_module.parse_review(emitted)
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": RUN,
            "review_run_id": f"review-of-{RUN}",
            "reviewed_base_plan": "fixture-plan",
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(record)
    monkeypatch.setattr(obligations_module, "_utc_now", lambda: OBSERVED_AT)
    return {"repo": root, "base": base, "head": head}


def _hold_directly(session: str | None, *, by: str = "beta") -> None:
    """Record a delivery hold on the run as the store carries it."""

    def mutation(pointer: dict) -> dict:
        hold = {"reason": "the holder is judging this delivery", "by": by}
        if session is not None:
            hold["session"] = session
        pointer[resume.HOLD_FIELD] = hold
        return pointer

    runs._mutate_pointer(RUN, mutation)


def _run_ids(result: dict) -> list[str]:
    return [str(item["run_id"]) for item in result["obligations"]]


def _kinds(result: dict) -> list[str]:
    return [str(item["kind"]) for item in result["obligations"]]


# ── the five cases ─────────────────────────────────────────────────────────


def test_a_hold_another_session_placed_is_charged_to_it(held_run) -> None:
    """The reported case: B holds A's run, so B owes the row and A does not."""
    _hold_directly(HOLDER)

    holder_view = obligations_module.obligations(PROJECT, HOLDER)
    dispatcher_view = obligations_module.obligations(PROJECT, DISPATCHER)

    assert _run_ids(dispatcher_view) == [], (
        "the hold was charged to the session that dispatched the run: "
        f"{_kinds(dispatcher_view)}"
    )
    assert _run_ids(holder_view) == [RUN], _kinds(holder_view)
    assert "run-held" in _kinds(holder_view), _kinds(holder_view)


def test_the_holders_acknowledgement_defers_the_row_until_its_instant(
    held_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B's own ``crew ack`` clears B's outstanding row, and only until its instant."""
    _hold_directly(HOLDER)
    until = OBSERVED_AT + timedelta(hours=1)
    result = CliRunner().invoke(
        cli.main,
        [
            "crew",
            "ack",
            "--run",
            RUN,
            "--reason",
            "the holder is still judging the delivery",
            "--until",
            until.isoformat(),
        ],
    )
    assert result.exit_code == 0, result.output

    deferred = obligations_module.obligations(PROJECT, HOLDER)
    assert _run_ids(deferred) == [], _kinds(deferred)
    assert RUN in [str(item["run_id"]) for item in deferred["acknowledged"]], deferred[
        "acknowledged"
    ]

    monkeypatch.setattr(
        obligations_module, "_utc_now", lambda: until + timedelta(minutes=1)
    )
    returned = obligations_module.obligations(PROJECT, HOLDER)
    assert _run_ids(returned) == [RUN], _kinds(returned)


def test_a_hold_the_dispatching_session_placed_stays_with_it(held_run) -> None:
    """A hold its own dispatcher took is charged as it always was."""
    _hold_directly(DISPATCHER)

    dispatcher_view = obligations_module.obligations(PROJECT, DISPATCHER)
    holder_view = obligations_module.obligations(PROJECT, HOLDER)

    assert _run_ids(dispatcher_view) == [RUN], _kinds(dispatcher_view)
    assert "run-held" in _kinds(dispatcher_view), _kinds(dispatcher_view)
    assert _run_ids(holder_view) == [], _kinds(holder_view)


def test_the_hold_record_names_the_placing_session(held_run) -> None:
    """``crew hold`` writes the placing session beside the label it records."""
    result = CliRunner().invoke(
        cli.main,
        [
            "crew",
            "hold",
            "--run",
            RUN,
            "--reason",
            "the holder is judging this delivery",
            "--by",
            "beta",
            "--session",
            HOLDER,
        ],
    )
    assert result.exit_code == 0, result.output

    pointer = runs.read_pointer(RUN)
    assert resume.delivery_hold(pointer)[resume.HOLD_SESSION_FIELD] == HOLDER, pointer
    recorded = json.loads((runs.run_dir(RUN) / resume.HOLD_RECORD_NAME).read_text())
    assert recorded[resume.HOLD_FIELD][resume.HOLD_SESSION_FIELD] == HOLDER, recorded


def test_a_hold_with_no_session_is_charged_to_the_dispatcher(held_run) -> None:
    """A hold recorded before holds carried a session id keeps its old charge."""
    _hold_directly(None)

    dispatcher_view = obligations_module.obligations(PROJECT, DISPATCHER)
    holder_view = obligations_module.obligations(PROJECT, HOLDER)

    assert _run_ids(dispatcher_view) == [RUN], _kinds(dispatcher_view)
    assert "run-held" in _kinds(dispatcher_view), _kinds(dispatcher_view)
    assert _run_ids(holder_view) == [], _kinds(holder_view)
