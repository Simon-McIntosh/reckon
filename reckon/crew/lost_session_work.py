"""Route lost implement work to its plan coordinator or set it aside.

Reviews remain the review retirement rule's responsibility. Requests without a
reachable coordinator stay visible in the queue, where a coordinator can adopt
or retire each record. Refusals of ended dispatchers are retained separately
until a live project dispatcher can answer them. Neither kind is a lead decision
and neither holds back another delivery from the same session.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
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


def work_path(session: str) -> Path:
    """The queue's durable disposition record, separate from lead decisions."""
    return crew_home() / "set-aside-work" / f"{decision_id(session)}.json"


def set_aside_work() -> list[dict[str, Any]]:
    """Open queue disposition records, never entries in the lead's store."""
    return [
        record
        for path in sorted((crew_home() / "set-aside-work").glob("*.json"))
        if (record := _read(path)) is not None and _is_open(record)
    ]


def _require_project(project: str) -> None:
    from .lead_decisions import mounted_project_docs

    if project not in mounted_project_docs():
        raise ValueError("project must name a mounted project")


def _write_work_record(record: Mapping[str, Any]) -> None:
    from reckon import _store

    _require_project(str(record.get("project") or ""))
    _store.write_json_atomically(work_path(str(record[SESSION_FIELD])), dict(record))


def _withdraw_lead_decision(session: str, *, moment: datetime) -> None:
    """Withdraw an outstanding escalation when its work reaches the queue."""
    from .lead_decisions import close_decision_at

    path = decision_path(session)
    with exclusive_lock(path.with_suffix(".lock")):
        record = _read(path)
        if record is not None and _is_open(record):
            close_decision_at(
                {
                    **record,
                    "choice": "withdrawn",
                    "answered_at": moment.isoformat(),
                    "outcome": "Work is routed to coordinators or set aside in the queue.",
                },
                decision_id=decision_id(session),
            )


def refresh_orphaned_refusals(
    project: str,
    items: Sequence[Mapping[str, Any]],
    *,
    moment: datetime,
    run_ids: set[str] | None = None,
) -> None:
    """Merge refusal rows under their session lock, without holding landings."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        session = str(item.get("ended_session") or "")
        grouped.setdefault(session, []).append({**item, "project": project})
    existing = {str(record[SESSION_FIELD]): record for record in set_aside_work()}
    affected = (
        set(grouped)
        | {
            session
            for session, record in existing.items()
            if any(
                row.get("project") == project
                for row in record.get("orphaned_refusals") or ()
            )
        }
        | {
            str(record[SESSION_FIELD])
            for record in open_decisions()
            if any(
                row.get("project") == project
                for row in record.get("orphaned_refusals") or ()
            )
        }
    )
    for session in sorted(affected):
        path = work_path(session)
        with exclusive_lock(path.with_suffix(".lock")):
            previous = _read(path) or {}
            kept = [
                row
                for row in previous.get("orphaned_refusals") or ()
                if row.get("project") != project
                or (run_ids is not None and row.get("run_id") not in run_ids)
            ]
            refusals = sorted(
                kept + grouped.get(session, []), key=lambda row: row["run_id"]
            )

            def stable(rows):
                return [
                    {k: v for k, v in row.items() if k != "age_seconds"} for row in rows
                ]

            if stable(previous.get("orphaned_refusals") or []) != stable(refusals):
                _write_work_record(
                    {
                        **previous,
                        "id": decision_id(session),
                        "project": project,
                        "session": session,
                        SESSION_FIELD: session,
                        "records": previous.get("records") or [],
                        "orphaned_refusals": refusals,
                        "modified": moment.isoformat(),
                        "choice": ""
                        if refusals or previous.get("records")
                        else "withdrawn",
                    }
                )
        _withdraw_lead_decision(session, moment=moment)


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


def stalled_work(project: str) -> list[dict[str, Any]]:
    """The station's one-time records of unanswered obligation sets."""
    return [
        record
        for path in sorted(_stalled_work_dir().glob("*.json"))
        if (record := _read(path)) and record.get("project") == project
    ]


def record_stalled_session_work(
    payload: Mapping[str, Any], *, state: Mapping[str, Any], moment: datetime
) -> str:
    """Record an unanswered set once without changing ownership or landing it."""
    import hashlib

    from reckon import _store

    identity = hashlib.sha256(
        json.dumps(
            [payload["project"], payload["session"], state["set_digest"]]
        ).encode()
    ).hexdigest()
    path = _stalled_work_dir() / f"{identity}.json"
    with exclusive_lock(path.with_suffix(".lock")):
        if path.is_file():
            return identity
        _store.write_json_atomically(
            path,
            {
                "id": identity,
                "project": str(payload["project"]),
                "session": str(payload["session"]),
                "classification": state["classification"],
                "set_digest": state["set_digest"],
                "recorded_at": moment.isoformat(),
                "obligations": [
                    dict(item) for item in payload.get("obligations") or ()
                ],
            },
        )
    return identity


def _adopt(run_id: str, session: str, *, previous: str) -> None:
    def move(current: dict[str, Any]) -> dict[str, Any]:
        if current.get("session") != previous:
            raise ValueError(f"run {run_id!r} changed ownership before adoption")
        current.update(session=session, adopted_from=previous)
        return current

    runs._mutate_pointer(run_id, move)


def raise_lost_session_work(
    live: Sequence[Mapping[str, Any]],
    *,
    answers: Iterable[Mapping[str, Any]],
    moment: datetime | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Adopt implement work by plan, or retain it for coordinator disposition.

    Project lookup and storage failures are isolated per request, so an
    unmounted project's work cannot stop the rest of an admission pass.
    """
    from .obligations import _session_reachability
    from .plan_coordinator import resolve_plan_coordinators

    now = moment or datetime.now(UTC)
    voided = close_void_service_decision(now)
    lost = {
        str(a.get("session") or "")
        for a in answers
        if a.get("lost") and a.get("session")
    }
    written, unchanged, retired, adopted, errors = [], [], [], [], []
    suppressed = set()
    coordinators: dict[str, dict[str, Any]] = {}
    recorded_duties: dict[str, set[tuple[str, str]]] = {}
    for session in sorted(lost):
        rows = []
        for pointer in _group(live, session):
            run_id = str(pointer.get("run_id") or "")
            if (
                not run_id
                or not runs.pointer_path(run_id).is_file()
                or _role(pointer) == REVIEW_ROLE
            ):
                continue
            project = str(pointer.get("project") or "")
            if project not in recorded_duties:
                recorded_duties[project] = {
                    (str(record.get("session") or ""), str(item.get("run_id") or ""))
                    for record in stalled_work(project)
                    for item in record["obligations"]
                }
            if (session, run_id) in recorded_duties[project]:
                continue
            if _already_promoted(pointer):
                retired.append(_retire_promoted(pointer, moment=now))
                continue
            if str(pointer.get("phase") or "") not in RAISED_PHASES:
                continue
            plan, _ = _identity(pointer)
            try:
                if project not in coordinators:
                    _require_project(project)
                    resolved = resolve_plan_coordinators(
                        project,
                        pointers=[p for p in live if p.get("project") == project],
                        now=now,
                    )
                    named = {
                        str(row.get("coordinator") or "")
                        for row in resolved["plans"].values()
                        if row.get("live")
                    }
                    reachable = _session_reachability(named)
                    coordinators[project] = {
                        slug: row["coordinator"]
                        for slug, row in resolved["plans"].items()
                        if row.get("live")
                        and reachable.get(str(row.get("coordinator") or "")) is True
                        and row.get("coordinator") not in lost
                    }
                coordinator = coordinators[project].get(plan)
                if coordinator:
                    _adopt(run_id, coordinator, previous=session)
                    adopted.append(run_id)
                else:
                    rows.append(
                        {
                            **_row(pointer, now),
                            "reason": f"session {session!r} is lost and plan {plan!r} has no live coordinator",
                        }
                    )
                    suppressed.add(session)
            except Exception as exc:  # noqa: BLE001 - isolate the request and retain its cause.
                suppressed.add(session)
                errors.append(
                    {
                        "run_id": run_id,
                        "project": project,
                        "session": session,
                        "detail": f"{type(exc).__name__}: {exc}",
                    }
                )
        path = work_path(session)
        try:
            with exclusive_lock(path.with_suffix(".lock")):
                previous = _read(path) or {}
                rows.sort(key=lambda row: row["run_id"])
                if _signature(previous.get("records") or []) == _signature(rows):
                    if rows:
                        unchanged.append(decision_id(session))
                elif rows or previous.get("records"):
                    _write_work_record(
                        {
                            **previous,
                            "id": decision_id(session),
                            "project": rows[0]["project"]
                            if rows
                            else previous["project"],
                            "session": session,
                            SESSION_FIELD: session,
                            "records": rows,
                            "orphaned_refusals": previous.get("orphaned_refusals")
                            or [],
                            "choice": ""
                            if rows or previous.get("orphaned_refusals")
                            else "answered",
                            "modified": now.isoformat(),
                        }
                    )
                    written.append(decision_id(session))
            _withdraw_lead_decision(session, moment=now)
        except Exception as exc:  # noqa: BLE001 - storage failure must not stop admission.
            errors.extend(
                {
                    "run_id": row["run_id"],
                    "project": row["project"],
                    "session": session,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
                for row in rows
            )
    return {
        "written": written,
        "unchanged": unchanged,
        "sessions": sorted(suppressed),
        "adopted": adopted,
        "retired": retired,
        "voided": [voided] if voided else [],
        "errors": errors,
    }


def set_aside_rows(
    project: str, *, pointers: Sequence[Mapping[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    """Render retained work through the queue's ordinary request row shape."""
    from .directory import dispatching_sessions
    from .obligations import _session_reachability
    from .queue_view import _row as queue_row

    by_id = {
        str(p.get("run_id") or ""): p for p in pointers if p.get("project") == project
    }
    dispatchers = dispatching_sessions(project, pointers)
    has_dispatcher = any(
        value is True for value in _session_reachability(dispatchers).values()
    )
    aside = []
    for record in set_aside_work():
        sources = [(row, "lost-session-work") for row in record.get("records") or ()]
        if not has_dispatcher:
            sources += [
                (row, "orphaned-refusal")
                for row in record.get("orphaned_refusals") or ()
            ]
        for item, kind in sources:
            pointer = by_id.get(str(item.get("run_id") or ""))
            if pointer is None or pointer.get("session") != record[SESSION_FIELD]:
                continue
            row = queue_row(pointer, moment=now, placement={}, waits=[], live=pointers)
            row.pop("waited_seconds", None)
            row.update(
                status="set-aside",
                kind=kind,
                plan=item.get("plan") or row["plan"],
                reason=item["reason"],
                next_command=item.get("next_command")
                or f"reckon crew decision answer --id {record['id']} --answers '<JSON object keyed by run id>'",
            )
            aside.append(row)
    return sorted(aside, key=lambda row: row["run_id"])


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
    """An adopt names a running session, or it is refused.

    Adopting into a session that is not running would move a record from a lost
    session to another lost one, which is the very state the decision exists to
    resolve. The reading is the fleet's one running-session answer, the same
    answer plan ownership reads, so the two never disagree about the same
    session. A session's own record outliving its process does not make it
    running, and a name that merely looks like a session cannot take ownership
    of anybody's work.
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

    running = lost_sessions.running_sessions(adopters)
    for adopter in adopters:
        if adopter not in running:
            raise ValueError(f"adopt names session {adopter!r}, which is not running")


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
    naming a session that is not running is refused. A retire removes a
    request with a discard record and records a run's disposition without
    promoting it. An answer naming a run whose pointer has gone is refused
    before anything is written. The record then carries its answers and is
    closed, so it leaves the open view; the answers themselves are the audit.
    """
    now = datetime.now(tz=UTC) if moment is None else moment
    path = crew_home() / "set-aside-work" / f"{record_id}.json"
    if path.is_file():
        return _answer_set_aside(
            record_id, answers, answered_by=answered_by, moment=now
        )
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
    for run_id in sorted(entries):
        if not runs.pointer_path(run_id).is_file():
            raise ValueError(
                f"no live run {run_id!r} (looked in {runs.pointer_path(run_id)})"
            )
    moved: list[str] = []
    retired: list[str] = []
    for run_id, entry in sorted(entries.items()):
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
    closed = {
        **record,
        "answers": entries,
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
        if session in open_sessions and _role(pointer) != REVIEW_ROLE:
            skipped.append(str(pointer.get("run_id") or ""))
            continue
        kept.append(pointer)
    return kept, skipped


def skip_lost_session_landings(
    pointer: Mapping[str, Any],
    *,
    sessions: Iterable[str] | None = None,
) -> str:
    """Retained requests hold no other delivery from their session."""
    return ""


def _answer_set_aside(
    record_id: str, answers: Mapping[str, Any], *, answered_by: str, moment: datetime
) -> dict[str, Any]:
    path = crew_home() / "set-aside-work" / f"{record_id}.json"
    with exclusive_lock(path.with_suffix(".lock")):
        record = _read(path)
        if record is None or not _is_open(record):
            raise ValueError(f"no open set-aside record {record_id!r}")
        entries = _answer_entries(answers)
        eligible = {row["run_id"] for row in record.get("records") or ()}
        for run_id in entries:
            if run_id not in eligible:
                raise ValueError(
                    f"run {run_id!r} is not set-aside implement work; ended refusals move only to project dispatchers"
                )
            pointer = runs.read_pointer(run_id)
            if not pointer or pointer.get("session") != record[SESSION_FIELD]:
                raise ValueError(
                    f"no live run {run_id!r} owned by this set-aside record"
                )
        _refuse_unlive_adopters(entries)
        adopted, retired = [], []
        for run_id, entry in sorted(entries.items()):
            if entry["action"] == ADOPT:
                _adopt(run_id, entry["session"], previous=record[SESSION_FIELD])
                adopted.append(run_id)
            else:
                _discard(
                    run_id,
                    reason="retired by a coordinator's disposition of set-aside work",
                    fields={
                        SESSION_FIELD: record[SESSION_FIELD],
                        "retired_reason": "answered-retire",
                        "retired_at": moment.isoformat(),
                    },
                )
                retired.append(run_id)
        remaining = [
            row for row in record.get("records") or () if row["run_id"] not in entries
        ]
        _write_work_record(
            {
                **record,
                "records": remaining,
                "answers": {**(record.get("answers") or {}), **entries},
                "answered_by": answered_by,
                "modified": moment.isoformat(),
                "choice": ""
                if remaining or record.get("orphaned_refusals")
                else "answered",
            }
        )
    return {
        "ok": True,
        "decision_id": record_id,
        "adopted": adopted,
        "retired": retired,
    }
