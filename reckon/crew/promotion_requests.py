"""Durable promotion requests drained by the fleet's admission service.

The request file is authoritative until a terminal receipt is written in the
run directory. It is removed only after that receipt, so a service restart
finds either the request or its completed outcome. Promotion itself retains its
existing guards, lease and idempotent ledger/release path.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import Context, ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from reckon import checkout_trust, file_memo
from reckon._timestamps import parse_utc
from reckon.crew import runs, stage_receipts
from reckon.crew.host_lease import HostLease, local_host
from reckon.crew.node import CrewError
from reckon.crew.queue_order import _override, fair_queue_order_details

_LOGGER = logging.getLogger(__name__)

# Capture the imported image once: HEAD can advance during a judgement.
_JUDGING_CODE_REVISION = checkout_trust.running_code_identity(
    Path(__file__).resolve().parent.parent
)

REQUESTED = "promotion-requested"
RUNNING = "promotion-running"
PROMOTED = "promoted"
FAILED = "promotion-failed"
REFUSED = "promotion-refused"
DEFERRED = "promotion-deferred"
# A request whose review record has not been stored yet is not a promotion
# attempt: the record is still being written. It is parked outside PENDING so
# the queue starts the requests behind it and no promotion slot is spent on it,
# and so a coordinator reading it is not told a promotion failed.
WAITING = "promotion-waiting"
PENDING = frozenset({REQUESTED, RUNNING})
# Parked reviews are rechecked without a slot. A run waiting on one waits
# rather than being refused for a review that is about to be stored.
QUEUED = PENDING | {WAITING}
ERRORS = frozenset({FAILED, REFUSED})
# A refusal whose run has since been promoted, landed, discarded or has no live
# pointer is no longer the coordinator's to answer: the phase records that the
# request is settled, and the file is kept so the refusal stays readable.
SETTLED = "promotion-settled"
# The kinds that ask for a run's own promotion, and so are the ones a delivery
# the primary branch already carries can settle in place of a gate replay.
SETTLEABLE_KINDS = frozenset({"command", "complete"})
# A promotion that loses a race for the run store's write lock is not a
# delivery a coordinator must repair: the store is busy, and the same
# promotion succeeds once the lock is free. The service owes the retry, and
# the verdict records that debt so its obligation says who holds it.
STORE_LOCKED_RETRY = "store-locked"
STORE_LOCKED_OBLIGATION = (
    "the run store was locked past its write bound; the service retries this "
    "promotion on its next pass, so no coordinator action is owed"
)
# A refusal whose cause clears without anyone acting is the service's to retry,
# not a coordinator's to repair. Each attempt is separated by a back-off so a
# condition that is not being written is re-read on a clock rather than in a
# loop, and the attempts are bounded so a run that never becomes readable is
# raised as a refusal instead of waiting for ever behind a hidden retry.
TRANSIENT_REFUSAL_RETRY_SECONDS = 60.0
TRANSIENT_REFUSAL_RETRY_CAP_SECONDS = 900.0
TRANSIENT_REFUSAL_ATTEMPTS = 20

# How long the drain waits for a wakeup before looking for requests another
# process queued. A freed slot wakes it immediately, so this only bounds the
# latency of a request nobody told it about.
REFILL_POLL_SECONDS = 2.0
# A parked request older than half an hour is owed to its owning session.
WAITING_OBLIGATION_SECONDS = 1800.0
DRAINED_LOG_NAME = "promotion-drained.jsonl"
_DRAINED_LOG_MAX_BYTES = 256_000
_DRAINED_LOG_KEEP_LINES = 500

# A captured command uses the same callback and verdict writer as the CLI,
# with its response retained on the request instead of printed by a thread.
COMMAND_REPLY: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "promotion_command_reply", default=None
)
_CLAIMS: set[str] = set()
_CLAIMS_LOCK = threading.Lock()
PREPARATION_DONE: ContextVar[Callable[[], None] | None] = ContextVar(
    "promotion_preparation_done", default=None
)
PROMOTION_STAGE: ContextVar[Callable[[str], None] | None] = ContextVar(
    "promotion_stage", default=None
)


def claim_promotion_lease(name: str) -> HostLease | None:
    """Claim one renewable resource, including between threads in one process."""
    key = str(runs.crew_home() / name)
    with _CLAIMS_LOCK:
        if key in _CLAIMS:
            return None
        _CLAIMS.add(key)
    lease = HostLease(
        runs.crew_home(),
        name,
        local_host(),
        os.getpid(),
        os.environ.get("SLURM_JOB_ID", ""),
    )
    try:
        claimed = lease.claim()
    except BaseException:
        with _CLAIMS_LOCK:
            _CLAIMS.discard(key)
        raise
    if not claimed:
        with _CLAIMS_LOCK:
            _CLAIMS.discard(key)
        return None
    return lease


def release_promotion_lease(lease: HostLease) -> None:
    """Release only this claim; a preparation slot may already have a successor."""
    try:
        lease.release()
    finally:
        with _CLAIMS_LOCK:
            _CLAIMS.discard(str(lease.path.parent.parent / lease.path.stem))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _current_code_revision() -> str:
    """The source identity the service's existing reloader would load."""
    return checkout_trust.source_code_identity(Path(__file__).resolve().parent.parent)


def judging_code_revision() -> str:
    """The immutable code identity shared by promotion verdict writers."""
    return _JUDGING_CODE_REVISION


def _refusal_uses_replaced_code(request: Mapping[str, Any]) -> bool:
    """Retry a superseded verdict only once the current image is running.

    Content identities stay stable across commits that change no runtime code.
    An unstamped verdict proves no code change, and an unknown source identity
    proves no reload, so neither supplies authority to retry a terminal refusal.
    """
    judged = request.get("code_revision")
    return bool(
        request.get("phase") == REFUSED
        and isinstance(judged, str)
        and judged not in {"", checkout_trust.IDENTITY_UNKNOWN, _JUDGING_CODE_REVISION}
        and _JUDGING_CODE_REVISION != checkout_trust.IDENTITY_UNKNOWN
        and _current_code_revision() == _JUDGING_CODE_REVISION
        and runs.pointer_path(str(request["run_id"])).exists()
    )


def _dissolved_group(request: Mapping[str, Any]) -> bool:
    """Whether a stored request is a landing group that ended dissolved.

    A group is stored under its leader's run id. Its dissolution releases every
    unpromoted member, the leader included, so the stored refusal is a verdict
    on the group and never a standing refusal of the leader's own landing.
    """
    from reckon.crew.pending_landing import DISSOLVED_GROUP_GUARD

    if request.get("kind") != "landing-group" or request.get("phase") not in ERRORS:
        return False
    result = request.get("result")
    if isinstance(result, Mapping) and result.get("dissolved") is True:
        return True
    return str(request.get("error") or "").startswith(DISSOLVED_GROUP_GUARD)


def _store_lock_outlasted_the_bound(exc: BaseException) -> bool:
    """Whether the run store declined a write because its lock outlasted it.

    The ledger raises its refusal ``from`` the store's own lock error, so the
    lock is on the cause chain rather than in the refusal's text. A failure of
    any other kind is not a busy lane: it stays the delivery's or the gate's
    to answer, and is never retried here.
    """
    from reckon import run_store

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if run_store._locked(current):
            return True
        current = current.__cause__
    return False


def _retry_owed_by_service(request: Mapping[str, Any]) -> bool:
    """Whether the service, and not a coordinator, owes this refusal's retry.

    A store-locked verdict is recorded on the request so the next pass finds
    it without re-deriving the cause. It is owed only while the run still has
    a pointer: a run promoted, landed or discarded in the meantime has arrived
    where the retry was asking it to go.
    """
    return bool(
        request.get("phase") == FAILED
        and request.get("retry_owed") == STORE_LOCKED_RETRY
        and runs.pointer_path(str(request.get("run_id") or "")).exists()
    )


def _verdict_pointer(request: Mapping[str, Any]) -> Mapping[str, Any]:
    """The run's live pointer as the verdict inputs read it, or an empty map."""
    run_id = str(request.get("run_id") or "")
    if not run_id:
        return {}
    try:
        return runs.read_pointer(run_id)
    except CrewError:
        return {}


def _tree_head(tree: Any) -> str:
    """The revision a checkout names, from git's own files where they hold it.

    The refill tick reads this for every standing verdict, so the ordinary case
    is answered by two small file reads — git's ``HEAD`` and the ref it names —
    rather than a subprocess per request per tick. A ref held only in
    ``packed-refs`` resolves no file and is asked of git instead.
    """
    from reckon.crew import recovery_memo

    if not tree:
        return ""
    path = Path(str(tree)).expanduser()
    try:
        head = recovery_memo._worktree_head_revision(path)
    except (OSError, ValueError):
        head = ""
    if head:
        return head
    from reckon.crew import merge

    try:
        return str(merge._rev_parse(path, "HEAD") or "")
    except (OSError, ValueError, merge.MergeError):
        return ""


def _verdict_head(request: Mapping[str, Any]) -> str:
    """The committed head of the tree the run worked in, or "" when unreadable.

    A head that moves is a delivery the standing verdict never saw, so the
    verdict must be taken again. The worktree's own ``HEAD`` is the answer
    while the tree exists; once it has gone the pointer's recorded head is the
    only reading left.
    """
    pointer = _verdict_pointer(request)
    head = _tree_head(pointer.get("worktree"))
    if head:
        return head
    return str(pointer.get("head") or "").strip()


def _verdict_manifest(request: Mapping[str, Any]) -> str:
    """The identity of the manifest the promotion was judged on.

    Keyed on the file's bytes, so a worker that rewrites its manifest while the
    head stands changes the identity and the verdict is taken again.
    """
    run_id = str(request.get("run_id") or "")
    if not run_id:
        return ""
    pointer = _verdict_pointer(request)
    candidates: list[Path] = []
    named = str(pointer.get("manifest_path") or "").strip()
    if named:
        candidates.append(Path(named).expanduser())
    candidates.append(runs.run_dir(run_id) / runs.DEFAULT_MANIFEST_NAME)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            return file_memo.content_digest(candidate)
        except OSError:
            return ""
    return ""


def _verdict_review(request: Mapping[str, Any]) -> str:
    """The identity of the review record the judgement read, or "".

    A reviewer who answers a finding or corrects a score rewrites the record,
    and the refusal it licensed must then be taken again against the record as
    it now stands. A store that cannot be read yields no identity, which the
    comparison treats as an unknown rather than as a change.
    """
    project = str(request.get("project") or "")
    run_id = str(request.get("run_id") or "")
    if not project or not run_id:
        return ""
    try:
        from reckon.crew import review_records

        _path, record = review_records.stored_record(project, run_id)
    except Exception:  # noqa: BLE001 - an unreadable store is no identity
        return ""
    if not isinstance(record, Mapping):
        return ""
    from reckon.crew.plan_review import _digest

    try:
        return _digest(dict(record))
    except (TypeError, ValueError):
        return ""


def _verdict_primary(request: Mapping[str, Any]) -> str:
    """The primary branch's revision, as a conflict refusal read it."""
    pointer = _verdict_pointer(request)
    for key in ("repo", "worktree"):
        revision = _tree_head(pointer.get(key))
        if revision:
            return revision
    return ""


def _conflict_primary(result: Mapping[str, Any] | None, exc: BaseException | None):
    """The primary revision a merge-conflict refusal met, or None.

    A conflict verdict is only about the branch it met, so the branch moving is
    a new input and the run is judged again. The conflict is read from a report
    the landing returned and from the refusal the command path raised, which
    carries the same report as its detail.
    """
    from reckon.crew import merge

    if isinstance(exc, merge.MergeConflictError):
        return str(exc.base or "")
    candidates: list[Mapping[str, Any]] = []
    if isinstance(result, Mapping):
        candidates.append(result)
    if exc is not None:
        try:
            detail = json.loads(str(exc))
        except (TypeError, ValueError):
            detail = None
        if isinstance(detail, Mapping):
            candidates.append(detail)
    for candidate in candidates:
        steps = candidate.get("steps")
        if not isinstance(steps, Mapping):
            continue
        land = steps.get("land")
        if isinstance(land, Mapping) and land.get("outcome") == "merge-conflict":
            return str(land.get("main_revision") or "")
    return None


def _verdict_inputs(
    request: Mapping[str, Any],
    *,
    primary: str | None = None,
    include_primary: bool = False,
) -> dict[str, Any]:
    """The inputs a promotion verdict was judged on.

    A refusal or a deferral is put back in the drain only when one of these has
    moved, so a verdict whose inputs are all unchanged stands rather than being
    taken again every pass. A conflict verdict adds the primary branch it met.
    """
    inputs: dict[str, Any] = {
        "head": _verdict_head(request),
        "manifest": _verdict_manifest(request),
        "review": _verdict_review(request),
        "code": _JUDGING_CODE_REVISION,
    }
    if include_primary:
        inputs["primary"] = (
            primary if primary is not None else _verdict_primary(request)
        )
    return inputs


def _judged_inputs_moved(request: Mapping[str, Any]) -> bool:
    """Whether a standing refusal or failure was judged on inputs now gone.

    A record written before the inputs were kept carries none, so it says
    nothing about what it read and is left to the code-identity retry that
    already exists rather than re-judged on every pass.
    """
    recorded = request.get("judged_inputs")
    if not isinstance(recorded, Mapping) or not recorded:
        return False
    if request.get("phase") not in ERRORS:
        return False
    run_id = str(request.get("run_id") or "")
    if not run_id or not runs.pointer_path(run_id).exists():
        return False
    fresh = _verdict_inputs(request, include_primary="primary" in recorded)
    return dict(recorded) != fresh


def _deferred_review_waits(request: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether this run still waits on a review request that has not settled.

    A run refused only for a review that is itself queued is waiting on the
    queue, not on a coordinator. It stays parked while that review's request is
    queued and is released to be judged once more when it settles.
    """
    deferred = request.get("deferred_to_review")
    if not isinstance(deferred, Mapping):
        return False, ""
    review_run = str(deferred.get("run_id") or "").strip()
    if not review_run:
        return False, ""
    try:
        review_request = _request_record(_request_path(review_run))
    except (CrewError, OSError, ValueError):
        return False, ""
    phase = str(review_request.get("phase") or "")
    if phase in QUEUED:
        return True, f"the review of this run is still queued as {phase}"
    return False, ""


def _transient_backoff(attempts: int) -> float:
    """Seconds before the next attempt at a refusal that is still clearing."""
    seconds = TRANSIENT_REFUSAL_RETRY_SECONDS * (2 ** max(attempts - 1, 0))
    return min(seconds, TRANSIENT_REFUSAL_RETRY_CAP_SECONDS)


def _figure_review_is_absent(request: Mapping[str, Any]) -> bool:
    """Whether this run's figure review is simply not stored yet.

    The figure guard refuses a run whose stored record rejects its head and a
    run carrying no figure record alike, so the refusal alone does not say
    which. Only the absence waits on the reflex: a record that is present and
    does not pass its rubric states a finding the run must repair.
    """
    from reckon.crew import promotion_checks

    run_id = str(request.get("run_id") or "")
    project = str(request.get("project") or "")
    try:
        return promotion_checks._newest_figure_review(project, run_id) is None
    except (OSError, ValueError):
        return False


def _awaited_refusal(
    request: Mapping[str, Any],
    reason: str,
    result: Mapping[str, Any] | None = None,
) -> tuple[str, int, int] | None:
    """The condition a refusal waits on, with its attempts spent and its bound.

    ``None`` means nothing ends this refusal but an actor, so it stays the
    coordinator's. A verdict that already counted its own attempts carries the
    budget it is spending, so one run is not counted twice for one judgement.
    """
    from reckon.crew import queue_landing

    spent = 0
    limit = TRANSIENT_REFUSAL_ATTEMPTS
    counted_by_verdict = False
    record = request.get("transient_refusal")
    if isinstance(record, Mapping):
        spent = int(record.get("attempts") or 0)
        limit = int(record.get("attempt_limit") or limit)
    if isinstance(result, Mapping):
        if result.get("attempts") is not None:
            # The verdict's own count already includes the attempt it just
            # made, so counting it again here would spend one twice.
            spent = int(result["attempts"] or 0)
            counted_by_verdict = True
        if result.get("attempt_limit") is not None:
            limit = int(result["attempt_limit"])
    cause = queue_landing.transient_refusal_cause(reason)
    if (
        not cause
        and queue_landing.refusal_waits_on_a_figure_review(reason)
        and _figure_review_is_absent(request)
    ):
        cause = queue_landing.AWAITED_FIGURE_REVIEW_CAUSE
    if not cause:
        return None
    attempts = spent if counted_by_verdict else spent + 1
    return cause, attempts, limit


def _transient_refusal_waits(request: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether a parked refusal is still short of its next attempt."""
    record = request.get("transient_refusal")
    if not isinstance(record, Mapping):
        return False, ""
    reason = str(record.get("reason") or request.get("waiting_reason") or "")
    retry_at = parse_utc(str(record.get("retry_at") or ""))
    if retry_at is None:
        # An unreadable clock never retried is a parked run the obligations
        # reader raises; retrying without one is a loop with no bound.
        return True, reason
    return datetime.now(UTC) < retry_at, reason


def _delivery_hold_reason(run_id: str, options: Mapping[str, Any] | None = None) -> str:
    """The delivery hold that keeps a request in the queue, or "" when none does.

    A coordinator's hold defers a delivery. The lander and the station already
    skip a held run when filing a new request, but a request filed before the
    hold was taken was still drained: each attempt refused against the hold,
    raised the run's failure duties again, and moved the pointer's phase, which
    voided the acknowledgement a coordinator had recorded against it. A request
    is therefore not attempted while a hold covers the delivery it names.

    The hold is read against the revision this request will land, so a hold a
    resume took against an earlier head stops covering the repair once that head
    is superseded. A hold naming no head covers every delivery and needs no head
    resolved, which is the coordinator's own hold and the common case.
    """
    from reckon.crew import resume as resume_module

    try:
        pointer = runs.read_pointer(run_id)
    except CrewError:
        return ""
    hold = resume_module.delivery_hold(pointer)
    if hold is None:
        return ""
    if not str(hold.get("head") or "").strip():
        return resume_module.hold_reason(pointer)
    commits = [
        str(commit).strip()
        for commit in ((options or {}).get("commits") or ())
        if str(commit).strip()
    ]
    from reckon.crew import promotion_release

    try:
        revision = promotion_release._run_promoted_revision(pointer, commits)
    except (CrewError, OSError, ValueError):
        # A tree that cannot answer which revision this request lands keeps the
        # request parked: an unresolvable citation refuses the promotion
        # anyway, and the scan that asks this over every request must not be
        # brought down by one record.
        return resume_module.hold_reason(pointer)
    return resume_module.hold_reason(pointer, revision)


def _request_waits(request: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether this request waits on a condition, and what the condition is."""
    held = _delivery_hold_reason(
        str(request.get("run_id") or ""), request.get("options") or {}
    )
    if held:
        # A completion request filed before a run came under a coordinator's
        # hold waits on the hold rather than being attempted and refused. The
        # request takes no promotion slot, and the condition that ends the wait
        # is the hold's release.
        return True, f"the delivery is held and is not promoted while it lives: {held}"
    waiting, reason = _review_self_waits(request)
    if waiting:
        return waiting, reason
    waiting, reason = _deferred_review_waits(request)
    if waiting:
        return waiting, reason
    return _transient_refusal_waits(request)


def _park_awaited_refusal(
    request: Mapping[str, Any],
    reason: str,
    *,
    cause: str,
    attempts: int,
    limit: int,
    result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Park a refusal the service owes a retry, showing the condition it awaits.

    The request stays in the store between attempts rather than being written
    as a receipt: a receipt is a terminal outcome, and writing one here would
    make the run read as refused for a condition that is still clearing. The
    parked phase is the one a review still being written already uses, so the
    pane draws the run as waiting rather than failed and no promotion slot is
    spent on it.
    """
    run_id = str(request["run_id"])
    retry_at = datetime.now(UTC) + timedelta(seconds=_transient_backoff(attempts))
    parked = {
        **dict(request),
        # The verdict this attempt produced, so a reader of the parked record
        # sees the same budget and movement the receipt carries.
        **({"result": dict(result)} if isinstance(result, Mapping) else {}),
        "phase": WAITING,
        # The waiting reason names the condition rather than the refusal, so
        # the pane and the obligations reader say what the run waits on rather
        # than repeating a sentence that describes a state now past.
        "waiting_reason": cause,
        "checked_at": _now(),
        "transient_refusal": {
            "cause": cause,
            "reason": reason,
            "attempts": attempts,
            "attempt_limit": limit,
            "retry_at": retry_at.isoformat(),
        },
    }
    with runs._pointer_lock(f"promotion-request-{run_id}"):
        current = _read(_request_path(run_id))
        if current.get("request_id") == request.get("request_id"):
            runs._write_json(_request_path(run_id), parked)
            _mark_pointer(parked, WAITING, readiness_checked=True)
    _forget_request_scans()
    stage_receipts.note_promotion_outcome(request, WAITING, {"reason": reason})
    return parked


def _raise_or_park(
    request: Mapping[str, Any],
    reason: str,
    result: Mapping[str, Any] | None = None,
) -> bool:
    """Park a refusal the service owes a retry; ``False`` when it does not."""
    awaited = _awaited_refusal(request, reason, result)
    if awaited is None:
        return False
    cause, attempts, limit = awaited
    if attempts >= limit:
        # The service has spent every attempt it owes this condition and it has
        # not cleared. A refusal that outlives its retries is no longer one that
        # clears, so it is raised with what was tried rather than parked. The
        # condition is named alongside the count so the coordinator is told what
        # kept the run out of the queue.
        error = (
            f"{reason} (the service tried this {attempts} time(s) on "
            f"{cause} and it did not clear)"
        )
        if result is None:
            _finish(request, REFUSED, ok=False, error=error)
        else:
            _finish(request, REFUSED, ok=False, error=error, result=result)
        return True
    _park_awaited_refusal(
        request,
        reason,
        cause=cause,
        attempts=attempts,
        limit=limit,
        result=result,
    )
    return True


def _requests_dir() -> Path:
    return runs.crew_home() / "promotion-requests"


# The requests directory keeps every request it has ever served, so its file
# count is the fleet's history rather than its queue: the queue report read it
# once per session reading a fleet, and each read stat'ed and decoded every
# settled request to find the few that are queued. A pass that asks for the
# queue several times opens :func:`one_request_reading`, and every question
# inside it is answered from the one reading while the pass's own settlements
# clear it.
_PINNED_READINGS: ContextVar[
    list[dict[Path, list[tuple[Path, dict[str, Any]]]]] | None
] = ContextVar("reckon_pinned_request_readings", default=None)


@contextmanager
def one_request_reading() -> Iterator[None]:
    """One reading of the requests directory serves every reader in the block.

    A fleet's delivery summary asks for the queued requests once for the whole
    fleet and once per owning session, and each ask listed the directory and
    judged every settled request in it. The queue is the same queue for all of
    them, so the first ask of the block reads it and the rest are answered from
    that reading; a settlement this process writes inside the block clears it,
    so a later ask of the same pass sees what the pass just recorded.

    The pin belongs to the calling context and is never shared between two
    passes running at once. A nested block joins the one already open.
    """
    enclosing = _PINNED_READINGS.get()
    if enclosing is not None:
        yield None
        return
    pin: list[dict[Path, list[tuple[Path, dict[str, Any]]]]] = [{}]
    token = _PINNED_READINGS.set(pin)
    try:
        yield None
    finally:
        _PINNED_READINGS.reset(token)


def _queued_request_records() -> list[tuple[Path, dict[str, Any]]]:
    """The requests whose phase is queued, decoded once per reading.

    The directory holds every settled request alongside the queued ones, so
    deciding which are queued costs one stat and one decode per file. Every
    reader inside a :func:`one_request_reading` block shares that cost, and
    each answer is a fresh copy so a caller's own override cannot reach
    another's.
    """
    directory = _requests_dir()
    pin = _PINNED_READINGS.get()
    if pin is not None:
        held = pin[0].get(directory)
        if held is not None:
            return [(path, dict(record)) for path, record in held]
    found: list[tuple[Path, dict[str, Any]]] = []
    for path in directory.glob("*.json"):
        record = _request_record(path)
        if record.get("phase") in QUEUED:
            found.append((path, record))
    if pin is not None:
        pin[0][directory] = found
    return [(path, dict(record)) for path, record in found]


def _forget_request_scans() -> None:
    """Drop the block's reading after a phase this module wrote itself."""
    pin = _PINNED_READINGS.get()
    if pin is not None:
        pin[0].clear()


def _request_path(run_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise CrewError(f"invalid promotion run id {run_id!r}")
    return _requests_dir() / f"{run_id}.json"


def _receipt_path(run_id: str) -> Path:
    return runs.run_dir(run_id) / "promotion.json"


def _drained_log_path() -> Path:
    return runs.crew_home() / DRAINED_LOG_NAME


def _waited_seconds(requested_at: Any, finished_at: Any) -> float | None:
    requested = parse_utc(str(requested_at))
    finished = parse_utc(str(finished_at))
    if requested is None or finished is None:
        return None
    return round(max(0.0, (finished - requested).total_seconds()), 3)


def _trim_drained_log(path: Path) -> None:
    try:
        if path.stat().st_size <= _DRAINED_LOG_MAX_BYTES:
            return
        lines = path.read_text().splitlines()[-_DRAINED_LOG_KEEP_LINES:]
    except OSError:
        return
    try:
        path.write_text("\n".join(lines) + ("\n" if lines else ""))
    except OSError:
        return


def _record_drained(receipt: Mapping[str, Any]) -> None:
    """Append one finished request to the log the queue report reads.

    A receipt lives in the run directory, which a promotion's release path
    removes, so the rate over a window cannot be read back from receipts once
    their runs are gone. The append is best-effort: bookkeeping must never fail
    a promotion whose outcome is already durable on its receipt.
    """
    row = {
        "run_id": receipt.get("run_id"),
        "phase": receipt.get("phase"),
        "code_revision": receipt.get("code_revision"),
        "session": receipt.get("session"),
        "requested_at": receipt.get("requested_at"),
        "finished_at": receipt.get("finished_at"),
        "waited_seconds": _waited_seconds(
            receipt.get("requested_at"), receipt.get("finished_at")
        ),
        "stage_seconds": receipt.get("stage_seconds", {}),
    }
    path = _drained_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError:
        return
    _trim_drained_log(path)


def _recent_drained(moment: datetime, window_seconds: float) -> list[dict[str, Any]]:
    """Read the bounded service history shared by fairness and the rate report."""
    try:
        lines = _drained_log_path().read_text().splitlines()
    except OSError:
        return []
    recent = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        stamp = parse_utc(row.get("finished_at"))
        if (
            stamp is not None
            and 0 <= (moment - stamp).total_seconds() <= window_seconds
        ):
            recent.append(row)
    return recent


def promotion_queue_report(
    *,
    now: datetime | None = None,
    window_seconds: float = 3600.0,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """What the queue holds now and how fast it has drained recently.

    ``waiting`` counts requests whose preparation can start next, ``running``
    includes preparation, branch writes and their waits, and ``parked`` those
    held outside every slot
    because the record a reviewer still owes is not written yet. The oldest
    wait is measured from the request that has waited longest, so a queued
    request that is stuck shows up even while younger ones drain past it.
    """
    moment = now or datetime.now(UTC)
    waiting: list[dict[str, Any]] = []
    running = 0
    parked = 0
    for request in _pending_requests(now=moment, pointers=pointers):
        phase = request.get("phase")
        if phase == REQUESTED:
            waiting.append(request)
        elif phase == RUNNING:
            running += 1
        elif phase == WAITING:
            parked += 1
    oldest = None
    for request in waiting:
        requested_at = parse_utc(str(request.get("requested_at")))
        if requested_at is None:
            continue
        if oldest is None or requested_at < oldest[0]:
            oldest = (requested_at, request)
    counted = {"promoted": 0, "refused": 0, "failed": 0, "deferred": 0}
    stages: Counter[str] = Counter()
    for row in _recent_drained(moment, window_seconds):
        for stage, elapsed in (row.get("stage_seconds") or {}).items():
            stages[str(stage)] += float(elapsed)
        key = {
            PROMOTED: "promoted",
            REFUSED: "refused",
            FAILED: "failed",
            DEFERRED: "deferred",
        }.get(str(row.get("phase")))
        if key is not None:
            counted[key] += 1
    return {
        "waiting": len(waiting),
        "running": running,
        "parked": parked,
        "requests": [
            {
                "run_id": request["run_id"],
                "session": request.get("session", ""),
                "project": str(request.get("project") or ""),
                "requested_at": str(request.get("requested_at") or ""),
                "position": position,
                "reason": request["ordering_reason"],
            }
            for position, request in enumerate(waiting, 1)
        ],
        "oldest_wait_seconds": (
            None
            if oldest is None
            else round(max(0.0, (moment - oldest[0]).total_seconds()), 3)
        ),
        "oldest_wait_run_id": None if oldest is None else oldest[1].get("run_id"),
        "window_seconds": window_seconds,
        "finished_last_window": sum(counted.values()),
        "promoted_last_window": counted["promoted"],
        "refused_last_window": counted["refused"],
        "failed_last_window": counted["failed"],
        "deferred_last_window": counted["deferred"],
        "successful_promotions_per_hour": (
            counted["promoted"] * 3600 / window_seconds if window_seconds > 0 else None
        ),
        "stage_seconds_last_window": dict(stages),
        "rate_bounded_by": max(stages, key=stages.get) if stages else None,
    }


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise CrewError(f"promotion record {path} does not hold an object")
    return value


# One decode per version of each request file. A publish reads the directory
# once and slices it per subscribed session, and the next publish reuses every
# request whose file has not changed, so the decodes a sweep pays for are the
# requests it changed rather than the population it re-reads. The identity, the
# re-verification after the read and the storage are ``file_memo``'s.
REQUEST_MEMO = "promotion_request"


def _request_record(path: Path) -> dict[str, Any]:
    """One request's record, decoded once per version of its file.

    ``file_memo.memoized`` owns the identity-keyed decode: it keys on the file's
    stat signature, re-verifies it after the read so a write landing in between
    stores nothing, and decodes uncached when the file cannot be stat'ed.
    """
    return file_memo.memoized(REQUEST_MEMO, path, lambda: _read(path))


class RequestIndex:
    """One publish's reading of the promotion request directory.

    Derived once per publish and sliced per session, so the directory is listed
    and each changed request decoded once however many sessions a publish
    serves. Requests are grouped by the owner they are owed to, because every
    reader of this directory asks for one owner's requests.
    """

    def __init__(self, records: Iterable[tuple[Path, dict[str, Any]]]) -> None:
        self.records = list(records)
        self._by_owner: dict[tuple[str, str], list[tuple[Path, dict[str, Any]]]] = {}
        for path, record in self.records:
            owner = (str(record.get("project") or ""), str(record.get("session") or ""))
            self._by_owner.setdefault(owner, []).append((path, record))
        self._settled: set[str] = set()

    def for_owner(
        self, project: str, session: str
    ) -> list[tuple[Path, dict[str, Any]]]:
        """The requests owed to one session, as the files stand now.

        A drain outside this publish may have answered one of these requests
        since the index was built — settled it, requeued it, moved it on — so
        each request this slice would raise a duty for is re-read through the
        memo's identity check. That costs one stat per candidate and decodes
        only a file that changed, which is what makes a slice read what the
        directory says rather than what it said when the publish began.
        """
        entries: list[tuple[Path, dict[str, Any]]] = []
        for path, record in self._by_owner.get((project, session), ()):
            if str(path) in self._settled:
                continue
            if record.get("phase") not in ERRORS and record.get("phase") != WAITING:
                continue
            entries.append((path, _request_record(path)))
        return entries

    def note_settled(self, path: Path) -> None:
        """Leave a request this publish settled out of its later slices.

        A later slice of the same publish would otherwise read the record as it
        stood before the settle and settle it a second time.
        """
        self._settled.add(str(path))


def request_index() -> RequestIndex:
    """Read the promotion request directory once, from the decodes on hand."""
    directory = _requests_dir()
    paths = sorted(directory.glob("*.json"))
    # The region hands each stored record as the cached read-only view, so a
    # slice reads what the publish's one decode produced rather than a copy of
    # it, and a caller that tries to change a request record is refused.
    with file_memo.read_only_region():
        records = [
            (path, record) for path in paths if (record := _request_record(path))
        ]
    return RequestIndex(records)


def read_promotion(run_id: str) -> dict[str, Any]:
    """Read a pending request or its durable terminal outcome."""
    record = _read(_request_path(run_id)) or _read(_receipt_path(run_id))
    if not record and runs.pointer_path(run_id).exists():
        pointer = runs.read_pointer(run_id)
        leader = str(pointer.get("landing_group") or "")
        if leader and leader != run_id:
            return _read(_request_path(leader)) or _read(_receipt_path(leader))
    return record


def _mark_pointer(
    request: Mapping[str, Any],
    phase: str,
    *,
    readiness_checked: bool = False,
    preserve_lifecycle: bool = False,
) -> None:
    run_id = str(request["run_id"])
    if phase == REQUESTED and not readiness_checked and _request_waits(request)[0]:
        phase = WAITING
    try:
        with runs._pointer_lock(run_id, blocking=False):
            if not runs.pointer_path(run_id).exists():
                return
            pointer = runs.read_pointer(run_id)
            pointer["promotion_status"] = phase
            pointer["promotion_request"] = str(
                _request_path(str(request.get("group_run_id") or run_id))
            )
            from reckon.crew import resume as resume_module

            if not preserve_lifecycle and not resume_module.station_hold_reason(
                pointer
            ):
                # A held run's phase and attempt are what an acknowledgement
                # records against, so a request that is parked on a hold marks
                # its status without rewriting them. A hold a resume took stops
                # covering the run once a new head is delivered, so the station
                # reading is the question asked here rather than the field's
                # presence: a superseded hold no longer defers anything.
                pointer["phase"] = (
                    phase
                    if phase in {REQUESTED, PROMOTED}
                    else str(request.get("previous_phase") or "complete")
                )
            runs._write_json(runs.pointer_path(run_id), pointer)
    except (runs.PointerLockHeldError, CrewError, FileNotFoundError):
        # The durable request remains readable while another pointer mutation
        # holds its short lock, and a promotion removes the pointer before its
        # request is closed: neither is a reason to fail the request.
        return


def request_promotion(
    run_id: str,
    *,
    kind: str = "complete",
    options: Mapping[str, Any] | None = None,
    retry: bool = False,
) -> dict[str, Any]:
    """Record one request and return without doing any promotion work.

    A pending request wins over every later request for the same run, including
    one arriving through a different caller. A refusal by superseded code is
    retried by the current image; other terminal refusals require an explicit
    coordinator action and retain their visible obligation.
    """
    if kind not in {
        "command",
        "complete",
        "acceptance",
        "review-self",
        "landing-group",
    }:
        raise CrewError(f"unknown promotion request kind {kind!r}")
    path = _request_path(run_id)
    with runs._pointer_lock(f"promotion-request-{run_id}"):
        existing = read_promotion(run_id)
        if _dissolved_group(existing):
            # The refusal judged the group, which released this run to be judged
            # on its own. Answering a later request with it would record the
            # group's refusal on the run every pass, and replaying its saved
            # members would dissolve the same group again at the same head.
            existing = {}
        replaced_code = _refusal_uses_replaced_code(existing)
        if existing.get("phase") == WAITING:
            waiting, reason = _request_waits(existing)
            existing = {
                **existing,
                "phase": WAITING if waiting else REQUESTED,
                "checked_at": _now(),
                "waiting_reason": reason,
            }
            runs._write_json(path, existing)
            _mark_pointer(existing, existing["phase"])
        if existing and (
            existing.get("phase") in QUEUED
            or existing.get("phase") == PROMOTED
            or (existing.get("phase") in ERRORS and not retry and not replaced_code)
        ):
            return {**existing, "duplicate": True}
        pointer = runs.read_pointer(run_id)
        if replaced_code and not retry:
            kind = str(existing["kind"])
            options = existing.get("options") or {}
        request = {
            "ok": True,
            "run_id": run_id,
            "request_id": uuid4().hex,
            "phase": REQUESTED,
            "kind": kind,
            "project": str(pointer.get("project") or ""),
            "session": str(pointer.get("session") or ""),
            "priority_override": _override(pointer),
            "node": (pointer.get("node") or {}).get("id", ""),
            "plan": str(pointer.get("plan") or ""),
            "previous_phase": str(pointer.get("phase") or "complete"),
            "requested_at": _now(),
            "options": json.loads(json.dumps(dict(options or {}), default=str)),
        }
        if replaced_code:
            request["previous_verdict"] = {
                key: existing.get(key)
                for key in ("code_revision", "phase", "finished_at", "error")
            }
        if kind == "landing-group":
            priorities = [
                _override(member["pointer"])
                for member in request["options"].get("members") or ()
            ]
            request["priority_override"] = max(
                (priority for priority in priorities if priority is not None),
                default=request["priority_override"],
            )
        runs._write_json(path, request)
        stage_receipts.record_stage(
            run_id,
            "promotion_requested",
            at=request["requested_at"],
            attempt=request["request_id"],
        )
        _mark_pointer(
            request,
            REQUESTED,
            preserve_lifecycle=bool(_delivery_hold_reason(run_id, options or {})),
        )
        return request


def _review_self_waits(request: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether this request is waiting on a review record still being written.

    Only a review's own promotion asks this: every other kind reads durable
    state that either exists or does not, so only ``review-self`` has a state
    in which the right answer is to wait rather than to drain or refuse.
    """
    if request.get("kind") != "review-self":
        return False, ""
    from reckon.crew import recovery_review_acceptance as acceptance

    try:
        pointer = runs.read_pointer(str(request.get("run_id") or ""))
    except CrewError:
        # A pointer that has gone is not waiting; draining it reports the
        # vanished run the way every other request kind does.
        return False, ""
    state, reason, _record = acceptance.review_self_state(pointer)
    # Readiness includes the manifest, worker liveness and supervisor exit.
    # An ended review with no record is refused by that same verdict.
    return state == acceptance.REVIEW_SELF_WAITING, reason


def _mark_readiness(
    request: Mapping[str, Any], *, waiting: bool, reason: str
) -> dict[str, Any]:
    """Date a readiness verdict without claiming a promotion slot.

    A parked request keeps its reviewer's working phase. A ready one joins the
    requested population so queue ordering charges its session a future turn.
    The request identity and phase must still match the judged snapshot.
    """
    run_id = str(request["run_id"])
    refreshed = {
        **dict(request),
        "phase": WAITING if waiting else REQUESTED,
        "waiting_reason": reason,
        "checked_at": _now(),
    }
    with runs._pointer_lock(f"promotion-request-{run_id}"):
        current = _read(_request_path(run_id))
        if current.get("request_id") != refreshed["request_id"] or current.get(
            "phase"
        ) != request.get("phase"):
            # Another drain moved this request on while it was being judged.
            return {}
        runs._write_json(_request_path(run_id), refreshed)
        _mark_pointer(refreshed, refreshed["phase"], readiness_checked=True)
    return refreshed


class PromotionRequests:
    """A sweep's durable hand-off; no callable or worker lives on its caller."""

    def request(
        self, run_id: str, kind: str, *, config: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        return request_promotion(run_id, kind=kind, options={"config": config})


def _execute_command(options: Mapping[str, Any]) -> dict[str, Any]:
    import click

    from reckon.crew_run_commands import crew_complete

    replies: list[dict[str, Any]] = []
    token = COMMAND_REPLY.set(replies)
    try:
        with click.Context(crew_complete) as context:
            context.invoke(crew_complete, **dict(options))
    except click.ClickException as exc:
        raise CrewError(exc.format_message()) from exc
    except click.exceptions.Exit as exc:
        if exc.exit_code:
            detail = replies[-1] if replies else {"error": "promotion command failed"}
            raise CrewError(json.dumps(detail)) from exc
    finally:
        COMMAND_REPLY.reset(token)
    if not replies:
        raise CrewError("promotion command produced no receipt")
    return replies[-1]


def _carried_delivery_settlement(
    request: Mapping[str, Any], pointer: Mapping[str, Any]
) -> dict[str, Any]:
    """Settle a promotion whose delivery the primary branch already carries.

    A coordinator re-request, or a sweep's hand-off, for a run whose reviewed
    head and changed paths are on the primary branch and whose ledger row is
    written asks for work that is done. Running the promotion again could only
    replay its gate at a revision that already carries the delivery, which
    refuses a run with nothing left to do and leaves its pointer live. The
    pointer is retired through the release path a completed merge uses instead,
    so the ledger keeps its one row and the verdict that row recorded.

    Answers an empty mapping whenever the delivery is not proved carried, so
    every other request — a head off the branch, a changed path the branch no
    longer holds, a run with no row — takes the ordinary promotion path.
    """
    from reckon.crew import queue_landing

    run_id = str(request["run_id"])
    try:
        row = queue_landing._ledger_row(pointer, run_id)
    except CrewError:
        return {}
    if row is None:
        return {}
    head = queue_landing._promoted_row_head(pointer, run_id)
    if not head:
        return {}
    options = request.get("options") or {}
    named = options.get("regenerate_paths") or ()
    if isinstance(named, str):
        named = (named,)
    carried, _detail = queue_landing._primary_carries_the_delivery(
        pointer,
        head,
        queue_landing._primary_revision(pointer),
        regenerate_paths=tuple(str(path) for path in named),
    )
    if carried != "carried":
        return {}
    status, refusal = queue_landing.settle_a_carried_delivery(pointer, row)
    if status != queue_landing.CARRIED_SETTLED:
        raise CrewError(
            "the primary branch carries this run's delivery but its workspace "
            f"could not be released: {refusal}"
        )
    return {
        "run_id": run_id,
        "project": str(request.get("project") or ""),
        "promoted": True,
        "settled": "landed-elsewhere",
        "record": row,
    }


def _recorded_promotion(request: Mapping[str, Any]) -> dict[str, Any] | None:
    """The promotion the run store holds for a run whose pointer has gone.

    Promotion removes the run's live pointer after recording the run's row in
    the run store, which keeps the row hot and moves it into the store's
    archive when a retention pass retires it. The committed ledger file rows
    were once written to is no longer where a promotion is kept, so a replay
    that finds no pointer reads the store first, archived rows included, and
    falls back to the legacy file for a project that still keeps one.

    The revision itself is read through the store's landing index, which is
    kept apart from the row because retention can remove every copy of the row
    and still hold the landing. A run whose row is gone therefore settles as
    promoted naming the landing revision, with the row supplying the fuller
    record where one survives. A promotion that neither a landing nor a row
    records is not a promotion, and answers None so the caller reports the run
    as unknown rather than as promoted.
    """
    from reckon import ledger, run_store
    from reckon.crew import merge

    run_id = str(request["run_id"])
    project = str(request["project"])
    rows = run_store.stored_run_rows(project, run_ids=[run_id]) or ()
    row: Mapping[str, Any] | None = None
    for stored in rows:
        if isinstance(stored, Mapping) and str(stored.get("run_id") or "") == run_id:
            row = stored
            break
    if row is None:
        path = ledger.run_path(project, run_id, merge.project_repository(project))
        row = _read(path) or None
        if row is not None and row.get("run_id") != run_id:
            raise CrewError(f"ledger row names a different run: {path}") from None
    landed = run_store.promoted_revision(project, run_id) or ""
    if row is None:
        if not landed:
            return None
        # Every copy of the row is gone; the landing index is the whole record.
        row = {"run_id": run_id, "project": project, "promoted_revision": landed}
    promoted_revision = str(row.get("promoted_revision") or "").strip() or landed
    if not promoted_revision and not str(row.get("promoted_by") or "").strip():
        return None
    return {
        "run_id": run_id,
        "project": project,
        "promoted": True,
        "already_promoted": True,
        "promoted_revision": promoted_revision,
        "record": dict(row),
        "ledger": {"path": str(run_store.store_path())},
    }


def _refuse_a_head_the_request_does_not_name(request: Mapping[str, Any]) -> str:
    """Refuse a completion request whose named commits miss the run's head.

    A promotion resolves the revision it asserts from the commits it is
    presented, preferring them over the worktree's ``HEAD`` because a cited
    commit is the diff the promotion already measured. That preference is wrong
    for a request filed before the run's worktree advanced: the request still
    names the old commit, so the promotion and its landing carry a revision the
    run has since moved past. The head that stands when the request is driven is
    the run's own worktree ``HEAD``, so a request that names commits without
    including it is refused, naming both the commits it named and that head.

    A request naming no commit presents nothing to compare — a declared
    commitless run, or a landing group's members — and is left to the
    promotion's own guards. A run whose worktree has gone names no head, so the
    check has nothing to hold the request against and steps aside.
    """
    if request.get("kind") not in SETTLEABLE_KINDS:
        return ""
    options = request.get("options") or {}
    named = [
        str(commit).strip()
        for commit in (options.get("commits") or ())
        if str(commit).strip()
    ]
    if not named:
        return ""
    from reckon.crew import promotion_evidence, promotion_release, promotion_scope

    try:
        pointer = runs.read_pointer(str(request["run_id"]))
    except CrewError:
        return ""
    tree = promotion_release._record_worktree(pointer)
    if tree is None:
        return ""
    head = promotion_evidence._commit_canonical_id(tree, "HEAD")
    if not head:
        return ""
    presenting: set[str] = set()
    for entry in named:
        presenting.update(promotion_scope._entry_commits(tree, entry))
    if head in presenting:
        return ""
    return (
        f"the completion request names commits {', '.join(named)} but the run's "
        f"head is {head} as it stands now; a completion request lands and "
        "promotes only the run's current head, so re-file it naming "
        f"{head}"
    )


def _execute(request: Mapping[str, Any]) -> dict[str, Any] | None:
    stale_head = _refuse_a_head_the_request_does_not_name(request)
    if stale_head:
        raise CrewError(stale_head)
    run_id = str(request["run_id"])
    options = request.get("options") or {}
    if request["kind"] in SETTLEABLE_KINDS:
        try:
            pointer = runs.read_pointer(run_id)
        except CrewError:
            pointer = None
        if pointer is not None:
            settled = _carried_delivery_settlement(request, pointer)
            if settled:
                return settled
    if request["kind"] == "landing-group":
        from reckon.crew_run_commands import _complete_landing_group

        return _complete_landing_group(request)
    if request["kind"] == "command":
        return _execute_command(options)
    if request["kind"] == "complete":
        from reckon.crew import promotion

        return promotion.complete(run_id, **options)
    from reckon.crew import recovery_review_acceptance as acceptance

    try:
        pointer = runs.read_pointer(run_id)
    except CrewError:
        if runs.pointer_path(run_id).exists():
            raise
        # Promotion removes its pointer after recording the run, and a service
        # receipt can be interrupted afterwards. Recover from that record
        # without repeating the completed review operation; a run with no
        # recorded promotion is still refused, naming the run.
        recorded = _recorded_promotion(request)
        if recorded is not None:
            return recorded
        raise CrewError(
            f"no live run {run_id!r} and no recorded promotion for it"
        ) from None
    operation = (
        acceptance.accept_clean_review
        if request["kind"] == "acceptance"
        else acceptance.promote_review_run_itself
    )
    return operation(pointer, config=options.get("config"))


def _outcome_already_recorded(request: Mapping[str, Any], phase: str) -> bool:
    """Whether this attempt's outcome is already durable on its receipt.

    A promotion writes its receipt before the request is unlinked, so the
    receipt is the record a later fault must not overwrite.
    """
    receipt = _read(_receipt_path(str(request["run_id"])))
    return (
        receipt.get("request_id") == request.get("request_id")
        and receipt.get("phase") == phase
    )


def _finish(request: Mapping[str, Any], phase: str, **result: Any) -> dict[str, Any]:
    run_id = str(request["run_id"])
    receipt = {
        **request,
        **result,
        "phase": phase,
        "finished_at": _now(),
        "code_revision": request.get("code_revision", _JUDGING_CODE_REVISION),
    }
    stage_receipts.note_promotion_outcome(request, phase, result)
    with runs._pointer_lock(f"promotion-request-{run_id}"):
        runs._write_json(_receipt_path(run_id), receipt)
        _mark_pointer(receipt, phase)
        path = _request_path(run_id)
        if phase in ERRORS:
            # Failed requests stay indexed for the session obligation reader.
            runs._write_json(path, receipt)
        else:
            path.unlink(missing_ok=True)
    _record_drained(receipt)
    # A member the group released from its journal was judged on its own, not
    # promoted with the group: a receipt naming it would tell every reader it
    # landed and stamp the run's pointer with a promotion it never had.
    released = {str(member) for member in (result or {}).get("released") or ()}
    for member in (request.get("options") or {}).get("members") or ():
        member_id = str(member["pointer"]["run_id"])
        if member_id != run_id and member_id not in released:
            member_receipt = {
                **receipt,
                "run_id": member_id,
                "group_run_id": run_id,
                "session": str(member["pointer"].get("session") or ""),
                "priority_override": _override(member["pointer"]),
                "node": (member["pointer"].get("node") or {}).get("id", ""),
                "plan": str(member["pointer"].get("plan") or ""),
            }
            runs._write_json(_receipt_path(member_id), member_receipt)
            _mark_pointer(member_receipt, phase)
            _record_drained(member_receipt)
    return receipt


def _reviewed_run_id(
    request: Mapping[str, Any], *, pointers: Sequence[Mapping[str, Any]] | None = None
) -> str:
    """The run a queued review promotion reviews, or empty for any other request.

    A review run's node id carries the run it scored, so the queue can tell a
    review's own promotion from the promotion of the work being reviewed. The
    check on the node id's prefix comes first because it settles most requests
    without touching the store: only a review request pays for a lookup.
    """
    from reckon.crew.recovery_vocabulary import REVIEW_NODE_PREFIX

    node_id = str(request.get("node") or "")
    if not node_id.startswith(REVIEW_NODE_PREFIX):
        return ""
    from reckon.crew.recovery_review_delivery import _resolved_reviewed_run_id

    project = str(request.get("project") or "")
    try:
        return _resolved_reviewed_run_id(
            {"node": {"id": node_id}, "project": project},
            project,
            pointers=(
                None
                if pointers is None
                else [p for p in pointers if str(p.get("project") or "") == project]
            ),
        )
    except Exception:  # noqa: BLE001 — ordering must never stop the drain
        return ""


def _reviewed_request_runs(
    requests: Iterable[Mapping[str, Any]],
    *,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> Iterator[tuple[Mapping[str, Any], str]]:
    """Resolve a pass lazily, sharing one listing across source-node reviews.

    ``pointers`` is a reading the caller already holds, so a pass composed
    inside a fleet read does not list the fleet again. A reading answers only
    the projects it carries: a request naming a project it does not hold is
    still resolved against a listing, because one project's scoped reading must
    not narrow another project's review to the durable fallback.
    """
    from reckon.crew.recovery_vocabulary import REVIEW_NODE_PREFIX
    from reckon.crew.repair import round_node_source

    held = None if pointers is None else list(pointers)
    covered = {str(pointer.get("project") or "") for pointer in held or ()}
    listed = None
    listing_failed = False
    for request in requests:
        source = round_node_source(str(request.get("node") or ""), REVIEW_NODE_PREFIX)
        needs_population = bool(source and not source.startswith("r-"))
        population = held
        if needs_population and (
            population is None or str(request.get("project") or "") not in covered
        ):
            if listed is None:
                try:
                    listed = runs.list_live()
                except Exception:  # noqa: BLE001 — ordering must never stop the drain
                    listed, listing_failed = [], True
            population = listed
        yield (
            request,
            (
                ""
                if needs_population and listing_failed
                else _reviewed_run_id(request, pointers=population)
            ),
        )


def _request_config(request: Mapping[str, Any]) -> Mapping[str, Any]:
    """The request's resolved project config, for its critical level.

    The promotion order honours the same ``queue.critical_priority`` the
    admission pass reads, so the level is resolved from the request's own
    project rather than defaulted. A config that cannot be resolved falls back
    to the shipped default rather than ending the ordering.
    """
    try:
        from reckon.crew.queue_admission import _resolve_lane_config

        return _resolve_lane_config(request, select_local=False)
    except Exception:  # noqa: BLE001 - an unreadable config keeps the shipped level
        return {}


def _pending_requests(
    *,
    now: datetime | None = None,
    window_seconds: float = 3600.0,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Reviews, aged requests and priorities precede fair session turns.

    Each urgency class takes one request per session in turn, starting with
    the session served least in the recent window, then its oldest request.
    Taking a higher urgency class does not consume a lower class's turn in
    this snapshot. Completed promotions persist the service count across
    passes and process restarts; running requests reserve a turn too. Only
    requested rows consume simulated future turns: running rows are already
    charged, and parked rows take no slot.
    """
    moment = now or parse_utc(_now()) or datetime.now(UTC)
    pending = []
    # The reading is shared across the callers of one pass rather than one per
    # session: a fleet of sessions asks for the queue S times and the answer is
    # the same queue. Each record is this caller's own copy, because the loop
    # below writes an override onto it.
    for _path, request in _queued_request_records():
        if "priority_override" not in request:
            # Requests written without a priority snapshot still inherit
            # the run's priority while its pointer is available.
            with suppress(CrewError):
                request["priority_override"] = _override(
                    runs.read_pointer(str(request["run_id"]))
                )
        pending.append(request)
    waiting = {str(request.get("run_id") or "") for request in pending}
    review_first = {
        str(request.get("run_id") or "")
        for request, reviewed in _reviewed_request_runs(pending, pointers=pointers)
        if reviewed in waiting
    }
    served = Counter(
        str(row["session"])
        for row in _recent_drained(moment, window_seconds)
        if row.get("phase") == PROMOTED and row.get("session")
    )
    served.update(
        str(request.get("session") or "")
        for request in pending
        if request.get("phase") == RUNNING
    )
    return [
        {**request, "ordering_reason": reason}
        for request, reason in fair_queue_order_details(
            pending,
            now=moment,
            joined_at=lambda request: parse_utc(request.get("requested_at")),
            is_review=lambda request: str(request.get("run_id") or "") in review_first,
            served=served,
            consumes_turn=lambda request: request.get("phase") == REQUESTED,
            config_for=_request_config,
        )
    ]


def _defer_to_a_queued_review(
    request: Mapping[str, Any], refusal: BaseException | str
) -> bool:
    """Requeue a run refused only for a review that is itself still queued.

    The refusal is true when it is written and wrong a minute later: the review
    the run needs is in this same queue, so the promotion is waiting on the
    queue rather than on the coordinator. Writing the request back as requested
    — with the review it waits on recorded, and the inputs the verdict was taken
    on — keeps it in the drain, where the pass after the review promotes it
    without anyone re-requesting it, and never takes the verdict a second time
    while that review is still queued. A run refused for anything else, or one
    whose review is neither queued nor stored, is refused exactly as before.

    The refusal itself is passed rather than its text: an aggregated refusal
    carries the parts it was composed from, and a run refused for a failing
    suite beside a missing review must be refused, not requeued. Flattening the
    message first would hide the second reason inside one string.
    """
    from reckon.crew.promotion_checks import refusal_awaits_a_review

    if not refusal_awaits_a_review(refusal):
        return False
    run_id = str(request["run_id"])
    queued_review = next(
        (
            other
            for other, reviewed in _reviewed_request_runs(
                request
                for request in map(_request_record, _requests_dir().glob("*.json"))
                if request.get("phase") in QUEUED
            )
            if reviewed == run_id
        ),
        None,
    )
    if queued_review is None:
        return False
    review_run = str(queued_review.get("run_id") or "")
    review_phase = str(queued_review.get("phase") or "")
    with runs._pointer_lock(f"promotion-request-{run_id}"):
        current = _read(_request_path(run_id))
        if current.get("request_id") != request["request_id"]:
            # A newer request owns the run now; it decides for itself.
            return True
        parked = {
            **current,
            # The verdict was not terminal, so the request stays in the drain as
            # requested; the readiness rule parks it on the next pass without
            # launching it, because the review it waits on is still queued.
            "phase": REQUESTED,
            "waiting_reason": f"the review of this run is still queued as {review_phase}",
            "deferred_to_review": {
                "run_id": review_run,
                "request_id": queued_review.get("request_id"),
                "phase": review_phase,
            },
            "deferred_at": _now(),
            "deferred_reason": str(refusal),
            "judged_inputs": _verdict_inputs(current),
        }
        parked.pop("started_at", None)
        runs._write_json(_request_path(run_id), parked)
        stage_receipts.note_promotion_outcome(
            request, DEFERRED, {"reason": str(refusal)}
        )
        _mark_pointer(parked, REQUESTED)
    return True


def _declared_commits(result: Mapping[str, Any]) -> list[str]:
    """The commits a promotion result already carries, without reading the store."""
    promoted = result.get("promotion") or result
    record = promoted.get("record") if isinstance(promoted, Mapping) else {}
    record = record if isinstance(record, Mapping) else {}
    commits = record.get("commits") or result.get("commits") or ()
    return [str(commit) for commit in commits]


def _stored_commits(request: Mapping[str, Any], result: Mapping[str, Any]) -> list[str]:
    """The commits of a promoted run read by its identity, never by its location.

    A promotion whose ledger has retired returns the run store as the location
    it wrote, and a run file it names need not be kept in the checkout. The
    store answers for both: its rows are keyed by run, so a promoted run with no
    commit in the checkout is read without decoding a database as JSON.
    """
    run_id = str(result.get("run_id") or request.get("run_id") or "")
    project = str(result.get("project") or request.get("project") or "")
    if not run_id or not project:
        return []
    try:
        from reckon import run_store

        rows = run_store.stored_run_rows(project, run_ids=[run_id]) or ()
    except Exception:  # noqa: BLE001 - a stored read never fails a promoted run
        return []
    for row in rows:
        if isinstance(row, Mapping) and str(row.get("run_id") or "") == run_id:
            return [str(commit) for commit in row.get("commits") or ()]
    return []


def _location_commits(result: Mapping[str, Any]) -> list[str]:
    """Commits from a run document the promotion names as its write location.

    Only a run file is a document. A retired ledger names the store, a
    database, and a checkout may no longer keep the file at all, so a location
    that does not decode as one object is answered as no commit rather than
    failing the request.
    """
    location = str((result.get("ledger") or {}).get("path") or "")
    if not location:
        return []
    try:
        document = json.loads(Path(location).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    if not isinstance(document, Mapping):
        return []
    return [str(commit) for commit in document.get("commits") or ()]


def _promoted_commits(
    request: Mapping[str, Any], result: Mapping[str, Any]
) -> list[str]:
    """A promoted run's commits, from wherever its record is held."""
    commits = _declared_commits(result)
    if commits:
        return commits
    commits = _stored_commits(request, result)
    if commits:
        return commits
    return _location_commits(result)


def _raising_site(exc: BaseException) -> str:
    """The module, function and line that raised, so a failure names its step."""
    trace = exc.__traceback__
    if trace is None:
        return ""
    while trace.tb_next is not None:
        trace = trace.tb_next
    frame = trace.tb_frame
    module = str(frame.f_globals.get("__name__") or "")
    function = frame.f_code.co_name
    return f"{module}:{function}:{trace.tb_lineno}"


def _failure_text(exc: BaseException) -> str:
    """A stored error carrying the message beside the site that raised it."""
    site = _raising_site(exc)
    text = f"{type(exc).__name__}: {exc}"
    return f"{text} (raised at {site})" if site else text


def _layer_identity() -> tuple[tuple[str, tuple[int, ...] | None], ...]:
    """The identity of every layer the width can be read from.

    Each layer carries the same stat identity every memoised parse in the
    process uses, rather than a field list kept here, so the width's key follows
    a file exactly as the layer parse beneath it does.
    """
    from reckon import flight

    identity: list[tuple[str, tuple[int, ...] | None]] = []
    for path in (
        flight.shipped_defaults_path(),
        flight.host_config_path(),
        flight.model_catalogue_path(),
    ):
        try:
            signature: tuple[int, ...] | None = file_memo.file_signature(path)
        except OSError:
            signature = None
        identity.append((str(path), signature))
    return tuple(identity)


#: The width the last readable configuration resolved, in the memo's own
#: container so it is bounded, locked and cleared with every other cache.
_last_width = file_memo.bounded_map("promotion_width_last", limit=1)


def service_width() -> int:
    """The lander's width, reread from the flight configuration every pass.

    The running service calls this on every tick, so a changed
    ``promotion.width`` applies at the next pass without restarting the
    process. The resolved value is kept in the process's shared memo, under the
    identity of the layers it was read from, so a pass over an unchanged
    configuration pays a stat per layer instead of building a configuration it
    will discard, and a cold memo — every cache the process holds is cleared
    together — reads the configuration again. A pass whose configuration cannot
    be read keeps the width the last readable one resolved, which is what the
    lander was already running at, and only a successful read is remembered so
    the next pass tries again.
    """
    from reckon.crew.resumption import SERVICE_PROMOTION_WIDTH, _promotion_settings

    def compute() -> int:
        from reckon import flight

        config = flight.resolve().config
        return _promotion_settings(config, default_width=SERVICE_PROMOTION_WIDTH)[0]

    try:
        width = file_memo.memoized_key("promotion_width", _layer_identity(), compute)
    except Exception:  # noqa: BLE001 - an unreadable config is not a width of 0
        last = _last_width.get("width")
        return SERVICE_PROMOTION_WIDTH if last is None else int(last)
    _last_width.put("width", width)
    return width


def _request_lands(request: Mapping[str, Any]) -> bool:
    """Whether a request lands a head, which measures it on a partition first."""
    if request.get("kind") == "landing-group":
        return True
    return bool((request.get("options") or {}).get("land"))


def _starts_while_draining(
    request: Mapping[str, Any], *, landing_in_flight: bool
) -> bool:
    """Whether a draining service still starts this request.

    A review promotion stores a record and submits no job, so it never holds
    the drain. An acceptance replays a gate, which is bounded and shorter than
    a landing's measurement, so it starts only while a landing already holds
    the drain open. A landing waits for the replacement.
    """
    if _request_lands(request):
        return False
    if request.get("kind") == "review-self":
        return True
    return landing_in_flight


class PromotionService:
    """Drain requested promotions at a bounded fleet-wide width.

    Slots and requests use renewable cross-host leases. An in-process claim is
    also needed because a lease reattaches when its holder has the same PID.
    The admission loop owns this instance; a tick starts work and never joins
    it. Tests and a manual service pass can explicitly settle the work.

    A service that replaces its process image must first stop starting work and
    let the work already running finish, because the replacement ends the
    threads it started. ``begin_drain`` refuses every later tick and
    ``wait_for_in_flight`` waits for the promotions this instance started.
    """

    def __init__(
        self,
        *,
        width: int = 2,
        width_source: Callable[[], int] | None = None,
        execute: Callable[[Mapping[str, Any]], dict[str, Any] | None] | None = None,
        code_stamp: Callable[[], str] | None = None,
    ) -> None:
        self.width = max(1, int(width))
        self.width_source = width_source
        self.execute = execute or _execute
        self.code_stamp = code_stamp
        self._threads: list[threading.Thread] = []
        # The monotonic start of each promotion still running, by run id,
        # published so a supervisor restart waits for them to finish.
        self._work_started: dict[str, float] = {}
        self._landings: set[str] = set()
        self._work_lock = threading.Lock()
        self._tick_lock = threading.Lock()
        self._draining = False
        self._refill_wakeup = threading.Event()
        self._refill_stop = threading.Event()
        self._refill_thread: threading.Thread | None = None
        self._refill_armed_stamp: str | None = None

    def start_refill(self) -> None:
        """Start the thread that takes the next request as soon as a slot frees.

        An admission pass runs every 60 to 80 seconds, and longer under load,
        while one promotion holds its slot for minutes. A queue refilled only by
        the pass leaves a freed slot empty for the rest of that interval, so the
        drain is driven by the promotions themselves. ``crew admit --once`` and
        a test that drives single passes explicitly start nothing here.
        """
        if self._refill_thread is not None and self._refill_thread.is_alive():
            return
        self._refill_armed_stamp = (
            None if self.code_stamp is None else self.code_stamp()
        )
        self._refill_stop.clear()
        self._refill_thread = threading.Thread(
            target=self._refill,
            name="promotion-refill",
            daemon=True,
        )
        self._refill_thread.start()

    def stop_refill(self) -> None:
        """Stop taking new requests; work already running still finishes."""
        self._refill_stop.set()
        self._refill_wakeup.set()
        thread = self._refill_thread
        if thread is not None:
            thread.join(5.0)
        self._refill_thread = None

    def wake(self) -> None:
        """A slot has freed or a request has been queued: refill without a pass."""
        self._refill_wakeup.set()

    def _code_moved(self) -> bool:
        """Whether the checkout's code has moved past the image this runs.

        A replacement image ends this process's threads, so a request started
        here would be cut off mid-promotion by that replacement. An unreadable
        stamp is not evidence of a move, and must never stop the drain.
        """
        if self.code_stamp is None:
            return False
        try:
            return self.code_stamp() != self._refill_armed_stamp
        except Exception:  # noqa: BLE001 - an unreadable stamp is not a move
            return False

    def _refill(self) -> None:
        """Read the queue and start what fits, on its own clock.

        One failure is recorded and the loop carries on: a queue that could not
        be read this second, or a promotion that raised while starting, must not
        end the only thread that refills a freed slot for the rest of the
        service's life.
        """
        while not self._refill_stop.is_set():
            self._refill_wakeup.wait(REFILL_POLL_SECONDS)
            self._refill_wakeup.clear()
            if self._refill_stop.is_set() or self._draining:
                return
            try:
                if self._code_moved():
                    # Hand the replacement to the admission loop: it waits for
                    # the promotions in flight and re-executes the image.
                    self.begin_drain()
                    return
                self.tick()
            except Exception:  # one failed refill must not stop the drain
                _LOGGER.exception("promotion refill failed; the next tick retries")

    def begin_drain(self) -> None:
        """Start no further promotion; work already running still finishes.

        The decision is taken under the tick lock, so it cannot land between a
        tick reading the queue and that tick starting a promotion: this call
        returns only once no tick is in flight, and every tick after it refuses.
        """
        with self._tick_lock:
            self._draining = True
        self._refill_wakeup.set()

    def in_flight(self) -> bool:
        """Whether a promotion this instance started is still running."""
        with self._tick_lock:
            return any(thread.is_alive() for thread in self._threads)

    def live_count(self) -> int:
        """How many promotions this instance started are still running.

        The admission row reports it beside the resident set, because the load
        under which a pass ends over its bound is the load landings put on it: a
        reading with nothing landing says something different from the same
        reading taken with three landings in flight.
        """
        with self._tick_lock:
            return sum(1 for thread in self._threads if thread.is_alive())

    def wait_for_in_flight(self, timeout: float | None = None) -> list[str]:
        """Wait for this instance's promotions, returning those still running.

        A timeout is never used by the reload path: cutting a promotion off is
        the outcome the drain exists to prevent. It is offered so a caller that
        is not replacing the process can bound its own wait.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        still_running: list[str] = []
        # Read under the tick lock: a tick that was in flight when the drain was
        # decided has appended its threads before this snapshot is taken, and no
        # later tick can append one.
        with self._tick_lock:
            in_flight = list(self._threads)
        for thread in in_flight:
            thread.join(
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
            if thread.is_alive():
                still_running.append(thread.name)
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        return still_running

    def _current_width(self) -> int:
        """The width this pass runs at, read again on every pass.

        The width is configuration, and a host that lowers or raises it while
        the service runs expects the change at the next pass rather than at the
        next reload. A source that raises leaves the width as it was, because a
        configuration read that failed is not a reason to stop landing.
        """
        if self.width_source is None:
            return self.width
        try:
            return max(1, int(self.width_source()))
        except Exception:  # noqa: BLE001 - keep the last readable width
            return self.width

    def _claim(self, name: str) -> HostLease | None:
        return claim_promotion_lease(name)

    @staticmethod
    def _release(lease: HostLease) -> None:
        release_promotion_lease(lease)

    def tick(self) -> list[str]:
        """Start available requests without waiting for any promotion.

        Requests are taken in the order :func:`_pending_requests` gives, so a
        review starts ahead of the run it reviews when both are waiting.

        Two callers tick this instance — the admission pass and the refill
        thread — so a tick holds ``_tick_lock`` for its whole body. A drain
        decision taken between two ticks would otherwise be made while a tick
        was half done, and that tick would start a promotion after the reload
        had already been decided, and after the set of threads the reload waits
        for had been read.
        """
        with self._tick_lock:
            return self._tick_locked()

    def _tick_locked(self) -> list[str]:
        """One tick, with the drain decision serialised against it."""
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        # A draining service waits for its in-flight promotions before it is
        # replaced, which can take as long as a landing's measurement. It goes
        # on starting the work that cannot extend that wait for long: a review
        # promotion always, and an acceptance while a landing still holds the
        # drain open. A new landing waits for the replacement.
        draining = self._draining
        landing_in_flight = draining and self._landing_in_flight()
        # The scan reads every request in the directory, settled ones included,
        # every refill tick. It is decoded once per version of each file and
        # read inside a read-only region, so the tick takes a view of each
        # record rather than a deep copy. Nothing is written inside the region:
        # the requests owed a retry are collected and retried after it closes.
        rejudge: list[str] = []
        retry: list[Path] = []
        moved: list[Path] = []
        retire: list[Path] = []
        with file_memo.read_only_region():
            for path in _requests_dir().glob("*.json"):
                request = _request_record(path)
                if _dissolved_group(request):
                    # A dissolved group already released every member to be
                    # judged alone, and the lander files each member's own
                    # request. Re-judging the group's record would replace it
                    # with a bare request carrying neither the member's kind
                    # nor its options, which no promotion path can execute.
                    continue
                if _settled_past_retention(request, path):
                    retire.append(path)
                elif _delivery_hold_reason(
                    str(request.get("run_id") or ""), request.get("options") or {}
                ):
                    # A request on a held run is not refiled, rejudged or
                    # retried: each of those writes a new attempt against a
                    # delivery the coordinator has deferred, and the hold is
                    # what the next pass reads.
                    continue
                elif _refusal_uses_replaced_code(request):
                    rejudge.append(str(request["run_id"]))
                elif _retry_owed_by_service(request):
                    retry.append(path)
                elif request.get("judged_inputs"):
                    moved.append(path)
        retire_settled_requests(retire[:SETTLED_RETIREMENTS_PER_TICK])
        for run_id in rejudge:
            try:
                request_promotion(run_id)
            except CrewError as exc:
                _LOGGER.warning("could not rejudge promotion: %s", exc)
        rejudged = set(rejudge)
        for path in moved:
            request = _request_record(path)
            run_id = str(request.get("run_id") or "")
            if not run_id or run_id in rejudged or not _judged_inputs_moved(request):
                continue
            try:
                request_promotion(
                    run_id,
                    kind=str(request.get("kind") or "complete"),
                    options=request.get("options") or {},
                    retry=True,
                )
            except CrewError as exc:
                _LOGGER.warning("could not rejudge a verdict on moved inputs: %s", exc)
        for path in retry:
            request = _request_record(path)
            try:
                request_promotion(
                    str(request["run_id"]),
                    kind=str(request.get("kind") or "complete"),
                    options=request.get("options") or {},
                    retry=True,
                )
            except CrewError as exc:
                _LOGGER.warning("could not retry a locked-store promotion: %s", exc)
        pending = _pending_requests()
        parked = [request for request in pending if request.get("phase") == WAITING]
        for request in parked:
            waiting, reason = _request_waits(request)
            _mark_readiness(request, waiting=waiting, reason=reason)
        if parked:
            # Newly ready requests consume fair session turns before admission.
            pending = _pending_requests()
        launched: list[str] = []
        width = self._current_width()
        for request in pending:
            if request.get("phase") == WAITING:
                continue
            if draining and not _starts_while_draining(
                request, landing_in_flight=landing_in_flight
            ):
                continue
            waiting, reason = _request_waits(request)
            if waiting:
                # Nothing is owed here yet, so this request takes no slot and
                # the loop carries on to the ones behind it.
                _mark_readiness(request, waiting=True, reason=reason)
                continue
            slot = next(
                (
                    lease
                    for number in range(width)
                    if (lease := self._claim(f"promotion-slot-{number}")) is not None
                ),
                None,
            )
            if slot is None:
                break
            owner = self._claim(f"promotion-request-owner-{request['run_id']}")
            if owner is None:
                self._release(slot)
                continue
            branch = None
            members = (request.get("options") or {}).get("members") or ()
            repository = ""
            if request.get("kind") == "landing-group" and members:
                repository = str(members[0]["pointer"]["repo"])
            elif (request.get("options") or {}).get("land"):
                with suppress(CrewError):
                    repository = str(
                        runs.read_pointer(str(request["run_id"])).get("repo") or ""
                    )
            if repository:
                identity = hashlib.sha256(repository.encode()).hexdigest()
                branch = self._claim(f"promotion-branch-{identity}")
                if branch is None:
                    self._release(owner)
                    self._release(slot)
                    continue
                if request.get("kind") != "landing-group":
                    # A group excludes new individual landings. Individuals
                    # prepare together and serialize only their branch writes.
                    self._release(branch)
                    branch = None
            thread = threading.Thread(
                target=Context().run,
                args=(self._run, request, owner, *([branch] if branch else []), slot),
                name=f"promotion-request-{request['run_id']}",
                daemon=True,
            )
            self._threads.append(thread)
            self._work_began(str(request["run_id"]), lands=_request_lands(request))
            thread.start()
            launched.append(str(request["run_id"]))
        return launched

    def _run(self, request: Mapping[str, Any], *leases: HostLease) -> None:
        from reckon.crew.promotion import _PromotionLeaseRenewer

        renewers = [_PromotionLeaseRenewer(lease) for lease in leases]
        for renewer in renewers:
            renewer.start()
        preparation_released = False

        def release_preparation() -> None:
            nonlocal preparation_released
            if preparation_released:
                return
            preparation_released = True
            renewers[-1].stop()
            self._release(leases[-1])
            self.wake()

        token = PREPARATION_DONE.set(release_preparation)
        stage = "preparation"
        stage_began = time.monotonic()
        stage_seconds: dict[str, float] = {}

        def mark_stage(name: str) -> None:
            nonlocal stage, stage_began
            now = time.monotonic()
            stage_seconds[stage] = stage_seconds.get(stage, 0.0) + now - stage_began
            stage, stage_began = name, now

        stage_token = PROMOTION_STAGE.set(mark_stage)
        result: Mapping[str, Any] | None = None
        try:
            run_id = str(request["run_id"])
            with runs._pointer_lock(f"promotion-request-{run_id}"):
                current = _read(_request_path(run_id))
                receipt = _read(_receipt_path(run_id))
                if (
                    receipt.get("request_id") == request["request_id"]
                    and receipt.get("phase") == PROMOTED
                ):
                    _request_path(run_id).unlink(missing_ok=True)
                    _forget_request_scans()
                    return
                if (
                    current.get("request_id") != request["request_id"]
                    or current.get("phase") not in QUEUED
                ):
                    return
                if attempt_owned_elsewhere(current):
                    # A service draining for a reload keeps running the
                    # promotions it started, so a running request whose owner
                    # is still alive is that attempt in progress, not one a
                    # dead process left behind; starting it again here ran two
                    # measures of one run at once and reset its start time.
                    return
                request = {
                    **current,
                    "attempt_id": uuid4().hex,
                    "attempt_host": local_host(),
                    "attempt_pid": os.getpid(),
                    "phase": RUNNING,
                    "started_at": _now(),
                    "checked_at": _now(),
                    "code_revision": _JUDGING_CODE_REVISION,
                    "waiting_reason": "",
                    "stage_seconds": stage_seconds,
                }
                runs._write_json(_request_path(run_id), request)
                stage_receipts.record_stage(
                    run_id,
                    "promotion_attempt",
                    at=request["started_at"],
                    attempt=request["attempt_id"],
                )
                _mark_pointer(request, RUNNING)
            from reckon.crew.promotion_scope import _branch_write_scope

            with _branch_write_scope():
                result = self.execute(request)
            mark_stage("finished")
            if result is None:
                _finish(request, DEFERRED, result=None)
                return
            if result.get("held"):
                # A forced completion met a hold that was taken after this
                # attempt read the queue. It is refused without writing a
                # refusal receipt, which would raise the run's failure duties
                # and move the phase an acknowledgement records: the request is
                # parked instead, and the next pass finds it released or still
                # held by the run's own record.
                _mark_readiness(
                    request,
                    waiting=True,
                    reason=str(result.get("reason") or "the delivery is held"),
                )
                return
            if result.get("waiting"):
                # The reviewer is still writing the record: park the request
                # rather than refusing a run that is not finished.
                stage_receipts.note_promotion_outcome(request, WAITING, result)
                _mark_readiness(
                    request, waiting=True, reason=str(result.get("reason") or "")
                )
                return
            if (
                result.get("accepted") is False
                or result.get("promoted") is False
                or result.get("ok") is False
            ):
                reason = str(
                    result.get("reason")
                    or result.get("error")
                    or result.get("detail")
                    or "promotion refused"
                )
                if _defer_to_a_queued_review(request, reason):
                    return
                if _raise_or_park(request, reason, result):
                    return
                primary = _conflict_primary(result, None)
                _finish(
                    request,
                    REFUSED,
                    ok=False,
                    error=reason,
                    result=result,
                    judged_inputs=_verdict_inputs(
                        request,
                        primary=primary,
                        include_primary=primary is not None,
                    ),
                )
                return
            committed = _promoted_commits(request, result)
            _finish(request, PROMOTED, result=result, commits=committed)
        except Exception as exc:  # noqa: BLE001 - retain every run's own failure
            request = {**request, "stage_seconds": stage_seconds}
            if _outcome_already_recorded(request, PROMOTED):
                # The promotion's outcome is durable already, so a fault while
                # the request is closed cannot change what it recorded.
                _request_path(str(request["run_id"])).unlink(missing_ok=True)
                _forget_request_scans()
                return
            mark_stage("failed")
            phase = REFUSED if isinstance(exc, CrewError) else FAILED
            if isinstance(exc, CrewError) and _defer_to_a_queued_review(request, exc):
                return
            if _store_lock_outlasted_the_bound(exc):
                # The lane is busy, not the delivery broken: record the debt
                # so the obligation names the lock and the next pass retries.
                _finish(
                    request,
                    FAILED,
                    ok=False,
                    error=_failure_text(exc),
                    retry_owed=STORE_LOCKED_RETRY,
                )
                return
            if _raise_or_park(request, _failure_text(exc)):
                return
            primary = _conflict_primary(None, exc)
            _finish(
                request,
                phase,
                ok=False,
                error=_failure_text(exc),
                judged_inputs=_verdict_inputs(
                    request,
                    primary=primary,
                    include_primary=primary is not None,
                ),
            )
        finally:
            PREPARATION_DONE.reset(token)
            PROMOTION_STAGE.reset(stage_token)
            for index in reversed(range(len(leases))):
                if preparation_released and index == len(leases) - 1:
                    continue
                renewers[index].stop()
                self._release(leases[index])
            # A promotion commits on the project's primary branch, so the pass
            # that made the commit publishes it before it ends. This runs on
            # every outcome — a pass that refused after committing owes the
            # same push — and also retries what an earlier pass could not send.
            with suppress(Exception):
                publish_primary(str(request.get("project") or ""))
            self._work_ended(str(request.get("run_id") or ""))
            # The slot that just freed takes the next waiting request now,
            # not when the admission pass next comes round.
            self.wake()

    def _work_began(self, run_id: str, *, lands: bool = False) -> None:
        with self._work_lock:
            self._work_started[run_id] = time.monotonic()
            if lands:
                self._landings.add(run_id)
            self._publish_work_locked()

    def _work_ended(self, run_id: str) -> None:
        with self._work_lock:
            self._work_started.pop(run_id, None)
            self._landings.discard(run_id)
            self._publish_work_locked()

    def _landing_in_flight(self) -> bool:
        with self._work_lock:
            return bool(self._landings)

    def _publish_work_locked(self) -> None:
        from reckon.crew.fleet_supervisor import publish_service_work

        with suppress(OSError):
            publish_service_work(list(self._work_started.values()))

    def settle(self, timeout: float = 300.0) -> None:
        """Wait within an explicit budget for work this instance started."""
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))


def _landing_checkout(project: str) -> str:
    """The checkout a project's promoted heads land in, or "" when unknown.

    A refusal's request records the project and never a checkout, so a reader
    asking whether the run's delivered head is on the primary branch has no
    repository to ask about unless it resolves one. The project's registered
    mount is the authority for "the branch its landed heads move", so its
    resolution failure is an unknown checkout rather than an error: the caller
    fails closed and reads the landing as unverified.
    """
    if not project:
        return ""
    from reckon.crew import merge

    try:
        return str(merge.project_repository(project))
    except (OSError, ValueError, merge.MergeError):
        return ""


#: The phases in which a run's worker is alive and producing, so a refusal
#: recorded against an earlier attempt no longer names work anyone owes.
WORKING_RUN_PHASES = frozenset({"starting", "working"})


def _run_moved_past_work(run_id: str, project: str) -> str:
    """Why a refused run has moved past the refusal, read from its pointer.

    Two facts an earlier refusal cannot outlive are read here, because the
    ledger row that would answer them is exactly what the caller found absent.
    A run whose delivered head the primary branch reaches has landed, whatever
    the request still says, and a run whose worker is live is working again, so
    the refusal belongs to an attempt the run has left. The head is resolved the
    way promotion resolves it, so a run and its promotion cannot disagree about
    which revision landed.

    Both readings fail closed: a head no checkout can be asked about, or a
    liveness probe answering "unknown", settles nothing and the refusal stands
    for the coordinator.
    """
    try:
        pointer = runs.read_pointer(run_id)
    except (CrewError, OSError, ValueError):
        return ""
    if not isinstance(pointer, Mapping) or not pointer:
        return ""
    if (
        str(pointer.get("phase") or "") in WORKING_RUN_PHASES
        and runs.record_process_alive(pointer) is True
    ):
        return "working"
    head = ""
    try:
        from reckon.crew.promotion_records import _run_head

        head = str(_run_head(pointer) or "").strip()
    except (OSError, ValueError, CrewError):
        head = ""
    checkout = _landing_checkout(project)
    if not head or not checkout:
        return ""
    from pathlib import Path

    from reckon.crew.recovery_classification import _head_on_primary_branch

    if _head_on_primary_branch(Path(checkout), head, time.time()) is True:
        return "landed"
    return ""


def _settled_state(request: Mapping[str, Any]) -> str:
    """Why a request's run no longer needs the duty, or "" while it does.

    A refusal is the coordinator's to answer only while the run it concerns is
    still waiting for one. A run promoted, landed or discarded has arrived where
    the refusal was asking it to go, and a run whose pointer has gone can no
    longer be promoted at all, so in each of those cases the next command the
    duty carries can only fail. The discard marker is read first because it is
    written before the pointer goes, then the ledger row, because a run that
    landed and whose pointer has since gone has still landed; a run that kept
    its pointer is then read from that pointer, so a head the primary branch
    already carries and a worker still producing both settle the refusal; only a
    run with none of these and no pointer is gone.
    """
    run_id = str(request.get("run_id") or "")
    if not run_id:
        return ""
    from reckon.crew import promotion

    try:
        if promotion.discard_recorded(run_id):
            return "discarded"
    except OSError:
        pass
    try:
        landed = runs._promoted_record_project(
            run_id, str(request.get("project") or "")
        )
    except (OSError, ValueError, CrewError):
        landed = None
    if landed:
        from reckon.crew.recovery_classification import _promoted_awaiting_merge

        record = {**request, "project": landed}
        if not (record.get("worktree") or record.get("repo")):
            # A request names its project but never a checkout, so the ancestry
            # question would be asked of nothing and every landed run would read
            # as promoted. The checkout a promoted head lands in answers it.
            record["repo"] = _landing_checkout(landed)
        return (
            "promoted"
            if _promoted_awaiting_merge(record, moment=time.time())
            else "landed"
        )
    if not runs.pointer_path(run_id).exists():
        return "gone"
    return _run_moved_past_work(run_id, str(request.get("project") or ""))


# How long an attempt owned by a process on another host is presumed alive.
FOREIGN_ATTEMPT_SECONDS = 6 * 3600


def attempt_owned_elsewhere(request: Mapping[str, Any]) -> bool:
    """Whether a running request's attempt belongs to another live process.

    The admission service reloads by starting a new process while the old one
    drains, and the old one finishes every promotion it started. A request
    still reading ``promotion-running`` whose recorded owner is a different
    process on this host that is still alive is therefore an attempt in
    progress. An attempt whose owner has exited, or that names no owner, was
    left behind and is free to start again. An owner on another host cannot be
    checked from here, so it is treated as alive until
    :data:`FOREIGN_ATTEMPT_SECONDS` after the attempt started, which bounds the
    wait if that host's process died with the attempt.
    """
    if request.get("phase") != RUNNING:
        return False
    pid = request.get("attempt_pid")
    host = str(request.get("attempt_host") or "")
    if not pid or not host:
        return False
    if host != local_host():
        started = parse_utc(str(request.get("started_at") or ""))
        if started is None:
            return False
        return time.time() - started.timestamp() < FOREIGN_ATTEMPT_SECONDS
    if int(pid) == os.getpid():
        return False
    from reckon.crew.process_liveness import process_alive

    return process_alive(pid) is True


# How long a settled request stays among the live requests before the service
# retires it. Settling keeps a refusal readable in place, and every reader of
# the queue scans the live directory, so without retirement that directory grows
# by every refusal the fleet has ever settled. Measured on 5 December: 2,108
# settled requests against 30 open ones, and the station's queue report spent
# about a third of its time stating them.
SETTLED_RETENTION_SECONDS = 24 * 3600

# Retirements one tick performs, so a large backlog drains over several ticks
# rather than lengthening one.
SETTLED_RETIREMENTS_PER_TICK = 500


def _settled_archive_dir() -> Path:
    """Where retired settled requests are kept, outside the live scan."""
    return _requests_dir() / "settled"


def _settled_past_retention(
    request: Mapping[str, Any], path: Path, *, now: float | None = None
) -> bool:
    """Whether a settled request has stood long enough to be retired.

    The age is read from the request's own settlement time, or from the file
    when an older settlement recorded none. Every other phase is live.
    """
    if request.get("phase") != SETTLED:
        return False
    moment = time.time() if now is None else now
    settled_at = parse_utc(str(request.get("settled_at") or ""))
    if settled_at is not None:
        age = moment - settled_at.timestamp()
    else:
        try:
            age = moment - path.stat().st_mtime
        except OSError:
            return False
    return age >= SETTLED_RETENTION_SECONDS


def retire_settled_requests(paths: Iterable[Path]) -> list[str]:
    """Move settled requests out of the live directory into the archive.

    Each move happens under the run's request lock and only while the file
    still reads as settled, so a request a coordinator filed again for the same
    run in the meantime stays live. The archived file keeps its name, so a
    settled refusal stays readable where an operator would look for it.
    """
    retired: list[str] = []
    archive = _settled_archive_dir()
    for path in paths:
        run_id = path.stem
        try:
            with runs._pointer_lock(f"promotion-request-{run_id}"):
                current = _read(path)
                if current.get("phase") != SETTLED:
                    continue
                archive.mkdir(parents=True, exist_ok=True)
                os.replace(path, archive / path.name)
        except (OSError, ValueError, CrewError) as exc:
            _LOGGER.warning("could not retire settled request %s: %s", path, exc)
            continue
        retired.append(run_id)
    if retired:
        _forget_request_scans()
    return retired


def _settle(request: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """Record a refusal as settled in place, keeping everything it carried.

    The request file is rewritten rather than removed: the refusal's reason, the
    attempt it belongs to and the run it named stay readable, and every reader
    that projects a duty skips a phase outside :data:`ERRORS` without any second
    store to reconcile. A request another drain has since moved on is left to
    that drain.
    """
    run_id = str(request["run_id"])
    settled = {
        **dict(request),
        "phase": SETTLED,
        "settled": reason,
        "settled_at": _now(),
    }
    with runs._pointer_lock(f"promotion-request-{run_id}"):
        # The guard's read is identity-verified like every memoised decode, so it
        # reports the file as it stands now without decoding a version this
        # process already holds.
        current = _request_record(_request_path(run_id))
        if current.get("request_id") != request.get("request_id"):
            return {}
        runs._write_json(_request_path(run_id), settled)
    _forget_request_scans()
    stage_receipts.record_stage(
        run_id, "promotion_settled", at=settled["settled_at"], outcome=reason
    )
    return settled


def settle_requests_for(run_id: str, *, settled_as: str = "promoted") -> list[str]:
    """Settle every request still open for a run another path has finished.

    A promotion that succeeds in the caller's own process already answers the
    queued request for that run, and a discard or a landing answers it too. What
    is left behind is a request the drain would promote again or refuse for a
    reason that no longer applies, so it is settled here instead of being left
    to raise a duty. Only requests for this one run are touched.
    """
    settled: list[str] = []
    for path in _requests_dir().glob("*.json"):
        request = dict(_request_record(path))
        if str(request.get("run_id") or "") != run_id:
            continue
        if request.get("phase") == SETTLED:
            continue
        if _settle(request, settled_as):
            settled.append(run_id)
    return settled


def failure_obligations(
    project: str,
    session: str,
    *,
    now: datetime | None = None,
    index: RequestIndex | None = None,
) -> list[dict[str, Any]]:
    """Project failures and overdue waits into the owning session's duties.

    A waiting request takes no promotion slot, but after half an hour its
    owner needs its condition and last observation. Rechecking never resets
    the age, which is measured from the original request.

    ``index`` is the publish's own reading of the directory: a publish serving
    many sessions derives one and passes it to each, so every changed request
    is decoded once for the publish rather than once per session. A caller
    without one reads an index here, from the decode this process already
    holds for every request whose file has not changed.
    """
    items: list[dict[str, Any]] = []
    moment = now or datetime.now(UTC)
    source = request_index() if index is None else index
    for path, request in source.for_owner(project, session):
        waiting = request.get("phase") == WAITING
        if request.get("phase") not in ERRORS and not waiting:
            continue
        settled = _settled_state(request)
        if settled:
            # The run has arrived where the refusal asked it to go, or can no
            # longer go anywhere: the request is settled here rather than
            # raising a duty whose next command cannot apply.
            if _settle(request, settled):
                source.note_settled(path)
            continue
        if waiting:
            age = _waited_seconds(request.get("requested_at"), moment.isoformat())
            if age is None or age <= WAITING_OBLIGATION_SECONDS:
                continue
            checked_at = str(request.get("checked_at") or "unknown")
            items.append(
                {
                    "kind": WAITING,
                    "run_id": request["run_id"],
                    "node": request.get("node", ""),
                    "plan": request.get("plan", ""),
                    "age_seconds": int(age),
                    "checked_at": checked_at,
                    "reason": f"{request.get('waiting_reason') or 'promotion is waiting'}; last checked {checked_at}",
                    "next_command": _replay_command(
                        request,
                        default_gate="not-run",
                        outcome=str(
                            request.get("waiting_reason")
                            or "the promotion is still waiting"
                        ),
                    ),
                }
            )
            continue
        retry_owed = request.get("retry_owed") == STORE_LOCKED_RETRY
        items.append(
            {
                "kind": "promotion-failed",
                "run_id": request["run_id"],
                "node": request.get("node", ""),
                "plan": request.get("plan", ""),
                "age_seconds": max(
                    0,
                    int(
                        (
                            moment - (parse_utc(request.get("finished_at")) or moment)
                        ).total_seconds()
                    ),
                ),
                "reason": STORE_LOCKED_OBLIGATION
                if retry_owed
                else str(request.get("error") or "promotion refused"),
                "next_command": _replay_command(
                    request,
                    default_gate="passed",
                    outcome=str(request.get("error") or "promotion refused"),
                ),
            }
        )
    return items


UNPUBLISHED_COMMITS_KIND = "service-commit-unpushed"
_UNPUBLISHED_DIR = "unpublished-commits"
_PUBLISH_LOCK = threading.Lock()


def _unpublished_path(project: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", project)
    return runs.crew_home() / _UNPUBLISHED_DIR / f"{safe}.json"


def unpublished_record(project: str) -> dict[str, Any]:
    """The commits one project's last publication could not push, if any."""
    if not project:
        return {}
    try:
        document = json.loads(_unpublished_path(project).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return document if isinstance(document, dict) else {}


def _commits_ahead(checkout: Path, branch: str, head: str) -> list[str]:
    """The commits ``head`` carries that the checkout's ``origin/<branch>`` lacks.

    The remote-tracking ref is the last head a fetch or push recorded, so this
    reads a local ref and needs no network — which is what makes it usable in
    the pass that has just failed to reach the remote. An empty list means the
    checkout already carries the remote's branch, so a pass with nothing owed
    spends no push on it. A checkout whose remote branch was never recorded
    names the head alone, because what is owed is the head rather than a
    guessed range.
    """
    from reckon.crew import merge

    remote_head = merge._run(
        checkout, "rev-parse", "--verify", "--quiet", f"origin/{branch}"
    ).stdout.strip()
    if not remote_head:
        return [head]
    if remote_head == head:
        return []
    listing = merge._run(checkout, "rev-list", f"{remote_head}..{head}")
    return [line.strip() for line in listing.stdout.splitlines() if line.strip()]


def publish_primary(
    project: str, *, checkout: Path | None = None, now: datetime | None = None
) -> dict[str, Any]:
    """Push the project's primary branch, recording what could not be published.

    A reckon service commits on the project's primary branch so every other
    clone reads what it recorded; a commit held only in one checkout is
    invisible to each of them. Called at the end of every promotion pass, so a
    commit this pass made and one an earlier pass could not publish are both
    offered to the remote in the same pass. A push that fails leaves a record
    naming the commits and the error, which the next pass clears once a push
    succeeds. Never raises: publication cannot change a promotion's outcome.
    """
    from reckon.crew import merge

    moment = now or datetime.now(UTC)
    try:
        repository = (
            Path(checkout)
            if checkout is not None
            else merge.project_repository(project)
        )
        branch = merge._current_branch(repository)
        head = merge._rev_parse(repository, branch)
        remotes = merge._run(repository, "remote").stdout.split()
    except (merge.MergeError, CrewError, OSError):
        # A project another checkout publishes, or one whose checkout is
        # detached, has no branch here for this pass to move.
        return {"project": project, "pushed": False, "reason": "no checkout"}
    if "origin" not in remotes:
        # A checkout with no remote has nowhere to publish, and raising a duty
        # for it would ask an operator to push to a remote the project does
        # not have.
        return {"project": project, "pushed": False, "reason": "no origin"}
    with _PUBLISH_LOCK:
        commits = [head]
        try:
            commits = _commits_ahead(repository, branch, head)
            remote_head = merge._push_and_confirm(repository, "origin", head, branch)
        except (merge.MergeError, merge._PushError, OSError) as exc:
            detail = getattr(exc, "detail", None) or str(exc)
            record = {
                "project": project,
                "checkout": str(repository),
                "branch": branch,
                "remote": "origin",
                "head": head,
                "commits": commits,
                "error": detail,
                "at": moment.isoformat(),
            }
            runs._write_json(_unpublished_path(project), record)
            return {"project": project, "pushed": False, **record}
        _unpublished_path(project).unlink(missing_ok=True)
        return {
            "project": project,
            "pushed": True,
            "head": remote_head,
            "commits": commits,
        }


def unpublished_obligations(
    project: str, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """The project's duties for service commits a push has not carried yet.

    The record is the project's, not a run's: the commits it names were made on
    the primary branch, so every session working the project is shown the same
    row. It stays until a pass pushes the commits, which clears the record.
    """
    import shlex

    record = unpublished_record(project)
    if not record:
        return []
    moment = now or datetime.now(UTC)
    commits = [str(commit) for commit in record.get("commits") or () if commit]
    head = str(record.get("head") or (commits[0] if commits else ""))
    branch = str(record.get("branch") or "")
    remote = str(record.get("remote") or "origin")
    checkout = str(record.get("checkout") or "")
    error = str(record.get("error") or "the push did not run")
    age = max(
        0, int((moment - (parse_utc(record.get("at")) or moment)).total_seconds())
    )
    named = ", ".join(commit[:12] for commit in commits) or "no commit was recorded"
    return [
        {
            "kind": UNPUBLISHED_COMMITS_KIND,
            "project": project,
            "run_id": "",
            "age_seconds": age,
            "commits": commits,
            "head": head,
            "branch": branch,
            "remote": remote,
            "checkout": checkout,
            "reason": (
                f"{remote}'s {branch} does not carry the {len(commits)} commit(s) "
                f"reckon made there ({named}): {error}"
            ),
            # The same push the promotion pass retries, stated so a coordinator
            # can publish the commits without waiting for the next pass.
            "next_command": shlex.join(
                ["git", "-C", checkout, "push", remote, f"{head}:refs/heads/{branch}"]
            )
            if checkout and head and branch
            else "",
        }
    ]


def _replay_command(
    request: Mapping[str, Any], *, default_gate: str, outcome: str
) -> str:
    """The ``complete`` invocation a persisted promotion request is replayed by.

    A non-passing gate is refused without a summary, so the replay carries the
    request's own recorded reason as its outcome; without it the coordinator's
    replay is refused for a missing option before the promotion ever runs. A
    failing gate also needs its classification, which the request recorded when
    the run was first promoted. The composition itself belongs to
    ``recovery_classification._completion_command``, so the options this verb
    requires cannot drift between the request surface and the classifier's own
    offer.
    """
    from .recovery_classification import _completion_command

    options = request.get("options") or {}
    command = _completion_command(
        str(request["run_id"]),
        gate=str(options.get("gate") or default_gate),
        outcome=str(outcome).strip() or "promotion refused",
        failure_classification=str(options.get("failure_classification") or ""),
        wait=False,
    )
    # A request that asked to land is replayed as a landing: without --land the
    # same completion promotes the run and merges none of it.
    if options.get("land") is True:
        command += " --land"
    return command
