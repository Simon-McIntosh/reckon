"""Where the queue's work stands, ordered by the admission pass's own order.

One read answers "where does my work stand": every queued and awaiting-upstream
request, every pending review and every pending promotion, each with the place
it holds in the order admission launches by, the reason for that place, how long
it has waited and the hold that stops it, beside each session's priority budget
and the points in use and free. Places come from the reader the admission pass
itself orders by, so this document and the next pass cannot disagree.

The waiting count is given in five parts: waiting for a lane slot, waiting on an
upstream that is advancing, waiting on an upstream nothing is building toward,
waiting on an upstream that can never land, and waiting on a hold nothing will
release. The middle three are the class the admission pass already stamped on
each request; this read never recomputes it. A request parked behind a hold is
reported in a part of its own, because it waits for that hold to lift rather
than for a lane slot; when the hold names the actor that lifts it, that actor
travels on the row, and when it names none the request is reported unreleased
beside the strand. The document also carries the pane's one-line row, rendered
from this same read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from reckon._timestamps import parse_utc
from reckon.crew import runs, stranded_wait

# The pane's own module, read here for two things it owns: the phases a
# launched run holds while it is working, which its working rows count on, and
# the one-line row that renders this document. The import runs one way, so a
# phase added there cannot leave this view counting a different set.
from reckon.crew import ticker as ticker_module
from reckon.crew.admission.shared import (
    BLOCKED_UPSTREAM_PHASE,
    HELD_PHASE,
    QUEUED_PHASE,
    WAITING_UPSTREAM_PHASES,
)
from reckon.crew.stranded_wait import IDLE as IDLE_CLASS
from reckon.crew.stranded_wait import PROGRESSING, STRANDED

RUNNING_PHASES: frozenset[str] = ticker_module.IN_FLIGHT_PHASES

__all__ = [
    "PART_LETTERS",
    "QUEUE_WAIT_PARTS",
    "WAIT_PARTS_IN_ORDER",
    "queue_view",
    "wait_part_of",
]

WAITING_PHASES: tuple[str, ...] = (QUEUED_PHASE, HELD_PHASE, *WAITING_UPSTREAM_PHASES)

# The four causes a waiting request waits for. A request waiting only for a lane
# slot carries no class; the other three are the class its own record already
# holds, stamped by the admission pass that resolved its refs. The split is read
# here rather than derived, so this view and that pass cannot disagree.
SLOT = "slot"
ADVANCING = "advancing"
IDLE = "idle"
STRANDED_PART = "stranded"
# A parked request waits for its hold to lift, not for a lane slot: it launches
# only once the hold is gone, so counting it as a slot wait tells a reader the
# lane is refusing work it was never offered. It is reported beside the four
# admission causes, and only when one is waiting.
HELD = "held"
# A held request whose hold names no actor that lifts it. It is not an ordinary
# hold: nothing in the fleet, no session and no lead will release it, so it is
# reported beside the strand rather than counted among the holds that will lift.
UNRELEASED = "unreleased"

QUEUE_WAIT_PARTS: tuple[str, ...] = (SLOT, ADVANCING, IDLE, STRANDED_PART)

WAIT_PARTS_IN_ORDER: tuple[str, ...] = (*QUEUE_WAIT_PARTS, HELD, UNRELEASED)

# The letter that names each part's cell in the pane row.
PART_LETTERS: dict[str, str] = {
    SLOT: "s",
    ADVANCING: "a",
    IDLE: "i",
    STRANDED_PART: "x",
    HELD: "h",
    UNRELEASED: "u",
}

# The class the pass stamps to the part this view counts it under.
_PART_OF_CLASS: dict[str, str] = {
    PROGRESSING: ADVANCING,
    IDLE_CLASS: IDLE,
    STRANDED: STRANDED_PART,
}


def _since(stamp: Any, moment: datetime) -> float | None:
    """The seconds between one recorded instant and now, or ``None``."""
    parsed = parse_utc(stamp)
    if parsed is None:
        return None
    return round(max(0.0, (moment - parsed).total_seconds()), 3)


def _waited_seconds(pointer: Mapping[str, Any], moment: datetime) -> float | None:
    """The wait so far, measured from the request's own arrival stamp."""
    return _since(pointer.get("queued_at"), moment)


def wait_part_of(pointer: Mapping[str, Any]) -> str:
    """The cause one waiting request waits for, from its own recorded class.

    A request waiting only for a lane slot carries no upstream class, so it is
    counted as a slot wait. A parked request is counted as held: its hold lifts
    the queue or the clock, not a free lane, so a slot count would claim the
    lane is refusing work it has never been offered. A request waiting on refs
    is counted under the class the admission pass already stamped on it; the
    class is never recomputed here. A request whose refs wait but whose class
    has not yet been stamped falls back to its phase, where a blocked upstream
    can never land.
    """
    phase = str(pointer.get("phase") or "")
    if phase == HELD_PHASE:
        return HELD
    if phase not in WAITING_UPSTREAM_PHASES:
        return SLOT
    stamped = str(pointer.get("wait_class") or "")
    part = _PART_OF_CLASS.get(stamped)
    if part is not None:
        return part
    return STRANDED_PART if phase == BLOCKED_UPSTREAM_PHASE else ADVANCING


def _upstream_plans(waits: Sequence[str]) -> list[str]:
    """The plan a request's upstream refs belong to, one per waiting ref."""
    plans: list[str] = []
    for ref in waits:
        name = str(ref).split("#", 1)[0].strip()
        if name:
            plans.append(name)
    return plans


def _unbuilt_of(
    pointer: Mapping[str, Any], live: Sequence[Mapping[str, Any]]
) -> list[str]:
    """The sections one request waits on that nobody has taken.

    Read from the request's own record, which the admission pass writes when it
    reads the wait, so this view pays no plan read. A section that has been
    queued since that pass is checked against the live set here, so the fault
    clears as soon as the work is taken rather than on the next pass.
    """
    recorded = [str(ref) for ref in pointer.get("upstream_unbuilt") or ()]
    if not recorded:
        return []
    return stranded_wait.sections_still_unbuilt(
        recorded,
        project=str(pointer.get("project") or ""),
        live=live,
    )


def _idle_upstream(
    members: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[str]]:
    """The sections nobody has taken and the plans they belong to.

    A request the admission pass has read carries the sections still unbuilt,
    and its plan names come from those sections, so a landed section cannot be
    named. A request the pass has not read yet carries only its own wait list,
    which is read as before rather than dropped.
    """
    sections: list[str] = []
    plans: list[str] = []
    for row in members:
        unbuilt = [str(ref) for ref in row.get("unbuilt") or () if str(ref)]
        if unbuilt:
            sections.extend(unbuilt)
            plans.extend(_upstream_plans(unbuilt))
        else:
            plans.extend(_upstream_plans(row.get("waits") or ()))
    return sorted(set(sections)), sorted(set(plans))


def _wait_summary(
    rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """The waiting count in its four parts, with each part's oldest wait.

    Each part is read from the rows' own recorded class, so a request that
    moves between classes moves between parts with no other input. The idle
    part also names the upstream plans nothing is building toward, which is what
    the pane draws a fault from.
    """
    summary: list[dict[str, Any]] = []
    for part in WAIT_PARTS_IN_ORDER:
        members = [row for row in rows if row.get("wait_part") == part]
        if not members and part in (HELD, UNRELEASED):
            continue
        ages = [
            row["waited_seconds"]
            for row in members
            if isinstance(row.get("waited_seconds"), int | float)
        ]
        entry: dict[str, Any] = {
            "part": part,
            "letter": PART_LETTERS[part],
            "count": len(members),
            "oldest_waited_seconds": max(ages) if ages else None,
        }
        if part == IDLE:
            sections, plans = _idle_upstream(members)
            entry["upstream_plans"] = plans
            entry["upstream_sections"] = sections
        summary.append(entry)
    return summary


def _running(pointers: Sequence[Mapping[str, Any]], project: str) -> int:
    """The live requests in this scope that a lane is working right now."""
    return sum(
        1
        for pointer in pointers
        if (not project or str(pointer.get("project") or "") == project)
        and str(pointer.get("phase") or "") in RUNNING_PHASES
    )


#: The holds that name a request's own turn in the queue rather than a cause
#: outside it: the lane's slot it has not reached, and an earlier ranked
#: request ahead of it over a path a merge cannot reconcile. A row under one of
#: these keeps the fair-share ordering that placed it, because waiting its turn
#: is exactly what that ordering describes. Every other hold stops the request
#: for a reason of its own, and its row states that reason instead.
TURN_WAITING_HOLDS: frozenset[str] = frozenset(
    {"held-for-allowance", "held-behind-earlier-request"}
)


def _hold_sentence(hold: Mapping[str, Any]) -> str:
    """A hold as a queue row states it: its kind, then the reason it names.

    A row that showed only the held-on-claim kind would hide which run holds
    the path and which path it is, so the kind leads the reason a reader needs
    to act. The obligations row composes the same sentence from its own hold
    reader, so a coordinator reading either sees one account of the hold.
    """
    verdict = str(hold.get("verdict") or "")
    reason = str(hold.get("reason") or "")
    return f"{verdict}: {reason}" if reason else verdict


def _wait_reason(phase: str, waits: Sequence[str]) -> str:
    """The wait an unplaced request is under, in its own record's terms."""
    named = ", ".join(waits) or "no ref recorded"
    if phase == BLOCKED_UPSTREAM_PHASE:
        return (
            "blocked upstream: a section this request waits on was closed "
            f"unfinished ({named})"
        )
    return f"waiting upstream: {named}"


def _hold(pointer: Mapping[str, Any]) -> dict[str, Any] | None:
    """The hold that stops the request, composed by the admission package.

    A hold that names a run — a scope refusal's holder, or the unreconciled runs
    a launch could not settle — keeps that name here, because it is the actor a
    reader is looking for when the row says what will release the request.
    """
    from reckon.crew.admission import verdicts as verdicts_module

    record = verdicts_module.queued_hold(pointer)
    verdict = str(record.get("verdict") or "")
    if not verdict:
        return None
    hold: dict[str, Any] = {
        "verdict": verdict,
        "reason": verdicts_module.hold_reason(record),
    }
    remedy = str(record.get("remedy") or "")
    if remedy:
        hold["remedy"] = remedy
    holder = record.get("holder")
    if isinstance(holder, Mapping) and holder.get("run_id"):
        hold["holder"] = dict(holder)
    runs = [str(run_id) for run_id in record.get("runs") or () if str(run_id)]
    if runs:
        hold["runs"] = runs
    return hold


def _priority(pointer: Mapping[str, Any]) -> int:
    """The points the request carries, read by the queue ordering's reader."""
    from reckon.crew.queue_order import _priority as ordering_priority

    return ordering_priority(pointer) or 0


def _node_field(pointer: Mapping[str, Any], key: str) -> str:
    """One field of the request's node record, empty when it carries none."""
    node = pointer.get("node")
    if isinstance(node, Mapping):
        return str(node.get(key) or "")
    return ""


def _launch_text(pointer: Mapping[str, Any]) -> dict[str, Any]:
    """The queued revision, section change and source of each launch field.

    Section digests use the review reader's definition, and launch authority
    uses the release path's re-derivation. Missing evidence stays unknown; an
    unreadable section must never be reported as unchanged or as a fallback
    to stored fields when release would refuse it.
    """
    from pathlib import Path

    from reckon._plan_html import section_record_id
    from reckon.crew import dispatch_batch, plan_review

    result: dict[str, Any] = {
        "plan_revision": pointer.get("plan_revision"),
        "section_changed": None,
        "launch_source": "not-applicable",
        "launch_fields": {},
    }
    node = pointer.get("node") or {}
    section = str(node.get("section") or "")
    plan = str(pointer.get("plan") or "")
    if not plan or not section:
        return result
    marks = dict(node.get("section_derived") or {})
    try:
        repo = Path(str(pointer.get("repo") or ""))
        digests = plan_review._section_digests(repo / "docs" / "plans" / f"{plan}.html")
        current = digests.get(section_record_id(section))
        if current is None:
            result["launch_source"] = "unavailable"
            result["section_error"] = "the plan declares no such section"
            return result
        recorded = (pointer.get("review_contract") or {}).get("section_digest")
        if recorded:
            result["section_changed"] = recorded != current
        values, _ = (
            dispatch_batch.rederived_section_fields(
                project=str(pointer.get("project") or ""),
                plan=plan,
                section=section,
                repo_root=repo,
                marked=marks,
                stored=node,
            )
            if marks
            else ({}, {})
        )
    except (OSError, ValueError, dispatch_batch.BatchEntryRefusedError) as exc:
        result["launch_source"] = "unavailable"
        result["section_error"] = str(exc)
        return result
    fields = (*dispatch_batch.SECTION_SUPPLIED_NODE_FIELDS, "estimated_hours")
    result["launch_fields"] = {
        name: "current-section" if name in values else "stored-fields"
        for name in fields
    }
    sources = set(result["launch_fields"].values())
    result["launch_source"] = sources.pop() if len(sources) == 1 else "mixed"
    return result


def _row(
    pointer: Mapping[str, Any],
    *,
    moment: datetime,
    placement: Mapping[str, Any],
    waits: Sequence[str],
    live: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """One waiting request as this read publishes it.

    A request admission holds for a cause of its own states that hold, because
    the ordering's fair-share word for its place describes a turn it is not
    waiting for. Otherwise the reason is the admission ordering's own word for
    a request it places, and the request's own recorded wait for one it cannot
    place, so a reader is never shown a reason this module made up.
    """
    phase = str(pointer.get("phase") or "")
    row: dict[str, Any] = {
        "run_id": str(pointer.get("run_id") or ""),
        "node": _node_field(pointer, "id"),
        "session": str(pointer.get("session") or ""),
        "project": str(pointer.get("project") or ""),
        "plan": str(pointer.get("plan") or ""),
        "section": _node_field(pointer, "section"),
        "lane": str(pointer.get("backend") or ""),
        # The width the request was queued at, so this read answers how much of
        # a plan was dispatched rather than only what is waiting.
        "dispatch_width": str(pointer.get("dispatch_width") or ""),
        "phase": phase,
        "priority": _priority(pointer),
    }
    row.update(_launch_text(pointer))
    hold = _hold(pointer)
    if hold is not None and str(hold.get("verdict") or "") not in TURN_WAITING_HOLDS:
        # A hold of its own is the request's next step, and the fair-share
        # ordering that placed it says nothing about it. The row states the
        # hold instead, and counts the request in the held part rather than as
        # a lane slot it is not waiting for. The actor that lifts the hold is
        # named beside it; a hold naming none is counted as unreleased, because
        # a hold nothing will lift is not an ordinary hold.
        from reckon.crew.admission import releaser as releaser_module

        releaser = releaser_module.releaser_of(pointer, hold, live=live)
        if releaser is None:
            row["wait_part"] = UNRELEASED
            row["unreleased"] = True
            row["reason"] = (
                f"{_hold_sentence(hold)}; {releaser_module.unreleased_reason(pointer)}"
            )
        else:
            row["wait_part"] = HELD
            row["releaser"] = releaser
            row["reason"] = _hold_sentence(hold)
    elif phase == HELD_PHASE:
        # A parked request whose record composes no hold is still the placing
        # session's to release, so it names that session; one naming none is
        # unreleased rather than a hold that will lift.
        from reckon.crew.admission import releaser as releaser_module

        releaser = releaser_module.parked_releaser(pointer, live)
        if releaser is None:
            row["wait_part"] = UNRELEASED
            row["unreleased"] = True
            row["reason"] = releaser_module.unreleased_reason(pointer)
        else:
            row["wait_part"] = HELD
            row["releaser"] = releaser
            row["reason"] = "held: no hold record names a cause"
    else:
        row["wait_part"] = wait_part_of(pointer)
        row["reason"] = str(placement.get("reason") or "") or _wait_reason(phase, waits)
    position = placement.get("position")
    if position is not None:
        row["position"] = int(position)
    row["waited_seconds"] = _waited_seconds(pointer, moment)
    unbuilt = _unbuilt_of(pointer, live)
    if unbuilt:
        row["unbuilt"] = unbuilt
    if hold is not None:
        row["hold"] = hold
    if waits:
        row["waits"] = list(waits)
    return row


def _sessions(
    names: Sequence[str],
    *,
    pointers: Sequence[Mapping[str, Any]],
    budget: int | None,
) -> list[dict[str, Any]]:
    """Each session's budget beside the points it holds and the points free.

    The figures are the ones a submission is judged against: a session's points
    are counted across every project, because they are the same points wherever
    it placed them, while the budget is the one the named project declares.
    """
    rows: list[dict[str, Any]] = []
    for name in sorted({str(named) for named in names}):
        in_use, holders = runs.session_priority_in_use(name, live=pointers)
        row: dict[str, Any] = {
            "session": name,
            "budget": budget,
            "in_use": in_use,
            "free": None if budget is None else budget - in_use,
            "holders": [
                {"run_id": str(holder.get("run_id") or ""), "priority": int(points)}
                for points, holder in (
                    (holder.get("priority") or 0, holder) for holder in holders
                )
            ],
        }
        rows.append(row)
    return rows


def _promotions(project: str, session: str, *, moment: datetime) -> dict[str, Any]:
    """The promotion queue's waiting rows, filtered and placed by the drain.

    A promotion drains in the order the drain's own report computes, so the
    place beside a row is the place it holds there rather than a second order.
    """
    from reckon.crew.promotion_requests import promotion_queue_report

    report = promotion_queue_report(now=moment)
    rows: list[dict[str, Any]] = []
    for waiting in report["requests"]:
        if project and str(waiting.get("project", "")) != project:
            continue
        if session and str(waiting.get("session") or "") != session:
            continue
        rows.append(
            {
                "run_id": str(waiting.get("run_id") or ""),
                "session": str(waiting.get("session") or ""),
                "project": str(waiting.get("project") or ""),
                "position": int(waiting["position"]),
                "reason": str(waiting.get("reason") or ""),
                "waited_seconds": _since(waiting.get("requested_at"), moment),
            }
        )
    return {
        "waiting": len(rows),
        "requests": rows,
        "fleet": {
            "waiting": int(report["waiting"]),
            "running": int(report["running"]),
            "parked": int(report["parked"]),
            "oldest_wait_seconds": report["oldest_wait_seconds"],
        },
    }


def queue_view(
    project: str,
    *,
    session: str | None = None,
    now: datetime | None = None,
    checkout_path: str | None = None,
    dispatch_width: str | None = None,
) -> dict[str, Any]:
    """Where the queue's work stands, for one project and optionally one session.

    Every waiting request of the project is listed in the order admission
    launches by, with the reason the ordering records for its place, the wait it
    has served, and the hold that stops it. The fleet's waiting places are read
    whole and the project's rows keep the place they hold in that one order,
    because a pass ranks every project's requests against each other; a
    project-scoped read therefore shows the places its own requests hold rather
    than renumbering them behind rows it filtered out.
    """
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now must have a timezone")
    from reckon.crew.queue_admission import queued_placements, section_waits_for
    from reckon.crew.recovery_review_delivery import _is_review_run
    from reckon.crew.removals import removals as project_removals

    removed = [
        dict(record)
        for _, sections in sorted(project_removals(project).items())
        for _, record in sorted(sections.items())
        if not session or record.get("session") == session
    ]

    pointers = runs.list_live()
    from reckon.crew.obligations import set_aside_obligations

    set_aside = [
        row
        for row in set_aside_obligations(project, pointers=pointers, now=moment)
        if not session or row["session"] == session
    ]
    aside_ids = {row["run_id"] for row in set_aside}
    placements = queued_placements(pointers, now=moment)
    rows: list[dict[str, Any]] = []
    reviews: list[dict[str, Any]] = []
    for pointer in pointers:
        phase = str(pointer.get("phase") or "")
        if phase not in WAITING_PHASES or str(pointer.get("run_id") or "") in aside_ids:
            continue
        if project and str(pointer.get("project") or "") != project:
            continue
        if session and str(pointer.get("session") or "") != session:
            continue
        if dispatch_width and str(pointer.get("dispatch_width") or "") != (
            dispatch_width
        ):
            continue
        row = _row(
            pointer,
            moment=moment,
            placement=placements.get(str(pointer.get("run_id") or "")) or {},
            waits=section_waits_for(pointer),
            live=pointers,
        )
        rows.append(row)
        if _is_review_run(pointer):
            reviews.append(dict(row))
    placed = [row for row in rows if "position" in row]
    placed.sort(key=lambda row: row["position"])
    unplaced = [row for row in rows if "position" not in row]
    unplaced.sort(key=lambda row: -(row["waited_seconds"] or 0.0))
    requests = placed + unplaced
    reviews.sort(key=lambda row: (row.get("position", len(rows) + 1), row["run_id"]))
    named = {row["session"] for row in rows}
    if session:
        named.add(session)
    from reckon import flight as flight_module

    config = flight_module.resolve(project, checkout_path=checkout_path).config
    budget = flight_module.queue_priority_budget(config)
    promotions = _promotions(project, session or "", moment=moment)
    waiting_by_cause = _wait_summary(requests)
    running = _running(pointers, project)
    # The fault is a fact about this read, so it is decided here and published
    # beside the counts; a surface that draws it formats this verdict and does
    # not re-derive it from the parts. It stands when no lane is working and
    # requests are waiting on work nobody is building.
    idle = next((entry for entry in waiting_by_cause if entry["part"] == IDLE), None)
    fault = (
        None
        if running or not idle or not idle["count"]
        else {
            "waits": idle["count"],
            "upstream_plans": idle["upstream_plans"],
            "unbuilt_sections": idle["upstream_sections"],
        }
    )
    document: dict[str, Any] = {
        "ok": True,
        "view": "queue",
        "project": project,
        "session": session,
        "generated_at": moment.isoformat(),
        "requests": requests,
        "removals": removed,
        "reviews": reviews,
        "sessions": _sessions(named, pointers=pointers, budget=budget),
        "promotions": promotions,
        "set_aside": set_aside,
        "running": running,
        "fault": fault,
        "counts": {
            "requests": len(requests),
            "removals": len(removed),
            "reviews": len(reviews),
            "promotions": promotions["waiting"],
            "set_aside": len(set_aside),
            "waiting_by_cause": waiting_by_cause,
        },
    }
    # The pane's row is rendered from this document rather than composed again
    # by each surface that draws it, so every reader shows the split and the
    # fault this read published.
    document["pane"] = ticker_module.queue_pane_row(document)
    return document
