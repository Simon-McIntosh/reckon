"""Raise a lost session's implement work as one decision for the lead.

A session nothing has heard for the flight threshold is lost. Its reviews are
retired by the pass that finds them, because nothing composes a review under a
session that is gone. Implement work is different: no reflex composes it again,
so dropping it would lose the work silently. It is raised instead -- one open
decision per lost session, listing every record the session still owns with the
project, plan, section, phase and age, and the work each one holds back.

The decision is written once and updated in place as the list changes; a pass
that finds the same list writes nothing. It is answered per record: adopt moves
a record's ownership to a live session, retire removes a request with a discard
record or records a run's disposition without promoting it. Until it is
answered, the session's implement requests launch nothing and its landing groups
are skipped, without a refusal being recorded against any of them on each pass.

A record the classifier already reads as promoted needs no answer: its pointer
is retired by the pass, with the reason recorded, and it is left out of the
decision.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon.node_exclusive_lock import exclusive_lock

from . import runs
from .run_paths import crew_home
from .runs import parse_utc

#: The two answers a decision takes per record.
ADOPT = "adopt"
RETIRE = "retire"
ACTIONS: tuple[str, ...] = (ADOPT, RETIRE)

#: The field that marks a decision as raised for a lost session.
SESSION_FIELD = "lost_session"

#: The decision's own option list, so the view can render it like any other.
OPTIONS = [
    {"value": ADOPT, "label": "Adopt into a live session"},
    {"value": RETIRE, "label": "Retire the work"},
]

#: Roles whose records a lost session owns but which the review rule retires.
REVIEW_ROLE = "review"

#: Phases a lost session's record may be in and still be raised.
RAISED_PHASES = (
    "queued",
    "awaiting-upstream",
    "blocked-upstream",
    "held",
    "blocked",
    "complete",
    "scoring",
    "promotable",
    "launch-failed",
    "started",
    "working",
    "stopped",
    "interrupted",
)


def decision_id(session: str) -> str:
    """A stable decision identity for one lost session.

    The identity is derived from the session so a pass that raises the same
    session's work again updates the same record instead of writing a second.
    The identity grammar admits lowercase letters, digits and hyphens only.
    """
    slug = re.sub(r"[^a-z0-9-]+", "-", str(session).lower()).strip("-")
    return f"lost-session-{slug or 'unknown'}"


def _decisions_dir() -> Path:
    return crew_home() / "decisions"


def decision_path(session: str) -> Path:
    """The store's own path for one session's raised decision."""
    from .lead_decisions import decision_path as store_decision_path

    return store_decision_path(decision_id(session))


def _read(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _is_open(record: Mapping[str, Any]) -> bool:
    """A raised decision is open until it carries a choice."""
    return bool(record.get(SESSION_FIELD)) and not str(record.get("choice") or "")


def open_decisions() -> list[dict[str, Any]]:
    """Every raised decision that has not been answered, newest name last."""
    found: list[dict[str, Any]] = []
    directory = _decisions_dir()
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob("*.json")):
        record = _read(path)
        if record is not None and _is_open(record):
            found.append(record)
    return found


def sessions_with_open_decision() -> set[str]:
    """The lost sessions whose implement work is still awaiting an answer."""
    return {
        str(record.get(SESSION_FIELD) or "")
        for record in open_decisions()
        if record.get(SESSION_FIELD) and record.get("records") != []
    }


def refresh_orphaned_refusals(
    project: str,
    items: Sequence[Mapping[str, Any]],
    *,
    moment: datetime,
    run_ids: set[str] | None = None,
) -> None:
    """Refresh refusal rows without putting the session's other work on hold.

    A view refresh replaces this project's rows. A refusal writer replaces only
    the request it just recorded. Rows from other projects and implement work
    already raised for the session are preserved in either case. Discovery can
    be concurrent; each session's merge reads its record again under its lock.
    """
    from .lead_decisions import close_decision_at, record_decision_at

    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        session = str(item.get("ended_session") or "")
        grouped.setdefault(session, []).append({**item, "project": project})
    existing = {str(record[SESSION_FIELD]): record for record in open_decisions()}
    affected = set(grouped) | {
        session
        for session, record in existing.items()
        if any(
            row.get("project") == project
            for row in record.get("orphaned_refusals") or ()
        )
    }
    for session in sorted(affected):
        path = decision_path(session)
        with exclusive_lock(path.with_suffix(".lock")):
            previous = _read(path)
            if previous is not None and not _is_open(previous):
                previous = None
            kept = [
                row
                for row in (previous or {}).get("orphaned_refusals") or ()
                if row.get("project") != project
                or (run_ids is not None and row.get("run_id") not in run_ids)
            ]
            refusals = sorted(
                kept + grouped.get(session, []), key=lambda row: row["run_id"]
            )
            if previous is None:
                if not refusals:
                    continue
                first = refusals[0]
                record = {
                    "project": project,
                    "session": session,
                    "plan": first["plan"],
                    "section": first["section"],
                    "question": f"Session {session!r} has ended and left refused requests with no live project dispatcher. Adopt or retire them.",
                    "context": "Each refusal carries its recorded reason and remedy. Other landings remain eligible until the session is judged lost.",
                    "options": list(OPTIONS),
                    "recommended": RETIRE,
                    SESSION_FIELD: session,
                    "records": [],
                    "answers": {},
                    "choice": "",
                    "held_requests": [],
                    "held_runs": [],
                    "held_sections": [],
                }
            else:
                record = dict(previous)

            def stable(rows):
                return [
                    {key: value for key, value in row.items() if key != "age_seconds"}
                    for row in rows
                ]

            if previous is not None and stable(
                previous.get("orphaned_refusals") or []
            ) == stable(refusals):
                continue
            record.update(orphaned_refusals=refusals, modified=moment.isoformat())
            if not refusals and not record.get("records"):
                record.update(
                    choice="withdrawn",
                    answered_at=moment.isoformat(),
                    outcome="Live project dispatchers now own the refusals, or the requests no longer stand.",
                )
                close_decision_at(record, decision_id=decision_id(session))
            else:
                record_decision_at(
                    record,
                    decision_id=decision_id(session),
                    recorded_at=(previous or {}).get("recorded_at"),
                )


def record_orphaned_refusal(pointer: Mapping[str, Any], *, moment: datetime) -> None:
    """Raise a newly recorded refusal without waiting for an obligations read."""
    from . import harness_sessions, obligations, recovery_classification
    from .directory import dispatching_sessions

    project = str(pointer.get("project") or "")
    session = str(pointer.get("session") or "")
    if pointer.get("phase") != "queued" or session not in harness_sessions.ended(
        {session}
    ):
        return
    refusal = recovery_classification._queued_failure_remedy(pointer)
    plan, section = _identity(pointer)
    row = {
        **pointer,
        "node": str((pointer.get("node") or {}).get("id") or ""),
        "plan": plan,
        "section": section,
        "classification": "queued",
        "session_refusal": refusal,
    }
    contract = obligations._queued_contract_refusal(pointer, row)
    if not refusal and not contract:
        return
    sessions = dispatching_sessions(project, runs.list_live(project=project))
    live = obligations._session_reachability(sessions)
    item = obligations._orphaned_refusal_item(
        {**row, "contract_refusal": contract}, now=moment
    )
    refresh_orphaned_refusals(
        project,
        [] if any(value is True for value in live.values()) else [item],
        moment=moment,
        run_ids={str(pointer["run_id"])},
    )


def _role(pointer: Mapping[str, Any]) -> str:
    node = pointer.get("node") or {}
    return str(pointer.get("role") or node.get("role") or "")


def _already_promoted(pointer: Mapping[str, Any]) -> bool:
    """A pointer the classifier already reads as promoted or landed elsewhere."""
    phase = str(pointer.get("phase") or "")
    if phase in {"promoted", "landed"}:
        return True
    if pointer.get("promoted_at"):
        return True
    return str(pointer.get("promotion_status") or "") in {"promoted", "landed"}


def _age_hours(pointer: Mapping[str, Any], moment: datetime) -> float | None:
    created = parse_utc(pointer.get("created_at") or pointer.get("queued_at"))
    if created is None:
        return None
    return round(max(0.0, (moment - created).total_seconds()) / 3600.0, 2)


def _identity(pointer: Mapping[str, Any]) -> tuple[str, str]:
    """The plan and section a request names, resolved by the decisions store."""
    from .lead_decisions import request_identity

    return request_identity(pointer)


def _holds_back(pointer: Mapping[str, Any]) -> str:
    """What one record is holding back, in the terms the lead needs to decide."""
    phase = str(pointer.get("phase") or "")
    if phase in {"queued", "held", "launch-failed"}:
        return "a place in the queue that never launches under a lost session"
    if phase in {"awaiting-upstream", "blocked-upstream"}:
        detail = str(pointer.get("wait_detail") or "").strip()
        return "its section, which it waits on" + (f" ({detail})" if detail else "")
    if phase in {"blocked", "stopped", "interrupted", "started", "working"}:
        return "its section, which it can no longer finish"
    if phase in {"complete", "scoring", "promotable"}:
        return "a promotion nobody will request, and any review it owes"
    return "its section"


def _row(pointer: Mapping[str, Any], moment: datetime) -> dict[str, Any]:
    plan, section = _identity(pointer)
    return {
        "run_id": str(pointer.get("run_id") or ""),
        "project": str(pointer.get("project") or ""),
        "plan": plan,
        "section": section,
        "phase": str(pointer.get("phase") or ""),
        "age_hours": _age_hours(pointer, moment),
        "holds_back": _holds_back(pointer),
    }


def _discard(run_id: str, *, reason: str, fields: Mapping[str, Any]) -> str:
    """Discard one pointer through the shared departure path, keeping the reason."""
    from . import recovery_review_dispatch

    return recovery_review_dispatch._discard_stranded_review(
        run_id, reason=reason, fields=dict(fields)
    )


def _retire_promoted(pointer: Mapping[str, Any], *, moment: datetime) -> str:
    """Retire an already-promoted pointer of a lost session, with the reason."""
    run_id = str(pointer.get("run_id") or "")
    session = str(pointer.get("session") or "")
    reason = (
        f"retired by the lost-session pass: session {session!r} is lost and this "
        "pointer is already promoted, so it holds nothing for the lead to answer"
    )
    _discard(
        run_id,
        reason=reason,
        fields={
            SESSION_FIELD: session,
            "retired_reason": "already-promoted",
            "retired_at": moment.isoformat(),
        },
    )
    return run_id


def _signature(records: Iterable[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
    """The list of records without their moving age, for change detection."""
    return sorted(
        (
            record.get("run_id"),
            record.get("project"),
            record.get("plan"),
            record.get("section"),
            record.get("phase"),
            record.get("holds_back"),
        )
        for record in records
    )


def _group(live: Iterable[Mapping[str, Any]], session: str) -> list[Mapping[str, Any]]:
    return [pointer for pointer in live if str(pointer.get("session") or "") == session]


#: The choice a void decision is closed with, distinct from a lead's answer.
VOID_CHOICE = "void"


def close_void_service_decision(moment: datetime | None = None) -> str:
    """Close a decision raised for the admission service's session, if open.

    The service's session cannot be lost, so a decision raised for it asks the
    lead to adopt or retire work the service exists to launch. Left open, it
    keeps the service's runs out of the landing pass, which reads open
    decisions from the store. It is closed with no answer: nothing is adopted
    or retired, and the record states why it was void. Returns the closed
    decision id, or the empty string when there was nothing open.
    """
    from .admission.queueing import SERVICE_SESSION
    from .lead_decisions import close_decision_at

    record_id = decision_id(SERVICE_SESSION)
    record = _read(_decisions_dir() / f"{record_id}.json")
    if record is None or not _is_open(record):
        return ""
    now = datetime.now(tz=UTC) if moment is None else moment
    close_decision_at(
        {
            **record,
            "choice": VOID_CHOICE,
            "answered_by": SERVICE_SESSION,
            "answered_at": now.isoformat(),
            "modified": now.isoformat(),
            "void_reason": (
                "the admission service's session is never lost, so this "
                "decision held work nobody needed to adopt or retire"
            ),
        },
        decision_id=record_id,
    )
    return record_id


def _stalled_work_dir() -> Path:
    return crew_home() / "stalled-obligations"


def stalled_work(project: str, *, parked: bool = False) -> list[dict[str, Any]]:
    """The station's unanswered sets, with parked duties available to the queue."""
    records = []
    for path in sorted(_stalled_work_dir().glob("*.json")):
        record = _read(path)
        if not record or record.get("project") != project:
            continue
        if parked:
            for index, route in enumerate(record.get("routes", ())):
                if route["status"] != "parked":
                    continue
                from . import obligation_snapshot, obligations

                state = obligation_snapshot.fleet_state(project)
                with obligations.live_pointer_snapshot(
                    project, pointers=state.pointers.values()
                ):
                    source = obligation_snapshot._payload_for_state(
                        state,
                        record["session"],
                        ignored_lost_decisions=frozenset({f"{record['id']}:{index}"}),
                    )["obligations"]
                identities = {_duty_identity(item) for item in route["obligations"]}
                records.extend(
                    {
                        **item,
                        "session": record["session"],
                        "reason": route["reason"],
                        "source_reason": item.get("reason", ""),
                        "status": "parked",
                    }
                    for item in source
                    if _duty_identity(item) in identities
                )
        else:
            records.append(record)
    return records


def _apply_stalled_adoptions(record: Mapping[str, Any]) -> None:
    """Complete pointer transfers after their durable routing record exists."""
    session = str(record["session"])
    for route in record.get("routes", ()):
        if route["status"] != "adopted":
            continue
        for item in route["obligations"]:
            run_id = str(item.get("run_id") or "")
            if run_id and runs.pointer_path(run_id).is_file():

                def adopt(
                    current: dict[str, Any], _to: str = route["session"]
                ) -> dict[str, Any]:
                    if current.get("session") == session:
                        current["session"] = _to
                        current["adopted_from"] = session
                    return current

                runs._mutate_pointer(run_id, adopt)


def record_stalled_session_work(
    payload: Mapping[str, Any], *, state: Mapping[str, Any], moment: datetime
) -> str:
    """Record an unanswered set once and route unreachable work within its plan."""
    import hashlib

    from reckon import _store

    from . import obligations

    project, session = str(payload["project"]), str(payload["session"])
    identity = hashlib.sha256(
        json.dumps([project, session, state["set_digest"]]).encode()
    ).hexdigest()
    path = _stalled_work_dir() / f"{identity}.json"
    with exclusive_lock(path.with_suffix(".lock")):
        existing = _read(path)
        if existing and not (
            existing["classification"] == "silent"
            and state["classification"] == "unreachable"
        ):
            _apply_stalled_adoptions(existing)
            return identity
        items = [dict(item) for item in payload.get("obligations") or ()]
        routes = []
        coordinators = (
            obligations._plan_coordinator_sessions(project, live_only=True)
            if state["classification"] == "unreachable"
            else {}
        )
        for item in items:
            if state["classification"] != "unreachable":
                continue
            run_id = str(item.get("run_id") or "")
            try:
                pointer = runs.read_pointer(run_id) if run_id else {}
            except runs.CrewError:
                if runs.pointer_path(run_id).exists():
                    raise
                pointer = {}
            plan = str(item.get("plan") or _identity(pointer)[0]).split("#", 1)[0]
            coordinator = coordinators.get(plan, "")
            if coordinator == session:
                coordinator = ""
            reason = (
                f"session {session!r} is unreachable; adopted by plan coordinator {coordinator!r}"
                if coordinator
                else f"session {session!r} is unreachable and plan {plan or 'unplanned'!r} has no live coordinator"
            )
            routes.append(
                {
                    "obligations": [item],
                    "session": coordinator,
                    "status": "adopted" if coordinator else "parked",
                    "reason": reason,
                }
            )
        record = {
            "id": identity,
            "project": project,
            "session": session,
            "classification": state["classification"],
            "set_digest": state["set_digest"],
            "recorded_at": existing["recorded_at"] if existing else moment.isoformat(),
            "obligations": items,
            "routes": routes,
        }
        _store.write_json_atomically(path, record)
        _apply_stalled_adoptions(record)
    return identity


def raise_lost_session_work(
    live: Sequence[Mapping[str, Any]],
    *,
    answers: Iterable[Mapping[str, Any]],
    moment: datetime | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record or update one open decision per lost session's implement work.

    ``answers`` is the lost-session read the pass already took, one dict per
    session. Only a session read lost is raised. A review request of a lost
    session is left to the review rule; an already-promoted pointer is retired
    here, with the reason recorded; a request the pass retired as stranded is
    already absent from ``live`` and is not listed.

    Returns the decision ids written this pass, those already open and
    unchanged, the sessions whose decision is open (so the pass can suppress
    their launches), the promoted pointers it retired, and decision failures
    per affected run. A failed write keeps that session's requests suppressed
    while the pass continues raising other sessions' decisions.
    """
    now = datetime.now(tz=UTC) if moment is None else moment
    voided = close_void_service_decision(now)
    lost = {
        str(answer.get("session") or ""): answer
        for answer in answers
        if answer.get("lost") and str(answer.get("session") or "")
    }
    written: list[str] = []
    unchanged: list[str] = []
    retired: list[str] = []
    raised_sessions: list[str] = []
    errors: list[dict[str, Any]] = []
    for session, answer in sorted(lost.items()):
        rows: list[dict[str, Any]] = []
        rows_discarded: list[str] = []
        for pointer in _group(live, session):
            phase = str(pointer.get("phase") or "")
            if phase == "retired":
                continue
            run_id = str(pointer.get("run_id") or "")
            recorded = {
                str(item.get("run_id") or "")
                for record in stalled_work(str(pointer.get("project") or ""))
                if record["session"] == session
                for item in record["obligations"]
            }
            if run_id in recorded:
                continue
            if not run_id or not runs.pointer_path(run_id).is_file():
                continue
            if _role(pointer) == REVIEW_ROLE:
                continue
            if _already_promoted(pointer):
                retired_id = _retire_promoted(pointer, moment=now)
                if retired_id:
                    retired.append(retired_id)
                    rows_discarded.append(retired_id)
                continue
            if phase not in RAISED_PHASES:
                continue
            rows.append(_row(pointer, now))
        if not rows:
            continue
        raised_sessions.append(session)
        path = decision_path(session)
        existing = _read(path)
        rows.sort(key=lambda row: row["run_id"])
        if existing is not None and _is_open(existing):
            # Age moves continuously, so it is not part of the identity of the
            # list: a decision whose records are the same ones is not rewritten
            # just because a later pass reads an older age. It is refreshed when
            # the list itself changes.
            if _signature(existing.get("records") or ()) == _signature(rows):
                unchanged.append(str(existing.get("id") or decision_id(session)))
                continue
            record = {
                **existing,
                "records": rows,
                "held_requests": [row["run_id"] for row in rows],
                "held_sections": sorted(
                    {row["section"] for row in rows if row["section"]}
                ),
                "last_heard_at": answer.get("last_heard_at"),
                "lost_since": answer.get("lost_since"),
                "question": f"Session {session!r} is lost. Adopt each record into a live session, or retire it.",
                "modified": now.isoformat(),
            }
            recorded_at = existing.get("recorded_at")
        else:
            first = rows[0]
            record = {
                "source": "crew",
                "project": first["project"],
                "session": session,
                "plan": first["plan"],
                "section": first["section"],
                "question": (
                    f"Session {session!r} was last heard at "
                    f"{answer.get('last_heard_at')}, longer ago than "
                    "lost_session.after_hours. Its implement work is left with "
                    "nobody to answer it. Adopt each record into a live session, "
                    "or retire it."
                ),
                "context": (
                    "A dropped review is composed again by the reflex under a "
                    "live session; nothing composes a dropped implement request "
                    "again, so dropping it would lose the work silently."
                ),
                "options": list(OPTIONS),
                "recommended": RETIRE,
                "recommended_by": session,
                "recommendation_source": "unknown",
                "risk": "the work is lost if retired without adoption",
                "lead_action": (
                    "answer each record: adopt names a live session, retire "
                    "removes the request or records the run's disposition"
                ),
                "choice": "",
                "modified": now.isoformat(),
                SESSION_FIELD: session,
                "last_heard_at": answer.get("last_heard_at"),
                "lost_since": answer.get("lost_since"),
                "records": rows,
                "held_requests": [row["run_id"] for row in rows],
                "held_runs": [],
                "held_sections": sorted(
                    {row["section"] for row in rows if row["section"]}
                ),
                "answers": {},
                "obligation_dispositions": _obligation_dispositions(existing),
            }
            recorded_at = None
        from .lead_decisions import record_decision_at

        try:
            stored = record_decision_at(
                record, decision_id=decision_id(session), recorded_at=recorded_at
            )
        except Exception as exc:  # noqa: BLE001 - return each session's failure to admission.
            # Decision storage validates projects and can fail independently
            # of admission. Preserve the cause for the pass's verdict log.
            errors.extend(
                {
                    "run_id": row["run_id"],
                    "project": row["project"],
                    "session": session,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
                for row in rows
            )
            continue
        written.append(str(stored["id"]))
    return {
        "written": written,
        "unchanged": unchanged,
        "sessions": raised_sessions,
        "retired": retired,
        "voided": [voided] if voided else [],
        "errors": errors,
    }


#: The three forms an answer arrives in, named in a refusal.
ANSWER_FORMS = (
    "an inline JSON object, a readable file holding one, or - for standard input"
)


def read_answers(source: str, *, stream: Any = None) -> Any:
    """Read an answer set from an inline object, a readable file or stdin.

    ``-`` reads ``stream``, which the caller points at the standard input
    stream. A value that parses as a JSON object is taken inline; otherwise it
    must name a readable file. A value that is neither is refused with the
    accepted forms named, because a mistyped answer otherwise surfaces as a
    missing file and hides the form that was meant.
    """
    text = str(source or "").strip()
    if text == "-":
        if stream is None:
            raise ValueError(
                f"a decision answer is {ANSWER_FORMS}; no input stream was given"
            )
        return json.load(stream)
    try:
        inline = json.loads(text)
    except ValueError:
        inline = None
    if isinstance(inline, dict):
        return inline
    path = Path(text).expanduser()
    try:
        body = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(
            f"a decision answer is {ANSWER_FORMS}; {text!r} is none of those"
        ) from exc
    return json.loads(body)


def _answer_entries(answers: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(answers, Mapping):
        raise TypeError("answers must be an object keyed by run id")
    normalised: dict[str, dict[str, Any]] = {}
    for run_id, item in answers.items():
        if not isinstance(item, Mapping):
            raise TypeError(f"answer for {run_id!r} must be an object")
        action = str(item.get("action") or "").strip()
        if action not in ACTIONS:
            raise ValueError(f"answer for {run_id!r} names no action in {ACTIONS}")
        entry: dict[str, Any] = {"action": action}
        if action == ADOPT:
            adopter = str(item.get("session") or "").strip()
            if not adopter:
                raise ValueError(f"adopt for {run_id!r} must name a live session")
            entry["session"] = adopter
        normalised[str(run_id)] = entry
    return normalised


def _refuse_unlive_adopters(entries: Mapping[str, Mapping[str, Any]]) -> None:
    """An adopt names a session a live process must carry, or it is refused.

    Adopting into a session nothing carries would move a record from a lost
    session to another lost one, which is the very state the decision exists to
    resolve. The reading is the process table's own, so a name that merely
    looks like a session cannot take ownership of anybody's work.
    """
    adopters = sorted(
        {
            str(entry.get("session") or "")
            for entry in entries.values()
            if entry and entry.get("action") == ADOPT
        }
    )
    if not adopters:
        return
    from . import lost_sessions

    live = lost_sessions.live_process_sessions(adopters)
    for adopter in adopters:
        if adopter not in live:
            raise ValueError(
                f"adopt names session {adopter!r}, which no live process carries"
            )


def answer_decision(
    record_id: str,
    answers: Mapping[str, Any],
    *,
    answered_by: str = "",
    moment: datetime | None = None,
) -> dict[str, Any]:
    """Answer a raised decision per record: adopt or retire each one.

    An adopt moves the record's ownership to the named live session, so that
    session's view lists the run and the lost session's does not; an adopt
    naming a session no live process carries is refused. A retire removes a
    request with a discard record and records a run's disposition without
    promoting it. A pointerless duty captured by an escalation is answered in
    the decision itself; its current source supplies the adopted duty. Other
    missing pointers are refused before anything is written. The closed record
    carries the answers and is the authority for those duties' disposition.
    """
    now = datetime.now(tz=UTC) if moment is None else moment
    path = _decisions_dir() / f"{record_id}.json"
    record = _read(path)
    if record is None:
        raise ValueError(f"no decision {record_id!r}")
    if not _is_open(record):
        raise ValueError(f"decision {record_id!r} is already answered")
    entries = _answer_entries(answers)
    session = str(record.get(SESSION_FIELD) or "")
    # Validate every answer before writing any of them, so a refused answer
    # leaves every pointer and the decision record exactly as they were found.
    _refuse_unlive_adopters(entries)
    captured = {
        run_id: [
            dict(item)
            for item in record.get("obligations") or ()
            if item.get("run_id") == run_id
        ]
        for run_id in entries
        if record.get("set_digest")
        and any(row.get("run_id") == run_id for row in record.get("records") or ())
    }
    pointerless: dict[str, list[dict[str, Any]]] = {}
    for run_id in sorted(entries):
        if not runs.pointer_path(run_id).is_file():
            if not captured.get(run_id):
                raise ValueError(
                    f"no live run {run_id!r} (looked in {runs.pointer_path(run_id)})"
                )
            pointerless[run_id] = captured[run_id]
    moved: list[str] = []
    retired: list[str] = []
    for run_id, entry in sorted(entries.items()):
        if run_id in pointerless:
            (moved if entry["action"] == ADOPT else retired).append(run_id)
            continue
        if entry["action"] == ADOPT:
            adopter = entry["session"]

            def adopt(current: dict[str, Any], _to: str = adopter) -> dict[str, Any]:
                current["session"] = _to
                current["adopted_from"] = session
                return current

            runs._mutate_pointer(run_id, adopt)
            moved.append(run_id)
        else:
            reason = (
                f"retired by the lead's answer to the lost-session decision "
                f"{record_id!r}: session {session!r} is lost and nobody adopted "
                "this record"
            )
            _discard(
                run_id,
                reason=reason,
                fields={
                    SESSION_FIELD: session,
                    "retired_reason": "answered-retire",
                    "decision_id": record_id,
                    "retired_at": now.isoformat(),
                },
            )
            retired.append(run_id)
    dispositions = _obligation_dispositions(record)
    if pointerless:
        dispositions.append(
            {
                "id": f"{record_id}:{now.isoformat()}:{record['set_digest']}",
                "obligations": pointerless,
                "answers": {run_id: entries[run_id] for run_id in pointerless},
            }
        )
    closed = {
        **record,
        "answers": entries,
        "obligation_answers": pointerless,
        "obligation_dispositions": dispositions,
        "choice": "answered",
        "answered_by": answered_by,
        "answered_at": now.isoformat(),
        "modified": now.isoformat(),
    }
    from .lead_decisions import close_decision_at

    close_decision_at(closed, decision_id=record_id)
    return {
        "ok": True,
        "decision_id": record_id,
        "adopted": moved,
        "retired": retired,
    }


def _duty_identity(item: Mapping[str, Any]) -> tuple[str, ...]:
    """Identify a duty's cause independently of its rendered remedy."""
    return tuple(
        str(item.get(key) or "")
        for key in (
            "kind",
            "run_id",
            "plan",
            "reason",
            "head",
            "version",
        )
    )


def _obligation_dispositions(record: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Keep answered duties when the stable decision raises another owed set."""
    if not record:
        return []
    if record.get("obligation_dispositions"):
        return list(record["obligation_dispositions"])
    if record.get("choice") == "answered" and record.get("obligation_answers"):
        return [
            {
                "id": f"{record['id']}:{record['answered_at']}",
                "obligations": record["obligation_answers"],
                "answers": record["answers"],
            }
        ]
    return []


def resolved_obligation_items(
    project: str,
    session: str,
    items: Iterable[Mapping[str, Any]],
    *,
    ignored: frozenset[str] = frozenset(),
    source_items: Callable[[str, frozenset[str]], Iterable[Mapping[str, Any]]]
    | None = None,
) -> list[dict[str, Any]]:
    """Apply explicit answers to current pointerless duties, never snapshots.

    Reading the source view with this answer excluded lets an adopted duty end
    when its source ends. Excluding each traversed answer also bounds chained
    adoptions, including a chain that returns to a previous owner.
    Published payloads supply their source reader from the same fleet state.
    """
    from . import obligations

    result = [dict(item) for item in items]
    transferred: set[tuple[str, ...]] = set()
    records = [
        record
        for path in sorted(_decisions_dir().glob("*.json"))
        if (record := _read(path)) and record.get("project") == project
    ]
    for stalled in stalled_work(project):
        dispositions = [
            {
                "id": f"{stalled['id']}:{index}",
                "obligations": {str(item.get("run_id") or ""): [item]},
                "answers": {
                    str(item.get("run_id") or ""): {
                        "action": ADOPT if route["status"] == "adopted" else "park",
                        "session": route["session"],
                    }
                },
            }
            for index, route in enumerate(stalled.get("routes", ()))
            for item in route["obligations"]
        ]
        records.append(
            {
                **stalled,
                SESSION_FIELD: stalled["session"],
                "obligation_dispositions": dispositions,
            }
        )
    for record in records:
        source_session = str(record.get(SESSION_FIELD) or "")
        for disposition in _obligation_dispositions(record):
            if disposition["id"] in ignored:
                continue
            for run_id, captured in disposition["obligations"].items():
                identities = {_duty_identity(item) for item in captured}
                answer = disposition["answers"][run_id]
                if session == source_session:
                    if (
                        answer.get("action") == ADOPT
                        and answer.get("session") == session
                    ):
                        continue
                    transferred.update(identities)
                if answer.get("action") != ADOPT or answer.get("session") != session:
                    continue
                excluded = ignored | {str(disposition["id"])}
                source = (
                    source_items(source_session, excluded)
                    if source_items is not None
                    else obligations._obligations_view(
                        project,
                        source_session,
                        _ignored_lost_decisions=excluded,
                    )["obligations"]
                )
                result.extend(
                    dict(item) for item in source if _duty_identity(item) in identities
                )
    return [item for item in result if _duty_identity(item) not in transferred]


def _parked_work_reason(pointer: Mapping[str, Any]) -> str:
    """A parked run cannot launch or land under its unreachable owner."""
    for record in stalled_work(str(pointer.get("project") or "")):
        if record["session"] != pointer.get("session"):
            continue
        for route in record.get("routes", ()):
            if route["status"] == "parked" and any(
                item.get("run_id") == pointer.get("run_id")
                for item in route["obligations"]
            ):
                return str(route["reason"])
    return ""


def suppress_lost_session_requests(
    queued: Sequence[Mapping[str, Any]],
    *,
    sessions: Iterable[str] | None = None,
) -> tuple[list[Mapping[str, Any]], list[str]]:
    """Drop the implement requests of sessions whose decision is open.

    A request with an open decision launches nothing until the lead answers it.
    The drop is silent: no refusal is recorded against the request on each pass,
    because the decision is already the record of why it is held. Only requests
    are touched -- a run already in flight is not this pass's to stop.
    """
    open_sessions = (
        set(sessions) if sessions is not None else sessions_with_open_decision()
    )
    kept: list[Mapping[str, Any]] = []
    skipped: list[str] = []
    for pointer in queued:
        session = str(pointer.get("session") or "")
        if _parked_work_reason(pointer) or (
            session in open_sessions and _role(pointer) != REVIEW_ROLE
        ):
            skipped.append(str(pointer.get("run_id") or ""))
            continue
        kept.append(pointer)
    return kept, skipped


def skip_lost_session_landings(
    pointer: Mapping[str, Any],
    *,
    sessions: Iterable[str] | None = None,
) -> str:
    """Why a lost session's landing is skipped, or the empty string.

    A landing group containing a lost session's member is skipped as one group,
    with one reason, rather than refused on every pass: the work cannot be
    promoted by a session nobody can answer for, and the decision already names
    it.
    """
    open_sessions = (
        set(sessions) if sessions is not None else sessions_with_open_decision()
    )
    if reason := _parked_work_reason(pointer):
        return reason
    session = str(pointer.get("session") or "")
    if session and session in open_sessions:
        return (
            f"the run's session {session!r} is lost and its work waits on the "
            "lead's decision; nothing lands under it until the decision is answered"
        )
    return ""
