"""Name the actor that will release one held request.

A hold that no actor will lift reads exactly like one that will lift on its
own, so the queue view and the obligations view ask this module which actor
releases each hold. Four actors exist: the admission service, with what it is
doing; a named live session; a run still in flight; and the lead through the
decision a coordinator's hold cites. A hold naming none of them is
``unreleased``, and both surfaces report it rather than counting it as an
ordinary hold.

The resolution reads the same records the admission pass and its compose stages
read, so a review the service is doing, a plan a session coordinates and a run
whose claim fences a request are named rather than guessed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from importlib import import_module
from typing import Any

# The words a row carries in its ``releaser`` for the actor that lifts the hold.
SERVICE = "service"
SESSION = "session"
RUN = "run"
LEAD = "lead"


def _module(name: str) -> Any:
    return import_module(name)


def _plan_of(pointer: Mapping[str, Any]) -> str:
    """The plan a request's node names, from either spelling the pointer uses."""
    node = pointer.get("node")
    plan = str(node.get("plan") or "") if isinstance(node, Mapping) else ""
    return plan or str(pointer.get("plan") or "")


def _service_session() -> str:
    return str(_module("reckon.crew.admission.queueing").SERVICE_SESSION)


def _service_filed(pointer: Mapping[str, Any]) -> bool:
    """Whether the admission service filed this request.

    The compose stages act only on requests the service filed, so a request some
    session dispatched is that session's to release. This reads the compose
    stage's own rule rather than restating it, so the actor named here and the
    stage that acts agree.
    """
    review_compose = _module("reckon.crew.admission.review_compose")
    return bool(review_compose._is_service_filed(pointer))


def _composition(detail: str) -> str:
    """Which rubric the service would compose for a hold, or ``""``.

    ``design`` and ``content`` are the two rubrics the compose stage composes;
    an empty answer means the hold names no work that stage does. The phrases
    are read from the stage that composes the refusal, so a change to its
    wording moves this reading with it.
    """
    review_compose = _module("reckon.crew.admission.review_compose")
    text = str(detail or "")
    if any(phrase in text for phrase in review_compose._DESIGN_OWED_PHRASES):
        return "design"
    if review_compose._UNCOVERED_MARKER in text:
        return "content"
    return ""


def _hold_names_findings(detail: str) -> bool:
    answer_compose = _module("reckon.crew.admission.answer_compose")
    return answer_compose._UNANSWERED_MARKER in str(detail or "")


def _live_run(
    run_id: str, live: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    for pointer in live:
        if str(pointer.get("run_id") or "") == run_id:
            return pointer
    return None


def _lead_releaser(pointer: Mapping[str, Any]) -> dict[str, Any] | None:
    """The lead's decision a coordinator's hold cites, when it cites one."""
    hold = pointer.get("queue_hold")
    if not isinstance(hold, Mapping):
        return None
    if str(hold.get("awaits") or "").lower() != "lead":
        return None
    decision = str(hold.get("decision_id") or "")
    if not decision:
        return None
    return {
        "actor": LEAD,
        "name": decision,
        "doing": f"answering decision {decision!r}",
    }


def _named_run_releaser(
    hold: Mapping[str, Any], live: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """The live run a recorded hold names, or ``None`` when it names none.

    A scope refusal names the run holding the path and an unreconciled refusal
    names the runs it could not settle; either releases the hold when it
    settles. A name whose run has left the fleet is no actor at all, which is
    what makes a stale claim read as unreleased rather than as a wait.
    """
    holder = hold.get("holder")
    named: list[str] = []
    if isinstance(holder, Mapping) and holder.get("run_id"):
        named.append(str(holder["run_id"]))
    for run_id in hold.get("runs") or ():
        text = str(run_id)
        if text and text not in named:
            named.append(text)
    for run_id in named:
        if _live_run(run_id, live) is None:
            continue
        return {
            "actor": RUN,
            "name": run_id,
            "doing": "finishing, when its claim releases",
            "run_id": run_id,
        }
    return None


def _coordinator_releaser(
    project: str,
    plan: str,
    pointer: Mapping[str, Any],
    live: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """The live session that coordinates the plan, or ``None`` when none does."""
    if not project or not plan:
        return None
    try:
        plan_coordinator = _module("reckon.crew.plan_coordinator")
        root = str(pointer.get("repo") or "") or None
        ownership = plan_coordinator.resolve_plan_coordinators(
            project, root=root, pointers=live
        )
    except Exception:  # noqa: BLE001 - an unreadable ledger names no actor
        return None
    row = (ownership.get("plans") or {}).get(plan) or {}
    session = str(row.get("coordinator") or "")
    if not session or not row.get("live"):
        return None
    return {
        "actor": SESSION,
        "name": session,
        "doing": f"coordinating plan {plan!r}, which answers its review",
    }


def _standing_review_run(
    project: str, plan: str, live: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """The plan review still working for a plan, or ``None``.

    The compose stage's own reader answers whether a review is in flight, so the
    actor named here and the review that stage declines to duplicate are one
    reading. A review whose record is stored or whose worker has ended stands
    for nothing, exactly as it does for the composer.
    """
    if not project or not plan:
        return None
    try:
        dispatch = _module("reckon.crew.recovery_review_dispatch")
        run_id = str(dispatch._standing_plan_review(project, plan, pointers=live) or "")
    except Exception:  # noqa: BLE001 - an unreadable store names no actor
        return None
    return _live_run(run_id, live) if run_id else None


def _answering_run(
    project: str, plan: str, live: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """A run answering a plan's review findings, or ``None``."""
    if not project or not plan:
        return None
    try:
        answer_compose = _module("reckon.crew.admission.answer_compose")
        if not answer_compose._in_flight(live, project, plan):
            return None
        prefix = f"{answer_compose.ANSWER_NODE_PREFIX}{plan}-"
    except Exception:  # noqa: BLE001 - an unreadable listing names no actor
        return None
    for candidate in live:
        if str(candidate.get("project") or "") != project:
            continue
        node = candidate.get("node")
        node_id = str(node.get("id") or "") if isinstance(node, Mapping) else ""
        if node_id.startswith(prefix):
            return candidate
    return None


def _refusal_releaser(
    pointer: Mapping[str, Any], live: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """The actor a stored launch refusal names, or ``None``.

    A scope claim names the run whose landing releases the request, and a
    session-subject refusal names the session the request belongs to. Both are
    the actors the obligations view already charges the refusal to, so a held
    row names the same actor rather than reporting a hold nobody will lift.
    """
    try:
        holds = _module("reckon.crew.admission.holds")
        contract_refused = holds._is_node_contract_refusal(pointer.get("failure"))
    except Exception:  # noqa: BLE001 - an unreadable refusal names no actor
        contract_refused = False
    if contract_refused:
        # The contract reader withholds a remedy on purpose, because the repair
        # is an edit to the request rather than a command beside it. The
        # request is still retried on its back-off, so it is not a hold nobody
        # will lift: the session the contract duty is charged to repairs it.
        session = str(pointer.get("session") or "")
        if session:
            return {
                "actor": SESSION,
                "name": session,
                "doing": "repairing the request's node contract, which the pass retries",
            }
        return {
            "actor": SERVICE,
            "name": _service_session(),
            "doing": "retrying the request as its back-off permits",
        }
    try:
        classification = _module("reckon.crew.recovery_classification")
        refusal = classification._queued_failure_remedy(pointer)
    except Exception:  # noqa: BLE001 - an unreadable refusal names no actor
        return None
    if not refusal:
        # Without a stored refusal the session is only the session that placed
        # the request, and placing it is not what lifts an ordinary hold.
        return None
    holder = str(refusal.get("holder_run_id") or "")
    if holder:
        if _live_run(holder, live) is None:
            return None
        return {
            "actor": RUN,
            "name": holder,
            "doing": "finishing, when its claim releases",
            "run_id": holder,
        }
    # Every other refusal names a condition of the session that placed the
    # request; the obligations view charges it to that session, so the row
    # names the session that can clear it.
    session = str(pointer.get("session") or "")
    if session:
        return {
            "actor": SESSION,
            "name": session,
            "doing": "clearing the condition the launch was refused on",
        }
    return None


def parked_releaser(
    pointer: Mapping[str, Any], live: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """The actor that releases a parked request carrying no hold record.

    A pointer some writer parked without recording why is the session that
    parked it, which releases it with ``crew queue release``; one naming no
    session names no actor.
    """
    session = str(pointer.get("session") or "")
    if not session:
        return None
    return {
        "actor": SESSION,
        "name": session,
        "doing": "holding it, until it is released",
    }


def _service_doing(pointer: Mapping[str, Any]) -> str:
    """What the service is doing for a hold, in a phrase a reader can act on."""
    plan = _plan_of(pointer)
    hold = pointer.get("queue_hold")
    detail = str((hold.get("detail") if isinstance(hold, Mapping) else "") or "")
    if _hold_names_findings(detail):
        return f"answering the findings of plan {plan!r}"
    rubric = _composition(detail)
    if rubric:
        return f"composing the {rubric} review of plan {plan!r}"
    return f"composing the review of plan {plan!r}"


def unreleased_reason(pointer: Mapping[str, Any]) -> str:
    """Why no actor will release one hold, in the hold's own terms."""
    plan = _plan_of(pointer)
    session = str(pointer.get("session") or "")
    owner = (
        f"its owning session {session!r} has ended"
        if session
        else "it names no owning session"
    )
    return (
        f"no actor will release this hold: {owner}"
        f", no live session coordinates plan {plan!r}, and the admission "
        "service does not compose or answer a review for a request it did not file"
    )


def releaser_of(
    pointer: Mapping[str, Any],
    hold: Mapping[str, Any],
    *,
    live: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """The actor that will release one held request, or ``None`` when none will.

    The order is the order a reader acts in: a lead decision stands above the
    queue; a hold that names a run is released by that run settling, since the
    claim it records is the immediate cause; a live plan coordinator answers its
    own plan's review; the service's compose stages are read next; and a
    coordinator's own hold is released by the session that placed it. Reading
    the coordinator before the compose stages keeps a service-filed request for
    a plan a session has since taken from naming the service that would leave it
    to that session.
    """
    lead = _lead_releaser(pointer)
    if lead is not None:
        return lead

    named = _named_run_releaser(hold, live)
    if named is not None:
        return named

    refused = _refusal_releaser(pointer, live)
    if refused is not None:
        return refused

    plan = _plan_of(pointer)
    project = str(pointer.get("project") or "")
    coordinator = _coordinator_releaser(project, plan, pointer, live)
    if coordinator is not None:
        return coordinator

    queue_hold = pointer.get("queue_hold")
    automatic = bool(
        isinstance(queue_hold, Mapping) and queue_hold.get("automatic") is True
    )
    if automatic:
        if _standing_review_run(project, plan, live) is not None:
            return {
                "actor": SERVICE,
                "name": _service_session(),
                "doing": _service_doing(pointer),
            }
        answering = _answering_run(project, plan, live)
        if answering is not None:
            return {
                "actor": SERVICE,
                "name": str(answering.get("session") or _service_session()),
                "doing": _service_doing(pointer),
            }
        if _service_filed(pointer):
            return {
                "actor": SERVICE,
                "name": _service_session(),
                "doing": _service_doing(pointer),
            }
        # A hold the service files and will not compose, on a plan no live
        # coordinator owns, is what nothing in the fleet will release.
        return None

    if isinstance(queue_hold, Mapping):
        session = str(queue_hold.get("held_by") or pointer.get("session") or "")
        live_sessions = {
            str(row.get("session") or "")
            for row in live
            if str(row.get("session") or "")
        }
        if session and session in live_sessions:
            return {
                "actor": SESSION,
                "name": session,
                "doing": "holding it, until it is released",
            }
    return None
