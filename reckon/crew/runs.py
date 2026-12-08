# ruff: noqa: I001, PLC0414
from __future__ import annotations
import fcntl as fcntl
import fnmatch as fnmatch
import hashlib as hashlib
import inspect as inspect
import json as json
import copy as copy
import math as math
import os as os
import re as re
import shlex as shlex
import shutil as shutil
import socket as socket
import stat as stat
import subprocess as subprocess
import sys as sys
import threading as threading
import time as time
from collections.abc import (
    Callable as Callable,
    Iterable as Iterable,
    Iterator as Iterator,
    Mapping as Mapping,
    Sequence as Sequence,
)
from contextlib import (
    ExitStack as ExitStack,
    contextmanager as contextmanager,
    suppress as suppress,
)
from contextvars import ContextVar as ContextVar
from dataclasses import dataclass as dataclass, field as field
from datetime import UTC as UTC, datetime as datetime, timedelta as timedelta
from pathlib import Path as Path
from typing import Any as Any, NoReturn as NoReturn, Self as Self
from reckon import __version__ as __version__
from reckon import file_memo as file_memo
from reckon._store import (
    _config_home as _config_home,
    _docs_dir_for_project as _docs_dir_for_project,
    write_atomically as write_atomically,
    write_json_atomically as write_json_atomically,
)
from reckon._timestamps import parse_utc as parse_utc
from reckon.env_duration import read_duration_override
from reckon.crew.manifest_faults import (
    SUITE_ARMS as SUITE_ARMS,
    is_full_revision as is_full_revision,
)
from reckon.node_exclusive_lock import LockHeld, exclusive_lock
from reckon.crew.host_lease import (
    LEASE_RENEW_SECONDS as LEASE_RENEW_SECONDS,
    HostLease as HostLease,
    LeaseHolder as LeaseHolder,
    local_host as local_host,
    process_runs_here as process_runs_here,
)
from reckon.crew.node import (
    _TERMINAL_RUN_PHASES as _TERMINAL_RUN_PHASES,
    DEFAULT_WATCH_STALL_WINDOW as DEFAULT_WATCH_STALL_WINDOW,
    RUN_DRAIN_DISPOSITIONS as RUN_DRAIN_DISPOSITIONS,
    CrewError as CrewError,
    TaskNode as TaskNode,
    parse_duration as parse_duration,
)
from reckon.crew.obligation_snapshot import CLI_MODULE_FILES as CLI_MODULE_FILES


def accepts_keyword(callable_object: Callable[..., Any], keyword: str) -> bool:
    """Whether a callable takes ``keyword`` by name, or swallows any keyword.

    A caller forwarding an optional input to a callable it did not write has to
    know whether the callee names that input: one sweep keeps an older
    single-argument shape, and a caller that hands it a keyword the callee does
    not declare fails at the call rather than at the declaration. The answer is
    read from the callee's own signature, so the call shape follows what the
    callable declares — the keyword by name, or ``**kwargs`` that takes
    anything — rather than the identity of one function object. A signature
    that cannot be introspected (a builtin with no Python-level signature)
    reports no, since the caller cannot then prove the keyword is taken.
    """
    try:
        parameters = inspect.signature(callable_object).parameters
    except (TypeError, ValueError):
        return False
    return keyword in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def live_dir() -> Path:
    """Directory of live pointers, one JSON file per in-flight run."""
    return crew_home() / "live"


def runs_dir() -> Path:
    """Directory holding durable per-run delivery and event artifacts."""
    return crew_home() / "runs"


def reports_dir() -> Path:
    """Directory holding durable reports that are not tied to one run."""
    return crew_home() / "reports"


def delivery_roots() -> tuple[Path, ...]:
    """Return every durable directory a node may use outside its repository."""
    from reckon.crew.review import review_store_root

    return (
        runs_dir().resolve(),
        reports_dir().resolve(),
        review_store_root().resolve(),
    )


def run_dir(run_id: str) -> Path:
    """Directory holding one run's prompt, event log and default manifest."""
    live = runs_dir() / run_id
    archived = crew_home() / "archive" / "runs" / run_id
    return archived if not live.exists() and archived.is_dir() else live


def resolve_run_path(path: str | Path) -> Path:
    """Resolve a stored artifact citation through a run's archived home."""
    original = Path(path)
    try:
        relative = original.relative_to(runs_dir())
    except ValueError:
        return original
    if not relative.parts:
        return original
    return run_dir(relative.parts[0]).joinpath(*relative.parts[1:])


#: The authority text a queued request is launched from. It lives in the
#: request's own run directory so a coordinator can replace it while the
#: request waits, and the launch reads whatever that file holds at that moment.
STEERING_FILE = "steering.md"

#: The name a run review's composed brief is written under, inside the reviewed
#: run's own directory. The reviewed run's directory is the one durable place
#: both consumers of its review resolve, so keying the brief there lets the
#: printed command and the executed dispatch name one path without sharing a
#: value between them.
RUN_REVIEW_BRIEF_NAME = "review-brief.md"

#: The name a figure review's brief is composed under, in the same directory.
FIGURE_REVIEW_BRIEF_NAME = "figure-review-brief.md"

#: The brief names a launch composes afresh from the reviewed run's record
#: rather than reading as handed in. Declared here because this module cannot
#: import the review module, and both the queue's steering copy
#: (``is_rebuilt_brief``) and the composition itself
#: (``materialize_run_review_brief``) read this one set, so a name added here is
#: honoured by both readers instead of by whichever one was edited.
REBUILT_BRIEF_NAMES = frozenset({RUN_REVIEW_BRIEF_NAME, FIGURE_REVIEW_BRIEF_NAME})


def pointer_path(run_id: str) -> Path:
    """Path of one run's live pointer."""
    return live_dir() / f"{run_id}.json"


#: Dispatch-time detail no live reader consults. Every follower on the node
#: re-reads the live pointers on its own pass, so detail carried inline costs
#: each of them on each pass for a value none of them reads. It is written once
#: at dispatch to a file in the run's own directory, and the pointer keeps only
#: that file's path.
DISPATCH_DETAIL_FIELDS = (
    "picker_selection",
    "admit_request",
    "argv",
    "competence",
    "peer_scopes",
    "unreconciled_override",
)

#: The file in a run's directory holding its dispatch-time detail.
DISPATCH_DETAIL_NAME = "dispatch-detail.json"


def dispatch_detail_path(run_id: str) -> Path:
    """Path of one run's dispatch-time detail file."""
    return run_dir(run_id) / DISPATCH_DETAIL_NAME


def _read_dispatch_detail_file(path: Path) -> dict[str, Any]:
    """The stored dispatch-time detail for one run, or an empty mapping."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return dict(data) if isinstance(data, Mapping) else {}


def _split_dispatch_detail(path: Path, payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Move a live pointer's dispatch-time detail into the run's own file.

    A write that carries none of the fields is left whole, so an ordinary
    pointer mutation does not touch the detail file. A write that carries any
    of them merges those values into the stored detail and replaces them on the
    pointer with the detail file's path. Merging rather than replacing keeps a
    later write that carries only one field from erasing the rest.
    """
    moved = {key: payload[key] for key in DISPATCH_DETAIL_FIELDS if key in payload}
    if not moved:
        return payload
    run_id = path.stem
    detail_path = dispatch_detail_path(run_id)
    detail = _read_dispatch_detail_file(detail_path)
    detail.update(moved)
    write_json_atomically(
        detail_path,
        detail,
        indent=2,
        sort_keys=True,
        mode=0o600,
        ensure_ascii=True,
    )
    slim = {
        key: value
        for key, value in payload.items()
        if key not in DISPATCH_DETAIL_FIELDS
    }
    slim["dispatch_detail"] = str(detail_path)
    return slim


#: Run-record fields no live pointer carries. The promotion's clone report is
#: evidence of the run — every function a run added or modified whose normalised
#: window duplicates one already in the tree — and it belongs on the committed
#: ledger row, where ``velocity`` and every other history reader take it. A live
#: pointer is read by every fleet-state derivation on every pass, and none of
#: them asks for the report: 12 live pointers carried it, 14.2 MB of a 23.5 MB
#: directory, one of them 10.3 MB on its own.
POINTER_OMITTED_FIELDS = ("clone_matches",)


def _without_pointer_omitted_fields(
    payload: Mapping[str, Any],
) -> Mapping[str, Any]:
    """``payload`` as a live pointer may hold it: no run-record-only field.

    Applied on the write, so a caller that hands the pointer a row-shaped record
    — a landing that marks an already-promoted run for repair, a promotion that
    keeps a pointer it could not retire — cannot put a report no pointer reader
    asks for on the file the whole node lists.
    """
    if not any(name in payload for name in POINTER_OMITTED_FIELDS):
        return payload
    return {
        name: value
        for name, value in payload.items()
        if name not in POINTER_OMITTED_FIELDS
    }


#: The node-definition fields a live pointer carries only as a path. A pointer's
#: ``node`` is read by every fleet-state derivation on every pass — adjacency
#: compares the peer scopes, a queued launch rebuilds the whole definition — and
#: the brief, the raw done-when text and the admission findings are read by none
#: of the passes that only list the directory. On 18 November one plan's runs
#: carried about 340 KB each of scopes and definitions. They are written once to
#: :data:`NODE_BODY_NAME` in the run's own directory, and the pointer's node keeps
#: only that file's path.
NODE_BODY_FIELDS = ("admission_findings", "brief", "done_when", "peer_scopes")

#: The key a pointer's node uses to name the file holding its body.
NODE_BODY_KEY = "node_body"

#: The file in a run's directory holding the node fields no listing reads.
NODE_BODY_NAME = "node.json"


def node_body_path(run_id: str) -> Path:
    """Path of one run's node-definition body file."""
    return run_dir(run_id) / NODE_BODY_NAME


def _read_node_body_file(path: Path) -> dict[str, Any]:
    """The stored node body for one run, or an empty mapping."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return dict(data) if isinstance(data, Mapping) else {}


def _split_node_body(path: Path, payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Move a live pointer's node body into the run's own file.

    A write carrying none of the fields is left whole, so an ordinary pointer
    mutation does not touch the body file. A write carrying any of them merges
    those values into the stored body and leaves the pointer's node naming that
    file. Merging rather than replacing keeps a later write that carries one
    field from erasing the rest.
    """
    node = payload.get("node")
    if not isinstance(node, Mapping):
        return payload
    moved = {name: node[name] for name in NODE_BODY_FIELDS if name in node}
    if not moved:
        return payload
    run_id = path.stem
    body_path = node_body_path(run_id)
    body = _read_node_body_file(body_path)
    body.update(moved)
    write_json_atomically(
        body_path,
        body,
        indent=2,
        sort_keys=True,
        mode=0o600,
        ensure_ascii=True,
    )
    slim = {name: value for name, value in node.items() if name not in NODE_BODY_FIELDS}
    slim[NODE_BODY_KEY] = str(body_path)
    return {**payload, "node": slim}


def _without_peer_list(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """``payload`` with its peer channel stripped to the endpoint it names.

    The wired peers are already published once in the run's own registry
    (``peer-channel/peers.json``), which is what a question, a reply and a
    listing of the channel read. The pointer's copy cost every follower on the
    node on every pass and nothing read it.
    """
    channel = payload.get("peer_channel")
    if not isinstance(channel, Mapping) or "peers" not in channel:
        return payload
    return {
        **payload,
        "peer_channel": {
            name: value for name, value in channel.items() if name != "peers"
        },
    }


def node_definition(record: Mapping[str, Any]) -> dict[str, Any]:
    """One run's node definition, hydrated from wherever its body is stored.

    A pointer written after the move names the body file and carries none of
    the node's body fields; one written before it still carries them inline.
    The accessor answers for both, with an inline value winning where a record
    holds both, so an old pointer keeps reading as it did.
    """
    node = record.get("node")
    node = dict(node) if isinstance(node, Mapping) else {}
    missing = [name for name in NODE_BODY_FIELDS if name not in node]
    if not missing:
        return node
    body: dict[str, Any] = {}
    body_path = str(node.get(NODE_BODY_KEY) or "")
    if body_path:
        body = _read_node_body_file(Path(body_path))
    else:
        body = _pointer_node_body(str(record.get("run_id") or ""))
    for name in missing:
        if name in body:
            node[name] = body[name]
    return node


def node_field(record: Mapping[str, Any], name: str, default: Any = None) -> Any:
    """One node-definition value for a run, whatever shape its pointer has."""
    if name not in NODE_BODY_FIELDS:
        raise CrewError(f"{name!r} is not part of a node's stored body")
    node = record.get("node")
    if isinstance(node, Mapping) and name in node:
        return node[name]
    return node_definition(record).get(name, default)


def peer_channel_peers(record: Mapping[str, Any]) -> dict[str, Any]:
    """One run's wired peers, from the pointer or from its own registry."""
    channel = record.get("peer_channel")
    if isinstance(channel, Mapping) and "peers" in channel:
        return dict(channel.get("peers") or {})
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return {}
    index = _read_node_body_file(run_dir(run_id) / "peer-channel" / "peers.json")
    listed = index.get("peers")
    return dict(listed) if isinstance(listed, Mapping) else {}


def read_dispatch_detail(record: Mapping[str, Any]) -> dict[str, Any]:
    """One run's dispatch-time detail, read through its single accessor.

    Detail moved out of the pointer at dispatch is read from the run's own
    file. A pointer written before the move still carries the fields inline,
    and one written after it names the file; the accessor answers for both,
    with an inline value winning where a record holds both.
    """
    detail_path = str(record.get("dispatch_detail") or "")
    detail = _read_dispatch_detail_file(Path(detail_path)) if detail_path else {}
    for name in DISPATCH_DETAIL_FIELDS:
        if name in record:
            detail[name] = record[name]
    return detail


def dispatch_field(record: Mapping[str, Any], field: str, default: Any = None) -> Any:
    """One dispatch-time detail value for a run, whatever shape its pointer has."""
    if field not in DISPATCH_DETAIL_FIELDS:
        raise CrewError(f"{field!r} is not dispatch-time detail")
    if field in record:
        return record[field]
    return read_dispatch_detail(record).get(field, default)


def capture_run_session(record: dict[str, Any]) -> dict[str, Any] | None:
    """Bind a captured session to this run's harness without writing a roster.

    The caller persists the pointer under its lock. Promotion copies session
    ownership from the run into explicit fields on the committed row.
    """
    from reckon.crew.resumption import resolve_session

    session_id = str(
        resolve_session(str(record.get("run_id") or ""), record=record).get(
            "session_id"
        )
        or ""
    ).strip()
    if not session_id:
        return None
    record["session_id"] = session_id
    agent = record.get("agent") or {}
    harness = str(record.get("dialect") or agent.get("dialect") or "").strip()
    record["session_harness"] = harness or None
    record["session_model"] = agent.get("model")
    return {
        "captured": True,
        "run_id": record.get("run_id"),
        "session_id": session_id,
        "harness": harness or None,
        "detail": "session captured on its run",
    }


def _manifest_mtime_ns(path: str | Path) -> int:
    """Return the manifest generation visible before an attempt begins."""
    manifest = Path(str(path or ""))
    if not str(path or "") or not manifest.is_file():
        return 0
    return manifest.stat().st_mtime_ns


def _manifest_freshness(record: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return physical presence and whether delivery belongs to this attempt."""
    manifest = Path(str(record.get("manifest_path") or ""))
    file_present = bool(str(record.get("manifest_path") or "")) and manifest.is_file()
    if not file_present:
        return False, False
    baseline = record.get("manifest_baseline_mtime_ns")
    if baseline is None:
        # Pointers written before attempt identity existed remain readable.
        return True, True
    try:
        fresh = manifest.stat().st_mtime_ns > int(baseline)
    except (OSError, TypeError, ValueError):
        fresh = False
    return True, fresh


# The sidecar that records what one session's pane was last shown, one state
# per run. It sits beside the registration rather than inside it, so writing it
# never contends with the registration lock, and it is written by whoever writes
# a row to the pane rather than by the row's producer: a row generated and then
# withheld from the reader is not something the reader saw, and a re-attach that
# treated it as delivered would replay a gap that never opened.
DELIVERED_SUFFIX = ".delivered.json"

# The record's own schema version, so a later shape change is recognised rather
# than misread as the current one.
DELIVERED_VERSION = 1


def delivered_path(project: str, session: str) -> Path:
    """The delivered-state record for one session, under its follower directory."""
    readable = re.sub(r"[^A-Za-z0-9._-]", "-", session).strip("-") or "session"
    digest = hashlib.sha256(session.encode()).hexdigest()[:12]
    return follower_dir(project) / f"{readable}-{digest}{DELIVERED_SUFFIX}"


def read_delivered(project: str, session: str | None) -> dict[str, Any]:
    """Return the delivered-state record for one session, or ``{}`` when none.

    An absent, unreadable or older-shaped record is no record: a follower then
    arms as though its session had no pane before, because the fields a
    mismatch leaves untrusted are exactly the ones the replay is built from.
    """
    if not session:
        return {}
    try:
        raw = delivered_path(project, session).read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(record, dict):
        return {}
    if record.get("version") != DELIVERED_VERSION:
        return {}
    if str(record.get("project") or "") != project:
        return {}
    if str(record.get("session") or "") != session:
        return {}
    if not isinstance(record.get("states"), Mapping):
        return {}
    return record


def write_delivered(
    project: str,
    session: str | None,
    states: Mapping[str, str],
    *,
    at: str | None = None,
) -> None:
    """Record the state each run was last shown at in this session's pane.

    Written atomically, so a reader sees the previous record whole or the new
    one whole. A write that fails costs a later re-attach its diff and must
    never cost this arming its pane, so it is not raised. Entries whose run no
    longer has a live pointer are dropped: the record is the pane's memory of
    live work, and one a session leaves armed for days would otherwise carry
    every run it ever showed.
    """
    if not session:
        return
    record = {
        "version": DELIVERED_VERSION,
        "project": project,
        "session": session,
        "recorded_at": at or _utc_now(),
        "states": {
            str(run_id): str(state)
            for run_id, state in states.items()
            if pointer_path(str(run_id)).exists()
        },
    }
    try:
        from reckon._store import write_json_atomically

        write_json_atomically(
            delivered_path(project, session),
            record,
            indent=None,
            sort_keys=True,
            mode=None,
            fsync=True,
            fsync_directory=True,
            create_parents=True,
        )
    except OSError:
        return


def new_run_id(node_id: str, *, now: datetime | None = None) -> str:
    """Mint a filesystem-safe run id that sorts by dispatch time."""
    stamp = (now or datetime.now(tz=UTC)).strftime("%Y%m%dT%H%M%S%f")
    token = re.sub(r"[^A-Za-z0-9._-]", "-", node_id).strip("-") or "node"
    return f"r-{stamp}-{token}"


def _recorded_launch_host(path: Path) -> str | None:
    """Return the launching host a pointer file already names, if any.

    A file that cannot be read back, or one written with no such key, answers
    None: the caller then carries the payload unchanged rather than inventing a
    host for it.
    """
    try:
        recorded = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(recorded, Mapping):
        return None
    host = recorded.get("launcher_host")
    return str(host) if host else None


def _stamp_pointer_launch_host(
    path: Path, payload: Mapping[str, Any]
) -> Mapping[str, Any]:
    """Carry a live pointer's launching host on every write of its file.

    A process id is meaningful only on the machine that issued it, and the
    crew configuration home is shared across login nodes, so a run records
    where it was created under the key the classifier reads (``launcher_host``),
    spelled with ``socket.gethostname()`` on both sides so the writer and the
    reader cannot disagree. The host is a property of where the process was
    created and never changes while it lives, so the file records it once and
    every later write of that file carries it forward rather than trusting the
    payload to repeat it: a dispatch publishes its claim before its launch is
    composed, and the full record that replaces the claim is built as its own
    mapping, so a payload written to an existing pointer arrives without the
    key and the file's own record of it is dropped. A pointer that predates
    this change has no recoverable launching
    host, so rewriting one never invents the rewriter's host on a file that
    already exists.
    """
    if "launcher_host" in payload:
        return payload
    if path.parent != live_dir():
        return payload
    if path.exists():
        host = _recorded_launch_host(path)
        if host is None:
            return payload
    else:
        host = socket.gethostname()
    if isinstance(payload, dict):
        payload["launcher_host"] = host
        return payload
    return {**payload, "launcher_host": host}


def _write_json(
    path: Path, payload: Mapping[str, Any], *, create_parents: bool = True
) -> None:
    """Write JSON atomically, so a reader never sees a half-written record.

    ``create_parents`` defaults on, which is what a pointer write needs: the
    live directory is where a dispatch publishes, and ``create_parents=False``
    is for a caller writing into a run's own directory, which a discard may
    remove. Materialising that directory would bring a discarded run's home
    back into being.
    """
    payload = _stamp_pointer_launch_host(path, payload)
    if path.parent == live_dir() and path.suffix == ".json":
        payload = _without_pointer_omitted_fields(payload)
        payload = _split_dispatch_detail(path, payload)
        payload = _split_node_body(path, payload)
        payload = _without_peer_list(payload)
    write_json_atomically(
        path,
        payload,
        indent=2,
        sort_keys=True,
        mode=0o600,
        ensure_ascii=True,
        create_parents=create_parents,
    )


class PointerLockHeldError(CrewError):
    """A pointer lock asked for without waiting is held by someone else.

    Raised only by a non-blocking take, so the caller that must not queue behind
    another holder — a resume beside a promotion — refuses rather than waits.
    """

    def __init__(self, run_id: str) -> None:
        super().__init__(f"the lock for {run_id!r} is held elsewhere")
        self.run_id = run_id


@contextmanager
def _pointer_lock(run_id: str, *, blocking: bool = True):
    """Serialise every read-modify-write cycle for one live pointer.

    ``blocking=False`` takes the lock only if it is free and raises
    :class:`PointerLockHeldError` otherwise, so a holder the caller must not queue
    behind (a promotion) is a refusal rather than a wait.
    """
    path = crew_home() / "locks" / f"{run_id}.lock"
    with ExitStack() as held:
        try:
            held.enter_context(exclusive_lock(path, blocking=blocking))
        except LockHeld as exc:
            raise PointerLockHeldError(run_id) from exc
        yield


def _mutate_pointer(
    run_id: str, mutation: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    """Apply one pointer mutation while holding its per-run lock."""
    with _pointer_lock(run_id):
        previous = read_pointer(run_id)
        previous_attempt = int(previous.get("attempt") or 1)
        acknowledged = previous.get(ACKNOWLEDGEMENT_FIELD)
        # The state the deferral was recorded against, not merely the state this
        # mutation started from, so a run that passes through a promotion phase
        # and on to a phase of its own is judged against what was acknowledged.
        acknowledged_state = (
            acknowledged.get("run_state")
            if isinstance(acknowledged, Mapping)
            and isinstance(acknowledged.get("run_state"), Mapping)
            else _acknowledgement_run_state(previous)
        )
        record = mutation(previous)
        if not acknowledged_state_holds(
            acknowledged_state, _acknowledgement_run_state(record)
        ):
            record.pop(ACKNOWLEDGEMENT_FIELD, None)
        current_attempt = int(record.get("attempt") or 1)
        if current_attempt > previous_attempt:
            record["attempt_budget_seconds"] = _attempt_budget_seconds(run_id, record)
        _write_json(pointer_path(run_id), record)
        return record


class QueueFull(CrewError):  # noqa: N818 - named as the refusal states it, beside BudgetHold
    """A project already holds its whole queue.

    The bound is the flight setting ``queue.max_requests``, so the refusal
    carries the project's counted held requests beside the bound it exceeded.
    Nothing is written: the check runs under the queue's own lock before the
    record is stored.
    """

    def __init__(
        self,
        *,
        project: str = "",
        session: str = "",
        held: int,
        cap: int,
    ) -> None:
        self.project = project
        self.session = session
        self.held = held
        self.cap = cap
        subject = (
            f"project {project}" if project else f"session {session or 'unidentified'}"
        )
        super().__init__(
            f"{subject} already holds {held} queued runs, at the "
            f"queue.max_requests bound of {cap}; a queued run launches when a "
            "slot frees"
        )


# The phases in which a request has been submitted but has not launched. A
# request in one of these still holds the priority points it was given; a
# launched, dropped or discarded request has returned them.
PRIORITY_HOLDING_PHASES: tuple[str, ...] = ("queued", "awaiting-upstream", "held")

# The phases a run's pointer carries once its worker delivered and nothing but
# a promotion remains. ``complete`` is the run that has just delivered; the
# promotion phases are the same run once a request for it is queued, because
# requesting rewrites the pointer's phase, and a coordinator reprioritising a
# delivered run usually does it while that request waits. A run's points return
# at launch, so a delivered run holds them again only when a coordinator spent
# the points there: the marker below is what ``crew queue reprioritise`` writes
# when it raises a delivered run, and the mark, never the phase alone, is what
# charges the session. Landing retires the pointer, which returns the points the
# same way every other departure does.
DELIVERED_POINTER_PHASES: tuple[str, ...] = (
    "complete",
    "promotion-requested",
    "promotion-waiting",
)
PRIORITY_DELIVERED_MARK = "priority_held_while_delivered"


class PriorityBudgetExceeded(CrewError):  # noqa: N818 - named as the refusal states it, beside QueueFull
    """A session's unlaunched priority points would pass its declared budget.

    The bound is the flight setting ``queue.priority_budget``. The refusal
    carries the session, the points already in use, the budget, the requests
    holding those points and the priority being asked for, so a coordinator
    reads which of its requests to lower rather than only that it is refused.
    Nothing is written: the check runs under the queue's own lock before the
    record is stored.
    """

    def __init__(
        self,
        *,
        session: str = "",
        in_use: int,
        budget: int,
        holders: Sequence[Mapping[str, Any]],
        requested: int,
    ) -> None:
        self.session = session
        self.in_use = in_use
        self.budget = budget
        self.requested = requested
        self.holders = [
            {
                "run_id": str(holder.get("run_id") or ""),
                "priority": _stored_priority(holder),
            }
            for holder in holders
        ]
        named = ", ".join(
            f"{holder['run_id'] or 'unidentified'} at {holder['priority']}"
            for holder in self.holders
        )
        super().__init__(
            f"session {session or 'unidentified'} has {in_use} of {budget} "
            f"priority points in use on its unlaunched requests "
            f"({named or 'none'}); a priority of {requested} would exceed the "
            "budget declared by queue.priority_budget"
        )


def _stored_priority(pointer: Mapping[str, Any]) -> int:
    """The points a request carries, as both its budget and its ranking read them.

    The definition belongs to the queue ordering, which is what ranks a request;
    this calls it rather than reading the fields a second way. Two readings of
    one pointer is how a request comes to be charged zero by its session's budget
    while the lane honours the points it holds, so this is a call and not a copy.
    """
    from reckon.crew.queue_order import _override

    return _override(pointer) or 0


def _holds_priority(pointer: Mapping[str, Any]) -> bool:
    """Whether this pointer's points are still charged to its session.

    A registered holder is a request that has not launched. A delivered run is
    the one non-launched case the marker above opens, because its points came
    back at launch and were spent there again by a reprioritise.
    """
    phase = str(pointer.get("phase") or "")
    if phase in PRIORITY_HOLDING_PHASES:
        return True
    return phase in DELIVERED_POINTER_PHASES and bool(
        pointer.get(PRIORITY_DELIVERED_MARK)
    )


def session_priority_in_use(
    session: str,
    *,
    live: Sequence[Mapping[str, Any]] | None = None,
    exclude_run_id: str = "",
    exclude_run_ids: Iterable[str] = (),
) -> tuple[int, list[dict[str, Any]]]:
    """The priority points a session holds on its unlaunched requests.

    Returns the total and the requests holding those points.

    The figures are read from the live pointers rather than a running tally, so
    a request removed by any route — launch, drop, discard, landing — returns
    its points with no second bookkeeping step to get wrong. A request the
    caller is about to rewrite is excluded by run id so its own points are not
    counted twice. A delivered run is charged only where a reprioritise placed
    points on it, which is what the marker records: its launch returned the
    points it was dispatched with, so a delivered run still holds them only
    because a coordinator spent them there.

    More than one request may be excluded, because one raise can be written
    under two names. A delivered run and the review composed for it are one
    charge: the raise is stored on the run so a reader sees what the
    coordinator asked for, and on the review because the review is the record
    admission ranks. The caller excludes both, so the session is charged once
    however many records carry the same points.
    """
    pointers = list_live() if live is None else live
    excluded = {str(exclude_run_id)} if exclude_run_id else set()
    excluded.update(str(run_id) for run_id in exclude_run_ids)
    holders: list[dict[str, Any]] = []
    total = 0
    for pointer in pointers:
        if str(pointer.get("session") or "") != str(session or ""):
            continue
        if not _holds_priority(pointer):
            continue
        if excluded and str(pointer.get("run_id") or "") in excluded:
            continue
        points = _stored_priority(pointer)
        if points <= 0:
            continue
        holder = dict(pointer)
        holder.setdefault("priority", points)
        holders.append(holder)
        total += points
    return total, holders


def require_priority_budget(
    session: str,
    priority: int,
    budget: int | None,
    *,
    live: Sequence[Mapping[str, Any]] | None = None,
    exclude_run_id: str = "",
    exclude_run_ids: Iterable[str] = (),
) -> None:
    """Refuse a priority that would take a session past its declared budget.

    An undeclared budget (``None``) bounds nothing. The check is a single pass
    over the session's unlaunched requests, so the refusal names exactly the
    figures the request would be charged against.
    """
    asked = max(int(priority or 0), 0)
    if budget is None or asked <= 0:
        return
    in_use, holders = session_priority_in_use(
        session,
        live=live,
        exclude_run_id=exclude_run_id,
        exclude_run_ids=exclude_run_ids,
    )
    if in_use + asked > budget:
        raise PriorityBudgetExceeded(
            session=session,
            in_use=in_use,
            budget=budget,
            holders=holders,
            requested=asked,
        )


# A queued request whose launch the admission pass is attempting is recorded
# here while its pointer is briefly absent, so a dispatch arriving in that gap
# reads the record and answers with the run being admitted rather than queueing
# a second copy of it.
ADMITTED_PHASE = "admitted"


def handover_dir() -> Path:
    """Directory of admission handovers, one JSON file per node being admitted."""
    return crew_home() / "handover"


def _node_identity(record: Mapping[str, Any]) -> tuple[str, str, str]:
    """The stable plan, section and node id, independent of mutable write paths."""
    node = record.get("node") or {}
    if not isinstance(node, Mapping):
        node = {}
    return (
        str(node.get("plan") or ""),
        str(node.get("section") or ""),
        str(node.get("id") or ""),
    )


def _matching_node_run(
    record: Mapping[str, Any], candidates: Iterable[dict[str, Any]]
) -> dict[str, Any] | None:
    """Prefer the same node, then a waiting implementation of the same scope.

    Node ids permit independent parts of a section to run in parallel. A
    different id is an alias only when it names the same write paths, while
    the same id can steer its own paths even onto another node's scope.
    """
    from reckon.crew.queue_admission import QUEUED_PHASE, WAITING_UPSTREAM_PHASES

    candidates = list(candidates)
    identity = _node_identity(record)
    for candidate in candidates:
        if _node_identity(candidate) == identity:
            return candidate
    node = record.get("node") or {}
    if (
        not all(identity[:2])
        or str(node.get("role") or record.get("role") or "implement") != "implement"
        or node.get("write_paths") is None
    ):
        return None
    paths = frozenset(node["write_paths"])
    for candidate in candidates:
        other = candidate.get("node") or {}
        if (
            candidate.get("phase") in (QUEUED_PHASE, *WAITING_UPSTREAM_PHASES, "held")
            and _node_identity(candidate)[:2] == identity[:2]
            and str(other.get("role") or candidate.get("role") or "implement")
            == "implement"
            and other.get("write_paths") is not None
            and frozenset(other["write_paths"]) == paths
        ):
            return candidate
    return None


def _handover_path(project: str, identity: tuple[str, str, str]) -> Path:
    key = hashlib.sha256("\x00".join((project, *identity)).encode("utf-8")).hexdigest()
    return handover_dir() / f"{key[:32]}.json"


def write_handover(
    pointer: Mapping[str, Any],
    *,
    admitted_by: Mapping[str, Any] | None = None,
) -> Path:
    """Record that the admission pass has taken this node's request.

    Written before the pass releases the queued pointer and cleared once the
    launched run's own pointer exists or the request has been put back, so the
    run is named on disk for the whole of that gap rather than for none of it.

    ``admitted_by`` names the pass that took the request. It is written here
    because this record is the only one that survives the gap: a launch whose
    pointer goes missing mid-launch leaves the supervisor with nothing else
    that says which pass launched it or when.
    """
    project = str(pointer.get("project") or "")
    path = _handover_path(project, _node_identity(pointer))
    record = dict(pointer)
    record["phase"] = ADMITTED_PHASE
    if admitted_by is not None:
        record["admitted_by"] = dict(admitted_by)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, record)
    return path


def find_handover(run_id: str) -> dict[str, Any] | None:
    """The handover record held for one run, or ``None`` when none is held.

    The handover is keyed by node identity rather than by run id, so a reader
    holding only the run id — the supervisor of a launch whose pointer has
    gone — finds it by walking the directory instead of recomputing a key from
    a node it may no longer be able to read.
    """
    directory = handover_dir()
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and str(data.get("run_id") or "") == run_id:
            return data
    return None


def clear_handover(pointer: Mapping[str, Any]) -> None:
    """Remove the handover record the admission pass wrote for one request."""
    path = _handover_path(str(pointer.get("project") or ""), _node_identity(pointer))
    with suppress(FileNotFoundError):
        path.unlink()


def list_handovers(project: str) -> list[dict[str, Any]]:
    """Read this project's admission handovers without changing any record."""
    directory = handover_dir()
    if not directory.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or str(data.get("project") or "") != project:
            continue
        records.append(data)
    return records


def sweep_handovers(keep_run_ids: Iterable[str]) -> list[str]:
    """Drop handover records whose run has no live pointer, returning their ids.

    A pass clears its own handover on every path, so a record left with no live
    pointer is one a process ended between writing it and clearing it. Called
    under the admit lock, so no handover in flight can be swept: the pass that
    owns the lock is the only one that could be mid-handover, and it does not
    sweep while it is.
    """
    kept = {str(run_id) for run_id in keep_run_ids}
    directory = handover_dir()
    if not directory.is_dir():
        return []
    removed: list[str] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            with suppress(OSError):
                path.unlink()
            continue
        run_id = str(data.get("run_id") or "") if isinstance(data, dict) else ""
        if run_id and run_id in kept:
            continue
        with suppress(OSError):
            path.unlink()
        if run_id:
            removed.append(run_id)
    return removed


def existing_node_run(
    project: str,
    *,
    plan: str,
    section: str,
    node_id: str,
    role: str = "implement",
    write_paths: Iterable[str] | None = None,
    include_handovers: bool = True,
) -> dict[str, Any] | None:
    """Find a node's run, or a waiting implementation with the same write paths.

    The node id stays authoritative when write paths change. Different ids
    match only a waiting request for the same plan, section and write paths;
    running and admitted nodes keep their own identity. The session is absent
    because identical work does not need another run under another coordinator.
    The admission pass excludes its own handover with ``include_handovers=False``.
    """
    node = {"plan": plan, "section": section, "id": node_id, "role": role}
    if write_paths is not None:
        node["write_paths"] = list(write_paths)
    candidates = [
        pointer
        for pointer in _list_live_records(project=project)
        if str(pointer.get("phase") or "") not in _TERMINAL_RUN_PHASES
    ]
    if include_handovers:
        candidates.extend(list_handovers(project))
    return _matching_node_run({"node": node}, candidates)


def store_brief(
    directory: Path, source: str | Path, *, block: str = "", name: str = ""
) -> Path:
    """Copy one brief's bytes into a run directory.

    The single place a brief's bytes reach a run directory. A source a launch
    re-composes — a run review's brief, which carries the head the reviewed
    tree carries now — is materialized first, so a reader naming that path
    reads the current text. ``block`` is appended to the copy when the source
    does not already carry it, and ``name`` overrides the stored file's name;
    otherwise the source's suffix is kept so the copy reads as the document it
    was.
    """
    from reckon.crew.dispatch_admission import _brief_carries_heading
    from reckon.crew.recovery_review_subject import materialize_run_review_brief

    path = Path(source).expanduser()
    materialize_run_review_brief(path)
    data = path.read_bytes()
    if block and not _brief_carries_heading(data):
        data = data + b"\n\n" + block.encode("utf-8")
    destination = directory / (name or f"brief{path.suffix or '.md'}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    return destination


def is_rebuilt_brief(path: Path) -> bool:
    """Whether a launch re-composes this brief instead of reading this file.

    A run review's brief is derived from the reviewed run's record, so a copy
    taken while a request waits freezes the head the reviewed tree carried
    then. The launch must compose it again from the head the tree carries at
    launch, so the queued path must not take a steering copy of it. The path
    shape and record read here are the ones ``materialize_run_review_brief``
    acts on; this asks the question without composing, because composing for
    the queue would write the same stale text it is meant to avoid.
    """
    if path.name not in REBUILT_BRIEF_NAMES:
        return False
    try:
        if run_dir(path.parent.name).resolve() != path.parent.resolve():
            return False
        record = read_pointer(path.parent.name)
    except (OSError, CrewError):
        return False
    return bool(str(record.get("run_id") or ""))


def _write_steering(run_id: str, brief: str) -> Path | None:
    """Copy a request's brief into its run directory as the launch-time text.

    A queued dispatch never reaches ``_store_brief`` — every queueing hold
    raises before it — so the queued path stores the steering copy itself,
    under the request's final run id. An existing ``steering.md`` is never
    overwritten: an in-place re-queue of the same node
    must leave the text a coordinator has since edited in place, because that
    file is what the launch reads.

    Three sources are left uncopied. One already lies inside the request's own
    run directory: it is the request's stored copy, so there is nothing for a
    second name to shadow. One is a run review's composed brief: a launch
    re-composes it from the reviewed tree's head, and a queue-time copy would
    freeze the head it carried then. One cannot be read: the launch is where
    the coordinator's own brief is refused, so an unreadable source here
    leaves no steering file and the request is held.
    """
    source = str(brief or "").strip()
    if not source:
        return None
    directory = run_dir(str(run_id))
    source_path = Path(source).expanduser()
    if source_path.is_absolute() and source_path.resolve().is_relative_to(
        directory.resolve()
    ):
        return None
    destination = directory / STEERING_FILE
    if destination.exists():
        return destination
    if is_rebuilt_brief(source_path):
        return None
    try:
        return store_brief(directory, source_path, name=STEERING_FILE)
    except OSError:
        return None


def _resolved_queue_max_requests(record: Mapping[str, Any]) -> int:
    """The project's queue depth from the resolved flight configuration."""
    from reckon import flight

    resolved = flight.resolve(
        str(record.get("project") or "") or None,
        checkout_path=str(record.get("repo") or "") or None,
    )
    return flight.queue_max_requests(resolved.config)


# The identity and delivery fields a steer preserves on a waiting request. A fresh
# dispatch names a manifest path for its own run directory, but the request
# already has a worker's manifest path, and repointing it after the worker was
# told where to write puts the manifest and the worker's stream in different
# directories. A scope alias keeps the waiting node id so a later repeat of
# that id can still steer its paths.
_REQUEUE_PRESERVED_NODE_FIELDS = ("manifest_path", "id")


def _merged_requeue(
    existing: Mapping[str, Any], record: Mapping[str, Any]
) -> dict[str, Any]:
    """The pointer a steer writes: the new request's fields over the waiting one's.

    A field the new record carries wins, so every steer a coordinator makes
    applies. A field only the waiting pointer carries is kept: a launch or an
    observation already wrote it, and a freshly composed request never carries
    it. ``node`` merges the same way, except for the fields named in
    :data:`_REQUEUE_PRESERVED_NODE_FIELDS`.
    """
    merged: dict[str, Any] = dict(existing)
    merged.update(record)
    # One figure describes the points a request holds, and both field names carry
    # it. A re-dispatch that names no points keeps the points the request already
    # held rather than zeroing them, and a named figure replaces it outright; the
    # older alias is rewritten to match so the two can never disagree.
    from reckon.crew.queue_order import _override

    named = record.get("priority")
    if not (isinstance(named, int) and not isinstance(named, bool) and named > 0):
        merged["priority"] = _override(existing) or 0
    if "priority_override" in merged:
        merged["priority_override"] = merged["priority"]
    held_node = existing.get("node")
    new_node = record.get("node")
    if isinstance(held_node, Mapping) or isinstance(new_node, Mapping):
        node = dict(held_node or {})
        node.update(dict(new_node or {}))
        if isinstance(held_node, Mapping):
            for field in _REQUEUE_PRESERVED_NODE_FIELDS:
                if field in held_node:
                    node[field] = held_node[field]
        merged["node"] = node
    return merged


def queue_dispatch(
    record: dict[str, Any],
    *,
    max_requests: int | None = None,
    cap: int | None = None,
    priority_budget: int | None = None,
) -> tuple[dict[str, Any], int | None]:
    """Store a held node once, sharing equal waiting implementation scopes.

    ``max_requests`` is the project's depth, ``queue.max_requests`` in flight
    configuration. A dispatch that would push the project past it is refused
    with :class:`QueueFull` before the record is stored, while a repeat
    dispatch of a node the project already has queued only updates that
    pointer and is never refused by the bound. Both the count and the requeue
    decision are taken under the queue's own lock, so two concurrent
    dispatches cannot both pass the check.

    ``cap`` is an optional session-scoped bound a caller may impose on top of
    the project's; no dispatch path derives one, because depth is a property of
    the project and admission ranks across sessions rather than rationing one.
    Both bounds are read under the same lock.

    A review is exempt from the bound: reviewing a delivered run is what lets
    it land, so it is the last dispatch the bound may refuse. A review is
    neither refused when the project holds its whole queue nor counted against
    it, so a project's queued reviews do not shrink its room for
    implementation.

    A dispatch of a node whose request is already being admitted, or whose run
    is otherwise in flight, writes nothing: the existing run is returned with
    its phase and ``None`` for the position, because a run that is not queued is
    ordered nowhere in the admission queue.

    A node's own launch claim is not such a run. A dispatch publishes its claim
    from the moment it has a run id — before the bound read that sends it here
    when the lane has no room — so the pointer naming this very run id is the
    dispatch's own pending launch, and answering it would return the request to
    itself instead of storing it. That pointer is skipped; every other run of
    the node still answers as before.
    """
    lock = crew_home() / "locks" / "queued-dispatch.lock"
    with ExitStack() as stack:
        stack.enter_context(exclusive_lock(lock))
        project = str(record["project"])
        own_run_id = str(record.get("run_id") or "")
        live = _list_live_records(project=project)
        # Depth and node identity are the project's, but the priority budget is
        # the session's: points it has placed on requests in another project are
        # the same points, and reading only this project's pointers is how two
        # submissions of 6 and 5 both pass a budget of 10.
        session_live = _list_live_records()
        current = _matching_node_run(
            record,
            (
                pointer
                for pointer in live
                if str(pointer.get("phase") or "") not in _TERMINAL_RUN_PHASES
                and (
                    pointer.get("phase") == "queued"
                    or str(pointer.get("run_id") or "") != own_run_id
                )
            ),
        )
        existing = current if current and current.get("phase") == "queued" else None
        if current is not None and existing is None:
            return dict(current), None
        existing_run_id = str(existing["run_id"]) if existing is not None else None
        requeued = False
        if existing_run_id is not None:
            with _pointer_lock(existing_run_id):
                if pointer_path(existing_run_id).exists():
                    current = read_pointer(existing_run_id)
                    if current.get("phase") != "queued":
                        raise CrewError(
                            f"queued run {existing_run_id!r} changed phase; "
                            "retry dispatch"
                        )
                    record["run_id"] = existing_run_id
                    from reckon.crew.queue_order import readable_queued_at

                    record["queued_at"] = readable_queued_at(
                        current, now=datetime.now(UTC)
                    )
                    record["created_at"] = current["created_at"]
                    record = _merged_requeue(current, record)
                    # A re-queue that raises the request's priority spends the
                    # session's budget for the difference, judged against the
                    # other requests it holds; a re-queue that keeps or lowers
                    # it is charged nothing.
                    require_priority_budget(
                        str(record.get("session") or ""),
                        _stored_priority(record),
                        priority_budget,
                        live=session_live,
                        exclude_run_id=existing_run_id,
                    )
                    requeued = True
                    _write_json(pointer_path(existing_run_id), record)
                # A pointer that vanished between the scan and this lock was
                # discarded underneath the re-queue: fall through and queue
                # afresh rather than reading a pointer that is gone.
        if not requeued:
            from reckon.crew.queue_admission import (
                QUEUED_PHASE,
                WAITING_UPSTREAM_PHASES,
            )
            from reckon.crew.recovery_review_delivery import _is_review_run

            # A new request spends its session's priority budget; a re-queue
            # keeps the points the request already held, so it is charged
            # nothing and checked against nothing. The check runs under the
            # queue's own lock, beside the depth check, so two concurrent
            # submissions cannot both pass the same budget.
            require_priority_budget(
                str(record.get("session") or ""),
                _stored_priority(record),
                priority_budget,
                live=session_live,
            )

            if not _is_review_run(record):
                bound = (
                    max_requests
                    if max_requests is not None
                    else _resolved_queue_max_requests(record)
                )
                held = sum(
                    1
                    for pointer in live
                    if pointer.get("phase") in (QUEUED_PHASE, *WAITING_UPSTREAM_PHASES)
                    and str(pointer.get("project") or project) == project
                    and not _is_review_run(pointer)
                )
                if held >= bound:
                    raise QueueFull(
                        project=project,
                        session=str(record.get("session") or ""),
                        held=held,
                        cap=bound,
                    )
                if cap is not None:
                    session = str(record.get("session") or "")
                    session_held = sum(
                        1
                        for pointer in live
                        if pointer.get("phase") == "queued"
                        and str(pointer.get("session") or "") == session
                        and not _is_review_run(pointer)
                    )
                    if session_held >= cap:
                        raise QueueFull(session=session, held=session_held, cap=cap)
            run_id = str(record["run_id"])
            # The queue is ordered by arrival, so a pointer is never written
            # without an arrival every reader can parse: a caller that supplies
            # none has this writer's moment stamped in. One unplaceable pointer
            # would otherwise stop every ordering pass.
            from reckon.crew.queue_order import readable_queued_at

            record["queued_at"] = readable_queued_at(record, now=datetime.now(UTC))
            with _pointer_lock(run_id):
                _write_json(pointer_path(run_id), record)
        # A request is checked for review when it enters the queue: the
        # digests of the text it was dispatched for are stamped here, from
        # the plan as this dispatch wrote it, so later admission compares
        # the plan against this request's own contract rather than against
        # whatever the plan says at its first pass.
        from reckon.crew.queue_admission import record_review_contract

        record_review_contract(record)
        _write_steering(
            str(record["run_id"]),
            str(dict(record.get("node") or {}).get("brief") or ""),
        )
        from reckon.crew.queue_order import admission_order

        live = _list_live_records(project=str(record["project"]))
        queued = [pointer for pointer in live if pointer.get("phase") == "queued"]
        order = admission_order(queued, live, now=datetime.now(UTC))
        position = next(
            index
            for index, pointer in enumerate(order, 1)
            if pointer["run_id"] == record["run_id"]
        )
        return record, position


#: The sentence a resume advice uses to state the allowance for its attempt.
#: The scanner finds the span in the prose; the span's own value is read by the
#: crew's one duration parser, so an advice and a node declaration agree about
#: what a duration means.
_RESUME_BUDGET = re.compile(
    r"\b(?:time\s+)?(?:budget|fence)\s+(?:is\s+)?"
    r"(?:extended|extends?)\s+(?:to|by)\s+"
    r"(?P<amount>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>seconds?|minutes?|hours?|s|m|h)\b",
    re.IGNORECASE,
)


def _attempt_budget_seconds(run_id: str, record: Mapping[str, Any]) -> int | None:
    """Resolve the finite allowance stated for the newly launched attempt."""
    node = record.get("node") or {}
    try:
        default = parse_duration(str(node.get("time_budget") or ""))
    except CrewError:
        default = None
    if record.get("attempt_kind") != "resume":
        return default
    turn = record.get("resumed_turn")
    try:
        advice = (run_dir(run_id) / f"resume-{int(turn)}-advice.txt").read_text()
    except (OSError, TypeError, ValueError):
        return default
    match = _RESUME_BUDGET.search(advice)
    if match is None:
        return default
    stated = f"{match.group('amount')}{match.group('unit')[0].lower()}"
    try:
        return parse_duration(stated)
    except CrewError:
        return default


# Live pointers are re-read by every follower and producer on every pass, and
# on a shared filesystem those reads were nearly all of a follower's I/O: each
# of about sixty pointers, tens of kilobytes apiece, re-read every second or so
# by every follower on the node. A pointer whose inode, size and timestamps are
# unchanged holds the bytes last read, so its text is kept per process keyed by
# that identity and the file is opened again only when the identity moves. The
# text, not the parsed object, is kept here, so every caller still receives a
# dict of its own to change. The record decoded from that text is memoised by
# the repository's one memoising owner, ``file_memo``, keyed by the same stat
# identity, so a listing that finds the identity unchanged decodes nothing and
# pays no copy: the record is handed out as that owner's read-only view, and the
# single-pointer reader copies it once for the callers that change what they read.
_POINTER_TEXT: dict[str, tuple[tuple[int, int, int, int, int], str]] = {}
_POINTER_TEXT_LOCK = threading.Lock()

#: The unreduced text of a legacy pointer, kept only for the runs whose node
#: body is actually asked for. A pointer written after the body moved names its
#: body file and never reaches this store.
_POINTER_BODY_TEXT: dict[str, tuple[tuple[int, int, int, int], str]] = {}

#: The memo kind under which ``file_memo`` keeps a live pointer's decoded record.
_POINTER_RECORD_KIND = "live_pointer_record"


_JSON_WHITESPACE = " \t\r\n"


def _json_string_end(text: str, start: int) -> int:
    """The index just past the JSON string literal opening at ``start``."""
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            return index + 1
        index += 1
    return len(text)


def _json_value_end(text: str, start: int) -> int:
    """The index just past the JSON value beginning at ``start``."""
    if start >= len(text):
        return start
    if text[start] == '"':
        return _json_string_end(text, start)
    if text[start] in "{[":
        depth = 0
        index = start
        while index < len(text):
            char = text[index]
            if char == '"':
                index = _json_string_end(text, index)
                continue
            if char in "{[":
                depth += 1
            elif char in "}]":
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
        return len(text)
    index = start
    while index < len(text) and text[index] not in ",}]":
        index += 1
    return index


#: The member paths a listing drops before it decodes a pointer. A pointer
#: written before a field was moved still carries it inline, and every
#: fleet-state derivation re-reads the directory: reading it back to hand it to
#: a decoder that has no reader for it is the whole cost. The bytes are read
#: either way; what this saves is the decode.
POINTER_OMITTED_PATHS: tuple[tuple[str, ...], ...] = (
    ("clone_matches",),
    ("peer_channel", "peers"),
    *(("node", name) for name in NODE_BODY_FIELDS),
)


def _object_members(text: str, opening: int) -> list[tuple[str, int, int, int]]:
    """Each member of the JSON object whose ``{`` is at ``opening``.

    Answers, in order, the member's name and the spans of its key and value.
    An object this scanner cannot read — not an object, a truncated value, a
    malformed key — answers an empty list, and the caller then leaves the text
    as it arrived.
    """
    members: list[tuple[str, int, int, int]] = []
    index = opening + 1
    while index < len(text):
        char = text[index]
        if char in _JSON_WHITESPACE or char == ",":
            index += 1
            continue
        if char == "}":
            return members
        if char != '"':
            return []
        key_end = _json_string_end(text, index)
        try:
            name = json.loads(text[index:key_end])
        except ValueError:
            return []
        if not isinstance(name, str):
            return []
        probe = key_end
        while probe < len(text) and text[probe] in _JSON_WHITESPACE:
            probe += 1
        if probe >= len(text) or text[probe] != ":":
            return []
        value = probe + 1
        while value < len(text) and text[value] in _JSON_WHITESPACE:
            value += 1
        end = _json_value_end(text, value)
        if end <= value:
            return []
        members.append((name, index, value, end))
        index = end
    return []


def _reduced_object(
    text: str, opening: int, paths: Sequence[tuple[str, ...]]
) -> str | None:
    """``text[opening:]``'s object with every declared member path cut out.

    Rebuilt rather than spliced, because a path may name a member of a member
    and the inner cut moves every span after it. The rebuild only feeds a
    decoder, so the separators it chooses cost nothing. ``None`` is the answer
    for an object the scanner cannot read, or for a nesting that does not
    resolve to an object; the caller then decodes the original text.
    """
    members = _object_members(text, opening)
    close = _json_value_end(text, opening)
    if not members:
        if text[opening + 1 : close - 1].strip():
            return None
        return "{}"
    kept: list[str] = []
    for name, _key_start, value_start, value_end in members:
        matching = [path for path in paths if path[0] == name]
        if any(len(path) == 1 for path in matching):
            continue
        value = text[value_start:value_end]
        nested = [path[1:] for path in matching if len(path) > 1]
        if nested:
            inner = value.find("{")
            if inner < 0:
                return None
            reduced = _reduced_object(value, inner, nested)
            if reduced is None:
                return None
            value = value[:inner] + reduced + value[_json_value_end(value, inner) :]
        kept.append(f"{json.dumps(name, ensure_ascii=True)}: {value}")
    return "{" + ", ".join(kept) + "}"


def _pointer_text_without_omitted_members(text: str) -> str:
    """``text`` with every omitted member path cut out of its object.

    A pointer written before this reader existed still holds the fields on
    disk, and every fleet-state derivation re-reads the directory: reading
    them back to hand them to a decoder that has no reader for them is the
    whole cost. The bytes are read either way; what this saves is the decode.

    A text this cannot reduce — not one object, a scanner surprise — is returned
    exactly as it arrived, and the caller parses the reduction before it is
    offered, so an unexpected shape costs a decode rather than a pointer.
    """
    if not any(f'"{path[0]}"' in text for path in POINTER_OMITTED_PATHS):
        return text
    opening = text.find("{")
    if opening < 0:
        return text
    reduced = _reduced_object(text, opening, POINTER_OMITTED_PATHS)
    if reduced is None:
        return text
    return text[:opening] + reduced + text[_json_value_end(text, opening) :]


def _pointer_text(path: Path) -> tuple[tuple[int, int, int, int, int], str]:
    """A pointer's text and the stat identity it was read at.

    The text is kept without the fields no live pointer reader asks for, so a
    pointer left on disk by an older writer costs its decoder no more than a
    current one. The reduction is parsed here before it is kept: a text this
    reader cannot reduce is parsed as it is, rather than one pointer dropped
    from every listing by a scanner that misjudged it.

    The identity is the file's own — ``file_memo.signature_from_stat``'s — and
    it is taken before the text is read and returned beside it, because the
    record memoised from that text has to be stored under it. A writer replaces
    a pointer by rename, and an identity taken after the read can already
    describe the file that replaced it: the record of these bytes kept under
    that one would answer every later listing. The store is given this identity
    instead, and keeps nothing when the file has moved past it, so a text read
    as its file was replaced costs one listing's staleness rather than a record
    pinned to the replacement's identity.

    Raises ``FileNotFoundError`` for a pointer that is gone, as a direct read
    would, and forgets whatever was kept for it.
    """
    key = str(path)
    try:
        info = path.stat()
    except FileNotFoundError:
        with _POINTER_TEXT_LOCK:
            _POINTER_TEXT.pop(key, None)
        raise
    identity = _pointer_identity(info)
    with _POINTER_TEXT_LOCK:
        kept = _POINTER_TEXT.get(key)
    if kept is not None and kept[0] == identity:
        return kept
    text = path.read_text()
    reduced = _pointer_text_without_omitted_members(text)
    if reduced is not text:
        try:
            json.loads(reduced)
        except ValueError:
            reduced = text
    with _POINTER_TEXT_LOCK:
        _POINTER_TEXT[key] = (identity, reduced)
    return (identity, reduced)


def _pointer_node_body(run_id: str) -> dict[str, Any]:
    """A legacy pointer's inline node body, read only when the body is asked for.

    Only a pointer written before the body was moved needs this: such a record
    names no body file, so the file itself is the one place its fields still
    exist. The text is kept under the file's stat identity so a pass that asks
    about the same legacy pointer twice decodes it once, and the reduction the
    listing uses is skipped here because the reduction is exactly what removed
    these fields.
    """
    if not run_id:
        return {}
    path = pointer_path(run_id)
    try:
        info = path.stat()
    except OSError:
        return {}
    identity = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    with _POINTER_TEXT_LOCK:
        kept = _POINTER_BODY_TEXT.get(str(path))
    if kept is not None and kept[0] == identity:
        text = kept[1]
    else:
        try:
            text = path.read_text()
        except OSError:
            return {}
        with _POINTER_TEXT_LOCK:
            _POINTER_BODY_TEXT[str(path)] = (identity, text)
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(data, Mapping):
        return {}
    node = data.get("node")
    if not isinstance(node, Mapping):
        return {}
    return {name: node[name] for name in NODE_BODY_FIELDS if name in node}


def _pointer_record(path: Path) -> Any:
    """A pointer's decoded record, decoded only when its identity has moved.

    A listing is a pass, and a pass that finds every pointer's stat identity
    where the previous pass left it decodes none of them. The parse is memoised
    by ``file_memo``, the repository's one owner of parse-per-stat-identity, so
    this listing shares its store with every other reader rather than keeping a
    second cache beside it.

    The text is fetched here before the parse is looked up, and the fetch stats
    the file even when the text itself is kept: a pointer unlinked between the
    directory scan and this call raises from that stat, so the listing drops it
    as a listing that read every text dropped it, and an unchanged pass reads no
    text and decodes nothing.

    The store is given the identity that text was read at rather than one taken
    here, because writers replace a pointer by rename: a stat taken after the
    read can already describe the replacing file, and the record of the text
    just read would then be kept under that file's identity and answer every
    listing until the pointer moved again. Handed the read's own identity, the
    store answers only from what it kept for that identity and keeps nothing
    when the file has moved on, so the next listing decodes the new text.

    The record comes back as one shallow copy of that owner's view, so a reader
    that stamps a field of the record it was handed cannot reach the memo every
    later listing reads. A reader that changes a pointer reads it through
    :func:`read_pointer`, whose copy is deep enough for the nested fields those
    readers change.
    """
    try:
        identity, text = _pointer_text(path)
        with file_memo.read_only_region():
            record = file_memo.memoized(
                _POINTER_RECORD_KIND,
                path,
                lambda: json.loads(text),
                identity=identity,
            )
            return dict(record)
    except OSError:
        # A pointer that cannot be stat'ed or read keeps no text, so the next
        # listing that finds it again reads whatever is on disk then.
        with _POINTER_TEXT_LOCK:
            _POINTER_TEXT.pop(str(path), None)
        raise


#: The lease this node's station keeps under the node-local runtime root. Its
#: record is the repository's own lease record, read through the mechanism that
#: writes it, so there is one reader of that format rather than two.
_STATION_PID_LOCK = threading.Lock()
#: The station pid last read, under the lease file's stat identity. The lease is
#: renewed every few seconds, so an identity change — not a clock — is what
#: makes this read again.
_STATION_PID: dict[str, tuple[tuple[Any, ...], int | None]] = {}


def station_lease_path() -> Path | None:
    """The lease file this host's station writes, or None when the node has none."""
    lease = _station_lease()
    return None if lease is None else lease.path


def _station_lease() -> HostLease | None:
    """The lease this host's station keeps, named the way the station names it."""
    from reckon.crew.dispatch_watch import session_host_runtime_root
    from reckon.crew.station import station_lease as station_lease_of_this_root

    root = session_host_runtime_root()
    if root is None:
        return None
    return station_lease_of_this_root(Path(root))


def _no_renewal_age() -> float:
    """A clock that reads before every recorded lease, so none is aged out.

    ``HostLease.holder`` applies the claim rule, and the rule ages a lease out
    after ``LEASE_STALE_SECONDS`` so a successor may take it. That is the right
    question for claiming one and the wrong one for naming a process that is
    still running, so the record is read through this clock instead.
    """
    return 0.0


def _station_holder(lease: HostLease) -> LeaseHolder | None:
    """The station's recorded holder, read whatever its renewal age.

    The holder a lease names is a fact about the file; whether that process is
    still the one it wrote is a separate question, settled by
    ``process_runs_here`` beside the caller. Reading the record through a clock
    that ages nothing keeps the two apart, so a station whose renewal stalled
    while its interpreter was busy is still named.
    """
    reader = HostLease(
        lease.path.parent.parent,
        lease.path.stem,
        local_host(),
        os.getpid(),
        "",
        clock=_no_renewal_age,
    )
    return reader.holder()


def station_pid_on_this_host() -> int | None:
    """The pid this host's station recorded for itself, or None.

    The station is the one writer on a station's lease and it names itself
    there, so its holder is the only record that says which process here is the
    station. Two questions decide the answer, and both are the lease mechanism's
    own: whether this host holds the lease at all — a lease another node wrote
    says nothing about this node's process table — and whether the pid it names
    is still the process that wrote it, which ``process_runs_here`` settles from
    the start tick and the process table recorded beside the pid. Renewal age is
    deliberately not one of them: the lease mechanism ages a lease out after
    ``LEASE_STALE_SECONDS`` so a successor may claim it, but a busy holder's
    renewing thread waits on its interpreter — the state the mechanism names
    beside its own running-holder test — so a station whose renewal stalled is
    still the station. Reading it as no station would hand its pid to ``crew
    stop``, which would end every session's fleet.
    """
    lease = _station_lease()
    if lease is None:
        return None
    path = lease.path
    try:
        info = path.stat()
    except OSError:
        return None
    identity = _pointer_identity(info)
    key = str(path)
    with _STATION_PID_LOCK:
        kept = _STATION_PID.get(key)
    if kept is not None and kept[0] == identity:
        return kept[1]
    holder = _station_holder(lease)
    resolved: int | None = None
    if (
        holder is not None
        and holder.host == local_host()
        and process_runs_here(
            pid=holder.pid,
            pid_start=holder.pid_start,
            pid_namespace=holder.pid_namespace,
        )
    ):
        resolved = holder.pid
    with _STATION_PID_LOCK:
        _STATION_PID[key] = (identity, resolved)
    return resolved


def pid_belongs_to_the_station(pid: object) -> bool:
    """Whether this pid names the station of the host taking the reading.

    The station holds every session's claims and outlives every run. It is also
    the process a resume or a review pays for a launch without giving up, so a
    record that names it names the door that started something rather than
    anything of the run: signalling that pid ends the node's whole fleet of
    worktrees instead of the run the record belongs to.

    A pid is compared only inside the process table that issued it: the lease
    records the namespace its holder ran in, and a number read from another
    table addresses a different process, so no match there is claimed.
    """
    if isinstance(pid, bool) or not isinstance(pid, int):
        return False
    station = station_pid_on_this_host()
    return station is not None and station == pid


def _pointer_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """The identity a pointer's bytes are recognised by when it is read again.

    The identity is ``file_memo``'s — the device, inode, size and both change
    stamps — because that owner is the one that keeps a parse against it, and a
    listing hands it the identity the text was read at. Taken from a stat the
    caller has already made, so a reader that needs both the identity and
    something else about the same observation stats the file once. A writer
    that replaces a pointer moves it, so a value kept under one identity is the
    file's content until the file moves.
    """
    return file_memo.signature_from_stat(info)


def pointer_as_read(data: Mapping[str, Any]) -> dict[str, Any]:
    """The record a by-id read answers with, holding no station pid.

    The node's body now lives in the run's own file once it has been moved
    there, and this is the reader every caller that changes a pointer takes, so
    the definition is hydrated here: those callers read one shape whichever way
    the pointer was written, while a listing still returns the slim record it
    decoded because every fleet-state derivation pays for what it lists.

    A caller comparing a listing against a later by-id read puts the listing
    through this reader first, because the two readings of one unchanged
    pointer differ in shape and in nothing else.

    A record naming this host's station names no process of the run. Every
    launch made from inside the station's own long-lived process is recorded
    through a seam that may hand back the launcher, so the pointer can carry the
    station's pid where the supervisor's belongs; read as written, that pid
    makes ``crew stop``, ``crew discard`` and every liveness reading aim at the
    process that holds every session's claims. An attempt record read as naming
    no process points at nothing the reading host issued, so the process table
    probe has no pid of this host's to answer for.

    This reader's callers change what they read — a resume marks its own
    pointer, an admission pass rewrites one — so the copy is deep and taken
    here, once for the one run asked about, rather than being charged to every
    pointer of every pass that only reads the listing. Deep because what those
    callers change is nested: the dispatch options and the section records
    inside the document are shared by a shallow copy with the memoised view
    every later listing reads, and a shallow stamp would reach it.
    """
    record = copy.deepcopy(data)
    if isinstance(record.get("node"), Mapping):
        record["node"] = node_definition(record)
    if not pid_belongs_to_the_station(record.get("pid")):
        return record
    record.pop("pid", None)
    record.pop("pid_start_time", None)
    return record


def read_pointer(run_id: str) -> dict[str, Any]:
    """Read one run's live pointer, or say which run is unknown.

    The document is decoded only when its stat identity has moved: a listing
    that finds every pointer where its previous pass left it decodes none, and
    a by-id read of a pointer an earlier listing decoded answers from the same
    memo without reading the file. The record carries no station pid for the
    reason :func:`pointer_as_read` states, and it is left on disk for whatever
    watchdog wrote it.
    """
    path = pointer_path(run_id)
    try:
        data = _pointer_record(path)
    except FileNotFoundError:
        raise CrewError(f"no live run {run_id!r} (looked in {path})") from None
    except ValueError as exc:
        raise CrewError(
            f"live pointer for {run_id!r} is not valid JSON — {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise CrewError(f"live pointer for {run_id!r} does not hold an object")
    return pointer_as_read(data)


def recorded_dispatch_overrides(record: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the ``--set`` overrides a run was dispatched with, if any.

    The one reader of a run's recorded dispatch overrides. Every command that
    resolves flight config under the policy the original dispatch answered —
    resume, redispatch and the queued-admission pass — calls this, so a run
    moved through any door runs under the same overrides. A record that carries
    none resolves as the base policy.
    """
    options = record.get("dispatch_options") or {}
    return tuple(options.get("overrides") or ())


def _list_live_records(
    *, project: str | None = None, phase: str | None = None
) -> list[dict[str, Any]]:
    """Read matching live pointers without publishing watcher transitions."""
    directory = live_dir()
    if not directory.is_dir():
        return []
    records = []
    paths = sorted(directory.glob("*.json"))
    present = {str(path) for path in paths}
    with _POINTER_TEXT_LOCK:
        for key in [
            key
            for key in _POINTER_TEXT
            if key not in present and Path(key).parent == directory
        ]:
            del _POINTER_TEXT[key]
    for path in paths:
        try:
            data = _pointer_record(path)
        except FileNotFoundError:
            continue
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if project is not None and str(data.get("project") or "") != project:
            continue
        if phase is not None and str(data.get("phase") or "") != phase:
            continue
        records.append(data)
    return records


# Each cooperative tick returns control within this interval plus the cost of
# the pointer already being processed. No partial population is published.
PRODUCER_TICK_SECONDS = 25.0


class _ProducerTickExpired(BaseException):
    """Cancel a tick through best-effort handlers at a pointer boundary."""


@dataclass
class _ProducerTick:
    stops_at: float
    configs: dict[str, Mapping[str, Any]] = field(default_factory=dict)


_PRODUCER_TICK: ContextVar[_ProducerTick | None] = ContextVar(
    "producer_tick", default=None
)


@contextmanager
def _producer_tick():
    token = _PRODUCER_TICK.set(_ProducerTick(time.monotonic() + PRODUCER_TICK_SECONDS))
    try:
        yield
    finally:
        _PRODUCER_TICK.reset(token)


def _tick_pointers(pointers):
    """Check the active tick's clock before starting another pointer."""
    for pointer in pointers:
        tick = _PRODUCER_TICK.get()
        if tick is not None and time.monotonic() >= tick.stops_at:
            raise _ProducerTickExpired
        yield pointer


def resolved_tick_config(
    project: str, config: Mapping[str, Any] | None = None
) -> Mapping[str, Any]:
    """Resolve each project's flight once inside a tick, freshly outside it."""
    if config is not None:
        return config
    from reckon import flight

    tick = _PRODUCER_TICK.get()
    if tick is None:
        return flight.resolve(project=project).config
    if project not in tick.configs:
        tick.configs[project] = flight.resolve(project=project).config
    return tick.configs[project]


def list_live(
    *, project: str | None = None, phase: str | None = None
) -> list[dict[str, Any]]:
    """Return matching live pointers, newest run id last.

    The pointers are returned as they are stored: a liveness probe taken here is
    never written into ``process_alive``. A pid answers only on the host that
    issued it, while the crew home is shared across login nodes, so a value
    written into that key would be read back by the classifier as its own
    observer's answer on a host that never issued the pid — from which a live
    worker on another machine reads dead.

    A consumer that reports a run's liveness derives it where it reads it,
    through ``recovery.local_liveness`` or ``recovery.classify_pointer`` — which
    reads it and supplies the row the fleet, the directory, the query and the
    ticker all render — the one reading that asks the process table only when
    the record's ``launcher_host`` is the reading host. ``record_process_alive``
    is the bare probe beneath that gate: it asks this host's table about
    whatever pid the record carries and performs no host check of its own, so it
    may be used only where the pid's presence on this host is already
    established — ``dispatch`` probing the process it has just spawned, say.

    Each record is that pass's read-only view of the memo the listing shares
    with every other reader, so a pass costs no copy per pointer; a caller that
    must change a record reads it through ``read_pointer``, which hands back the
    caller's own copy.
    """
    records = _list_live_records(project=project, phase=phase)
    if project is not None and phase is None:
        _publish_watch_stream(project, records)
    return records


@dataclass(frozen=True)
class _LiveScopeClaim:
    """One normalized repository-relative path held by a live pointer."""

    run_id: str
    node_id: str
    path: str
    declared_path: str
    derived_from: str | None = None
    # When the run published the claim, and whether it has passed its own
    # admission and launched. The dispatch scope check orders two racing claims
    # by these, so they travel with the claim into that check rather than being
    # dropped when it is rebuilt from the read model.
    registered_at: str = ""
    launched: bool = False
    # Whether this claim still fences its path, judged by the same rule the
    # dispatch scope check applies (a stopped run holding no unintegrated work
    # is walked past), so a reader of the registry reaches the enforcer's
    # disposition rather than a stricter one of its own. The reason travels
    # with the verdict so a disregarded claim does not read as a bare false.
    binding: bool = True
    disposition_reason: str = ""
    # The runs a stopped holder admitted onto its chain tip. A stacked claim
    # still binds — it is the holder's, and no one else may take those paths —
    # so a reader of this row needs the descendants named beside that binding
    # to know which live runs now carry the holder's commits.
    stacked_runs: tuple[str, ...] = ()
    # What the stacked-dispatch exception reads off a stopped holder: the work
    # it holds, the worktree whose head is its chain tip, and the base its own
    # dispatch was cut from.
    unintegrated: tuple[str, ...] = ()
    worktree: str = ""
    base_sha: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Return the stable read-model representation of this claim."""
        claim = {
            "path": self.path,
            "run_id": self.run_id,
            "node": self.node_id,
            "declared_path": self.declared_path,
            "binding": self.binding,
            "disposition_reason": self.disposition_reason,
        }
        if self.derived_from is not None:
            claim["derived_from"] = self.derived_from
        if self.stacked_runs:
            claim["stacked_runs"] = list(self.stacked_runs)
        return claim


# Each path one admission pass resolves, and what it resolved to. Every launch
# checks its scope against every live pointer's declared paths, and resolving
# each of them walks the path on shared storage: on 14 November that was about
# an eighth of each launch. Symlinks under a checkout do not move between two
# launches of one pass, so inside a pass one path is resolved once; outside a
# pass nothing is kept and every caller resolves as before.
_RESOLVED_PATHS: ContextVar[dict[str, Path] | None] = ContextVar(
    "reckon_resolved_paths", default=None
)


@contextmanager
def resolution_scope():
    """Resolve each path once for the length of the block, such as one admission pass."""
    token = _RESOLVED_PATHS.set({})
    try:
        yield
    finally:
        _RESOLVED_PATHS.reset(token)


def resolved_path(path: Path) -> Path:
    """``path.resolve()``, kept for the enclosing :func:`resolution_scope` if one is open."""
    memo = _RESOLVED_PATHS.get()
    if memo is None:
        return path.resolve()
    key = str(path)
    found = memo.get(key)
    if found is None:
        found = path.resolve()
        memo[key] = found
    return found


def _repository_relative_scope(path: str, repo: Path | None) -> str | None:
    """Normalize an in-repository scope to a repository-relative POSIX path.

    A symlink anywhere under the path is followed and a ``..`` segment is
    applied before the in-repository test, so a path that reaches a file
    through a symlink and one that climbs and returns normalise to the same
    spelling rather than the one the caller happened to write.

    No repository named, the boundary cannot be measured: an absolute path,
    which needs a boundary to be told against, yields ``None``; a path that is
    already repository-relative or climbs above the root is read by its own
    shape and returned normalized.
    """
    if repo is None:
        if not str(path or "").strip():
            return None
        raw = Path(path).expanduser()
        if raw.is_absolute():
            return None
        text = os.path.normpath(str(raw))
        if text == ".." or text.startswith(".." + os.sep):
            return None
        return Path(text).as_posix()
    raw = Path(path).expanduser()
    resolved = resolved_path(raw if raw.is_absolute() else repo / raw)
    try:
        relative = resolved.relative_to(repo)
    except ValueError:
        return None
    return relative.as_posix()


def _scopes_overlap(first: str, second: str) -> bool:
    """Return whether either normalized path contains the other by component."""
    first_parts = Path(first).parts
    second_parts = Path(second).parts
    common = min(len(first_parts), len(second_parts))
    return first_parts[:common] == second_parts[:common]


def _scope_contains(container: str, path: str) -> bool:
    """Return whether one normalized path contains another by component."""
    container_parts = Path(container).parts
    path_parts = Path(path).parts
    return path_parts[: len(container_parts)] == container_parts


def _normalized_derivations(
    derivations: Mapping[str, Iterable[str]] | None,
    repo: Path,
) -> dict[str, tuple[str, ...]]:
    """Normalize the repository's source-to-generated path relationships."""
    normalized: dict[str, tuple[str, ...]] = {}
    for source, generated in sorted((derivations or {}).items()):
        source_path = _repository_relative_scope(str(source), repo)
        if source_path is None:
            raise CrewError(
                f"project derivation source {source!r} is outside repository {repo}"
            )
        outputs: list[str] = []
        for output in generated:
            output_path = _repository_relative_scope(str(output), repo)
            if output_path is None:
                raise CrewError(
                    f"project derivation output {output!r} is outside repository {repo}"
                )
            outputs.append(output_path)
        normalized[source_path] = tuple(sorted(set(outputs)))
    return normalized


def _expanded_scope_paths(
    paths: Iterable[str],
    repo: Path,
    derivations: Mapping[str, Iterable[str]] | None,
) -> list[tuple[str, str, str | None]]:
    """Expand declared paths through transitive source-to-generated relations."""
    relationships = _normalized_derivations(derivations, repo)
    expanded: dict[str, tuple[str, str | None]] = {}
    for raw_path in paths:
        declared = _repository_relative_scope(str(raw_path), repo)
        if declared is None:
            raw = Path(str(raw_path)).expanduser()
            absolute = resolved_path(
                raw if raw.is_absolute() else repo / raw
            ).as_posix()
            expanded[absolute] = (absolute, None)
            continue
        expanded[declared] = (declared, None)
        pending = [declared]
        visited: set[str] = set()
        while pending:
            current = pending.pop(0)
            if current in visited:
                continue
            visited.add(current)
            for source, generated in relationships.items():
                if not _scope_contains(current, source):
                    continue
                for output in generated:
                    if output not in expanded:
                        expanded[output] = (declared, source)
                    if output not in visited:
                        pending.append(output)
    return [
        (path, declared, derived_from)
        for path, (declared, derived_from) in sorted(expanded.items())
    ]


def _live_scope_claims(
    project: str,
    repo: Path,
    derivations: Mapping[str, Iterable[str]] | None = None,
) -> list[_LiveScopeClaim]:
    """Derive this repository's claimed paths from its project live pointers."""
    from reckon.crew.dispatch import _UNLAUNCHED_CLAIM_PHASES
    from reckon.crew.node import claim_disposition

    claims: list[_LiveScopeClaim] = []
    for pointer in list_live(project=project):
        pointer_repo = str(pointer.get("repo") or "")
        if not pointer_repo or Path(pointer_repo).expanduser().resolve() != repo:
            continue
        node = pointer.get("node")
        if not isinstance(node, Mapping):
            continue
        run_id = str(pointer.get("run_id") or "unknown")
        node_id = str(node.get("id") or "unknown")
        # A claim still being composed carries no worktree or pid and sits in a
        # pre-spawn phase; anything else has passed its own admission. The
        # dispatch scope check orders racing claims by these, so they travel
        # with every claim built here.
        registered_at = str(pointer.get("created_at") or "")
        launched = bool(pointer.get("worktree") or pointer.get("pid")) or (
            str(pointer.get("phase") or "") not in _UNLAUNCHED_CLAIM_PHASES
        )
        # The same per-pointer disposition the dispatch scope check takes, so
        # the registry a worker reads carries the verdict the enforcer would
        # apply instead of leaving the reader to derive a stricter one.
        disposition = claim_disposition(pointer)
        for path, declared, derived_from in _expanded_scope_paths(
            node.get("write_paths") or (), repo, derivations
        ):
            claims.append(
                _LiveScopeClaim(
                    run_id=run_id,
                    node_id=node_id,
                    path=path,
                    declared_path=declared,
                    derived_from=derived_from,
                    registered_at=registered_at,
                    launched=launched,
                    binding=disposition.binding,
                    disposition_reason=disposition.reason,
                    stacked_runs=tuple(
                        str(item) for item in (pointer.get("stacked_runs") or ())
                    ),
                    unintegrated=disposition.unintegrated,
                    worktree=str(pointer.get("worktree") or ""),
                    base_sha=str(pointer.get("base_sha") or ""),
                )
            )
    return sorted(claims, key=lambda claim: (claim.run_id, claim.node_id, claim.path))


def scope_claims(
    project: str,
    repo: str | Path,
    *,
    derivations: Mapping[str, Iterable[str]] | None = None,
) -> list[dict[str, Any]]:
    """Read this repository's live claim registry without changing pointers."""
    repo_root = Path(repo).expanduser().resolve()
    return [
        claim.as_dict() for claim in _live_scope_claims(project, repo_root, derivations)
    ]


def _candidate_nodes(
    candidates: Iterable[Mapping[str, Any]],
    repo: Path,
    derivations: Mapping[str, Iterable[str]] | None,
) -> list[dict[str, Any]]:
    """Validate and normalize an ordered candidate wave manifest."""
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for position, candidate in enumerate(candidates):
        node_id = str(candidate.get("id") or candidate.get("node") or "").strip()
        if not node_id:
            raise CrewError(f"candidate at index {position} has no node id")
        if node_id in seen:
            raise CrewError(f"candidate node id {node_id!r} is duplicated")
        seen.add(node_id)
        raw_paths = candidate.get("write_paths", candidate.get("paths"))
        if not isinstance(raw_paths, (list, tuple)) or not raw_paths:
            raise CrewError(
                f"candidate node {node_id!r} must declare a non-empty write_paths list"
            )
        paths = _expanded_scope_paths(raw_paths, repo, derivations)
        normalized.append(
            {
                "id": node_id,
                "position": position,
                "declared_paths": sorted(
                    {declared for _path, declared, _derived_from in paths}
                ),
                "paths": [path for path, _declared, _derived_from in paths],
                "derived_paths": [
                    {
                        "path": path,
                        "declared_path": declared,
                        "derived_from": derived_from,
                    }
                    for path, declared, derived_from in paths
                    if derived_from is not None
                ],
            }
        )
    return normalized


def _scope_intersections(
    first: Iterable[str], second: Iterable[str]
) -> list[dict[str, str]]:
    """Return every deterministic path pair that overlaps by containment."""
    return [
        {"left_path": left, "right_path": right}
        for left in sorted(set(first))
        for right in sorted(set(second))
        if _scopes_overlap(left, right)
    ]


def plan_scope_lanes(
    candidates: Iterable[Mapping[str, Any]],
    *,
    project: str,
    repo: str | Path,
    derivations: Mapping[str, Iterable[str]] | None = None,
) -> dict[str, Any]:
    """Partition candidate nodes into ordered, mutually independent lanes.

    A lane is a serial sequence. Conflicting nodes therefore stay in the same
    lane, while disconnected components may run concurrently as separate lanes.
    Candidate order is retained both between lanes and within each lane.

    The lane partition, the candidate conflicts and the live-claim
    intersections are all computed against the supplied wave manifest, so with
    no candidates there is no question to answer rather than an answer of
    none. ``candidate_wave`` reports which of the two this payload carries, so
    an empty ``conflicts`` is never read as an evaluated wave that happened to
    be clean. Every listed claim carries ``binding``, judged by the dispatch
    scope check's own rule.
    """
    repo_root = Path(repo).expanduser().resolve()
    nodes = _candidate_nodes(candidates, repo_root, derivations)
    live_claims = _live_scope_claims(project, repo_root, derivations)
    adjacency = {node["id"]: set() for node in nodes}
    conflicts: list[dict[str, Any]] = []
    for index, left in enumerate(nodes):
        for right in nodes[index + 1 :]:
            intersections = _scope_intersections(left["paths"], right["paths"])
            if not intersections:
                continue
            adjacency[left["id"]].add(right["id"])
            adjacency[right["id"]].add(left["id"])
            conflicts.append(
                {
                    "left": left["id"],
                    "right": right["id"],
                    "paths": intersections,
                }
            )

    live_conflicts: list[dict[str, Any]] = []
    for node in nodes:
        for claim in live_claims:
            intersections = _scope_intersections(node["paths"], [claim.path])
            if intersections:
                live_conflicts.append(
                    {
                        "candidate": node["id"],
                        "run_id": claim.run_id,
                        "node": claim.node_id,
                        "claimed_path": claim.path,
                        "paths": intersections,
                    }
                )

    lanes: list[dict[str, Any]] = []
    assigned: set[str] = set()
    for node in nodes:
        if node["id"] in assigned:
            continue
        pending = [node["id"]]
        component: set[str] = set()
        while pending:
            current = pending.pop(0)
            if current in component:
                continue
            component.add(current)
            pending.extend(
                neighbor for neighbor in adjacency[current] if neighbor not in component
            )
        ordered = [item["id"] for item in nodes if item["id"] in component]
        assigned.update(component)
        blocked_by = sorted(
            {
                conflict["run_id"]
                for conflict in live_conflicts
                if conflict["candidate"] in component
            }
        )
        lane: dict[str, Any] = {"lane": len(lanes) + 1, "nodes": ordered}
        if blocked_by:
            lane["blocked_by_live"] = blocked_by
        lanes.append(lane)

    return {
        "candidates": [
            {key: value for key, value in node.items() if key != "position"}
            for node in nodes
        ],
        "claims": [claim.as_dict() for claim in live_claims],
        "conflict_graph": {
            node_id: sorted(neighbors) for node_id, neighbors in adjacency.items()
        },
        "conflicts": conflicts,
        "live_conflicts": live_conflicts,
        "lane_count": len(lanes),
        "lanes": lanes,
        "candidate_wave": {
            "state": "evaluated" if nodes else "unevaluated",
            "detail": (
                ""
                if nodes
                else "no candidate wave manifest was supplied, so the lane "
                "partition, candidate conflicts and live-claim intersections "
                "were not evaluated"
            ),
        },
    }


def _project_derivations(project: str, repo: Path) -> dict[str, list[str]]:
    """Read the repository derivation map from its project resource."""
    from reckon.project_state import read_project_derivations

    docs_dir = repo / "docs"
    if not docs_dir.is_dir():
        return {}
    return read_project_derivations(docs_dir, project)


SHARED_WRITE_PATHS_FILENAME = "shared-write-paths.json"

# The paths a textual merge cannot reconcile, listed once. The undeclared
# default and every declared project read this one list. Sharing declarations
# cannot turn these artifacts into concurrent textual edits.
#
# Each pattern carries the kind a refusal names, so a worker that forgot to
# declare one is told what the path is rather than only which glob matched it.
# DEFAULT_EXCLUSIVE_PATHS is derived from these pairs, so the match set and the
# vocabulary are one list that cannot drift.
EXCLUSIVE_PATH_KINDS = (
    ("docs/plans/*.html", "a plan document"),
    ("docs/evidence/archive/", "a cumulative evidence record"),
    ("docs/state/", "generated state"),
    ("docs/figures/", "a figure topic directory"),
    ("pyproject.toml", "a dependency manifest"),
    ("uv.lock", "a dependency lock"),
    ("*.receipt", "a generated receipt"),
)
DEFAULT_EXCLUSIVE_PATHS = tuple(pattern for pattern, _kind in EXCLUSIVE_PATH_KINDS)

# A binary file is exclusive whoever claims it: git cannot merge two versions
# of one, so a claim on it is refused rather than shared.
BINARY_RECEIPT_CLASS = "binary or generated receipt"
BINARY_SUFFIXES = frozenset(
    {
        ".bin",
        ".gif",
        ".h5",
        ".jpeg",
        ".jpg",
        ".npz",
        ".o",
        ".pdf",
        ".png",
        ".pt",
        ".pyc",
        ".so",
        ".webp",
        ".whl",
        ".zip",
    }
)
BINARY_HEAD_PROBE_BYTES = 8192


def _is_binary_receipt(path: Path) -> bool:
    """Whether a claimed path carries binary content a textual merge cannot reconcile."""
    if path.suffix.lower() in BINARY_SUFFIXES:
        return True
    try:
        with path.open("rb", buffering=0) as handle:
            head = handle.read(BINARY_HEAD_PROBE_BYTES)
    except OSError:
        return False
    return b"\x00" in head


class _SharedWritePaths(frozenset[str]):
    """Exact shared files, declared roots, and the undeclared sharing default."""

    def __new__(
        cls,
        paths: Iterable[str],
        *,
        repo: Path,
        roots: Iterable[str] = (),
        exclusive_patterns: Iterable[str] = (),
        default_share: bool = False,
        unreadable_declaration: str = "",
    ) -> Self:
        policy = super().__new__(cls, paths)
        policy.repo = repo
        policy.roots = tuple(roots)
        policy.exclusive_patterns = tuple(exclusive_patterns)
        policy.default_share = default_share
        policy.unreadable_declaration = unreadable_declaration
        policy._binary_cache = {}
        return policy

    def _is_binary_member(self, path: str) -> bool:
        cached = self._binary_cache.get(path)
        if cached is None:
            cached = _is_binary_receipt(self.repo / path)
            self._binary_cache[path] = cached
        return cached

    def _declared_pattern(self, path: str) -> str:
        for pattern in self.exclusive_patterns:
            if (
                pattern.endswith("/") and _scope_contains(pattern.rstrip("/"), path)
            ) or fnmatch.fnmatchcase(path, pattern):
                return pattern
        return ""

    def _default_class(self, path: str) -> str:
        for pattern in DEFAULT_EXCLUSIVE_PATHS:
            if (
                pattern.endswith("/") and _scope_contains(pattern.rstrip("/"), path)
            ) or fnmatch.fnmatchcase(path, pattern):
                return pattern
        return BINARY_RECEIPT_CLASS if self._is_binary_member(path) else ""

    def exclusive_pattern(self, path: str) -> str:
        """The class or declared pattern that keeps this repository-relative path exclusive.

        Declared exclusive patterns and the default artifact classes apply even
        when a sharing declaration names the same path.
        """
        if os.path.isabs(path):
            path = _repository_relative_scope(path, self.repo) or path
        declared = self._declared_pattern(path)
        if declared:
            return declared
        return self._default_class(path) or self.unreadable_declaration

    def __contains__(self, path: object) -> bool:
        if not isinstance(path, str):
            return False
        normalized = _repository_relative_scope(path, self.repo)
        if normalized is None or self.exclusive_pattern(normalized):
            return False
        if super().__contains__(normalized):
            return True
        absolute = self.repo / normalized
        under_root = any(_scope_contains(root, normalized) for root in self.roots)
        if not (under_root or self.default_share):
            return False
        if absolute.is_dir():
            # A directory claim under a shared root shares as the files beneath
            # it do: the worktree isolates the edits and the merge reconciles
            # them. An exclusive region was refused above.
            return True
        # An absent suffixless path names a directory, matching dispatch's
        # directory-claim interpretation; existing extensionless files are files.
        return absolute.is_file() or (
            not absolute.exists()
            and any(character.isalpha() for character in absolute.suffix)
        )

    def shares_region(self, path: str) -> bool:
        """Whether a directory here shares as the files beneath it do.

        A directory that is, contains, or sits under an exclusive pattern does
        not: its files are the ones a merge cannot reconcile, so a broad claim
        over them fences a peer however deep the file it names. The default
        classes are exclusive too where the project shares by default.
        """
        normalized = _repository_relative_scope(path, self.repo)
        if normalized is None:
            return False
        absolute = self.repo / normalized
        if absolute.is_file() or (
            not absolute.exists()
            and any(character.isalpha() for character in absolute.suffix)
        ):
            return not self._default_class(normalized)
        patterns = DEFAULT_EXCLUSIVE_PATHS
        return not any(
            _scopes_overlap(normalized, _pattern_root(pattern)) for pattern in patterns
        )


def _pattern_root(pattern: str) -> str:
    """The directory a declared pattern is declared under.

    ``docs/plans/*.html`` is a rule about files in ``docs/plans``, so a claim on
    ``docs`` or on ``docs/plans`` covers paths the pattern keeps exclusive.
    """
    for index, character in enumerate(pattern):
        if character in "*?[":
            return pattern[:index].rstrip("/") or pattern
    return pattern.rstrip("/") or pattern


def _claim_paths_share(shared: frozenset[str], path: str, claim: str) -> bool:
    """Share an overlap unless the region where the paths meet is exclusive.

    Declarations grant writes; a missing shared root or a directory spelling
    cannot serialize source edits in isolated worktrees. The narrower path is
    the region both runs can write, so an exclusive sibling under the broader
    directory does not fence an unrelated source file.
    """
    if not isinstance(shared, _SharedWritePaths):
        return False
    relative_path = _repository_relative_scope(path, shared.repo)
    relative_claim = _repository_relative_scope(claim, shared.repo)
    if relative_path is None or relative_claim is None:
        # Delivery roots contain every run's records; only their owned files
        # and subdirectories can fence a peer. Keep this directional: a broad
        # request still meets a holder's exact file or owned directory claim.
        claimed = (shared.repo / Path(claim).expanduser()).resolve()
        requested = (shared.repo / Path(path).expanduser()).resolve()
        roots = (crew_home().resolve(), *delivery_roots())
        return claimed in roots and requested.is_relative_to(claimed)
    path, claim = relative_path, relative_claim
    narrower, broader = (claim, path) if _scope_contains(path, claim) else (path, claim)
    if not _scope_contains(broader, narrower):
        return False
    return not shared._default_class(narrower) and shared.shares_region(narrower)


def _exclusive_write_pattern(shared: frozenset[str], path: str) -> str:
    """Name an exclusive declaration without requiring one on legacy projects."""
    return (
        shared.exclusive_pattern(path) if isinstance(shared, _SharedWritePaths) else ""
    )


def unmergeable_patterns(project: str | None, repo: Path) -> tuple[str, ...]:
    """Return the repository-relative patterns git cannot reconcile.

    The shipped artifact classes and the project's own declared patterns, so a
    run fenced against these refuses exactly what a claim on the same path
    treats as exclusive. A declaration that cannot be read adds nothing: an
    unreadable sharing declaration is already a refusal everywhere a claim is
    compared, and the fence seals the default classes regardless.
    """
    declared = getattr(_shared_write_paths(project, repo), "exclusive_patterns", ())
    return tuple(dict.fromkeys([*DEFAULT_EXCLUSIVE_PATHS, *declared]))


def _shared_write_paths(project: str | None, repo: Path) -> frozenset[str]:
    """Read the repository's exclusive artifact policy for claim comparisons.

    Exact paths and shared roots remain available to callers inspecting a
    declaration. Claim comparisons share all other repository paths, including
    absent directories, without requiring an entry in that declaration.
    The built-in artifact classes and binary content determine exclusivity;
    a sharing declaration cannot introduce a source-path hold.
    """
    resolved = repo.resolve()
    if not project:
        return _SharedWritePaths((), repo=resolved, default_share=True)
    manifest = resolved / "docs" / "state" / str(project) / SHARED_WRITE_PATHS_FILENAME
    try:
        raw = json.loads(manifest.read_text())
    except FileNotFoundError:
        return _SharedWritePaths((), repo=resolved, default_share=True)
    except (OSError, json.JSONDecodeError):
        return _unreadable_declaration(manifest, resolved)

    if isinstance(raw, Mapping):
        entries = raw.get("paths", [])
        names_roots = "shared_roots" in raw
        declared_roots = raw.get("shared_roots") or []
        declared_patterns = raw.get("exclusive_patterns", [])
    elif isinstance(raw, list):
        entries = raw
        names_roots = False
        declared_roots = []
        declared_patterns = []
    else:
        return _unreadable_declaration(manifest, resolved)
    if not (
        isinstance(entries, list)
        and isinstance(declared_roots, list)
        and isinstance(declared_patterns, list)
    ):
        return _unreadable_declaration(manifest, resolved)

    def normalized_paths(values: list[Any]) -> list[str]:
        normalized = []
        for entry in values:
            path = entry.get("path") if isinstance(entry, Mapping) else entry
            if isinstance(path, str) and path.strip():
                relative = _repository_relative_scope(path, resolved)
                if relative is not None:
                    normalized.append(relative)
        return normalized

    return _SharedWritePaths(
        normalized_paths(entries),
        repo=resolved,
        roots=normalized_paths(declared_roots),
        exclusive_patterns=tuple(
            pattern
            for pattern in declared_patterns
            if isinstance(pattern, str) and pattern.strip()
        ),
        default_share=not names_roots,
    )


def _unreadable_declaration(manifest: Path, repo: Path) -> _SharedWritePaths:
    """A declaration present but unreadable shares nothing, and names itself."""
    name = _repository_relative_scope(str(manifest), repo) or str(manifest)
    return _SharedWritePaths(
        (),
        repo=repo,
        unreadable_declaration=f"unreadable declaration {name!r}",
    )


def _raise_live_scope_conflict(
    node: TaskNode,
    claims: Iterable[_LiveScopeClaim],
    repo: Path,
    derivations: Mapping[str, Iterable[str]] | None = None,
    *,
    project: str | None = None,
    own_run_id: str | None = None,
    own_registered_at: str | None = None,
    base_revision: str | None = None,
    stacked: list[dict[str, Any]] | None = None,
) -> None:
    """Delegate a scope refusal to the check every crew dispatch runs.

    The shared-path exemption and the whole-file refusal both live in
    ``dispatch._raise_repository_scope_conflict``, the check a real dispatch
    reaches. This entry is the facade's name for it, kept so the export stays
    resolvable and no second claim check can drift out of step with the one
    dispatch uses. The import is deferred because dispatch imports this module.

    ``own_run_id`` and ``own_registered_at`` name the dispatch on whose behalf
    the refusal is judged, and the converted claims carry their registration
    time and launch state through, so the racing-claims ordering applies on this
    route exactly as it does inside a real dispatch rather than refusing a
    racing arrival the dispatch placed and registered first.
    """
    from reckon.crew.dispatch import (
        _raise_repository_scope_conflict,
        _RepositoryScopeClaim,
    )

    converted = [
        _RepositoryScopeClaim(
            project=project or "",
            repository=repo,
            run_id=claim.run_id,
            node_id=claim.node_id,
            path=claim.path,
            absolute_path=(repo / claim.path).resolve(),
            declared_path=claim.declared_path,
            registered_at=claim.registered_at,
            launched=claim.launched,
            unintegrated=claim.unintegrated,
            worktree=claim.worktree,
            base_sha=claim.base_sha,
        )
        for claim in claims
    ]
    _raise_repository_scope_conflict(
        node,
        project=project or "",
        repo=repo,
        authority={"repositories": [repo]},
        claims=converted,
        own_run_id=own_run_id,
        own_registered_at=own_registered_at,
        base_revision=base_revision,
        stacked=stacked,
    )


def record_stacked_dispatch(
    holder_run_id: str,
    descendant_run_id: str,
    *,
    descendant_record: dict[str, Any] | None = None,
) -> None:
    """Record on both pointers that one dispatch was admitted onto a holder's tip.

    The stacking is a fact about two runs, so it is written on both: the holder
    gains the descendant in its ``stacked_runs``, and the descendant records the
    run it was stacked on. The holder's pointer is the one that outlives the
    admission — a later promotion or discard of the holder reads it to name the
    descendants still carrying its commits — so it is written here, under its
    own lock, rather than by the dispatcher that happens to be passing. A holder
    whose pointer has already gone is not an error: the descendant's own record
    still carries the stacking, and writing one half of a pair is better than
    refusing the dispatch that was just admitted.
    """
    if not holder_run_id or not descendant_run_id or holder_run_id == descendant_run_id:
        return
    with _pointer_lock(holder_run_id):
        if pointer_path(holder_run_id).is_file():
            holder = read_pointer(holder_run_id)
            stacked = [str(item) for item in (holder.get("stacked_runs") or ())]
            if descendant_run_id not in stacked:
                stacked.append(descendant_run_id)
            holder["stacked_runs"] = stacked
            _write_json(pointer_path(holder_run_id), holder)
    if descendant_record is not None:
        descendant_record["stacked_on"] = holder_run_id


def stacked_descendants_still_live(record: Mapping[str, Any]) -> list[str]:
    """Name the stacked descendants a holder recorded whose runs are still live.

    Read at the moment the holder leaves — promotion or discard — because that
    is when the stacking stops being a note about a working arrangement and
    becomes a fact about where the holder's commits now live: a descendant's
    worktree is the only remaining carrier of them. A descendant whose own
    pointer has gone is not named, since nothing of the holder's work depends on
    it any longer.
    """
    live: list[str] = []
    for run_id in (str(item) for item in (record.get("stacked_runs") or ())):
        if not run_id or run_id in live:
            continue
        if pointer_path(run_id).is_file():
            live.append(run_id)
    return live


def _merge_peer_scopes(
    claims: Iterable[_LiveScopeClaim],
    supplied: Mapping[str, Iterable[str]] | None,
) -> dict[str, list[str]]:
    """Combine pointer-derived peer scopes with optional explicit supplements."""
    peers: dict[str, set[str]] = {}
    for claim in claims:
        peers.setdefault(claim.node_id, set()).add(claim.path)
    for node_id, paths in (supplied or {}).items():
        peers.setdefault(node_id, set()).update(str(path) for path in paths)
    return {node_id: sorted(paths) for node_id, paths in sorted(peers.items())}


def record_run_disposition(
    run_id: str,
    disposition: str,
    *,
    project: str | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    """Record why one live pointer may remain across session closure."""
    reason = str(disposition).strip()
    if reason not in RUN_DRAIN_DISPOSITIONS:
        allowed = ", ".join(RUN_DRAIN_DISPOSITIONS)
        raise CrewError(f"run disposition {disposition!r} is not one of {allowed}")

    def record(pointer: dict[str, Any]) -> dict[str, Any]:
        pointer_project = str(pointer.get("project") or "")
        if project is not None and pointer_project != project:
            raise CrewError(
                f"live run {run_id!r} belongs to project {pointer_project!r}, "
                f"not {project!r}"
            )
        pointer_session = str(pointer.get("session") or "")
        if session is not None and pointer_session != session:
            raise CrewError(
                f"live run {run_id!r} belongs to session {pointer_session!r}, "
                f"not {session!r}"
            )
        pointer["closure_disposition"] = {
            "kind": reason,
            "recorded_at": _utc_now(),
        }
        return pointer

    return _mutate_pointer(run_id, record)


ACKNOWLEDGEMENT_FIELD = "acknowledgement"


def _acknowledgement_run_state(pointer: Mapping[str, Any]) -> dict[str, Any]:
    """The lifecycle identity a deferral excuses, excluding observation times."""
    return {
        "phase": str(pointer.get("phase") or ""),
        "attempt": int(pointer.get("attempt") or 1),
    }


#: The prefix of the phases a promotion request writes while it is decided.
#: A request moves the pointer to ``promotion-requested`` and, when refused or
#: parked, writes the run's own phase back, so these phases describe the
#: promotion machinery's handling of the run rather than a change in the run.
_PROMOTION_PHASE_PREFIX = "promotion-"


def acknowledged_state_holds(
    recorded: Mapping[str, Any], current: Mapping[str, Any]
) -> bool:
    """Whether a deferral recorded at one run state still covers another.

    A new attempt, or a move between two of the run's own phases, ends the
    deferral: the coordinator acknowledged a state the run has left. A phase a
    promotion request wrote does not, on either side, because the admission
    service requests the promotion of a delivered run on its own schedule and
    a refusal leaves the run where it was. Without this, every re-request of a
    run that cannot promote released the acknowledgement of the duty it raises.
    """
    if int(recorded.get("attempt") or 1) != int(current.get("attempt") or 1):
        return False
    before = str(recorded.get("phase") or "")
    after = str(current.get("phase") or "")
    return (
        before == after
        or before.startswith(_PROMOTION_PHASE_PREFIX)
        or after.startswith(_PROMOTION_PHASE_PREFIX)
    )


def _acknowledgement_condition(value: Any) -> dict[str, Any] | None:
    """Validate one named file or probe condition using the wait vocabulary."""
    if value is None:
        return None
    from reckon.crew import recovery_wait

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise CrewError(
                "--until-condition must be a JSON condition object"
            ) from exc
    if not isinstance(value, Mapping) or not str(value.get("condition") or "").strip():
        raise CrewError("--until-condition requires a non-empty condition name")
    files = recovery_wait._wait_file_paths(value.get("files"))
    probe = recovery_wait._wait_probe(value.get("probe"))
    terminal = recovery_wait._wait_terminal_values(value.get("terminal"))
    if bool(files) == bool(probe):
        raise CrewError(
            "--until-condition requires either files or a probe with terminal states"
        )
    if files:
        refusal = recovery_wait._wait_file_shape_refusal(value.get("files"))
    else:
        refusal = recovery_wait._wait_probe_shape_refusal(value.get("probe"))
        if not terminal:
            refusal = "a condition probe requires terminal states"
    if refusal:
        raise CrewError(f"--until-condition: {refusal}")
    return {
        "condition": str(value["condition"]).strip(),
        "files": files,
        "probe": probe,
        "terminal": terminal,
    }


def record_run_acknowledgement(
    run_id: str,
    reason: str,
    until: str,
    *,
    project: str | None = None,
    session: str | None = None,
    until_condition: Any = None,
) -> dict[str, Any]:
    """Record a deliberate deferral of one run's obligations.

    For a live run the deferral is written beside the closure disposition on
    the live pointer, so it travels with the run it excuses and expires on its
    own: the obligations reader withholds a run whose deferral has not yet
    passed and returns it once it has, with no second store to reconcile. A run
    already promoted has no pointer left, and the remainder it still holds is
    a deliberate one all the same, so the deferral is written to a file of its
    own under the crew home — transient state that belongs to the run, not to
    the project's committed history, which an acknowledgement must never
    rewrite. ``until`` is normalised to UTC on write so a later comparison
    never has to know which zone it arrived in.
    """
    text = str(reason).strip()
    if not text:
        raise CrewError("an acknowledgement requires a non-empty --reason")
    deadline = parse_utc(until)
    if deadline is None:
        raise CrewError(f"acknowledgement --until {until!r} is not an ISO-8601 instant")
    deferral = {
        "reason": text,
        "until": deadline.isoformat(),
        "recorded_at": _utc_now(),
    }
    condition = _acknowledgement_condition(until_condition)
    if condition is not None:
        deferral["until_condition"] = condition
        deferral["worktree"] = str(Path.cwd().resolve())
    if not pointer_path(run_id).exists():
        return _record_promoted_acknowledgement(run_id, deferral, project=project)

    def record(pointer: dict[str, Any]) -> dict[str, Any]:
        pointer_project = str(pointer.get("project") or "")
        if project is not None and pointer_project != project:
            raise CrewError(
                f"live run {run_id!r} belongs to project {pointer_project!r}, "
                f"not {project!r}"
            )
        pointer_session = str(pointer.get("session") or "")
        if session is not None and pointer_session != session:
            raise CrewError(
                f"live run {run_id!r} belongs to session {pointer_session!r}, "
                f"not {session!r}"
            )
        pointer[ACKNOWLEDGEMENT_FIELD] = {
            **deferral,
            "run_state": _acknowledgement_run_state(pointer),
            "worktree": str(pointer.get("worktree") or Path.cwd().resolve()),
        }
        return pointer

    return _mutate_pointer(run_id, record)


def acknowledgements_dir() -> Path:
    """Directory of deferrals recorded for runs whose live pointer is gone."""
    return crew_home() / "acknowledgements"


def acknowledgement_path(run_id: str) -> Path:
    """Path of one promoted run's recorded deferral."""
    return acknowledgements_dir() / f"{run_id}.json"


def _deferral_clock() -> datetime:
    """The instant the obligations reader judges a deferral's ``until`` against.

    The sweep and the reader that honours a deferral must agree on whether a
    record has expired, or one would delete a deferral the other still
    withholds a duty for. The reader's clock is the one seam that settles it,
    read at call time so a caller that patches the reader's clock is answered
    by the same instant.
    """
    from reckon.crew import obligations as obligations_module

    return obligations_module._utc_now()


def recorded_promoted_acknowledgements(
    project: str | None = None,
) -> list[dict[str, Any]]:
    """Every deferral recorded for a promoted run, in run-id order.

    One small file per acknowledged run, so reading the directory costs what
    the acknowledgements cost and nothing of any ledger. A file that cannot be
    parsed is skipped rather than guessed at, on the same principle as an
    unreadable ``until``: absence of a readable record is not proof of one.
    A file whose ``until`` has passed is removed as it is read: the deferral
    it carried excuses nothing, and leaving it behind charges every later read
    for a record no reader can honour.
    """
    records: list[dict[str, Any]] = []
    try:
        paths = sorted(acknowledgements_dir().glob("*.json"))
    except OSError:
        return records
    now = _deferral_clock()
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        until = parse_utc(payload.get("until"))
        if until is not None and until <= now:
            # A failed removal keeps the read intact: the file stays on disk
            # for a later sweep, and the expired deferral is still not
            # returned, exactly as if it had been removed.
            with suppress(OSError):
                path.unlink()
            continue
        if project is not None and str(payload.get("project") or "") != project:
            continue
        records.append(payload)
    return records


def _mounted_project_roots_and_failure(
    project: str | None,
) -> tuple[dict[str, Path], str]:
    """Each mounted project's checkout root, and why the registry went unread.

    A promoted run's record lives beside the project it was promoted for, and
    the mount registry is what resolves a project name to a checkout from
    outside it. The optional ``project`` narrows the search to one registry
    entry; an unknown name resolves to no root rather than a guess.

    A registry that names nothing and one that could not be read both resolve
    to no root, and they are not the same fact: the first says no mounted
    project holds the run, the second says this lookup failed and a later one
    may succeed. The failure is returned rather than swallowed so a caller can
    tell them apart instead of reporting the first for the second.
    """
    from reckon import flight

    try:
        mounted = flight.mounted_project_docs()
    except flight.FlightConfigError as exc:
        return {}, str(exc) or type(exc).__name__
    if project is not None:
        docs = mounted.get(str(project))
        return ({str(project): docs.parent.resolve()} if docs is not None else {}), ""
    return {name: docs.parent.resolve() for name, docs in mounted.items()}, ""


def _mounted_project_roots(project: str | None) -> dict[str, Path]:
    """Each mounted project's checkout root, keyed by project name.

    Callers that only need the roots treat an unreadable registry as naming no
    project; one that must report the difference calls
    :func:`_mounted_project_roots_and_failure` instead.
    """
    return _mounted_project_roots_and_failure(project)[0]


def _promoted_record_project(
    run_id: str,
    project: str | None,
    *,
    roots: Mapping[str, Path] | None = None,
    failures: list[str] | None = None,
) -> str | None:
    """Name the project whose run store holds a promoted run's record.

    The record is read from the run's own file beside the project's ledger,
    which is where promotion writes it, rather than from the aggregate the
    ledger's split moves runs out of: naming one run must not load the whole
    history, and a presence check on the file is the same evidence the reader
    itself would find.

    ``roots`` is the mount registry already read, mapping a project name to its
    checkout root. A caller resolving several runs hands the same mapping to
    every lookup so the registry is parsed once, and one registry it could not
    read is reported as an empty mapping rather than re-read per run. Omitted,
    the registry is read here, and ``failures`` then collects the reason it
    could not be read, so a caller can report a failed lookup as a failed
    lookup rather than as a run nothing holds.
    """
    from reckon import ledger

    if roots is None:
        mounted, failure = _mounted_project_roots_and_failure(project)
        if failure and failures is not None:
            failures.append(failure)
    else:
        mounted = dict(roots)
    for name, root in sorted(mounted.items()):
        try:
            path = ledger.run_path(name, run_id, root)
        except ledger.LedgerError:
            continue
        if not path.is_file():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and str(record.get("run_id") or "") == run_id:
            return name
    return None


def _obligation_record_project(run_id: str) -> str:
    """Name a project whose stored duties still raise a row for this run.

    A run can hold no live pointer, no ledger record and no promotion request
    and still be raising duties: a row whose evidence is a manifest, a refusal
    or a retained tree outlives all three. The stored duty documents are then
    the only place the run's project is written down, and the deferral must
    name it -- a deferral is read per project, and one naming the wrong project
    withholds nothing. A document is matched on a row carrying the run's id;
    one that cannot be parsed is skipped rather than guessed at.
    """
    from reckon.crew import obligation_snapshot, station_obligations

    try:
        paths = sorted(obligation_snapshot.obligations_home().glob("*/*.json"))
    except OSError:
        return ""
    for path in paths:
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        document = station_obligations.stored_document(stored)
        if document is None and isinstance(stored, Mapping):
            document = stored
        if not isinstance(document, Mapping):
            continue
        name = str(document.get("project") or "")
        if not name:
            continue
        for key in ("obligations", "acknowledged"):
            for row in document.get(key) or ():
                if isinstance(row, Mapping) and str(row.get("run_id") or "") == run_id:
                    return name
    return ""


def _record_promoted_acknowledgement(
    run_id: str, deferral: Mapping[str, Any], *, project: str | None
) -> dict[str, Any]:
    """Record a promoted run's deferral in its own file under the crew home.

    The project's committed state is not the place for it: an acknowledgement
    is transient, expires on its own, and amending a promoted run's record
    would rewrite tracked history for a deferral the next reader may simply
    discard. Undeferring is likewise the file's own expiry, so nothing has to
    be written back when it passes.
    """
    name = _promoted_record_project(run_id, project)
    if name is None:
        # A run whose pointer, ledger record and review records have all gone
        # still holds duties: a discard removes the pointer, and a run the
        # fleet reaped leaves no row either. The deferral names the run, so it
        # needs no project to be honoured — but the reader is asked per project
        # and a record naming none is never returned, so a project is resolved
        # from the remaining records in order: the caller's own, then the
        # promotion request the run left behind, then the stored duty document
        # that still raises its rows.
        name = str(project or "").strip()
    if not name:
        from reckon.crew import promotion_requests

        try:
            name = str(promotion_requests.read_promotion(run_id).get("project") or "")
        except (OSError, ValueError, CrewError):
            name = ""
    if not name:
        name = _obligation_record_project(run_id)
    if not name:
        looked = (
            ", ".join(sorted(_mounted_project_roots(project))) or "no mounted project"
        )
        raise CrewError(
            f"no live run {run_id!r}, no ledger record for it, and no --project "
            f"to file its deferral under (looked in: {looked})"
        )
    payload = {"run_id": run_id, "project": name, **dict(deferral)}
    path = acknowledgement_path(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, payload)
    return {"run_id": run_id, ACKNOWLEDGEMENT_FIELD: dict(deferral)}


def run_acknowledgement(pointer: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return one pointer's recorded deferral, or None when it has none."""
    recorded = pointer.get(ACKNOWLEDGEMENT_FIELD)
    if (
        isinstance(recorded, Mapping)
        and isinstance(recorded.get("run_state"), Mapping)
        and not acknowledged_state_holds(
            recorded["run_state"], _acknowledgement_run_state(pointer)
        )
    ):
        return None
    return dict(recorded) if isinstance(recorded, Mapping) else None


def acknowledgement_reason(record: Mapping[str, Any]) -> str:
    """The line a landing pass prints when it leaves an acknowledged run alone."""
    reason = str(record.get("reason") or "").strip()
    until = str(record.get("until") or "").strip()
    return (
        f"acknowledged until {until}: {reason}" if until else f"acknowledged: {reason}"
    )


def _read_promoted_acknowledgement(run_id: str) -> dict[str, Any] | None:
    """A promoted run's recorded deferral from its own file, or None when absent."""
    try:
        payload = json.loads(acknowledgement_path(run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def landing_acknowledgement(
    run_id: str,
    pointer: Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """The acknowledgement withholding this run's landing, or ``None``.

    A coordinator's acknowledgement defers a run's landing exactly as it
    withholds the run's duties, so an automatic landing pass must not merge the
    delivery it excuses. The deferral is read from the pointer the landing
    holds while the run has one, and from the run's own file under the crew
    home once a promotion left no pointer. It stops excusing the run at its
    ``until`` instant, or when its named condition ends — the same expiry the
    obligations reader applies, read against the same clock, so a deferral one
    surface honours is never ignored by the other.
    """
    record = run_acknowledgement(pointer) if pointer is not None else None
    if record is None:
        record = _read_promoted_acknowledgement(run_id)
    if record is None:
        return None
    if str(record.get("run_id") or "") not in ("", run_id):
        return None
    moment = now if now is not None else _deferral_clock()
    until = parse_utc(record.get("until"))
    if until is None or until <= moment:
        return None
    from reckon.crew import obligations

    if obligations._acknowledgement_condition_ended(record):
        return None
    return record


def release_run_acknowledgement(
    run_id: str, expected: Mapping[str, Any], *, promoted: bool = False
) -> None:
    """End only the deferral observed by the reader, preserving a concurrent ack."""
    with _pointer_lock(run_id):
        path = acknowledgement_path(run_id) if promoted else pointer_path(run_id)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if promoted:
            if payload == expected:
                path.unlink()
        elif payload.get(ACKNOWLEDGEMENT_FIELD) == expected:
            payload.pop(ACKNOWLEDGEMENT_FIELD)
            _write_json(path, payload)


STATUS_REPAIR_RECORD_NAME = "status-repair.json"
ARM_REPAIR_RECORD_NAME = "arm-repair.json"
AS_DELIVERED_SUFFIX = ".asdelivered"
DEFAULT_MANIFEST_NAME = "manifest.md"
# The statuses a repaired manifest may carry: exactly the terminal vocabulary
# the classifier treats as a verdict. The set is closed because the repair
# exists to resolve a record, and a replacement outside it would leave the run
# as undecided as it was.
REPAIRABLE_STATUSES = ("complete", "blocked", "failed")


def _manifest_for_repair(run_id: str) -> Path:
    """The manifest a status repair rewrites.

    The live pointer's own manifest path comes first, because that is the file
    the classifier read and the one a dispatch customised; the run directory's
    default manifest is the fallback for a run whose pointer is gone. A run
    with no readable manifest at either path is refused naming both, so the
    caller sees what the repair looked for rather than a bare absence.
    """
    candidates: list[Path] = []
    pointer = pointer_path(run_id)
    if pointer.is_file():
        try:
            record = read_pointer(run_id)
        except CrewError:
            record = {}
        named = str(record.get("manifest_path") or "").strip()
        if named:
            candidates.append(Path(named).expanduser())
    candidates.append(run_dir(run_id) / DEFAULT_MANIFEST_NAME)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    looked = ", ".join(str(candidate) for candidate in candidates)
    raise CrewError(f"run {run_id!r} has no manifest to repair (looked at {looked})")


def _status_line_replaced(text: str, verdict: str) -> tuple[str | None, str]:
    """Rewrite the first top-level ``status:`` line, or None when absent.

    Only a line starting at column zero counts, so a nested value is never
    mistaken for the manifest's own status. The returned previous value is the
    word being replaced, kept so the repair record states what changed.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("status:"):
            continue
        previous = line.split(":", 1)[1].strip()
        lines[index] = f"status: {verdict}"
        replaced = "\n".join(lines)
        if text.endswith("\n"):
            replaced += "\n"
        return replaced, previous
    return None, ""


def repair_manifest_status(run_id: str, status: str, reason: str) -> dict[str, Any]:
    """Replace a manifest's status word with a verdict, keeping what was delivered.

    A worker that exits after committing its work but before replacing its
    in-progress status leaves a delivery its own record cannot state, and the
    manifest is the worker's own file — a hand edit loses the as-delivered
    text and leaves nothing the reader can compare against. So the status line
    becomes the verdict the coordinator read from the run, the delivered file is
    kept beside it under ``manifest.md.asdelivered``, and the reason is recorded
    in the run directory. A manifest with no top-level status line, or a status
    outside the terminal vocabulary, is refused rather than half-repaired.

    The live pointer's phase moves with the status. The phase is what the live
    view reads to say where a run stands, and the manifest is what the
    classifier reads to say what it produced; a repair that rewrote one and left
    the other named a run the two readers disagreed about — the view read the
    replaced word while the reflex read the verdict. The phase is set to the
    verdict rather than reconciled with the phase it replaced, because the
    verdict is the run's state now and the word it held described the record the
    coordinator has just corrected.
    """
    verdict = str(status).strip().lower()
    if verdict not in REPAIRABLE_STATUSES:
        allowed = ", ".join(REPAIRABLE_STATUSES)
        raise CrewError(
            f"a status repair names a verdict — one of {allowed} — not {status!r}"
        )
    recorded_reason = str(reason).strip()
    if not recorded_reason:
        raise CrewError("a status repair requires a non-empty --reason")

    manifest = _manifest_for_repair(run_id)
    try:
        original = manifest.read_text(encoding="utf-8")
    except OSError as exc:
        raise CrewError(f"the manifest at {manifest} could not be read: {exc}") from exc
    rewritten, previous = _status_line_replaced(original, verdict)
    if rewritten is None:
        raise CrewError(
            f"the manifest at {manifest} carries no top-level status line to repair"
        )
    # The pointer is read before anything is written, so a pointer this repair
    # cannot read refuses while both records still say what they said rather
    # than leaving the manifest corrected and the pointer stale.
    pointer_present = pointer_path(run_id).is_file()
    if pointer_present:
        previous_phase = str(read_pointer(run_id).get("phase") or "")
    # The as-delivered copy is written before the rewrite and never overwritten,
    # so it always holds the worker's own file and a repair that repeats or
    # fails still leaves the delivery recoverable beside it.
    as_delivered = manifest.with_name(manifest.name + AS_DELIVERED_SUFFIX)
    if not as_delivered.exists():
        as_delivered.write_text(original, encoding="utf-8")
    write_atomically(manifest, lambda handle: handle.write(rewritten), fsync=False)
    moved_phase: str | None = None
    if pointer_present:
        pointer = _mutate_pointer(run_id, lambda record: {**record, "phase": verdict})
        moved_phase = str(pointer.get("phase") or "")
    record = {
        "run_id": run_id,
        "status": verdict,
        "reason": recorded_reason,
        "previous_status": previous,
        "previous_manifest": str(as_delivered),
        "manifest": str(manifest),
        "previous_phase": previous_phase if pointer_present else None,
        "pointer_phase": moved_phase,
        "repaired_at": _utc_now(),
    }
    _write_json(run_dir(run_id) / STATUS_REPAIR_RECORD_NAME, record)
    return record


def _arm_line_replaced(
    text: str,
    arm: str,
    revision: str,
    *,
    command: str = "",
    log_path: str = "",
    observation: Mapping[str, Any] | None = None,
) -> tuple[str | None, str]:
    """Rewrite the first top-level arm line's revision, or None when absent.

    Only a line starting at column zero counts, so an arm nested under some
    other field is never the manifest's own. The arm's other fields are carried
    over as the worker recorded them, and an observation re-derived from the
    log replaces the exit status, failure count, failure ids and completion the
    arm declared: those are what the red-base rule and the receipt check read,
    so a re-point that left them would keep declaring a result the log no
    longer describes. The count is the number of ids the log yields, which is
    the same equation the manifest schema holds every arm to.
    """
    prefix = f"{arm}:"
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith(prefix):
            continue
        previous = line.split(":", 1)[1].strip()
        record = _recorded_arm(previous)
        record["revision"] = revision
        if command.strip():
            record["command"] = command.strip()
        if log_path.strip():
            record["log_path"] = log_path.strip()
        if observation is not None:
            record["exit_status"] = observation["exit_status"]
            record["failure_ids"] = list(observation["failure_ids"])
            record["failure_count"] = len(record["failure_ids"])
            record["completed"] = bool(observation["completed"])
            if observation.get("incomplete_processes"):
                record["incomplete_processes"] = list(
                    observation["incomplete_processes"]
                )
            else:
                record.pop("incomplete_processes", None)
        lines[index] = f"{arm}: {json.dumps(record)}"
        replaced = "\n".join(lines)
        if text.endswith("\n"):
            replaced += "\n"
        return replaced, previous
    return None, ""


def _recorded_arm_fields(text: str, arm: str) -> dict[str, Any]:
    """The fields the manifest's top-level line for ``arm`` records.

    A repair reads the arm before rewriting it, so the log it names can be the
    one the worker recorded when the repair does not name another.
    """
    prefix = f"{arm}:"
    for line in text.splitlines():
        if line.startswith(prefix):
            return _recorded_arm(line.split(":", 1)[1].strip())
    return {}


def _arm_log_path(value: str, manifest: Path) -> tuple[Path | None, bool]:
    """The file a recorded log path names, and whether it could be read.

    A worker commonly writes the path relative to the manifest it delivered, so
    an unresolvable value is tried beside the manifest before it is reported.
    """
    if not value:
        return None, False
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = manifest.parent / candidate
    return candidate, candidate.is_file()


def _recorded_arm(value: str) -> dict[str, Any]:
    """The arm a manifest line records, as a record a repair can amend.

    ``none`` and an empty value both read as an arm that recorded nothing, and
    the repair then writes a record carrying only what it was told. Anything
    else is read as the JSON a worker writes and, failing that, as the YAML the
    reader itself accepts.
    """
    import yaml

    try:
        parsed = json.loads(value)
    except ValueError:
        try:
            parsed = yaml.safe_load(value)
        except yaml.YAMLError:
            parsed = None
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _arm_log_observation(
    manifest_text: str,
    arm: str,
    manifest: Path,
    *,
    log_path: str = "",
    run_id: str = "",
) -> dict[str, Any] | None:
    """The arm's measurement, re-derived from the log it points at.

    The log the repair names wins over the one the arm recorded, because a
    repair that supplies a log is correcting the arm's citation. A log the
    repair names that cannot be read is a refusal: the coordinator asked for a
    measurement and the repair must not report the arm as repaired against a
    file it never opened. A log the arm itself recorded that cannot be read
    leaves the arm's fields untouched, since the repair was not asked to
    measure it.

    The ids are reduced against the run's own worktree, so a log written from
    another working directory records the same repository-relative ids the
    arms it is compared with use.
    """
    from reckon.crew import review as review_module

    recorded = str(
        _recorded_arm_fields(manifest_text, arm).get("log_path") or ""
    ).strip()
    named = str(log_path or "").strip()
    resolved, readable = _arm_log_path(named or recorded, manifest)
    if not readable:
        if named:
            raise CrewError(
                f"the log {named!r} the arm repair names cannot be read as a file "
                f"beside {manifest}; re-point the arm at a log that exists"
            )
        return None
    try:
        log_text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise CrewError(f"the log at {resolved} could not be read: {exc}") from exc

    arm_directory: str | None = None
    if run_id:
        pointer = pointer_path(run_id)
        if pointer.is_file():
            try:
                arm_directory = str(read_pointer(run_id).get("worktree") or "") or None
            except CrewError:
                arm_directory = None
    return review_module.arm_log_observation(log_text, arm_directory)


def repair_manifest_arm(
    run_id: str,
    arm: str,
    *,
    revision: str,
    reason: str,
    command: str = "",
    log_path: str = "",
) -> dict[str, Any]:
    """Re-point a suite arm at the revision its command ran against.

    A worker that records an arm's revision as prose — the base beside a
    description of it, or an arm the run had no time to measure — delivers a
    pair promotion cannot compare with the base it must match, and by the time
    a coordinator reads it the worker's own turn has ended. The manifest is the
    worker's file, so a hand edit would lose the delivered text and leave
    nothing a later reader can compare against. The arm line is rewritten in
    place, the delivered file is kept beside it under
    ``manifest.md.asdelivered``, and the reason is recorded in the run
    directory.

    Only the arm's revision is required, and it must be the commit object id
    itself: a repair that wrote another spelling would leave the arm at
    something the gate still cannot compare. The command and the log path are
    optional.

    When the arm points at a log that can be read — the one this repair names,
    or the one the arm already recorded — the arm's exit status, failure ids and
    completion are re-derived from that log rather than carried over. The
    red-base rule reads the manifest's literal ``completed`` key and its ids, so
    an arm re-pointed at a log whose run did complete must not go on declaring
    the result of the run it was pointed at before. A log named explicitly by
    this repair that cannot be read is refused, because the coordinator asked
    for a measurement the repair could not take. A manifest with no top-level
    line for that arm is refused rather than half-repaired.
    """
    name = str(arm).strip()
    if name not in SUITE_ARMS:
        raise CrewError(
            f"an arm repair names one of {', '.join(SUITE_ARMS)}, not {arm!r}"
        )
    target = str(revision).strip()
    if not is_full_revision(target):
        raise CrewError(
            "an arm repair names the commit object id the command ran "
            f"against, not {revision!r}"
        )
    recorded_reason = str(reason).strip()
    if not recorded_reason:
        raise CrewError("an arm repair requires a non-empty --reason")

    manifest = _manifest_for_repair(run_id)
    try:
        original = manifest.read_text(encoding="utf-8")
    except OSError as exc:
        raise CrewError(f"the manifest at {manifest} could not be read: {exc}") from exc

    observation = _arm_log_observation(
        original, name, manifest, log_path=log_path, run_id=run_id
    )

    rewritten, previous = _arm_line_replaced(
        original,
        name,
        target,
        command=command,
        log_path=log_path,
        observation=observation,
    )
    if rewritten is None:
        raise CrewError(
            f"the manifest at {manifest} carries no top-level {name} line to re-point"
        )
    as_delivered = manifest.with_name(manifest.name + AS_DELIVERED_SUFFIX)
    if not as_delivered.exists():
        as_delivered.write_text(original, encoding="utf-8")
    write_atomically(manifest, lambda handle: handle.write(rewritten), fsync=False)
    record = {
        "run_id": run_id,
        "arm": name,
        "revision": target,
        "reason": recorded_reason,
        "previous_arm": previous,
        "previous_manifest": str(as_delivered),
        "manifest": str(manifest),
        "repaired_at": _utc_now(),
    }
    if observation is not None:
        record["observation"] = observation
    _write_json(run_dir(run_id) / ARM_REPAIR_RECORD_NAME, record)
    return record


def status_repair_record(run_id: str) -> dict[str, Any] | None:
    """The recorded status repair for a run, or None when it has none.

    A status repair is a coordinator's own act, so the transition into the
    halted word it caused asks that same coordinator for nothing. The producer
    reads this record to stamp the event with the repair's instant and reason,
    and the stream withholds the stamped row. An unreadable or absent record
    answers None: a repair the fleet cannot corroborate stamps nothing.

    The record is read from the run's own directory, the home
    :func:`repair_manifest_status` writes it to, so no second caller has to
    know where a repair is kept.
    """
    path = run_dir(run_id) / STATUS_REPAIR_RECORD_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(data) if isinstance(data, Mapping) else None


def _project_executable_remainder(project: str) -> tuple[int | None, int | None]:
    """Return a declared-scope lower bound and its uncovered plan count.

    A plan without a valid declaration cannot reduce the lower bound or make
    it unknown when another plan supplies a declared remainder.  The separate
    uncovered count makes that incomplete coverage visible to the closure
    decision.  An unreadable inventory remains entirely unknown.

    The plan inventory and every plan's declared remainder come from the
    persisted metadata index, which revalidates each row by one stat of its
    plan file and parses only the files whose stat identity moved. A drain in a
    fresh process therefore re-reads no plan whose content has not changed.
    """
    from reckon import metadata_index
    from reckon._store import _docs_dir_for_project

    docs_dir = _docs_dir_for_project(project)
    if docs_dir is None:
        return None, None

    remainders: list[int] = []
    uncovered_plans = 0
    plan_count = 0
    for plan in metadata_index.plan_derivations(docs_dir, project):
        if plan["unreadable"]:
            return None, None
        plan_count += 1
        remainder = plan["implementable_sections"]
        if remainder is None:
            uncovered_plans += 1
            continue
        remainders.append(remainder)
    if plan_count == 0:
        return None, None
    return (sum(remainders) if remainders else None), uncovered_plans


def _drain_plan_states(project: str) -> list[tuple[str, dict[str, Any]]] | None:
    """Read live plans without publishing the plan index or any other file.

    A plan whose bytes cannot be read leaves the whole inventory unknown rather
    than shortening it: the remainder is a count, and a file the drain could not
    read would otherwise be counted as a plan declaring nothing, which reads as
    a drained project.
    """
    from reckon import _plan_html, resources

    docs_dir = _docs_dir_for_project(project)
    if docs_dir is None:
        return None
    plans: list[tuple[str, dict[str, Any]]] = []
    try:
        for path in sorted(docs_dir.rglob("*.html")):
            resource = resources.identify_resource(docs_dir, path, project)
            if resource is None or resource.type != "plan" or resource.archived:
                continue
            plans.append((resource.slug, _plan_html.read_readable_state_file(path)))
    except (OSError, ValueError):
        return None
    return plans


def _drain_executable_remainder(
    plans: list[tuple[str, dict[str, Any]]] | None,
) -> tuple[int | None, int | None]:
    """Derive the closure count from the same read-only plan inventory."""
    from reckon._schema import plan_executable_remainder

    if not plans:
        return None, None
    remainders = [plan_executable_remainder(state) for _slug, state in plans]
    return (
        sum(remainder for remainder in remainders if remainder is not None)
        if any(remainder is not None for remainder in remainders)
        else None,
        sum(remainder is None for remainder in remainders),
    )


def _drain_row(
    pointer: Mapping[str, Any], *, classification: str | None = None
) -> dict[str, Any]:
    """One live pointer's closure row, the drain's own classification.

    ``classification`` is the word an already-made classification of this run
    reached, for a caller reading a verdict some producer holds rather than
    taking its own: the disposition's validity is the only part of the row that
    turns on that word, so a caller that has one puts it here instead of
    re-reading the run's stream, manifest and review records. A caller with no
    such word passes none and the pointer is classified here, host-gated
    liveness and all.

    The row also decides whether this run's own review or repair is working,
    which leaves it out of the count. It reads that from the project's live
    pointers, so the drain's count and a promotion's fleet reading — which counts
    pointer by pointer through this same function — excuse the same runs.
    """
    from reckon.crew.recovery import (
        classify_pointer,
        closure_disposition_valid,
        local_liveness,
    )

    snapshot: list[dict[str, Any]] | None = None
    if classification is None:
        snapshot = _row_snapshot(pointer)
        alive, proven = local_liveness(pointer)
        row = classify_pointer(
            {**pointer, "process_alive": alive if proven else None},
            pointers=snapshot,
        )
        classification = str(row["classification"])
    else:
        row = {"classification": str(classification)}
    recorded = pointer.get("closure_disposition")
    disposition = (
        str(recorded.get("kind") or "") if isinstance(recorded, Mapping) else ""
    )
    valid = closure_disposition_valid(disposition, classification)
    run_id = str(pointer.get("run_id") or "")
    excused = _ROW_EXCUSED.get()
    if excused is None:
        excused = _in_flight_round_ids(
            snapshot if snapshot is not None else _row_snapshot(pointer)
        )
    in_flight = bool(run_id) and run_id in excused
    return {
        **row,
        "disposition": dict(recorded) if isinstance(recorded, Mapping) else None,
        "disposition_valid": valid,
        "unreconciled": not valid and not in_flight,
        **({"in_flight": True} if in_flight else {}),
    }


def _unloaded_sections(
    project: str,
    pointers: Iterable[Mapping[str, Any]],
    plans: list[tuple[str, dict[str, Any]]] | None,
    *,
    ledger_rows: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Name declared work with neither a request nor a reachable promotion.

    A caller resolving multiple sections supplies its ledger snapshot so every
    verdict uses the same history without reopening the per-run documents.
    """
    from reckon import _plan_html, ledger
    from reckon._schema import is_implementable_section
    from reckon.crew.dispatch_sections import project_mount_repository
    from reckon.crew.promotion_scope import _revision_is_ancestor

    if plans is None:
        return {}

    def identity(record: Mapping[str, Any]) -> tuple[str, str]:
        node = record.get("node")
        if not isinstance(node, Mapping):
            node = {}
        return (
            str(node.get("plan") or "") or ledger.row_plan(record),
            _plan_html.section_record_id(node.get("section") or record.get("section")),
        )

    covered = {identity(pointer) for pointer in pointers}
    pending: dict[tuple[str, str], str] = {}
    for slug, state in plans:
        for section, classification in (
            state.get("section_declarations") or {}
        ).items():
            key = (slug, _plan_html.section_record_id(section))
            if is_implementable_section(classification) and key not in covered:
                pending[key] = str(section)

    checkout = project_mount_repository(project) if pending else None
    if checkout is not None:
        if ledger_rows is None:
            landed, _version = ledger.load(project, use_index=False)
            ledger_rows = landed["runs"]
        for record in ledger_rows:
            key = identity(record)
            if key not in pending:
                continue
            revision = str(record.get("promoted_revision") or "").strip()
            if not revision:
                continue
            try:
                if _revision_is_ancestor(checkout, revision, "HEAD"):
                    pending.pop(key)
            except CrewError:
                continue

    unloaded: dict[str, list[str]] = {}
    for (slug, _section), name in pending.items():
        unloaded.setdefault(slug, []).append(name)
    for sections in unloaded.values():
        sections.sort()
    return unloaded


_DRAIN_WEEK_PHASES = (
    "awaiting-upstream",
    "queued",
    "held",
    "blocked-upstream",
    "launched",
    "landed",
    "failed",
)


#: The phases a request can still be waiting in when a stuck row is written.
#: Any other phase has become a run, and a run's age is a worker's running time
#: rather than a wait the queue owes anyone, however long it has held.
_DRAIN_STUCK_PHASES = frozenset(
    {"queued", "launch-failed", "awaiting-upstream", "blocked-upstream", "held"}
)
#: The verdict words that leave a request in the queue. A pass records it, so
#: only a word that says the pass did not launch the request can be the cause a
#: stuck row names; ``launched``, ``routed`` and ``moved`` say the opposite.
_DRAIN_STUCK_VERDICTS = frozenset(
    {
        "stalled",
        "refused",
        "held-for-allowance",
        "held-by-gate",
        "held-on-claim",
        "held-until-changed",
        "held-on-retry-backoff",
        "held-on-plan-review",
    }
)

#: The verdict log's file name under the crew home, spelled here because the
#: admission package imports this module at module scope and so cannot be
#: imported back from here at module scope in turn.
ADMISSION_VERDICT_LOG_NAME = "admission-verdicts.jsonl"
#: How long a request may wait in a parked phase before it reads as stuck.
STUCK_PHASE_SECONDS = 3600.0
#: How long a request may stay admissible with lane room, across admission
#: passes, without launching before it reads as stuck.
STUCK_ADMISSION_PASSES = 3
#: The prefix an unresolvable wait's obligation carries, spelled here for the
#: same import-order reason as the log's name.
WAIT_UNRESOLVABLE_PREFIX = "wait-unresolvable:"

_PASS_HISTORY_CACHE: dict[str, Any] = {}


def admission_pass_history() -> list[dict[str, Any]]:
    """Every admission pass the verdict log records, oldest first.

    One view reads this once and hands it to every row it classifies, so a
    request's stuck verdict is decided from one reading of the log and two rows
    in one view cannot disagree about what the passes recorded. The parsed
    records are memoised against the file's identity, so a view that classifies
    many requests parses the log once while a later append is still seen.
    """
    path = crew_home() / ADMISSION_VERDICT_LOG_NAME
    try:
        stat = path.stat()
    except OSError:
        return []
    signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    if _PASS_HISTORY_CACHE.get("signature") == signature:
        return list(_PASS_HISTORY_CACHE.get("records") or [])
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    _PASS_HISTORY_CACHE["signature"] = signature
    _PASS_HISTORY_CACHE["records"] = records
    return records


def _verdict_rows_for(
    passes: Sequence[Mapping[str, Any]], run_id: str
) -> list[Mapping[str, Any]]:
    """Every verdict a pass recorded for one request, oldest first."""
    if not run_id:
        return []
    return [
        row
        for record in passes
        for row in record.get("pointers") or ()
        if isinstance(row, Mapping) and str(row.get("run_id") or "") == run_id
    ]


def _admissible_unlaunched_passes(
    passes: Sequence[Mapping[str, Any]], run_id: str
) -> int:
    """How many of the latest passes left an admissible request unlaunched.

    Counted from the newest pass backwards, and only while each pass had lane
    room — the pass's own ``admissible_age_*`` figure, the measurement the drain
    view reports. A pass that held the request for its allowance, its lane's
    gate, a claim, or behind earlier requests had no room for it or decided
    against it on purpose, and either way the run of passes ends there.
    """
    from reckon.crew import queue_admission

    count = 0
    for record in reversed(passes):
        stamp = record.get("admissible_age_seconds")
        if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
            break
        rows = _verdict_rows_for((record,), run_id)
        if not rows:
            # A pass that never saw the request says nothing about it: the run
            # of unlaunched passes ends where the log stops mentioning it.
            break
        word = str(rows[-1].get("verdict") or "")
        if word in queue_admission.HOLD_VERDICTS or word in _LAUNCHED_VERDICTS:
            break
        count += 1
    return count


_LAUNCHED_VERDICTS = frozenset({"launched", "routed", "moved"})


def _stuck_wait_started(pointer: Mapping[str, Any], phase: str) -> datetime | None:
    """When the request entered the phase whose wait is being judged."""
    hold = pointer.get("queue_hold")
    if not isinstance(hold, Mapping):
        hold = {}
    if phase == "held":
        stamp = hold.get("started_at")
    elif phase == "queued":
        stamp = pointer.get("queued_at")
    elif phase == "launch-failed":
        stamp = pointer.get("failure_at")
    elif phase == "awaiting-upstream":
        stamp = pointer.get("waits_at") or pointer.get("created_at")
    else:
        stamp = pointer.get("queued_at") or pointer.get("created_at")
    return parse_utc(stamp)


def _request_waits(pointer: Mapping[str, Any]) -> list[str]:
    """The refs a request still waits on, as its own record states them."""
    refs = pointer.get("waits")
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, (list, tuple)):
        return []
    return [str(ref).strip() for ref in refs if str(ref).strip()]


def stuck_verdict(
    pointer: Mapping[str, Any],
    *,
    passes: Sequence[Mapping[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """The one verdict on whether one request is stuck, and why.

    The stop hook, ``crew view live`` and the drain view all read this, so none
    of them derives its own answer. Three cases make a request stuck:

    ``wait-unresolvable``
        it carries a wait no project can resolve, so the phase stamp is not the
        cause and waiting longer cannot clear it;
    ``admissible-unlaunched``
        every wait it declares is satisfied and it stayed admissible with lane
        room across :data:`STUCK_ADMISSION_PASSES` passes without launching;
    ``waiting``
        it has waited past :data:`STUCK_PHASE_SECONDS` in a parked phase and the
        pass that last examined it recorded a verdict that left it waiting.

    ``passes`` is the caller's own read of :func:`admission_pass_history`, taken
    once per view; a caller that passes none has the log read here.
    """
    now = now or datetime.now(UTC)
    run_id = str(pointer.get("run_id") or "")
    if not run_id:
        return None
    phase = str(pointer.get("phase") or "")
    if phase not in _DRAIN_STUCK_PHASES:
        return None
    if passes is None:
        passes = admission_pass_history()
    rows = _verdict_rows_for(passes, run_id)
    last = rows[-1] if rows else {}
    last_verdict = str(last.get("verdict") or "")
    started = _stuck_wait_started(pointer, phase)
    age = (now - started).total_seconds() if started is not None else None
    stage = str(last.get("stage") or "")
    stage_seconds = last.get("stage_seconds")

    def row(kind: str, reason: str) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "phase": phase,
            "kind": kind,
            "reason": reason,
            "since": started.isoformat() if started is not None else "",
            "age_seconds": round(age, 3) if age is not None else None,
            "last_verdict": last_verdict,
            "stage": stage,
            "stage_seconds": stage_seconds,
            "stalled": kind == "waiting" and last_verdict == "stalled",
        }

    unresolvable = [
        str(detail)
        for detail in pointer.get("upstream_obligations") or ()
        if str(detail).startswith(WAIT_UNRESOLVABLE_PREFIX)
    ]
    if unresolvable:
        return row("wait-unresolvable", unresolvable[0])
    if phase == "queued" and not _request_waits(pointer):
        counted = _admissible_unlaunched_passes(passes, run_id)
        if counted >= STUCK_ADMISSION_PASSES:
            return row(
                "admissible-unlaunched",
                f"admissible with lane room for {counted} admission passes "
                "without launching",
            )
    if (
        age is not None
        and age >= STUCK_PHASE_SECONDS
        and last_verdict in _DRAIN_STUCK_VERDICTS
    ):
        where = f" at the {stage} stage" if stage else ""
        return row("waiting", f"{last_verdict}{where} for {round(age, 0):.0f}s")
    return None


def stuck_reason(pointer: Mapping[str, Any], *, passes=None, now=None) -> str:
    """The reason, or empty, for a request a surface is drawing."""
    verdict = stuck_verdict(pointer, passes=passes, now=now)
    return str(verdict.get("reason") or "") if verdict is not None else ""


def _drain_week_view(project: str, pointers: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise the queue and its recent throughput from one pointer read."""
    from reckon import ledger

    now = datetime.now(UTC)
    day_ago = now - timedelta(days=1)
    landed, _version = ledger.load(project, use_index=False)
    #: The passes' own record, read once for the whole view and handed to the
    #: one stuck verdict every row is judged by.
    passes = admission_pass_history()
    #: The age of the oldest request the last pass could launch and did not,
    #: while its lane had room. The pass measures it with the lane's own gate
    #: and allowance, so the view reports the measurement rather than judging
    #: room a second time from a pointer.
    admissible_age: float | None = None
    for record in passes:
        stamp = record.get("admissible_age_seconds")
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
            admissible_age = round(float(stamp), 3)

    def empty() -> dict[str, Any]:
        return {
            "phases": dict.fromkeys(_DRAIN_WEEK_PHASES, 0),
            "held_reasons": {},
            "launches_24h": 0,
            "landings_24h": 0,
            "remaining": 0,
            "finish_estimate_days": None,
            "stuck": [],
            "admissible_age_seconds": admissible_age,
        }

    project_view = empty()
    plans: dict[str, dict[str, Any]] = {}
    landed_ids = {str(record.get("run_id") or "") for record in landed["runs"]}

    def targets(plan: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return project_view, plans.setdefault(plan, empty())

    for pointer in pointers:
        if str(pointer.get("run_id") or "") in landed_ids:
            continue
        node = pointer.get("node")
        if not isinstance(node, Mapping):
            node = {}
        plan = str(node.get("plan") or pointer.get("plan") or "")
        phase = str(pointer.get("phase") or "")
        if phase in {"awaiting-upstream", "queued", "held", "blocked-upstream"}:
            bucket = phase
        elif phase in {"failed", "launch-failed"}:
            bucket = "failed"
        else:
            bucket = "launched"
        started = parse_utc(pointer.get("launched_at"))
        hold = pointer.get("queue_hold")
        if not isinstance(hold, Mapping):
            hold = {}
        reason = str(hold.get("reason") or pointer.get("reason") or "unspecified")
        # The stuck verdict is the one function every surface reads, so the
        # drain view reports the reason the hook and the live view report
        # rather than deriving a second answer from the same log.
        run_id = str(pointer.get("run_id") or "")
        verdict = stuck_verdict(pointer, passes=passes, now=now)
        for view in targets(plan):
            view["phases"][bucket] += 1
            view["remaining"] += 1
            if bucket == "held":
                view["held_reasons"][reason] = view["held_reasons"].get(reason, 0) + 1
            if started is not None and day_ago <= started <= now:
                view["launches_24h"] += 1
            if verdict is not None:
                view["stuck"].append(
                    {
                        "run_id": run_id,
                        "phase": phase,
                        "kind": verdict["kind"],
                        "reason": verdict["reason"],
                        "since": verdict.get("since") or "",
                        "age_seconds": verdict.get("age_seconds"),
                        "last_verdict": verdict.get("last_verdict") or "",
                        # The stall's own record, when this request has one: the
                        # stage that held it and that stage's duration on the
                        # last pass, so a reader learns which of release, launch
                        # and land to look at.
                        "stalled": bool(verdict.get("stalled")),
                        "stage": verdict.get("stage") or "",
                        "stage_seconds": verdict.get("stage_seconds"),
                    }
                )

    from reckon.crew.recovery_classification import _promoted_awaiting_merge

    for record in landed["runs"]:
        plan = str(record.get("plan") or "")
        if _promoted_awaiting_merge(
            {**record, "project": project}, moment=now.timestamp()
        ):
            continue
        completed = parse_utc(record.get("completed_at"))
        worker_exit = record.get("worker_exit")
        if not isinstance(worker_exit, Mapping):
            worker_exit = {}
        launched = parse_utc(worker_exit.get("launched_at"))
        for view in targets(plan):
            view["phases"]["landed"] += 1
            if completed is not None and day_ago <= completed <= now:
                view["landings_24h"] += 1
            if launched is not None and day_ago <= launched <= now:
                view["launches_24h"] += 1

    for view in (project_view, *plans.values()):
        rate = view["landings_24h"]
        view["finish_estimate_days"] = view["remaining"] / rate if rate else None
    return {"project": project_view, "plans": plans}


_ROW_SNAPSHOT: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "reckon_closure_row_snapshot", default=None
)
_ROW_EXCUSED: ContextVar[set[str] | None] = ContextVar(
    "reckon_closure_row_excused", default=None
)


def _row_snapshot(pointer: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The live pointers one run is counted among.

    A reader counting rows over a snapshot enters :func:`row_scope`, so a view
    over many pointers reads the directory once instead of once per row. A
    caller deriving a single row leaves the scope unset and the row reads the
    pointers itself, through the quiet reader: a watcher transition is a public
    event, and deriving one run's row is not a reason to publish one.
    """
    snapshot = _ROW_SNAPSHOT.get()
    if snapshot is not None:
        return snapshot
    project = str(pointer.get("project") or "")
    return _list_live_records(project=project or None)


@contextmanager
def row_scope(pointers: Iterable[Mapping[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    """Derive closure rows for one pointer snapshot, reading the excuse once.

    Every reader that counts rows over a snapshot enters this scope, so the
    pointer directory and each round's manifest are read once for the whole
    reading rather than once per pointer. The two context variables carry the
    snapshot and the excuse set to :func:`_drain_row`, which keeps its
    per-pointer signature for the callers that reach it directly.

    The snapshot is copied row by row: a listing hands out the memo's read-only
    view, and the derivation stamps the observation a liveness read makes into
    the row it derived, so a copy per row keeps the stamp off the memo every
    later listing reads.
    """
    points = [dict(pointer) for pointer in pointers]
    snapshot_token = _ROW_SNAPSHOT.set(points)
    excused_token = _ROW_EXCUSED.set(_in_flight_round_ids(points))
    try:
        yield points
    finally:
        _ROW_EXCUSED.reset(excused_token)
        _ROW_SNAPSHOT.reset(snapshot_token)


def _round_has_delivered(pointer: Mapping[str, Any]) -> bool:
    """Whether a review or repair round has already written a terminal manifest.

    A round still working is the work its subject waits on, so neither the
    subject nor the round is a duty yet. A round that has delivered is itself
    the coordinator's next action — completing it is the duty — so its own
    pointer stays counted, which is what a plan-review round holding a live
    pointer shows.
    """
    from reckon.crew.recovery_stream import manifest_status_is_terminal
    from reckon.crew.reports import ManifestParseError, parse_manifest

    path = str(pointer.get("manifest_path") or "")
    if not path:
        return False
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    try:
        status = parse_manifest(text, path=path).get("status") or ""
    except ManifestParseError:
        return False
    return manifest_status_is_terminal(status)


def _in_flight_round_ids(pointers: Iterable[Mapping[str, Any]]) -> set[str]:
    """Run ids the closure count leaves out because a review or repair is working.

    A delivered run whose own review or repair is under way owes its coordinator
    nothing until that work ends: the reflex owns the next step, so counting the
    run reports a duty no coordinator can act on. The working review or repair
    run is left out for the same reason — it is the work, not a verdict awaiting
    reconciliation. A request the lane has only queued is not working yet, so it
    is not excused and keeps the count a parked request always has.
    """
    from reckon.crew import recovery
    from reckon.crew import repair as repair_module

    live = list(pointers)
    launched = [
        pointer for pointer in live if str(pointer.get("phase") or "") != "queued"
    ]
    excused: set[str] = set()
    rounds: set[str] = set()
    repair_sources: set[str] = set()
    for pointer in launched:
        run_id = str(pointer.get("run_id") or "")
        is_review = recovery._is_review_run(pointer)
        is_repair = recovery._is_repair_node(pointer)
        if not run_id or not (is_review or is_repair):
            continue
        rounds.add(run_id)
        if _round_has_delivered(pointer):
            continue
        excused.add(run_id)
        if is_repair:
            node_id = str((pointer.get("node") or {}).get("id") or "")
            source = repair_module.round_node_source(
                node_id, repair_module.REPAIR_NODE_PREFIX
            )
            if source:
                repair_sources.add(source)
    for pointer in live:
        run_id = str(pointer.get("run_id") or "")
        if not run_id or run_id in excused or run_id in rounds:
            continue
        node_id = str((pointer.get("node") or {}).get("id") or "")
        if run_id in repair_sources or (node_id and node_id in repair_sources):
            excused.add(run_id)
            continue
        standing = recovery._review_in_flight(pointer, pointers=launched)
        if standing and standing in excused:
            excused.add(run_id)
    return excused


def _closure_rows(pointers: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The drain rows for one snapshot, with in-flight rounds not counted.

    The rows of a subject run are left in place — a reader can still see the run
    and why it is not counted — so the count and the list cannot disagree about
    how many runs the counted set holds.
    """
    with row_scope(pointers) as points:
        return [_drain_row(pointer) for pointer in points]


def _undisposed_sub_floor(project: str, session: str | None) -> int:
    """The undisposed sub-floor review rows closure must not close over.

    A review dimension below its declared floor is a finding with its own
    disposition, so closure counts it beside the unreconciled runs: a session
    that closed with one unanswered told a reader its project was drained while
    a recorded finding still owed a repair. The population is derived once, in
    the obligations view, and this reader only narrows it to the session whose closure
    it is part of. Ownerless rows count for every session, the rule the
    unreconciled count already uses.
    """
    from reckon.crew import obligations

    try:
        by_session = obligations.undisposed_sub_floor_runs_by_session(project)
    except (OSError, ValueError):
        return 0
    if not by_session:
        return 0
    if session is None:
        return len({run_id for runs in by_session.values() for run_id in runs})
    return len(set(by_session.get("", ())) | set(by_session.get(session, ())))


def drain(project: str, *, session: str | None = None) -> dict[str, Any]:
    """Return the closure drain derived from one project's live pointers.

    Without ``session`` every project pointer contributes, preserving the
    established project-wide view. With it, only pointers dispatched by that
    session contribute to the closure count and peer-session rows remain
    visible separately. A handoff remains valid until the receiving session
    reconciles the pointer. ``still-working`` is narrower: it excuses only a
    pointer whose current classification remains ``running``. Any missing,
    malformed, unknown or expired disposition therefore contributes to
    ``unreconciled_runs``.
    """
    from reckon.crew.recovery import _partition_session_rows

    # ``still-working`` is a current liveness claim, so the classification
    # rechecks it rather than letting a historical ``process_alive`` field
    # keep the closure fence open after a terminal manifest arrives. The
    # recheck is the host-gated reading, and only a reading this host
    # stands behind counts: this host asks the process table only for a run
    # it launched, and a pid number it happens to hold from another host's
    # run belongs to some other process. A local probe here would hand that
    # foreign run a live reading it never earned — the same borrowed life
    # the directory row and the retained-work clause refuse — and an
    # unproven answer is carried no further than the row, because the
    # closure fence turns on whether the worker lives now rather than on
    # what a pointer's writer recorded at launch.
    pointers = list_live(project=project)
    rows = _closure_rows(pointers)

    counted, peers = _partition_session_rows(rows, session)
    unreconciled = sum(1 for row in counted if row["unreconciled"])
    sub_floor = _undisposed_sub_floor(project, session)
    plans = _drain_plan_states(project)
    executable_remainder, uncovered_plans = _drain_executable_remainder(plans)
    result = {
        "project": project,
        "live_pointers": len(counted),
        "disposed_runs": len(counted) - unreconciled,
        "unreconciled_runs": unreconciled,
        "undisposed_sub_floor": sub_floor,
        "executable_remainder": executable_remainder,
        "uncovered_plans": uncovered_plans,
        "drained": (
            unreconciled == 0
            and sub_floor == 0
            and executable_remainder == 0
            and uncovered_plans == 0
        ),
        "dispositions": list(RUN_DRAIN_DISPOSITIONS),
        "runs": counted,
        "unloaded": _unloaded_sections(project, pointers, plans),
        "week": _drain_week_view(project, pointers),
    }
    if session is not None:
        result.update(
            {
                "session": session,
                "peer_pointers": len(peers),
                "peer_runs": peers,
            }
        )
    return result


def drain_unreconciled_by_session(
    project: str, *, pointers: Iterable[Mapping[str, Any]] | None = None
) -> dict[str, int]:
    """The drain's unreconciled count for every session, derived once.

    A sweep needs the count for each session it publishes for, and deriving the
    rows once and partitioning them per session keeps that from repeating every
    pointer's classification for each reader. Rows with no recorded owner count
    for every session, exactly as :func:`drain` counts them.

    ``pointers`` is the snapshot the caller's own pass is deriving from, so a
    reader already holding one population counts over it instead of listing and
    decoding every pointer again. With none the directory is listed here.
    """
    from reckon.crew.recovery import _partition_session_rows

    population = list_live(project=project) if pointers is None else list(pointers)
    rows = _closure_rows(population)
    counts: dict[str, int] = {}
    for session in {str(row.get("session") or "") for row in rows} | {""}:
        counted, _peers = _partition_session_rows(rows, session)
        counts[session] = sum(1 for row in counted if row["unreconciled"])
    return counts


def unreconciled_for_session(counts: Mapping[str, int], session: str) -> int:
    """One session's unreconciled count, read from the map one pass derived.

    An ownerless row counts toward every session, but a map can only name the
    owners it saw, so :func:`drain_unreconciled_by_session` cannot hold a key
    for a session that owns no row of its own: its population is ownerless
    runs alone. Reading the requested session's absence as zero therefore
    reported no unreconciled run to a session the closure counted one for,
    while another of its sessions was told the same population numbered one.
    The ownerless partition is the answer for any session the map does not
    name, because the owners it does name are the only rows that partition
    leaves out.
    """
    return int(counts.get(session, counts.get("", 0)))


# The producer's lease registration. It is separate from the seat record because
# the seat is an advisory lock held on its own file's inode for the producer's
# whole life: a follower that had to renew the lease could never take that lock,
# and a write that replaced that inode by rename would detach the seat lock the
# process table checks depend on. This file carries no lock of its own for the
# same reason a replace is safe here and not there — its inode may churn — so
# writers serialise on a sibling lock file that is never renamed.
DEFAULT_PRODUCER_LEASE_SECONDS = 600.0
PRODUCER_LEASE_ENV = "RECKON_PRODUCER_LEASE_SECONDS"


def watch_registration_path(project: str) -> Path:
    """Stable JSON registration the producer's lease is read from and written to."""
    base = watch_lock_path(project)
    return base.with_name(base.name + ".registration")


def watch_registration_lock_path(project: str) -> Path:
    """Lock serialising the two writers of one project's registration."""
    base = watch_registration_path(project)
    return base.with_name(base.name + ".lock")


def _utc_epoch_seconds() -> float:
    """Current time as epoch seconds, matching a file mtime's clock."""
    return datetime.now(tz=UTC).timestamp()


def producer_lease_seconds() -> float:
    """The effective producer lease interval, in seconds.

    ``RECKON_PRODUCER_LEASE_SECONDS`` overrides the ten-minute default so a
    test can run a lease of a few seconds. A missing, unparseable or
    non-positive override falls back to the default rather than to zero, because
    a lease of zero would end every producer on its first wake-up.
    """
    return read_duration_override(
        PRODUCER_LEASE_ENV, DEFAULT_PRODUCER_LEASE_SECONDS, 0, False
    )


def read_watch_registration(project: str) -> dict[str, Any]:
    """Read a project's lease registration, tolerating absence or a torn read."""
    try:
        value = json.loads(watch_registration_path(project).read_text() or "{}")
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def watch_lease_renewed_at(project: str) -> float | None:
    """The instant a follower last renewed the project's producer lease."""
    value = read_watch_registration(project).get("lease_renewed_at")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def update_watch_registration(project: str, **fields: Any) -> dict[str, Any]:
    """Read-modify-write the producer's registration, atomically.

    The registration has two writers — the producer, which records its pid and
    current poll interval, and each live follower, which records
    ``lease_renewed_at`` on every renewal. A whole-record replace by either one
    would drop the other's field, so each merges its fields into what is on
    disk. The read and the write are serialised by the sibling lock, and the
    write lands by renaming a fresh sibling over the destination, so a reader
    never observes a partial record and a reader that sees the file mid-write
    sees the whole previous record instead.
    """
    path = watch_registration_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = watch_registration_lock_path(project)
    with exclusive_lock(lock):
        record = read_watch_registration(project)
        record.setdefault("project", project)
        record.update(fields)
        write_json_atomically(path, record)
    return record


def renew_producer_lease(
    project: str, *, now: float | None = None
) -> dict[str, Any] | None:
    """A live follower's lease renewal for its project's producer.

    Called on the follower's wait pass. It is throttled to half the lease
    interval so a tight poll loop does not rewrite the shared record on every
    tick — the configured cadence for "at least once per half interval" — and
    it refuses to write when no producer is live, so a follower arming an
    already-exited producer does not resurrect its registration.
    """
    if not producer_live(project):
        return None
    moment = _utc_epoch_seconds() if now is None else float(now)
    previous = watch_lease_renewed_at(project)
    if previous is not None and moment - previous < producer_lease_seconds() / 2:
        return read_watch_registration(project)
    return update_watch_registration(project, lease_renewed_at=moment)


@dataclass
class _WatchStreamProducer:
    """In-process transition memory owned by the kernel-backed watcher seat."""

    path: Path
    known: dict[str, dict[str, Any]]
    stall_window: str
    fleet_seen: bool = False
    # The state the stream last published for each live run, as read before this
    # producer's own first sweep appended to it. One read serves both writers of
    # the stream: the sweep seeds the rows it appends, and the seat's own ticker
    # seeds the transitions it yields, so a run that moved while the seat was
    # down reads as a transition on stdout and in the stream alike.
    seeded_states: dict[str, str] = field(default_factory=dict)
    # Whether the last tick's read was deferred because the resolved config did
    # not load. Held so the producer can retry the tick on its own beat, the
    # deferral is announced once per episode rather than on every retry, and
    # the flag is cleared the moment a tick reads the config cleanly.
    tick_deferred: bool = False
    # The thread retrying a deferred tick. A tick whose config does not load
    # owes transitions it has not published, and a seat whose caller only lists
    # the fleet when a document it reads has moved would never come back for
    # them: the repaired config is not one of those documents, so the retry is
    # armed here rather than left to a later listing that may never arrive.
    deferred_retry: threading.Thread | None = None
    # The sweep runs off the producer's transition path: a transition is
    # written the moment it is detected, and the derivation the sessions'
    # snapshots are sliced from runs behind it. The lock keeps a trigger that
    # arrives while a sweep is in flight from starting a second one — the
    # trigger is skipped, not queued — and the thread reference is what a
    # caller waits on when it needs the published state to have settled.
    sweep_lock: threading.Lock = field(default_factory=threading.Lock)
    sweep_thread: threading.Thread | None = None


_WATCH_STREAM_PRODUCERS: dict[str, _WatchStreamProducer] = {}

# The line a producer prints when a tick's read cannot resolve the config. A
# merge that lands a layer which does not validate is a transient state of the
# file tree, so the tick is deferred and retried rather than allowed to end the
# seat; the marker is what a reader greps the producer's log for.
WATCH_TICK_DEFERRAL_MARKER = "reckon crew watch deferred its tick"

# How often a deferred tick is retried while the resolved config will not load.
# The retry is a republish of the transitions the deferred tick owed, so it
# rides the producer's own poll rate: a file corrected a moment later is
# published within a poll of the repair, and a layer left broken costs one
# failed read per interval rather than a silent seat.
WATCH_DEFERRAL_RETRY_SECONDS = 1.0


def _watch_stream_snapshots(
    records: Iterable[Mapping[str, Any]], *, stall_window: str
) -> dict[str, dict[str, Any]]:
    """Reduce live pointers to the state carried by the human ticker."""
    from reckon.crew.recovery import _utc_seconds, _watch_snapshot

    moment = _utc_seconds()
    stall_seconds = parse_duration(stall_window)
    pointers = list(records)
    passes = admission_pass_history()
    return {
        str(record.get("run_id") or ""): _watch_snapshot(
            record,
            moment=moment,
            stall_seconds=stall_seconds,
            pointers=pointers,
            passes=passes,
        )
        for record in _tick_pointers(pointers)
        if record.get("run_id")
    }


def parse_stream_line(line: str) -> dict[str, Any] | None:
    """Return one stream event, tolerating a line an older producer wrote.

    The durable stream carries the transition object rather than its rendered
    line, because a rendered line cannot say which session owns the run and a
    reader that cannot answer that cannot filter to its own fleet. A producer
    holds its code until it is restarted, so lines written before the format
    changed stay readable and are passed through with their ownership unknown —
    dropping them would lose exactly the signal a follower exists to carry.
    """
    text = line.strip()
    if not text:
        return None
    try:
        event = json.loads(text)
    except (TypeError, ValueError):
        return {"legacy": True, "rendered": text, "session": None, "event": "legacy"}
    if not isinstance(event, dict):
        return {"legacy": True, "rendered": text, "session": None, "event": "legacy"}
    event.setdefault("legacy", False)
    return event


def read_stream_events(path: Path, *, offset: int = 0) -> Iterable[dict[str, Any]]:
    """Yield every event a stream holds from one byte offset onward."""
    if not Path(path).is_file():
        return
    with Path(path).open(encoding="utf-8", errors="replace") as stream:
        stream.seek(offset)
        for line in stream:
            event = parse_stream_line(line)
            if event is not None:
                yield event


@dataclass
class WatchStreamMemory:
    """What one process has already parsed from a project's watch stream.

    The stream is append-only and only grows, so a reader that remembers the
    byte offset it consumed and the reduction it built from those bytes never
    re-parses a record it has already seen. The file's identity and size are
    kept beside the offset so a stream that was truncated or replaced is read
    from the start again rather than trusted to be an extension.
    """

    path: Path
    device: int
    inode: int
    offset: int
    latest: dict[str, dict[str, Any]]


_WATCH_STREAM_MEMORY: dict[str, WatchStreamMemory] = {}
_WATCH_STREAM_LOCK = threading.Lock()


def watch_stream_latest_events(project: str) -> dict[str, dict[str, Any]]:
    """The latest classified transition per run in one project's watch stream.

    Both readers of the stream — the sprint liveness derivation and the live-run
    classification — need the same fact: the newest transition recorded for each
    run. Parsing the stream once and sharing the reduction means a read parses
    each line at most once however many readers consult it, and a long-lived
    process parses only the bytes appended since its last read. A stream whose
    identity changed, or whose size fell below the parsed offset, was replaced
    or truncated, so it is parsed again from the start.

    The reduction is keyed by run id and holds only events that carry a
    classification (``recovery_classification`` or ``to_state``), which is the
    set both readers already act on. Rows without a run id — a lift, a queued
    admission — name no run and are not recorded here.

    The offset advance and the reduction are held under one lock: two server
    threads reading the same stream must not both consume the same appended
    bytes and advance the offset past them, which would skip those records for
    every later read.
    """
    path = watch_stream_path(project)
    with _WATCH_STREAM_LOCK:
        try:
            stat_result = path.stat()
        except OSError:
            _WATCH_STREAM_MEMORY.pop(project, None)
            return {}
        memory = _WATCH_STREAM_MEMORY.get(project)
        identity = (stat_result.st_dev, stat_result.st_ino)
        if (
            memory is None
            or memory.path != path
            or (memory.device, memory.inode) != identity
            or stat_result.st_size < memory.offset
        ):
            memory = WatchStreamMemory(
                path=path, device=identity[0], inode=identity[1], offset=0, latest={}
            )
        if stat_result.st_size > memory.offset:
            try:
                with path.open("rb", buffering=0) as stream:
                    stream.seek(memory.offset)
                    appended = stream.read()
            except OSError:
                _WATCH_STREAM_MEMORY.pop(project, None)
                return dict(memory.latest)
            boundary = appended.rfind(b"\n")
            if boundary >= 0:
                # Only complete lines are consumed: a half-written last record
                # is left for the next read, which returns it whole.
                complete = appended[: boundary + 1]
                memory.offset += len(complete)
                for raw in complete.split(b"\n"):
                    if not raw:
                        continue
                    event = parse_stream_line(raw.decode("utf-8"))
                    if event is None or event.get("legacy"):
                        continue
                    run_id = str(event.get("run_id") or "")
                    classification = str(
                        event.get("recovery_classification")
                        or event.get("to_state")
                        or ""
                    )
                    if run_id and classification:
                        memory.latest[run_id] = event
        _WATCH_STREAM_MEMORY[project] = memory
        return dict(memory.latest)


def read_whole_line(stream) -> str:
    """Read one complete line, leaving a half-written line for a later read.

    A producer appends one JSON record per line and may still be writing the
    last one when a follow loop reads: ``readline`` then returns the bytes
    written so far, without a newline. Admitting that fragment as a whole
    record would deliver the record truncated, and advancing the handle past it
    would put the recorded offset inside a line, so the completion would be
    read as a second fragment and the record would reach a request in two
    pieces or not at all. So a line that does not end in a newline is not
    returned: the handle is left where the line began, and the next read
    returns it whole and once, after the completion lands.

    The empty string is returned both at end of file and while the only bytes
    left are an unterminated line, which is the same answer the caller acts on:
    wait, then read again.
    """
    start = stream.tell()
    line = stream.readline()
    if line and not line.endswith("\n"):
        stream.seek(start)
        return ""
    return line


def line_boundary(path: Path, *, chunk: int = 64 * 1024) -> int:
    """The byte after the last newline in a file, read backward in chunks.

    A stream's size taken while a producer is mid-append falls inside a record.
    A reader that starts there or reads to there opens or stops inside a line,
    so the boundary a reader is given must be the byte after the last newline
    at or before the size. The scan reads at most ``chunk`` bytes per step from
    the end, so finding one newline no longer costs a full-file read and a
    same-size buffer: for the ordinary case, where the last record is short, it
    reads a single chunk and stops. A file with no newline at all is scanned in
    full, which is the only answer it admits.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if size <= 0:
        return 0
    try:
        with path.open("rb", buffering=0) as stream:
            end = size
            while end > 0:
                start = max(0, end - chunk)
                stream.seek(start)
                data = stream.read(end - start)
                newline = data.rfind(b"\n")
                if newline >= 0:
                    return start + newline + 1
                end = start
    except OSError:
        return 0
    return 0


def _append_watch_lines(path: Path, events: Iterable[Mapping[str, Any]]) -> None:
    """Durably append complete transition records without replacing history."""
    payload = "".join(
        f"{json.dumps(dict(event), sort_keys=True)}\n" for event in events
    )
    if not payload:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _stream_transition(
    project: str,
    *,
    snapshot: Mapping[str, Any],
    previous: str | None,
    current: str,
    counts: Mapping[str, Any],
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the transition object consumed by the established formatter.

    ``pointers`` is the fleet reading the caller already holds, so a row that
    names a review's reviewed run resolves it against that reading instead of
    listing the fleet a second time.
    """
    from reckon.crew.recovery import _watch_transition

    return _watch_transition(
        project,
        kind="baseline" if previous is None else "transition",
        snapshot=snapshot,
        previous=previous,
        current=current,
        counts=counts,
        pointers=pointers,
    )


def _iter_stream_lines_backwards(
    path: Path, *, chunk: int = 64 * 1024
) -> Iterable[str]:
    """Yield a stream file's lines from its last to its first.

    The read is taken from the end in fixed-size chunks, so recovering an
    earlier state costs only the tail a caller walks rather than the whole
    history. A line that does not decode is yielded with replacement
    characters and left to the caller to skip: a tail caught mid-append by a
    live writer is not a reason to end the read.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size <= 0:
        return
    try:
        with path.open("rb", buffering=0) as stream:
            end = size
            held = b""
            while end > 0:
                start = max(0, end - chunk)
                stream.seek(start)
                block = stream.read(end - start)
                end = start
                parts = (block + held).split(b"\n")
                held = parts[0]
                for segment in reversed(parts[1:]):
                    if segment.strip():
                        yield segment.decode("utf-8", "replace")
            if held.strip():
                yield held.decode("utf-8", "replace")
    except OSError:
        return


def _earliest_created(created: Iterable[str]) -> datetime | None:
    """The earliest parseable creation instant among these runs, or None."""
    stamps = [parse_utc(value) for value in created]
    present = [stamp for stamp in stamps if stamp is not None]
    return min(present) if present else None


def _seed_published_states(
    path: Path, live_created: Mapping[str, str]
) -> dict[str, str]:
    """The state a stream last published for each live run, read from its end.

    The producer holds memory only for its own life, so a replacement starting
    over a stream its predecessor wrote has nothing to compare against: a run
    whose state moved while the seat was down would then read as inventory and
    draw a baseline, and a baseline is not the news a follower wakes on. The
    state to continue from is the last one the stream carries for each live run.

    The read walks the stream backwards so a long history costs only the tail
    that names a live run, and stops as soon as every live run is found or the
    rows it reaches predate the earliest ``created_at`` among the live runs it
    has not found: no run is published before it is created, so nothing older
    can name one still outstanding. A row that cannot be read is skipped rather
    than ending the read, because a tail caught mid-append by the producer is
    not worth the memory this read is reconstructing.
    """
    found: dict[str, str] = {}
    outstanding = {
        run_id: str(created) for run_id, created in live_created.items() if run_id
    }
    if not outstanding:
        return found
    for line in _iter_stream_lines_backwards(path):
        try:
            row = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(row, Mapping):
            continue
        run_id = str(row.get("run_id") or "")
        if run_id in outstanding:
            outstanding.pop(run_id)
            state = row.get("to_state")
            if state:
                found[run_id] = str(state)
            if not outstanding:
                break
        reached = parse_utc(row.get("observed_at"))
        earliest = _earliest_created(outstanding.values())
        if reached is not None and earliest is not None and reached < earliest:
            break
    return found


def _live_created(records: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Each live run's creation instant, keyed by run id."""
    return {
        str(record.get("run_id") or ""): str(record.get("created_at") or "")
        for record in records
        if record.get("run_id")
    }


def _publish_watch_transitions(
    project: str,
    producer: _WatchStreamProducer,
    records: Iterable[Mapping[str, Any]],
) -> bool:
    """Append each fleet state transition once for the active producer.

    The tick's own read is fallible: composing a transition prices the run
    against the resolved configuration, and a merge can leave a layer that does
    not validate under a seat that is already armed. A config error is deferred
    rather than fatal — one dim line names it, and the producer retries the
    tick on its own beat — so a file resolved a moment later costs one fleet
    observation, not the producer. Nothing is committed until the whole tick
    succeeds, so a deferred tick neither advances the fold's memory nor drops
    the transitions it owes.

    Reports whether this sweep appended a transition, which is the event the
    session snapshots republish on.
    """
    from reckon.crew.recovery import (
        _transition_counts,
        fleet_transitions,
        handover_run_ids,
    )
    from reckon.flight import FlightConfigError

    # Read before the snapshots are classified, as close to the caller's
    # pointer listing as this tick can, so a request an admission pass holds
    # mid-launch reads as still queued rather than withdrawn.
    handed = handover_run_ids(project)
    # Held, because the first sweep reads the same records twice: once for the
    # snapshots it publishes and once for the creation instants the seed bounds
    # its read with.
    records = list(records)
    current = _watch_stream_snapshots(records, stall_window=producer.stall_window)
    if not current and not producer.fleet_seen:
        return False

    # Whether this episode's deferral has already been named. Read before the
    # flag is set, so a retry says nothing and only the first failed tick of a
    # contiguous broken stretch prints the line.
    announced_deferral = producer.tick_deferred

    try:
        if not producer.fleet_seen:
            # Read the stream's memory before this sweep appends to it, so the
            # seed is the predecessor's last word for a run rather than this
            # producer's own first row. A run the stream named at another state
            # moved while the seat was down, and that row is the news a follower
            # wakes on; a run the stream never named is inventory and is
            # published as a baseline. A run that stands where the stream last
            # published it is named again by no row: the stream already carries
            # its state, and a repeated baseline would draw it with no change.
            published = _seed_published_states(producer.path, _live_created(records))
            # Kept on the producer, because the seat's own ticker starts after
            # this sweep has already appended these rows: a ticker that read the
            # stream for itself would find this producer's own first row for
            # every run and so announce every one of them as unchanged, losing
            # exactly the transitions this seed was taken to carry.
            producer.seeded_states = published
            baseline = {run_id: dict(snapshot) for run_id, snapshot in current.items()}
            counts = _transition_counts(current, pointers=records)
            lines: list[dict[str, Any]] = []
            for run_id, snapshot in current.items():
                state = str(snapshot["state"])
                seeded = published.get(run_id)
                # A run whose state equals the one the stream last published for
                # it is neither news nor needed inventory: the stream already
                # carries that state, so a fresh baseline here would draw the
                # run again with no change between the rows. A cold follower
                # builds its inventory from the live pointers, not these rows.
                if seeded is not None and seeded == state:
                    continue
                lines.append(
                    _stream_transition(
                        project,
                        snapshot=snapshot,
                        previous=seeded,
                        current=state,
                        counts=counts,
                        pointers=records,
                    )
                )
            _append_watch_lines(producer.path, lines)
            producer.fleet_seen = True
            producer.known = baseline
            producer.tick_deferred = False
            return True

        # The same fold the seat's own ticker uses, so a follower reading the
        # stream and a reader watching the seat's stdout cannot disagree about
        # either the transitions or their counts.
        folded, next_known = fleet_transitions(
            producer.known, current, handovers=handed
        )
        lines = [
            _stream_transition(
                project,
                snapshot=snapshot,
                previous=previous,
                current=state,
                counts=event_counts,
                pointers=records,
            )
            for snapshot, previous, state, event_counts in folded
        ]
        _append_watch_lines(producer.path, lines)
        producer.known = next_known
        producer.tick_deferred = False
        return bool(lines)
    except FlightConfigError as exc:
        producer.tick_deferred = True
        _arm_deferred_watch_tick_retry(project, producer)
        if not announced_deferral:
            _announce_watch_tick_deferral(exc)
        return False


_SWEEP_LOCAL = threading.local()


def _publish_watch_stream(project: str, records: Iterable[Mapping[str, Any]]) -> None:
    """Fold this sweep's fleet state, then publish the sessions' snapshots.

    A sweep publishes the obligations it derives from the same live pointers,
    and that derivation reads them through :func:`list_live` — one of this
    function's own callers — so a call made from inside a running sweep is left
    to that sweep rather than re-entered. The transition write never waits on
    the derivation: the sweep runs in its own thread, one at a time, and a
    trigger arriving while one is in flight is skipped.

    The transition write reads the live pointers again for itself: composing a
    transition classifies each pointer, and a run awaiting review classifies by
    asking whether a review is in flight, which lists the project's live runs
    through :func:`list_live`. That listing would publish this stream again, so
    a call made from inside a running transition on this thread is left to that
    transition for the same reason the sweep's is.
    """
    if getattr(_SWEEP_LOCAL, "in_sweep", False) or getattr(
        _SWEEP_LOCAL, "in_transition", False
    ):
        return
    producer = _WATCH_STREAM_PRODUCERS.get(project)
    if producer is None:
        return
    _SWEEP_LOCAL.in_transition = True
    try:
        transition_fired = _publish_watch_transitions(project, producer, records)
    finally:
        _SWEEP_LOCAL.in_transition = False
    _start_obligation_sweep(project, transition_fired=transition_fired)


def _start_obligation_sweep(project: str, *, transition_fired: bool) -> bool:
    """Start one obligations sweep, or report that one is already in flight.

    Both triggers take this one path: the change gate folds its transitions and
    then starts a sweep that knows whether a transition fired, and the
    producer's own beat starts one with no transition at all. One sweep runs at
    a time, and a trigger arriving while a sweep is in flight is skipped rather
    than queued — the sweep's floor interval decides whether that pass writes,
    so a skipped trigger costs no freshness.

    A trigger raised from inside a running sweep is left to that sweep. This is
    load-bearing rather than defensive: the derivation lists the fleet through
    the same call that publishes this stream, so re-entering here would publish
    a second stream from within the first.
    """
    if getattr(_SWEEP_LOCAL, "in_sweep", False):
        return False
    producer = _WATCH_STREAM_PRODUCERS.get(project)
    if producer is None:
        return False
    if not producer.sweep_lock.acquire(blocking=False):
        return False
    producer.sweep_thread = threading.Thread(
        target=_run_obligation_sweep,
        args=(project, producer, transition_fired),
        name=f"reckon-obligations-sweep-{project}",
        daemon=True,
    )
    producer.sweep_thread.start()
    return True


def publish_obligations_on_beat(project: str) -> bool:
    """Start one obligations sweep without asking for a fleet read.

    A session's snapshot carries an age, so publishing a fresh one becomes due
    by the passage of time alone. Every other trigger for the sweep reads a
    document — a transition, a file under the state or plan tree, or the crew
    home's fingerprint — and a fleet that is simply quiet moves none of them, so
    a producer reachable only through those triggers goes on holding the seat
    while its sessions' snapshots age out of the freshness window. This call is
    the producer's own beat reaching the sweep: it lists nothing, folds no
    transition, and leaves the sweep's floor interval to decide whether this
    beat publishes.

    Reports whether a sweep was started. A sweep already in flight is skipped
    rather than queued, exactly as a trigger from the change gate is.
    """
    return _start_obligation_sweep(project, transition_fired=False)


def _run_obligation_sweep(
    project: str, producer: _WatchStreamProducer, transition_fired: bool
) -> None:
    """Run one obligations sweep on the thread its trigger started."""
    _SWEEP_LOCAL.in_sweep = True
    try:
        _publish_obligation_snapshots(project, transition_fired=transition_fired)
    finally:
        _SWEEP_LOCAL.in_sweep = False
        producer.sweep_thread = None
        producer.sweep_lock.release()


# The bound on a sweep a caller joins. A sweep runs off the producer's
# transition path and the producer never waits on it, so a caller that owns the
# in-process registry can wait here; the bound keeps a sweep wedged on an
# unresponsive input from holding the caller open, and a thread still alive
# past it is reported rather than waited on forever.
WATCH_SWEEP_JOIN_SECONDS = 10.0


def join_watch_sweeps(timeout: float = WATCH_SWEEP_JOIN_SECONDS) -> list[str]:
    """Join every registered producer's in-flight sweep, then clear the registry.

    The sweep runs on a daemon thread per transition, off the producer's own
    path, and nothing joins that thread: a sweep can still be running after
    the seat that started it is gone, and a caller running afterwards — the
    next test in a suite, which may have replaced the modules the sweep reads
    — then sees an unhandled exception from a thread it never started. A
    caller that owns the in-process registry waits for those threads here and
    drops the registry, so no later trigger starts another sweep for a
    producer the caller has ended.

    Returns the names of the threads still running when the bound expired.
    """
    stragglers: list[str] = []
    for producer in list(_WATCH_STREAM_PRODUCERS.values()):
        # The registry is cleared below, which is what stops a deferred tick's
        # retry: its thread leaves on its next check. It is joined here for the
        # same reason the sweep is, so a caller that owns the registry returns
        # with no thread of the producer it dropped still appending.
        for thread in (producer.sweep_thread, producer.deferred_retry):
            if thread is not None and thread.is_alive():
                thread.join(timeout)
                if thread.is_alive():
                    stragglers.append(thread.name)
    _WATCH_STREAM_PRODUCERS.clear()
    return stragglers


def _producer_snapshot_identity(project: str) -> dict[str, Any]:
    """The producer's pid, start time and code stamp, read from its registration.

    The lease registration is the only place a producer's identity is kept: it
    is written when the seat is taken, so a reader of a session's snapshot can
    say which process published it and which source that process runs. A
    registration written before the stamp existed, or one left by a producer
    superseded by this one, carries a stamp other than the one this process
    runs, so the stamp is recorded from the running source rather than assumed.
    """
    registration = read_watch_registration(project)
    stamp = running_code_stamp()
    if registration.get("code_stamp") != stamp:
        registration = update_watch_registration(project, code_stamp=stamp)
    return {
        "pid": registration.get("pid"),
        "pid_start_time": registration.get("pid_start_time"),
        "started_at": registration.get("started_at"),
        "code_stamp": registration.get("code_stamp"),
    }


def _publish_obligation_snapshots(project: str, *, transition_fired: bool) -> list[str]:
    """Republish every live session's obligations snapshot for one sweep.

    The sessions are the ones currently delivering from a follower registration
    in the project's watch directory — the same registration the hook resolves
    its own session through. A registration keeps its file after its follower
    goes, so publishing for every registration the project has ever had would
    spend the sweep deriving for sessions nobody is coordinating under; a
    session that never registered a follower gets no snapshot at all.

    The triggers live with the snapshot module; this is the per-project sweep
    the producer already runs, so its clock and its stat reads are the ones the
    floor tick and the file-identity trigger are judged against.
    """
    from reckon.crew import obligation_snapshot
    from reckon.flight import FlightConfigError

    sessions = [
        str(row.get("session") or "")
        for row in list_followers(project)
        # Only a registration something is delivering from is a session with
        # duties to publish: a released registration keeps its file for a later
        # re-arm, and deriving for every registration the project has ever had
        # would spend the sweep on sessions nobody is coordinating under.
        if row.get("live")
    ]
    docs = _docs_dir_for_project(project)
    try:
        written = obligation_snapshot.sweep(
            project,
            sessions=[session for session in sessions if session],
            producer=_producer_snapshot_identity(project),
            stream_offset=line_boundary(watch_stream_path(project)),
            transition_fired=transition_fired,
            state_dirs=[docs / "state" / project, docs / "plans"] if docs else [],
        )
    except FlightConfigError as exc:
        # A tick whose config does not load has no fleet state to derive from,
        # so it defers exactly as the stream transition fold does: the snapshots
        # already at rest age out of freshness until a later tick resolves the
        # config, and the seat stays up meanwhile.
        producer = _WATCH_STREAM_PRODUCERS.get(project)
        if producer is not None and not producer.tick_deferred:
            producer.tick_deferred = True
            _announce_watch_tick_deferral(exc)
        return []
    return [str(path) for path in written]


def _arm_deferred_watch_tick_retry(
    project: str, producer: _WatchStreamProducer
) -> None:
    """Retry a deferred tick on the producer's own beat until it succeeds.

    The deferral itself is a decision to publish nothing: a transition priced
    against a layer nobody could read describes a fleet nobody can see. What it
    cannot be is final, because the tick owes transitions that only a later read
    can publish — and the caller lists the fleet when a document it reads moves,
    which a repaired config layer is not. Waiting for that listing therefore
    leaves the owed transitions unpublished whenever the fleet itself is quiet
    through the repair, so the retry is armed here and stops on its own when a
    tick reads the config cleanly or this producer no longer holds the seat.
    """
    existing = producer.deferred_retry
    if existing is not None and existing.is_alive():
        return
    thread = threading.Thread(
        target=_retry_deferred_watch_ticks,
        args=(project, producer),
        name=f"reckon-watch-deferred-tick-{project}",
        daemon=True,
    )
    producer.deferred_retry = thread
    thread.start()


def _retry_deferred_watch_ticks(project: str, producer: _WatchStreamProducer) -> None:
    """Republish the transitions a deferred tick owed, once a tick succeeds."""
    while producer.tick_deferred:
        time.sleep(WATCH_DEFERRAL_RETRY_SECONDS)
        # A producer replaced at the seat owns the project's stream now, and a
        # retry for the one that lost it would append beside its successor.
        if _WATCH_STREAM_PRODUCERS.get(project) is not producer:
            return
        _publish_watch_stream(project, _list_live_records(project=project))


def _announce_watch_tick_deferral(exc: Exception) -> None:
    """Say once, in the producer's own log, that a tick was deferred.

    The producer's stdout is redirected to its log when it takes the seat, so a
    line printed here lands where a reader looks for the seat's last words. It
    is dimmed only on a terminal; a redirected log carries the bare text, which
    is what a reader greps for.
    """
    line = (
        f"{WATCH_TICK_DEFERRAL_MARKER}: the resolved config does not load "
        f"({exc}); keeping the current image, retrying on the next tick"
    )
    stream = sys.stdout
    if stream.isatty():
        line = f"\x1b[2m{line}\x1b[0m"
    print(line, file=stream, flush=True)


def watch_stream_cursor(
    project: str, *, stall_window: str = DEFAULT_WATCH_STALL_WINDOW
) -> dict[str, Any]:
    """Return a current fleet baseline and the byte offset for future lines."""
    from reckon.crew.recovery import _fleet_counts

    producer = _WATCH_STREAM_PRODUCERS.get(project)
    effective_window = producer.stall_window if producer is not None else stall_window
    records = _list_live_records(project=project)
    snapshots = _watch_stream_snapshots(records, stall_window=effective_window)
    counts = _fleet_counts(snapshots)
    baseline = [
        _stream_transition(
            project,
            snapshot=snapshot,
            previous=None,
            current=str(snapshot["state"]),
            counts=counts,
            pointers=records,
        )
        for snapshot in snapshots.values()
    ]
    path = watch_stream_path(project)
    # A reader that starts at the raw size opens inside a record the producer
    # is still writing, and the fragment it then reads is delivered as a whole
    # record while the completion arrives as a second one. The offset a reader
    # is handed is therefore the byte after the last newline, so it opens at
    # the start of any unterminated line and reads that record whole and once
    # when its newline lands.
    offset = line_boundary(path)
    return {
        "stream_path": str(path),
        "offset": offset,
        "baseline": baseline,
        "producer": watch_producer_identity(project),
    }


def watch_producer_identity(project: str) -> dict[str, Any]:
    """Describe which code an armed seat is running, for the first line a
    follower reads on attach.

    A watcher imports its detection module once at startup and runs for
    hours, so a later fix is inert on a seat armed before it landed and
    nothing distinguishes that seat from a current one. This is the fact
    that answers it: the version the seat started with, plus when it
    started, sourced from the same record :func:`_project_watch_claim`
    writes rather than a separate probe that could disagree with it.
    """
    path = watch_lock_path(project)
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        record = _read_watch_record(handle)
    if not record:
        return {}
    version = record.get("reckon_version")
    started_at = record.get("started_at")
    code_stamp = record.get("code_stamp")
    # A seat that records no stamp predates the field, so it is reported as
    # stale rather than as current: absence is the older producer, which is the
    # case a reader most needs to distinguish.
    current_stamp = follower_code_stamp()
    stale = code_stamp != current_stamp
    detail = f"reckon {version or 'unknown'} started {started_at or 'unknown'}" + (
        ", code stale" if stale else ""
    )
    return {
        "reckon_version": version,
        "started_at": started_at,
        "code_stamp": code_stamp,
        "reload_started_at": record.get("reload_started_at"),
        "log_path": record.get("log_path"),
        # Both sides of the comparison, so a caller that has to say which code
        # the seat is behind does not recompute one of them.
        "current_stamp": current_stamp,
        "stale": stale,
        "line": detail,
    }


def watch_seat_version_current(project: str) -> bool:
    """Report whether an armed seat's recorded version matches the installed one.

    This names the *install* and not the code. ``__version__`` is read from the
    installed distribution's metadata, written once when the package was
    installed, so every seat this install arms records one string and every
    process it runs compares against that same string — whichever revision of
    these files each is executing. A fix that lands in the checkout after a seat
    was armed therefore leaves this answer True, which is the case the stamp was
    introduced to catch and cannot. Measured on one workstation install: the
    stamp stayed put while eighty-five commits reached the package, this module
    among them. Only a reinstall under a live seat moves it.

    Absence stays absence: a seat with no recorded version predates the stamp
    and is treated as stale rather than as current, exactly like a seat whose
    recorded version differs from what is installed now.
    """
    path = watch_lock_path(project)
    if not path.is_file():
        return False
    with path.open("rb") as handle:
        record = _read_watch_record(handle)
    recorded = record.get("reckon_version")
    return recorded is not None and recorded == __version__


def watch_seat_needs_replacement(project: str) -> bool:
    """Report whether a held seat should be replaced rather than reused.

    Two independent conditions make a seat untrustworthy: its supervisor died
    (``observer_alive`` is False), or it is running code other than what is
    installed now. Either is sufficient on its own, so this folds them into one
    answer without collapsing the death-of-supervisor signal into the version
    one — a caller that wants to know why can still read
    :func:`project_watch_visibility` and :func:`watch_seat_version_current`
    separately.

    Only the first half carries information today. The version half is a
    constant for any seat this install armed, for the reason
    :func:`watch_seat_version_current` records, so this currently answers the
    dead-supervisor question alone.
    """
    visibility = project_watch_visibility(project)
    if not visibility["seat_held"]:
        return False
    if visibility["observer_alive"] is False:
        return True
    return not watch_seat_version_current(project)


def replace_stale_watch_seat(project: str) -> dict[str, Any] | None:
    """Clear a seat judged stale, through the one existing teardown path.

    Returns the :func:`~reckon.crew.recovery.unwatch` result when a
    replacement happened, else ``None`` when the seat is current and nothing
    was touched.

    Nothing calls it. The arming path clears a dead-supervisor seat with its own
    ``observer_alive`` check and a direct ``unwatch``, so routing that case
    through here would be a refactor rather than a repair; the case that would
    be a repair — a version-stale seat — cannot arise, because the stamp
    :func:`watch_seat_version_current` compares names the install and not the
    code. A caller wired on today would gate on a condition that never becomes
    true. What has to reach this first is a staleness signal that moves when the
    code does: the seat's ``started_at``, which the record already carries,
    against the moment the module a watcher imports last changed.
    """
    if not watch_seat_needs_replacement(project):
        return None
    from reckon.crew.recovery import unwatch

    return unwatch(project)


def _seat_host_is_local(record: Mapping[str, Any]) -> bool:
    """Report whether a seat record names this host as its producer's host."""
    return _seat_host(record) == socket.gethostname()


def _erase_confirmed_dead_seat(path: Path, stale: Mapping[str, Any]) -> None:
    """Erase a seat record only if it still names the process just confirmed dead.

    Lock-free and best-effort: nothing here takes the seat lock, so a concurrent
    arming or teardown may already have replaced the file between the read that
    confirmed death and this write. Re-reading and comparing against what was
    read guards that race — when the content has moved on, this leaves the
    newer state alone rather than clobbering it. Writes the same empty payload
    an explicit :func:`~reckon.crew.recovery.unwatch` writes, so the two
    erasure paths can never leave the record disagreeing with each other.
    """
    try:
        with path.open("r+b") as handle:
            if _read_watch_record(handle) != dict(stale):
                return
            _write_watch_record(handle, {})
    except OSError:
        return


def producer_live(project: str) -> bool:
    """Report whether a project's stream is being written, without locking it.

    A reader must never need an exclusive lock to observe. Probing the seat with
    one makes an observer able to deny an arming for the microseconds it holds
    it, which is a producer that fails to start because something looked at it.
    The registered pid, paired with its start time so a recycled pid cannot
    impersonate it, answers the same question.

    A record confirmed dead — its pid is gone, or alive under a start time that
    disagrees with what was registered, the recycled-pid case — is erased here
    rather than merely reported, so the next reader finds no record instead of
    the same stale one. A live record is left untouched.

    Only a record that names *this* host is judged that way. A pid is issued by
    one kernel, so a record naming another host carries a number this host cannot
    answer for, and it is judged by the transition stream instead — the one piece
    of evidence that crosses the shared home. An erased record names no pid at
    all, and is judged the same way. Measured 2026-09-25: a producer on compute
    node 98dci4-clu-2058 held its seat and kept writing transitions while a read
    on another host, unable to find the pid locally, erased the record to ``{}``.
    Delivery and admission both follow that record, so the fleet went unwatched
    for about three hours while the stream grew.

    A record naming *no* host is a third case, and the narrowest: it is read
    against the local table, because every seat this install writes now carries a
    host and a hostless one is a legacy or hand-written record rather than proof
    of a foreign producer. But its death is confirmed only when the stream is
    quiet too, so a pid alone never erases it.

    Deliberately *not* the orphan check that :func:`watch_state` applies. A
    producer whose supervisor died is reparented to init and stops satisfying
    the dispatch guard, because nothing is listening to the seat it holds — but
    it is still appending real transitions to the stream, and a follower that
    refuses to read them waits forever on data that is arriving. Measured: an
    orphaned producer with 51 KB of stream and a live run left its session's
    pane empty for four minutes. Admission and readability are different
    questions about the same process.
    """
    lease = watch_host_lease(project)
    holder = lease.holder()
    if holder is not None and holder.host != socket.gethostname():
        return True
    path = watch_lock_path(project)
    if not path.is_file():
        if holder is not None and process_alive(holder.pid) is False:
            lease.release_holder(holder)
        return False
    with path.open("rb") as handle:
        record = _read_watch_record(handle)
    if _seat_names_a_foreign_host(record) or not record:
        if holder is not None and process_alive(holder.pid) is False:
            lease.release_holder(holder)
        # A foreign or erased seat names a pid this host cannot judge — another
        # kernel's, or none at all. Delivery must follow the stream rather than
        # such a record, so a stream that moved within the stall window reads
        # live and the record is left exactly as it was found.
        return _seat_stream_fresh(project, record)
    alive = record_process_alive(record) is True
    if alive:
        return True
    # The pid is gone from this host's table. For a record that names no host,
    # the stream is a second witness before the death is acted on: while it is
    # moving, something is still producing transitions, and the seat is left for
    # the host that issued its pid to clear. A record naming *this* host needs no
    # second witness: this host can see the process it names, and its absence is
    # the whole answer.
    if not _seat_host_is_local(record) and _seat_stream_fresh(project, record):
        return True
    _erase_confirmed_dead_seat(path, record)
    if holder is not None and (record.get("host"), record.get("pid")) == (
        holder.host,
        holder.pid,
    ):
        lease.release_holder(holder)
    return False


def _record_producer_dead(
    record: Mapping[str, Any], *, project: str | None = None
) -> bool:
    """Report whether a seat record names a process confirmed dead *here*.

    A record naming another host is never dead from here: the local process
    table cannot see the process it names, so its absence says nothing about it.
    A record naming no host is judged by pid, but confirmed dead only when its
    stream is quiet too, so a pid alone never erases it. Reconciliation and
    erasure both gate on this, so neither can clear a live producer's seat from
    a host that did not issue its pid.
    """
    if _seat_names_a_foreign_host(record):
        return False
    pid = record.get("pid")
    if not (
        bool(pid) and record_process_alive(record, match_start_time=False) is not True
    ):
        return False
    if _seat_host_is_local(record):
        return True
    return not _stream_says_alive(record, project)


def _reconcile_watch_record(project: str, record: Mapping[str, Any]) -> bool:
    """Repair a stale seat record in place, without ever blocking the seat lock.

    A record whose registered process is gone disagrees with the process table,
    and reporting the disagreement without removing it leaves the next reader to
    find the same lie. This clears the registration only when it is provably
    free: the registered process is dead (a seat lock is auto-released when its
    holder dies) and a non-blocking probe confirms nothing re-armed it in the
    interim. It never takes a blocking exclusive lock, so observing still cannot
    deny an arming. Returns True when the record was rewritten.
    """
    if not _record_producer_dead(record, project=project):
        return False
    path = watch_lock_path(project)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    except OSError:
        # A read-only config home cannot repair the record. Report it
        # unrepaired rather than failing the read that found it; a writable
        # reader repairs it as before.
        return False
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A live producer claimed the seat since this record was read.
            return False
        try:
            _write_watch_record(handle, {})
        except OSError:
            return False
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return True


# A seat is held for the life of its watcher, so a lock that is unavailable for
# only a moment is a passing read-only probe rather than an occupied seat.
_CLAIM_CONTENTION_SECONDS = 0.5

# The seat is an open advisory lock, and an in-place process replacement
# (``os.execve``) closes every non-inheritable descriptor — so the lock would be released
# and a fresh image would re-enter the arming race, where a peer's arming can take
# the seat between the release and the re-acquire and leave the replacement to
# report ``watcher-live`` and exit. The held handle is carried to the
# replacement instead: ``prepare_watch_seat_reexec`` makes its descriptor
# inheritable and names it, and ``_take_watch_seat_fd`` adopts it in the new
# image so the seat is never released.
_WATCH_SEAT_ENV = "RECKON_WATCH_SEAT_FD"
_WATCH_SEAT_HANDLES: dict[str, Any] = {}
_WATCH_HOST_LEASES: dict[str, Any] = {}


def drop_watch_seat(project: str, handle: Any) -> None:
    """Give up the seat this process holds for ``project``.

    The one teardown, shared by the claim's own exit and by a producer that
    gives the seat up while it is still running, so neither path can leave
    state the other would have dropped. What is not shared stays with the
    caller: a producer handing the seat over erases the record first, while a
    normal exit leaves it for the reader that dates it, and the descriptor is
    closed by the claim that opened it.
    """
    _WATCH_SEAT_HANDLES.pop(project, None)
    _WATCH_HOST_LEASES.pop(project, None)
    _WATCH_STREAM_PRODUCERS.pop(project, None)
    if handle is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# The status a producer leaves with when it lost its seat rather than giving it
# up. Exit 0 is the arming supervisor's signal that a stop was deliberate, and
# a crash status is one it counts against the restart limit, so a seat lost to
# a failed renewal or to a lapsed registration needs a third value of its own:
# the supervisor restarts it, without reading it as either.
WATCH_SEAT_LOST_EXIT = 75


def watch_lease_remaining_from_record(
    record: Mapping[str, Any],
    *,
    now: float | None = None,
    lease_seconds: float | None = None,
) -> float | None:
    """Seconds left from a captured producer registration and an epoch clock.

    Missing or non-finite renewal timestamps establish no expiry. Supplying
    ``now`` judges an already captured snapshot without another clock or file
    read. ``lease_seconds`` preserves an interval captured when taking a seat.
    """
    value = record.get("lease_renewed_at")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        renewed = float(value)
    except OverflowError:
        return None
    if not math.isfinite(renewed):
        return None
    interval = producer_lease_seconds() if lease_seconds is None else lease_seconds
    instant = _utc_epoch_seconds() if now is None else now
    return interval - (instant - renewed)


def watch_lease_remaining(
    project: str, *, lease_seconds: float | None = None
) -> float | None:
    """Read seconds left on a producer lease, or None without a known renewal.

    The producer's tick, wait and renewal share the snapshot calculation with
    readers of captured registrations. Only a recorded instant that has fallen
    a full interval behind establishes expiry.
    """
    return watch_lease_remaining_from_record(
        read_watch_registration(project), lease_seconds=lease_seconds
    )


def watch_lease_lapsed(project: str) -> bool:
    """Whether nobody renewed the producer's own lease for a full interval."""
    remaining = watch_lease_remaining(project)
    return remaining is not None and remaining <= 0


def watch_work_is_live(project: str) -> bool:
    """Whether the project still has a live run to serve.

    Only a live follower renews the registration, so a lapse means one of two
    opposite things: the work is still there and its renewal stopped, or the
    work ended and nothing was left to renew. This reads the pointers rather
    than the watch stream, because a burst of transitions is not work.
    """
    return bool(_list_live_records(project=project))


def exit_lost_watch_seat(project: str) -> NoReturn:
    """Leave the process reporting a seat this producer lost, not gave up.

    The line lands in the project's watch log, which the producer's stdout is
    adopted into once it takes the seat, so a reader finds the reason beside the
    seat rather than a process that simply vanished.
    """
    print(f"reckon crew watch stopped: seat lost for {project}", flush=True)
    raise SystemExit(WATCH_SEAT_LOST_EXIT)


def end_lapsed_watch_seat(project: str) -> bool:
    """End the seat if its lease has lapsed, as a lost seat or as a drain.

    Returns False while the lease stands. When it has lapsed with a live run
    behind it, the work is still there and its renewal stopped, so this leaves
    the process with :data:`WATCH_SEAT_LOST_EXIT` and the supervisor knows it
    may start the producer again. With no live run nothing was renewing the
    lease, so True lets the caller end the seat deliberately: exit 0 is the
    supervisor's signal not to start it again, which is what keeps a quiet
    project from being restarted once per interval.
    """
    if not watch_lease_lapsed(project):
        return False
    if watch_work_is_live(project):
        exit_lost_watch_seat(project)
    return True


def renew_watch_host_lease(project: str) -> bool:
    """Keep the producer's claim fresh; leave when the seat is no longer ours.

    The seat owner's verdict on this producer is re-taken here. A producer can
    be reloaded onto a host that is not the fleet record's node after it took
    the seat, so the start-up answer alone leaves that one renewing a seat whose
    runs it cannot probe; the release gives the seat up and ends the process.

    A producer that still holds its lease but can no longer renew it, or whose
    own registration nobody renewed for a full interval while runs are live,
    has lost the seat rather than chosen to leave it, so it exits with
    :data:`WATCH_SEAT_LOST_EXIT` and the supervisor knows it may start the
    producer again. The same lapse behind no live run is the ordinary drain:
    nothing was renewing the lease because nothing was running, so the seat ends
    deliberately and exit 0 keeps the supervisor from restarting it each
    interval.
    """
    release_seat_when_misplaced(project)
    lease = _WATCH_HOST_LEASES.get(project)
    if lease is None:
        return False
    if not lease.renew() or watch_lease_lapsed(project):
        if not watch_work_is_live(project):
            return False
        exit_lost_watch_seat(project)
    return True


def prepare_watch_seat_reexec(project: str) -> int | None:
    """Make a held seat survive replacement of the process image, or None.

    The descriptor is named in the environment the replacement is given, never
    in this image's ``os.environ``, so a child the producer starts inherits no
    handle to the seat.
    """
    handle = _WATCH_SEAT_HANDLES.get(project)
    if handle is None:
        return None
    record = _read_watch_record(handle)
    record["reload_started_at"] = _utc_now()
    _write_watch_record(handle, record)
    fd = handle.fileno()
    os.set_inheritable(fd, True)
    return fd


def cancel_watch_seat_reexec(project: str) -> None:
    """Undo descriptor inheritance when process replacement was refused."""
    handle = _WATCH_SEAT_HANDLES.get(project)
    if handle is not None:
        os.set_inheritable(handle.fileno(), False)
        record = _read_watch_record(handle)
        record.pop("reload_started_at", None)
        _write_watch_record(handle, record)


def _take_watch_seat_fd() -> Any:
    """Consume the seat descriptor handed across an in-place reload, or None."""
    raw = os.environ.pop(_WATCH_SEAT_ENV, "")
    if not raw:
        return None
    try:
        fd = int(raw)
    except (TypeError, ValueError):
        return None
    try:
        handle = os.fdopen(fd, "a+b")
        os.set_inheritable(handle.fileno(), False)
    except OSError:
        return None
    return handle


@contextmanager
def _project_watch_claim(project: str, stall_window: str):
    """Claim the local seat path, then the lease shared between hosts."""
    from reckon.crew.watch_unit import record_producer_exit, record_producer_start

    path = watch_lock_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    if project in _WATCH_HOST_LEASES:
        with path.open("a+b") as occupied:
            yield False, _read_watch_record(occupied)
        return
    inherited = _take_watch_seat_fd()
    handle = inherited if inherited is not None else path.open("a+b")
    lease = None
    try:
        if inherited is None:
            deadline = time.monotonic() + _CLAIM_CONTENTION_SECONDS
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        yield False, _read_watch_record(handle)
                        return
                    time.sleep(0.01)

        lease = watch_host_lease(project)
        holder = lease.holder()
        if (
            inherited is None
            and holder is not None
            and holder.host == socket.gethostname()
        ):
            # This path's lock is ours. A local predecessor can still hold an
            # unlinked inode, but it no longer owns the seat a new arm opens.
            lease.release_holder(holder)
        if not lease.claim():
            yield False, _read_watch_record(handle)
            return
        previous = _read_watch_record(handle)

        # Adopt the log the arming named before the record is written, so a
        # reader who finds this seat dead finds the producer's own last words
        # beside it rather than a path that was named and never written.
        _adopt_watch_log()
        # The start time in the record belongs to the process that wrote it, so
        # it travels only across this producer's own image replacement. A
        # replacement keeps the pid and the process start time, so those two
        # plus the host name name one process; anything else sitting in the file
        # is a predecessor whose seat was never erased, and a fresh arming over
        # it would otherwise report the predecessor's start -- reading as a
        # producer that has run for hours when it was armed seconds ago.
        parent_pid = os.getppid()
        pid_start_time = _process_start_time(os.getpid())
        carried = (
            previous.get("pid"),
            previous.get("pid_start_time"),
            previous.get("host"),
        ) == (os.getpid(), pid_start_time, socket.gethostname())
        record = {
            "project": project,
            "pid": os.getpid(),
            "pid_start_time": pid_start_time,
            "parent_pid": parent_pid,
            "parent_start_time": _process_start_time(parent_pid),
            # The host that issued this pid. The seat lives on the shared home
            # every fleet node mounts, so without this a reader on another host
            # probes its own process table for a pid that belongs to someone
            # else and confirms a running producer dead.
            "host": socket.gethostname(),
            "stall_window": stall_window,
            "started_at": previous.get("started_at") if carried else _utc_now(),
            "stream_path": str(watch_stream_path(project)),
            # Where this producer's stdout and stderr go, so a dead seat can be
            # dated and explained from the file rather than only observed empty.
            "log_path": str(watch_log_path(project)),
            "reckon_version": __version__,
            # The code this producer is actually executing. The version names
            # the install and holds still while commits land in the checkout, so
            # a reader cannot tell a producer running stale code from a current
            # one without this: the running image's commit travels across its
            # re-exec even when source HEAD moves before registration.
            "code_stamp": running_code_stamp(),
        }
        # Which unit owns this seat, so a reader can tell a watcher a service
        # will replace from one nothing will. The unit exports its own name, and
        # a watcher started by any other route leaves the key absent rather than
        # claiming a service that does not exist.
        unit = previous.get("unit") or os.environ.get(WATCH_UNIT_ENV)
        if unit:
            record["unit"] = str(unit)
        _write_watch_record(handle, record)
        if inherited is not None:
            print(
                "reckon crew watch completed its reload; publishing continues",
                flush=True,
            )
        # The lease registration names this producer for as long as it lives and
        # starts its lease clock at the instant it took the seat: a producer
        # nobody renews therefore expires one lease interval from now, while a
        # follower's renewal pushes that instant forward.
        update_watch_registration(
            project,
            code_stamp=record["code_stamp"],
            pid=os.getpid(),
            pid_start_time=pid_start_time,
            host=socket.gethostname(),
            started_at=record.get("started_at"),
            lease_renewed_at=_utc_epoch_seconds(),
        )
        producer = _WatchStreamProducer(
            path=watch_stream_path(project),
            known={},
            stall_window=stall_window,
        )
        _WATCH_STREAM_PRODUCERS[project] = producer
        _WATCH_SEAT_HANDLES[project] = handle
        _WATCH_HOST_LEASES[project] = lease
        error = None
        try:
            record_producer_start(project, record)
            record["last_stage"] = "initial-publication"
            _publish_watch_stream(project, _list_live_records(project=project))
            record["last_stage"] = "registered"
            _write_watch_record(handle, record)
            yield True, record
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                record_producer_exit(project, record, error)
            finally:
                drop_watch_seat(project, handle)
    finally:
        handle.close()
        if lease is not None:
            lease.release()


def watch_observer_alive(registration: Mapping[str, Any]) -> bool | None:
    """Check the registered supervisor without walking runs or follower pipes.

    A registration naming another host answers nothing about a process this host
    cannot see: the parent pid was issued by a kernel elsewhere, so its absence
    from the local table is not evidence of death. Returning None — unknown, not
    dead — keeps an arming on one host from stopping a live producer on another.
    """
    if _seat_names_a_foreign_host(registration):
        return None
    if "parent_pid" not in registration:
        return None
    try:
        parent_pid = int(registration.get("parent_pid") or 0)
    except (TypeError, ValueError):
        return False
    return bool(
        parent_pid > 1
        and process_alive(parent_pid) is True
        and _process_start_time(parent_pid) == registration.get("parent_start_time")
    )


def _probe_seat_read_only(project: str) -> tuple[bool | None, dict[str, Any]]:
    """Read a project's seat lock state without creating or writing its file.

    A reader must answer under a read-only config home, where opening the seat
    for update fails and creating it is impossible, so an absent seat reads as
    an empty seat rather than being created on demand. A present seat is opened
    read-only and its advisory lock probed from that
    descriptor, which ``flock`` permits whatever mode the file was opened in.

    A seat this reader cannot open answers ``None`` rather than ``False``. The
    two are different facts: a free lock is a seat nobody holds, while a seat
    the fence will not let this reader look at is a holder whose state is
    unknown here, and reporting it as unheld would have the reader offer to arm
    a second producer over one it simply could not see.
    """
    path = watch_lock_path(project)
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return False, {}
    except OSError:
        return None, {}
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True, _read_watch_record(handle)
        else:
            registration = _read_watch_record(handle)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False, registration


def project_watch_visibility(
    project: str, *, session: str | None = None
) -> dict[str, Any]:
    """Describe whether a project's pointers have a live watcher and reader."""
    arming_line = _watch_arming_line(project)
    attach_line = _watch_attach_line(project, session=session)
    seat_held, registration = _probe_seat_read_only(project)
    seat_readable = seat_held is not None

    holders = _fresh_watch_holder(project, registration)
    holder = holders.live
    if holder is not None:
        seat_held = True
        if (registration.get("host"), registration.get("pid")) != (
            holder.host,
            holder.pid,
        ):
            registration = {"project": project}
        registration.update(host=holder.host, pid=holder.pid, job=holder.job)

    # Reconcile-on-read: a registration whose process is gone is a disagreement
    # between the registry and the machine, and reading it without repairing it
    # leaves the next reader to find the same lie. Repair in place — never on a
    # blocking lock, so observing still cannot deny an arming — and report the
    # repaired state (an empty registration) rather than the stale one.
    if (
        registration
        and (holder is None or holder.host == socket.gethostname())
        and _record_producer_dead(registration, project=project)
        and _reconcile_watch_record(project, registration)
    ):
        registration = {}

    pid = registration.get("pid")
    # The seat-aware judgement, not a bare pid probe: a record naming another
    # host is answered by its stream, which is the only liveness this host can
    # observe for a producer it cannot see.
    registering_process_alive = (
        _record_producer_running(registration, project=project)
        if registration
        else None
    )

    observer_alive = watch_observer_alive(registration)

    pointer_count = len(list_live(project=project))
    # Liveness follows the process, not the seat: a running producer is live
    # whether or not the seat lock reads as held, and a dead one is absent
    # whether or not a stale record claims otherwise.
    watcher_live = bool(
        registering_process_alive is True and observer_alive is not False
    )
    followers = list_followers(project)
    delivering = [row for row in followers if row["live"]]
    delivery = follower_state(project, session) if session is not None else None
    watcher_required = pointer_count > 0
    unwatched = watcher_required and not watcher_live
    if unwatched:
        status = "unwatched"
    elif watcher_live:
        status = "watched"
    else:
        status = "idle"
    return {
        "project": project,
        "status": status,
        "seat_held": seat_held,
        # A seat the reader could not open is neither held nor free, and the
        # holder it names is unknown here. Stated beside ``seat_held`` so a
        # caller can tell an unheld seat from one it was not allowed to look at.
        "seat_readable": seat_readable,
        # A lease naming a holder this host's process table says is gone. It is
        # reported and left in place: the lease is the claim a producer makes,
        # and a read that unlinked it would be deciding ownership from a probe.
        "stale_lease": (
            None
            if holders.stale is None
            else {
                "host": holders.stale.host,
                "pid": holders.stale.pid,
                "job": holders.stale.job,
            }
        ),
        "pid": pid,
        "armed_at": registration.get("started_at"),
        # The code the armed seat is running, and whether it differs from this
        # reader's. A reader of the live view needs the second fact and not the
        # first: the producer runs the image it was armed with, so a fix landed
        # since then is inert on that seat, and nothing else in this block
        # distinguishes it from a current one. A record with no stamp predates
        # the field, so it reads stale -- absence is the older producer. No
        # record at all is no producer, which is not stale but absent.
        "code_stamp": registration.get("code_stamp"),
        "code_stale": bool(registration)
        and registration.get("code_stamp") != follower_code_stamp(),
        "process_alive": registering_process_alive,
        "observer_alive": observer_alive,
        "watcher_live": watcher_live,
        "watcher_required": watcher_required,
        "unwatched": unwatched,
        "pointer_count": pointer_count,
        # A seat with no reader is the state that reads as healthy and is not:
        # the producer runs, the guard passes, and every transition it writes
        # is read by nobody.
        # The pids are here because "whose follower is this" was otherwise only
        # answerable with `ps`: a peer reported one as an orphan to be reaped
        # after confirming it was not theirs, and it belonged to a live session
        # reading it. A follower's owner is whatever consumes its stdout, and
        # `consumer_pid` names that process.
        # A registration file is never unlinked when its lock is released, so
        # the directory holds one entry per session name that has ever followed
        # the project. Only the registrations that deliver are rows: a released
        # registration is not a reader, and listing it handed a reader a row to
        # add and a `not_live_because` sentence to decode before it could ask
        # whether the project is covered. The released remainder is stated as a
        # count instead, which is the fact without the rows.
        "followers": [
            {
                "session": row["session"],
                "delivery": row["delivery"],
                "pid": row["follower"].get("pid"),
                "consumer_pid": row["follower"].get("parent_pid"),
                "since": row["follower"].get("started_at"),
            }
            for row in delivering
        ],
        # Both counts are stated rather than left to be derived from the array's
        # length: the array holds nothing but delivering rows, so its length is
        # already followers_live, and the released figure has no row to live in.
        # A released count of zero is a measurement, so the key is always present.
        "followers_live": len(delivering),
        "followers_released": len(followers) - len(delivering),
        "delivering_sessions": sorted(row["session"] for row in delivering),
        "session": session,
        "session_attached": None if delivery is None else bool(delivery["live"]),
        "arming_line": arming_line,
        "attach_line": attach_line,
        "stream_path": str(watch_stream_path(project)),
    }


def _stream_quiet_seconds(record: Mapping[str, Any], *, now_seconds: float) -> int:
    """Measure quiet time from a stream, with pointer activity as the fallback."""
    stream = Path(str(record.get("log_path") or ""))
    if stream.is_file():
        latest = stream.stat().st_mtime
    else:
        run_id = str(record.get("run_id") or "")
        pointer = pointer_path(run_id) if run_id else Path()
        if run_id and pointer.is_file():
            latest = pointer.stat().st_mtime
        else:
            created = parse_utc(str(record.get("created_at") or ""))
            latest = now_seconds if created is None else created.timestamp()
    return max(0, int(now_seconds - latest))


def _watch_event(project: str, *, stall_seconds: int) -> dict[str, Any] | None:
    from reckon.crew.recovery import _utc_seconds, classify_pointer

    """Return the first terminal or stalled pointer, or the empty-fleet event."""
    pointers = list_live(project=project)
    if not pointers:
        return {
            "project": project,
            "event": "empty",
            "run_id": None,
            "classification": "no_live_pointers",
            "next_action": f"none — project {project!r} has no live pointers",
        }

    moment = _utc_seconds()
    classified = [
        (pointer, classify_pointer(pointer, now_seconds=moment)) for pointer in pointers
    ]
    for pointer, row in classified:
        manifest_status = row.get("manifest_status")
        # A resumed attempt owns evidence newer than the baseline captured at
        # resumption. Completion is never an early placeholder, so the
        # one-event watcher may finish as soon as that attempt writes it even
        # during the short interval before its process exits. Failed and
        # blocked reports remain deferred while the process lives because
        # workers can pre-arm those pessimistic statuses before doing work.
        if (
            manifest_status == "complete"
            or manifest_status in {"blocked", "failed"}
            or (
                pointer.get("attempt_kind") == "resume"
                and row.get("manifest_fresh") is True
                and row.get("manifest_reported_status") == "complete"
            )
        ):
            return {
                "project": project,
                "event": "terminal",
                **row,
                "manifest_status": manifest_status or "complete",
            }

    for pointer, row in classified:
        quiet = _stream_quiet_seconds(pointer, now_seconds=moment)
        if quiet > stall_seconds:
            return {
                "project": project,
                "event": "stalled",
                **row,
                "stalled_for_seconds": quiet,
            }
    return None


# The project watcher sweeps a session once it has had no live follower for this
# long. A present coordinator re-arms fast -- median 12 seconds, 90 percent
# within 9.7 minutes (measured 2026-09-22 over seven days and four projects) --
# so a window just above the ninetieth percentile leaves a present
# coordinator's re-arm alone and still sweeps the sessions nobody is watching.
WATCHER_SWEEP_GRACE_SECONDS = 600.0

# The watcher declares itself as the writer of every sweep it makes on a
# session's behalf, so the per-writer sweep status can tell its pass apart from
# a hand-run one. It holds no follower registration, so "other" is its kind; its
# key is what a reader asks for by name.
WATCHER_SWEEP_WRITER: Mapping[str, str] = {"kind": "other", "key": "watcher"}


def _unattended_seconds(
    project: str,
    session: str,
    *,
    now_seconds: float,
    pointers: Iterable[Mapping[str, Any]] = (),
    follower_counts: bool = True,
) -> float | None:
    """Seconds since this session was last attended, or None if nothing dates it.

    The shared attendance judgement keeps a live harness attended and ignores
    proxy leases for a harness observed ended. For an unknown harness, a
    follower is seen by the lease it renews on its wait pass, or by the
    registration file it left behind -- a release keeps that file, so its stamp
    dates the release rather than anything the session has done since. The
    session itself is seen through its own live pointers, read on the same clock
    the stall reading uses: the run's stream, then its pointer, then its
    creation. The session is unattended only while its newest evidence is old,
    so the answer is the smallest age across both, and a fresh dispatch on a
    session whose follower registered long ago or was released is not swept
    within seconds. ``None`` means nothing dates the session at all.

    ``follower_counts`` False drops the follower's lease and registration from
    the readings, leaving only the session's own work. A session whose own
    harness has ended needs that: a follower another session armed in its name
    renews the lease forever, and reading the renewal as attendance is exactly
    what keeps the ended session's work away from the sweep that would surface
    it.
    """
    from .lost_sessions import _oldest_record_instant, session_attended

    attended = session_attended(
        project, session, harness_ended=True if not follower_counts else None
    )
    if attended is True:
        return 0.0
    if attended is False:
        # Worker output and a sweeper's pointer writes cannot hear the owner.
        oldest = _oldest_record_instant(pointers)
        return None if oldest is None else max(0.0, now_seconds - oldest)
    ages: list[float] = []
    if follower_counts:
        lock_path = follower_lock_path(project, session)
        lease = _follower_lease_renewed_at(lock_path)
        if lease is not None:
            ages.append(now_seconds - lease)
        with suppress(OSError):
            ages.append(now_seconds - lock_path.stat().st_mtime)
    ages.extend(
        float(_stream_quiet_seconds(pointer, now_seconds=now_seconds))
        for pointer in pointers
    )
    if not ages:
        return None
    return min(ages)


def sweep_unfollowed_sessions(
    project: str,
    *,
    launcher: Callable[..., int] | None = None,
    pointers: Iterable[Mapping[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    writer: Any = WATCHER_SWEEP_WRITER,
) -> dict[str, Any]:
    """Sweep each session with live runs that nobody is following.

    A follower's sweep is confined to the session it serves, so a session that
    armed no follower has no sweeper: its lapsed hold is never resumed and its
    finished run is never reviewed by the reflex. The project watcher fills that
    gap on its tick. It sweeps a session only when every one of its live runs
    was launched on this host -- a resume restarts a process on the host it runs
    on, so another host's pointers are left for that host -- and only once the
    session has been unattended for ``WATCHER_SWEEP_GRACE_SECONDS``, where
    unattended is read from the later of the last time a follower was seen and
    the session's own newest pointer activity. A dispatch whose follower has not
    registered yet, or one made after a follower was released, is therefore not
    swept the moment it appears.

    The watcher holds no follower registration, so it passes the session to
    ``sweep`` explicitly; without that the review reflex reads no filter and
    reviews every session's runs. It records itself as the writer so the sweep
    status names the watcher rather than an anonymous other caller. A session
    the station swept inside this producer's own grace is skipped, naming the
    station: the station runs the same sweep for the same session on its beat
    and has already classified its runs.
    """
    from .harness_sessions import ended as _harness_ended_sessions
    from .recovery_liveness import _record_is_known_foreign
    from .resumption import station_swept_at, sweep

    moment = datetime.now(tz=UTC) if now is None else now
    now_seconds = moment.timestamp()

    grouped: dict[str, list[dict[str, Any]]] = {}
    live = list_live(project=project) if pointers is None else pointers
    live = list(live)
    for pointer in _tick_pointers(live):
        session = str(pointer.get("session") or "")
        if not session:
            continue
        grouped.setdefault(session, []).append(pointer)

    swept: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    ended = _harness_ended_sessions(set(grouped))
    for session in sorted(grouped):
        session_pointers = grouped[session]
        if any(_record_is_known_foreign(pointer) for pointer in session_pointers):
            skipped.append({"session": session, "reason": "pointer-names-another-host"})
            continue
        # A live registration excludes the session whatever its ages say. The
        # predicate is the one ``follower_registration`` judges a registration
        # by -- a held lock, a process this host can account for, and a delivery
        # mode a reader consumes -- and none of those is a timestamp, so a
        # follower that is attached right now is not swept for holding a lease
        # it has not needed to renew.
        # A follower excludes a session only while the session itself is still
        # there. Once its own harness has ended, a follower another session
        # armed in its name renews the registration forever, so the live
        # reading describes the proxy rather than the session it names.
        harness_ended = session in ended
        if not harness_ended and _follower_liveness(
            follower_lock_path(project, session)
        ).get("live"):
            skipped.append({"session": session, "reason": "follower-live"})
            continue
        # The station sweeps the same sessions on its own beat, and each of
        # those passes classifies every run in the session, spawning git and
        # reading review records on shared storage. A station pass inside this
        # producer's own sweep grace has already answered the question this
        # pass would ask, so the session is left to it.
        station_swept = station_swept_at(project, session)
        if station_swept is not None:
            station_age = now_seconds - station_swept.timestamp()
            if station_age < WATCHER_SWEEP_GRACE_SECONDS:
                skipped.append(
                    {
                        "session": session,
                        "reason": "station-swept",
                        "station_swept_seconds": max(0, int(station_age)),
                    }
                )
                continue
        unattended = _unattended_seconds(
            project,
            session,
            now_seconds=now_seconds,
            pointers=session_pointers,
            follower_counts=not harness_ended,
        )
        if unattended is not None and unattended < WATCHER_SWEEP_GRACE_SECONDS:
            skipped.append(
                {
                    "session": session,
                    "reason": "attended-within-grace",
                    "unattended_seconds": unattended,
                }
            )
            continue
        report = sweep(
            project,
            session=session,
            pointers=live,
            config=config,
            dry_run=dry_run,
            launcher=launcher,
            now=now,
            writer=writer,
        )
        swept.append({"session": session, **report})

    return {
        "project": project,
        "swept": swept,
        "skipped": skipped,
        "swept_at": _utc_now(),
    }


def watch(
    project: str,
    *,
    stall_window: str = DEFAULT_WATCH_STALL_WINDOW,
    exit_on_empty: bool = False,
    poll_interval: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Block for a fleet event, optionally treating an empty fleet as a drain."""
    # The single-event arm takes the same seat as the streaming watcher, so it
    # owes the same refusal: a seat held by a watcher that cannot resolve a
    # backend it may be asked to lift reads as armed while it can lift nothing.
    from reckon import flight
    from reckon.crew.dispatch import assert_routable_backends_resolvable

    assert_routable_backends_resolvable(project, flight.resolve(project=project).config)
    stall_seconds = parse_duration(stall_window)
    with _project_watch_claim(project, stall_window) as (acquired, watcher):
        if not acquired:
            return {
                "project": project,
                "event": "watcher-live",
                "run_id": None,
                "classification": "watcher_live",
                "next_action": "wait for the live project watcher to report",
                "watcher_live": True,
                "watcher": watcher,
                "stream_path": str(watch_stream_path(project)),
            }
        while True:
            if not renew_watch_host_lease(project):
                return {
                    "project": project,
                    "event": "seat-lost",
                    "watcher_live": False,
                }
            # A session whose coordinator armed no follower has no sweeper, so
            # the watcher sweeps it here: its lapsed hold is resumed and its
            # finished run is reviewed without waiting for a coordinator. It is
            # best-effort and never ends the seat -- a sweep that cannot run
            # leaves the pane a reader is watching intact and the next tick
            # tries again.
            with suppress(CrewError):
                sweep_unfollowed_sessions(project)
            event = _watch_event(project, stall_seconds=stall_seconds)
            if event is not None and (event["event"] != "empty" or exit_on_empty):
                return event
            remaining = poll_interval
            while remaining > 0:
                step = min(remaining, LEASE_RENEW_SECONDS)
                sleeper(step)
                if not renew_watch_host_lease(project):
                    return {
                        "project": project,
                        "event": "seat-lost",
                        "watcher_live": False,
                    }
                remaining -= step
            if poll_interval <= 0:
                sleeper(poll_interval)


def _pointer_claims_worktree(record: Mapping[str, Any]) -> bool:
    """Return whether a pointer must keep its worktree untouched."""
    phase = str(record.get("phase") or "")
    if phase in _TERMINAL_RUN_PHASES:
        return False
    if phase:
        return True
    return record_process_alive(record) is not False


def _live_worktree_claims() -> dict[Path, list[str]]:
    """The worktrees held by pointers whose phase still claims one.

    This is the narrower reading of the set ``_live_pointer_worktrees`` returns.
    A pointer whose phase has moved to a terminal one is left out here, so a run
    parked between turns — phase terminal-looking, worker gone, pointer still
    naming its tree — is absent from this map and present in the wide claim.
    The narrow answer is the right one only for the question this function
    exists to answer: which run is *in* which phase while it holds a tree. Any
    caller deciding whether a tree is free to remove or charge must read the
    wide claim, so no removal or promotion path may use this one.
    """
    claims: dict[Path, list[str]] = {}
    for record in list_live():
        worktree = record.get("worktree")
        if not worktree or not _pointer_claims_worktree(record):
            continue
        path = Path(str(worktree)).resolve()
        claims.setdefault(path, []).append(str(record.get("run_id") or "unknown"))
    return claims


from .follower_registration import (  # noqa: E402
    DELIVERING_MODES as DELIVERING_MODES,
    FOLLOWER_FRESHNESS_SECONDS as FOLLOWER_FRESHNESS_SECONDS,
    FOLLOWER_REGISTRY_STALE_SECONDS as FOLLOWER_REGISTRY_STALE_SECONDS,
    _DELIVERY_TRACE_CACHE as _DELIVERY_TRACE_CACHE,
    _DELIVERY_TRACE_TTL_SECONDS as _DELIVERY_TRACE_TTL_SECONDS,
    _FOLLOWER_OWNER_ENV as _FOLLOWER_OWNER_ENV,
    _FOLLOWER_REGISTRATION_ENV as _FOLLOWER_REGISTRATION_ENV,
    _FollowerOwnerCache as _FollowerOwnerCache,
    _FollowerRegistration as _FollowerRegistration,
    _REGISTRATION_SETTLE_SECONDS as _REGISTRATION_SETTLE_SECONDS,
    _RESOLVED_FOLLOWER_OWNER as _RESOLVED_FOLLOWER_OWNER,
    _descriptor_kind as _descriptor_kind,
    _follower_liveness as _follower_liveness,
    _follower_lease_renewed_at as _follower_lease_renewed_at,
    _follower_source_digests as _follower_source_digests,
    _format_follower_owner as _format_follower_owner,
    _parse_follower_owner as _parse_follower_owner,
    _pipe_reader_pids as _pipe_reader_pids,
    _source_content_digest as _source_content_digest,
    _trace_delivery as _trace_delivery,
    delivery_mode as delivery_mode,
    delivery_mode_of as delivery_mode_of,
    follower_claim as follower_claim,
    follower_code_stamp as follower_code_stamp,
    running_code_stamp as running_code_stamp,
    follower_dir as follower_dir,
    follower_lock_path as follower_lock_path,
    follower_owner as follower_owner,
    follower_registration as follower_registration,
    follower_state as follower_state,
    list_followers as list_followers,
    sweep_released_followers as sweep_released_followers,
)


from .process_liveness import (  # noqa: E402
    _JOB_LIVE_STATES as _JOB_LIVE_STATES,
    _JOB_STATE_PLACEHOLDER as _JOB_STATE_PLACEHOLDER,
    _SCHEDULER_KILL_CLASSES as _SCHEDULER_KILL_CLASSES,
    _SCHEDULER_QUERY_TIMEOUT_SECONDS as _SCHEDULER_QUERY_TIMEOUT_SECONDS,
    _ask_scheduler as _ask_scheduler,
    _process_start_time as _process_start_time,
    _process_stat_fields as _process_stat_fields,
    _process_state as _process_state,
    _run_scheduler_query as _run_scheduler_query,
    _scheduler_query_argv as _scheduler_query_argv,
    _scheduler_state_argv as _scheduler_state_argv,
    placement_job_alive as placement_job_alive,
    process_alive as process_alive,
    record_process_alive as record_process_alive,
    scheduler_job_reason as scheduler_job_reason,
    scheduler_job_state as scheduler_job_state,
    scheduler_kill_class as scheduler_kill_class,
)


from .run_paths import (  # noqa: E402
    _read_watch_record as _read_watch_record,
    _utc_now as _utc_now,
    _write_watch_record as _write_watch_record,
    crew_home as crew_home,
    watch_lock_path as watch_lock_path,
    watch_stream_path as watch_stream_path,
)


from .watch_unit import (  # noqa: E402
    LINGER_IF_REQUIRED as LINGER_IF_REQUIRED,
    WATCH_ATTENTION_STATES as WATCH_ATTENTION_STATES,
    WATCH_LOG_ENV as WATCH_LOG_ENV,
    WATCH_LOG_MAX_BYTES as WATCH_LOG_MAX_BYTES,
    WATCH_PROGRESS_STATES as WATCH_PROGRESS_STATES,
    WATCH_UNIT_ENV as WATCH_UNIT_ENV,
    WATCH_UNIT_TEMPLATE as WATCH_UNIT_TEMPLATE,
    _LINGER_FALLBACK_CAUSE as _LINGER_FALLBACK_CAUSE,
    _SERVICE_UNREACHABLE_CAUSE as _SERVICE_UNREACHABLE_CAUSE,
    _WatchLogStream as _WatchLogStream,
    _adopt_watch_log as _adopt_watch_log,
    _arm_watcher_as_process as _arm_watcher_as_process,
    _fresh_watch_holder as _fresh_watch_holder,
    _reckon_console_script as _reckon_console_script,
    _record_producer_running as _record_producer_running,
    _register_watch_unit as _register_watch_unit,
    release_seat_when_misplaced as release_seat_when_misplaced,
    _seat_host as _seat_host,
    _seat_names_a_foreign_host as _seat_names_a_foreign_host,
    _seat_project as _seat_project,
    _seat_stream_fresh as _seat_stream_fresh,
    _service_manager_unreachable as _service_manager_unreachable,
    _stream_says_alive as _stream_says_alive,
    _watch_arming_line as _watch_arming_line,
    _watch_attach_line as _watch_attach_line,
    _watcher_armed_as_process as _watcher_armed_as_process,
    _watcher_search_path as _watcher_search_path,
    _watcher_service_environment as _watcher_service_environment,
    ensure_placement_reservation as ensure_placement_reservation,
    ensure_watcher_service as ensure_watcher_service,
    placement_ensure_line as placement_ensure_line,
    render_watch_unit as render_watch_unit,
    watch_cycle_line as watch_cycle_line,
    watch_host_lease as watch_host_lease,
    watch_log_path as watch_log_path,
    watch_state as watch_state,
    watch_unit_name as watch_unit_name,
    watcher_ensure_line as watcher_ensure_line,
)
