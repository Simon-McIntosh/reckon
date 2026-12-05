"""An unowned plan's review has its findings answered without a session.

A plan no live session coordinates has nobody to answer the findings the
admission service holds its requests on, so the service dispatches the one run
that answers them. The run answers every finding the newest live review leaves
open, one pass starts at most one such run, a plan a live session coordinates
is left to that session, and a plan whose reviews keep leaving a finding open
goes to the lead instead of to a fourth run.

The answering run's launch is stubbed; everything else is the production path
inside a temporary crew home and repository.
"""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import (
    lead_decisions,
    plan_review,
    queue_admission,
    recovery,
    review,
    runs,
)
from reckon.crew.admission import queueing
from tests.test_a_queued_request_is_stamped_at_queue_time import (
    _report,
    _store_design,
)
from tests.test_a_queued_request_is_stamped_at_queue_time import (
    two_section_plan as two_section_plan,  # noqa: PLC0414
)
from tests.test_owed_plan_reviews_queue_held import _gate, _node
from tests.test_review_plan_command import CONFIG
from tests.test_review_plan_command import project as project  # noqa: PLC0414

SERVICE = "admission-service"
PLAN = "fixture"
REVIEW_RUN = "review-with-two-findings"


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _write_pointer(record: dict) -> None:
    path = runs.pointer_path(str(record["run_id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, sort_keys=True, indent=2), encoding="utf-8")


def _config():
    return {
        **CONFIG,
        "roles": {**CONFIG["roles"], "implement": {}},
        "plan_review_gate": "enforce",
        "routing": {"mode": "deterministic"},
    }


def _live(record: dict) -> None:
    _write_pointer({**record, "created_at": _stamp()})


def _findings(count: int = 2) -> list[dict]:
    return [
        {
            "id": "concern-" + str(index),
            "type": "reasoning",
            "anchor": "fixture#s2",
            "text": (
                "Point "
                + str(index)
                + " of section s2 needs a measurable acceptance check."
            ),
        }
        for index in range(1, count + 1)
    ]


def _store_findings(path: Path, *, run_id: str, findings: list[dict]) -> dict:
    """Store one content review of the plan carrying the given findings."""
    subject = {
        "subject": "plan",
        "project": "sample",
        "plan_slug": PLAN,
        "plan_path": str(path),
        "repo": str(path.parents[2]),
        "session": "coordinator",
        "rubric": "content",
        "local": True,
        "run_id": run_id,
    }
    fields = recovery._review_dispatch_fields(subject, rubric="content")
    sidecar_text = Path(fields["sidecar"]).read_text(encoding="utf-8")
    sidecar = json.loads(sidecar_text)
    Path(sidecar["report_path"]).write_text(_report(review.PLAN_REVIEW_ITEMS))
    record = {
        **sidecar,
        "findings": [dict(finding) for finding in findings],
        "responses": {},
        "review_run_id": run_id,
    }
    plan_review.store_plan_review(record)
    return record


def _file_request(repo: Path, *, run_id: str, section: str = "s2") -> dict:
    """Store one service-filed request held on the plan's unanswered findings."""
    _write_pointer(
        {
            "run_id": run_id,
            "project": "sample",
            "session": SERVICE,
            "repo": str(repo),
            "node": _node(section).as_dict(),
            "phase": "held",
            "queued_at": _stamp(),
            "created_at": _stamp(),
            "dispatch_options": {"queued_by": SERVICE},
            "queue_hold": {
                "prior_phase": "queued",
                "started_at": _stamp(),
                "reason": "plan-review-owed",
                "detail": _gate(repo, section),
                "automatic": True,
            },
        }
    )
    return runs.read_pointer(run_id)


@pytest.fixture
def answers_launcher(two_section_plan, monkeypatch):
    home, repo, path = two_section_plan
    dispatch = importlib.import_module("reckon.crew.dispatch")
    launched: list[dict] = []

    def launch(**kwargs):
        node = kwargs["node"]
        assert node.role == "implement", "admission launched a read-only run"
        assert "answers-of-" in node.id, node.id
        run_id = "answering-run-" + str(len(launched))
        launched.append(
            {
                "node_id": node.id,
                "plan": node.plan,
                "brief": Path(node.brief).read_text(encoding="utf-8"),
                "brief_path": str(node.brief),
            }
        )
        _live(
            {
                "run_id": run_id,
                "project": "sample",
                "session": kwargs.get("session") or SERVICE,
                "repo": str(repo),
                "node": node.as_dict(),
                "phase": "running",
            }
        )
        return {"run_id": run_id, "dispatched": True}

    monkeypatch.setattr(dispatch, "dispatch", launch)
    monkeypatch.setattr(queueing, "fill_queue", lambda *a, **k: {"queued": 0})
    monkeypatch.setattr(queue_admission, "_launch_queued", lambda *a, **k: None)
    return home, repo, path, launched


def _decision_rows() -> list[dict]:
    directory = lead_decisions.crew_home() / "decisions"
    directories = sorted(directory.glob("*.json"))
    rows: list[dict] = []
    for one in directories:
        record = json.loads(one.read_text(encoding="utf-8"))
        if record.get("answer_review"):
            rows.append(record)
    return rows


def test_one_pass_dispatches_one_run_naming_both_findings(answers_launcher):
    _, repo, path, launched = answers_launcher
    _store_design(path, "review-design")
    _store_findings(path, run_id=REVIEW_RUN, findings=_findings(2))
    held = _file_request(repo, run_id="held-s2")

    report = queue_admission.admit_once(config_for=lambda _: _config())

    rows = report["answered_unowned_findings"]
    assert len(rows) == 1, rows
    assert rows[0]["dispatched"] is True, json.dumps(rows, default=str)
    assert rows[0]["plan"] == PLAN
    assert rows[0]["review_run_id"] == REVIEW_RUN
    assert len(launched) == 1
    for finding in _findings(2):
        assert finding["id"] in launched[0]["brief"]
    assert runs.read_pointer(held["run_id"])["phase"] == "held"


def test_a_second_pass_dispatches_none_while_the_run_is_in_flight(answers_launcher):
    _, repo, path, launched = answers_launcher
    _store_design(path, "review-design")
    _store_findings(path, run_id=REVIEW_RUN, findings=_findings(2))
    _file_request(repo, run_id="held-s2")

    first = queue_admission.admit_once(config_for=lambda _: _config())
    assert len(first["answered_unowned_findings"]) == 1
    assert len(launched) == 1

    second = queue_admission.admit_once(config_for=lambda _: _config())

    assert second["answered_unowned_findings"] == []
    assert len(launched) == 1


def test_delivering_the_answers_stores_both_and_releases_the_request(answers_launcher):
    _, repo, path, launched = answers_launcher
    _store_design(path, "review-design")
    _store_findings(path, run_id=REVIEW_RUN, findings=_findings(2))
    held = _file_request(repo, run_id="held-s2")

    queue_admission.admit_once(config_for=lambda _: _config())
    assert len(launched) == 1

    stored = plan_review.list_plan_reviews("sample", plan_slug=PLAN)[-1]
    plan_review.record_response(
        stored, "concern-1", action="acted", note="stated the acceptance check"
    )
    fresh = plan_review.list_plan_reviews("sample", plan_slug=PLAN)[-1]
    plan_review.record_response(
        fresh, "concern-2", action="declined", reason="the gate already measures it"
    )
    runs.pointer_path("answering-run-0").unlink()
    after = queue_admission.admit_once(config_for=lambda _: _config())

    answered = plan_review.list_plan_reviews("sample", plan_slug=PLAN)[-1]
    assert set(answered["responses"]) == {
        "concern-1",
        "concern-2",
    }
    assert after["answered_unowned_findings"] == []
    assert after["released_plan_review"] == [held["run_id"]]
    released = runs.read_pointer(held["run_id"])
    assert released["phase"] == "queued"
    assert "queue_hold" not in released


def test_a_third_round_raises_one_decision_and_no_fourth_run(answers_launcher):
    _, repo, path, launched = answers_launcher
    _store_design(path, "review-design")
    for index in range(1, 4):
        _store_findings(
            path,
            run_id="review-round-" + str(index),
            findings=_findings(1),
        )
    _file_request(repo, run_id="held-s2")

    report = queue_admission.admit_once(config_for=lambda _: _config())

    assert launched == []
    rows = report["answered_unowned_findings"]
    assert len(rows) == 1, rows
    assert rows[0]["dispatched"] is False
    assert rows[0]["decision"], rows
    decisions = [row for row in _decision_rows() if not row.get("choice")]
    assert len(decisions) == 1, decisions
    assert "concern-1" in json.dumps(decisions[0])

    again = queue_admission.admit_once(config_for=lambda _: _config())
    assert again["answered_unowned_findings"] == []
    assert launched == []
    still = [row for row in _decision_rows() if not row.get("choice")]
    assert len(still) == 1


def test_a_plan_a_live_session_coordinates_gets_no_answering_run(answers_launcher):
    _, repo, path, launched = answers_launcher
    _store_design(path, "review-design")
    _store_findings(path, run_id=REVIEW_RUN, findings=_findings(2))
    _file_request(repo, run_id="held-s2")
    _live(
        {
            "run_id": "coordinator-run",
            "project": "sample",
            "session": "coordinator",
            "plan": PLAN,
            "repo": str(repo),
            "node": _node("s2").as_dict(),
            "phase": "running",
            "process_alive": True,
        }
    )

    report = queue_admission.admit_once(config_for=lambda _: _config())

    assert report["answered_unowned_findings"] == []
    assert launched == []
