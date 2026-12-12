"""A pane's listing command reaches the same session and duties it counts."""

import json
import os
import shlex
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from reckon.cli import main
from reckon.crew import (
    harness_sessions,
    obligations,
    station_obligations,
    station_store,
    ticker,
)
from reckon.crew import obligation_snapshot as snapshot
from tests.helpers.git import git

PROJECT = "row-listing-fixture"
SESSION = "614266b0-1111-2222-3333-444444444444"
NEIGHBOUR = "614266b0-5555-6666-7777-888888888888"
PREFIX = "614266b0-1"


@pytest.fixture
def fleet(tmp_path, monkeypatch, isolated_reckon_home):
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    repository = tmp_path / "repo"
    (repository / "docs").mkdir(parents=True)
    git(repository, "init", "-q", "-b", "main")
    git(repository, "config", "user.name", "Fixture")
    git(repository, "config", "user.email", "fixture@example.invalid")
    git(repository, "commit", "--allow-empty", "-qm", "test: seed repository")
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")})
    )
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(isolated_reckon_home / "mounts.json"))
    now = datetime.now(UTC)
    items = [
        {
            "kind": "worktree-held",
            "run_id": f"held-tree-{index}",
            "age_seconds": 1_424_584,
            "next_command": f"reckon crew gc --run held-tree-{index} --apply",
        }
        for index in range(2)
    ]
    payload = {
        "project": PROJECT,
        "session": SESSION,
        "obligations": items,
        "acknowledged": [],
        "summary": {"count": len(items)},
    }
    store = station_store.StationStore(runtime)
    store.write_obligation(
        SESSION,
        {
            "document": snapshot.document_for(
                payload, computed_at=now, stream_offset=0, producer={}
            )
        },
        changed_at=now,
    )
    store.heartbeat(now=now)
    monkeypatch.setattr(
        obligations, "_nudge_session_classification", lambda *a, **k: "active"
    )
    row = obligations._advance_nudge_state({}, payload, now=now)["nudge"]
    assert row["counts"] == {"worktree-held": 2}
    yield SimpleNamespace(
        store=store,
        row=row,
        items=items,
        payload=payload,
        now=now,
        home=isolated_reckon_home,
        runtime=runtime,
    )
    store.close()


def view(session):
    result = CliRunner().invoke(
        main,
        ["crew", "view", "obligations", "--project", PROJECT, "--session", session],
    )
    return result, json.loads(result.output)


def listed_runs(payload):
    return {item["run_id"] for item in payload["obligations"]}


def test_the_clipped_row_command_lists_both_held_worktrees(fleet):
    # This width leaves eight session characters before the ellipsis when the
    # complete row is clipped without reserving room for the listing command.
    width = (
        len(
            f"owed 2 worktree-held; oldest 1424584s; reckon crew ack; "
            f"reckon crew view obligations --project {PROJECT} --session "
        )
        + 9
    )
    line = ticker.Ticker(width=width, color=False).render(fleet.row)
    print(f"pane_width={width}; rendered={line}")
    command = line[line.index("reckon crew view obligations") :].split(";", 1)[0]
    # A terminal ellipsis marks omitted text; the copied argument is the
    # session's visible leading part, just as a reader types it from the pane.
    command = command.removesuffix("…")
    result = CliRunner().invoke(main, shlex.split(command)[1:])
    assert result.exit_code == 0, result.output
    answer = json.loads(result.output)
    assert answer["summary"]["count"] == 2, answer
    assert listed_runs(answer) == {item["run_id"] for item in fleet.items}


def test_a_unique_prefix_and_the_full_session_list_the_same_items(fleet):
    short_result, short = view(PREFIX)
    full_result, full = view(SESSION)
    assert short_result.exit_code == full_result.exit_code == 0
    assert short["session"] == full["session"] == SESSION
    assert listed_runs(short) == listed_runs(full) == {"held-tree-0", "held-tree-1"}


def test_an_unknown_session_refuses_without_an_obligations_list(fleet):
    result, answer = view("absent-session")
    assert result.exit_code != 0, answer
    assert answer["ok"] is False
    assert "absent-session" in answer["detail"]
    assert "obligations" not in answer


def test_an_ambiguous_prefix_names_both_matches_without_listing(fleet):
    fleet.store.write_obligation(
        NEIGHBOUR,
        {"document": {**fleet.payload, "session": NEIGHBOUR}},
        changed_at=fleet.now,
    )
    result, answer = view("614266b0")
    assert result.exit_code != 0, answer
    assert answer["ok"] is False
    assert SESSION in answer["detail"] and NEIGHBOUR in answer["detail"]
    assert "obligations" not in answer
    result, answer = view(SESSION)
    assert result.exit_code == 0 and answer["summary"]["count"] == 2


def test_a_prefix_reads_the_exported_store_off_node(fleet, monkeypatch, tmp_path):
    station_obligations.export_snapshot(
        fleet.store,
        project=PROJECT,
        home=fleet.home / "crew",
        now=fleet.now,
        force=True,
    )
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "another-node"))
    result, answer = view(PREFIX)
    assert result.exit_code == 0, answer
    assert answer["session"] == SESSION
    assert listed_runs(answer) == {"held-tree-0", "held-tree-1"}


def test_every_width_showing_a_session_keeps_the_complete_command(fleet):
    command = fleet.row["list_command"]
    for width in range(120, len(command) + 160):
        line = ticker.Ticker(width=width, color=False).render(fleet.row)
        assert len(line) <= width
        if "--session " in line:
            assert command in line, (width, line)


def test_a_known_session_owing_nothing_can_still_return_an_empty_list(fleet):
    session = "empty-session-without-a-station-row"
    directory = harness_sessions.sessions_dir()
    directory.mkdir(parents=True)
    (directory / "coordinator.json").write_text(
        json.dumps({"sessionId": session, "pid": os.getpid()})
    )
    result, answer = view("empty-session")
    assert result.exit_code == 0, answer
    assert answer["session"] == session
    assert answer["summary"]["count"] == 0
    assert answer["obligations"] == []
