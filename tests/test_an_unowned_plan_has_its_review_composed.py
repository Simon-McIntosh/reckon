"""A plan nobody coordinates has the review its held request waits on composed.

The admission service files a plan's requests and holds one whose section is
owed a review. When no live session coordinates the plan there is nobody else
to compose that review, so the service composes it: one per pass, one per plan,
never beside a review already in flight, and never for a plan a live session is
there to answer for.
"""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import queue_admission, runs
from reckon.crew.admission import queueing
from tests.test_a_queued_request_is_stamped_at_queue_time import (
    _store_content,
    _store_design,
)
from tests.test_a_queued_request_is_stamped_at_queue_time import (
    two_section_plan as two_section_plan,  # noqa: PLC0414
)
from tests.test_owed_plan_reviews_queue_held import _gate, _node
from tests.test_review_plan_command import CONFIG
from tests.test_review_plan_command import project as project  # noqa: PLC0414

SERVICE = "admission-service"
SECTIONS = ("s2", "s3")


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _write_pointer(record: dict) -> None:
    """Store one live pointer as the fleet's writers leave it on disk."""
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


def _file_request(repo, *, run_id: str, detail: str, section: str = "s2") -> dict:
    """Store one service-filed request held on its plan's review.

    This is the hold the admission service writes itself: filed under the
    service, marked automatic, carrying the gate's refusal as its detail.
    """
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
                "detail": detail,
                "automatic": True,
            },
        }
    )
    return runs.read_pointer(run_id)


def _live(record: dict) -> None:
    """Publish a live pointer outside the request queue, as a run in flight."""
    _write_pointer({**record, "created_at": _stamp()})


def _units_named(detail: str) -> list[str]:
    """The uncovered units a hold's detail names."""
    marker = "uncovered units: "
    assert marker in detail, detail
    named = detail.split(marker, 1)[1].split(";", 1)[0]
    return [unit.strip() for unit in named.split(",") if unit.strip()]


@pytest.fixture
def review_launcher(two_section_plan, monkeypatch):
    home, repo, path = two_section_plan
    dispatch = importlib.import_module("reckon.crew.dispatch")
    composed: list[dict] = []

    def launch(**kwargs):
        node = kwargs["node"]
        assert node.role == "review", f"admission launched a {node.role!r} run"
        sidecar = json.loads(
            (Path(node.brief).parent / "plan-review.json").read_text(encoding="utf-8")
        )
        run_id = f"composed-review-{len(composed)}"
        composed.append(
            {
                "rubric": sidecar["rubric"],
                "traced_units": list(sidecar.get("traced_units") or []),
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
        return {"run_id": run_id}

    monkeypatch.setattr(dispatch, "dispatch", launch)
    # The queue's filing stage is exercised on its own; this test reads the
    # compose stage, so the pass sees only the request it was handed.
    monkeypatch.setattr(queueing, "fill_queue", lambda *a, **k: {"queued": 0})
    monkeypatch.setattr(queue_admission, "_launch_queued", lambda *a, **k: None)
    return home, repo, path, composed


def test_one_pass_composes_the_design_review_a_held_request_waits_on(
    review_launcher,
):
    _, repo, _, composed = review_launcher
    detail = _gate(repo, "s2")
    assert detail and "design rubric" in detail, detail
    _file_request(repo, run_id="held-design", detail=detail)

    report = queue_admission.admit_once(config_for=lambda _: _config())

    rows = report["composed_unowned_reviews"]
    assert len(rows) == 1, rows
    assert rows[0]["project"] == "sample" and rows[0]["plan"] == "fixture"
    assert rows[0]["rubric"] == "design"
    assert rows[0]["units"] == []
    assert rows[0]["session"] == SERVICE
    assert rows[0]["dispatched"] is True
    assert len(composed) == 1
    assert composed[0] == {"rubric": "design", "traced_units": []}
    # The request is held until the review is stored, so the next pass reads
    # this review as one in flight rather than composing another.
    assert runs.read_pointer("held-design")["phase"] == "held"


def test_a_second_pass_composes_none_while_the_review_is_in_flight(
    review_launcher,
):
    _, repo, _, composed = review_launcher
    _file_request(repo, run_id="held-design", detail=_gate(repo, "s2"))

    first = queue_admission.admit_once(config_for=lambda _: _config())
    assert len(first["composed_unowned_reviews"]) == 1
    assert len(composed) == 1

    second = queue_admission.admit_once(config_for=lambda _: _config())

    assert second["composed_unowned_reviews"] == []
    assert len(composed) == 1
    assert runs.read_pointer("held-design")["phase"] == "held"


def test_a_hold_for_changed_content_composes_a_review_of_the_units_it_names(
    review_launcher,
):
    _, repo, path, composed = review_launcher
    _store_design(path, "review-design")
    _store_content(path, "review-content")
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("Build two.", "Build two, by another route.").replace(
            "Build three.", "Build three, by another route."
        ),
        encoding="utf-8",
    )
    detail = _gate(repo, "s2")
    named = _units_named(detail)
    assert set(named) == set(SECTIONS), detail
    _file_request(repo, run_id="held-content", detail=detail)

    report = queue_admission.admit_once(config_for=lambda _: _config())

    rows = report["composed_unowned_reviews"]
    assert len(rows) == 1, rows
    assert rows[0]["rubric"] == "content"
    assert rows[0]["units"] == named
    assert len(composed) == 1
    assert composed[0]["rubric"] == "content"
    assert composed[0]["traced_units"] == named


def test_a_plan_a_live_session_coordinates_keeps_its_review_to_that_session(
    review_launcher,
):
    _, repo, _, composed = review_launcher
    _file_request(repo, run_id="held-design", detail=_gate(repo, "s2"))
    _live(
        {
            "run_id": "coordinator-run",
            "project": "sample",
            "session": "coordinator",
            "plan": "fixture",
            "repo": str(repo),
            "node": _node("s2").as_dict(),
            "phase": "running",
            # The fleet reads a session as dispatching while one of its runs
            # lives; this is the reading the directory takes of a live worker.
            "process_alive": True,
        }
    )

    report = queue_admission.admit_once(config_for=lambda _: _config())

    assert report["composed_unowned_reviews"] == []
    assert composed == []
    assert runs.read_pointer("held-design")["phase"] == "held"
