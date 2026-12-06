"""A held request names the actor that will release it, or reads unreleased.

Every request the queue view reports as held carries the actor that lifts it:
the admission service beside what it is doing, a live coordinating session, a
run still in flight, or the lead through a cited decision. A hold that names
none of them is unreleased, and reads that way both in the queue view and as a
duty of the project. A wait on an upstream keeps reading as stranded.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from reckon import flight
from reckon.crew import (
    lead_decisions,
    obligations,
    queue_admission,
    queue_edit,
    queue_view,
    runs,
)
from reckon.crew.admission import queueing
from tests.test_a_queued_request_is_stamped_at_queue_time import (
    two_section_plan as two_section_plan,  # noqa: PLC0414
)
from tests.test_owed_plan_reviews_queue_held import _node
from tests.test_review_plan_command import CONFIG
from tests.test_review_plan_command import project as project  # noqa: PLC0414

PROJECT = "sample"
PLAN = "fixture"
SERVICE = queueing.SERVICE_SESSION
READER = "reader-session"


@pytest.fixture(autouse=True)
def _flight_config(project, monkeypatch):
    """The view's own flight read takes the configuration positionally."""
    monkeypatch.setattr(
        flight, "resolve", lambda *args, **kwargs: SimpleNamespace(config=CONFIG)
    )


def _stamp(seconds_ago: float = 0.0) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()


def _write(record: dict) -> None:
    path = runs.pointer_path(str(record["run_id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, sort_keys=True, indent=2), encoding="utf-8")


def _request(
    repo,
    run_id: str,
    *,
    session: str,
    phase: str = "held",
    detail: str = "",
    automatic: bool = True,
    hold: bool = True,
    **extra,
) -> dict:
    """Store one waiting request, held the way the admission service holds it."""
    record = {
        "run_id": run_id,
        "project": PROJECT,
        "session": session,
        "repo": str(repo),
        "node": _node("s2").as_dict(),
        "phase": phase,
        "queued_at": _stamp(3600),
        "created_at": _stamp(3600),
    }
    if hold:
        record["queue_hold"] = {
            "prior_phase": "queued",
            "started_at": _stamp(1800),
            "reason": queue_admission.PLAN_REVIEW_HELD_REASON,
            "detail": detail,
            "automatic": automatic,
        }
    record.update(extra)
    _write(record)
    return record


def _row(document: dict, run_id: str) -> dict:
    return next(row for row in document["requests"] if str(row.get("run_id")) == run_id)


def _parts(document: dict) -> dict[str, dict]:
    return {entry["part"]: entry for entry in document["counts"]["waiting_by_cause"]}


def test_a_review_the_service_composes_names_the_service_and_its_work(
    two_section_plan,
):
    _, repo, _ = two_section_plan
    _request(
        repo,
        "r-service",
        session=SERVICE,
        detail="uncovered units: s2",
    )

    document = queue_view.queue_view(PROJECT)
    row = _row(document, "r-service")
    assert row["wait_part"] == "held"
    assert row["releaser"] == {
        "actor": "service",
        "name": SERVICE,
        "doing": f"composing the content review of plan {PLAN!r}",
    }
    assert _parts(document)["held"]["count"] == 1


def test_a_live_coordinating_session_is_named(two_section_plan):
    _, repo, _ = two_section_plan
    _request(
        repo, "r-held", session="some-dispatcher", detail="under the design rubric"
    )
    _write(
        {
            "run_id": "r-coordinator",
            "project": PROJECT,
            "plan": PLAN,
            "session": "coordinator-live",
            "repo": str(repo),
            "node": _node("s3").as_dict(),
            "phase": "running",
            "process_alive": True,
            "created_at": _stamp(10),
            "queued_at": _stamp(10),
        }
    )

    row = _row(queue_view.queue_view(PROJECT), "r-held")
    assert row["wait_part"] == "held"
    assert row["releaser"]["actor"] == "session"
    assert row["releaser"]["name"] == "coordinator-live"


def test_a_row_hold_naming_a_live_run_names_that_run(two_section_plan):
    _, repo, _ = two_section_plan
    _write(
        {
            "run_id": "r-holder",
            "project": PROJECT,
            "session": "claimant",
            "repo": str(repo),
            "node": _node("s3").as_dict(),
            "phase": "running",
            "created_at": _stamp(10),
            "queued_at": _stamp(10),
        }
    )
    record = _request(
        repo, "r-queued", session="some-dispatcher", phase="queued", hold=False
    )
    record["pass_hold"] = {
        "verdict": "held-on-claim",
        "reason": "run 'r-holder' holds 's2.py': the path is claimed",
        "holder": {
            "run_id": "r-holder",
            "node": "build-s3",
            "session": "claimant",
            "phase": "running",
            "path": "s2.py",
        },
    }
    _write(record)

    row = _row(queue_view.queue_view(PROJECT), "r-queued")
    assert row["wait_part"] == "held"
    assert row["releaser"]["actor"] == "run"
    assert row["releaser"]["name"] == "r-holder"


def test_a_lead_hold_names_the_decision_it_cites(two_section_plan):
    _, repo, _ = two_section_plan
    _request(repo, "r-lead", session="some-dispatcher", phase="queued", hold=False)
    decision = lead_decisions.record_decision(
        {
            "question": "Which owner carries the section?",
            "context": "The plan names none.",
            "project": PROJECT,
            "session": "some-dispatcher",
            "plan": PLAN,
            "section": "s2",
            "options": [
                {"value": "builder", "label": "The builder"},
                {"value": "lead", "label": "The lead"},
            ],
            "recommended": "builder",
        }
    )
    queue_edit.hold(
        "r-lead",
        awaiting="lead",
        decision=decision["id"],
        reason="waiting for the lead's answer",
    )

    row = _row(queue_view.queue_view(PROJECT), "r-lead")
    assert row["wait_part"] == "held"
    assert row["releaser"]["actor"] == "lead"
    assert row["releaser"]["name"] == decision["id"]


def test_a_hold_nobody_will_release_reads_unreleased_and_is_a_project_duty(
    two_section_plan,
):
    _, repo, _ = two_section_plan
    _request(
        repo,
        "r-orphan",
        session="ended-session",
        detail="under the design rubric: the plan left out an item of its rubric",
    )
    _write(
        {
            "run_id": "r-stranded",
            "project": PROJECT,
            "session": "some-dispatcher",
            "repo": str(repo),
            "node": _node("s3").as_dict(),
            "phase": "blocked-upstream",
            "waits": [f"{PLAN}#s3"],
            "queued_at": _stamp(600),
            "created_at": _stamp(600),
        }
    )

    document = queue_view.queue_view(PROJECT)
    row = _row(document, "r-orphan")
    assert row["wait_part"] == "unreleased"
    assert row.get("unreleased") is True
    assert "releaser" not in row
    parts = _parts(document)
    assert parts["unreleased"]["count"] == 1
    assert parts.get("held", {"count": 0})["count"] == 0
    # The strand is untouched by the new reading.
    assert parts["stranded"]["count"] == 1
    assert _row(document, "r-stranded")["wait_part"] == "stranded"

    duties = obligations.obligations(PROJECT, "dispatcher")["obligations"]
    unreleased = [
        item
        for item in duties
        if item.get("kind") == obligations.UNRELEASED_HOLD_DUTY_KIND
    ]
    assert [item["run_id"] for item in unreleased] == ["r-orphan"]
    assert unreleased[0]["plan"] == PLAN


def test_the_releaser_reads_the_gate_vocabulary_from_its_owner(monkeypatch):
    """The releaser holds no copy of the phrases the gate publishes.

    A copy that is byte-identical today would drift silently the moment the
    gate's wording changes, and no behavioural test can see the drift while
    the copies agree. The reading is therefore pinned to the owner's own
    object: changing the owner's marker moves the releaser with it, and the
    module carrying a name of its own fails before any phrase is compared.
    """
    from reckon.crew.admission import answer_compose, releaser, review_compose

    for name in (
        "_DESIGN_OWED_PHRASES",
        "_UNCOVERED_MARKER",
        "_UNANSWERED_MARKER",
    ):
        assert name not in vars(releaser), f"releaser carries its own {name}"

    monkeypatch.setattr(review_compose, "_DESIGN_OWED_PHRASES", ("zz-design-owed",))
    monkeypatch.setattr(review_compose, "_UNCOVERED_MARKER", "zz-uncovered: ")
    monkeypatch.setattr(answer_compose, "_UNANSWERED_MARKER", "zz-findings-open")

    assert releaser._composition("zz-design-owed: s2") == "design"
    assert releaser._composition("zz-uncovered: s2") == "content"
    assert releaser._hold_names_findings("zz-findings-open") is True
    # The old wording no longer reads, so the test cannot pass on a copy.
    assert releaser._composition("uncovered units: s2") == ""
    assert releaser._hold_names_findings("finding(s) unanswered") is False


CONTRACT_REFUSAL = (
    "CrewError: node is not dispatchable — spec-level: no specification level "
    "was named for the node"
)


def test_a_contract_refused_request_names_its_repair_and_keeps_one_duty(
    two_section_plan,
):
    """A contract refusal is retried on its back-off, so it is not an orphan.

    The contract reader withholds a remedy for this class, which left the row
    reading unreleased beside the contract duty the project already owes it.
    The row now names the session that repairs the request, and the project
    lists it once, under the contract refusal.
    """
    _, repo, _ = two_section_plan
    _request(
        repo,
        "r-contract",
        session="dispatcher",
        phase="queued",
        hold=False,
        failure=CONTRACT_REFUSAL,
        failure_at=_stamp(60),
        pass_hold={"verdict": "held-on-retry-backoff", "reason": "retry"},
        **{
            queue_admission.CONTRACT_REFUSAL_PASSES_FIELD: (
                queue_admission.CONTRACT_REFUSAL_CONFIRMATIONS
            )
        },
    )

    row = _row(queue_view.queue_view(PROJECT), "r-contract")
    assert row["wait_part"] == "held"
    assert row["releaser"]["actor"] == "session"
    assert row["releaser"]["name"] == "dispatcher"

    duties = obligations.obligations(PROJECT, "dispatcher")["obligations"]
    listed = [item for item in duties if item["run_id"] == "r-contract"]
    assert [item["kind"] for item in listed] == [
        obligations.QUEUED_CONTRACT_REFUSED_DUTY_KIND
    ]
