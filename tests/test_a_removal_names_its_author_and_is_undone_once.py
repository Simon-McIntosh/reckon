"""Removed sections name their author and return only when released."""

from __future__ import annotations

import importlib
from datetime import datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon.crew import queue_view, removals
from reckon.crew.admission import queueing
from reckon.ledger import normalize_section
from tests import test_work_taken_out_of_the_queue_stays_out as fixtures

commands = importlib.import_module("reckon.crew_run_commands")
AUTHOR = "removing-coordinator"


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from reckon.crew import dispatch_accounting

    monkeypatch.setattr(
        dispatch_accounting, "_coordinator_runtime", lambda: (None, None, None)
    )
    return fixtures.repository.__wrapped__(tmp_path, monkeypatch)


def _view(repository: Path, **options) -> dict:
    return queue_view.queue_view(
        fixtures.PROJECT, checkout_path=str(repository), **options
    )


def test_a_recorded_drop_is_visible_without_a_request(repository: Path) -> None:
    queue = queueing.PlanQueue()
    assert fixtures._pass(queue, repository)["queued"] == 3
    dropped = fixtures.queue_edit.drop(
        fixtures._request_id("s1"), reason="defer this work"
    )
    stored = removals.removal_for(fixtures.PROJECT, fixtures.PLAN, "s1")
    assert stored == dropped["removal"]
    assert stored["kind"] == "drop"
    assert "change_id" not in stored
    document = _view(repository)
    assert document.get("removals"), "stored drop is absent from the queue view"
    assert stored in document["removals"]


@pytest.mark.parametrize("released_section", ["s1", "s2"])
def test_a_drop_and_stop_name_the_author_and_release_independently(
    repository: Path, tmp_path: Path, released_section: str
) -> None:
    queue = queueing.PlanQueue()
    assert fixtures._pass(queue, repository)["queued"] == 3
    declarations = fixtures._declarations(repository)
    runner = CliRunner()
    dropped = runner.invoke(
        commands.crew,
        [
            "queue",
            "drop",
            "--run",
            fixtures._request_id("s1"),
            "--reason",
            "defer until capacity returns",
            "--session",
            AUTHOR,
        ],
    )
    assert dropped.exit_code == 0, dropped.output
    stopped_run = fixtures._request_id("s2")
    child = fixtures._start_stand_in(repository, run_id=stopped_run, tmp_path=tmp_path)
    try:
        fixtures._park_as_working(stopped_run, repository, child)
        stopped = runner.invoke(
            commands.crew,
            [
                "stop",
                "--run",
                stopped_run,
                "--reason",
                "replace the input",
                "--session",
                AUTHOR,
            ],
        )
    finally:
        fixtures._reap(child)
    assert stopped.exit_code == 0, stopped.output
    document = _view(repository)
    records = {row["section"]: row for row in document["removals"]}
    assert set(records) == {"§1", "§2"}
    for section, kind, reason in (
        ("s1", "drop", "defer until capacity returns"),
        ("s2", "stop", "replace the input"),
    ):
        record = records[normalize_section(section)]
        assert "change_id" not in record
        assert record["project"] == fixtures.PROJECT
        assert record["plan"] == fixtures.PLAN
        assert record["kind"] == kind
        assert record["reason"] == reason
        assert record["session"] == AUTHOR
        assert datetime.fromisoformat(record["removed_at"]).tzinfo
    assert _view(repository, session=AUTHOR)["removals"] == document["removals"]
    assert _view(repository, session="other-coordinator")["removals"] == []
    assert fixtures._pass(queue, repository)["queued"] == 0
    assert fixtures._queued_sections() == ["s3"]

    kept_section = "s2" if released_section == "s1" else "s1"
    arguments = [
        "queue",
        "release",
        "--project",
        fixtures.PROJECT,
        "--plan",
        fixtures.PLAN,
        "--section",
        released_section,
        "--reason",
        "capacity is available",
    ]
    released = runner.invoke(commands.crew, arguments)
    assert released.exit_code == 0, released.output
    assert [row["section"] for row in _view(repository)["removals"]] == [
        normalize_section(kept_section)
    ]
    repeated = runner.invoke(commands.crew, arguments)
    assert repeated.exit_code != 0
    assert "no removal" in repeated.output.lower()
    assert fixtures._pass(queue, repository)["queued"] == 1
    assert fixtures._queued_sections() == sorted([released_section, "s3"])
    assert (
        removals.removal_for(fixtures.PROJECT, fixtures.PLAN, kept_section)
        == records[normalize_section(kept_section)]
    )
    assert (
        removals.release_for(fixtures.PROJECT, fixtures.PLAN, released_section) is None
    )
    assert fixtures._declarations(repository) == declarations


def test_the_calling_session_is_used_for_an_api_removal(
    repository: Path, monkeypatch
) -> None:
    from reckon.crew import dispatch_accounting

    monkeypatch.setattr(
        dispatch_accounting, "_coordinator_runtime", lambda: (None, AUTHOR, None)
    )
    queue = queueing.PlanQueue()
    assert fixtures._pass(queue, repository)["queued"] == 3
    dropped = fixtures.queue_edit.drop(fixtures._request_id("s1"))
    assert dropped["removal"]["session"] == AUTHOR


def test_an_unknown_author_is_not_attributed_to_the_requester(repository: Path) -> None:
    queue = queueing.PlanQueue()
    assert fixtures._pass(queue, repository)["queued"] == 3
    dropped = fixtures.queue_edit.drop(fixtures._request_id("s1"))
    assert dropped["removal"]["session"] == ""


def test_a_release_is_seen_without_an_intervening_fill(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(removals, "_now", lambda: "2026-01-01T00:00:00Z")
    queue = queueing.PlanQueue()
    assert fixtures._pass(queue, repository)["queued"] == 3
    for _ in range(2):
        fixtures.queue_edit.drop(fixtures._request_id("s1"), session=AUTHOR)
        released = CliRunner().invoke(
            commands.crew,
            [
                "queue",
                "release",
                "--project",
                fixtures.PROJECT,
                "--plan",
                fixtures.PLAN,
                "--section",
                "s1",
            ],
        )
        assert released.exit_code == 0, released.output
        assert fixtures._pass(queue, repository)["queued"] == 1
        assert fixtures._queued_sections() == ["s1", "s2", "s3"]


def test_releasing_a_removal_requires_its_full_identity(repository: Path) -> None:
    result = CliRunner().invoke(
        commands.crew, ["queue", "release", "--plan", fixtures.PLAN, "--section", "s1"]
    )
    assert result.exit_code != 0
    assert "--project" in result.output


def test_a_repeated_drop_keeps_its_time_across_command_surfaces(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from reckon.crew import runs
    from reckon.mcp_crew_actions import crew_action

    queue = queueing.PlanQueue()
    assert fixtures._pass(queue, repository)["queued"] == 3
    run_id = fixtures._request_id("s1")
    pointer = dict(runs.read_pointer(run_id))
    times = iter(["2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z"])
    monkeypatch.setattr(removals, "_now", lambda: next(times))
    first = CliRunner().invoke(
        commands.crew,
        ["queue", "drop", "--run", run_id, "--session", AUTHOR],
    )
    assert first.exit_code == 0, first.output
    before = json.loads(first.output)["removal"]
    runs._write_json(runs.pointer_path(run_id), pointer)
    second = crew_action("queue-drop", run_id=run_id, session=AUTHOR)
    assert second["ok"], second
    assert second["removal"] == before
    assert second["removal"]["removed_at"] == "2026-01-01T00:00:00Z"
