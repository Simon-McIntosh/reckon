"""Compute, store and export each session's obligations once per change.

The station is the node's one writer, so the derivation that every coordinator's
prompt hook and every ``crew view obligations`` call need is computed here:
the fleet is read once, each session's duties are sliced from that one reading, and the result is kept in the station's node-local store. A reader
on the node queries that store and pays no derivation at all.

A reader off the node cannot open the store -- it is node-local by
:mod:`reckon.crew.station_store`'s guard -- so the station republishes one
snapshot per project into the crew home by atomic replace. The snapshot carries
when it was taken (``as_of``) and the station's own heartbeat, so an off-node
reader can tell a quiet fleet from a station that stopped: a heartbeat older
than :data:`STALE_HEARTBEAT_SECONDS` is reported stale, with its age, rather
than being read as a current answer.

Two clocks bound the writing. The derivation runs when the station sees a change,
when no row is stored yet, and on a floor beat for duties that fall due by the
clock alone; the export is rewritten only when what it would carry has moved, and
at most once every :data:`EXPORT_MIN_INTERVAL_SECONDS`, so an unchanged fleet
leaves the file untouched however long it runs. A due refresh publishes its
freshness transitions immediately, retaining the last answer while inputs are
read and replacing that stale answer when the derivation finishes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import socket
import sys
import threading
import traceback
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon import file_memo, run_store
from reckon._timestamps import parse_utc
from reckon.crew import (
    obligation_snapshot,
    promotion_requests,
    review_records,
    station_store,
)

# How long a stored row may stand before the derivation runs again with no
# change: duties age on the clock and a floor beat is what lets a row's ages
# and a newly due duty show. This is the snapshot producer's own floor cadence,
# kept as one number so the station and the producer do not drift.
REFRESH_FLOOR_SECONDS = obligation_snapshot.FLOOR_TICK_SECONDS

# What bounds a derivation nothing has moved: the fleet state is built from the
# live pointers, run manifests and plans, which change on the scale of minutes
# while a station ticks every second, so an unmoved fleet is re-derived on this
# interval rather than on every tick. It is the floor above by value and named
# apart so the gate that reads a change and the gate that reads a clock are not
# mistaken for one another.
FLEET_STATE_INTERVAL_SECONDS = REFRESH_FLOOR_SECONDS

# The export is rewritten at most this often. A station ticks every second and
# a fleet can move on several ticks in a row; a reader off the node needs the
# answer within one polling interval, not on every tick.
EXPORT_MIN_INTERVAL_SECONDS = 10.0

# A station's heartbeat older than this is reported stale rather than trusted.
# The station writes it on every tick, so this is the snapshot producer's own
# freshness window: long enough to survive a stalled machine and short enough
# that a stopped station is not read as a quiet fleet.
STALE_HEARTBEAT_SECONDS = obligation_snapshot.FRESHNESS_WINDOW_SECONDS

# An unchanged fleet writes no snapshot, so a heartbeat carried by the last
# write would freeze there and an off-node reader would call a healthy quiet
# station stopped. The file is therefore republished when the station's
# heartbeat has moved and that heartbeat is this old: above the sixty seconds an
# unchanged fleet promises to write nothing in, and far enough below
# :data:`STALE_HEARTBEAT_SECONDS` that a reader never sees the carried beat
# reach the window while the station is alive.
EXPORT_HEARTBEAT_REFRESH_SECONDS = 90.0


@dataclass
class _Memory:
    """What one station process remembers between its own passes."""

    at: datetime
    identity: str = ""
    heartbeat: str = ""
    inputs: dict[str, Any] | None = None


_REFRESHES: dict[tuple[str, str], _Memory] = {}
_EXPORTS: dict[tuple[str, str], _Memory] = {}
_SWEEP_REPORT_LOCK = threading.Lock()
_SWEEP_REPORT_LOCKS: dict[tuple[str, str], Any] = {}


def _sweep_report_lock(store: Any, project: str) -> Any:
    """Serialise one project's reports without holding another project's reads."""
    key = (str(store.root), project)
    with _SWEEP_REPORT_LOCK:
        return _SWEEP_REPORT_LOCKS.setdefault(key, threading.Lock())


def _sweep_failure_key(project: str) -> str:
    return f"sweep-failures:{project}"


def record_sweep_report(
    store: Any, project: str, session: str, report: Mapping[str, Any]
) -> None:
    """Persist run failures until a completed review pass supersedes them.

    A whole-pass error says nothing about whether an earlier failed run now
    succeeds. Keep that run's error until the review pass returns its per-run
    outcomes. Session sweeps run concurrently, so their read-modify-write of
    the project's record is serialised here.
    """
    reviews = report.get("reviews")
    if (
        not isinstance(reviews, Mapping)
        or "error" in reviews
        or "failed" not in reviews
    ):
        return
    failures = list(reviews["failed"] or ())
    key = _sweep_failure_key(project)
    with _sweep_report_lock(store, project):
        before = store.station_value(key) or "{}"
        sessions = json.loads(before)
        if failures:
            sessions[session] = failures
        else:
            sessions.pop(session, None)
        after = json.dumps(sessions, sort_keys=True)
        if before != after:
            store.set_station_value(key, after)


def _ended_sweep_failures(
    failures: Iterable[Mapping[str, Any]],
    *,
    project: str,
) -> list[Mapping[str, Any]]:
    """The failures still owed as duties: those whose run the fleet still holds.

    A failure's row carries ``crew observe --run``, so it is owed only while
    that run has a live pointer, and a run whose ledger records it has been
    promoted or landed owes nothing from a sweep. The failure list is durable
    per session and is replaced only by that session's next completed sweep, so
    a run that ends between two sweeps would leave its row standing for as long
    as the session stayed quiet -- a duty the coordinator can clear only by
    hand, and one its own prompt keeps naming.

    The mount registry is read once for the whole list: a resolver call per
    failure would parse the registry once per row.
    """
    from reckon.crew import runs

    entries = list(failures)
    if not entries:
        return entries
    roots = runs._mounted_project_roots(project)
    kept: list[Mapping[str, Any]] = []
    for failure in entries:
        run_id = str(failure.get("run_id") or "")
        if not run_id:
            # A failure naming no run offers no command that could act on it.
            continue
        if not obligation_snapshot.live_pointer_path(run_id).is_file():
            continue
        if _ledger_holds_run(run_id, project, roots):
            continue
        kept.append(failure)
    return kept


def _live_pointer_owner(run_id: str) -> str:
    """The session a run's live pointer names now, or "" where it names none.

    A run whose pointer is gone or unreadable has no owner to be read: the
    failure it recorded is then owed by nobody, which is what keeps a stored
    entry from raising a row in whichever session happens to hold the record.
    """
    try:
        text = obligation_snapshot.live_pointer_path(run_id).read_text(encoding="utf-8")
    except OSError:
        return ""
    try:
        document = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(document, Mapping):
        return ""
    return str(document.get("session") or "")


def _sweep_failures_by_owner(
    failures_by_session: Mapping[str, Any],
) -> dict[str, list[Mapping[str, Any]]]:
    """Group stored failures under the session each run's pointer names now.

    The stored record is keyed by the session whose sweep wrote the failure,
    and that entry outlives a change of the run's owner: a session hands a run
    to another, or a sweep records a failure with no session at all. A row's
    command acts on the run, so the session that can act on it is the one the
    run's live pointer names, whichever session the record keeps it under. A
    failure whose pointer names no session raises nothing and stays stored.
    """
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for failures in failures_by_session.values():
        if not isinstance(failures, list):
            continue
        for failure in failures:
            if not isinstance(failure, Mapping):
                continue
            owner = _live_pointer_owner(str(failure.get("run_id") or ""))
            if not owner:
                continue
            grouped.setdefault(owner, []).append(failure)
    return grouped


def _ledger_holds_run(run_id: str, project: str, roots: Mapping[str, Path]) -> bool:
    """Whether a promoted record for this run stands beside the project's ledger."""
    from reckon.crew import runs

    try:
        return runs._promoted_record_project(run_id, project, roots=roots) is not None
    except Exception:  # noqa: BLE001 - an unreadable registry keeps the duty
        return False


def prune_sweep_failures(store: Any, project: str) -> dict[str, Any]:
    """Drop stored sweep failures whose run the fleet no longer holds.

    The stored record is what every later pass reads, so a failure left in it
    is raised again by any pass that finds nothing else changed, and the list
    grows by every run that fails once. Pruning it keeps the record a statement
    about the fleet the station can still see; the write happens only when
    something actually ended, so an unchanged fleet leaves it untouched.
    """
    key = _sweep_failure_key(project)
    with _sweep_report_lock(store, project):
        before = store.station_value(key) or "{}"
        recorded = json.loads(before)
        kept: dict[str, Any] = {}
        if isinstance(recorded, Mapping):
            for session, failures in recorded.items():
                if not isinstance(failures, list):
                    continue
                remaining = _ended_sweep_failures(failures, project=project)
                if remaining:
                    kept[str(session)] = remaining
        after = json.dumps(kept, sort_keys=True)
        if before != after:
            store.set_station_value(key, after)
    return kept


def _with_sweep_failures(
    payload: Mapping[str, Any], failures: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """Raise each stored failure as one row of this payload's session's row.

    ``failures`` is the set the payload's own session owes, which is the
    session the run's live pointer names: :func:`_sweep_failures_by_owner` is
    the one grouping that decides it, so a caller hands over its own group
    rather than the stored record, whose keys are sweep authors and outlive a
    change of owner.
    """
    rows = list(payload.get("obligations") or ())
    project = str(payload.get("project") or "")
    raised: set[str] = set()
    for failure in _ended_sweep_failures(failures, project=project):
        run_id = str(failure["run_id"])
        if run_id in raised:
            # A failure is one duty per run, however many sweep authors stored
            # it: the record is keyed by author and this list groups them under
            # the run's owner, so the same run arrives once per author. The
            # row's command names the run, so a second row adds nothing a
            # coordinator can act on and only repeats itself on every pass.
            continue
        raised.add(run_id)
        command = f"reckon crew observe --run {shlex.quote(run_id)}"
        rows.append(
            {
                "kind": "sweep-failed",
                "run_id": run_id,
                "age_seconds": 0,
                "detail": f"station sweep failed: {failure['error']}",
                "next_command": command,
                "action": {"verb": "inspect", "command": command},
            }
        )
    summary = dict(payload.get("summary") or {})
    # The sweep-failed rows join a list that may already hold waits, so the
    # header is recounted over the classification rather than over every row.
    summary["count"] = obligation_snapshot.owed_count(rows)
    return {**payload, "obligations": rows, "summary": summary}


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _iso(instant: datetime) -> str:
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def follower_rows(project: str) -> list[dict[str, Any]]:
    """Every delivery registration the project holds, live or released.

    A released registration keeps its file after its follower goes, so the
    list carries sessions nothing is delivering for. Its ``reason`` is the
    registration's own account of what ended it, which is what a rewritten
    snapshot quotes rather than a second reading of the same files.
    """
    from reckon.crew import runs

    return list(runs.list_followers(project))


def live_host_sessions(project: str) -> set[str]:
    """Sessions a live session host still attends on this machine.

    A session whose follower has settled holds no live registration, so the
    follower list alone names nothing for it and its stored row would be
    dropped. Its host keeps a census child for the pair even after the follower
    ends, and that record is the only place an unattended-but-alive session is
    named. Only a record whose owner still lives counts, so a host that stopped
    takes its sessions with it rather than pinning their rows forever.
    """
    from reckon.crew import session_host

    sessions: set[str] = set()
    try:
        census = session_host.live_census()
    except OSError:
        return sessions
    for record in census:
        children = record.get("children")
        if not isinstance(children, list):
            continue
        for child in children:
            if not isinstance(child, Mapping):
                continue
            if str(child.get("project") or "") != project:
                continue
            session = str(child.get("session") or "")
            if session:
                sessions.add(session)
    return sessions


def payload_identity(payload: Mapping[str, Any]) -> str:
    """A digest of a payload that does not move as its duties age.

    Ages are measured from the read instant, so a fleet that has not changed
    still derives a payload whose ``age_seconds`` differ from the stored one.
    The identity is what "changed_at" means here: the duties themselves, with
    every age removed, so an unchanged fleet is recognised as unchanged.
    """
    trimmed = json.loads(json.dumps(dict(payload)))
    for key in ("obligations", "acknowledged"):
        rows = trimmed.get(key)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    row.pop("age_seconds", None)
                    row.pop("age_since", None)
    summary = trimmed.get("summary")
    if isinstance(summary, dict):
        summary.pop("oldest_age_seconds", None)
        summary.pop("oldest_age_since", None)
    return hashlib.sha256(
        json.dumps(trimmed, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _with_unanswered_records(
    payload: Mapping[str, Any], records: Iterable[Mapping[str, Any]], *, now: datetime
) -> dict[str, Any]:
    """Publish a session's station records as visible, non-blocking information."""
    rows = [
        row
        for row in payload.get("obligations") or ()
        if row.get("kind") != "unanswered-obligations"
    ]
    for record in records:
        if (record.get("project"), record.get("session")) != (
            payload.get("project"),
            payload.get("session"),
        ):
            continue
        recorded = parse_utc(record.get("recorded_at")) or now
        rows.append(
            {
                "kind": "unanswered-obligations",
                "informational": True,
                "owed": False,
                "run_ids": sorted(
                    {
                        str(item["run_id"])
                        for item in record.get("obligations") or ()
                        if item.get("run_id")
                    }
                ),
                "age_seconds": max(0, int((now - recorded).total_seconds())),
                "age_since": recorded.isoformat(),
                "reason": f"Unanswered obligations recorded at {recorded.isoformat()}",
                "record": dict(record),
            }
        )
    return {**payload, "obligations": rows}


def stored_document(row: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """The document inside one stored row's payload wrapper, if it carries one."""
    if not isinstance(row, Mapping):
        return None
    payload = row.get("payload")
    if not isinstance(payload, Mapping):
        return None
    document = payload.get("document")
    return document if isinstance(document, Mapping) else None


def stored_identity(row: Mapping[str, Any] | None) -> str:
    if not isinstance(row, Mapping):
        return ""
    payload = row.get("payload")
    if not isinstance(payload, Mapping):
        return ""
    return str(payload.get("identity") or "")


def _file_identity(path: Any) -> list[int] | None:
    """What one file's write moves, in the memo store's own identity.

    The identity is ``file_memo``'s rather than a second copy of the same
    fields: one place defines what a write changes, so a reader here and a
    reader of a memo answer each other's guarantee for free.
    """
    try:
        return list(file_memo.file_signature(str(path)))
    except (OSError, TypeError, ValueError):
        return None


def fleet_state_footprint(store: Any, project: str) -> dict[str, Any]:
    """A cheap identity of the inputs one fleet-state derivation reads.

    The derivation reads live pointers, manifests, plans and review answers.
    File identities and the review store's writer-maintained index tell whether
    that derivation has anything new to read without deriving it again. Actual
    pointer files are probed independently of the tick's ingestion, so a phase
    change is visible while that tick is busy elsewhere.

    A reading that cannot be taken is ``None`` and compares
    unreadable against a reading that was, so an unreadable tree makes the
    derivation due rather than keeping it away.
    """
    from reckon.crew import plan_review, review, runs

    pointers: list[Any] | None = []
    manifests: list[Any] | None = []
    try:
        rows = store.pointer_rows()
        fields = store.pointer_fields()
    except Exception:  # noqa: BLE001 - an unreadable store is not "unchanged"
        pointers = None
        manifests = None
        rows = []
        fields = {}
    for row in rows:
        if str(row.get("project") or "") != project:
            continue
        run_id = str(row.get("run_id") or row.get("path") or "")
        # The tick's ingested signature can stand while that tick is busy in
        # another project. Probe the actual pointer so a phase or acknowledgement
        # write reaches the independent duty worker without waiting for ingestion.
        pointers.append([run_id, _file_identity(row.get("path"))])
        record = fields.get(str(row.get("path") or "")) or {}
        manifest = record.get("manifest_path")
        if manifest:
            manifests.append([run_id, _file_identity(manifest)])
    try:
        plans, _failed = plan_review._project_plan_paths(project)
        plan_stamps: list[Any] | None = sorted(
            [str(slug), _file_identity(path)] for slug, path in plans
        )
    except Exception:  # noqa: BLE001 - an unreadable tree is not "unchanged"
        plan_stamps = None
    # Writers advance the review index for answers and disposals. The inputs
    # must not depend on the stored duty rows: publishing a newly derived row
    # is an output, and cannot itself make another derivation due.
    run_ids = {str(row[0]) for row in pointers or ()}
    with review_records.review_store_tick():
        review_stamps = [
            [run_id, review_records.review_entries_signature(project, run_id)]
            for run_id in sorted(run_ids - {""})
        ]
        directory = review.review_store_root() / project
        review_version = review_records.store_index_version(directory)
    # Committed plan answers are atomically replaced inside each plan's own
    # directory, outside the staging index. A directory stamp observes that
    # replacement without listing every archived review file inside it.
    committed = review.committed_review_root(project)
    plan_reviews = (
        [
            [str(path), _file_identity(path)]
            for path in sorted((committed / review.COMMITTED_PLAN_DIRNAME).glob("*"))
        ]
        if committed is not None
        else []
    )
    acknowledgements = [
        [str(path), _file_identity(path)]
        for path in sorted(runs.acknowledgements_dir().glob("*.json"))
    ]
    return {
        "pointers": None if pointers is None else sorted(pointers),
        "live_directory": _file_identity(runs.live_dir()),
        "manifests": None if manifests is None else sorted(manifests),
        "plans": plan_stamps,
        "reviews": review_stamps,
        "review_store": [_file_identity(directory), review_version],
        "plan_reviews": plan_reviews,
        "acknowledgements": acknowledgements,
    }


def refresh(
    store: Any,
    *,
    project: str,
    changed: bool = True,
    now: datetime | None = None,
    sweep_failures: Mapping[str, Any] | None = None,
    inputs: dict[str, Any] | None = None,
) -> list[str]:
    """Derive and store each live session's obligations when an input moved.

    Returns the sessions whose stored row was rewritten. A row whose derived
    identity equals the stored one is left exactly as it stands -- its
    ``changed_at`` and the instants its ages are measured from included -- so
    a reader sees when the duties actually last moved rather than when the
    station last looked.
    """
    instant = _utc_now() if now is None else now
    key = (str(getattr(store, "root", "")), project)
    memory = _REFRESHES.get(key)
    sweep_failures = sweep_failures or {}
    sweep_record = json.dumps(sweep_failures, sort_keys=True)
    footprint = fleet_state_footprint(store, project) if inputs is None else inputs
    # A derivation is owed when an input it reads has moved, or when the
    # interval has passed since the last one, whichever comes first. The clock
    # is what bounds a change this gate does not see: a reading that cannot be
    # taken is None and compares unequal to one that was, so an unreadable tree
    # makes the derivation due rather than keeping it away.
    due = (
        (memory is not None and memory.identity != sweep_record)
        or changed
        or memory is None
        or footprint is None
        or memory.inputs != footprint
        or (instant - memory.at).total_seconds() >= FLEET_STATE_INTERVAL_SECONDS
    )
    if not due:
        return []

    registrations = follower_rows(project)
    # A stored failure is a duty of the session its run's pointer names, not of
    # the session whose sweep recorded it: the record outlives a change of
    # owner, and a row raised in a session that cannot act on the run is one it
    # can only acknowledge until the next sweep raises it again.
    owned = _sweep_failures_by_owner(sweep_failures)
    sessions = sorted(
        set(owned)
        | {
            str(row.get("session") or "")
            for row in registrations
            if row.get("live") and row.get("session")
        }
        | live_host_sessions(project)
    )
    ended = {
        str(row.get("session") or ""): str(row.get("reason") or "")
        for row in registrations
        if not row.get("live") and row.get("session")
    }
    # Every duty a session owes reads the review store for its run, and those
    # reads are many per duty: the store's index, the run's own entries, and
    # the entries its review's inputs are keyed on. Installing the per-tick
    # store here makes them share one enumeration of each store directory, so
    # a refresh lists a store once however many duties are derived from it.
    with review_records.review_store_tick():
        state = obligation_snapshot.fleet_state(project, now=instant)
        producer = _station_producer(store)
        written: list[str] = []
        from reckon.crew.obligations import (
            schedule_obligation_nudge,
            sessions_for_nudges,
        )

        nudge_sessions = sessions_for_nudges(
            project, getattr(state, "pointers", {}).values()
        )
        payloads = {}
        for session in sorted(set(sessions) | nudge_sessions):
            payload = _with_sweep_failures(
                obligation_snapshot.payload_for(state, session),
                owned.get(session, ()),
            )
            schedule_obligation_nudge(payload, now=instant)
            if session in sessions:
                payloads[session] = payload
        from .lost_session_work import stalled_work

        unanswered = stalled_work(project)
        for session, duties in payloads.items():
            payload = _with_unanswered_records(duties, unanswered, now=instant)
            identity = payload_identity(payload)
            stored = store.read_obligation(session)
            document = stored_document(stored) or {}
            unchanged = (
                stored is not None
                and str(document.get("project") or "") == project
                and stored_identity(stored) == identity
            )
            if unchanged and not document.get("stale"):
                continue
            published = obligation_snapshot.document_for(
                payload,
                computed_at=instant,
                stream_offset=0,
                producer=producer,
                findings=state.findings,
            )
            store.write_obligation(
                session,
                {"identity": identity, "document": published},
                changed_at=(
                    (parse_utc(stored["changed_at"]) or instant)
                    if unchanged
                    else instant
                ),
            )
            written.append(session)
        dropped = _drop_absent(store, project, sessions)
        for session in dropped:
            try:
                _rewrite_without_follower(
                    project,
                    session,
                    state=state,
                    now=instant,
                    producer=producer,
                    reason=ended.get(session, ""),
                )
            except Exception:  # noqa: BLE001 - one session's rewrite costs one session
                _report_failure(project, "absent-snapshot")
    _REFRESHES[key] = _Memory(at=instant, identity=sweep_record, inputs=footprint)
    return written


def _drop_absent(store: Any, project: str, sessions: Iterable[str]) -> list[str]:
    """Remove this project's rows for sessions no follower is delivering for.

    Returns the sessions whose row went, so the caller can leave each of them a
    snapshot that says so. The removed row is what makes the rewrite a one-off:
    a session already dropped has no row left, so the next pass finds nothing
    to drop and leaves its file alone.
    """
    live = set(sessions)
    dropped: list[str] = []
    for row in store.obligation_rows():
        session = str(row.get("session") or "")
        if session in live:
            continue
        document = stored_document(row) or {}
        if str(document.get("project") or "") == project:
            store.delete_obligation(session)
            dropped.append(session)
    return dropped


def _rewrite_without_follower(
    project: str,
    session: str,
    *,
    state: Any,
    now: datetime,
    producer: Mapping[str, Any],
    reason: str,
) -> Path:
    """Leave one departed session a snapshot that does not defer to a reflex.

    The station stops deriving a session the moment nothing delivers for it,
    and the producer's last snapshot would otherwise stand as that session's
    answer however long it waits. So the departure itself is published: the
    duties are derived once more for the session -- with no live follower, so
    every review dispatch names the command rather than claiming the reflex
    will make it -- and the document says plainly that no follower is
    delivering. What it must not leave behind is the earlier text telling a
    coordinator to wait for an actor that has gone.
    """
    payload = obligation_snapshot.payload_for(state, session)
    document = obligation_snapshot.document_for(
        payload,
        computed_at=now,
        stream_offset=0,
        producer=producer,
        findings=state.findings,
    )
    document["follower"] = {
        "live": False,
        "session": session,
        "reason": reason or "no registration remains",
        "statement": (
            "no follower is delivering for this session, so nothing will "
            "dispatch on its behalf; every duty below names the command to run"
        ),
    }
    return obligation_snapshot.write_snapshot(project, session, document)


def _station_producer(store: Any) -> dict[str, Any]:
    """The station's own identity, recorded where a document carries it.

    A stored document is not judged fresh by ``computed_at`` -- it stands until
    the fleet moves -- so the block is identity, not a freshness signal.
    ``started_at`` is the station's own start, read from its store rather than
    stamped at each pass: a per-pass stamp in that field reads as a station
    restart on every document it writes.
    """
    return {
        "pid": os.getpid(),
        "pid_start_time": obligation_snapshot.process_start_time(os.getpid()),
        "started_at": store.station_value(station_store.STARTED_AT_KEY),
        "code_stamp": obligation_snapshot.source_code_stamp(),
    }


def export_snapshot(
    store: Any,
    *,
    project: str,
    home: str | Path,
    now: datetime | None = None,
    force: bool = False,
) -> Path | None:
    """Republish one project's snapshot for readers off the node.

    The file is rewritten when the sessions' documents have moved since the
    last export, and never more often than
    :data:`EXPORT_MIN_INTERVAL_SECONDS`. An unchanged fleet still republishes
    once the heartbeat the file carries has moved and is
    :data:`EXPORT_HEARTBEAT_REFRESH_SECONDS` old, so the beat an off-node reader
    judges staleness by stays live while the station is alive; a station that
    has stopped moves no heartbeat and leaves the file alone, which is what
    lets its last word age into a stale reading. It carries ``as_of`` -- when
    this reading was taken -- and the station's heartbeat.
    """
    instant = _utc_now() if now is None else now
    key = (str(home), project)
    memory = _EXPORTS.get(key)
    if (
        memory is not None
        and not force
        and (instant - memory.at).total_seconds() < EXPORT_MIN_INTERVAL_SECONDS
    ):
        return None

    from .lost_session_work import stalled_work

    unanswered = stalled_work(project)
    documents: dict[str, Any] = {}
    stored: dict[str, Any] = {}
    for row in store.obligation_rows():
        document = stored_document(row)
        if document is None:
            continue
        if str(document.get("project") or "") != project:
            continue
        session = str(row.get("session") or "")
        stored[session] = document
        documents[session] = _with_unanswered_records(document, unanswered, now=instant)

    # A retained unanswered record is published with an age measured from this
    # export, so the published documents move on every pass over the same
    # unchanged fleet. The identity is the documents as stored, with the
    # record's measured age left out, so an unchanged snapshot is recognised
    # and the file is rewritten on its heartbeat rather than at the export's
    # minimum interval. The published body keeps the age, so a reader still
    # sees it.
    identity = hashlib.sha256(
        json.dumps([stored, unanswered], sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    heartbeat = store.station_value("heartbeat")
    carried = "" if heartbeat is None else str(heartbeat)
    if memory is not None and not force:
        unchanged = memory.identity == identity
        if unchanged and memory.heartbeat == carried:
            # Nothing moved, including the beat: this is a station that has
            # stopped, and letting its file age is the correct reading.
            return None
        if (
            unchanged
            and (instant - memory.at).total_seconds() < EXPORT_HEARTBEAT_REFRESH_SECONDS
        ):
            # The beat moved, but the file is younger than the refresh
            # interval, which keeps an unchanged fleet from writing inside the
            # heartbeat refresh interval. The record of the last write is
            # left untouched so the interval keeps running from it.
            return None

    from reckon._store import write_atomically

    snapshot = {
        "project": project,
        "as_of": _iso(instant),
        "station": {
            "host": socket.gethostname(),
            "job": os.environ.get("SLURM_JOB_ID", ""),
            "heartbeat": heartbeat,
        },
        "sessions": documents,
        "unanswered_obligations": unanswered,
    }
    path = obligation_snapshot.station_snapshot_path(project, home=home)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (json.dumps(snapshot, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_atomically(path, lambda handle: handle.write(body), binary=True)
    _EXPORTS[key] = _Memory(at=instant, identity=identity, heartbeat=carried)
    return path


def publish(
    store: Any,
    *,
    project: str,
    home: str | Path,
    changed: bool,
    now: datetime | None = None,
    submit: Callable[..., Any] | None = None,
) -> Path | None:
    """Refresh this project's rows, then export them; never raise into a tick.

    A caller that owns a derivation worker hands the work to it through
    ``submit`` and returns at once: a derivation reads the review store once
    per run and may outlast a tick, and the pause it takes must not hold the
    tick's run-phase transitions, which are what wake the sessions those
    transitions belong to.

    Run in the caller's own thread, one project's unreadable input must not
    cost the node its station: the traceback goes to the station's log, exactly
    as a failed obligation sweep's does, and the next tick tries again.
    """
    if submit is not None:
        submit(project, home=home, changed=changed, moment=now)
        return None
    # The derivation is one pass over one project's fleet: it judges a run
    # against the run store's stamp and slices the queue of promotion requests
    # for every session, and both readings are the same for the whole
    # derivation. On a worker of its own this pass starts its own block, so a
    # derivation never takes the tick's reading.
    with run_store.one_store_stamp(), promotion_requests.one_request_reading():
        return _publish_now(store, project=project, home=home, changed=changed, now=now)


def _publish_now(
    store: Any,
    *,
    project: str,
    home: str | Path,
    changed: bool,
    now: datetime | None,
) -> Path | None:
    """Derive one project's rows and export them, inside one reading's block."""
    pending = False
    # One reading of the inputs serves both the stale marking and the gate, so
    # a tick costs one footprint however many of them ask.
    inputs = fleet_state_footprint(store, project)
    try:
        pending = _publish_pending(
            store,
            project=project,
            home=home,
            changed=changed,
            now=now,
            inputs=inputs,
        )
        refresh(
            store,
            project=project,
            changed=changed,
            now=now,
            sweep_failures=prune_sweep_failures(store, project),
            inputs=inputs,
        )
    except Exception:  # noqa: BLE001 - one project's input costs one pass
        _report_failure(project, "refresh")
        return None
    try:
        return export_snapshot(
            store, project=project, home=home, now=now, force=pending
        )
    except Exception:  # noqa: BLE001 - the rows are stored; the export retries
        _report_failure(project, "export")
        return None


def _publish_pending(
    store: Any,
    *,
    project: str,
    home: str | Path,
    changed: bool,
    now: datetime | None,
    inputs: dict[str, Any] | None = None,
) -> bool:
    """Keep the last answer dated and stale while a due refresh reads inputs.

    This runs on the project's worker before any external input is read. No
    empty answer is manufactured when the project has never published one.
    The roadmap's existing marking carries the last composition's age and
    reason, and a completed derivation replaces it with its fresh document.
    """
    from reckon.roadmap_snapshot import roadmap_stale_answer

    instant = _utc_now() if now is None else now
    memory = _REFRESHES.get((str(store.root), project))
    inputs = fleet_state_footprint(store, project) if inputs is None else inputs
    if (
        not changed
        and memory is not None
        and inputs is not None
        and memory.inputs == inputs
        and (instant - memory.at).total_seconds() < FLEET_STATE_INTERVAL_SECONDS
    ):
        return False
    marked = False
    for row in store.obligation_rows():
        document = stored_document(row)
        if document is None or document.get("project") != project:
            continue
        stamp = document.get("computed_at")
        computed_at = parse_utc(stamp)
        previous = document.get("stale")
        stored_at = (
            float(previous["stored_at"])
            if isinstance(previous, Mapping)
            else memory.at.timestamp()
            if memory is not None
            else (computed_at or instant).timestamp()
        )
        stale = roadmap_stale_answer(
            {"payload": document, "stored_at": stored_at, "key": stored_identity(row)},
            "project refresh is still reading inputs",
            now=instant.timestamp(),
        )
        store.write_obligation(
            str(row["session"]),
            {"identity": stored_identity(row), "document": stale},
            changed_at=parse_utc(row["changed_at"]) or instant,
        )
        marked = True
    if marked:
        try:
            export_snapshot(store, project=project, home=home, now=instant, force=True)
        except Exception:  # noqa: BLE001 - an unavailable export cannot stop derivation
            _report_failure(project, "pending-export")
    return marked


def _report_failure(project: str, step: str) -> None:
    print(
        f"station-obligations-failure: {project}: {step} could not complete",
        file=sys.stderr,
        flush=True,
    )
    traceback.print_exc(file=sys.stderr)
