"""A refused landing cannot be settled by weakening its gate verdict."""

from __future__ import annotations

import importlib
import json
import shlex
from pathlib import Path

import pytest

from reckon.crew import queue_landing, recovery_classification, runs
from tests.test_a_landing_refusal_names_its_remedy import (
    PROJECT,
    RUN,
    SESSION,
    _review,
)
from tests.test_a_landing_refusal_names_its_remedy import (
    delivery as _delivery_fixture,
)
from tests.test_an_admission_run_is_owed_to_its_plan import PLAN, _coordinator

obligations = importlib.import_module("reckon.crew.obligations")
landing_delivery = _delivery_fixture


def _refuse(landing_delivery, monkeypatch):
    pointer = runs.read_pointer(RUN)
    manifest = Path(pointer["manifest_path"])
    after = {
        "revision": landing_delivery["head"],
        "command": "python -m pytest tests/test_marker.py",
        "completed": True,
        "exit_status": 1,
        "failure_count": 1,
        "failure_ids": ["tests/test_marker.py::test_marker"],
        "log_path": str(manifest.parent / "red-suite.log"),
    }
    manifest.write_text(manifest.read_text() + f"after_suite: {json.dumps(after)}\n")
    guard = queue_landing._red_suite_guard({"after_suite": after}, None)
    assert guard.startswith("red-suite:"), guard
    _review(base=str(landing_delivery["base"]), head=str(landing_delivery["head"]))
    monkeypatch.setattr(queue_landing, "_land", lambda run_id: (False, guard))
    queue_landing.land_once()
    pointer = runs.read_pointer(RUN)
    assert pointer["admission_landing"]["status"] == "refused"
    assert pointer["admission_landing"]["guard"] == guard
    return pointer, guard


def test_a_refused_head_offers_repair_instead_of_a_gate_waiver(
    landing_delivery, monkeypatch
):
    pointer, guard = _refuse(landing_delivery, monkeypatch)
    command = recovery_classification._promotion_command(
        RUN, pointer, [str(landing_delivery["head"])]
    )
    print(f"REFUSAL={guard}\nOFFER={command}")
    assert "crew complete" not in command, command
    assert shlex.split(command)[:5] == ["reckon", "crew", "resume", "--run", RUN]
    assert "--advice" in shlex.split(command)


def test_a_cached_refusal_cannot_replay_its_waiving_command(
    landing_delivery, monkeypatch
):
    _pointer, guard = _refuse(landing_delivery, monkeypatch)
    cached = {
        "kind": "landing-refused",
        "run_id": RUN,
        "reason": guard,
        "next_command": (
            f"reckon crew complete --run {RUN} --gate not-run "
            "--outcome 'the suite failed'"
        ),
    }
    rows = obligations.measured_remedy_items([cached])
    assert len(rows) == 1
    command = rows[0]["next_command"]
    print(f"CACHED_OFFER={command}")
    assert "crew complete" not in command, command
    assert f"crew resume --run {RUN}" in command, command


def test_the_live_refusal_offers_the_runs_repair(landing_delivery, monkeypatch):
    _refuse(landing_delivery, monkeypatch)
    rows = obligations.obligations(PROJECT, SESSION)["obligations"]
    refused = [row for row in rows if row["kind"] == "landing-refused"]
    assert len(refused) == 1, rows
    command = refused[0]["next_command"]
    print(f"LIVE_OFFER={command}")
    assert "crew complete" not in command, command
    assert f"crew resume --run {RUN}" in command, command


@pytest.mark.parametrize(
    "guard",
    [
        "the merged-head gate adds tests/test_marker.py::test_marker",
        "merged-head gate failed: tests/test_marker.py::test_marker",
        "the merged-head gate did not pass",
    ],
)
def test_a_merged_head_gate_failure_offers_repair(landing_delivery, monkeypatch, guard):
    pointer, _guard = _refuse(landing_delivery, monkeypatch)
    pointer["admission_landing"].update(guard=guard, remedy="")
    runs._write_json(runs.pointer_path(RUN), pointer)
    offer = recovery_classification._promotion_command(
        RUN, pointer, [str(landing_delivery["head"])]
    )
    print(f"REFUSAL={guard}\nOFFER={offer}")
    assert shlex.split(offer)[:5] == ["reckon", "crew", "resume", "--run", RUN]
    assert "--advice" in shlex.split(offer)
    assert "crew complete" not in offer
    cached = obligations.measured_remedy_items(
        [
            {
                "kind": "landing-refused",
                "run_id": RUN,
                "reason": guard,
                "decision_for": "lead",
                "choices": ["Revise the acceptance requirements", "Retire the run"],
            }
        ]
    )
    assert cached[0]["next_command"] == offer, cached
    assert "decision_for" not in cached[0], cached
    assert "choices" not in cached[0], cached
    rows = obligations.obligations(PROJECT, SESSION)["obligations"]
    refused = [row for row in rows if row["kind"] == "landing-refused"]
    assert len(refused) == 1, rows
    assert refused[0]["next_command"] == offer, refused
    assert "decision_for" not in refused[0], refused
    assert guard in refused[0]["reason"], refused


def test_a_refusal_without_a_known_repair_is_set_aside_without_a_command(
    landing_delivery, monkeypatch
):
    pointer, _guard = _refuse(landing_delivery, monkeypatch)
    pointer["admission_landing"].update(
        guard="acceptance policy requires a new decision", remedy=""
    )
    pointer["plan"] = PLAN
    runs._write_json(runs.pointer_path(RUN), pointer)
    _coordinator(SESSION)
    rows = obligations.obligations(PROJECT, SESSION)["obligations"]
    refused = [row for row in rows if row["kind"] == "landing-refused"]
    assert len(refused) == 1, rows
    assert not refused[0].get("next_command"), refused[0]
    assert "decision_for" not in refused[0], refused[0]
    assert refused[0]["set_aside"] is True, refused[0]
    assert refused[0]["choices"] == [
        "Repair the run",
        "Adopt the run",
        "Retire the run",
    ]
    assert (
        recovery_classification._promotion_command(
            RUN, pointer, [str(landing_delivery["head"])]
        )
        == ""
    )


def test_a_refusal_for_another_head_does_not_replace_the_current_offer(
    landing_delivery, monkeypatch
):
    pointer, _guard = _refuse(landing_delivery, monkeypatch)
    pointer["admission_landing"]["head"] = landing_delivery["base"]
    assert recovery_classification.refused_landing_remedy(pointer) is None
    command = recovery_classification._promotion_command(
        RUN, pointer, [str(landing_delivery["head"])]
    )
    assert "crew complete" in command


def test_a_known_evidence_repair_is_offered_to_the_runs_session(
    landing_delivery, monkeypatch
):
    pointer, _guard = _refuse(landing_delivery, monkeypatch)
    pointer["admission_landing"].update(
        guard="promote: missing exit_status",
        remedy="recapture the gate log with its terminal exit record",
    )
    runs._write_json(runs.pointer_path(RUN), pointer)
    rows = obligations.obligations(PROJECT, SESSION)["obligations"]
    refused = [row for row in rows if row["kind"] == "landing-refused"]
    assert len(refused) == 1, rows
    assert f"crew resume --run {RUN}" in refused[0]["next_command"]
    assert "decision_for" not in refused[0]


def test_an_unreadable_head_cannot_complete_past_its_refusal(
    landing_delivery, monkeypatch
):
    pointer, _guard = _refuse(landing_delivery, monkeypatch)
    from reckon.crew import recovery_review_dispatch

    monkeypatch.setattr(
        recovery_review_dispatch, "_review_head_and_tree", lambda record: ("", None)
    )
    command = recovery_classification._promotion_command(RUN, pointer, [])
    assert command == f"reckon crew observe --run {RUN}"
