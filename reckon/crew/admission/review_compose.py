"""Compose the review a plan nobody coordinates owes its held requests.

The admission service files a plan's requests when no session coordinates it,
and an admission pass holds one whose plan owes a review until that review is
stored. Nothing else composes that review for such a plan: the producer reflex
weighs only a plan edited inside its authoring burst that a recent run names,
and the dispatch path composes only for the session that dispatched. So a
service-filed request would wait for a review nobody was going to write, and
the queue would read it as held rather than as stranded.

This stage is the composer those requests are owed. It reads the requests the
service filed that are held on their plan's review and, for a plan no live
session coordinates, composes the review the hold names — its rubric, and for
a content review the units — exactly as the plan's own coordinator would have.
A plan a live session coordinates is left to that session, and at most one
review of a plan is in flight at a time.
"""

from __future__ import annotations

import logging

from .queueing import SERVICE_SESSION
from .shared import (
    Any,
    Callable,
    Mapping,
    Path,
    Sequence,
    held_on_plan_review,
)

_LOGGER = logging.getLogger(__name__)

#: How many reviews one pass may compose. The producer reflex starts one review
#: per pass for the same reason: a wave of plans owing a review should fill the
#: review lanes over several passes, not all at once. A plan holds its own
#: request for as long as its review takes, so the queue is no worse for the
#: pace.
MAX_COMPOSED_PER_PASS = 1

#: The phrases the dispatch gate's refusal uses for the two rubrics a hold can
#: name. The gate composes the refusal and this stage reads it back, so the two
#: are one vocabulary: a hold whose detail names neither is one this stage does
#: not compose for.
_DESIGN_OWED_PHRASES = (
    "under the design rubric",
    "left out an item of its rubric",
)
_UNCOVERED_MARKER = "uncovered units: "


def _is_service_filed(pointer: Mapping[str, Any]) -> bool:
    """Whether the admission service filed this request rather than a session.

    The service records itself as the request's session for a plan that has no
    coordinator, and as its ``queued_by`` for one whose recorded coordinator is
    between turns. Either spelling is the service filing the request; a
    session's own dispatch carries neither.
    """
    if str(pointer.get("session") or "") == SERVICE_SESSION:
        return True
    options = pointer.get("dispatch_options")
    return isinstance(options, Mapping) and (
        str(options.get("queued_by") or "") == SERVICE_SESSION
    )


def _named_composition(detail: str) -> tuple[str, tuple[str, ...]] | None:
    """The rubric and units a hold's detail names, or ``None`` when it names none.

    A hold names the review it waits on in the gate's own words: the rubric for
    a plan with no stored design review, and the uncovered units for a plan
    whose content moved past its last review. A hold on unanswered findings
    names a review that already exists, so composing another would not answer
    it and this stage leaves it alone.
    """
    from reckon.crew import plan_review

    text = str(detail or "")
    if any(phrase in text for phrase in _DESIGN_OWED_PHRASES):
        return plan_review.DESIGN_RUBRIC, ()
    if _UNCOVERED_MARKER not in text:
        return None
    named = text.split(_UNCOVERED_MARKER, 1)[1].split(";", 1)[0]
    units = tuple(unit.strip() for unit in named.split(",") if unit.strip())
    return plan_review.CONTENT_RUBRIC, units


def _composition_session(pointer: Mapping[str, Any]) -> str:
    """The session the composed review runs under.

    A request filed under a coordinator that is between turns keeps that
    session, which is the one every duty about the plan is routed to. A plan
    with no coordinator has only the service, which is the session that filed
    the request and the one that composes the review.
    """
    session = str(pointer.get("session") or "")
    return session or SERVICE_SESSION


def _held_for_review(live: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The service-filed requests held on their plan's review, one per plan.

    One entry per (project, plan): a plan's review answers every request held
    for it, so composing one per request would compose the same review twice.
    The first request named keeps the session its review runs under.
    """
    seen: set[tuple[str, str]] = set()
    rows: list[dict[str, Any]] = []
    for pointer in live:
        if not isinstance(pointer, Mapping) or not held_on_plan_review(pointer):
            continue
        if not _is_service_filed(pointer):
            continue
        project = str(pointer.get("project") or "")
        node = pointer.get("node")
        plan = str((node or {}).get("plan") or "") if isinstance(node, Mapping) else ""
        if not project or not plan or (project, plan) in seen:
            continue
        seen.add((project, plan))
        rows.append({"project": project, "plan": plan, "pointer": pointer})
    return rows


def _plan_has_live_coordinator(
    project: str, plan: str, *, root: Path, live: Sequence[Mapping[str, Any]]
) -> bool:
    """Whether a live session coordinates the plan.

    The plan's coordinator is read by the fleet's own resolver, so this stage
    and the queue's filing agree on who owns a plan. A plan whose recorded
    coordinator is between turns is not live: no session is there to compose or
    read the review, which is the case this stage exists for.
    """
    from reckon.crew.plan_coordinator import resolve_plan_coordinators

    ownership = resolve_plan_coordinators(project, root=root, pointers=live)
    row = (ownership.get("plans") or {}).get(plan) or {}
    return bool(row.get("live"))


def compose_unowned_plan_reviews(
    live: Sequence[Mapping[str, Any]],
    *,
    config_for: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
    launcher: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Compose the review each unowned plan's held request waits on.

    Returns one row per review the stage composed, naming the plan, its rubric,
    the units the hold named, the session it runs under and the review run the
    dispatch started. A refusal the dispatch reports is recorded on its row and
    ends nothing: the request stays held and the next pass tries again.

    ``live`` is the pass's own listing, so this stage reads no second copy of
    the queue. The coordinator resolution and the review store are read only
    for the projects that actually hold such a request.
    """
    from reckon.crew import plan_review, recovery, recovery_review_dispatch

    rows = _held_for_review(live)
    if not rows:
        return []
    composed: list[dict[str, Any]] = []
    for row in rows:
        if len(composed) >= MAX_COMPOSED_PER_PASS:
            break
        project, plan = row["project"], row["plan"]
        pointer = row["pointer"]
        try:
            root = Path(str(pointer.get("repo") or ""))
            if _plan_has_live_coordinator(project, plan, root=root, live=live):
                continue
            standing = recovery_review_dispatch._standing_plan_review(
                project, plan, pointers=live
            )
            if standing:
                continue
            detail = str((pointer.get("queue_hold") or {}).get("detail") or "")
            named = _named_composition(detail)
            if named is None:
                continue
            rubric, units = named
            session = _composition_session(pointer)
            resolved = (
                config
                if config is not None
                else (config_for(pointer) if config_for is not None else None)
            )
            subject = recovery.plan_review_subject(
                project, plan, session, rubric=rubric
            )
            with plan_review.reviewing_sections(units):
                report = recovery.dispatch_review_for_run(
                    subject, config=resolved, launcher=launcher
                )
            entry: dict[str, Any] = {
                "plan": plan,
                "project": project,
                "rubric": rubric,
                "units": list(units),
                "session": session,
                "dispatched": bool(report.get("dispatched")),
                "queued": bool(report.get("queued")),
                "review_run_id": str(report.get("review_run_id") or ""),
            }
            if report.get("reason"):
                entry["reason"] = str(report["reason"])
            composed.append(entry)
        except Exception as exc:
            _LOGGER.exception(
                "composing the owed review of unowned plan %s/%s failed", project, plan
            )
            composed.append(
                {
                    "plan": plan,
                    "project": project,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    return composed
