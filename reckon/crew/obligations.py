"""Derive the work one coordinator session still owes.

The recovery classifier owns each live run's state and remedy.  This module
only projects those rows into coordinator duties, adds the duties whose
evidence lives outside live pointers, and reports the closure figure from the
drain view. An admission-owned duty with no reachable coordinator is set aside
with its reason until the plan has a live coordinator.

One of those duties is derived rather than projected: a stored review whose
dimension sits below the floor flight configuration declares for it is a
finding that must be answered before the session can close cleanly over it.
The finding is never folded into the review's total — it is reported beside
it, for the run the review is about, until a disposition in the closed set is
recorded against the dimension on the stored record itself. The disposition
vocabulary, and the read-back that decides whether a finding still stands,
live with the review store (:mod:`reckon.crew.review`); this module only
reports what is still owed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import threading
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from reckon import _store, file_memo, flight, ledger, review_tiers
from reckon._timestamps import parse_utc
from reckon.crew import (
    budget_reset,
    obligation_snapshot,
    recovery,
    recovery_classification,
    recovery_review_dispatch,
    review_dispositions,
    review_lifecycle,
    review_records,
    runs,
    stranded_wait,
)
from reckon.crew import queue_admission as _queue_admission_module
from reckon.crew import (
    repair as repair_module,
)
from reckon.crew import review as review_module
from reckon.crew.admission import verdicts as _verdicts
from reckon.crew.node import (
    INTERRUPTED_RUN_PHASE,
    CrewError,
    PlanReviewMissingError,
    _claim_commit_answer,
    _git_answer,
    _integration_ref_revision,
    claim_repository,
    parse_duration,
)
from reckon.crew.open_run_index import operational_read
from reckon.crew.query import project_run_rows, run_section_index
from reckon.crew.recovery_classification import PRODUCER_GONE_STATUS
from reckon.crew.recovery_review_dispatch import supersedes_head
from reckon.crew.reports import TERMINAL_MANIFEST_STATUSES
from reckon.crew.routing import (
    WorktreeRecordIndex,
    _registered_worktrees,
    _retained_worktree,
    record_names_worktree,
)
from reckon.crew.run_paths import crew_home
from reckon.git_head import _common_git_directory, _git_directory, _head_identity
from reckon.mcp_crew_actions import CREW_WRITE_ACTIONS
from reckon.node_exclusive_lock import exclusive_lock
from reckon.velocity import run_git


def _ordering_key(
    pointers: Sequence[Mapping[str, Any]], now: Any, lane: str
) -> tuple[str, str]:
    """The change key of one ordering read: what the order is a function of.

    The order is derived from the pointers, the instant and the lane, and from
    nothing else, so those three are the key a memo can answer on. The
    pointers are digested rather than carried, because the memo keeps an entry
    per distinct read and a fleet's pointers are large.
    """
    material = json.dumps(
        list(pointers), sort_keys=True, default=str, separators=(",", ":")
    )
    return (
        hashlib.sha256(material.encode("utf-8")).hexdigest(),
        f"{now!r}|{lane or ''}",
    )


class _QueueAdmissionViews:
    """``queue_admission``, answering one ordering per identical read.

    Every other name on the module is reached through this object unchanged.
    A sweep asks where each queued request stands once for every session's
    payload, and each ask carries the same pointers at the same instant;
    ordering them again re-derives the queued plans' section priorities, which
    composes the project's roadmap again. The answer is memoised on the inputs
    the order is derived from, so a sweep over many sessions derives each
    project's roadmap once while a read at a later instant is answered fresh.

    A caller that hands its own ``config_for`` is answered directly: the order
    then depends on a callable this layer cannot compare, so it is not
    memoised.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(_queue_admission_module, name)

    def queued_placements(
        self,
        pointers: Sequence[Mapping[str, Any]],
        *,
        now: Any = None,
        lane: str = "",
        config_for: Callable[..., Any] | None = None,
    ) -> dict[str, dict[str, int]]:
        if config_for is not None:
            return _queue_admission_module.queued_placements(
                pointers, now=now, lane=lane, config_for=config_for
            )
        material = list(pointers)
        return file_memo.memoized_key(
            "obligation_queue_ordering",
            _ordering_key(material, now, lane),
            lambda: _queue_admission_module.queued_placements(
                material, now=now, lane=lane
            ),
        )


queue_admission = _QueueAdmissionViews()

CLASSIFICATION_DUTY_KINDS = {
    "scoring": "review-missing",
    "promotable": "review-ready",
    "blocked": "blocked",
    INTERRUPTED_RUN_PHASE: "turn-ended-early",
}
# The two duty kinds whose evidence is a stored review of the run's own head.
# Each is read against the review selection — the one promotion uses — so a run
# whose head moved past the revision its stored review recorded reads
# review-missing naming both heads, whatever the classifier's own reading said.
REVIEW_CLASSIFICATION_KINDS = frozenset({"scoring", "promotable"})
#: The pointer phases in which the admission pass is holding a request rather
#: than a worker running it. The closure counts a request in one of these for
#: as long as its pointer stands — the pointer keeps its write fence — so the
#: duty list has to name it too, and the phases are read from the admission
#: pass rather than spelled here.
WAITING_UPSTREAM_PHASES = queue_admission.WAITING_UPSTREAM_PHASES
PARKED_REQUEST_PHASES = (
    *queue_admission.WAITING_UPSTREAM_PHASES,
    queue_admission.HELD_PHASE,
)
#: Recovery readings that owe their session a duty under a word the lifecycle
#: classification does not carry.
#:
#: A ``launch-failed`` run whose pointer holds a pre-spawn phase past the bound
#: is one no evidence can move: the launch was cut off between composing the
#: record and spawning the worker, so there is no process to observe, no stream
#: to watch and nothing that ends on its own. It reads ``launch-failed`` rather
#: than any lifecycle word, so without an entry here it reaches no duty at all
#: and the abandoned pointer holds whatever claim it took in silence. The row
#: carries the classifier's own next action, which is the command that releases
#: it.
#: The duty kind carried by a run whose launch ended before it reached a model.
LAUNCH_FAILED_DUTY_KIND = "launch-failed"

RECOVERY_CLASSIFICATION_DUTY_KINDS = {
    "needs-help": "needs-help",
    "launch-failed": LAUNCH_FAILED_DUTY_KIND,
    # Both classifications whose recovery verb is ``repair``: the run's own
    # declaration is what is wrong, so no sweep, resume or promotion moves it
    # until the session edits the thing the classifier refused. Left out, they
    # reach no duty at all and a run whose wait the reader refused sits idle
    # with the session told nothing.
    "unreadable": "unreadable",
    "exited-unfinished": "exited-unfinished",
}

#: The recovery duty kinds whose evidence is the classifier's own account of
#: what is wrong with the run, carried on the row's ``detail``. A coordinator
#: reading one of these owes a repair, so the obligation says what to repair
#: rather than only that the run is halted.
CLASSIFIER_DETAIL_DUTY_KINDS = frozenset(
    {"unreadable", "exited-unfinished", "launch-failed"}
)

# A duty kind whose evidence is a stored review rather than a live run's state:
# the row is owed while the dimension carries no disposition, and it names the
# run the review is about rather than the reviewing run.
SUB_FLOOR_DUTY_KIND = "review-dimension-sub-floor"

#: A review that files a blocking finding resumes the reviewed run's own worker
#: with the findings as advice, and records the round on that run's pointer. The
#: resumed worker reopens work the run had already delivered, so the classifier
#: reads the run as running and the duty list shows nothing for it — leaving a
#: repair round in flight indistinguishable from a delivered run whose promotion
#: the coordinator still owes. This kind names the round while it is in flight:
#: the review that raised the finding, the finding itself and the pid that is
#: answering it. The reflex owns the round and re-fires when it ends, so the row
#: carries no command and holds no stop open; when the round delivers, the run's
#: head moves past the reviewed revision and the ordinary review duty for the new
#: head stands again.
REPAIR_ROUND_DUTY_KIND = "repair-round"

#: The fields a duty row can carry, beside the ones a duty of one kind adds.
#:
#: The two lists this view serves — the duties owed and the ones acknowledged —
#: are projected by their own call, and a caller may ask either for a field only
#: the other list's rows carry. The vocabulary is therefore declared here rather
#: than read from the rows in hand: an empty list says nothing about which fields
#: this view has, and ``acknowledged`` is empty in the ordinary case, so a
#: vocabulary read from it would refuse the duty's own ``kind``. A field whose
#: value is empty is left off the row by the projection; a name is accepted here
#: whether or not any duty of that kind is currently owed.
#: The fields a duty row's evidence names its runs in, in the order a reader
#: wants them: the duty's own run first, then the holder that fences a waiting
#: request, then the review a delivered run awaits. A counted duty names at
#: least one of them, and :func:`_with_action_form` projects the set onto every
#: row as ``run_ids``.
RUN_ID_FIELDS = ("run_id", "holder_run_id", "review_run_id")

DUTY_ROW_FIELDS = (
    "kind",
    "run_id",
    # Every run this row's evidence names: the duty's own run, the holder of a
    # fence a waiting request is stuck behind, and the review a delivered run
    # awaits. A counted row names at least one, which is what lets a count be
    # read back to the runs behind it — a count of one row cannot be acted on
    # without knowing which run it is about.
    "run_ids",
    "node",
    "plan",
    "age_seconds",
    # The instant the row's age was measured at. A reader holding the row later
    # re-measures the age from here, so a stale snapshot cannot keep a duty
    # claiming the age it had when it was written down.
    "observed_at",
    "next_command",
    "next_action_form",
    # A queued duty's place in the lane's order, present only while it waits.
    "position",
    "rank",
    # Whether the row is a debt the session owes rather than a wait no action
    # of the session shortens. Carried on every row so the figures a session
    # reads, and the stop that ends its turn, count the same population.
    "owed",
    # A review duty's reading and the revisions it disagrees about; a refused
    # attempt's reason and record; the tier a run owes no review at all.
    "reason",
    "until",
    "until_condition",
    "deferred_duty",
    "record",
    "record_action",
    "head",
    "reviewed_head",
    "review_tier",
    # Set when an armed follower, rather than the coordinator, will dispatch it,
    # carrying the window that follower's sweep cadence promises, so a reader
    # deciding whether to act on the row reads the same figure the row's own
    # text quotes.
    "review_owner",
    "reflex_window_seconds",
    # An overdue remedy's time-dependent intervals; see obligation_snapshot.refresh_overdue_remedy.
    "overdue_remedy",
    "refused_at",
    "queued_at",
    "worker_slots",
    # A sub-floor review dimension's own figures.
    "dimension",
    "score",
    "floor",
    "exempt_alternative",
    # How many requests one plan's review hold keeps waiting.
    "held_count",
    "waiting_requests",
    "merged_run_ids",
    "partial_action_form",
    # The run a finished-run hold names, with its session, phase and the path
    # it fences, so a coordinator can find it without opening the waiting
    # request's pointer.
    "holder_run_id",
    "holder_session",
    "holder_phase",
    "held_path",
    # The session that dispatched a request no live process carries, so an
    # orphaned refusal names the dispatcher whose end stranded it.
    "ended_session",
    # The session a re-charged duty was recorded under, set beside the row's
    # new owner so a reader sees who could not act on it, and why.
    "original_owner",
    # A producer-gone duty's own evidence: the probe, the value it is stuck on,
    # the terminal states it is waiting for and how long the value has stood
    # still, so a coordinator sees why nothing will lift the wait.
    "probe",
    "observed",
    "terminal",
    "still_seconds",
    # The live or queued plan review a refused queued request is waiting on, so
    # a reader sees which run ends the wait rather than the compose command that
    # would duplicate it; a repair round carries the review that raised the
    # finding it answers.
    "review_run_id",
    # A repair round in flight: the round's identity, the worker pid it resumed
    # and the finding the round was composed to answer.
    "round_id",
    "pid",
    "finding",
    # The paths a checkout's index stages as deleted while HEAD and the working
    # tree both still carry them.
    "paths",
    # The step a defaulted route's pick gave up in, named in the pick's own
    # vocabulary for a step inside the call and in the dispatcher's for one of
    # its own stages.
    "route_step",
    # A stored plan review's own outstanding business: how many findings still
    # await an answer and which ones, so the row names the record rather than
    # only that a review is owed.
    "unanswered_count",
    "finding_ids",
    # The plan sections a waiting request's upstream nobody has taken, so a
    # coordinator reads which work to queue rather than only that some is owed.
    "sections",
)

# A review whose attempt the lane's admission gate refused with ``lane-paused``
# is not work the coordinator skipped: the reflex still owns it and retries when
# a slot frees, so the duty reads as queued rather than missing, is listed like
# any other duty, and does not hold a turn open. The reading is bounded by the
# refusal's own instant, because a refusal nobody acted on within the bound is
# evidence about the reflex rather than an explanation for the duty, and the
# duty returns to review-missing so the coordinator sees it again.
REVIEW_QUEUED_DUTY_KIND = "review-queued"

#: The phases a queued request carries while the lane has not started it.
#: ``held`` is what an admission pass gives a request it parks on a gate, and a
#: request whose section awaits an unreleased upstream sits in one of the
#: upstream phases; all of them are the same wait — the review exists and no
#: worker is running it yet — so a duty naming a review that has not been
#: dispatched must not read missing over any of them.
REVIEW_REQUEST_WAITING_PHASE = frozenset(
    {
        queue_admission.QUEUED_PHASE,
        queue_admission.HELD_PHASE,
        *queue_admission.WAITING_UPSTREAM_PHASES,
    }
)

# A review the run's record names and the fleet lists as working is work already
# moving: the reviewer holds a live pointer, and the only reading the coordinator
# can take is its own account. Nothing this session runs shortens the wait, so
# the duty is listed and does not hold a turn open -- the same reading a queued
# review gets, and the one a coordinator needs to end a turn with a watch armed
# rather than sit in a foreground wait on it.
REVIEW_IN_FLIGHT_DUTY_KIND = "review-in-flight"

# The field a duty carries when its sentence quotes a fact read from another
# run's own pointer, such as the phase a review had reached when the duty was
# composed. A duty is composed once and can be served later, from a snapshot an
# aged snapshot carried, so the value is recorded beside the sentence: a reader
# re-reads the named run and quotes the value it finds then, rather than the one
# the composer happened to see. The mapping holds the run id the fact belongs to
# and the value quoted.
QUOTED_RUN_FIELD = "quoted_run"

# A run whose review has been dispatched, delivered, and not yet landed reads
# as awaiting promotion: the wait is a promotion, not a dispatch and not a
# follower. A review holds its pointer after it delivers, so the pointer alone
# cannot tell a finished review from a running one; the phase does.
REVIEW_AWAITING_PROMOTION_DUTY_KIND = "review-awaiting-promotion"
REVIEW_QUEUED_BOUND_SECONDS = 30 * 60

# A run whose recorded review dispatch was refused for the head it now carries
# is not waiting on the reflex: its own record says every sweep will be refused
# for the boundary it names, so the duty names the answer rather than a window
# that passes without the run moving. The kind is its own rather than
# ``review-refused``, which already names a live review whose stored record the
# store refused — two states, one name, reads as one duty with two remedies.
REVIEW_DISPATCH_REFUSED_DUTY_KIND = "review-dispatch-refused"

# The status the review reflex records on a run's pointer when the lane refused
# the attempt as paused; the refusal instant it carries is the bound's origin.
REVIEW_LANE_PAUSED_STATUS = "lane-paused"

# How long a duty may tell a coordinator the reflex will take. The review reflex
# runs on the follower's own sweep cadence, so the expectation a duty prints is
# that cadence rather than a figure of this module's own: a window the follower
# does not keep would send a coordinator to dispatch by hand exactly when the
# reflex was about to.
DEFAULT_SWEEP_SECONDS_FALLBACK = 120

# A queued request the session itself has to unblock before anything can launch
# it: the admission refusal is a condition of the session rather than of the
# lane, so the duty is the session's own. The remedy the classifier published
# for it travels as the duty's ``next_command``, so the two surfaces name the
# one action.
QUEUED_AWAITING_SESSION_DUTY_KIND = "queued-awaiting-session"

# A queued request the admission pass refused on its node contract. The
# refusal is a fact about the request and the plan section it was queued from,
# so no lane slot and no wait clears it; the session repairs the named property
# and requeues. It carries its own kind because the waiting reading it replaces
# sends a coordinator to wait for a request that would never launch, which is
# how one project's sections sat dead for the better part of an hour.
QUEUED_CONTRACT_REFUSED_DUTY_KIND = "queued-contract-refused"

# A queued request a plan fact refuses: its section is declared done, its plan
# is terminal, or its section is gone. None of those moves when time passes or a
# lane frees — only editing the plan (or dropping the request) clears it — so
# the request stops being retried and this duty names the refusal and the change
# that would clear it. It carries its own kind so the waiting reading, which
# sends a coordinator to wait for a request that would never launch, is not the
# one it gets.
QUEUED_PLAN_REFUSED_DUTY_KIND = "queued-plan-refused"

# A queued request whose refused launch named a live run's write claim. The
# holder's landing releases it, so the row names the holder and the path and
# carries no command: nothing this session runs shortens the wait, and the
# listed duty is a wait rather than a debt a coordinator can discharge.
SCOPE_HELD_DUTY_KIND = "scope-held"

# The node-contract properties ``reckon crew queue edit`` can repair, with the
# field the edit names for each. A refusal naming only these is cleared by an
# edit that keeps the request's place in the queue; any other property belongs
# to the plan section the request was queued from, so the request has to be
# dropped, the section repaired and dispatched again.
_EDITABLE_CONTRACT_PROPERTIES: Mapping[str, str] = {
    "single-goal": "steering",
    "fully-specified": "steering",
    "demonstrable": "done-when",
    "scoped": "write-paths",
    "bounded": "time-budget",
}

# The ``crew queue edit`` option that sets each editable field, with the value
# its reader has to supply. The refusal names a property; the field behind it is
# what a coordinator changes, so the row publishes the flag that sets it rather
# than a verb that would leave the field as it is. The placeholder is quoted so a
# session that copies the command out of a terminal passes the text through
# instead of handing the shell a redirect.
_QUEUE_EDIT_FIELD_FLAGS: Mapping[str, str] = {
    "steering": "--brief '<file>'",
    "done-when": "--done-when '<measure>'",
    "write-paths": "--write-path '<path>'",
    "time-budget": "--time-budget '<budget>'",
}

# Each node-contract finding is rendered as ``<property>: <detail>``, the first
# after the refusal's opening words and the rest after ``; ``. The detail may
# itself contain a colon or a semicolon, so the property is read by position
# rather than by splitting the text into pairs.
_CONTRACT_PROPERTY = re.compile(r"(?:(?<=; )|(?<=— ))([a-z][a-z_-]*): ")

# A request waiting its turn on the lane: nothing is owed for it, but it is not
# missing either, so it is listed as waiting for as long as its pointer exists.
# This is the run-level reading the review-queued kind is for a review, and the
# two stay distinct because the waits are: a refused review attempt is bounded
# by the refusal instant, while a queued request waits until the lane takes it,
# so this kind carries no bound. It is not the session-refusal kind above
# either — that names a condition only the session can clear, where this names
# a wait the lane's own admission pass ends.
QUEUED_RUN_DUTY_KIND = "run-queued"

# A refused queued request whose dispatching session has ended. The refusal is
# charged to the session that dispatched the request, and an obligations view is
# built for one session, so an ended dispatcher leaves the refusal in a view
# nobody reads. This row carries the refusal to a live session that can answer
# it and names the ended session, so the request is not lost with its
# dispatcher. It is distinct from the session-refusal kind, which is the same
# refusal listed to the session that can still clear it.
ORPHANED_REFUSAL_DUTY_KIND = "orphaned-refusal"

# A queued request the admission pass recorded a stall verdict for: the lane
# could launch it and did not, so the wait is one the lane has already declared
# rather than a request simply waiting its turn. The two read alike otherwise,
# which is the stuck-in-the-queue experience this kind removes: a plain queued
# row says only that the request is waiting, while a stalled row names how long
# it has been launchable, the stage the pass was in, and the action left to a
# coordinator. It stays distinct from the plain kind because the wait is not the
# same wait — this row says admission has already failed to take it.
STALLED_RUN_DUTY_KIND = "run-stalled"

# A waiting run whose producer is provably gone: nothing alive can change the
# value its probe reports, so the declared wait will never end itself. It is
# not a queued or stalled request — admission holds no part of it — so it is
# its own kind, and unlike those two it holds a turn open: the only remedies
# are the session's, a resume that carries the wait past its producer or a
# discard of the run.
PRODUCER_GONE_DUTY_KIND = "run-producer-gone"

# A request waiting on a run no project holds: the landing that would release
# it can never be read, so no admission pass will ever end the wait. It is its
# own kind rather than a waiting reading, because a coordinator shown "waiting
# upstream" for it waits for something that will not happen. Unlike a queued or
# stalled row it holds a turn open: only the session can fix the ref or drop
# the request.
WAIT_UNRESOLVABLE_DUTY_KIND = "wait-unresolvable"

# A request waiting on an upstream that is still open and that no run or request
# is building. Unlike the unresolvable kind this wait can still resolve -- the
# owner or a coordinator can queue the upstream -- so the row is a prompt rather
# than a lost cause. It is reported on the pass that first sees it past the
# threshold and not again.
WAIT_IDLE_DUTY_KIND = "wait-idle"

# A request waiting on sections that have no request and have not landed. The
# admission pass records that set on the request when it reads it, so the row
# is raised as soon as the condition holds rather than after the idle threshold:
# the work does not start on its own, and the sections are named so the owner's
# next act -- queue them, or drop the request -- needs no plan read.
WAIT_UNBUILT_DUTY_KIND = stranded_wait.WAIT_UNBUILT_DUTY_KIND

# A request the admission pass removed because an upstream it named can never
# land -- the plan is gone, closed, or no longer carries the section. The row
# carries the pass's own reason so the owner learns why the request went away
# without reading the discard store.
UPSTREAM_RETIRED_DUTY_KIND = "wait-retired-upstream"

# A request whose hold names no actor that will lift it: not the admission
# service, a live session, a run in flight, or a lead decision. The queue view
# counts such a request as unreleased rather than as an ordinary hold, and this
# row carries the same reading as a project duty so a live session sees it even
# when the request's own dispatcher has ended and cannot be shown it.
UNRELEASED_HOLD_DUTY_KIND = "hold-unreleased"

# A run the dispatcher placed on a default lane because its pick failed rather
# than answered. The route is not the router's reading of the run, so the row
# names the step the pick gave up in and the lane the run therefore takes. It is
# a notice rather than a debt: the run is working, and whether to move it is the
# coordinator's judgement, so it never holds a stop open.
ROUTE_DEFAULTED_DUTY_KIND = "route-defaulted"

# A main checkout whose index stages a path as deleted while HEAD and the
# working tree both still carry it. An ordinary ``git commit`` in that checkout
# records the deletion, and the working tree shows nothing wrong. It is a
# notice rather than a blocking duty: no run owes it, and the repair is one
# command in a checkout the session may not be working in.
INDEX_LAG_DUTY_KIND = "index-lags-head"

#: The log one line is appended to the first time a lag is observed, and the
#: store remembering which lags that log already carries, both under the crew
#: home. A lag is keyed by HEAD and its paths, so a moved HEAD or a new path is
#: a new occurrence while the same lag read twice is not.
INDEX_LAG_LOG_NAME = "index-lag.log"
INDEX_LAG_SEEN_NAME = "index-lag-seen.json"

#: ``git diff`` refreshes the index's stat cache and writes it back unless
#: optional locks are disabled, and this reader must never change the index it
#: reports on. Every git call the detector makes carries this environment, so
#: reading the view cannot even rewrite the stat cache it reports about.
INDEX_LAG_GIT_ENV = {"GIT_OPTIONAL_LOCKS": "0"}

#: The last reading taken per main checkout, keyed on what must move for it to
#: stop describing the checkout (the index's stat identity and HEAD), so a
#: sweep that recomputes every session's payload does not run git per tick.
_INDEX_LAG_READINGS: dict[str, tuple[tuple[Any, ...], dict[str, Any] | None]] = {}
_SOURCE_CLEAN_READINGS: dict[str, tuple[Any, tuple[str, ...], tuple[Any, ...]]] = {}

# The wait vocabulary and its classification live in the snapshot module, which
# the prompt hook loads by path because it must not import this derivation. One
# implementation serves both readers; these names are re-exported here because
# the kinds are this derivation's own vocabulary and its callers read them from
# this module.
NON_BLOCKING_DUTY_KINDS = obligation_snapshot.NON_BLOCKING_DUTY_KINDS
duty_is_owed = obligation_snapshot.duty_is_owed
owed_count = obligation_snapshot.owed_count


def _utc_now() -> datetime:
    """Return the observation instant through a patchable clock boundary."""
    return datetime.now(tz=UTC)


# Retained step labels describe successive content changes in the ledger.
NUDGE_BACKOFF_SECONDS = (600, 1200, 2400, 4800, 7200)
NUDGE_UNCHANGED_SECONDS = 7200
NUDGE_COALESCE_SECONDS = 60
NUDGE_HOURLY_CAP = 3
NUDGE_UNANSWERED_LIMIT = 3
NUDGE_UNREACHABLE_SECONDS = 1800
NUDGE_GRACE_SECONDS = {
    "landing-refused": 0,
    "promotion-failed": 0,
    "blocked": 300,
    "needs-help": 300,
    "review-blocked": 300,
    "review-refused": 300,
    "review-dispatch-refused": 300,
    "turn-ended-early": 300,
    "launch-failed": 300,
    "unreadable": 300,
    "exited-unfinished": 300,
    "review-missing": 600,
    "review-ready": 600,
    "promotable-stale": 600,
    "review-awaiting-promotion": 600,
    "plan-review-unanswered": 600,
}


def _nudge_path(project: str, session: str) -> Path:
    identity = hashlib.sha256(json.dumps([project, session]).encode()).hexdigest()
    return crew_home() / "obligation-nudges" / f"{identity}.json"


def read_nudge_state(project: str, session: str) -> dict[str, Any]:
    """The producer's durable schedule and the follower's delivery receipt.

    Rows in the hour are epoch instants in a rolling window. ``last_nudge``
    dates the current content's row; unchanged content never schedules another.
    """
    try:
        return json.loads(_nudge_path(project, session).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def note_nudge_action(
    project: str, session: str, *, now: datetime | None = None
) -> None:
    """Record session action without resetting the hourly delivery allowance."""
    path = _nudge_path(project, session)
    with exclusive_lock(path.with_suffix(".lock")):
        state = read_nudge_state(project, session)
        state["acted_at"] = (_utc_now() if now is None else now).timestamp()
        _store.write_json_atomically(path, state)


def _nudge_items(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    items = []
    for item in payload.get("obligations") or ():
        kind = str(item.get("kind") or "")
        if (
            kind in NON_BLOCKING_DUTY_KINDS
            or item.get("acknowledged")
            or item.get("informational")
            or item.get("actionable") is False
        ):
            continue
        age = max(0, int(item.get("age_seconds") or 0))
        window = item.get("reflex_window_seconds")
        if (
            item.get("review_owner") == "reflex"
            and isinstance(window, (int, float))
            and age < window
        ):
            continue
        if age >= NUDGE_GRACE_SECONDS.get(kind, 0):
            items.append(dict(item))
    return items


def _nudge_item_key(item: Mapping[str, Any]) -> str:
    return json.dumps(
        [item.get(key) for key in ("kind", "run_id", "plan")], sort_keys=True
    )


def _usage_pause_verdict(event: Mapping[str, Any]) -> bool | None:
    """The pause one transcript record decides, or ``None`` where it decides none.

    A refused rate-limit event or an API-error assistant record carrying a rate
    limit pauses; a rate-limit event that was served, or any assistant record
    that answered normally, clears it. Every other record — a user turn, a tool
    result, an allowed event's neighbours — states nothing, and leaves the
    answer to the records around it.
    """
    name = event.get("type")
    if name == "rate_limit_event":
        info = event.get("rate_limit_info")
        status = info.get("status") if isinstance(info, Mapping) else None
        if status == "rejected":
            return True
        if status in {"allowed", "allowed_warning"}:
            return False
    elif name == "assistant":
        if not event.get("isApiErrorMessage"):
            return False
        if event.get("error") == "rate_limit":
            return True
    return None


def _usage_pause_verdicts(events: Iterable[Mapping[str, Any]]) -> bool | None:
    """The pause the newest decisive record among ``events`` states, if any.

    Later records supersede earlier ones, so the fold and the bound read share
    this one rule rather than each spelling it out.
    """
    decided: bool | None = None
    for event in events:
        verdict = _usage_pause_verdict(event)
        if verdict is not None:
            decided = verdict
    return decided


def _usage_pause_fold(paused: bool, events: Sequence[Mapping[str, Any]]) -> bool:
    """Only a refused request pauses a session; a served request clears it."""
    decided = _usage_pause_verdicts(events)
    return paused if decided is None else decided


def _usage_pause_from_tail(transcript: Path) -> bool | None:
    """The pause state the newest decisive record in a transcript's tail implies.

    Only the newest rate-limit or assistant record decides: later records of
    either kind supersede earlier ones, so a tail that carries one answers the
    question without the conversation behind it. The read walks the directory's
    own widening ladder, smallest window first, and drops a fragment either
    window edge cuts in half. Returns ``None`` when the ladder's widest window
    holds no such record, which is the caller's signal to fall back to the
    whole-stream fold rather than to guess; a window that reaches the file's
    start answers with the fold's own seed, since nothing earlier exists.
    """
    from reckon import _backends
    from reckon.crew import directory

    try:
        for lines, at_start in directory._bounded_lines(
            transcript, directory._BOUNDED_READ_WINDOWS, from_end=True
        ):
            events, _malformed = _backends.parse_events(
                [line.decode("utf-8", errors="replace") for line in lines]
            )
            decided = _usage_pause_verdicts(events)
            if decided is not None:
                return decided
            if at_start:
                # The window is the whole stream, so it holds no decisive
                # record and the seed the fold starts from is the answer.
                return False
    except OSError:
        return None
    return None


def session_usage_paused(session: str) -> bool:
    """Read the session's own usage refusal, never a worker lane's budget.

    The directory owns newest-transcript selection across working directories.
    The answer is read from the transcript's newest decisive record rather than
    folded over the whole conversation: the transcript is the session's entire
    history, and a caller that only needs to know whether the session is paused
    must not pay for its size. Only a window holding no decisive record falls
    back to the whole-stream fold, which keeps the answer unchanged where the
    tail alone cannot give one.
    """
    from reckon import _backends
    from reckon.crew import directory, harness_sessions

    if not session:
        return False
    records = [
        record
        for _path, record in harness_sessions._records()
        if record.get("sessionId") == session and record.get("cwd")
    ]
    if not records:
        return False
    transcript = directory._session_transcripts([session]).get(session)
    if transcript is None:
        return False
    try:
        decided = _usage_pause_from_tail(transcript)
    except OSError:
        decided = None
    if decided is not None:
        return decided
    return _backends.cached_stream_fold(
        transcript, "session-usage-pause", _usage_pause_fold, False
    )


def _advance_nudge_state(
    state: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    now: datetime,
    reachable: bool = True,
    paused: bool = False,
) -> dict[str, Any]:
    """Advance one owed set under its grace, content changes and delivery cap."""
    result = dict(state)
    result.update(project=str(payload["project"]), session=str(payload["session"]))
    moment = now.timestamp()
    items = _nudge_items(payload)
    keys = sorted({_nudge_item_key(item) for item in items})
    # Kind identifies the cause; observations and remedies describe it without
    # changing which run and cause the session owes.
    digest = hashlib.sha256(json.dumps(keys).encode()).hexdigest() if items else ""
    acted = float(result.get("acted_at") or 0) > float(
        result.get("last_action_seen") or 0
    )
    if acted:
        result["unanswered_nudges"] = 0
        result["backoff_step"] = 0
        result["last_action_seen"] = moment
        result["action_pending"] = True
        result["stalled"] = False
        result.pop("escalated_digest", None)
    result["item_keys"] = keys
    result["set_digest"] = digest
    result["rows_this_hour"] = [
        stamp for stamp in result.get("rows_this_hour") or () if moment - stamp < 3600
    ]
    if paused:
        result.update(
            classification="paused",
            usage_paused=True,
            paused_through_nudge_id=int(result.get("sequence") or 0),
            nudge=None,
            stalled=False,
        )
        result.pop("unreachable_since", None)
        result.pop("escalation_pending", None)
        return result
    resuming = result.pop("usage_paused", False)
    if resuming:
        result.update(
            unanswered_nudges=0, backoff_step=0, action_pending=True, stalled=False
        )
        result.pop("escalated_digest", None)
        result["classification"] = _nudge_session_classification(
            result, reachable=reachable, acted=acted
        )
    if not items:
        result["nudge"] = None
        result.pop("unreachable_since", None)
        return result
    classification = _nudge_session_classification(
        result, reachable=reachable, acted=acted
    )
    result["classification"] = classification
    if classification == "unreachable":
        result.setdefault("unreachable_since", moment)
        result["nudge"] = None
    else:
        result.pop("unreachable_since", None)
    if result.get("stalled") or result.get("escalated_digest") == digest:
        result["nudge"] = None
        return result
    if (
        classification == "silent"
        and int(result.get("unanswered_nudges") or 0) >= NUDGE_UNANSWERED_LIMIT
    ) or (
        classification == "unreachable"
        and moment - result["unreachable_since"] >= NUDGE_UNREACHABLE_SECONDS
    ):
        result["nudge"] = None
        result["escalation_pending"] = True
        return result
    if classification == "unreachable":
        return result
    last = result.get("last_nudge")
    step = int(result.get("backoff_step") or 0)
    changed = digest != result.get("nudged_digest")
    elapsed = moment - last if last is not None else float("inf")
    if (
        elapsed < NUDGE_COALESCE_SECONDS
        or len(result["rows_this_hour"]) >= NUDGE_HOURLY_CAP
        or not changed
    ) and not resuming:
        return result
    action_pending = result.pop("action_pending", False)
    if last is not None and not action_pending:
        step = min(step + 1, len(NUDGE_BACKOFF_SECONDS) - 1)
    counts: dict[str, int] = {}
    for item in items:
        kind = str(item["kind"])
        counts[kind] = counts.get(kind, 0) + 1
    sequence = int(result.get("sequence") or 0) + 1
    row = {
        "event": "obligation-nudge",
        "project": payload["project"],
        "session": payload["session"],
        "run_id": None,
        "observed_at": now.isoformat(),
        "nudge_id": sequence,
        "set_digest": digest,
        "classification": classification,
        "content_changed": changed,
        "backoff_step": step,
        "counts": dict(sorted(counts.items())),
        "oldest_age_seconds": max(int(item.get("age_seconds") or 0) for item in items),
        "ack_command": (
            "reckon crew ack --run "
            + shlex.quote(
                str(
                    next(
                        (item["run_id"] for item in items if item.get("run_id")), "RUN"
                    )
                )
            )
            + " --reason REASON --until ISO-8601"
        ),
        "list_command": (
            f"reckon crew view obligations --project {shlex.quote(str(payload['project']))} "
            f"--session {shlex.quote(str(payload['session']))}"
        ),
        "reviews": [
            {key: item.get(key, "") for key in ("run_id", "plan")}
            for item in items
            if item.get("kind") == "plan-review-unanswered"
        ],
        "urgent": [
            {key: item.get(key, "") for key in ("run_id", "reason", "next_command")}
            for item in items
            if item.get("kind")
            in {
                "landing-refused",
                "review-blocked",
                "review-refused",
                "review-dispatch-refused",
                "blocked",
                "needs-help",
            }
        ],
    }
    result.update(
        sequence=sequence,
        nudge=row,
        nudged_digest=digest,
        backoff_step=step,
        last_nudge=moment,
        rows_this_hour=[*result["rows_this_hour"], moment],
        ledger=[*result.get("ledger", []), row],
    )
    return result


def _nudge_session_classification(
    state: Mapping[str, Any], *, reachable: bool, acted: bool
) -> str:
    """Classify action separately from process presence and confirmed delivery."""
    if not reachable:
        return "unreachable"
    if acted or state.get("action_pending") or state.get("last_nudge") is None:
        return "active"
    if int(state.get("delivered_nudge_id") or 0) < int(state.get("sequence") or 0):
        return "unreachable"
    return "silent"


def note_nudge_command(arguments: Sequence[str]) -> None:
    """A crew command carrying a session is action even within a long turn."""

    def option(name: str) -> str:
        for index, value in enumerate(arguments):
            if value.startswith(name + "="):
                return value.partition("=")[2]
            if value == name and index + 1 < len(arguments):
                return arguments[index + 1]
        return ""

    session, project = option("--session"), option("--project")
    if not session:
        if arguments and arguments[0] == "ack" and (run_id := option("--run")):
            # Acknowledgements name a run; its recorded duties name the owners.
            for path in (crew_home() / "obligation-nudges").glob("*.json"):
                state = json.loads(path.read_text(encoding="utf-8"))
                if project and state.get("project") != project:
                    continue
                if any(
                    json.loads(key)[1] == run_id for key in state.get("item_keys") or ()
                ):
                    note_nudge_action(str(state["project"]), str(state["session"]))
        return
    if project:
        note_nudge_action(project, session)
        return
    for path in (crew_home() / "obligation-nudges").glob("*.json"):
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("session") == session:
            note_nudge_action(str(state["project"]), session)


def sessions_for_nudges(
    project: str, pointers: Iterable[Mapping[str, Any]] = ()
) -> set[str]:
    """Keep an owed schedule ticking when its follower or harness disappears."""
    from .admission.queueing import SERVICE_SESSION

    sessions = {str(pointer.get("session") or "") for pointer in pointers}
    for path in (crew_home() / "obligation-nudges").glob("*.json"):
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("project") == project and state.get("item_keys"):
            sessions.add(str(state["session"]))
    return sessions - {"", SERVICE_SESSION}


def stalled_obligation_sessions(project: str) -> list[str]:
    """Sessions whose unanswered sets reached the schedule's cap."""
    sessions = []
    for path in (crew_home() / "obligation-nudges").glob("*.json"):
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("project") == project and state.get("stalled"):
            sessions.append(str(state["session"]))
    return sorted(sessions)


def nudge_owner_is_live(project: str, session: str) -> bool:
    """Require a session's own harness or live host, never its proxy follower."""
    from reckon.crew.admission.queueing import SERVICE_SESSION

    if not session or session == SERVICE_SESSION:
        return False
    reachable = _session_reachability([session]).get(session)
    if reachable is not None:
        return reachable is True
    from reckon.crew.station_obligations import live_host_sessions

    return session in live_host_sessions(project)


def _has_confirmed_nudge_receipt(
    state: Mapping[str, Any], project: str, session: str
) -> bool:
    """A claimed delivery confirms a session even without current host evidence."""
    sequence, delivered = state.get("sequence"), state.get("delivered_nudge_id")
    if (
        type(sequence) is not int
        or type(delivered) is not int
        or not 0 < delivered <= sequence
    ):
        return False
    row = state.get("nudge")
    # Cleared work retains its receipt; pending rows can follow a claimed row.
    return row is None or (
        isinstance(row, Mapping)
        and row.get("event") == "obligation-nudge"
        and row.get("project") == project
        and row.get("session") == session
        and row.get("nudge_id") == sequence
    )


def schedule_obligation_nudge(payload: Mapping[str, Any], *, now: datetime) -> None:
    """Schedule and escalate from the producer's already derived duty slice."""
    project, session = str(payload["project"]), str(payload["session"])
    from .admission.queueing import SERVICE_SESSION

    if not session or session == SERVICE_SESSION:
        return
    paused = session_usage_paused(session)
    live_owner = nudge_owner_is_live(project, session)
    path = _nudge_path(project, session)
    with exclusive_lock(path.with_suffix(".lock")):
        previous = read_nudge_state(project, session)
        # A known session keeps its recording clock after its harness disappears.
        # Unknown owners never enter that clock or become eligible for a row.
        if (
            not live_owner
            and not paused
            and not previous.get("known_session")
            and not _has_confirmed_nudge_receipt(previous, project, session)
            and _session_reachability([session]).get(session) is None
        ):
            return
        state = _advance_nudge_state(
            previous,
            payload,
            now=now,
            reachable=live_owner,
            paused=paused,
        )
        state["known_session"] = True
        if state.pop("escalation_pending", False):
            from .lost_session_work import record_stalled_session_work

            record_id = record_stalled_session_work(
                {**payload, "obligations": _nudge_items(payload)},
                state=state,
                moment=now,
            )
            row = {
                "event": "obligation-escalation",
                "project": project,
                "session": session,
                "observed_at": now.isoformat(),
                "set_digest": state["set_digest"],
                "classification": state["classification"],
                "backoff_step": int(state.get("backoff_step") or 0),
                "station_record_id": record_id,
            }
            state.update(
                stalled=True,
                escalated_digest=state["set_digest"],
                station_record_id=record_id,
                ledger=[*state.get("ledger", []), row],
            )
        items = _nudge_items(payload)
        last = state.get("last_nudge")
        if (
            items
            and state.get("classification") == "silent"
            and not state.get("stalled")
            and state.get("set_digest") == state.get("nudged_digest")
            and last is not None
            and now.timestamp() - last >= NUDGE_UNCHANGED_SECONDS
            and float(state.get("acted_at") or 0) <= last
            and state.get("unchanged_recorded_digest") != state["set_digest"]
        ):
            from .lost_session_work import record_stalled_session_work

            record_id = record_stalled_session_work(
                {**payload, "obligations": items},
                state={**state, "classification": "silent"},
                moment=now,
            )
            state["unchanged_recorded_digest"] = state["set_digest"]
            state["station_record_id"] = record_id

        if state != previous:
            _store.write_json_atomically(path, state)


def claim_stored_review_notice(project: str, session: str, review_key: str) -> bool:
    """Announce a stored review once across the session's follower reloads."""
    path = _nudge_path(project, session)
    with exclusive_lock(path.with_suffix(".lock")):
        state = read_nudge_state(project, session)
        announced = state.get("announced_reviews") or []
        if review_key in announced:
            return False
        state["announced_reviews"] = [*announced, review_key]
        _store.write_json_atomically(path, state)
    return True


def claim_obligation_nudge(project: str, session: str, nudge_id: int) -> bool:
    """Deliver a scheduled row once across follower reloads and competing panes."""
    if not nudge_owner_is_live(project, session) or session_usage_paused(session):
        return False
    path = _nudge_path(project, session)
    with exclusive_lock(path.with_suffix(".lock")):
        state = read_nudge_state(project, session)
        row = state.get("nudge") or {}
        if (
            row.get("nudge_id") != nudge_id
            or row.get("set_digest") != state.get("set_digest")
            or state.get("classification") in {"unreachable", "paused"}
            or state.get("stalled")
            or nudge_id <= state.get("delivered_nudge_id", 0)
        ):
            return False
        state["delivered_nudge_id"] = nudge_id
        if row.get("content_changed", True):
            state["unanswered_nudges"] = int(state.get("unanswered_nudges") or 0) + 1
        _store.write_json_atomically(path, state)
    return True


def _holder_idle_seconds(
    project: str,
    holder_session: str,
    pointers: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
) -> float | None:
    """How long the holding session has been unattended, or ``None`` if undated.

    Read through the watcher's own rule (:func:`reckon.crew.runs._unattended_seconds`),
    which takes the smaller of the follower's last renewal and the session's own
    newest stream or pointer activity, so a dispatch, a landing or a follow all
    count as attendance and this reading cannot disagree with the sweep that
    resumes unattended sessions. ``None`` means nothing dates the session, and an
    undated session is not evidence of idleness.
    """
    try:
        return runs._unattended_seconds(
            project,
            holder_session,
            now_seconds=now.timestamp(),
            pointers=pointers,
        )
    except (OSError, ValueError):
        return None


#: A queued request a finished run's claim is holding. The holder has ended —
#: its manifest records ``complete``, ``blocked`` or ``failed`` — while its
#: worktree still fences the paths, so no pass will ever launch the waiting
#: request and no timer will ever lift the wait. The duty belongs to the
#: holder's session, which is the one that can settle it; a session that has
#: been unattended past :data:`HOLDER_IDLE_SECONDS` is no longer going to, so
#: the waiting request's own session is told as well and can settle the holder
#: or ask the lead.
HELD_BY_FINISHED_RUN_DUTY_KIND = "request-held-by-finished-run"

#: How long a holding session may be unattended before the session whose
#: request it holds is told about the hold too. Six hours is the point at which
#: a session is plainly not going to come back on its own within a working day.
HOLDER_IDLE_SECONDS = 6 * 3600

#: The coordinator write verbs the crew MCP tool carries as actions, and the
#: tool parameter name each verb's own option maps onto. A duty's printed
#: command is rendered in the tool's action form so a coordinator reading the
#: obligations view can call the action directly rather than composing a shell
#: command from the printed tokens.
#:
#: Every option the eight verbs accept is listed, including the ones no duty
#: composes today: a form that silently dropped an option it did not know would
#: offer a call that answers differently from the command it was rendered from.
#: An option this map does not carry, or a bare token that names no option,
#: makes the whole command unrenderable rather than lossily rendered.
_ACTION_OPTION_PARAM: dict[str, str] = {
    # complete, and the same verb again under the landing step
    "--run": "run_id",
    "--gate": "gate",
    "--failure-classification": "failure_classification",
    "--commit": "commits",
    "--outcome": "outcome",
    "--no-commit": "no_commit",
    "--tests-added": "tests_added",
    "--completed-at": "completed_at",
    "--checkout-path": "checkout_path",
    "--gate-command": "gate_command",
    "--gate-exit-status": "gate_exit_status",
    "--gate-log-path": "gate_log_path",
    "--gate-log-digest": "gate_log_digest",
    "--waive-suite-delta": "waive_suite_delta",
    "--waive-boundary-refusal": "waive_boundary_refusal",
    "--waive-resume-path": "waive_resume_path",
    "--waive-unreviewed-promotion": "waive_unreviewed_promotion",
    "--waive-negative-control": "waive_negative_control",
    "--accept-path": "accepted_paths",
    "--no-impl-change": "no_impl_change",
    "--waive-live-run": "waive_live_run",
    "--waive-domain-check": "waive_domain_check",
    "--waive-unmerged-promotion": "waive_unmerged_promotion",
    "--plan-link": "plan_link",
    "--unplanned-reason": "unplanned_reason",
    # dispose
    "--project": "project",
    "--dimension": "dimension",
    "--finding": "finding_index",
    "--kind": "kind",
    "--node": "node",
    "--reason": "reason",
    # ack
    "--until": "until",
    # widen
    "--write-path": "write_paths",
    # answer, the review verb's own answering options
    "--plan": "plan",
    "--session": "session",
    "--answer": "finding",
    "--declined": "declined",
    "--finding-id": "finding",
}

#: The options that take no value and turn their parameter on. Rendered as the
#: tool's own ``True``, which is what the action expects for the same flag. An
#: option that is a flag on the command but has no tool parameter — the landing
#: step, a lane choice — is deliberately absent: the action selects those by its
#: own name, so such a command is left to the reader rather than half-rendered.
_ACTION_FLAG_PARAM: dict[str, str] = {
    "--scope-changed": "scope_changed",
    "--dry-run": "dry_run",
    "--acted": "acted",
}

#: The options written more than once on one command — two ``--commit`` flags,
#: two ``--write-path`` flags — and the tool parameters that take the list they
#: accumulate into. Appending the parameter once per occurrence would render a
#: call no caller can make, so a repeated option renders as one list.
_ACTION_LIST_PARAM: dict[str, str] = {
    "--commit": "commits",
    "--accept-path": "accepted_paths",
    "--write-path": "write_paths",
}

_ACTION_VERBS = frozenset(CREW_WRITE_ACTIONS)


def _action_parameter(option: str) -> str | None:
    """The tool parameter one printed option writes, or ``None`` if unmapped."""
    return (
        _ACTION_OPTION_PARAM.get(option)
        or _ACTION_LIST_PARAM.get(option)
        or _ACTION_FLAG_PARAM.get(option)
    )


def action_form(command: str) -> str | None:
    """Render a printed crew command in the MCP tool's action form.

    One of the eight coordinator write verbs — ``reckon crew complete --run X
    --gate <verdict>`` — becomes ``crew(action="complete", run_id="X",
    gate="<verdict>")``, so the command a duty prints is one the coordinator
    can call on the tool surface rather than a shell invocation to assemble.
    A command naming any other verb, or none at all, has no action form and
    reads as ``None``: the reader keeps the printed command it already had.
    A command the tokeniser cannot split — one carrying an unbalanced
    quotation mark — likewise has no form, so a stored command that cannot be
    parsed leaves the read it belongs to intact rather than failing it.

    Complete already waits on the tool surface, so its CLI --wait flag adds
    no argument. Every other option on the command is rendered, and one this form cannot
    carry — one with no tool parameter, one whose value is missing — makes the
    whole command unrenderable. Half a command is worse than a printed one: it
    reads as callable and is refused, or is silently called without the
    argument that the command it came from carried.

    Each value is written as a literal, escaped by ``json.dumps`` rather than
    wrapped in quotes, so a reason carrying a quotation mark or a path carrying
    a backslash renders a form the caller can still run.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        # A stored command carrying an unbalanced quotation mark cannot be
        # tokenised, so this form cannot carry it: leaving the whole command
        # without a form keeps the row's printed command readable rather than
        # letting the parse error take down the read that produced it.
        return None
    if len(tokens) < 3 or tokens[0] != "reckon" or tokens[1] != "crew":
        return None
    verb = tokens[2]
    if verb not in _ACTION_VERBS:
        return None
    values: dict[str, list[str]] = {}
    order: list[tuple[str, bool]] = []
    index = 3
    while index < len(tokens):
        word = tokens[index]
        if not word.startswith("-"):
            return None
        # The complete action invokes crew_complete synchronously by default,
        # so its CLI --wait flag requires no additional tool parameter.
        if verb == "complete" and word == "--wait":
            index += 1
            continue
        option, _, inline = word.partition("=")
        parameter = _action_parameter(option)
        if parameter is None:
            return None
        if option in _ACTION_FLAG_PARAM:
            if parameter not in values:
                values[parameter] = []
                order.append((parameter, True))
            index += 1
            continue
        if inline:
            value = inline
        elif index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
            value = tokens[index + 1]
            index += 1
        else:
            return None
        if parameter not in values:
            values[parameter] = []
            order.append((parameter, False))
        values[parameter].append(value)
        index += 1
    rendered = [f"action={json.dumps(verb)}"]
    for parameter, is_flag in order:
        if is_flag:
            rendered.append(f"{parameter}=True")
            continue
        found = values[parameter]
        if parameter in _ACTION_LIST_PARAM.values():
            rendered.append(
                f"{parameter}=[" + ", ".join(json.dumps(one) for one in found) + "]"
            )
        elif len(found) == 1:
            rendered.append(f"{parameter}={json.dumps(found[0])}")
        else:
            # A scalar repeated cannot be one call: the last would win and the
            # earlier values would vanish from the offered form.
            return None
    return "crew(" + ", ".join(rendered) + ")"


def _with_action_form(item: Mapping[str, Any]) -> dict[str, Any]:
    """Return one duty row carrying its command's action form and its run ids.

    The printed command is left as it stands, in ``next_command`` and in
    ``next_action`` alike — that spelling is the CLI's own, and some readers
    still run it. The rendered form travels under its own key, so no reader
    that already knows ``next_action`` as a command string has to tell the two
    apart.

    The run ids are read from the fields a duty's own evidence names them in —
    the duty's run, the holder of a fence a waiting request is stuck behind, and the
    review a delivered run awaits — because a row that says how many duties are
    owed and names no run leaves the reader to guess which ones. Every row this
    view projects passes through here, in the derivation and in the slice a
    sweep publishes, so the two surfaces cannot disagree about what a duty names.
    """
    if item.get("_delivery_decision") and not item.get("deferred_duty"):
        row = {
            key: item[key]
            for key in (
                "kind",
                "run_id",
                "age_seconds",
                "review_tier",
                "reason",
                "next_command",
                "set_aside",
                "choices",
            )
            if key in item
        }
        # The run id is the key of the full read, so the bounded row need not
        # repeat the manifest, pointer, worktree and review paths. The review
        # tier is short and is what the row's own kind is decided by: a reader
        # handed ``review-ready`` without it cannot tell a run whose review
        # passed from one the tier rule exempted.
        row["record_action"] = "observe"
        row = project_run_rows(
            [row],
            view="obligations",
            sections={str(row["run_id"]): str(item["_delivery_decision"])},
        )[0]
        # The reply's 400-byte bound is met by the row's own fields, and its
        # reason is the part that yields; the classification is not carried
        # here, because a whole population classifies a row by its kind when
        # no stamp is present. The bounded row is the one shape whose field
        # set cannot grow, so it is the one that leaves the stamp off.
        available = max(0, 400 - len(json.dumps({**row, "reason": ""})))
        reason = str(row.get("reason") or "")
        if len(reason) > available and available < 25 and "gate" in reason.lower():
            reason = "gate failed"
        if len(json.dumps(reason)) - 2 > available:
            suffix = "..." if available >= 3 else ""
            reason = reason[:available]
            while reason and len(json.dumps(reason + suffix)) - 2 > available:
                reason = reason[:-1]
            reason += suffix
        row["reason"] = reason
        return row
    row = dict(item)
    row.pop("_delivery_decision", None)
    row["owed"] = duty_is_owed(item)
    rendered = action_form(str(item.get("next_command") or ""))
    if rendered is not None:
        row["next_action_form"] = rendered
    named: list[str] = []
    # A row whose builder already knows the runs it concerns — a checkout notice
    # names the runs whose landing its remedy unblocks — states them itself, so
    # those are kept ahead of the single-run fields rather than replaced by them.
    own = item.get("run_ids")
    if isinstance(own, (list, tuple)):
        for run_id in own:
            text = str(run_id or "").strip()
            if text and text not in named:
                named.append(text)
    for field in RUN_ID_FIELDS:
        run_id = str(item.get(field) or "").strip()
        if run_id and run_id not in named:
            named.append(run_id)
    if named:
        row["run_ids"] = named
    return row


def _seconds_since(value: Any, *, now: datetime) -> int:
    """Return the non-negative age of one timestamp, or zero if unreadable."""
    text = str(value or "").strip()
    if not text:
        return 0
    stamp = parse_utc(text)
    if stamp is None:
        return 0
    return max(0, int((now - stamp).total_seconds()))


def _queued_hold(pointer: Mapping[str, Any]) -> Mapping[str, Any]:
    """The hold a queued request is under, composed by the admission package.

    A request whose last attempt failed on a refusal that names its remedy is
    held by that refusal, whatever hold the last pass wrote: the pass asks the
    lane before it reads the request's back-off, and a lane with no slot answers
    first. The composition lives with the admission records so this view, the
    pass's own verdict row and the request's stored hold cannot disagree about
    what holds one request.
    """
    return _verdicts.queued_hold(pointer)


def _row_age(row: Mapping[str, Any], *, now: datetime) -> int:
    """Read a classifier row's best available age measurement.

    A row that records the instant it was observed answers here with its age at
    this read, measured from that instant and the stated figure it carried then
    (:func:`refresh_age`); the stated figure alone is what a snapshot published
    an hour ago would keep, so a duty would read as freshly observed for as long
    as nobody rewrote the snapshot. A row recorded before this change carries no
    such instant, and its stated figures stand.
    """
    refreshed = refresh_age(row, now=now)
    if refreshed is not None:
        return refreshed
    stated_age = row.get("age_seconds")
    if isinstance(stated_age, (int, float)) and not isinstance(stated_age, bool):
        return max(0, int(stated_age))
    terminal_age = row.get("terminal_age_seconds")
    if isinstance(terminal_age, (int, float)) and not isinstance(terminal_age, bool):
        return max(0, int(terminal_age))
    exit_record = row.get("exit_record")
    if isinstance(exit_record, Mapping) and exit_record.get("exited_at"):
        return _seconds_since(exit_record["exited_at"], now=now)
    log_age = row.get("log_age_seconds")
    if isinstance(log_age, (int, float)) and not isinstance(log_age, bool):
        return max(0, int(log_age))
    return 0


#: The field a duty row records its own observation instant in: the instant the
#: row's own evidence was read — the moment the run reached the terminal state a
#: duty is measured from — as an ISO-8601 stamp. A reader later than that instant
#: measures the duty's age again from here rather than repeating the figure the
#: classifier computed, which is why a row that states an age also carries it.
OBSERVED_AT_FIELD = "observed_at"

#: The fields a classifier row records the instant its evidence was observed at
#: in, most specific first. A row's `terminal_at` is the instant its manifest
#: reached its terminal status, which is the moment a duty about that run began.
OBSERVED_AT_SOURCES = ("terminal_at", "observed_at", "exited_at")


def _row_observed_at(row: Mapping[str, Any]) -> str:
    """The instant the row's own evidence was observed at, or an empty string."""
    for field in OBSERVED_AT_SOURCES:
        value = str(row.get(field) or "").strip()
        if value:
            return value
    return ""


def refresh_age(row: Mapping[str, Any], *, now: datetime) -> int | None:
    """One duty row's age at this read, or None where it records no instant.

    A duty is observed once and read many times: the derivation measures it, a
    published snapshot carries it to a hook an hour later, and the pane draws it
    again after a reload. The figure the row states is the age it had when its
    own evidence was observed, so a read must measure from that instant —
    otherwise a stale row keeps claiming the row's publication figure, and a duty
    standing at 720 s for an hour reads as freshly observed. Measured from the
    row's own instant the figure grows with every read by exactly the time that
    has passed, and two readers of one row cannot disagree about it.
    """
    observed = parse_utc(str(row.get(OBSERVED_AT_FIELD) or ""))
    if observed is None:
        return None
    return max(0, int((now - observed).total_seconds()))


_VIEW_LIVE_POINTERS: ContextVar[Mapping[str, tuple[dict[str, Any], ...]] | None] = (
    ContextVar("reckon_obligations_view_live_pointers", default=None)
)

#: The in-flight review answer computed for one published pointer snapshot. The
#: snapshot object identifies the pass: a view or a tick publishes a fresh tuple,
#: so an answer stored beside the previous one is never read for a later pass.
_VIEW_REVIEWS_IN_FLIGHT: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "reckon_obligations_view_reviews_in_flight", default=None
)
_VIEW_ADMISSION_COORDINATORS: ContextVar[dict[str, dict[str, str]] | None] = ContextVar(
    "reckon_obligations_view_admission_coordinators", default=None
)
#: The live session each project charges an inherited duty to, resolved once
#: per view and once per sweep. Choosing the recipient reads the project's
#: dispatch history, which is one answer for every duty of one project in one
#: pass, and that read is what makes the answer worth holding.
_VIEW_LATEST_DISPATCHERS: ContextVar[dict[str, str] | None] = ContextVar(
    "reckon_obligations_view_latest_dispatchers", default=None
)
_SWEEP_LATEST_DISPATCHERS: ContextVar[dict[str, str] | None] = ContextVar(
    "reckon_obligations_sweep_latest_dispatchers", default=None
)
#: The harness's reachability answer for each session one view or sweep asks
#: about. The resolver is now asked once per duty rather than once per kind, so
#: reading the session records on every ask would turn one view into hundreds
#: of directory reads. The harness's answer is a fact about the process table
#: that a view may treat as fixed for its own length.
_VIEW_SESSION_REACHABILITY: ContextVar[dict[str, bool | None] | None] = ContextVar(
    "reckon_obligations_view_session_reachability", default=None
)
_SWEEP_SESSION_REACHABILITY: ContextVar[dict[str, bool | None] | None] = ContextVar(
    "reckon_obligations_sweep_session_reachability", default=None
)
# The coordinators one sweep resolves, shared by every session's slice of it.
# Each slice publishes its own snapshot and so its own view cache, but every
# slice of one sweep reads the same fleet state, so the answer is the same for
# all of them. Resolving it builds the session directory; per slice, that was
# about three quarters of a sweep's time on a project with many sessions.
_SWEEP_ADMISSION_COORDINATORS: ContextVar[dict[str, dict[str, str]] | None] = (
    ContextVar("reckon_obligations_sweep_admission_coordinators", default=None)
)
# Every resolution of a project's plan coordinators inside one block, keyed by
# project and whether only reachable sessions count. The admission duty charge,
# the unanswered plan-review reader, the set-aside report and the stopped-run
# report each resolve them, and the station's per-project pass calls all four.
_SWEEP_COORDINATOR_RESOLUTIONS: ContextVar[
    dict[tuple[str, bool], dict[str, str]] | None
] = ContextVar("reckon_obligations_sweep_coordinator_resolutions", default=None)


@contextmanager
def admission_coordinators_shared() -> Iterator[None]:
    """Resolve each project's plan coordinators once for the whole block.

    Opened around the per-session slices of one sweep, which all derive from
    one fleet state, and around the station's per-project pass. A nested block
    joins the one already open.
    """
    if _SWEEP_ADMISSION_COORDINATORS.get() is not None:
        yield None
        return
    token = _SWEEP_ADMISSION_COORDINATORS.set({})
    resolutions_token = _SWEEP_COORDINATOR_RESOLUTIONS.set({})
    dispatchers_token = _SWEEP_LATEST_DISPATCHERS.set({})
    reachability_token = _SWEEP_SESSION_REACHABILITY.set({})
    try:
        yield None
    finally:
        _SWEEP_SESSION_REACHABILITY.reset(reachability_token)
        _SWEEP_LATEST_DISPATCHERS.reset(dispatchers_token)
        _SWEEP_COORDINATOR_RESOLUTIONS.reset(resolutions_token)
        _SWEEP_ADMISSION_COORDINATORS.reset(token)


@contextmanager
def live_pointer_snapshot(
    project: str | None = None,
    *,
    pointers: Iterable[Mapping[str, Any]] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Publish one project's live pointers for the length of one derivation.

    Every duty kind reads the same live pointers, so a derivation over several
    of them would otherwise list and decode the directory once per reader, and
    could report duties derived from different snapshots of it. The directory
    is listed once here — or the caller's own pass's read is taken as given,
    so a pass that already holds one population does not read a second — and
    that population is yielded and published, so the derivation drawing its own
    rows and every nested reader answer from one listing.

    A snapshot handed in may span projects, and each reader asks for a project:
    the listing is published under the project each pointer names, so a reader
    gets its own project's pointers rather than another's.

    The snapshot is published under :data:`_VIEW_LIVE_POINTERS`, so it lasts
    exactly as long as the block and no later read inherits it.
    """
    if pointers is not None:
        listing = list(pointers)
    else:
        # An enclosing read scope already holds this pass's population, so the
        # read that opened it is the view's one read: listing the directory
        # again here would answer from a second snapshot.
        from reckon.crew.open_run_index import pointers as held_pointers

        held = held_pointers(project=project)
        listing = list(held) if held is not None else runs.list_live(project=project)
    published: dict[str, list[dict[str, Any]]] = {}
    for pointer in listing:
        published.setdefault(str(pointer.get("project") or ""), []).append(pointer)
    token = _VIEW_LIVE_POINTERS.set(
        {name: tuple(rows) for name, rows in published.items()}
    )
    # The in-flight review answer is keyed on the snapshot that asked the
    # question, so it is dropped with the previous snapshot rather than left
    # holding a pass whose pointers have gone. A reader below fills it in for
    # this listing; it outlives nothing.
    reviews_token = _VIEW_REVIEWS_IN_FLIGHT.set(None)
    coordinators_token = _VIEW_ADMISSION_COORDINATORS.set({})
    dispatchers_token = _VIEW_LATEST_DISPATCHERS.set({})
    reachability_token = _VIEW_SESSION_REACHABILITY.set({})
    # A reader that asks for one run by id answers from the memo the listing
    # filled: a pointer whose stat identity has not moved is decoded once.
    try:
        yield listing
    finally:
        _VIEW_SESSION_REACHABILITY.reset(reachability_token)
        _VIEW_LATEST_DISPATCHERS.reset(dispatchers_token)
        _VIEW_ADMISSION_COORDINATORS.reset(coordinators_token)
        _VIEW_REVIEWS_IN_FLIGHT.reset(reviews_token)
        _VIEW_LIVE_POINTERS.reset(token)


def _live_pointers(project: str) -> list[dict[str, Any]]:
    """The live pointers this view derives from, read once for the whole view.

    Every duty kind here reads the same live pointers, so a view holding three
    of them would otherwise read the directory three times and could report
    three duties from three different snapshots of it. The view publishes its
    own read for the length of one derivation, keyed by project: a reader
    inside the view that asks about another project gets that project's
    pointers, read for itself, rather than the ones this derivation happens to
    hold. A reader called outside a view reads for itself.
    """
    held = _VIEW_LIVE_POINTERS.get()
    if held is not None:
        snapshot = held.get(project)
        if snapshot is not None:
            return list(snapshot)
    from reckon.crew.open_run_index import pointers

    snapshot = pointers(project=project)
    return list(snapshot) if snapshot is not None else runs.list_live(project=project)


def _recorded_review_dispatch(pointer: Mapping[str, Any]) -> Mapping[str, Any]:
    """The review dispatch the run's own pointer records, or ``{}``.

    Both rubric fields are read: a figure review is recorded beside the text
    review rather than in its place, and a run may owe either. A withdrawn
    attempt stands for nothing — the reviewed run's own resume moved the head
    past it — so it names no review.
    """
    for field in (
        recovery.REVIEW_DISPATCH_FIELD,
        recovery_review_dispatch.FIGURE_REVIEW_DISPATCH_FIELD,
    ):
        recorded = pointer.get(field)
        if not isinstance(recorded, Mapping):
            continue
        if str(recorded.get("status") or "") == "withdrawn":
            continue
        if str(recorded.get("run_id") or ""):
            return recorded
    return {}


def _stored_review_recorded(project: str, run_id: str, head: str) -> bool:
    """Whether the store holds a review record for ``head``, any rubric.

    A review run that reached its end has delivered only if it left a record:
    a run whose pointer is complete but whose store holds nothing for the
    revision ended without filing, and the revision is owed a review again.
    Every rubric counts, because the by-head selection reads one rubric at a
    time and a record it passes over is still a record waiting to be landed.

    An empty ``head`` asks whether any record of the run is stored at all, which
    is the question a reader with no resolved head can still answer without
    paying for the resolution.
    """
    if not project or not run_id:
        return False
    try:
        rows = review_module.stored_records_for_run(project, run_id)
    except (OSError, ValueError):
        return False
    for _path, record in rows:
        if not head:
            return True
        named = str(record.get("reviewed_head_sha") or "")
        if named and recovery.same_revision(named, head):
            return True
    return False


def _delivered_review(
    pointer: Mapping[str, Any], head: str
) -> tuple[str, Mapping[str, Any]]:
    """The run's delivered, unlanded review, as its id and its pointer.

    Delivered means the review the run's own record names has finished and
    left a record for a promotion to land, for the head the run carries now. A
    review run that ended without storing a record has not delivered: nothing
    is waiting to be landed, and the revision is owed a review again. The
    review's pointer is read once here, and its phase is judged by the
    classifier's own reading of that pointer, so this surface cannot invent a
    second vocabulary for what a review's progress is called.

    A review of a revision the run has moved past is not this run's wait:
    promoting it would land evidence for work the run no longer carries, and
    the run still owes a review of its new head. So the recorded head must
    agree with the head the run carries now; where either is unknown the
    dispatch is taken at its word rather than withheld.
    """
    recorded = _recorded_review_dispatch(pointer)
    standing = str(recorded.get("run_id") or "")
    if not standing:
        return "", {}
    reviewed = str(recorded.get("head") or "")
    if reviewed and head and not recovery.same_revision(reviewed, head):
        return "", {}
    review_pointer = recovery_review_dispatch._readable_standing_review(standing)
    if not recovery_classification._review_pointer_delivered(review_pointer):
        return "", {}
    if not _stored_review_recorded(
        str(pointer.get("project") or ""), str(pointer.get("run_id") or ""), head
    ):
        return "", {}
    return standing, review_pointer


def _delivered_review_promotion_command(
    review_run_id: str, review_pointer: Mapping[str, Any]
) -> str:
    """The command that lands a delivered review's record on the project.

    Composed through the classifier's own promotion composition, so the
    command offered here and the one a promotable run is offered cannot drift.
    The review's pointer is handed in rather than read again: the duty already
    read it to learn the review had delivered.
    """
    return recovery_classification._promotion_command(
        review_run_id,
        review_pointer,
        list(review_pointer.get("manifest_commits") or ()),
    )


def _reflex_review_in_flight(pointer: Mapping[str, Any]) -> bool:
    """Whether the reflex's own recorded review dispatch still holds a live run.

    The reflex records the review it launched on the run it acted for, and that
    record is its claim: while the review run it names holds a live pointer the
    reflex will not compose a second review, so a printed dispatch is one the
    coordinator can only have refused as a scope conflict. The claim is dated
    from the launch window the record carries rather than being re-judged
    against the run's manifest: a run that re-completed after that launch has
    not taken the claim away, because the live review the reflex owns is still
    the thing under way and the reflex is what re-fires once it ends.

    Whether the recorded pointer is live is decided by the reflex's own rule,
    so this reader and the reflex cannot split on a pointer that exists but
    cannot be read: both treat it as no review, and the run stays owed one.
    """
    return recovery._recorded_review_is_live(
        pointer.get(recovery.REVIEW_DISPATCH_FIELD)
    )


def _refusal_speaks_for_revision(recorded: Mapping[str, Any], *, head: str) -> bool:
    """Whether a recorded review dispatch speaks for the revision now owed one.

    Only a record that names a head the run still carries speaks for it. A
    record that names none cannot be told apart from one recorded against any
    other revision, so it covers none: every refusal written before the writer
    took the run's head carries no head, and reading those as covering would let
    a two-day-old refusal answer for a head the run reached afterwards. The
    reader that treats an unnamed side as matching — ``_review_head_covers`` —
    is deliberately not the rule here, and a record whose head the run has
    moved past leaves the reflex's own next sweep as the duty's answer.
    """
    stated = str(recorded.get("head") or "").strip()
    return bool(stated) and bool(head) and recovery.same_revision(stated, head)


def _cli_review_rubric(record: Mapping[str, Any]) -> str | None:
    """The rubric flag the dispose verb accepts for this record, if any.

    A stored record names its family, and older records carry names the verb
    never accepted: a code review states the health rubric. The verb selects a
    figure record by ``--rubric figure`` and answers the run's text review when
    no rubric is named, so any other family is rendered by omitting the flag. A
    hint carrying a family the verb refuses is one a coordinator cannot paste,
    which is worse than naming the default the verb already applies.
    """
    rubric = review_module._review_record_rubric(record)
    if rubric == review_module.FIGURE_REVIEW_RUBRIC:
        return rubric
    return None


def _finding_disposition_commands(
    project: str,
    run_id: str,
    index: int,
    *,
    review: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Compose finding remedies with the rubric names the CLI accepts."""
    if review is not None:
        review = {**review, "rubric": _cli_review_rubric(review)}
    return recovery_review_dispatch._finding_dispose_commands(
        project, run_id, index, review=review
    )


def _open_review_finding(
    project: str, run_id: str
) -> tuple[Mapping[str, Any], list[Any], str, str] | None:
    """The first undisposed blocking finding on a run's newest open review.

    The findings are read from the run's stored records under the same lifecycle
    derivation and the same disposition reader the dispatch applies, so a duty
    that explains the wait cannot describe a state the dispatch would not act
    on. The two duties that report this state — a recorded refusal, and a review
    the reflex has not reached — share this reader rather than each carrying its
    own copy of the selection.

    Returns the review record, the undisposed findings in index order, and the
    two commands that dispose or exempt the first of them. None means no stored
    review of this run is open with a blocking finding still owed an answer.
    """
    try:
        stored = [
            record
            for _path, record in review_module.stored_records_for_run(project, run_id)
        ]
    except (OSError, ValueError):
        return None
    if not stored:
        return None
    from reckon.crew.open_run_index import has_row

    closed = has_row(project, run_id)
    for record in stored:
        if (
            review_lifecycle.lifecycle(
                record, run_closed=closed, later_records=tuple(stored)
            )
            != review_lifecycle.OPEN
        ):
            continue
        undisposed = recovery_review_dispatch._undisposed_blocking_findings(record)
        if not undisposed:
            continue
        index, _finding = undisposed[0]
        fold, exempt = _finding_disposition_commands(
            project, run_id, index, review=record
        )
        return record, undisposed, fold, exempt
    return None


def _review_dispatch_refusal(
    project: str,
    pointer: Mapping[str, Any],
    *,
    row: Mapping[str, Any],
    head: str,
    now: datetime,
) -> dict[str, str] | None:
    """The refusal that makes a missing review the coordinator's to unblock.

    The reflex records every attempt it makes on a run's pointer, and a refused
    attempt is its own account of why the review did not start. While that
    refusal speaks for the revision the run owes a review of, the duty is not
    the reflex's: the reflex will keep refusing until the finding it named is
    answered, so the duty names the answer rather than a window that will pass
    without the run moving. The
    command is built from the same two helpers the refusal itself renders, so
    the row and the refusal cannot name different commands for one finding.

    The finding is taken from the store while the review that raised it can be
    read there, because a figure review's finding is answered on its own record
    and only that record names the rubric the command needs. The record the
    refusal left carries the indices it was raised on, so a refusal whose stored
    review has since moved out of the store still names the command that lifts
    it: a duty that fell back to the reflex's window there would promise a
    dispatch the run's own record says will be refused again.

    None means no refusal speaks for the current revision, or that every stored
    review of it has had its blocking findings answered — in both cases the
    reflex's own next sweep is the only actor left to name.
    """
    recorded = pointer.get(recovery.REVIEW_DISPATCH_FIELD)
    if not isinstance(recorded, Mapping):
        return None
    if str(recorded.get("status") or "") != "refused":
        return None
    if not _refusal_speaks_for_revision(recorded, head=head):
        return None
    claim = recorded.get("claim")
    if isinstance(
        claim, Mapping
    ) and recovery_review_dispatch.claim_refusal_still_holds(claim):
        # The refusal's cause is another run's claim, and that run's own record
        # says it still stands: the reflex is holding rather than retrying, so
        # the duty names the claim to clear instead of a follower to inspect.
        holder = str(claim.get("run_id") or "")
        return {
            "reason": str(recorded.get("reason") or "")
            or "the review reflex refused this review's dispatch",
            "next_command": (
                f"the review is held while run {holder} claims its record; "
                f"promote or release that run (`reckon crew observe --run "
                f"{holder}`)"
            ),
        }
    run_id = str(pointer.get("run_id") or "")
    if not run_id:
        return None
    open_finding = _open_review_finding(project, run_id)
    if open_finding is not None:
        _record, _undisposed, fold, exempt = open_finding
        return {
            "reason": str(recorded.get("reason") or "")
            or "the review reflex refused this review's dispatch",
            "next_command": (
                f"dispose the blocking finding with `{fold}` or `{exempt}`"
            ),
        }
    for index in recorded.get("findings") or ():
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        fold, exempt = _finding_disposition_commands(project, run_id, index)
        return {
            "reason": str(recorded.get("reason") or "")
            or "the review reflex refused this review's dispatch",
            "next_command": (
                f"dispose the blocking finding with `{fold}` or `{exempt}`"
            ),
        }
    return None


def _undisposed_review_cause(
    project: str, pointer: Mapping[str, Any]
) -> dict[str, str] | None:
    """The cause that makes a run's review the coordinator's to unblock now.

    The reflex refuses to compose a review while the run's newest open review
    still carries a blocking finding with no disposition. That state does not
    clear with time, so a review-missing duty that printed an overdue figure
    would send the coordinator to inspect a follower that is behaving
    correctly. The state is read through :func:`_open_review_finding`, the same
    reader the recorded-refusal duty uses, so the dispatch and both duties agree
    on when a round is still owed an answer.

    None means no stored review of this run has an undisposed blocking finding,
    so the reflex's own window is the only thing between the run and its
    review.
    """
    run_id = str(pointer.get("run_id") or "")
    if not run_id:
        return None
    open_finding = _open_review_finding(project, run_id)
    if open_finding is None:
        return None
    _record, undisposed, fold, exempt = open_finding
    from reckon.crew import repair as repair_module

    place = repair_module._finding_location(undisposed[0][1]) or "the review's findings"
    return {
        "reason": (
            f"the newest review carries {len(undisposed)} blocking "
            f"finding(s) with no disposition, so a review dispatched now "
            f"would repeat them: {place} — dispose it with `{fold}` or "
            f"`{exempt}`"
        ),
        "next_command": f"dispose the blocking finding with `{fold}` or `{exempt}`",
    }


def _reflex_owns_review(project: str, pointer: Mapping[str, Any]) -> bool:
    """Whether an armed follower will dispatch this run's review by itself.

    The reflex reaches a run only from inside the follower of the session that
    dispatched it: the sweep takes the session its registration names, and a run
    another session owns is that coordinator's to compose. So the question a
    printed duty answers is the follower's own liveness for the run's session,
    read from the reader the reflex itself uses (:func:`runs.follower_state`) so
    a duty cannot claim a dispatch the sweep would not make.
    """
    session = str(pointer.get("session") or "")
    if not session:
        return False
    try:
        state = runs.follower_state(project, session)
    except (OSError, ValueError, CrewError):
        return False
    return bool(state.get("live"))


def _producer_lease(project: str, *, now: datetime) -> tuple[bool | None, int | None]:
    """Whether a producer stands behind the project, and how old its silence is.

    The lease is the one liveness the coordinator hook reads for the same
    question (:func:`reckon.hooks.coordinator_obligations.producer_lease_is_live`):
    the producer writes it when it takes the seat and each live follower renews
    it on its wait pass, so a renewal inside one lease interval is a staffed
    project. The age beside the verdict is how long nothing has swept.

    A project with no renewal recorded at all has never seated a producer
    that published one, so there is no silence to age. ``None`` says that, and
    the caller keeps the liveness it has already established for the run
    rather than declaring a producer down over a record never written.
    """
    renewed = runs.watch_lease_renewed_at(project)
    if renewed is None:
        return None, None
    age = max(0, int(now.timestamp() - renewed))
    return age < runs.producer_lease_seconds(), age


def _producer_down_command(project: str, *, age: int) -> str:
    """The next action while no producer is live to sweep this run's review.

    An armed follower's reflex is staffed by the project's producer: the review
    pass runs inside its sweep, so with no producer the promised window holds
    nothing and would keep promising on every turn until the row went stale.
    The age is the interval the lease has stood still, which is how long nothing
    has been sweeping.
    """
    return (
        "the producer is down: its lease has not been renewed for "
        f"{_overdue_figure(age)}, so no sweep will compose this run's "
        "review; arm it again with: "
        f"`reckon crew watch --ensure --project {project}`"
    )


def _reflex_review_window_seconds() -> int:
    """The window a duty may expect the reflex's next sweep within.

    The review pass runs on the follower's sweep cadence, so the expectation is
    read from that cadence rather than restated here.
    """
    try:
        from reckon.crew.resumption import DEFAULT_SWEEP_SECONDS
    except Exception:  # noqa: BLE001 - a printed expectation must not raise
        return DEFAULT_SWEEP_SECONDS_FALLBACK
    return int(DEFAULT_SWEEP_SECONDS)


def _station_slow_stage(
    project: str, pointer: Mapping[str, Any], *, now: datetime
) -> tuple[str, int] | None:
    """The stage and age of a station tick the reflex is waiting behind.

    A delivered run's review is armed by the station's tick, so a tick running
    past the reflex's window in one stage is what holds the dispatch. The
    reading is the one the pane's heading note prints, taken from the station's
    own papertrail, so the duty and the note cannot name different work.
    """
    session = str(pointer.get("session") or "")
    if not session:
        return None
    from reckon.crew import obligation_snapshot

    try:
        answer = obligation_snapshot.read_station_answer(project, session, now=now)
    except (OSError, ValueError):
        return None
    if not isinstance(answer, Mapping):
        return None
    stage = str(answer.get("tick_stage") or "")
    tick_age = answer.get("tick_age_seconds")
    if not stage or not isinstance(tick_age, int):
        return None
    if tick_age <= _reflex_review_window_seconds():
        return None
    return stage, tick_age


def _iso(instant: datetime) -> str:
    """One instant as the UTC stamp the snapshot store reads back."""
    return instant.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _overdue_remedy(
    project: str,
    pointer: Mapping[str, Any],
    *,
    age: int,
    dispatch: str,
    now: datetime,
) -> dict[str, Any] | None:
    """The time-dependent inputs of an overdue review duty's text.

    An overdue figure belongs to the reader's clock, not to the instant the
    snapshot was written. The figure is therefore kept as the interval it is
    measured from — the duty's own age, and a station stage's age as the instant
    that stage was observed — so a reader that refreshes the row's age can
    compose the text again at its own instant instead of serving the figure the
    writer printed. Returns ``None`` while the duty is still inside the reflex's
    window, where its text carries no overdue figure.
    """
    window = _reflex_review_window_seconds()
    if age <= window:
        return None
    remedy: dict[str, Any] = {
        "session": str(pointer.get("session") or ""),
        "dispatch": dispatch,
    }
    held = _station_slow_stage(project, pointer, now=now)
    if held is not None:
        stage, stage_age = held
        remedy["stage"] = stage
        remedy["stage_measured_from"] = _iso(now - timedelta(seconds=stage_age))
    return remedy


# The reader composes an overdue duty's text for a snapshot row, so the reader
# is where the render lives and this module composes through its copy.
_render_overdue_remedy = obligation_snapshot._render_overdue_remedy
_overdue_figure = obligation_snapshot._overdue_figure


def _reflex_review_command(
    project: str,
    pointer: Mapping[str, Any],
    *,
    age: int,
    dispatch: str = "",
    now: datetime | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """The duty's next action while an armed reflex owns the dispatch.

    Following the dispatch a missing review prints collides with the reflex's
    own claim on the review JSON path: the race fix keeps the first registered
    review, so nothing is lost, but the loser shows as dispatched then
    withdrawn. Naming the reflex as the owner, with the window its cadence
    gives, is what leaves one actor dispatching a run's review.

    Past the window the reflex has not made good on that promise, so the duty
    names what held it. A station tick running long in one stage is the case a
    coordinator can act on, because the arm that starts each sweep can wait
    behind that stage: the duty carries the stage, its age and the dispatch
    that starts the review now, rather than sending the coordinator to inspect
    a follower whose pass has nothing wrong with it.

    The second element is the overdue remedy's time-dependent inputs, carried
    on the duty so the text can be composed again at a later reading; it is
    ``None`` while the duty is still inside the reflex's window.
    """
    instant = now if now is not None else _utc_now()
    remedy = _overdue_remedy(project, pointer, age=age, dispatch=dispatch, now=instant)
    if remedy is not None:
        return _render_overdue_remedy(remedy, age=age, now=instant), remedy
    session = str(pointer.get("session") or "")
    window = _reflex_review_window_seconds()
    return (
        (
            "the review reflex owns this dispatch: "
            f"session {session!r} has an armed follower, which composes the "
            "review for this run on its next sweep — expected within about "
            f"{window} s (the follower's sweep cadence); no manual dispatch is "
            "needed"
        ),
        None,
    )


def review_hand_dispatch_command(project: str, run_id: str) -> str:
    """The command that starts one run's review without waiting for a sweep."""
    return (
        "dispatch the review by hand: `reckon crew dispatch --project "
        f"{project} --role review` for run {run_id}"
    )


def _reflex_open_refusal(
    project: str, pointer: Mapping[str, Any], *, age: int, dispatch: str = ""
) -> dict[str, str] | None:
    """The refusal the reflex's own dispatch rule would return, once overdue.

    Inside the window the reflex has not yet been given its chance, so the duty
    still promises its next sweep. Past it, the dispatch predicate decides
    whether any sweep can start the review at all: a run whose newest review
    still owes an answer is refused on every sweep, and the duty must name that
    refusal and the dispose command that lifts it rather than send the
    coordinator to inspect a follower with nothing wrong with it.

    The question is asked of :func:`review_dispatch_refusal`, the read-only form
    of the predicate the dispatch applies, so the duty and the dispatch cannot
    name different reasons for one held review. A dispatch that reached the
    launch and was refused there leaves its reason on the run, and that record
    answers when the read-only predicate would not: the state that caused it may
    be a lane that refused once rather than a guard that still holds.
    """
    if age <= _reflex_review_window_seconds():
        return None
    run_id = str(pointer.get("run_id") or "")
    report = recovery_review_dispatch.review_dispatch_refusal(pointer)
    reason = ""
    indices: list[int] = []
    if isinstance(report, Mapping) and report.get("refused"):
        reason = str(report.get("reason") or "")
        indices = [
            index
            for index in report.get("undisposed_findings") or ()
            if isinstance(index, int)
        ]
    if not reason and run_id:
        recorded = pointer.get("review_dispatch")
        if (
            isinstance(recorded, Mapping)
            and str(recorded.get("status") or "") == "refused"
        ):
            reason = str(recorded.get("reason") or "")
    if not reason:
        return None
    if not indices or not run_id or not reason:
        # A refusal that names no finding is a state the reflex must wait out:
        # a resume still launching, a recorded process not yet gone, a deferred
        # obligation. The duty names the refusal and the command that starts
        # the review by hand, so its reader acts instead of waiting on a sweep
        # that will keep refusing for the same reason.
        return {
            "reason": reason or "the reflex refused this review's dispatch",
            "next_command": dispatch or review_hand_dispatch_command(project, run_id),
        }
    fold, exempt = _finding_disposition_commands(
        project,
        run_id,
        indices[0],
        # The report names the record the findings were raised on, so a figure
        # review's finding is answered on its own record here too.
        review={
            "rubric": str(report.get("review_rubric") or ""),
            "review_run_id": str(report.get("review_run_id") or ""),
        },
    )
    return {
        "reason": reason,
        "next_command": f"dispose the blocking finding with `{fold}` or `{exempt}`",
    }


def _in_flight_review(
    pointer: Mapping[str, Any], pointers: Sequence[Mapping[str, Any]]
) -> str:
    """The review standing for this run's head, read by the reflex's own rule.

    The rule is :func:`reckon.crew.recovery._review_in_flight`, so a review's
    subject and head are recognised in one place. A caller holding the view's
    snapshot hands it over rather than have the sweep read the live directory
    again. The rule's original one-argument form is still honoured: a reader
    registered in its place without the snapshot keyword is asked for its own
    read, and the answer is the same one the rule would give. Nothing is hidden
    by the fallback — a failure raised inside the rule's body raises again on
    the retry and surfaces from here.
    """
    try:
        return recovery._review_in_flight(pointer, pointers=pointers)
    except TypeError:
        # A reader registered against the rule's one-argument form.
        return recovery._review_in_flight(pointer)


def _launched_candidates(
    pointers: Iterable[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """The pointers a search may answer with: those the lane has started.

    A review the lane accepted and has not started is not working on a
    revision, and counting it as one would hide the very duty the run still
    owes.
    """
    return [
        candidate
        for candidate in pointers
        if str(candidate.get("phase") or "") not in REVIEW_REQUEST_WAITING_PHASE
    ]


def _sweep_reviews_in_flight(
    pointers: Sequence[Mapping[str, Any]],
) -> dict[str, str | None]:
    """The review standing for each pointer's head, from one walk of the set.

    The candidates a search considers are the pointers that have launched: a
    review the lane accepted and has not started is not working on a revision,
    and counting it as one would hide the very duty the run still owes, so the
    queued pointers are excluded exactly as :func:`_current_review_in_flight`
    excludes them. The answer is keyed by every pointer in the set, including
    the queued ones, because a queued run still asks whether a launched review
    stands for its head.
    """
    launched = _launched_candidates(pointers)
    return {
        str(pointer.get("run_id") or ""): _in_flight_review(pointer, launched)
        for pointer in pointers
        if str(pointer.get("run_id") or "")
    }


def _pointer_review(
    pointer: Mapping[str, Any], pointers: Sequence[Mapping[str, Any]]
) -> str:
    """One pointer's standing review, at the cost a single question had."""
    return _in_flight_review(pointer, _launched_candidates(pointers))


def _reviews_in_flight(project: str) -> Mapping[str, str | None]:
    """Every pointer's standing review, answered once for the whole pass.

    A pass asks the same question of every pointer it holds: which live
    reviewer stands for the run's head. The rule that answers it sweeps the
    live pointers, so a derivation over P pointers used to pay P sweeps of P
    pointers. The published snapshot is the pass's identity, so the first
    question reads one sweep and every later duty in that memo. Outside a pass
    there is no snapshot to key on and no answer to share, so this returns
    nothing and the caller answers its own pointer at the cost one question
    always had. The memo is published with a token and reset when the pass
    ends, so it never outlives the pointers it described.
    """
    held = _VIEW_LIVE_POINTERS.get()
    snapshot = held.get(project) if held is not None else None
    if snapshot is None:
        # No pass published these pointers, so there is nothing to share the
        # answer with and no pass identity to key it on. The caller answers its
        # own one pointer instead: a reader outside a pass must cost what it
        # always did, never a sweep of the whole set.
        return {}
    memo = _VIEW_REVIEWS_IN_FLIGHT.get()
    if memo is not None and memo["snapshot"] is snapshot:
        return memo["by_run"]
    by_run = _sweep_reviews_in_flight(_live_pointers(project))
    _VIEW_REVIEWS_IN_FLIGHT.set({"snapshot": snapshot, "by_run": by_run})
    return by_run


def _standing_review(pointer: Mapping[str, Any]) -> str:
    """The live review standing for this pointer's head, read from the pass.

    Every pointer the pass published already has an answer; a pointer handed in
    from outside the pass's own set is answered by its own sweep, so this reader
    is correct whichever way it is entered.
    """
    project = str(pointer.get("project") or "")
    run_id = str(pointer.get("run_id") or "")
    standing = _reviews_in_flight(project)
    if run_id and run_id in standing:
        return str(standing[run_id] or "")
    return _pointer_review(pointer, _live_pointers(project))


def _current_review_in_flight(pointer: Mapping[str, Any]) -> bool:
    """Whether a live review is working on this run's current revision.

    The reflex's own claim is honoured whatever revision the run now carries.
    A hand-launched review carries no such record, so it is recognised by the
    head-keyed record its reviewer was granted, which keeps a review of an
    older revision from reading as a review of the current one. The record is
    matched by its file name rather than by its whole path: the name spells the
    reviewed run and the head that review read wherever the record is
    delivered, so a review dispatched before the record moved out of the store
    still suppresses the duty for the head it stands at.

    A reviewer the lane accepted into its queue is not working on the revision
    yet — it has not launched — so it does not suppress the duty, and it is
    kept out of the recognition below. Excluding it matters when both stand for
    the same head: a queued request beside a launched review would otherwise be
    able to answer for the head, and the duty would read missing while a review
    is working on it.

    A review that has delivered has stopped working on the revision too: it
    holds its pointer until a promotion lands it, so the run it reviewed is
    waiting on that promotion rather than on the review. Suppressing the duty
    here would leave the run with no duty at all while a landed review sat
    unpromoted, so the duty is built and reads as
    :data:`REVIEW_AWAITING_PROMOTION_DUTY_KIND` — or, when the review read a
    revision the run has since moved past, as the review the new head is owed.
    """
    if _delivered_review(pointer, "")[0]:
        return False
    if _reflex_review_in_flight(pointer):
        return True
    review_run_id = _standing_review(pointer)
    if not review_run_id:
        return False
    try:
        review_pointer = runs.read_pointer(review_run_id)
    except CrewError:
        # The view listed this review from its own snapshot, and the run left
        # before this read: a review promoted or discarded during a slow tick
        # is not working on anything and does not suppress the duty.
        return False
    if not review_pointer:
        return False
    if str(review_pointer.get("phase") or "") in REVIEW_REQUEST_WAITING_PHASE:
        # Accepted by the lane and not started: no review is working on the
        # revision yet, whether it waits for a lane slot, for a gate that parks
        # it, or for an upstream its section names. The duty is not suppressed
        # as in flight — it is listed as queued while the run waits.
        return False
    expected = recovery._review_dispatch_fields(pointer)["write_paths"]
    head_keyed = expected[1:]
    if not head_keyed:
        return True
    node = review_pointer.get("node") or {}
    granted = {Path(str(path)).name for path in node.get("write_paths") or ()}
    return any(Path(str(path)).name in granted for path in head_keyed)


def _refused_delivered_review(pointer: Mapping[str, Any]) -> dict[str, str] | None:
    """Read a live review's refused delivery before asking for another review."""
    reviewed_run_id = str(pointer.get("run_id") or "")
    review_run_id = _standing_review(pointer)
    if not review_run_id:
        return None
    try:
        reviewer = runs.read_pointer(review_run_id)
    except CrewError:
        return None
    if not reviewer:
        return None
    directory = review_module.run_review_record_directory(runs.run_dir(reviewed_run_id))
    declared = tuple((reviewer.get("node") or {}).get("write_paths") or ())
    record_signatures = []
    for name in declared:
        path = Path(str(name))
        if path.parent != directory:
            continue
        try:
            signature = file_memo.file_signature(path)
        except OSError:
            signature = None
        record_signatures.append((str(path), signature))
    return file_memo.memoized_key(
        "obligation_delivered_review",
        (reviewed_run_id, review_run_id, declared, tuple(record_signatures)),
        lambda: _refused_delivered_review_read(reviewed_run_id, directory, declared),
    )


def _refused_delivered_review_read(
    reviewed_run_id: str, directory: Path, declared_paths: tuple[Any, ...]
) -> dict[str, str] | None:
    """Validate the review files a reviewer declared for this run."""
    refused = None
    for declared in declared_paths:
        path = Path(str(declared))
        if path.parent != directory or not path.is_file():
            continue
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            reasons = (
                review_module.store_review_refusals(body)
                if isinstance(body, Mapping)
                else ["record is not an object"]
            )
        except (OSError, ValueError) as exc:
            reasons = [f"unreadable JSON: {exc}"]
        if not reasons:
            return None
        if refused is None:
            change = (
                "subject"
                if any(
                    "missing project" in reason
                    or "missing reviewed_run_id" in reason
                    or "missing review_run_id" in reason
                    for reason in reasons
                )
                else "status=parsed"
            )
            command = (
                f"reckon crew repair --review --run {shlex.quote(reviewed_run_id)} "
                f"--record {shlex.quote(str(path))} --set {change} "
                "--reason '<why this repair is correct>'"
            )
            refused = {
                "reason": "; ".join(reasons),
                "record": str(path),
                "next_command": command,
            }
    return refused


def _live_review_runs(project: str, session: str) -> set[str]:
    """Snapshot session runs whose current revision has a review in any session."""
    in_flight: set[str] = set()
    for pointer in _live_pointers(project):
        if str(pointer.get("session") or "") != session:
            continue
        run_id = str(pointer.get("run_id") or "")
        if run_id and _current_review_in_flight(pointer):
            in_flight.add(run_id)
    return in_flight


def _classified_rows(project: str) -> list[dict[str, Any]]:
    """Classify current project pointers without observing or launching work.

    A queued request whose refusal the classifier does not read as a session
    duty carries the refusal's remedy here, on the row, because both producers
    of a session's duty list build a queued row through this one helper: the
    derivation and the slice a sweep publishes. Attaching it in one place is
    what keeps the two surfaces from disagreeing about a refused request.
    """
    rows: list[dict[str, Any]] = []
    # The rows are classified from one snapshot of the view's pointers, and each
    # row reads that same snapshot for a review that may stand for its head, so
    # one fleet is classified from one read of the directory.
    snapshot = _live_pointers(project)
    for pointer in snapshot:
        # A pointer whose phase still reads queued while it carries a launch
        # clock, or while its worker is alive, was launched and never had its
        # phase advanced, so the queued phase says nothing about the run.
        # Classifying it as stored hides the duty the run actually owes -- a
        # finished run's promotion, or a working run's silence -- behind a queue
        # wait that is already over, and behind a stall measured from the stale
        # label. The phase is therefore left for the classifier to read from the
        # run's own manifest and process.
        subject = pointer
        if str(pointer.get("phase") or "") == queue_admission.QUEUED_PHASE and (
            not queue_admission.awaits_a_lane_slot(pointer)
            or _launch_worker_alive(pointer)
        ):
            subject = {**pointer, "phase": ""}
        try:
            row = recovery.classify_pointer(subject, pointers=snapshot)
        except Exception as error:  # noqa: BLE001 - one run must not fail the fleet
            # A classification that raises would otherwise take the whole
            # project's derivation with it, so no session's obligations are
            # published and every reader serves a snapshot hours old. A run
            # whose pointer is gone ended while it was being read, and owes
            # nothing; one still present is shown unreadable, naming the error,
            # so the failure reaches its coordinator instead of hiding.
            run_id = str(pointer.get("run_id") or "")
            if not run_id or not runs.pointer_path(run_id).exists():
                continue
            print(
                f"obligations-classify-failure: {run_id}: {error!r}",
                file=sys.stderr,
                flush=True,
            )
            row = {
                "run_id": run_id,
                "session": str(pointer.get("session") or ""),
                "project": str(pointer.get("project") or ""),
                "node": str((pointer.get("node") or {}).get("id") or ""),
                "classification": "blocked",
                "recovery_classification": "unreadable",
                "detail": f"the run could not be classified: {error}",
            }
        refusal = _queued_contract_refusal(pointer, row)
        if refusal is not None:
            row["contract_refusal"] = refusal
        rows.append(row)
    return rows


def _queued_contract_refusal(
    pointer: Mapping[str, Any], row: Mapping[str, Any]
) -> dict[str, str] | None:
    """The remedy for a queued request admission refused on its node contract.

    A lane hold, a queue-full refusal and a scope conflict all clear by
    themselves, and the classifier already leaves them on the waiting reading.
    A contract refusal does not: the request fails a property a dispatch checks
    before any worker exists, so the admission pass re-tests it on every pass
    and refuses it every time until the property is repaired. Leaving it on the
    waiting reading is what let a project's sections sit unlaunched while the
    obligation surface said they were merely waiting their turn.

    The property names are the refusal's own, so the row's reason tells a
    coordinator what to repair. The remedy follows from which properties
    failed: an editable one is cleared in place, keeping the request's place in
    the queue, while a plan-owned one leaves nothing to edit and the request is
    dropped after the section is repaired.

    A refusal that only one pass recorded is not this row at all. The stored
    contract is the authority, and a pass can read no authority or no measure
    for a request whose body it did not manage to read, so one refusal is
    evidence about the pass rather than about the request. Only
    passes that each read the request and each refused it agree about it; until
    they do, the request keeps the waiting reading and the next pass judges it
    afresh.
    """
    if str(pointer.get("phase") or "") != queue_admission.QUEUED_PHASE:
        return None
    if row.get("session_refusal"):
        # The classifier has already read this refusal as a condition of the
        # session and published its own remedy; it outranks this reading.
        return None
    failure = pointer.get("failure")
    if not failure:
        return None
    if not queue_admission._is_node_contract_refusal(failure):
        # A full lane names the same condition in its opening words, but an
        # occupying run finishing clears it: that one is a wait, not a repair.
        return None
    text = queue_admission._failure_text(failure)
    passes = int(pointer.get(queue_admission.CONTRACT_REFUSAL_PASSES_FIELD) or 0)
    if passes < queue_admission.CONTRACT_REFUSAL_CONFIRMATIONS:
        return None
    run_id = str(pointer.get("run_id") or "")
    properties = _CONTRACT_PROPERTY.findall(text)
    editable = bool(properties) and all(
        name in _EDITABLE_CONTRACT_PROPERTIES for name in properties
    )
    if editable:
        fields = sorted({_EDITABLE_CONTRACT_PROPERTIES[name] for name in properties})
        flags = [
            _QUEUE_EDIT_FIELD_FLAGS[field]
            for field in fields
            if field in _QUEUE_EDIT_FIELD_FLAGS
        ]
        detail = (
            "two admission passes each read this queued request and each "
            "refused it on its node contract, which no lane slot clears; the "
            "queue edit sets the field behind each named property "
            f"({', '.join(fields)}): {text}"
        )
        return {
            "detail": detail,
            "next_command": (
                f"reckon crew queue edit --run {run_id} " + " ".join(flags)
            ).strip()
            if flags
            else f"reckon crew queue edit --run {run_id}",
        }
    detail = (
        "two admission passes each read this queued request and each refused it "
        "on its node contract, which no lane slot clears; the named properties "
        "belong to the plan section the request was queued from, so repair the "
        f"section and dispatch it again: {text}"
    )
    return {"detail": detail, "next_command": f"reckon crew queue drop --run {run_id}"}


def _acknowledgements_in_force(
    project: str, *, now: datetime
) -> dict[str, dict[str, Any]]:
    """Return each run's recorded deferral that has not yet expired.

    A deferral is read from whichever store the run can own one in: the live
    pointer of a run still in flight, and the run's own file under the crew
    home once it has been promoted and no pointer is left. The promoted file is
    transient state, so reading it costs the acknowledgement and nothing of any
    project's committed history — a deliberate remainder of a promoted run is
    withheld exactly as a live run's is, and expires the same way.

    A deferral whose ``until`` has passed is not returned, and its file is
    removed by the same read that refuses it: the deferral excuses nothing and
    leaving it behind charges every later read for a record no reader can
    honour. A deferral whose ``until`` cannot be parsed as an instant is
    likewise not returned — an unreadable deadline is no excuse to withhold an
    obligation — but its file is left in place, because a sweep removes only
    what it can prove expired and an unreadable instant proves nothing.
    """
    in_force: dict[str, dict[str, Any]] = {}
    live_ids: set[str] = set()
    for pointer in _live_pointers(project):
        run_id = str(pointer.get("run_id") or "")
        live_ids.add(run_id)
        record = runs.run_acknowledgement(pointer)
        if not run_id or not record:
            stale = pointer.get(runs.ACKNOWLEDGEMENT_FIELD)
            if run_id and isinstance(stale, Mapping):
                runs.release_run_acknowledgement(run_id, stale)
            continue
        until = parse_utc(record.get("until"))
        if (
            until is not None
            and until > now
            and not _acknowledgement_condition_ended(record)
        ):
            in_force[run_id] = record
        else:
            runs.release_run_acknowledgement(run_id, record)
    for record in runs.recorded_promoted_acknowledgements(project):
        run_id = str(record.get("run_id") or "")
        if not run_id:
            continue
        if run_id in live_ids:
            runs.release_run_acknowledgement(run_id, record, promoted=True)
            continue
        until = parse_utc(record.get("until"))
        if until is None:
            # Nothing proves this record expired, so it is refused the duty it
            # proves: the run is owed, the file an operator wrote stays.
            continue
        if until > now and not _acknowledgement_condition_ended(record):
            in_force[run_id] = record
        else:
            runs.release_run_acknowledgement(run_id, record, promoted=True)
    return in_force


def _acknowledgement_condition_ended(record: Mapping[str, Any]) -> bool:
    """A met or unreadable condition no longer excuses a duty."""
    condition = record.get("until_condition")
    if condition is None:
        return False
    from reckon.crew import recovery_wait

    try:
        condition = runs._acknowledgement_condition(condition)
    except CrewError:
        return True
    observation = recovery_wait._run_wait_condition_probe(record, condition)
    return observation.get("state") == "met" or observation.get("answered") is False


def _without_discarded_runs(
    items: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Drop duties whose run a coordinator has already discarded.

    A discard writes its marker before the run's pointer goes, so a duty built
    from a record the run left behind — a launch failure, a refusal, a stale
    hold — would otherwise outlive the decision it asks for, and the command it
    prints would be the discard the coordinator has already run. The marker is
    the run's own account of its departure, read once per run a row names.

    A published payload is built without this derivation, so the hook that
    serves one applies the same rule to the rows it carries; the two read the
    same markers because the marker is the discard's own on-disk account of
    its departure, not a fact either surface computes.
    """
    from reckon.crew import promotion

    discarded: dict[str, bool] = {}
    kept: list[Mapping[str, Any]] = []
    for item in items:
        if item.get("kind") == UPSTREAM_RETIRED_DUTY_KIND:
            # The retirement duty is read from the marker itself, so the
            # discard it reports would otherwise delete the one row that
            # tells its owner the request departed and why.
            kept.append(item)
            continue
        run_id = str(item.get("run_id") or "")
        if run_id:
            if run_id not in discarded:
                discarded[run_id] = promotion.discard_recorded(run_id)
            if discarded[run_id]:
                continue
        kept.append(item)
    return kept


#: The readings that report one refused landing of one run. The lander records
#: the refusal on the run's pointer, and the promotion request for the same
#: attempt records it as failed, so a reader shown both spends an action on one
#: fact twice. Every other kind, a station sweep failure included, names a cause
#: of its own and is never folded into this one.
_REFUSED_LANDING_KINDS = frozenset({"landing-refused", "promotion-failed"})


def _one_item_per_run_and_cause(
    items: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Keep one duty per run for the readings that report one refused landing.

    The landing reading is preferred because it carries the guard and the
    remedy the lander recorded; the promotion reading of the same attempt
    names neither. A run whose only reading is the promotion failure keeps that
    row, so the fold drops a duplicate rather than a duty.
    """
    kept: list[Mapping[str, Any]] = []
    landing_at: dict[str, int] = {}
    for item in items:
        run_id = str(item.get("run_id") or "")
        kind = str(item.get("kind") or "")
        if not run_id or kind not in _REFUSED_LANDING_KINDS:
            kept.append(item)
            continue
        index = landing_at.get(run_id)
        if index is None:
            landing_at[run_id] = len(kept)
            kept.append(item)
            continue
        if kind == "landing-refused" and str(kept[index].get("kind") or "") != kind:
            kept[index] = item
    return kept


def _partition_acknowledged(
    items: list[dict[str, Any]],
    acknowledgements: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split duties into those still owed and those deliberately deferred."""
    owed: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    candidates = [
        candidate["deferred_duty"]
        if isinstance(candidate.get("deferred_duty"), dict)
        else candidate
        for candidate in items
    ]
    for item in measured_remedy_items(candidates, deferred_runs=acknowledgements):
        record = acknowledgements.get(str(item.get("run_id") or ""))
        if record is None:
            owed.append(item)
            continue
        deferred.append(
            {
                **item,
                "deferred_duty": item,
                "reason": str(record.get("reason") or ""),
                "until": str(record.get("until") or ""),
                **(
                    {"until_condition": record["until_condition"]}
                    if record.get("until_condition")
                    else {}
                ),
            }
        )
    return owed, deferred


def measured_remedy_items(
    items: Sequence[Mapping[str, Any]], *, deferred_runs: Iterable[str] = ()
) -> list[dict[str, Any]]:
    """Offer settlement commands only from the attempt's current evidence.

    Both the direct view and the station's snapshot partition here, so the
    hook renders the same decision without importing the derivation.
    """
    checked: list[dict[str, Any]] = []
    deferred = set(deferred_runs)
    for original in items:
        item = dict(original)
        command = str(item.get("next_command") or "")
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = []
        completing = "complete" in tokens and "crew" in tokens
        repairing = "repair" in tokens and "--status" in tokens and "complete" in tokens
        settlement_kind = item.get("kind") in {
            "landing-refused",
            "promotion-failed",
            "review-ready",
            "promotable-stale",
            HELD_BY_FINISHED_RUN_DUTY_KIND,
        }
        if not (completing or repairing or settlement_kind):
            checked.append(item)
            continue
        run_id = str(item.get("run_id") or "")
        if "--run" in tokens and tokens.index("--run") + 1 < len(tokens):
            run_id = tokens[tokens.index("--run") + 1]
        try:
            pointer = runs.read_pointer(run_id)
        except CrewError:
            pointer = {}
        if not pointer:
            if item.get("kind") == "promotion-failed" and run_id not in deferred:
                continue
            item["next_command"] = f"reckon crew observe --run {shlex.quote(run_id)}"
        elif not recovery_classification.completion_offer(pointer, repair=True):
            if settlement_kind:
                continue
            item["next_command"] = f"reckon crew observe --run {shlex.quote(run_id)}"
        elif (
            refusal := recovery_classification.refused_landing_remedy(pointer)
        ) is not None:
            item.pop("decision_for", None)
            item.pop("choices", None)
            item.pop("set_aside", None)
            item.update(refusal)
        elif not repairing:
            offered = recovery_classification._promotion_command(
                run_id, pointer, list(item.get("manifest_commits") or ())
            )
            if "--gate passed" in offered and tokens[:3] == [
                "reckon",
                "crew",
                "complete",
            ]:
                # Keep the caller's landing and disposition options once the
                # shared composer has established the passing verdict.
                if any(
                    argument == "--gate" or argument.startswith("--gate=")
                    for argument in tokens
                ):
                    item["next_command"] = re.sub(
                        r"--gate(?:\s+|=)\S+", "--gate passed", command
                    )
                else:
                    item["next_command"] = command + " --gate passed"
            elif _completes_without_landing(offered) and (
                item.get("kind") == "landing-refused"
                or (item.get("kind") == "promotion-failed" and "--land" in tokens)
            ):
                # The offer narrows to a not-run promotion when no suite arm
                # measured the head, and that promotion merges nothing. A
                # refused landing, and a failed request that asked to land, are
                # owed a landing; answered with that promotion the run ends with
                # its code off the primary branch, so the landing stays the
                # command the duty prints.
                pass
            else:
                item["next_command"] = offered
        if pointer:
            item["next_command"] = _landing_for_a_passing_head(
                str(item.get("next_command") or ""), pointer
            )
        # An action form from a cached snapshot describes its previous command.
        if "next_action" in item:
            item["next_action"] = item["next_command"]
        item.pop("next_action_form", None)
        checked.append(item)
    return checked


def _option_values(tokens: Sequence[str], option: str) -> list[str]:
    """Every value a repeated option carries, in either spelling."""
    prefix = f"{option}="
    values: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == option and index + 1 < len(tokens):
            values.append(tokens[index + 1])
            index += 2
            continue
        if token.startswith(prefix):
            values.append(token[len(prefix) :])
        index += 1
    return values


def _landing_for_a_passing_head(command: str, pointer: Mapping[str, Any]) -> str:
    """Name the landing a passing promotion of an unlanded head requires.

    ``crew complete --gate passed`` promotes a run as landed, and the verb
    refuses a head the primary branch does not carry unless ``--land`` is
    named. An obligation row replayed from a stored request keeps that
    request's own options, which carry no landing, so a run with a passing gate
    and nothing landed prints a command that is refused exactly as printed.

    The question is answered from the checkout's own primary branch, never the
    remote, so rendering a view stays a local read. A checkout with no remote
    configures no branch to be off and keeps the command as composed.
    """
    tokens = shlex.split(command)
    if tokens[:3] != ["reckon", "crew", "complete"]:
        return command
    if "--land" in tokens or "--dry-run" in tokens:
        return command
    if _option_values(tokens, "--gate") != ["passed"]:
        return command
    checkout = claim_repository(pointer)
    if checkout is None:
        return command
    from reckon.crew import merge, promotion_release

    remote = merge._run(checkout, "config", "--get", "remote.origin.url")
    if remote.returncode != 0 or not remote.stdout.strip():
        return command
    head = promotion_release._run_promoted_revision(
        pointer, _option_values(tokens, "--commit")
    )
    if not head:
        return command
    on_branch = recovery_classification._head_on_primary_branch(
        checkout, head, _utc_now().timestamp()
    )
    if on_branch is not False:
        return command
    return command + " --land"


def _scope_held_item(
    row: Mapping[str, Any],
    *,
    refusal: Mapping[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """The waiting duty one queued request owed a peer run's write claim.

    The holder's landing releases the request, so the row names the holder and
    the path it fences and publishes no command. ``next_command`` is emptied
    rather than dropped because the stable shape carries it for every kind.
    """
    item = _live_item(row, kind=SCOPE_HELD_DUTY_KIND, now=now)
    item["next_command"] = ""
    item["reason"] = str(refusal.get("detail") or "")
    item["holder_run_id"] = str(refusal.get("holder_run_id") or "")
    item["held_path"] = str(refusal.get("held_path") or "")
    return item


def _live_item(
    row: Mapping[str, Any],
    *,
    kind: str,
    now: datetime,
    pointer: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project one recovery row into the stable obligation shape.

    A kind whose remedy is a repair carries the classifier's own account of the
    refusal as its ``reason``, because "repair the waiting declaration" names
    nothing a session can act on without the text that says what the reader
    refused.
    """
    item = {
        "kind": str(kind),
        "run_id": str(row.get("run_id") or ""),
        "node": str(row.get("node") or ""),
        "plan": str(row.get("plan") or ""),
        "age_seconds": _row_age(row, now=now),
        "next_command": str(row.get("next_action") or ""),
    }
    # The instant this row's own evidence was observed at, so a reader holding
    # the row later measures its age again from here instead of repeating the
    # figure the classifier computed. It is the row's own stamp — the instant the
    # run reached its terminal state — never the moment of this pass: a batch
    # stamp would make every duty on one read share an observation time and turn
    # a row's age back into the batch clock's.
    observed = _row_observed_at(row)
    if observed:
        item[OBSERVED_AT_FIELD] = observed
    if kind in CLASSIFIER_DETAIL_DUTY_KINDS:
        item["reason"] = str(row.get("detail") or "")
    if kind == QUEUED_RUN_DUTY_KIND and pointer is not None:
        hold = _queued_hold(pointer)
        verdict = str(hold.get("verdict") or "")
        if verdict:
            reason = _verdicts.hold_reason(hold)
            item["reason"] = f"{verdict}: {reason}" if reason else verdict
            stamped = str(hold.get("recorded_at") or "").strip()
            if stamped:
                item["age_seconds"] = _seconds_since(stamped, now=now)
            remedy = str(hold.get("remedy") or "")
            item["next_command"] = remedy or f"wait: {item['reason']}"
    if kind == LAUNCH_FAILED_DUTY_KIND and row.get("ended_during_launch"):
        # A launch that recorded its own end before reaching a model leaves
        # nothing to continue: there is no session to resume and no work to
        # carry on. The classifier's remedy still names the command-and-PATH
        # repair, which is what a person does before trying the run again, but
        # the duty handed to a coordinator must name a command accepted for the
        # run as it stands, so it names the discard and carries the cause.
        run_id = str(item.get("run_id") or "")
        item["next_command"] = f"reckon crew discard --run {run_id}"
        launch_error = str(row.get("launch_error") or "").strip()
        if launch_error and launch_error not in item.get("reason", ""):
            item["reason"] = f"{item.get('reason') or ''} ({launch_error})".strip()
    return item


def _session_reachability(sessions: Iterable[str]) -> dict[str, bool | None]:
    """Whether a live harness process still carries each session.

    ``True`` and ``False`` are the harness's own answers. A session it keeps no
    record for is absent from the map and reads as unknown, never as ended:
    nothing observed that session, and an end is a fact that has to be seen to
    be reported. The harness reads its records once for every id named here.
    """
    wanted = {str(session) for session in sessions if str(session or "").strip()}
    if not wanted:
        return {}
    from reckon.crew import harness_sessions

    cache = _SWEEP_SESSION_REACHABILITY.get()
    if cache is None:
        cache = _VIEW_SESSION_REACHABILITY.get()
    if cache is None:
        return {
            session: address.get("reachable")
            for session, address in harness_sessions.addresses(wanted).items()
        }
    missing = wanted - cache.keys()
    if missing:
        for session, address in harness_sessions.addresses(missing).items():
            cache[session] = address.get("reachable")
        # A session the harness keeps no record for is unknown, never ended.
        for session in missing - cache.keys():
            cache[session] = None
    return {session: cache.get(session) for session in wanted}


def orphaned_refusal_readings(
    project: str,
    *,
    classified: Sequence[Mapping[str, Any]],
    pointers: Iterable[Mapping[str, Any]],
    now: datetime,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Refusals of observed-ended dispatchers and live project dispatchers.

    Dispatch ownership comes from live pointers and the ledger. A follower is
    only a reader. With no live dispatcher, the queue lists the refusal as
    set aside, independently of the lost-session threshold.
    """
    from reckon.crew import directory, lost_session_work
    from reckon.crew.lead_decisions import request_identity

    pointers = list(pointers)
    identities = {
        str(pointer.get("run_id") or ""): request_identity(pointer)
        for pointer in pointers
    }
    candidates = [
        row
        for row in classified
        if str(row.get("classification") or "") == "queued"
        and (row.get("session_refusal") or row.get("contract_refusal"))
    ]
    named = {str(row.get("run_id") or "") for row in candidates}
    # A queue hold does not answer a session's outstanding refusal. Read that
    # refusal on held requests too, using the same remedy classifier.
    for pointer in pointers:
        run_id = str(pointer.get("run_id") or "")
        if run_id in named or pointer.get("phase") != "held":
            continue
        refusal = recovery_classification._queued_failure_remedy(pointer)
        plan, section = identities.get(run_id, ("", ""))
        row = {
            **pointer,
            "node": str((pointer.get("node") or {}).get("id") or ""),
            "plan": plan,
            "section": section,
            "classification": "queued",
            "session_refusal": refusal,
        }
        contract = _queued_contract_refusal(pointer, row)
        if refusal or contract:
            candidates.append({**row, "contract_refusal": contract})
    reachability = _session_reachability(
        str(row.get("session") or "") for row in candidates
    )
    items = [
        _orphaned_refusal_item(
            {
                **row,
                "section": identities.get(str(row.get("run_id") or ""), ("", ""))[1],
            },
            now=now,
        )
        for row in candidates
        if reachability.get(str(row.get("session") or "")) is False
        and not session_usage_paused(str(row.get("session") or ""))
    ]
    if not items:
        lost_session_work.refresh_orphaned_refusals(project, [], moment=now)
        return [], set()
    project_sessions = directory.dispatching_sessions(project, pointers)
    project_reachability = _session_reachability(project_sessions)
    live_sessions = {
        session
        for session in project_sessions
        if project_reachability.get(session) is True
    }
    lost_session_work.refresh_orphaned_refusals(
        project, items if not live_sessions else [], moment=now
    )
    return items, live_sessions


def _orphaned_refusal_item(row: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """One refused request whose dispatching session has ended, as a duty row.

    The row keeps the refusal's own remedy, because that is the command that
    clears it whoever runs it, and adds the one fact the session that reads it
    cannot otherwise know: which session ended and left the request behind.
    """
    refusal = row.get("session_refusal") or row.get("contract_refusal") or {}
    ended_session = str(row.get("session") or "")
    run_id = str(row.get("run_id") or "")
    item = _live_item(row, kind=ORPHANED_REFUSAL_DUTY_KIND, now=now)
    detail = str(refusal.get("detail") or row.get("detail") or "").strip()
    item["reason"] = (
        f"the session that dispatched this request ({ended_session!r}) has ended, "
        f"so no live coordinator was told of its refusal: {detail}"
    ).strip()
    item["next_command"] = (
        str(refusal.get("next_command") or "") or f"reckon crew discard --run {run_id}"
    )
    item["ended_session"] = ended_session
    item["section"] = str(row.get("section") or "")
    recorded_at = str(refusal.get("recorded_at") or "").strip()
    if recorded_at:
        item["age_seconds"] = _seconds_since(recorded_at, now=now)
    return item


def _orphaned_refusals_for_session(
    items: Sequence[Mapping[str, Any]],
    *,
    project_live_sessions: Iterable[str],
    session: str,
) -> list[dict[str, Any]]:
    """List orphaned refusals only for live dispatchers in this project."""
    live = set(project_live_sessions)
    return [dict(item) for item in items if session in live]


def _route_defaulted_items(
    classified: Sequence[Mapping[str, Any]],
    pointers: Mapping[str, Mapping[str, Any]],
    *,
    session: str,
    now: datetime,
) -> list[dict[str, Any]]:
    """The live runs a failed pick placed on a default lane.

    A pick that failed rather than answered leaves dispatch with the configured
    default as its only placement, and the selection records the step it gave up
    in. That marker reaches no reader otherwise: the run is working, so no
    recovery reading owes it a duty, and a coordinator sees a run on a lane the
    router never chose with nothing saying why. The row carries the step and the
    failure's own text, and is listed for as long as the pointer stands.
    """
    items: list[dict[str, Any]] = []
    for row in classified:
        run_id = str(row.get("run_id") or "")
        if not run_id:
            continue
        owner = str(row.get("session") or "")
        if owner and owner != session:
            continue
        pointer = pointers.get(run_id)
        if pointer is None:
            continue
        selection = runs.dispatch_field(pointer, "picker_selection")
        if not isinstance(selection, Mapping):
            continue
        defaulted = selection.get("route_defaulted")
        if not isinstance(defaulted, Mapping):
            continue
        item = _live_item(row, kind=ROUTE_DEFAULTED_DUTY_KIND, now=now)
        item["route_step"] = str(defaulted.get("step") or "")
        item["reason"] = str(defaulted.get("detail") or "")
        items.append(item)
    return items


def admission_verdicts() -> dict[str, dict[str, Any]]:
    """The most recent admission verdict recorded for each queued request.

    Read once per obligations build and handed to every queued row that build
    makes, so a request's stall is decided from one reading of the log rather
    than one read per request, and two rows in one build cannot disagree about
    what the pass last decided. The last line naming a request wins, which is
    how a stall clears: the pass that launches the request records a later
    verdict against it. A log that cannot be read yields no verdicts, because
    the absence of a record is not a record of a stall.
    """
    path = runs.crew_home() / queue_admission.ADMISSION_VERDICT_LOG
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    verdicts: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        for row in record.get("pointers") or ():
            if not isinstance(row, Mapping):
                continue
            run_id = str(row.get("run_id") or "")
            if run_id:
                verdicts[run_id] = dict(row)
    return verdicts


def recent_upstream_retirements() -> list[dict[str, Any]]:
    """The newest upstream retirements an admission pass recorded.

    A retired request has no pointer left to read, so the pass's own record is
    the only account of it. Every pass writes a record, and a pass that retired
    nothing carries an empty list, so the newest non-empty list is the answer: a
    retirement stays readable through the idle passes that follow it rather than
    surviving only one line of the log. It is replaced when another pass retires
    a request.
    """
    path = runs.crew_home() / queue_admission.ADMISSION_VERDICT_LOG
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in reversed(text.splitlines()):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        retired = record.get("retired")
        if not isinstance(retired, list) or not retired:
            continue
        return [dict(row) for row in retired if isinstance(row, Mapping)]
    return []


def _newest_launch_attempt(pointer: Mapping[str, Any] | None) -> datetime | None:
    """The instant a request's newest launch attempt began, or ``None``.

    A launch writes its own clock on the pointer, as ``attempt_started_at`` or
    ``launched_at``, and only a request carrying one has been launched at all.
    The instant read is the classifier's own,
    :func:`recovery._attempt_started_seconds`, so this view and the
    classification it rests on cannot disagree about which attempt a request is
    on: that derivation also reads the attempt record beside the run, because a
    resume publishes the new attempt there before it rewrites the pointer, and
    the pointer alone then still dates the attempt that already ended.

    A request with neither stamp has only waited in the queue. It is not
    launched, whatever an attempt record in its run directory says: that record
    is written when the dispatch is prepared, so a request still waiting its
    turn carries one stamped at the moment the dispatch was prepared.
    """
    if not pointer:
        return None
    if (
        parse_utc(pointer.get("attempt_started_at")) is None
        and parse_utc(pointer.get("launched_at")) is None
    ):
        return None
    started = recovery._attempt_started_seconds(pointer)
    if started is not None:
        return datetime.fromtimestamp(started, UTC)
    return None


def _launch_worker_alive(pointer: Mapping[str, Any]) -> bool:
    """Whether the run a stale ``queued`` label still describes has a live worker.

    A request that launched keeps the phase its launcher wrote until the
    supervisor advances it, so a queued label beside a live worker is a request
    the lane is running rather than one it is still holding.
    """
    if _newest_launch_attempt(pointer) is None:
        return False
    try:
        alive, _proven = recovery.local_liveness(pointer)
    except Exception:  # noqa: BLE001 - a liveness probe must not fail the fleet
        return False
    return alive is True


def _stalled_item(
    row: Mapping[str, Any],
    *,
    stall: Mapping[str, Any],
    now: datetime,
    pointer: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The duty a request admission has stalled owes the session that queued it.

    The stage is the pass's own: the one the request is owed, with that stage's
    duration on the last pass, so a reader learns which of release, launch and
    land to look at rather than only that the wait is overdue. The age is timed
    from the newest launch attempt when there is one, because a stall the pass
    recorded before the request launched would otherwise age from the instant
    the request was queued — reporting a run the lane has already tried as stuck
    since it was stored. A request whose attempt has no recorded launch
    keeps the pass's own admissible age. The action names the two things a
    coordinator can do with a request the lane owns: move it up the queue, or
    withdraw it.
    """
    item = _live_item(row, kind=STALLED_RUN_DUTY_KIND, now=now)
    attempt_started = _newest_launch_attempt(pointer)
    age = stall.get("age_seconds")
    if attempt_started is not None:
        age = (now - attempt_started).total_seconds()
    if isinstance(age, (int, float)) and not isinstance(age, bool):
        item["age_seconds"] = max(0, int(age))
    stage = str(stall.get("stage") or "")
    if stage:
        item["stage"] = stage
    stage_seconds = stall.get("stage_seconds")
    if isinstance(stage_seconds, (int, float)) and not isinstance(stage_seconds, bool):
        item["stage_seconds"] = round(float(stage_seconds), 3)
    run_id = str(item.get("run_id") or "")
    item["next_command"] = (
        f"stalled at the {stage or 'admission'} stage: admission could launch it "
        f"and did not — reprioritise it with `reckon crew queue reprioritise "
        f"--run {run_id} --priority 0`, or drop it"
    )
    return item


def _producer_gone_item(row: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """The duty a waiting run owes when nothing alive can end its wait.

    Every field is the classifier's own evidence rather than a second
    derivation: the probe vector, the value it last reported, the terminal
    states it was waiting for and how long that value has stood still. The
    action names the two remedies left — carry the wait past the end of the
    run's own process, or discard the run — because no sweep will lift it and
    the session is the only thing that can decide.
    """
    item = _live_item(row, kind=PRODUCER_GONE_DUTY_KIND, now=now)
    item["reason"] = str(row.get("detail") or "")
    wait = row.get("external_wait")
    wait = wait if isinstance(wait, Mapping) else {}
    probe = wait.get("probe")
    if probe:
        item["probe"] = " ".join(str(part) for part in probe)
    observed = row.get("wait_observed")
    if observed is not None:
        item["observed"] = str(observed)
    terminal = wait.get("terminal")
    if terminal:
        item["terminal"] = list(terminal)
    verdict = wait.get("producer_gone")
    verdict = verdict if isinstance(verdict, Mapping) else {}
    still = verdict.get("still_seconds")
    if isinstance(still, (int, float)) and not isinstance(still, bool):
        item["still_seconds"] = int(still)
    run_id = str(item.get("run_id") or "")
    item["next_command"] = (
        f"reckon crew resume --run {run_id} --advice continue, or "
        f"reckon crew discard --run {run_id}"
    )
    return item


def _repair_round_in_flight(
    pointer: Mapping[str, Any], *, process_alive: bool | None
) -> Mapping[str, Any] | None:
    """The open repair round with a live attempt, or ``None``.

    The record is the reflex's own account of the round it acted on. Only an
    opening status means work is under way: a round the reflex held, declined,
    refused or exhausted produced no worker answering it, so it names nothing in
    flight however recently it was written. The record's ``round_id`` is the run
    at the revision its review read, which is both the round's identity and the
    key to the stored review that raised the finding. A round counts as in flight
    only when its attempt process is known to be alive, so every reader asks this
    owner for the complete verdict.
    """
    if process_alive is not True:
        return None
    dispatch = pointer.get(recovery_review_dispatch.REPAIR_DISPATCH_FIELD)
    if not isinstance(dispatch, Mapping):
        return None
    if (
        str(dispatch.get("status") or "")
        not in recovery_review_dispatch.REPAIR_ROUND_OPENING_STATUSES
    ):
        return None
    if not str(dispatch.get("round_id") or ""):
        return None
    return dispatch


def _repair_round_head(dispatch: Mapping[str, Any]) -> str:
    """The reviewed head a round is keyed to, from its ``<run>@<head>`` id."""
    round_id = str(dispatch.get("round_id") or "")
    return round_id.rpartition("@")[2] if "@" in round_id else ""


def _round_finding_text(review: Mapping[str, Any]) -> str:
    """The finding text a round was composed to answer, or empty.

    A blocking finding is what opens a round, so the first one that states a
    claim is the one the coordinator is owed sight of. A record whose findings
    are all non-blocking or unstated names none, and the row then carries the
    round without inventing a finding for it.
    """
    for finding in repair_module.blocking_findings(review):
        text = str(finding.get("text") or "").strip()
        if text:
            return text
    return ""


def _repair_round_item(
    project: str,
    row: Mapping[str, Any],
    pointer: Mapping[str, Any] | None,
    *,
    now: datetime,
) -> dict[str, Any] | None:
    """The row a reviewed run owes a coordinator while its repair round runs.

    A review that files a blocking finding resumes the reviewed run's own worker
    with the findings as advice, so the run is working again at the revision it
    had already delivered and the classifier has no duty to project for it. The
    coordinator is left unable to tell a round answering a finding from a
    delivery waiting to be promoted, which is the state this row separates: it
    names the review that raised the finding, the finding itself and the worker
    pid answering it.

    The round is in flight only while that worker is alive. A round that has
    delivered has moved the run's head past the reviewed revision, where the
    ordinary review duty for the new head stands again; a round whose worker has
    ended without delivering is the reflex's to retry, and reads through the
    classifier's own remedy rather than as work under way.

    The row carries no command: the reflex owns the round and re-fires when it
    ends, so there is nothing here for the coordinator to run.
    """
    if pointer is None:
        return None
    dispatch = _repair_round_in_flight(pointer, process_alive=row.get("process_alive"))
    if dispatch is None:
        return None
    item = _live_item(row, kind=REPAIR_ROUND_DUTY_KIND, now=now)
    item["next_command"] = ""
    item["round_id"] = str(dispatch.get("round_id") or "")
    pid = pointer.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool):
        item["pid"] = pid
    head = _repair_round_head(dispatch)
    review: Mapping[str, Any] | None = None
    if head:
        review, _also = _selected_review(
            project, str(row.get("run_id") or ""), head, tree=None
        )
    if review is not None:
        reviewer = str(review.get("review_run_id") or "").strip()
        if reviewer:
            item["review_run_id"] = reviewer
        finding = _round_finding_text(review)
        if finding:
            item["finding"] = finding
    item["reason"] = (
        "an automatic repair round is in flight: the review raised a blocking "
        "finding and resumed this run's own worker to answer it, so the round "
        "owns the work until it delivers"
    )
    return item


def _queued_item(
    row: Mapping[str, Any],
    *,
    placements: Mapping[str, Mapping[str, int]],
    now: datetime,
    verdicts: Mapping[str, Mapping[str, Any]] | None = None,
    pointer: Mapping[str, Any] | None = None,
    awaited_review: str = "",
) -> dict[str, Any]:
    """The waiting duty one queued request owes the session that dispatched it.

    It carries the place the admission pass would launch it at when the
    ordering resolved one. Both producers of a session's payload — the
    derivation and the slice a sweep publishes — build a queued row through
    here, so neither lists a queued request the other omits. A refusal naming a
    condition of the session is not built here: that one is the session's own
    duty and is listed under its own kind by each caller before the ordering
    is read, which is what keeps a refusal from costing an ordering that
    cannot be resolved.

    ``verdicts`` is the build's single reading of the admission verdict log. A
    request the pass recorded as stalled is built as a stalled row instead of a
    plain queued one, and only while the request still reads as queued: a
    request that has moved on to another phase is owed its own duty, not one
    left behind by a verdict written before the move.

    ``awaited_review`` names a plan review of the request's plan that is already
    live or queued for the same session. That sentence is the whole wait: the
    refusal's remedy — composing the review — would only queue a duplicate, so
    the row reads as a wait the session cannot shorten and states which review
    ends it. A stall verdict is set aside while the review is in flight for the
    same reason, because the pass having turned the request over is not what the
    session is waiting on.
    """
    run_id = str(row.get("run_id") or "")
    refusal = row.get("contract_refusal")
    if isinstance(refusal, Mapping):
        # The refusal outranks the queue place: a request the admission pass
        # refused on its contract has no launch to wait its turn for.
        item = _live_item(row, kind=QUEUED_CONTRACT_REFUSED_DUTY_KIND, now=now)
        item["reason"] = str(refusal.get("detail") or "")
        item["next_command"] = str(refusal.get("next_command") or "")
        return item
    stall = None if awaited_review else (verdicts or {}).get(run_id)
    if (
        isinstance(stall, Mapping)
        and str(stall.get("verdict") or "") == queue_admission.STALL_VERDICT
        and str(row.get("phase") or "") == queue_admission.QUEUED_PHASE
    ):
        return _stalled_item(row, stall=stall, now=now, pointer=pointer)
    item = _live_item(row, kind=QUEUED_RUN_DUTY_KIND, now=now, pointer=pointer)
    if (
        pointer is not None
        and _newest_launch_attempt(pointer) is None
        and not _queued_hold(pointer).get("verdict")
    ):
        # A request nothing has ever tried to launch is waiting, not stalled,
        # and its wait is as long as its time in the queue. The classifier row
        # of a request that has not launched carries no age of its own, so
        # without this the row reports a request queued for a week as fresh.
        queued_at = parse_utc(pointer.get("queued_at"))
        if queued_at is not None:
            item["age_seconds"] = max(0, int((now - queued_at).total_seconds()))
    placement = placements.get(str(row.get("run_id") or ""))
    if placement is not None:
        hold_reason = item.get("reason")
        item.update(placement)
        if hold_reason:
            item["reason"] = hold_reason
        else:
            item["next_command"] = (
                f"waiting for a lane slot: position {placement['position']} "
                f"of the queued requests, rank {placement['rank']} among "
                f"this session's"
            )
    if awaited_review:
        plan = str(row.get("plan") or "")
        named = (
            f"this request is refused for a plan review of {plan} that is "
            f"already live or queued as run {awaited_review}; composing it "
            "again would only queue a duplicate"
        )
        previous = str(item.get("reason") or "")
        item["reason"] = f"{previous}; {named}" if previous else named
        item["review_run_id"] = awaited_review
        item["next_command"] = (
            f"wait: the live or queued plan review {awaited_review} of {plan} "
            "ends this request's refusal"
        )
    return item


def _plan_review_this_request_awaits(
    pointer: Mapping[str, Any] | None,
    live_pointers: Iterable[Mapping[str, Any]],
    session: str,
) -> str:
    """The live or queued plan review a refused request is waiting on, or ``""``.

    A ``plan-review-missing`` refusal is not a defect the session has to repair:
    the remedy it publishes is the command that composes the review, so running
    it while one is already composed only queues a duplicate. When this session
    already has a review of the same plan live or queued, that review is what
    ends the refusal and the request is a wait rather than a duty.

    The refusal is read from the class the admission pass stamps at the head of
    the stored failure, through the reader that owns that stamp, rather than
    from the sentence a remedy composes around it. The review itself is looked
    up by the reader that owns that question, the one the dispatch lock and the
    preview already consult, so a preview, a lock and this view cannot answer
    differently about which review stands for a plan. A review another session
    composed does not clear this one's refusal, because the recovery reading of
    a run is its own session's business.
    """
    pointer = pointer or {}
    node = pointer.get("node")
    failure = pointer.get("failure")
    if not failure or not isinstance(node, Mapping):
        return ""
    stamped = recovery_classification._stamped_refusal_class(
        queue_admission._failure_text(failure)
    )
    if stamped != PlanReviewMissingError.__name__:
        return ""
    plan = str(node.get("plan") or "")
    if not plan:
        return ""
    return recovery_review_dispatch._standing_plan_review(
        str(pointer.get("project") or ""),
        plan,
        session=session,
        pointers=list(live_pointers),
    )


def _queued_plan_refusal(pointer: Mapping[str, Any] | None) -> dict[str, str] | None:
    """The refusal a plan fact stamped on a queued request, and its remedy.

    The admission pass records ``PermanentLaunchRefusal`` for a section declared
    done, a terminal plan, or a section the plan no longer carries. Retrying
    cannot clear any of them, so the request is held until its plan changes and
    the duty names both the refusal and that change. The failure text carries
    the reason and the remedy the refusal composed, so the two are read from it
    rather than spelled again here.
    """
    pointer = pointer or {}
    failure = pointer.get("failure")
    if not failure:
        return None
    from reckon.crew.admission import holds as admission_holds

    if not admission_holds._is_permanent_launch_refusal(failure):
        return None
    text = admission_holds._failure_text(failure)
    detail, _, remedy = text.partition("; ")
    return {
        "detail": detail,
        "next_command": remedy.strip(),
        "recorded_at": str(pointer.get("failure_at") or ""),
    }


def _queued_row_item(
    row: Mapping[str, Any],
    *,
    placements: Mapping[str, Mapping[str, int]]
    | Callable[[], Mapping[str, Mapping[str, int]]],
    verdicts: Mapping[str, Mapping[str, Any]] | None,
    pointer: Mapping[str, Any] | None,
    live_pointers: Iterable[Mapping[str, Any]],
    session: str,
    now: datetime,
) -> dict[str, Any]:
    """The one reading of a queued row that both payload producers list.

    A queued request is normally a wait on the lane and is built by
    :func:`_queued_item`. Two refusals change that reading: one the session
    must repair, which is its own duty, and a missing plan review that another
    run is already composing, which is still a wait. Which of the three a row
    is, is decided here and nowhere else, so the derivation and the published
    slice cannot disagree about the same row — the snapshot is a slice of this
    view, and a second spelling of the decision is how a slice comes to list a
    request the view does not.

    ``placements`` may be a mapping or a callable returning one, so a producer
    that holds the ordering for a whole pass can hand it over and one that has
    to read it per row can resolve it only for a row that needs it.
    """
    plan_refusal = _queued_plan_refusal(pointer)
    if plan_refusal is not None:
        # A plan fact outranks every other reading: no review and no session
        # condition changes it, and it is the cause every request waiting on
        # this one inherits.
        item = _live_item(row, kind=QUEUED_PLAN_REFUSED_DUTY_KIND, now=now)
        item["reason"] = plan_refusal["detail"]
        item["next_command"] = plan_refusal["next_command"] or item.get(
            "next_command", ""
        )
        stamped = plan_refusal["recorded_at"]
        if stamped:
            item["age_seconds"] = _seconds_since(stamped, now=now)
        return item
    awaited = _plan_review_this_request_awaits(pointer, live_pointers, session)
    if awaited:
        ordered = placements() if callable(placements) else placements
        return _queued_item(
            row,
            placements=ordered,
            now=now,
            verdicts=verdicts,
            pointer=pointer,
            awaited_review=awaited,
        )
    if row.get("session_refusal"):
        refusal = row.get("session_refusal")
        if isinstance(refusal, Mapping) and str(refusal.get("holder_run_id") or ""):
            return _scope_held_item(row, refusal=refusal, now=now)
        item = _live_item(row, kind=QUEUED_AWAITING_SESSION_DUTY_KIND, now=now)
        if isinstance(refusal, Mapping):
            # The classification detail is replaced by a stuck sentence whenever
            # the pass's last recorded verdict is old enough to read as stuck,
            # and that sentence is about the phase rather than about the refusal
            # that stops the launch. The refusal is the later answer to the same
            # question — the session's own condition, with the command that
            # clears it — so it is what the row says, with its age measured from
            # the instant that refusal was recorded.
            detail = str(refusal.get("detail") or "")
            if detail:
                item["reason"] = detail
                item["next_command"] = str(refusal.get("next_command") or "")
                stamped = str(refusal.get("recorded_at") or "").strip()
                if stamped:
                    item["age_seconds"] = _seconds_since(stamped, now=now)
        return item
    ordered = placements() if callable(placements) else placements
    return _queued_item(
        row, placements=ordered, now=now, verdicts=verdicts, pointer=pointer
    )


def _published_worker_slots(session: str) -> Any:
    """The session's share of the local lane's published admission block.

    The lane's router publishes each session's fair share as ``worker_slots``;
    the session's own entry is the figure the refusal was about, and the
    new-session and lane-wide shares stand in when the map lists no entry for
    it. An unreadable document, or a block publishing no figure, reads as
    ``"unknown"``: absence of a published figure is not a published zero.
    """
    from reckon.crew import lane_document, paid_lanes

    try:
        document = json.loads(paid_lanes.local_lane_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    admission = lane_document.read_lane_admission(document)
    listed = (
        admission.get("sessions", {}).get(session)
        if admission.get("sessions_present")
        else None
    )
    candidates = [
        listed.get("worker_slots") if isinstance(listed, Mapping) else None,
        (
            admission.get(lane_document.ADMISSION_NEW_SESSION_WORKER_SLOTS_KEY)
            if admission.get("present")
            else None
        ),
        admission.get(lane_document.ADMISSION_WORKER_SLOTS_KEY),
    ]
    for value in candidates:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return "unknown"


def _queued_review_fields(
    pointer: Mapping[str, Any],
    *,
    head: str,
    now: datetime,
    live_pointers: Sequence[Mapping[str, Any]],
    placements: Mapping[str, Mapping[str, int]],
) -> dict[str, Any] | None:
    """The queued reading of this run's review, or None.

    Two things mean the review is waiting rather than missing, and both are
    read here so the two carry one kind: an attempt the lane refused as paused,
    which the reflex still owns and retries inside its bound, and a review run
    the lane accepted into its queue and has not launched yet. The second has
    no stored record, so it is the wait the absence of a review would otherwise
    misreport as work the coordinator skipped.
    """
    refused = _refused_review_fields(pointer, head=head, now=now)
    if refused is not None:
        return refused
    return _queued_review_run_fields(
        pointer,
        head=head,
        live_pointers=live_pointers,
        placements=placements,
    )


def _refused_review_fields(
    pointer: Mapping[str, Any], *, head: str, now: datetime
) -> dict[str, Any] | None:
    """The queued reading of a review the lane refused, or None.

    The reflex records every attempt on the run it acted for, dated and naming
    the head it composed for, so a refusal is read from that record rather than
    inferred from an absent review. Only a paused refusal is queued: any other
    refusal is a defect the coordinator must see. A refusal about an earlier
    revision no longer speaks for the head the run carries, and one older than
    the bound has had its chance to be retried, so both fall back to the
    missing reading.
    """
    record = pointer.get(recovery.REVIEW_DISPATCH_FIELD)
    if not isinstance(record, Mapping):
        return None
    if str(record.get("status") or "") != REVIEW_LANE_PAUSED_STATUS:
        return None
    refused_at = parse_utc(record.get("at"))
    if refused_at is None:
        return None
    age = (now - refused_at).total_seconds()
    if age < 0 or age > REVIEW_QUEUED_BOUND_SECONDS:
        return None
    if not recovery._review_head_covers(str(record.get("head") or ""), head):
        return None
    session = str(pointer.get("session") or "")
    slots = _published_worker_slots(session)
    stamp = str(record.get("at") or "")
    return {
        "refused_at": stamp,
        "worker_slots": slots,
        "next_command": (
            f"the lane refused this review dispatch at {stamp} "
            f"(session worker slots: {slots}); the reflex retries for up to "
            f"{REVIEW_QUEUED_BOUND_SECONDS // 60}m"
        ),
    }


def _queued_review_run_fields(
    pointer: Mapping[str, Any],
    *,
    head: str,
    live_pointers: Sequence[Mapping[str, Any]],
    placements: Mapping[str, Mapping[str, int]],
) -> dict[str, Any] | None:
    """The queued review run waiting to launch for this run, or None.

    A review dispatched into the lane's queue is a live pointer carrying the
    queue phase and naming the run it was composed for; it has written no
    record, so nothing in the review store answers for it. It is the same wait
    a refused attempt describes, so it reads as the same kind rather than as a
    queued request of its own: the coordinator sees one duty, not two.

    Which review stands for this run's head is read from
    :func:`reckon.crew.recovery._review_in_flight`, the one recognition the
    reflex itself uses, so a review's subject and head are decided in one place
    and this view cannot recognise a review the reflex does not. That reader is
    handed the view's own pointer snapshot rather than reading the directory
    again, narrowed to the pointers still waiting in the queue. The narrowing
    is what keeps this wait distinct from a review that has launched: that one
    is in flight and suppresses the duty upstream, and it must not be able to
    answer here in place of the queued request beside it, nor make the run read
    as though only the launched review existed.

    The place travels from the admission pass's own ordering, for the same
    reason a queued request's does — this view must not be able to disagree
    with the lane about which request goes first. A pointer whose ``queued_at``
    is unreadable publishes no ``queued_at`` of its own, and no place either:
    the ordering cannot place it, so the reading withholds both rather than
    substituting the read time, which would report a dispatch instant that
    never happened.
    """
    queued = [
        candidate
        for candidate in live_pointers
        if str(candidate.get("phase") or "") in REVIEW_REQUEST_WAITING_PHASE
    ]
    review_run_id = _in_flight_review(pointer, queued)
    if not review_run_id:
        return None
    review_pointer = next(
        (
            candidate
            for candidate in queued
            if str(candidate.get("run_id") or "") == review_run_id
        ),
        None,
    )
    if review_pointer is None:
        return None
    fields: dict[str, Any] = {}
    queued_at = parse_utc(review_pointer.get("queued_at"))
    if queued_at is not None:
        fields["queued_at"] = queued_at.isoformat()
    placement = placements.get(review_run_id)
    if placement is not None:
        fields.update(placement)
        fields["next_command"] = (
            f"a review is queued for this run at position {placement['position']} "
            f"of the queued requests, rank {placement['rank']} among this "
            "session's"
        )
    else:
        fields["next_command"] = _waiting_review_command(review_pointer)
    return fields


def _waiting_review_command(review_pointer: Mapping[str, Any] | None) -> str:
    """The sentence a review's wait carries when it holds no queue place.

    Only a request in the lane's own queue has a place to report. One the
    admission service has parked — held on a gate, or waiting on an upstream
    its section names — stands in no order, so the duty names the wait it is
    actually in and quotes the reason the request carries for the hold, rather
    than reporting an admission queue it is not in.
    """
    if not isinstance(review_pointer, Mapping):
        return "a review is waiting for this run in the queue, awaiting a lane slot"
    phase = str(review_pointer.get("phase") or "")
    if (
        phase not in REVIEW_REQUEST_WAITING_PHASE
        or phase == queue_admission.QUEUED_PHASE
    ):
        return "a review is queued for this run, awaiting a lane slot"
    reason = _waiting_review_reason(review_pointer)
    sentence = f"a review is waiting for this run in the queue (phase: {phase})"
    return f"{sentence}: {reason}" if reason else sentence


def _waiting_review_reason(review_pointer: Mapping[str, Any]) -> str:
    """The reason a parked request gives for its wait, or empty."""
    hold = review_pointer.get("queue_hold")
    if isinstance(hold, Mapping):
        reason = str(hold.get("reason") or "").strip()
        if reason:
            return reason
    return str(review_pointer.get("reason") or "").strip()


def _selected_review(
    project: str, run_id: str, head: str, *, tree: Path | None
) -> tuple[dict[str, Any] | None, str]:
    """Select one run's review again only when its indexed entries move."""
    key = (
        project,
        run_id,
        head,
        str(tree or ""),
        review_records.review_entries_signature(project, run_id),
    )
    return review_records.memoised_read(
        "obligation_review_selection",
        key,
        lambda: recovery.select_review_for_head(project, run_id, head, tree=tree),
    )


def _plan_state_signature(record: Mapping[str, Any]) -> tuple[Any, ...] | None:
    """A cheap change token for the plan the run's review tier reads.

    The tier's capability risk is declared on the plan or its section, so a
    plan write can move the tier without any run input moving. The token is the
    plan document's stat identity — the same resolution a store read makes, one
    ``stat`` rather than a parse — falling back to the project's published
    write generation when no document is named. ``None`` means no token could
    be built, so the caller computes the tier rather than trusting a cache it
    cannot invalidate.
    """
    project = str(record.get("project") or "")
    plan = str((record.get("node") or {}).get("plan") or "")
    if not project or not plan:
        return None
    root: str | Path | None = str(record.get("repo") or "") or None
    authority = record.get("authority")
    if isinstance(authority, Mapping):
        plan_authority = authority.get("plan")
        if isinstance(plan_authority, Mapping) and plan_authority.get("repository"):
            root = str(plan_authority["repository"])
    try:
        path = _store._resolve_html_file(project, plan, root, "plan")
        if path is not None:
            return ("file", file_memo.file_signature(path))
    except OSError:
        pass
    try:
        return ("generation", _store.read_write_generation(project))
    except OSError:
        return None


def _review_tier_key(
    row: Mapping[str, Any],
    pointer: Mapping[str, Any],
    *,
    head: str,
    tree: Path | None,
) -> tuple[Any, ...] | None:
    """The inputs one run's review tier is decided from, as a cache key.

    The tier reads the run's changed paths and lines at its head (git objects
    beneath the tree), its declared spec level and section, the manifest it
    cites when it cites no commit, and the risk declared for its section. So
    the key carries the resolved head and tree, the cited commits, the manifest's
    stat identity and the plan-state token. A run whose head, manifest or plan
    state moves gets a new key and its tier is recomputed; every other run's key
    is the one the previous tick stored.
    """
    run_id = str(row.get("run_id") or "")
    if not run_id:
        return None
    plan_signature = _plan_state_signature(pointer)
    if plan_signature is None:
        return None
    node = pointer.get("node")
    node = node if isinstance(node, Mapping) else {}
    manifest_path = str(pointer.get("manifest_path") or "")
    manifest_signature: tuple[int, ...] | None = None
    if manifest_path:
        try:
            manifest_signature = file_memo.file_signature(manifest_path)
        except OSError:
            manifest_signature = None
    return (
        run_id,
        head,
        str(tree or ""),
        tuple(str(commit) for commit in (row.get("manifest_commits") or [])),
        manifest_signature,
        str(node.get("spec_level") or ""),
        str(node.get("section") or ""),
        plan_signature,
    )


def _clear_cached_obligation_inputs() -> None:
    """Drop every memoised per-run derivation, so the next read recomputes."""
    _INDEX_LAG_READINGS.clear()
    _SOURCE_CLEAN_READINGS.clear()
    with _HELD_READ_LOCK:
        _HELD_RECORD_READS.clear()
        _HELD_REGISTRY_READS.clear()
        _HELD_RETRY_GENERATIONS.clear()
    file_memo.clear()


def _review_tier_for_duty(
    row: Mapping[str, Any],
    pointer: Mapping[str, Any],
    *,
    head: str,
    tree: Path | None,
) -> str:
    """The run's review tier, read through the resolver the sweep itself uses.

    The tier rule belongs to promotion, so it is read through
    :func:`reckon.crew.recovery._sweep_review_tier`, which calls the same
    resolver promotion's gate calls on the same inputs — changed paths, changed
    lines, declared spec level and declared capability risk. Re-deriving those
    inputs here is how a duty and a sweep come to disagree about which run owes
    a review, so they are never re-derived. A scope the resolver cannot measure
    already reads there as the fuller tier, so a run whose change is unreadable
    still owes its review.

    The answer is memoised on those same inputs, so a steady-state publish
    reads one run's tier once and reuses it until that run's head, manifest or
    plan moves. The resolver runs git and reads the plan, and both are what a
    tick was spending most of its time on.
    """
    key = _review_tier_key(row, pointer, head=head, tree=tree)
    if key is None:
        return _resolve_review_tier(row, pointer)
    return file_memo.memoized_key(
        "obligation_review_tier", key, lambda: _resolve_review_tier(row, pointer)
    )


def _resolve_review_tier(row: Mapping[str, Any], pointer: Mapping[str, Any]) -> str:
    """Read one run's review tier from its own change, uncached."""
    try:
        return str(
            recovery._sweep_review_tier(
                pointer, list(row.get("manifest_commits") or [])
            )
        )
    except Exception:  # noqa: BLE001 - an unreadable tier owes the fuller review
        return review_tiers.FULL


def _coordinator_resume_in_flight(
    pointer: Mapping[str, Any],
    repair: Mapping[str, Any],
    review: Mapping[str, Any],
) -> bool:
    """Whether a resume a person started is answering this round right now.

    A coordinator who answers a repair by handing the run advice and resuming
    it works the round inside the reviewed run, because the finding is about
    that run's own worktree and its commit claim. While the resumed attempt
    runs, the reflex cannot open a second repair for the same run: it is
    refused for the live worker. So a ``repair-owed`` row names a duty nobody
    can act on, and the stop hook holds every turn end on the refusal the
    reflex already recorded.

    The reflex's own resume is not this case. It records the round it opened as
    an opening status on the pointer, and that attempt keeps the in-flight
    reading. A live resume whose round record carries no opening status is the
    one a person started, and it stands in for this duty while it runs.

    The round is matched on the reviewed head: a live resume of a later round
    than the review's says nothing about the findings this review raised, so
    the duty is left standing.
    """
    if str(repair.get("status") or "") in recovery.REPAIR_ROUND_OPENING_STATUSES:
        return False
    recorded_round = str(repair.get("round_id") or "")
    if recorded_round and recorded_round != repair_module.repair_round_id(review):
        return False
    from reckon.crew.resumption import _attempt_kind, _live_attempt_number

    attempt = _live_attempt_number(pointer)
    if attempt is None:
        return False
    return _attempt_kind(pointer, attempt) == "resume"


def _latest_project_dispatcher(project: str) -> str:
    """The live session that dispatched most recently in this project.

    Dispatch recency comes from both places a run's dispatch is recorded: the
    ledger keeps every promoted run, and the live pointer directory keeps the
    runs still in flight. Reading one of them alone answers nothing for the
    other's runs, which is exactly the fleet a re-charged duty comes from — an
    ended session's runs are promoted, and a live session's are not.

    A session counts only when the harness reports its process alive. A duty
    charged to a session that cannot act is set aside in a place its coordinator
    cannot see, which is the defect this resolver exists to repair; and a
    session with no record is unknown rather than live, so it is not chosen.
    """
    cache = _SWEEP_LATEST_DISPATCHERS.get()
    if cache is None:
        cache = _VIEW_LATEST_DISPATCHERS.get()
    if cache is None:
        cache = {}
    if project in cache:
        return cache[project]
    from reckon.crew import directory

    latest: dict[str, datetime] = {}
    for stamps in (
        directory.last_dispatch_by_session(project),
        {
            str(pointer.get("session") or ""): str(
                pointer.get("dispatched_at") or pointer.get("created_at") or ""
            )
            for pointer in _live_pointers(project)
            if str(pointer.get("project") or "") == project
        },
    ):
        for session, stamp in stamps.items():
            instant = parse_utc(stamp)
            if not session or instant is None:
                continue
            if session not in latest or instant > latest[session]:
                latest[session] = instant
    reachable = _session_reachability(latest)
    live = [session for session in latest if reachable.get(session) is True]
    chosen = max(live, key=lambda session: latest[session]) if live else ""
    cache[project] = chosen
    return chosen


def duty_charge_reading(
    row: Mapping[str, Any], pointer: Mapping[str, Any] | None
) -> dict[str, Any]:
    """How one classified row's duty is charged, and what it inherited.

    The answer is the session a view lists the duty to, the session it was
    recorded under, and the one sentence a reader needs to understand why the
    two differ. ``session`` may be the empty string, which lists an ownerless
    row to every session, or ``None``, which sets the duty aside.

    A delivered run another coordinator holds is charged to the session that
    placed the hold: the landing decision is that session's, and the refused
    landing's remedy is why it may outrank the recorded owner. A duty whose
    recorded owner is the admission service or a session that has ended is
    work nobody present can act on, so it is re-charged: to the plan's live
    coordinator where there is one, and otherwise to the live session that
    dispatched most recently in the run's project. A live owner keeps its own
    duty, and a session the harness keeps no record for is unknown rather than
    ended, so it also keeps it.
    """
    owner = str(row.get("session") or "")
    from reckon.crew.dispatch_batch import ADMISSION_SERVICE_SESSION
    from reckon.crew.resume import hold_session

    if pointer is not None:
        owner = hold_session(pointer) or owner
    reading: dict[str, Any] = {
        "session": owner,
        "owner": owner,
        "inherited": False,
        "reason": "",
    }
    if session_usage_paused(owner):
        return reading
    refusal = recovery_classification.refused_landing_remedy(pointer or {})
    set_aside_refusal = bool(refusal and refusal.get("set_aside"))
    if not set_aside_refusal:
        if not owner:
            # An ownerless row is counted toward every session rather than
            # charged to one, and that reading is unchanged.
            return reading
        if owner != ADMISSION_SERVICE_SESSION:
            reachable = _session_reachability([owner]).get(owner)
            if reachable is not False:
                return reading
    if (
        not set_aside_refusal
        and owner
        and owner != ADMISSION_SERVICE_SESSION
        and (row.get("session_refusal") or row.get("contract_refusal"))
    ):
        # A refused request keeps the reading that names its refusal, and an
        # ended dispatcher's refusal already reaches every live dispatcher of
        # the project through the orphaned-refusal duty. Re-charging the same
        # request here would list it twice, once under a remedy that names a
        # session that will never act on it.
        return reading
    project = str(row.get("project") or (pointer or {}).get("project") or "")
    plan = str(row.get("plan") or (pointer or {}).get("plan") or "")
    if not plan:
        plan = str(((pointer or {}).get("node") or {}).get("plan") or "")
    if owner == ADMISSION_SERVICE_SESSION:
        recorded = "the admission service"
    elif owner:
        recorded = f"session {owner!r}, which has ended"
    else:
        recorded = "a session no longer recorded"
    if not plan:
        # No plan can supply a coordinator, so the project's own dispatcher is
        # the one reader left who can act on the duty.
        if set_aside_refusal:
            if owner not in ("", ADMISSION_SERVICE_SESSION):
                return reading
            reading["session"] = None
            reading["reason"] = (
                f"recorded under {recorded}, and the landing's set-aside decision "
                "needs a live coordinator of its plan"
            )
            return reading
        dispatcher = _latest_project_dispatcher(project)
        if not dispatcher:
            reading["session"] = None
            reading["reason"] = (
                f"recorded under {recorded}, and the project has no live session "
                "to take it"
            )
            return reading
        reading["session"] = dispatcher
        reading["inherited"] = dispatcher != owner
        reading["reason"] = (
            f"recorded under {recorded}; charged to the session that dispatched "
            "most recently in this project"
        )
        return reading
    cache = _SWEEP_ADMISSION_COORDINATORS.get()
    if cache is None:
        cache = _VIEW_ADMISSION_COORDINATORS.get()
    if cache is None:
        cache = {}
    if project not in cache:
        cache[project] = _plan_coordinator_sessions(project, live_only=True)
    coordinator = cache[project].get(plan.split("#", 1)[0])
    if coordinator:
        reading["session"] = coordinator
        reading["inherited"] = coordinator != owner
        reading["reason"] = (
            f"recorded under {recorded}; charged to the live coordinator of "
            f"plan {plan!r}"
        )
        return reading
    if set_aside_refusal:
        # A refused landing whose remedy is set aside is the plan's decision,
        # which only that plan's coordinator can take; no other session's
        # dispatch history makes it theirs.
        reading["session"] = None
        reading["reason"] = (
            f"recorded under {recorded}, and plan {plan!r} has no live coordinator "
            "to take the landing's set-aside decision"
        )
        return reading
    dispatcher = _latest_project_dispatcher(project)
    if not dispatcher:
        reading["session"] = None
        reading["reason"] = (
            f"recorded under {recorded}, and plan {plan!r} has no live coordinator "
            "and the project no live session to take it"
        )
        return reading
    reading["session"] = dispatcher
    reading["inherited"] = dispatcher != owner
    reading["reason"] = (
        f"recorded under {recorded}; plan {plan!r} has no live coordinator, so it "
        "is charged to the session that dispatched most recently in this project"
    )
    return reading


def duty_charge_session(
    row: Mapping[str, Any], pointer: Mapping[str, Any] | None
) -> str | None:
    """The session a classified row's duty is charged to, or none when set aside."""
    return duty_charge_reading(row, pointer)["session"]


def _unaddressed_set_aside_duty(
    project: str,
    row: Mapping[str, Any],
    pointer: Mapping[str, Any] | None,
    *,
    now: datetime,
) -> dict[str, Any] | None:
    """The same actionable duty a live session would receive.

    The ordinary duty builder decides whether there is anything to answer. A
    queued request or an automatic review in flight has nothing to set aside
    merely because its plan currently has no live coordinator and no live
    session of the project can take it.
    """
    classification = str(row.get("classification") or "")
    if classification in REVIEW_CLASSIFICATION_KINDS:
        config = flight.resolve(project).config
        grace = parse_duration(
            str((config.get("fences") or {}).get("unreconciled_run_grace") or "15m")
        )
        item = _review_duty_item(project, row, pointer, now=now, grace=grace)
    else:
        kind = RECOVERY_CLASSIFICATION_DUTY_KINDS.get(
            str(row.get("recovery_classification") or "")
        ) or CLASSIFICATION_DUTY_KINDS.get(classification)
        item = _live_item(row, kind=kind, now=now) if kind else None
    if item is None or item["kind"] in NON_BLOCKING_DUTY_KINDS:
        return None
    return item


def set_aside_obligations(
    project: str,
    *,
    pointers: Sequence[Mapping[str, Any]] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Unaddressed duties, distinct from dispatch requests parked on a hold.

    These rows are derived from current refusals, not a second store of work.
    Repair or retirement removes the refusal; a live plan coordinator takes
    the duty through the ordinary ownership resolver without changing its guard.

    A duty recorded under the admission service or a session that has ended is
    re-charged by that resolver when any live session of the project can take
    it — the plan's coordinator, or the session that dispatched most recently.
    What remains here is the duty nobody can be charged: no live coordinator
    for its plan, and no live session dispatching in its project.
    """
    from reckon.crew.admission.queueing import SERVICE_SESSION
    from reckon.crew.promotion import discard_recorded

    moment = now or _utc_now()
    live = list(pointers) if pointers is not None else _live_pointers(project)
    classified = None
    aside = []
    for pointer in live:
        if str(pointer.get("project") or "") != project:
            continue
        run_id = str(pointer.get("run_id") or "")
        owner = str(pointer.get("session") or "")
        plan = str(pointer.get("plan") or (pointer.get("node") or {}).get("plan") or "")
        if not run_id or session_usage_paused(owner) or discard_recorded(run_id):
            continue
        ended_owner = bool(owner) and _session_reachability([owner]).get(owner) is False
        refusal = recovery_classification.refused_landing_remedy(pointer)
        # A refused landing whose remedy is set aside is the plan's decision,
        # so it is listed here whatever session recorded it: only a live
        # coordinator of that plan can release it.
        plan_decision = bool(refusal and refusal.get("set_aside"))
        if not (owner == SERVICE_SESSION or ended_owner or plan_decision):
            continue
        if classified is None:
            classified = {
                str(row.get("run_id") or ""): row for row in _classified_rows(project)
            }
        # The ownership resolver is the one reader that decides a duty's
        # session. A duty it charges to a live session is not set aside, and a
        # second copy of that rule here is how a row comes to read both.
        if duty_charge_reading(
            {**classified.get(run_id, {}), "session": owner, "project": project},
            pointer,
        )["session"]:
            continue
        item = None
        if refusal and refusal.get("set_aside"):
            item = {
                "kind": "landing-refused",
                "reason": str(
                    (pointer.get("admission_landing") or {}).get("guard") or ""
                ),
            }
        else:
            if owner == SERVICE_SESSION and queue_admission.held_on_plan_review(
                pointer
            ):
                # The service filed this request for the plan, so the session
                # that filed it cannot compose the review nor answer a stored
                # one, and the plan has no live coordinator to do either. A
                # stored review whose findings nobody can answer leaves the
                # request waiting on work no session will do, so it is set
                # aside with that reason rather than counted as an ordinary
                # hold. Nothing is put to the lead: the reason names the review
                # that must be answered, which any session taking the plan can
                # act on.
                unanswered = _unanswerable_plan_review(project, plan)
                if unanswered:
                    item = {
                        "kind": PLAN_REVIEW_UNANSWERABLE_KIND,
                        "reason": (
                            f"the stored review of plan {plan!r} carries "
                            f"{unanswered} unanswered finding(s) with no live "
                            "coordinator of the plan to answer them, so the "
                            "request stays held until a session takes the plan "
                            "or answers the review"
                        ),
                    }
            if item is None:
                if classified is None:
                    classified = {
                        str(row.get("run_id") or ""): row
                        for row in _classified_rows(project)
                    }
                row = classified.get(run_id)
                if row is not None:
                    item = _unaddressed_set_aside_duty(
                        project, row, pointer, now=moment
                    )
        if item is not None:
            aside.append(
                {
                    "run_id": run_id,
                    "project": project,
                    "session": str(pointer.get("session") or ""),
                    "plan": plan,
                    "status": "set-aside",
                    "kind": item["kind"],
                    "reason": str(item.get("reason") or ""),
                    "head": str(
                        (pointer.get("admission_landing") or {}).get("head") or ""
                    ),
                }
            )
    from reckon.crew.lost_session_work import set_aside_rows

    aside.extend(set_aside_rows(project, pointers=live, now=moment))
    return sorted(aside, key=lambda row: row["run_id"])


def _record_set_aside_obligations(store: Any, project: str, *, now: datetime) -> None:
    """Record each unaddressed refusal once on the station, without pane rows."""
    key = f"set-aside-obligations:{project}"
    recorded = set(json.loads(store.station_value(key) or "[]"))
    for item in set_aside_obligations(project, now=now):
        digest = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
        if digest in recorded:
            continue
        store.write_event(
            audience="station",
            at=now,
            project=project,
            run=item["run_id"],
            kind="obligation-set-aside",
            to_state="set-aside",
            detail=item["reason"],
            payload=item,
        )
        recorded.add(digest)
        store.set_station_value(key, json.dumps(sorted(recorded)))


def _review_duty_item(
    project: str,
    row: Mapping[str, Any],
    pointer: Mapping[str, Any] | None,
    *,
    now: datetime,
    grace: int,
    live_pointers: Sequence[Mapping[str, Any]] | None = None,
    placements: Mapping[str, Mapping[str, int]] | None = None,
) -> dict[str, Any] | None:
    """Leave automatic deliveries to their promoter and show its refusals."""
    resolution: dict[str, Any] = {}
    item = _review_duty_detail(
        project,
        row,
        pointer,
        now=now,
        grace=grace,
        live_pointers=live_pointers,
        placements=placements,
        resolution=resolution,
    )
    if item is None or pointer is None:
        return item
    from reckon.crew import recovery_review_acceptance as acceptance
    from reckon.crew import review_landing
    from reckon.crew.resume import hold_reason, station_hold_reason

    held = (
        hold_reason(pointer, str(resolution["head"]))
        if "head" in resolution
        else station_hold_reason(pointer)
    )
    if held:
        item["kind"] = "run-held"
        item["reason"] = held
        item["next_command"] = (
            f"reckon crew release --run {shlex.quote(str(row['run_id']))} "
            "--reason 'The delivery is ready to land.'"
        )
    elif recovery._is_review_run(pointer):
        # A reviewer's record is its own deliverable, and a clean delivery is
        # left to the automatic promoter that lands it: only a refusal is the
        # coordinator's decision. A reviewer whose delivery is still coming or
        # cannot be read is neither, and the closure counts its pointer as
        # unreconciled for as long as it stands — so suppressing those too left
        # a counted run listed nowhere, the drift this view exists to prevent.
        state, reason, _record = acceptance.review_self_state(pointer)
        if state == acceptance.REVIEW_SELF_READY:
            return None
        item["reason"] = reason
        if state == acceptance.REVIEW_SELF_REFUSED and reason.startswith(
            acceptance.REVIEW_RECORD_MISSING
        ):
            # A reviewer that ended without storing its record will never
            # write one, so its promotion is refused every time it is offered.
            # Discarding it is the move that settles it; the reflex or the
            # plan's review gate composes a fresh review where one is owed.
            item["kind"] = "review-refused"
            item["reason"] = (
                f"{reason}; discard it, and a fresh review is composed where "
                "one is still owed"
            )
            item["next_command"] = (
                f"reckon crew discard --run {shlex.quote(str(row['run_id']))}"
            )
    elif item["kind"] in {"review-ready", "promotable-stale"}:
        head, tree = str(resolution["head"]), resolution["tree"]
        try:
            reason = review_landing.manual_landing_reason(pointer)
        except (OSError, ValueError, _store.CorruptEnvelopeError) as exc:
            reason = f"the landing decision could not be read: {exc}"
        if not reason:
            gate, commits = acceptance._recorded_gate_passed(pointer)
            if gate is None:
                reason = "the run records no passing gate to re-run at the merged head"
            else:
                review, _ = _selected_review(
                    project, str(row["run_id"]), head, tree=tree
                )
                try:
                    memo = json.loads(
                        (
                            runs.run_dir(str(row["run_id"])) / "acceptance-refusal.json"
                        ).read_text()
                    )
                except (OSError, ValueError):
                    memo = None
                inputs = acceptance._acceptance_input_view(
                    pointer, head, tree, review, gate, commits
                )
                key = memo.get("inputs") if isinstance(memo, Mapping) else None
                if (
                    isinstance(key, (tuple, list))
                    and key
                    and key[0] == acceptance._inputs_digest(inputs)
                ):
                    reason = str((memo.get("refusal") or {}).get("reason") or "")
                if not reason and (
                    acceptance._review_accepts_promotion(review)
                    or item.get("review_tier") == review_tiers.NONE
                ):
                    return None
        if reason:
            item["reason"] = reason
    elif item["kind"] != "landing-refused":
        return item
    if (
        not held
        and str(pointer.get("role") or (pointer.get("node") or {}).get("role"))
        == "implement"
    ):
        refusal = recovery_classification.refused_landing_remedy(pointer)
        if refusal is not None:
            item.update(refusal)
        else:
            item["next_command"] = (
                f"reckon crew complete --run {shlex.quote(str(row['run_id']))} "
                "--gate passed --land --wait"
            )
    item["_delivery_decision"] = str((pointer.get("node") or {}).get("section") or " ")
    return item


def landing_refusal_awaits_a_record(pointer: Mapping[str, Any], guard: str) -> bool:
    """Whether a refused landing waits on a record no coordinator has to write.

    The lander retries a refusal whose cause clears by itself: a figure review
    the review reflex has not stored yet, a measurement receipt still being
    written, acceptance inputs still moving. Such a refusal is not work a
    session owes, so neither the obligations view nor the session host may
    report it as owed. A figure refusal waits only while the run has no stored
    figure review; a stored review that rejects the head states a finding the
    run must repair, and stays owed.
    """
    from reckon.crew import promotion_checks, queue_landing

    text = str(guard or "")
    if queue_landing.transient_refusal_cause(text):
        return True
    if not queue_landing.refusal_waits_on_a_figure_review(text):
        return False
    project = str(pointer.get("project") or "")
    run_id = str(pointer.get("run_id") or "")
    try:
        return promotion_checks._newest_figure_review(project, run_id) is None
    except (OSError, ValueError):
        return False


def _completes_without_landing(command: str) -> bool:
    """Whether a printed command promotes a run while merging none of it.

    ``crew complete`` without ``--land`` records the promotion and retires the
    run's pointer, and its commits stay off the primary branch.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return "complete" in tokens and "--land" not in tokens


def _refused_head_is_landed(
    pointer: Mapping[str, Any], head: str, *, now: datetime
) -> bool:
    """Whether a run's tree is carrying the head its landing was refused at.

    The answer is the departure reader's own ancestry probe: a head the primary
    branch reaches is a landing that has finished, whatever a refusal recorded
    against it still says. A checkout that cannot be resolved, a head the branch
    cannot be asked about, or an unreadable branch reads as unlanded, because a
    refusal withdrawn on a broken probe would hide work a coordinator still owes.
    """
    if not head:
        return False
    checkout = claim_repository(pointer)
    if checkout is None:
        return False
    return (
        recovery_classification._head_on_primary_branch(checkout, head, now.timestamp())
        is True
    )


def _held_delivery_item(
    row: Mapping[str, Any],
    pointer: Mapping[str, Any] | None,
    *,
    now: datetime,
) -> dict[str, Any] | None:
    """The row naming a live delivery hold, or None when no hold stands.

    A run whose completion request is queued carries no duty while the promoter
    may take it. Under a hold the promoter must not, so the coordinator who took
    the hold is the only reader who can end the wait, and the row names the hold
    and the release that ends it. The row is deferrable by the ordinary
    acknowledgement, because a coordinator who has said why the run waits needs
    no second reminder of it.
    """
    if pointer is None:
        return None
    from reckon.crew.resume import station_hold_reason

    reason = station_hold_reason(pointer)
    if not reason:
        return None
    run_id = str(row.get("run_id") or "")
    return {
        "kind": "run-held",
        "run_id": run_id,
        "node": str(row.get("node") or run_id),
        "plan": str(row.get("plan") or ""),
        "age_seconds": _row_age(row, now=now),
        "reason": reason,
        "next_command": (
            f"reckon crew release --run {shlex.quote(run_id)} "
            "--reason 'The delivery is ready to land.'"
        ),
    }


def _review_duty_detail(
    project: str,
    row: Mapping[str, Any],
    pointer: Mapping[str, Any] | None,
    *,
    now: datetime,
    grace: int,
    live_pointers: Sequence[Mapping[str, Any]] | None = None,
    placements: Mapping[str, Mapping[str, int]] | None = None,
    resolution: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """One review duty, keyed to the review of the run's current worktree head.

    The kind is decided by the selection promotion uses
    (:func:`reckon.crew.recovery.select_review_for_head`), read for the
    revision the run's tree carries now: a complete review stored at that head
    reads review-ready, and a stored record describing any other revision reads
    review-missing, naming both heads — the revision the review read and the
    head the run now carries — so the reader sees which two disagree rather
    than an absence. With no stored record at all the classifier's own reading
    stands, there being no other head to name.

    A run the tier rule owes no review is the exception the review selection
    cannot see. The tier is read through the resolver the sweep uses, and a
    tier-none run reads the kind a reviewed run with a passing review would
    get, carrying its tier on the duty: the sweep dispatches no review for it
    and the merged-head gate checks it instead, so a duty left review-missing
    would name a dispatch nothing will ever run. Its command is the promotion
    for the same reason: the row's own action is the review dispatch, and a
    duty that read ready to promote while printing that dispatch would name
    the very work the tier rule decided against.

    A reviewer run owes no review of itself: the record it wrote is its own
    deliverable, so its kind stays the classifier's. A row whose live pointer
    is gone keeps the classifier's reading too, there being no tree left to
    ask, and a review the store cannot answer for reads missing rather than
    ready, because the safe direction is to ask for evidence. That reading is
    what a snapshot keeps for a run that has already departed, so a promotion
    or review duty it still names is settled at read time by
    :func:`reckon.crew.obligation_snapshot.without_departed_run_duties`: a
    ready or stale row on a ``stat`` of the run's pointer, and a missing or
    queued review row on that pointer's absence or on a review it records
    dispatched for the head the duty names.

    A missing review whose most recent attempt the lane refused as paused reads
    review-queued while the refusal is inside its bound, naming when the lane
    refused it and the session's published worker slots, so the coordinator
    sees a wait the reflex owns rather than a dispatch nobody ran.

    A review the run's own record names that has delivered, while no stored
    record covers the head, reads review-awaiting-promotion: the run waits on
    the promotion of that review run, which the duty names with the command
    that lands it. It does not read review-missing, because the review exists
    and the reflex will not compose a second one while it stands. The reading
    holds only for a review of the head the run carries now: one whose reviewed
    head the run has moved past is a record already earned for other work, and
    promoting it would land evidence for a revision no longer delivered, so the
    run still reads as owing a review of its new head.

    A landing refusal for this head names its guard on the session's duty.
    It takes precedence over a ready review, since the stored review alone
    cannot explain why the automatic landing stopped.

    A run that was resumed owes nothing against the head the resume replaced.
    Whatever this run's delivered revision earned — a missing review, a stale one,
    a tier the merged-head gate checks instead — the evidence speaks for work the
    run has moved past, and a coordinator acting on it spends a member, a lane or
    a promotion on a revision that is no longer the run's. So the duty is
    withdrawn while the run still carries the revision its resume superseded, and
    it returns naming the run's new head as soon as the run delivers one. Returns
    None for a withdrawn duty, which its caller lists as no duty at all.

    ``live_pointers`` and ``placements`` are the caller's own read of the live
    directory and its admission order. A derivation passes them so every duty
    in one view answers from one snapshot; a caller holding neither — a slice
    built from a fleet state the sweep already read, a reader outside any view —
    may leave them out, and the queued reading reads the pointers and the
    ordering for itself when it needs them.
    """
    promotion_queued = (row.get("delivery") or {}).get("status") == "promotion-queued"
    landing = pointer.get("admission_landing") if pointer is not None else None
    if promotion_queued and not (
        isinstance(landing, Mapping) and landing.get("status") == "refused"
    ):
        # A queued request is the promoter's to take, so it owes no duty. A
        # coordinator's hold defers that request, so the row is owed after all:
        # a hold nobody can see reads as a promoter that forgot the run. One
        # deferrable row names the hold and the command that ends it.
        return _held_delivery_item(row, pointer, now=now)
    age = _row_age(row, now=now)
    classification = str(row.get("classification") or "")
    if pointer is not None and not recovery_classification.completion_offer(
        pointer, repair=True
    ):
        return None

    def _classification_kind() -> str:
        return (
            "promotable-stale"
            if classification == "promotable" and age > grace
            else CLASSIFICATION_DUTY_KINDS[classification]
        )

    if pointer is None or recovery._is_review_run(pointer):
        # No live tree to ask, or a reviewer whose own record is its
        # deliverable: the classifier's own reading stands. A reviewer holding
        # a live pointer also carries the promotion its record is settled by,
        # composed from the pointer and the manifest's own citations through
        # the one composer every promotion duty uses: the classifier has no
        # pointer in hand and states that promotion in prose, so a duty built
        # from its reading alone named no command the coordinator could run.
        item = _live_item(row, kind=_classification_kind(), now=now)
        if pointer is not None and classification in REVIEW_CLASSIFICATION_KINDS:
            item["next_command"] = recovery_classification._promotion_command(
                str(row.get("run_id") or ""),
                pointer,
                list(row.get("manifest_commits") or []),
            )
        return item

    if (
        classification == "scoring"
        and row.get("review_run_id")
        and row.get("review_run_phase") == "working"
    ):
        item = _live_item(row, kind=REVIEW_IN_FLIGHT_DUTY_KIND, now=now)
        item["reason"] = str(row.get("detail") or "")
        item[QUOTED_RUN_FIELD] = {
            "run_id": str(row.get("review_run_id") or ""),
            "phase": str(row.get("review_run_phase") or ""),
        }
        return item

    resumed_head, _tree = recovery._review_head_and_tree(pointer)
    if resolution is not None:
        resolution.update(head=resumed_head, tree=_tree)
    if supersedes_head(pointer, resumed_head):
        return None
    if (
        isinstance(landing, Mapping)
        and landing.get("status") == "refused"
        and recovery.same_revision(str(landing.get("head") or ""), resumed_head)
        and str(landing.get("guard") or "").strip()
        and not landing_refusal_awaits_a_record(pointer, str(landing.get("guard")))
    ):
        if _refused_head_is_landed(pointer, resumed_head, now=now):
            # The refusal describes a merge the primary branch has since taken.
            # A duty left standing would spend a coordinator's repair on
            # evidence for a revision nothing is waiting for.
            return None
        item = _live_item(row, kind="landing-refused", now=now)
        item["head"] = resumed_head
        item["reason"] = str(landing["guard"])
        # The guard names the rule that refused; the remedy names the one edit
        # that satisfies it. A coordinator reading only the guard goes looking
        # at the command it ran, when the defect is usually a missing record in
        # the evidence behind it. The remedy is carried only when the lander
        # recorded one, so a guard it cannot repair reads exactly as recorded.
        remedy = str(landing.get("remedy") or "").strip()
        if remedy:
            item["reason"] += f"; remedy: {remedy}"
        return item

    if promotion_queued:
        return None

    head, tree = resumed_head, _tree
    try:
        review, reviewed_head = _selected_review(
            project, str(row.get("run_id") or ""), head, tree=tree
        )
    except (OSError, ValueError):
        review, reviewed_head = None, ""
    tier = _review_tier_for_duty(row, pointer, head=head, tree=tree)
    if review is not None:
        blocking = recovery_review_dispatch._undisposed_blocking_findings(review)
        if blocking:
            repair = pointer.get(recovery_review_dispatch.REPAIR_DISPATCH_FIELD)
            repair = repair if isinstance(repair, Mapping) else {}
            if _coordinator_resume_in_flight(pointer, repair, review):
                return None
            item = _live_item(row, kind="repair-owed", now=now)
            if head:
                item["head"] = head
            if tier == review_tiers.NONE:
                item["review_tier"] = tier
            status = str(repair.get("status") or "")
            item["reason"] = (
                f"the newest review has {len(blocking)} open blocking finding(s); "
                + (
                    f"repair {status}: {repair.get('reason') or 'awaiting progress'}"
                    if status
                    else "repair not opened"
                )
            )
            run_id = str(row.get("run_id") or "")
            if status == "advice-hold":
                item["next_command"] = (
                    f"repair held for coordinator advice; reckon crew resume --run "
                    f"{run_id} --advice '<advice for this repair>'"
                )
            elif status in {"resumed", "dispatched"}:
                repair_run = str(repair.get("run_id") or run_id)
                item["next_command"] = (
                    f"repair in flight; reckon crew observe --run {repair_run}"
                )
            else:
                item["next_command"] = (
                    "the repair reflex owes this run a repair; "
                    f"reckon crew observe --run {run_id}"
                )
            return item
    if tier == review_tiers.NONE:
        item = _live_item(
            row,
            kind="promotable-stale" if age > grace else "review-ready",
            now=now,
        )
        item["review_tier"] = review_tiers.NONE
        item["next_command"] = recovery_classification._promotion_command(
            str(row.get("run_id") or ""),
            pointer,
            list(row.get("manifest_commits") or []),
        )
        item["reason"] = (
            "the run changes no runtime source, so its review tier is none; no "
            "review is owed and the merged-head gate checks it instead"
        )
        return item
    item = _live_item(row, kind=_classification_kind(), now=now)
    refused = _refused_delivered_review(pointer)
    if refused:
        item["kind"] = "review-refused"
        item["reason"] = refused["reason"]
        item["record"] = refused["record"]
        item["next_command"] = refused["next_command"]
        return item
    if head:
        item["head"] = head
    if review is not None and recovery._review_is_complete(review):
        item["kind"] = "promotable-stale" if age > grace else "review-ready"
    else:
        superseded = bool(reviewed_head) and not recovery.same_revision(
            reviewed_head, head
        )
        if superseded:
            # A stored record describes a revision the run has moved past, so
            # both revisions travel on the duty so the reader sees which two
            # disagree.
            item["reviewed_head"] = reviewed_head
        # No stored review covers the head, so the duty would read
        # review-missing. A review the coordinator has already dispatched is
        # the one exception: one the lane refused, or one it queued and has not
        # dispatched yet, reads as queued inside its wait and the duty does not
        # hold a turn open over a wait the coordinator cannot shorten. That
        # holds whether or not an older stored record exists, because a review
        # composed for the head after a test-driven repair is still a dispatch
        # already made.
        #
        # A review that has delivered is neither dispatch nor wait: its record
        # is written and only a promotion lands it, so the run waits on the
        # promotion and the duty names the review run that must be promoted
        # rather than a dispatch nothing will run: the reflex composes no
        # second review while the delivered one stands.
        delivered, delivered_pointer = (
            ("", {}) if superseded else _delivered_review(pointer, head)
        )
        if live_pointers is None:
            live_pointers = _live_pointers(project)
        if placements is None:
            placements = queue_admission.queued_placements(live_pointers, now=now)
        queued = (
            None
            if delivered
            else _queued_review_fields(
                pointer,
                head=head,
                now=now,
                live_pointers=live_pointers,
                placements=placements,
            )
        )
        if delivered:
            item["kind"] = REVIEW_AWAITING_PROMOTION_DUTY_KIND
            item["review_run_id"] = delivered
            item["reason"] = (
                f"the review {delivered} has been delivered and awaits "
                "promotion; the run is not waiting on a dispatch"
            )
            item["next_command"] = _delivered_review_promotion_command(
                delivered, delivered_pointer
            )
        elif queued is not None:
            item["kind"] = REVIEW_QUEUED_DUTY_KIND
            item.update(queued)
        elif superseded:
            item["kind"] = "review-missing"
    if item["kind"] == "review-missing" and classification == "scoring":
        refusal = _review_dispatch_refusal(
            project, pointer, row=row, head=head, now=now
        )
        if refusal is not None:
            # The reflex has already tried and been refused, so naming it as
            # the owner would promise a dispatch its own record says it cannot
            # make. The duty carries the refusal's own account and the answer
            # that lifts it, so the coordinator acts instead of waiting. It
            # reads as its own kind, because a coordinator filtering the list
            # for the refused-review duty must not be handed the one that
            # names a live review the store refused.
            item["kind"] = REVIEW_DISPATCH_REFUSED_DUTY_KIND
            item["reason"] = refusal["reason"]
            item["next_command"] = refusal["next_command"]
        elif (undisposed := _undisposed_review_cause(project, pointer)) is not None:
            # The reflex will not compose this run's review while the previous
            # round's blocking finding stands, so the wait is a decision rather
            # than a delay: naming the cause and the command that lifts it is
            # what lets the coordinator act, where an overdue figure would send
            # it to inspect a follower with nothing wrong with it.
            item["reason"] = undisposed["reason"]
            item["next_command"] = undisposed["next_command"]
        elif _reflex_owns_review(project, pointer):
            # One actor owns review dispatch. While an armed follower will
            # compose this review, the duty names that reflex and the window
            # its cadence promises, as a field beside the reflex so a reader
            # deciding whether to act reads the same figure the text quotes.
            #
            # The reflex runs inside the producer's sweep, so an armed follower
            # with no producer is a staffed session and an unstaffed project,
            # and the promise of a window holds nothing: a lease nothing has
            # renewed is the producer's own silence, read by the rule the
            # reflex reads it with, so the duty states that silence with the
            # age it has stood still and names the command that arms a producer
            # again. A reflex already refused is not a wait, so once its window
            # passed the duty carries the refusal's own reason and the dispose
            # command that lifts it instead of a follower to inspect.
            producer_live, producer_age = _producer_lease(project, now=now)
            held = (
                _reflex_open_refusal(
                    project,
                    pointer,
                    age=age,
                    dispatch=str(item.get("next_command") or ""),
                )
                if producer_live is not False
                else None
            )
            if held is not None:
                item["reason"] = held["reason"]
                item["next_command"] = held["next_command"]
            elif producer_live is False:
                item["next_command"] = _producer_down_command(project, age=producer_age)
                item["producer_down_seconds"] = producer_age
            else:
                # The row's own action is the dispatch this duty replaces only
                # while the reflex still owns it inside the window; past the
                # window it travels into the replacement so the coordinator is
                # handed the command that starts the review rather than a
                # follower to read.
                item["next_command"], overdue_remedy = _reflex_review_command(
                    project,
                    pointer,
                    age=age,
                    dispatch=str(item.get("next_command") or ""),
                    now=now,
                )
                if overdue_remedy is not None:
                    # Keep the intervals the overdue figure is built from, so
                    # a reader of a published snapshot composes the text at its
                    # own clock reading instead of serving a frozen figure.
                    item["overdue_remedy"] = overdue_remedy
                item["review_owner"] = "reflex"
                item["reflex_window_seconds"] = _reflex_review_window_seconds()
    if item["kind"] in {"review-ready", "promotable-stale"} and pointer is not None:
        item["next_command"] = recovery_classification._promotion_command(
            str(row.get("run_id") or ""),
            pointer,
            list(row.get("manifest_commits") or []),
        )
    return item


def _live_worktrees(project: str) -> set[Path]:
    """Registered-tree paths a live run currently occupies.

    A retained path reused by a live run is not held by the promoted run whose
    ledger record still names it. The collector sees the path live-referenced
    and leaves it alone, so hinting a collection for it would name work that
    cannot be done and a run that no longer owns the tree.
    """
    trees: set[Path] = set()
    for pointer in _live_pointers(project):
        value = str(pointer.get("worktree") or "").strip()
        if value:
            trees.add(Path(value).expanduser().resolve())
    return trees


def _names_worktree(record: Mapping[str, Any], worktree: Path) -> bool:
    """Whether a run's record names this retained tree.

    Delegates to the shared rule ``crew gc --run`` also resolves a run's tree
    from, so a tree this view names is one that command can reach.
    """
    return record_names_worktree(record, worktree)


def _ledger_read_root(project: str, repository: Path) -> Path | None:
    """The root a ledger read should pass so one derivation builds one index.

    ``repository`` is the checkout that owns the project, resolved from the mount
    registry. A read without a root reaches the same ledger through the
    config-home state directory, which is symlinked into that checkout, and the
    other ledger readers inside a derivation — the utilisation reader among them
    — take that default route. Passing the checkout's own root here would name
    the same file under a second key, and the derivation's run index would then
    be built once for each spelling. So the default root is used whenever it
    names the ledger ``repository`` names; a checkout whose state is not the
    registered one still gets its own root and its own index.
    """
    if (
        ledger.ledger_path(project, None).resolve()
        == ledger.ledger_path(project, repository).resolve()
    ):
        return None
    return repository


def _namings_answer_from_store(project: str, repository: Path) -> bool:
    """Whether :func:`_run_namings` answers from the store's own projection.

    The projection answers the project's history once it holds the project: it
    is keyed by run identity, so a row the aggregate gained after the
    projection was last completed is not in it and must not reach a reader from
    anywhere else. The merged reader, when it answers instead, already decides
    which aggregate rows are readable, so the derivation neither adds to nor
    subtracts from what it returned.
    """

    try:
        from reckon.crew import open_run_index

        signature = _HELD_SOURCE_SIGNATURE.get()
        return (
            open_run_index.pointers() is not None
            and signature is not None
            and open_run_index.matches_sources(
                project, _ledger_read_root(project, repository), signature
            )
        )
    except Exception:  # noqa: BLE001 — an unreadable index answers nothing
        return False


def _run_namings(
    project: str, repository: Path, from_store: bool | None = None
) -> tuple[dict[str, tuple[str, Path | None]], list[dict[str, Any]]] | None:
    """Each run's node id and retained tree, with the rows, from one fresh read.

    A per-run document can name an inspected tree by either route
    :func:`record_names_worktree` applies: the node id it carries, or the path
    its retention carries. Both are taken here from the ledger's own reader,
    which stats every per-run document once and re-decodes one only when it has
    moved since the index it holds. A screen that acted on the published index
    unvalidated would answer from a record older than its file — a run that
    starts retaining a tree after publication keeps its old row, and dropping
    that run is the wrong answer this read exists to avoid. The retained path is
    taken through the naming rule's own helper, so this screen cannot drift from
    the rule it screens for.

    The same rows are returned so the caller files its candidates from the read
    the screen already made, rather than opening each screened-in document a
    second time.

    ``None`` means the reader refused or failed. The caller answers that by
    dropping the screen rather than the derivation: a screen is a bound on the
    work, never the source of the answer, so one that cannot be built costs a
    read and never a duty.
    """

    namings: dict[str, tuple[str, Path | None]] = {}
    try:
        from reckon.crew import open_run_index

        root = _ledger_read_root(project, repository)
        signature = _HELD_SOURCE_SIGNATURE.get()
        if from_store is None:
            from_store = _namings_answer_from_store(project, repository)
        if from_store:
            rows = ledger.open_runs(project, root)
            rows.extend(open_run_index.rows_naming_trees(project, signature[4], root))
        else:
            rows = ledger.runs(project, root=root)
    except Exception:  # noqa: BLE001 — a screen must never fail the derivation
        return None
    for row in rows:
        run_id = str(row.get("run_id") or "")
        if not run_id:
            continue
        node = row.get("node")
        node_id = (
            str(node.get("id") or "") if isinstance(node, Mapping) else str(node or "")
        )
        namings[run_id] = (node_id, _retained_worktree(row))
    return namings, rows


def _rows_naming_trees(
    project: str, repository: Path, trees: Iterable[Path]
) -> list[Mapping[str, Any]] | None:
    """The stored rows that still name any of ``trees``, one per tree.

    A pass that reuses its index files the rows a fresh read screened in, so a
    tree registered after that read has no row filed against it even though the
    store holds one. This asks the store for exactly those trees' rows, which
    is what keeps a new registration a duty without a second whole-ledger read.

    ``None`` means the reader failed rather than answering no rows. The caller
    answers that by leaving those trees uninspected so the next refresh asks
    again: the empty list a failure would otherwise return is indistinguishable
    from "no row names this tree", so recording the tree as inspected on it
    drops the duty for good.
    """
    try:
        from reckon.crew import open_run_index

        if open_run_index.pointers() is None:
            return []
        return open_run_index.rows_naming_trees(
            project, tuple(sorted(trees)), _ledger_read_root(project, repository)
        )
    except Exception:  # noqa: BLE001 — a screen must never fail the derivation
        return None


def _run_file_rows(project: str, repository: Path) -> list[Mapping[str, Any]]:
    """Every row the run documents carry, read without the merged reader.

    This is the path taken when the reader that supplies the namings refuses or
    fails. The records it would have merged are each still on disk, in the
    document a run's own writer put there, so the derivation asks the ledger's
    own document reader for them rather than answering with nothing: the merged
    reader is how the answer is reached early, not what the answer is.

    The union, its order and the check that a document holds the run it is
    named for all belong to ``reckon.ledger``; this asks for them in the mode
    that skips a document it cannot use instead of refusing the read, so a
    damaged copy costs one row rather than the derivation's answer.
    """

    return ledger.run_rows_from_documents(project, repository)


def _may_name_a_tree(
    run_id: str,
    names: set[str],
    trees: set[Path],
    namings: Mapping[str, tuple[str, Path | None]],
) -> bool:
    """Whether the run ``run_id`` could name one of the inspected trees.

    The routes are exactly the ones :func:`record_names_worktree` applies, so
    the screen never narrows the rule it screens for: a run whose node id
    matches no inspected tree's directory name is still read when the path its
    retention carries is one of those trees, which is how a run dispatched for
    another node comes to hold a tree named for a node it never had. A run the
    index does not carry is read, so the screen never drops a duty on an index
    that lags.
    """

    if not names:
        return True
    naming = namings.get(run_id)
    if naming is None:
        return True
    node_id, retained = naming
    return node_id in names or (retained is not None and retained in trees)


def _row_may_name_a_tree(
    row: Mapping[str, Any],
    names: set[str],
    trees: set[Path],
    namings: Mapping[str, tuple[str, Path | None]],
) -> bool:
    """:func:`_may_name_a_tree` for a row, keyed by the run id it carries."""
    run_id = str(row.get("run_id") or "")
    return bool(run_id) and _may_name_a_tree(run_id, names, trees, namings)


def _holding_record(
    worktree: Path,
    index: WorktreeRecordIndex,
) -> Mapping[str, Any] | None:
    """The run the whole-ledger reader attributes a tree to, or None.

    The tree is looked up in an index built from the records' own naming keys,
    so each record is filed once and the work is proportional to records plus
    trees rather than to their product. Which records name a tree is decided by
    the record's own two namings, exactly as the whole-ledger reader decides it.
    The rows arrive in the merged reader's own order, so the candidate filed
    last is the one that reader puts last: a tree two records name goes to that
    one, not to whichever document happened to be read last.
    """
    candidates = index.records_naming(worktree)
    if not candidates:
        return None
    return candidates[-1]


# A reading taken while a peer may hold the tree's index lock asks git to leave
# the repository alone. ``git status`` refreshes the index and would otherwise
# write it, so a derivation pass over a hundred trees would contend for it.
_READ_ONLY_GIT_ENV: Mapping[str, str] = {"GIT_OPTIONAL_LOCKS": "0"}


# The branch names a landing is expected to have made a retained tree's commits
# reachable from, in the order they are read. A repository integrates on one of
# them, and a name the repository does not carry costs file reads rather than a
# subprocess.
_PRIMARY_REF_NAMES = ("main", "develop", "master")


def _unmerged_commit_answer(tree: Path) -> bool | None:
    """Whether ``tree``'s head carries a commit no primary ref reaches.

    ``False`` means a primary ref reaches everything the head carries, so a
    landing has taken the work. ``True`` means a ref was compared and does not
    reach the head, and no other ref did. ``None`` means no name could be
    compared, which is not evidence of an empty tree.

    The reachability reading is the claim fence's own, so this derivation and a
    claim judge one tree by one rule: it reads the head and the ref from git's
    files and memoises per object id, so a tree that has not moved costs no
    subprocess on a later pass. The base that reading excludes is passed as the
    ref's own commit, which leaves exactly the commits the ref cannot reach. The
    answer is kept in this process rather than in the crew home's store: one
    derivation pass asks it for every retained tree, and the store is a single
    file rewritten per answer.
    """
    answered = False
    for name in _PRIMARY_REF_NAMES:
        merged = _integration_ref_revision(tree, name)
        if not merged:
            continue
        answer = _claim_commit_answer(tree, name, merged, store=False)
        if answer is None:
            continue
        if not answer.strip():
            return False
        answered = True
    return True if answered else None


def _tree_holds_unmerged_work(tree: Path) -> bool:
    """Whether a retained tree still carries work no landing has taken.

    A tree is a duty while deleting it would lose something: an uncommitted
    change, or a commit the primary branch does not reach. A tree whose run has
    landed holds neither, so the row naming it names bytes nothing needs, and
    the derivation stops raising it. A tree that is gone holds nothing; a tree
    whose state cannot be read keeps its duty.
    """
    if not tree.is_dir():
        return False
    status = _git_answer(tree, "status", "--porcelain", env=_READ_ONLY_GIT_ENV)
    if status is None or status.strip():
        return True
    return _unmerged_commit_answer(tree) is not False


@dataclass(frozen=True)
class _RecordedPass:
    """One record pass's answer: the trees still owed, every tree a row names,
    and the rows it filed.

    All three travel together because they are one read. A caller that needs the
    history this pass read takes it from here instead of opening the ledger
    again, which is what keeps two derivations of the same tick to one read; a
    caller that needs every tree a row still names takes the same answer instead
    of running a second pass for it.

    ``rows`` is ``None`` when this pass filed nothing because a project with no
    retained tree owes the hot path no history read at all. A caller that needs
    the rows then keeps its own narrow read instead of answering with an empty
    history.
    """

    held: dict[Path, Mapping[str, Any]]
    named: dict[Path, Mapping[str, Any]]
    rows: tuple[Mapping[str, Any], ...] | None

    def trees(self, *, include_landed: bool = False) -> dict[Path, Mapping[str, Any]]:
        """The trees owed, or every tree a row still names, as a fresh dict."""
        return dict(self.named if include_landed else self.held)


_EMPTY_PASS = _RecordedPass({}, {}, None)


def _held_records_pass(project: str) -> _RecordedPass:
    """Return held trees, every named tree, and the rows every record was filed
    from.

    Source identities validate per-run files, live claims, the common Git
    registry and registered-tree presence. Unchanged inputs reuse the answer;
    changed inputs update the retained naming index and only the affected
    trees. New registrations read their own gitdir entries, and new or edited
    run documents read their own ledger rows, without loading the whole ledger.
    An aggregate rewrite rebuilds the index because its envelope has no per-row
    identity. Reader failures retain the unrefused document-reader fallback.
    The read-only region shares parsed document views without copying them.
    One pass answers both views a caller can want, so the trees a landing frees
    and the history a duty needs cost one read between them. A project that owes
    no tree duty answers the empty pass instead, whose rows are unknown, so the
    hot path never reads a history it has no tree to justify.
    """
    docs_dir = _store._docs_dir_for_project(project)
    if docs_dir is None:
        return _EMPTY_PASS
    repository = docs_dir.parent.resolve()
    with file_memo.read_only_region():
        signature = _held_records_signature(project, repository)
        if signature is None:
            return _held_worktree_records_read(project, repository)
        cache_key = (project, str(repository))
        with _HELD_READ_LOCK:
            previous = _HELD_RECORD_READS.get(cache_key)
            # A failed row lookup leaves the source signature unchanged, and
            # the answer it produced is memoised under that signature, so the
            # generation is what keeps that incomplete answer from answering
            # the retry. It is held beside the parsed index rather than only
            # inside it: this cache is bounded, and an entry evicted or cleared
            # between the failure and the retry would otherwise reset the
            # generation to the one the failed answer was stored under.
            generation = (
                previous[2].generation
                if previous is not None
                else _HELD_RETRY_GENERATIONS.get(cache_key, 0)
            )
        key = (project, str(repository), signature, generation)
        # Source identity is stable when unrelated checkout files are created.
        return file_memo.memoized(
            "obligation_held_records",
            Path(__file__),
            lambda: _held_records_read_uncached(project, repository, signature),
            variant=key,
        )


def _held_worktree_records(
    project: str, *, include_landed: bool = False
) -> dict[Path, Mapping[str, Any]]:
    """Return the record holding each registered, present and unoccupied tree.

    ``include_landed`` answers with every tree a row still names rather than
    only the trees owed as duties. A landing empties a tree of work the primary
    branch lacks, so the duty view drops exactly the trees a merge is about to
    free; a caller deciding what may be released reads them through here.
    """
    return _held_records_pass(project).trees(include_landed=include_landed)


def _named_worktree_records(project: str) -> dict[Path, Mapping[str, Any]]:
    """Every present, unoccupied tree a ledger row names, landed work or not.

    A landing moves the branch the duty view judges a tree against, so the tree
    the landing emptied stops being a duty at the very moment the landing is
    the thing that could free it. The release reads this view instead.
    """
    return _held_worktree_records(project, include_landed=True)


def recorded_run_rows(
    project: str, repository: Path | None = None
) -> list[Mapping[str, Any]] | None:
    """The history rows this process already read for ``project``, or ``None``.

    The held-record pass reads every run record once and then decodes only a
    document whose identity moved, keeping the union it filed. A second
    derivation of the same tick that needs the same history takes that union
    here rather than opening the ledger again: the per-document identities
    validate the answer on every read, so a row handed out is as fresh as the
    held answer derived beside it.

    ``None`` means this process holds no history for the project to hand out: its
    mount is unknown, the caller names a different repository, or no tree is
    held and no earlier tick read the ledger, which the hot path must not do for
    a project that owes no tree duty. The caller keeps its own read in every
    such case rather than answering with nothing. The rows are the reader's own
    records in promotion order and are read, never written, by a caller.
    """
    docs_dir = _store._docs_dir_for_project(project)
    if docs_dir is None:
        return None
    root = docs_dir.parent.resolve()
    if repository is not None and root != repository.resolve():
        return None
    rows = _held_records_pass(project).rows
    return None if rows is None else list(rows)


#: The project whose derivation is building, so a reader the derivation reaches
#: can take the history it already read. Unset everywhere else: outside a
#: derivation the whole-history read is exactly the cost a bounded reader exists
#: to avoid, and asking for it on the chance that some earlier read left rows
#: behind would reinstate it.
_DERIVING_PROJECT: ContextVar[str | None] = ContextVar("deriving_project", default=None)


@contextmanager
def derivation_history(project: str) -> Iterator[None]:
    """Mark the history this derivation read as shareable with its own readers.

    A derivation reads the ledger's run rows for the held-worktree screen and
    then classifies the fleet, and the utilisation reader the classification
    reaches needs a window of that same history. Both name one ledger file, so
    a second read would decode one index twice for one derivation's answer.
    The marker confines the share to a derivation: a monitor that classifies
    runs without deriving never opens the ledger to answer a window.
    """
    token = _DERIVING_PROJECT.set(project)
    try:
        yield
    finally:
        _DERIVING_PROJECT.reset(token)


def derivation_run_rows(project: str) -> list[Mapping[str, Any]] | None:
    """The rows this derivation already read, or ``None`` where there are none.

    ``None`` answers a caller outside a derivation, and a derivation whose pass
    read no history because the project owes no tree duty. Both keep their own
    read rather than widening one to the whole ledger.
    """
    if _DERIVING_PROJECT.get() != project:
        return None
    return recorded_run_rows(project)


def _held_records_read_uncached(
    project: str, repository: Path, signature: tuple[Any, ...]
) -> _RecordedPass:
    """Read the held-tree records once, inside the region a fresh read opens."""
    token = _HELD_SOURCE_SIGNATURE.set(signature)
    try:
        with file_memo.read_only_region():
            return _held_worktree_records_read(project, repository)
    finally:
        _HELD_SOURCE_SIGNATURE.reset(token)


def _held_input_signature(path: Path) -> tuple[int, ...] | None:
    """A source identity; absence is stable, other read errors forfeit reuse."""
    try:
        return file_memo.file_signature(path)
    except FileNotFoundError:
        return None


def _held_directory_signature(directory: Path) -> tuple[Any, ...]:
    """Reuse a directory's listing, checking its files for in-place writes."""
    stamp = _held_input_signature(directory)
    paths = (
        file_memo.memoized(
            "obligation_held_directory",
            directory,
            lambda: tuple(sorted(directory.glob("*.json"))),
        )
        if stamp is not None
        else ()
    )
    return (
        str(directory),
        tuple((str(path), _held_input_signature(path)) for path in paths),
    )


def _held_live_worktrees(project: str) -> tuple[Path, ...]:
    """Resolve live claims only when their pointer inputs change.

    File identities validate the pointer snapshot; its semantic value is the
    set of claimed paths. Unrelated pointer fields and pointers without a
    worktree therefore cannot invalidate the held-record answer.
    """
    held = _VIEW_LIVE_POINTERS.get()
    snapshot = held.get(project) if held is not None else None
    inputs = (
        tuple(sorted({str(row.get("worktree") or "") for row in snapshot}))
        if snapshot is not None
        else _held_directory_signature(runs.live_dir())
    )
    return file_memo.memoized(
        "obligation_held_live_worktrees",
        Path(__file__),
        lambda: tuple(sorted(_live_worktrees(project))),
        variant=(project, inputs),
    )


def _held_present_worktrees(registered: Sequence[Path]) -> tuple[Path, ...]:
    """Validate tree presence through parent listings shared by unchanged calls."""
    grouped: dict[Path, set[str]] = {}
    for tree in registered:
        grouped.setdefault(tree.parent, set()).add(tree.name)
    present: list[Path] = []
    for parent, names in sorted(grouped.items()):
        if _held_input_signature(parent) is None:
            continue

        def read(parent: Path = parent, names: set[str] = names) -> tuple[Path, ...]:
            with os.scandir(parent) as entries:
                return tuple(
                    sorted(
                        parent / entry.name
                        for entry in entries
                        if entry.name in names and entry.is_dir()
                    )
                )

        present.extend(
            file_memo.memoized(
                "obligation_held_present",
                parent,
                read,
                variant=tuple(sorted(names)),
            )
        )
    return tuple(sorted(present))


def _held_records_signature(project: str, repository: Path) -> tuple[Any, ...] | None:
    """The ledger, registered paths and live claims that determine held trees.

    Source identities validate cached listings and live claims. Per-file
    identities detect in-place record or pointer writes, while parent listings
    detect vanished trees. The answer key uses tree presence and occupied
    registered paths, so unrelated directory or pointer churn costs validation
    rather than a new ledger derivation. Unreadable inputs forfeit reuse.
    """
    root = _ledger_read_root(project, repository)
    aggregate = ledger.ledger_path(project, root).resolve()
    try:
        registry_signature = _worktree_registry_signature(repository)
        registered = _held_registered_worktrees(
            repository, signature=registry_signature
        )
        present = _held_present_worktrees(registered)
        occupied = set(_held_live_worktrees(project))
        live_signature = tuple(tree for tree in present if tree in occupied)
        return (
            str(aggregate),
            _held_input_signature(aggregate),
            _held_directory_signature(aggregate.parent / "runs"),
            registry_signature,
            present,
            live_signature,
        )
    except OSError:
        return None


def _worktree_registry_signature(repository: Path) -> tuple[Any, ...]:
    """The common Git registry, including a linked checkout's shared registry."""
    git_dir = _git_directory(repository)
    if git_dir is None:
        raise OSError(f"cannot resolve the worktree registry for {repository}")
    registry = _common_git_directory(git_dir) / "worktrees"
    stamp = _held_input_signature(registry)
    entries = (
        file_memo.memoized(
            "obligation_held_registry_entries",
            registry,
            lambda: tuple(sorted(registry.glob("*/gitdir"))),
        )
        if stamp is not None
        else ()
    )
    return (
        str(registry),
        stamp,
        tuple((str(path), _held_input_signature(path)) for path in entries),
    )


def _held_registered_worktrees(
    repository: Path, *, signature: tuple[Any, ...] | None = None
) -> list[Path]:
    """List Git's worktrees once per registry change, using the shared memo."""
    if signature is None:
        try:
            signature = _worktree_registry_signature(repository)
        except OSError:
            return _registered_worktrees(repository)
    try:
        return file_memo.memoized(
            "obligation_held_registered",
            Path(__file__),
            lambda: _held_registry_changes(repository, signature),
            variant=(str(repository), signature),
        )
    except OSError:
        # A registration can disappear between validation and reading gitdir.
        return _registered_worktrees(repository)


# Retain mutable indexes separately from parsed document views. A refresh updates
# these under one lock; callers receive the file memo's read-only answer view.
_HELD_SOURCE_SIGNATURE: ContextVar[tuple[Any, ...] | None] = ContextVar(
    "held_source_signature", default=None
)
_HELD_READ_LOCK = threading.RLock()
_HELD_RECORD_READS: OrderedDict[tuple[str, str], Any] = OrderedDict()
_HELD_REGISTRY_READS: OrderedDict[str, Any] = OrderedDict()
# The generation that distinguishes a retry from the failed read whose
# memoised answer it must not be served. It lives outside the bounded index
# cache because an evicted or cleared entry would otherwise leave the retry
# keyed as if no lookup had happened, which is the key the failed answer was
# stored under. It advances only on a failed lookup and keeps one small integer
# per project, so it needs no bound of its own.
_HELD_RETRY_GENERATIONS: dict[tuple[str, str], int] = {}
_HELD_READ_LIMIT = 64


def _held_remember(cache: OrderedDict, key: Any, value: Any) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _HELD_READ_LIMIT:
        cache.popitem(last=False)


def _held_registry_changes(repository: Path, signature: tuple[Any, ...]) -> list[Path]:
    """Read only added or replaced Git registry entries after the first listing."""
    if len(signature) != 3:
        return _registered_worktrees(repository)
    registry, _stamp, identities = signature
    current = dict(identities)
    with _HELD_READ_LOCK:
        previous = _HELD_REGISTRY_READS.get(registry)
        old, paths, base = previous if previous is not None else ({}, {}, set())
        paths = dict(paths)
        for name in old.keys() - current.keys():
            paths.pop(name, None)
        for name, identity in current.items():
            if previous is None or old.get(name) != identity:
                gitfile = Path(Path(name).read_text().strip())
                if gitfile.name != ".git":
                    raise OSError(f"invalid worktree registration: {name}")
                paths[name] = gitfile.parent.resolve()
        if previous is None:
            base = set(_registered_worktrees(repository)) - set(paths.values())
        _held_remember(_HELD_REGISTRY_READS, registry, (current, paths, base))
        return sorted(base | set(paths.values()))


class _HeldWorktreeState:
    """Track affected trees around the shared record naming index."""

    def __init__(self, aggregate_rows: Sequence[Mapping[str, Any]]) -> None:
        self.records = WorktreeRecordIndex()
        self.aggregate = {
            str(row.get("run_id")) for row in aggregate_rows if row.get("run_id")
        }
        self.extra: set[str] = set()
        self.trees: dict[Any, set[Path]] = {}
        self.inspected: set[Path] = set()
        self.matched: dict[Path, Mapping[str, Any]] = {}
        self.held: dict[Path, Mapping[str, Any]] = {}
        # Advances when a read could not look up a tree's rows. The published
        # pass is memoised on its source signature, which a transient store
        # failure does not move, so the failed answer would be reused until an
        # unrelated rewrite. The generation is part of that key, so the next
        # refresh recomputes instead of taking the failed answer.
        self.generation = 0

    def replace(
        self, key: Any, row: Mapping[str, Any] | None, retained: Path | None = None
    ) -> set[Path]:
        names = (
            self.records.remove(key)
            if row is None
            else self.records.replace(key, row, retained=retained, position=key)
        )
        affected: set[Path] = set()
        for name in names:
            affected.update(self.trees.get(name, ()))
        return affected

    def refresh_trees(self, inspected: set[Path], affected: set[Path]) -> None:
        """Re-file the trees this read inspected, holding only those still owed.

        A tree stops being held when no record names it any more, when its
        release is already owned, or when it carries no work a landing would
        have taken: a tree that survived its run but holds nothing unmerged
        only costs someone a look, while a row claiming otherwise costs a
        reader their trust in every row beside it.

        ``matched`` keeps the record of every inspected tree a row still names,
        judged by nothing else. The duty view is the wrong answer for a caller
        deciding which trees it may free: a landing empties the tree of exactly
        the work the duty view judges against, so the tree the landing could
        release stops being a duty as the landing completes.
        """
        for tree in self.inspected - inspected:
            self.held.pop(tree, None)
            self.matched.pop(tree, None)
            for name in self.records.worktree_keys(tree):
                self.trees[name].discard(tree)
                if not self.trees[name]:
                    del self.trees[name]
        for tree in inspected - self.inspected:
            for name in self.records.worktree_keys(tree):
                self.trees.setdefault(name, set()).add(tree)
            affected.add(tree)
        self.inspected = inspected
        for tree in affected & inspected:
            record = _holding_record(tree, self.records)
            if record is None:
                self.matched.pop(tree, None)
                self.held.pop(tree, None)
                continue
            self.matched[tree] = record
            release = record.get("release")
            if (
                isinstance(release, Mapping)
                and release.get("worktree_released") is True
            ) or not _tree_holds_unmerged_work(tree):
                self.held.pop(tree, None)
            else:
                self.held[tree] = record


def _filed_rows(index: _HeldWorktreeState) -> tuple[Mapping[str, Any], ...]:
    """The records an index was filed from, in promotion order.

    A reader of the history wants the rows the ledger's own reader would have
    returned, so they are ordered by the key :func:`reckon.ledger.load` sorts
    its store rows by rather than by the order an incremental pass happened to
    update them in.
    """
    return tuple(sorted(index.records.rows(), key=ledger.promotion_order_key))


def _held_worktree_records_read(
    project: str, repository: Path, *, signature: tuple[Any, ...] | None = None
) -> _RecordedPass:
    """Apply changed run documents and tree registrations to the previous answer.

    File identities are still validated, including in-place document edits.
    Only changed documents are decoded and filed, and only trees those rows
    name or whose registration/presence/occupancy changed are matched again.
    An aggregate rewrite rebuilds the index because its JSON envelope carries
    no per-row change identities; a refused merged read keeps the unrefused
    document-reader fallback rather than losing duties from healthy records.
    The rows the index was filed from travel with the answer, so a second
    derivation of the same tick reads the history this one already read.
    """
    signature = (
        signature
        or _HELD_SOURCE_SIGNATURE.get()
        or _held_records_signature(project, repository)
    )
    if signature is None:
        # The source cannot be validated: make a fresh read, never reuse it.
        registered = _held_registered_worktrees(repository)
        present = tuple(
            tree for tree in registered if tree != repository and tree.is_dir()
        )
        signature = ("", None, ("", ()), None, present, tuple(_live_worktrees(project)))
        reusable = False
    else:
        reusable = True
    _aggregate, aggregate_stamp, documents, _registry, present, occupied = signature
    identities = dict(documents[1])
    inspected = set(present) - set(occupied) - {repository}
    cache_key = (project, str(repository))
    with _HELD_READ_LOCK:
        previous = _HELD_RECORD_READS.get(cache_key) if reusable else None
        if previous is None and not inspected:
            # Nothing is held and no answer stands from an earlier tick, so this
            # read owes no history: a project with no retained tree answers no
            # tree duty, and the one caller that wants the rows (the section-
            # accounting duty) is told so by ``rows`` being None and asks the
            # writers' own session projection instead.
            return _EMPTY_PASS
        uninspected: set[Path] = set()
        if previous is None or previous[0] != aggregate_stamp:
            from_store = _namings_answer_from_store(project, repository)
            fresh = _run_namings(project, repository, from_store)
            rows = (
                fresh[1] if fresh is not None else _run_file_rows(project, repository)
            )
            try:
                aggregate_rows = ledger.load_aggregate(
                    project, _ledger_read_root(project, repository)
                )[0]["runs"]
            except Exception:  # noqa: BLE001 - unreadable aggregates contribute no rows
                aggregate_rows = []
            index = _HeldWorktreeState(aggregate_rows)
            # Continue the generation the retry marker holds, so a rebuild
            # after the parsed index was evicted neither restarts at the key a
            # failed answer is stored under nor loses the need to retry.
            index.generation = _HELD_RETRY_GENERATIONS.get(cache_key, 0)
            aggregate_order: dict[Any, deque[int]] = defaultdict(deque)
            for ordinal, row in enumerate(aggregate_rows):
                aggregate_order[
                    (str(row.get("run_id") or ""), ledger.promotion_order_key(row))
                ].append(ordinal)
            for position, row in enumerate(rows):
                run_id = str(row.get("run_id") or "")
                retained = (
                    fresh[0][run_id][1]
                    if fresh is not None and run_id in fresh[0]
                    else _retained_worktree(row)
                )
                if run_id in index.aggregate or not run_id:
                    ordinals = aggregate_order[
                        (run_id, ledger.promotion_order_key(row))
                    ]
                    key = (0, ordinals.popleft() if ordinals else position)
                else:
                    key = (1, run_id)
                    index.extra.add(run_id)
                index.replace(key, row, retained)
            # The store's projection narrows to the rows it can still serve,
            # so a row the aggregate kept after its document went away is not
            # in the read above even though the ledger still holds it. That
            # row is filed from the aggregate's own position, or a rebuild over
            # a rewritten aggregate drops the duty its older rows still owe.
            #
            # Two readers can answer the read, and they differ here. The store's
            # projection answers the project's history once it holds the
            # project, so a run it does not deliver is completed from the
            # aggregate. The merged reader has instead already decided which
            # aggregate rows are readable: a row the aggregate gained after the
            # projection was last completed reaches no reader through it, and
            # filing that row would attribute a tree to a run the whole-ledger
            # read attributes to an earlier one. A row carrying no run id is a
            # row neither reader can hold — the store is keyed by run identity —
            # so it is filed from the aggregate whichever reader answered.
            delivered = {str(row.get("run_id") or "") for row in rows}
            for ordinals in aggregate_order.values():
                for ordinal in ordinals:
                    row = aggregate_rows[ordinal]
                    run_id = str(row.get("run_id") or "")
                    if run_id and run_id in delivered:
                        # Filed above; filing the aggregate's copy would
                        # put one row in the index twice.
                        continue
                    if run_id and not from_store:
                        # The merged reader answers the project's history.
                        continue
                    index.replace((0, ordinal), row, _retained_worktree(row))
            affected = set(inspected)
        else:
            _stamp, old_identities, index = previous
            had_extra = bool(index.extra)
            affected = set()
            for name in old_identities.keys() | identities.keys():
                if old_identities.get(name) == identities.get(name):
                    continue
                source = Path(name)
                run_id = source.stem
                row = None
                if name in identities:
                    try:
                        row = ledger.normalize_identity(ledger._read_run(source))
                    except ledger.LedgerError:
                        # A damaged document cannot erase the aggregate's copy.
                        row = None
                if run_id in index.aggregate:
                    # The aggregate remains authoritative for duplicate copies,
                    # including the unrefused reader's conflict fallback.
                    continue
                if row is None:
                    index.extra.discard(run_id)
                else:
                    index.extra.add(run_id)
                affected.update(
                    index.replace(
                        (1, run_id),
                        row,
                        _retained_worktree(row) if row is not None else None,
                    )
                )
            # A tree registered since the last read was not among the trees the
            # fresh build asked the store about, so the row naming it was never
            # filed: the row names no tree that existed then. Asking the store
            # for the rows naming just the trees that appeared files that duty
            # without reading the whole history again.
            new_trees = inspected - index.inspected
            if new_trees:
                rows = _rows_naming_trees(project, repository, new_trees)
                if rows is None:
                    # The store could not say which rows name these trees.
                    # Leave them out of the inspected set and move the
                    # generation on, so neither this read's index nor its
                    # memoised answer records them: the next refresh asks
                    # again instead of dropping the duty until an unrelated
                    # aggregate rewrite.
                    uninspected = new_trees
                    index.generation += 1
                    with _HELD_READ_LOCK:
                        _HELD_RETRY_GENERATIONS[cache_key] = index.generation
                else:
                    for row in rows:
                        run_id = str(row.get("run_id") or "")
                        if not run_id or run_id in index.aggregate:
                            continue
                        index.extra.add(run_id)
                        affected.update(
                            index.replace((1, run_id), row, _retained_worktree(row))
                        )
            if had_extra != bool(index.extra):
                affected.update(inspected)
        index.records.order_key = ledger.promotion_order_key if index.extra else None
        index.refresh_trees(inspected - uninspected, affected)
        if reusable:
            _held_remember(
                _HELD_RECORD_READS, cache_key, (aggregate_stamp, identities, index)
            )
        return _RecordedPass(dict(index.held), dict(index.matched), _filed_rows(index))


def _held_worktrees_by_session(
    project: str, *, now: datetime
) -> dict[str, list[dict[str, Any]]]:
    """One session's held-worktree duties, from the trees that are still held.

    The session is the directory the tree was created under, which is the
    session that dispatched the run whose record still names it.
    """
    docs_dir = _store._docs_dir_for_project(project)
    if docs_dir is None:
        return {}
    repository = docs_dir.parent.resolve()
    by_session: dict[str, list[dict[str, Any]]] = {}
    for worktree, record in _held_worktree_records(project).items():
        run_id = str(record.get("run_id") or "")
        if not run_id:
            # No run record names this tree, so there is no run a sweep could
            # be confined to; the ledger itself is the remedy, and the duty
            # must not widen to a repository-wide sweep.
            continue
        command = " ".join(
            shlex.quote(part)
            for part in (
                "reckon",
                "crew",
                "gc",
                "--repo",
                str(repository),
                "--project",
                project,
                "--run",
                run_id,
                "--apply",
            )
        )
        retention = record.get("worktree_retention")
        retained_at = (
            retention.get("retained_at") if isinstance(retention, Mapping) else None
        )
        by_session.setdefault(worktree.parent.name, []).append(
            {
                "kind": "worktree-held",
                "run_id": run_id,
                "node": str(record.get("node") or ""),
                "plan": str(record.get("plan") or ""),
                "age_seconds": _seconds_since(
                    retained_at or record.get("completed_at"),
                    now=now,
                ),
                "next_command": command,
            }
        )
    return by_session


def _held_worktrees(
    project: str, session: str, *, now: datetime
) -> list[dict[str, Any]]:
    """One session's held worktrees, sliced from the fleet-wide derivation."""
    return _held_worktrees_by_session(project, now=now).get(session, [])


def stored_review_for_run(
    project: str,
    run_id: str,
    pointer: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """The one reading of a run's stored review, shared by its two readers.

    A dimension duty follows from a stored review that exists, whether or not
    the run's worktree survives, and the command that disposes a duty has to
    reach the same record the duty was built from: a row the coordinator is
    shown and no command can retire is worse than no row. Both readers take
    this function with these arguments, so the selection cannot drift between
    them. The head comes from the resolver every other reader uses
    (:func:`reckon.crew.recovery._review_head_and_tree`), so a run whose
    worktree has been reclaimed is keyed to the head its own record carries
    rather than to the shared checkout's HEAD, and the tree alongside it is
    the one the head belongs to. A record naming no resolvable head is read
    through the store's newest record for the run, the evidence there is: a
    low dimension is a finding about a review that exists, and a reclaimed
    worktree neither supplies nor retires one. The second element is the head
    a non-matching record named, empty when none, so a writer can name the
    disagreement rather than report an absence.
    """
    head, tree = recovery._review_head_and_tree(pointer)
    if not head:
        return review_records.memoised_read(
            "obligation_headless_review",
            (project, run_id, review_records.review_entries_signature(project, run_id)),
            lambda: (
                recovery.newest_review_for_headless_run(
                    project, run_id, reclaimed=False
                ),
                "",
            ),
        )
    return _selected_review(project, run_id, head, tree=tree)


def _review_is_hot(
    project: str,
    run_id: str,
    record: Mapping[str, Any],
    *,
    closed: set[str],
) -> bool:
    """Whether a run's stored review still owes a live duty.

    The lifecycle is derived once, in :mod:`reckon.crew.review_lifecycle`, and
    consulted here through its hot-set predicate so the states a live reader
    acts on are not restated. A review lands once its run has a ledger row —
    promoted, or closed without promotion — and is superseded once a later
    review of the same run exists; either way it describes work in the past and
    raises no duty. The run's other stored reviews are the candidates for
    superseding this one, read from the store's own rows so a by-head selection
    cannot hide a later round.
    """
    later = review_records.memoised_read(
        "obligation_review_rounds",
        (project, run_id, review_records.review_entries_signature(project, run_id)),
        lambda: [
            other
            for _path, other in review_module.stored_records_for_run(project, run_id)
        ],
    )
    return review_lifecycle.is_hot(
        record,
        run_closed=run_id in closed,
        later_records=later,
    )


def _sub_floor_items_by_session(
    project: str,
    floors: Mapping[str, Any],
    *,
    now: datetime,
) -> dict[str, list[dict[str, Any]]]:
    """Return one duty per undisposed review dimension below its declared floor.

    The review is selected through :func:`stored_review_for_run`, the reading
    the disposition command takes too, so a duty row is always one the writer
    can retire and a record describing a superseded revision cannot stand in
    for the current one. A run whose worktree has been reclaimed is keyed to
    the head its own record carries rather than to the shared checkout's HEAD.
    Each row names the run the review is about — the run whose work carries
    the low dimension — and carries the dimension, the score it was given and
    the floor it fell below, so a reader can see the finding without opening
    the record.

    A review with no floor declared for the dimension, and a dimension already
    answered by a disposition in the closed set, produce nothing. The total is
    not consulted: a high total over four strong dimensions does not retire a
    fifth one that sits below its floor, which is the case this duty exists
    for.
    """
    if not floors:
        return {}
    from reckon.crew.open_run_index import has_row

    closed = {
        str(pointer.get("run_id") or "")
        for pointer in _live_pointers(project)
        if pointer.get("run_id") and has_row(project, str(pointer["run_id"]))
    }
    by_session: dict[str, list[dict[str, Any]]] = {}
    for pointer in _live_pointers(project):
        session = str(pointer.get("session") or "")
        run_id = str(pointer.get("run_id") or "")
        if not run_id:
            continue
        signature = review_records.review_entries_signature(project, run_id)
        newest = review_records.memoised_read(
            "obligation_review_presence",
            (project, run_id, signature),
            lambda run_id=run_id: review_module.read_review(project, run_id),
        )
        if newest is None:
            # A run with no stored review owes no dimension duty, and the head
            # is consulted only to choose between reviews that exist, so
            # resolving it here would launch one git process per live run per
            # sweep for an answer that cannot name a duty.
            continue
        record, _described = stored_review_for_run(project, run_id, pointer)
        if not record:
            continue
        if not _review_is_hot(project, run_id, record, closed=closed):
            # A review is a live duty only while it is hot. A run review lands
            # once its run has a ledger row and is superseded once a later
            # review of the same run exists, and a landed or superseded review
            # is the archive: it describes work in the past, so a dimension
            # below its floor is kept but no longer owed.
            continue
        node = pointer.get("node") or {}
        for finding in review_dispositions.sub_floor_dimensions(record, floors):
            # The fold and the exemption are the two shapes one disposition
            # takes, rendered once by the writer's own module so a duty row and
            # a refusal cannot spell the same command two ways. They travel as
            # two fields because next_command is read as one runnable command,
            # and a second --kind in it would name two dispositions at once.
            fold, exempt = review_dispositions.dispose_commands(
                project,
                run_id,
                f"--dimension {shlex.quote(str(finding['dimension']))}",
                review_run_id=str(record.get("review_run_id") or "") or None,
                rubric=_cli_review_rubric(record),
            )
            by_session.setdefault(session, []).append(
                {
                    "kind": SUB_FLOOR_DUTY_KIND,
                    "run_id": run_id,
                    "node": str(node.get("id") or run_id),
                    "plan": str(node.get("plan") or ""),
                    "age_seconds": _seconds_since(record.get("timestamp"), now=now),
                    "dimension": finding["dimension"],
                    "score": finding["score"],
                    "floor": finding["floor"],
                    "next_command": fold,
                    "exempt_alternative": exempt,
                }
            )
    return by_session


def _sub_floor_items(
    project: str,
    session: str,
    floors: Mapping[str, Any],
    *,
    now: datetime,
) -> list[dict[str, Any]]:
    """One session's sub-floor duties, sliced from the fleet-wide derivation."""
    return _sub_floor_items_by_session(project, floors, now=now).get(session, [])


def undisposed_sub_floor_runs_by_session(
    project: str,
) -> dict[str, tuple[str, ...]]:
    """The runs whose review still owes an undisposed sub-floor dimension.

    Closure reads this beside its unreconciled-run count, so a session cannot
    close over a review whose dimension sits below its declared floor without
    answering it. The population is the one the obligations view derives — the
    same stored review, the same hot-set predicate and the same declared
    dispositions. The key ``""`` holds the runs with no recorded owner, which a
    session-narrowed closure counts for every session, exactly as it counts an
    ownerless unreconciled run.

    A project whose flight layer cannot be resolved, or that declares no floor,
    owes none: there is no standard to measure a stored score against, and an
    unreadable answer is not a finding.
    """
    try:
        floors = review_dispositions.declared_dimension_floors(
            flight.resolve(project).config
        )
    except (flight.FlightConfigError, OSError, ValueError):
        return {}
    if not floors:
        return {}
    rows = _sub_floor_items_by_session(project, floors, now=_utc_now())
    return {
        session: tuple(sorted({str(item["run_id"]) for item in items}))
        for session, items in rows.items()
    }


def recent_limit_resets(session: str) -> list[dict[str, Any]]:
    """The recent limit resets that apply to one session, newest first.

    Read through the store's own reader with the horizon a re-armed producer
    announces by, so a session's limits are the ones its pane would still draw
    and the coordinator hook's prompt line cannot disagree with this view. The
    horizon is imported here rather than at module level: the watch module that
    owns it reaches back into this one.
    """
    from reckon.crew.lift_watch import RESET_HORIZON

    return budget_reset.recent_resets(session=session, horizon=RESET_HORIZON)


def _index_lag_paths(repository: Path) -> tuple[tuple[str, ...], str]:
    """The paths HEAD and the working tree hold while the index stages a delete.

    ``git diff --cached --diff-filter=D`` lists what the index records as
    deleted against HEAD. A path counts only when the file is still on disk and
    the checkout does not ignore it: a staged deletion whose file is gone is an
    ordinary intended removal, and a path untracked with ``git rm --cached``
    and then ignored is a deliberate one. The two are not distinguishable with
    certainty, which is why the finding is a notice naming the restore rather
    than a repair applied on the reader's behalf.
    """
    staged = run_git(
        repository,
        "diff",
        "--cached",
        "--name-only",
        "--diff-filter=D",
        "-z",
        "HEAD",
        env=INDEX_LAG_GIT_ENV,
    )
    names = (
        [os.fsdecode(name) for name in staged.stdout.split(b"\0") if name]
        if staged.returncode == 0
        else []
    )
    present = [name for name in names if (repository / name).exists()]
    if not present:
        return (), ""
    ignored_read = run_git(
        repository,
        "check-ignore",
        "-z",
        "--stdin",
        input=b"\0".join(os.fsencode(name) for name in present) + b"\0",
        env=INDEX_LAG_GIT_ENV,
    )
    if ignored_read.returncode not in (0, 1):
        return (), ""
    ignored = {os.fsdecode(name) for name in ignored_read.stdout.split(b"\0") if name}
    paths = tuple(sorted(set(present) - ignored))
    if not paths:
        return (), ""
    head_read = run_git(repository, "rev-parse", "HEAD", env=INDEX_LAG_GIT_ENV)
    head = (
        head_read.stdout.decode("utf-8", "surrogateescape").strip()
        if head_read.returncode == 0
        else ""
    )
    return paths, head


def _record_index_lag(paths: Sequence[str], head: str, *, now: datetime) -> None:
    """Append one line to the crew home's lag log unless this lag is recorded.

    The log is the only durable trace of an index that drifted, and its purpose
    is matching a later occurrence to its writer, so it names the instant, HEAD
    and the paths once per distinct lag. Best effort throughout: an unwritable
    crew home must not take the view down with it.
    """
    home = crew_home()
    key = hashlib.sha256(
        (head + "\0" + "\0".join(paths)).encode("utf-8", "surrogateescape")
    ).hexdigest()
    try:
        home.mkdir(parents=True, exist_ok=True)
        with exclusive_lock(home / (INDEX_LAG_SEEN_NAME + ".lock")):
            seen_path = home / INDEX_LAG_SEEN_NAME
            try:
                seen = json.loads(seen_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                seen = {}
            if not isinstance(seen, dict):
                seen = {}
            if key in seen:
                return
            stamp = now.astimezone(UTC).isoformat().replace("+00:00", "Z")
            line = json.dumps({"at": stamp, "head": head, "paths": list(paths)})
            with (home / INDEX_LAG_LOG_NAME).open("a", encoding="utf-8") as log:
                log.write(line + "\n")
            seen[key] = stamp
            pending = seen_path.with_name(seen_path.name + ".tmp")
            pending.write_text(
                json.dumps(seen, sort_keys=True) + "\n", encoding="utf-8"
            )
            os.replace(pending, seen_path)
    except OSError:
        return


def _index_lag_reading_key(repository: Path) -> tuple[Any, ...] | None:
    """What must move for a cached lag reading to stop describing this checkout.

    The index's stat identity moves on any write to it, and the head identity
    moves whenever the resolved commit does, so the key changes on both of the
    events that can make a cached notice wrong. The head identity is the one
    the follower's per-second freshness read uses: it resolves a linked
    worktree's pointer and packed refs as files, never by spawning git. None
    means the head cannot be read as files, and the caller then caches
    nothing — an unreadable identity is not a stable one.
    """
    head_identity = _head_identity(repository)
    if head_identity is None:
        return None
    git_dir = _git_directory(repository)
    try:
        index_signature: Any = file_memo.file_signature(
            (git_dir if git_dir is not None else repository / ".git") / "index"
        )
    except OSError:
        index_signature = None
    return (str(repository), index_signature, head_identity)


def _index_lag_notice(project: str, *, now: datetime) -> dict[str, Any] | None:
    """The notice one project's main checkout raises when its index lags HEAD.

    Read from the project's registered mount, which is the checkout every
    producer and follower of that project writes to, rather than from the
    caller's enclosing worktree. The notice is not run-scoped: it belongs to
    the project, so every session working it sees the same row.

    The reading is cached against the checkout's index stat identity and HEAD,
    and dropped when a named path stops existing: a sweep recomputes every
    session's payload on each tick, and a git subprocess per tick to learn that
    nothing moved is the cost that cache avoids. A write to the index or a
    moved HEAD changes the key, so the next read re-derives.
    """
    from reckon.crew.dispatch_sections import project_mount_repository

    repository = project_mount_repository(project)
    if repository is None:
        return None
    key = _index_lag_reading_key(repository)
    store_key = str(repository)
    cached = _INDEX_LAG_READINGS.get(store_key) if key is not None else None
    if cached is not None and cached[0] == key:
        notice = cached[1]
        if notice is None:
            return None
        if all((repository / path).exists() for path in notice["paths"]):
            return dict(notice)
    paths, head = _index_lag_paths(repository)
    if not paths:
        if key is not None:
            _INDEX_LAG_READINGS[store_key] = (key, None)
        return None
    _record_index_lag(paths, head, now=now)
    restore = "git -C {} reset -q -- {}".format(
        shlex.quote(str(repository)),
        " ".join(shlex.quote(path) for path in paths),
    )
    notice = {
        "kind": INDEX_LAG_DUTY_KIND,
        "run_id": "",
        "age_seconds": 0,
        "head": head,
        "paths": list(paths),
        "reason": (
            "the checkout's index stages these paths as deleted while HEAD and "
            "the working tree both still carry them, so a plain `git commit` "
            "there would record them as deleted"
        ),
        "next_command": restore,
    }
    # The notice belongs to the project, so it names no single run — but it is
    # counted among a session's duties, and a contract that every counted duty
    # names a run is met here by naming the ones whose landings the restore
    # unblocks: a session reading a count can trace it back to work rather than
    # to a checkout alone.
    notice["run_ids"] = [
        str(pointer.get("run_id") or "")
        for pointer in _live_pointers(project)
        if str(pointer.get("run_id") or "")
    ]
    if key is not None:
        _INDEX_LAG_READINGS[store_key] = (key, notice)
    return dict(notice)


def _source_file_signatures(
    repository: Path, paths: tuple[str, ...]
) -> tuple[Any, ...]:
    """The tracked source identities, including missing files and symlinks."""
    signatures = []
    for name in paths:
        try:
            signatures.append(
                file_memo.signature_from_stat((repository / name).lstat())
            )
        except OSError:
            signatures.append(None)
    return tuple(signatures)


def _unlanded_source_items(project: str) -> list[dict[str, Any]]:
    """Attribute staged or serving source absent from primary to a run's commit.

    Inspect both the index and disk: a staged copy can differ even when disk
    matches HEAD. Search a run's unmerged history, since its reviewed head may
    have advanced past the copy a refused landing left in this checkout.
    """
    from reckon.crew import merge
    from reckon.crew.dispatch_sections import project_mount_repository
    from reckon.path_classes import path_class

    repository = project_mount_repository(project)
    if repository is None:
        return []
    key = _index_lag_reading_key(repository)
    cached = _SOURCE_CLEAN_READINGS.get(str(repository))
    if key is not None and cached is not None and cached[0] == key:
        source_paths = cached[1]
        signatures = _source_file_signatures(repository, source_paths)
        if signatures == cached[2]:
            return []
    else:
        tracked = run_git(repository, "ls-files", "-z", env=INDEX_LAG_GIT_ENV)
        if tracked.returncode:
            return []
        source_paths = tuple(
            sorted(
                {
                    os.fsdecode(name)
                    for name in tracked.stdout.split(b"\0")
                    if name and path_class(os.fsdecode(name)) == "source"
                }
            )
        )
        signatures = _source_file_signatures(repository, source_paths)
    names: set[str] = set()
    for options in (("--cached",), ()):
        changed = run_git(
            repository,
            "diff",
            *options,
            "--name-only",
            "-z",
            "HEAD",
            env=INDEX_LAG_GIT_ENV,
        )
        if changed.returncode:
            return []
        names.update(
            os.fsdecode(name)
            for name in changed.stdout.split(b"\0")
            if name and path_class(os.fsdecode(name)) == "source"
        )
    if not names:
        # A clean answer is reusable only while the index, HEAD and every
        # tracked source identity agree. Compare both sides of the git read so
        # a source write during that read cannot become a cached clean answer.
        if (
            key is not None
            and _index_lag_reading_key(repository) == key
            and _source_file_signatures(repository, source_paths) == signatures
        ):
            _SOURCE_CLEAN_READINGS[str(repository)] = (key, source_paths, signatures)
        return []
    paths = sorted(names)
    index = merge._checkout_index(repository, paths)
    blobs: dict[str, set[str]] = {}
    for name in paths:
        primary = run_git(
            repository,
            "rev-list",
            "--objects",
            "HEAD",
            "--",
            name,
            env=INDEX_LAG_GIT_ENV,
        )
        if primary.returncode:
            continue
        known = {
            line.split(b" ", 1)[0].decode() for line in primary.stdout.splitlines()
        }
        candidates = {
            entry.split(" ")[1] for entry in index.get(name, "").split("\0") if entry
        }
        value = merge._checkout_path(repository / name)
        if value is not None and value[1] is not None:
            content = os.fsencode(value[1]) if isinstance(value[1], str) else value[1]
            hashed = run_git(
                repository,
                "hash-object",
                "--stdin",
                input=content,
                env=INDEX_LAG_GIT_ENV,
            )
            if hashed.returncode == 0:
                candidates.add(hashed.stdout.decode().strip())
        if candidates - known:
            blobs[name] = candidates - known
    if not blobs:
        return []
    records = {
        str(row.get("run_id") or ""): dict(row)
        for row in _run_file_rows(project, repository)
    }
    for pointer in _live_pointers(project):
        run_id = str(pointer.get("run_id") or "")
        records[run_id] = {**records.get(run_id, {}), **pointer}
    items = []
    for run_id, row in records.items():
        if not run_id:
            continue
        heads = list(row.get("commits") or [])
        heads.extend(str(row.get(key) or "") for key in ("head", "reviewed_head"))
        worktree = str(row.get("worktree") or "")
        if worktree:
            with suppress(merge.MergeError):
                heads.append(merge._rev_parse(Path(worktree), "HEAD"))
        matched: dict[str, str] = {}
        for head in dict.fromkeys(heads):
            if not re.fullmatch(r"[0-9a-f]{40,64}", head):
                continue
            history = run_git(
                repository,
                "rev-list",
                head,
                "^HEAD",
                "--",
                *blobs,
                env=INDEX_LAG_GIT_ENV,
            )
            if history.returncode:
                continue
            for revision in history.stdout.decode().splitlines():
                for name, candidates in blobs.items():
                    if (
                        name not in matched
                        and merge._blob_id(repository, revision, name) in candidates
                    ):
                        matched[name] = revision
        if matched:
            items.append(
                {
                    "kind": "unlanded-source",
                    "run_id": run_id,
                    "run_ids": [run_id],
                    "age_seconds": 0,
                    "paths": sorted(matched),
                    "head": next(iter(matched.values())),
                    "reason": (
                        f"the checkout's staged or serving source at {', '.join(sorted(matched))} "
                        f"matches unlanded commits of run {run_id}; no commit on the primary "
                        "branch carries that content, so a refused landing may be serving source"
                    ),
                    "next_command": " && ".join(
                        shlex.join(
                            [
                                "git",
                                "-C",
                                str(repository),
                                "diff",
                                *options,
                                "HEAD",
                                "--",
                                *matched,
                            ]
                        )
                        for options in (("--cached",), ())
                    ),
                }
            )
    return items


def _node_disk_notice(project: str) -> dict[str, Any] | None:
    """The project's fleet disk pressure, from the sampler on that node."""
    from reckon.crew.fleet_supervisor import node_disk_obligation

    return node_disk_obligation(project)


def session_scratch_items(
    project: str, session: str, *, now: datetime
) -> list[dict[str, Any]]:
    """Route the latest sampled scratch duties to their owning conversation.

    The fleet records pane-to-conversation bindings in sessions.tsv. A direct
    session-name match also supports sessions that publish their own identity.
    Reading the current atomic sample avoids replaying historical excess after
    cleanup; both the direct view and published payload call this reader.
    """
    from reckon.crew import fleet_supervisor

    name = fleet_supervisor.fleet_for_project(project)
    path = fleet_supervisor.session_scratch_snapshot_path({"FLEET_NAME": name})
    try:
        sample = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    if not isinstance(sample, Mapping):
        return []
    names = {session}
    bindings = sample.get("session_bindings") or {}
    if session in bindings:
        names.add(bindings[session])
    observed = parse_utc(sample.get("utc")) or now
    items = []
    for duty in sample.get("obligations", []):
        if not isinstance(duty, Mapping) or duty.get("session") not in names:
            continue
        largest = str(duty.get("largest_directory") or duty.get("path") or "")
        items.append(
            {
                "kind": "session-scratch-over-bound",
                "run_id": "",
                "age_seconds": max(0, int((now - observed).total_seconds())),
                "observed_at": observed.isoformat(),
                "record": str(path),
                "reason": str(
                    duty.get("reason") or "session scratch exceeds its bound"
                ),
                "paths": [largest],
                "next_command": "du -sh -- " + shlex.quote(largest),
            }
        )
    return items


PLAN_REVIEW_UNANSWERABLE_KIND = "plan-review-unanswerable"
PLAN_REVIEW_UNANSWERED_KIND = obligation_snapshot._PLAN_REVIEW_UNANSWERED_KIND
PLAN_REVIEW_FINDINGS_BY_RECORD = obligation_snapshot.PLAN_REVIEW_FINDINGS_BY_RECORD


def _unanswerable_plan_review(project: str, plan: str) -> int:
    """How many findings a plan's open stored reviews leave unanswered.

    A review is open while its findings still await an answer, are not
    superseded and its unit has not landed. The count is the set-aside reason:
    with no live coordinator of the plan, no session is going to answer them,
    so the requests the review holds wait on work nobody has. Which reviews
    count as open, and which of their findings hold anything, are the answer
    stage's own reads, so this reason cannot disagree with the stage that would
    have answered them.
    """
    from reckon.crew import plan_review
    from reckon.crew.admission import answer_compose

    plan_path = answer_compose._plan_path(project, plan)
    if plan_path is None:
        return 0
    try:
        reviews = plan_review.list_plan_reviews(project, plan_slug=plan)
    except (OSError, ValueError):
        return 0
    return sum(
        len(answer_compose._open_findings(record, plan_path))
        for record in answer_compose._live_open_reviews(reviews, plan_path)
    )


def _plan_coordinator_sessions(
    project: str, *, live_only: bool = False
) -> dict[str, str]:
    """The coordinating session of each plan, answered once per shared block.

    Inside :func:`admission_coordinators_shared` every caller asking the same
    question of the same project reads the first answer; outside it each call
    resolves afresh. A copy is returned so no caller can change another's.
    """
    resolutions = _SWEEP_COORDINATOR_RESOLUTIONS.get()
    if resolutions is None:
        return _resolve_plan_coordinator_sessions(project, live_only=live_only)
    key = (project, live_only)
    if key not in resolutions:
        resolutions[key] = _resolve_plan_coordinator_sessions(
            project, live_only=live_only
        )
    return dict(resolutions[key])


def _resolve_plan_coordinator_sessions(
    project: str, *, live_only: bool = False
) -> dict[str, str]:
    """The coordinating session of each plan, by slug, where one is recorded.

    A stored review composed by the station carries no session, so the session
    that owns answering it is the one coordinating the plan rather than the one
    that composed the record. The coordinator is the session of the plan's most
    recent dispatch, derived by the one resolver the rest of the fleet reads, so
    this view and the directory name the same session. A plan with no
    coordinator inside the window is absent from the answer rather than mapped
    to an empty session.
    """
    from reckon.crew.plan_coordinator import resolve_plan_coordinators

    try:
        resolved = (
            resolve_plan_coordinators(project, pointers=_live_pointers(project))
            if live_only
            else resolve_plan_coordinators(project)
        )
    except (OSError, ValueError):
        return {}
    sessions: dict[str, str] = {}
    for slug, row in (resolved.get("plans") or {}).items():
        session = str((row or {}).get("coordinator") or "").strip()
        if session:
            sessions[str(slug)] = session
    if live_only:
        reachable = _session_reachability(sessions.values())
        sessions = {
            slug: session
            for slug, session in sessions.items()
            if reachable.get(session) is True
        }
    return sessions


def plan_review_unanswered_items_by_session(
    project: str, *, now: datetime | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Duties for stored plan reviews whose findings still await an answer.

    A stored review of a plan is the business of the session coordinating that
    plan until its findings are answered, the plan lands, or a later review of
    the same unit supersedes it — whoever composed the record. A review composed
    by another session, or by the station with no session at all, therefore
    reaches the coordinator rather than the composer, so a review nobody's
    coordinator knows about cannot sit unanswered. Where the plan has no
    coordinator, the record's own session still carries it rather than the duty
    being dropped. The lifecycle is the derivation every other reader shares, so
    a landed or superseded review raises nothing here and a session is never
    sent to answer a record the work has already passed. One row is raised per
    plan, naming how many findings remain and their ids, because a single answer
    pass disposes them all and one row per finding would repeat the same remedy.
    """
    from reckon.crew import plan_review, review_lifecycle

    instant = _utc_now() if now is None else now
    try:
        reviews = plan_review.list_plan_reviews(project)
    except (OSError, ValueError):
        return {}
    try:
        states = review_lifecycle.review_lifecycles(project)
    except (OSError, ValueError):
        return {}
    coordinators: dict[str, str] | None = None
    grouped: dict[tuple[str, str, int], dict[str, Any]] = {}
    for record in reviews:
        path = str(record.get("review_path") or "")
        if states.get(path) != review_lifecycle.OPEN:
            continue
        unanswered = plan_review.unanswered_findings(record)
        if not unanswered:
            continue
        slug = str(record.get("plan_slug") or "")
        if coordinators is None:
            # Resolved once per read, and only when an open unanswered review
            # needs it: the ledger and live-pointer walk costs more than the
            # common case of no review owing an answer.
            coordinators = _plan_coordinator_sessions(project)
        session = coordinators.get(slug) or str(record.get("session") or "").strip()
        if not session:
            continue
        try:
            version = int(record.get("plan_version") or 0)
        except (TypeError, ValueError):
            version = 0
        row = grouped.get((session, slug, version))
        if row is None:
            started = parse_utc(record.get("timestamp") or record.get("dispatched_at"))
            identity = str(record.get("review_run_id") or "").strip() or Path(path).stem
            row = {
                "kind": PLAN_REVIEW_UNANSWERED_KIND,
                "run_id": identity or f"plan-review:{slug}",
                "plan": slug,
                "plan_version": version,
                "unanswered_count": 0,
                "finding_ids": [],
                "age_seconds": (
                    max(0, int((instant - started).total_seconds()))
                    if started is not None
                    else 0
                ),
                "reason": "",
                "next_command": plan_review.answer_invocation(
                    project, slug, unanswered[0]
                ),
            }
            grouped[(session, slug, version)] = row
        row["finding_ids"].extend(unanswered)
        row["unanswered_count"] = len(row["finding_ids"])
        # The record each finding was read from, so a reader of a held snapshot
        # can re-read those files and drop a finding answered since it was taken.
        if path:
            row.setdefault(PLAN_REVIEW_FINDINGS_BY_RECORD, {}).setdefault(
                path, []
            ).extend(unanswered)
    items: dict[str, list[dict[str, Any]]] = {}
    for (session, _slug, _version), row in grouped.items():
        count = int(row["unanswered_count"])
        row["reason"] = (
            f"{count} unanswered finding(s) on the stored review of plan {row['plan']}"
        )
        items.setdefault(session, []).append(row)
    return items


def held_plan_review_requests(
    live_pointers: Iterable[Mapping[str, Any]],
    *,
    session: str,
    project: str,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """The requests one session has held on their plans' review, by plan.

    Grouped by ``(owner project, plan)``: one composed review answers every
    request a plan holds, so the caller owes one duty per plan rather than one
    per request. The hold is read through the rule the reflex reads, so the
    plan the pass must weigh is the plan this view reports.

    A request the admission service filed for a plan this session coordinates
    is included too. The service files such a request for the plan rather than
    by anyone answering for it, so it can neither compose the review nor answer
    one already stored: the plan's live coordinator is the session that can, and
    the duty names the held request rather than leaving it in a queue the
    service reads only as held.
    """
    from reckon.crew.admission import review_compose

    coordinators: dict[str, str] | None = None
    review_holds: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for pointer in live_pointers:
        if not queue_admission.held_on_plan_review(pointer):
            continue
        plan = str(pointer.get("plan") or (pointer.get("node") or {}).get("plan") or "")
        if str(pointer.get("session") or "") != session:
            if not review_compose._is_service_filed(pointer):
                continue
            if coordinators is None:
                coordinators = _plan_coordinator_sessions(project, live_only=True)
            if coordinators.get(plan.split("#", 1)[0]) != session:
                continue
        owner = str(pointer.get("project") or project)
        review_holds.setdefault((owner, plan), []).append(dict(pointer))
    return review_holds


def plan_review_owed_items(
    live_pointers: Iterable[Mapping[str, Any]],
    *,
    session: str,
    project: str,
    now: datetime,
) -> list[dict[str, Any]]:
    """One existing review hold duty per plan, shared by live and stored views."""
    items: list[dict[str, Any]] = []
    review_holds = held_plan_review_requests(
        live_pointers, session=session, project=project
    )
    if review_holds:
        from reckon.crew import plan_review

        recorded_by_owner: dict[str, dict[str, dict[str, Any]]] = {}
        for (owner, plan), held in review_holds.items():
            started = [
                parse_utc((pointer.get("queue_hold") or {}).get("started_at"))
                for pointer in held
            ]
            ages = [int((now - moment).total_seconds()) for moment in started if moment]
            # Why the reflex could not compose the review this request waits
            # on, when it has recorded one: a unit at its review cap, or an
            # unanswered finding with its id. The row names it beside the
            # remedy so the owner reads why the review is still owed rather
            # than only that it is.
            recorded = recorded_by_owner.get(owner)
            if recorded is None:
                recorded = plan_review._reflex_obligations(owner)
                recorded_by_owner[owner] = recorded
            obligation = recorded.get(plan) or {}
            items.append(
                {
                    "kind": "plan-review-owed",
                    "run_id": str(held[0].get("run_id") or ""),
                    "plan": plan,
                    "held_count": len(held),
                    "age_seconds": min(ages) if ages else 0,
                    "reason": queue_admission.PLAN_REVIEW_HELD_REASON,
                    "review_obligation": str(obligation.get("reason") or ""),
                    "finding_ids": [
                        str(finding_id)
                        for finding_id in (obligation.get("finding_ids") or [])
                    ],
                    "next_command": plan_review.review_invocation(
                        owner, plan, session=session
                    ),
                }
            )
    return items


def unreleased_hold_items(
    live_pointers: Iterable[Mapping[str, Any]],
    *,
    project: str,
    now: datetime,
) -> list[dict[str, Any]]:
    """One row per plan whose held requests name no actor that will release them.

    The queue view reports such a request as unreleased rather than counting it
    as an ordinary hold. That reading is owed to the project as well: the hold's
    dispatcher may have ended, so a view built for one session would never show
    it, while any live session working the project can still dispatch the work
    or release the request.
    """
    from reckon.crew import queue_view, recovery_classification
    from reckon.crew.admission import releaser as releaser_module
    from reckon.crew.admission.holds import _is_node_contract_refusal

    pointers = [
        pointer
        for pointer in live_pointers
        if str(pointer.get("project") or project) == project
    ]
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for pointer in pointers:
        # A request an admission pass refused already carries its own duty, one
        # that names the refusal behind it. That duty is not an unreleased hold
        # however the request's hold record composes, and raising a second one
        # for the same request would report a wait as an orphan. A node
        # contract refusal is read here as well as through the remedy: that
        # reader deliberately withholds a remedy for it, because the contract
        # duty publishes the repair, so the remedy alone cannot see it.
        if recovery_classification._queued_failure_remedy(pointer) is not None:
            continue
        if _is_node_contract_refusal(pointer.get("failure")):
            continue
        hold = queue_view._hold(pointer)
        if hold is None:
            # A parked request whose record composes no hold still names the
            # session that parked it; one naming no session is unreleased, and
            # the queue view reads it the same way.
            if str(pointer.get("phase") or "") != queue_admission.HELD_PHASE:
                continue
            if releaser_module.parked_releaser(pointer, pointers) is not None:
                continue
        else:
            if str(hold.get("verdict") or "") in queue_view.TURN_WAITING_HOLDS:
                continue
            if releaser_module.releaser_of(pointer, hold, live=pointers) is not None:
                continue
        plan = str(pointer.get("plan") or (pointer.get("node") or {}).get("plan") or "")
        grouped.setdefault(plan, []).append(pointer)

    items: list[dict[str, Any]] = []
    for plan, held in grouped.items():
        started = [
            parse_utc((pointer.get("queue_hold") or {}).get("started_at"))
            or parse_utc(pointer.get("queued_at"))
            for pointer in held
        ]
        ages = [int((now - moment).total_seconds()) for moment in started if moment]
        first = held[0]
        run_id = str(first.get("run_id") or "")
        items.append(
            {
                "kind": UNRELEASED_HOLD_DUTY_KIND,
                "run_id": run_id,
                "node": str((first.get("node") or {}).get("id") or ""),
                "plan": plan,
                "held_count": len(held),
                "age_seconds": max(0, min(ages)) if ages else 0,
                "reason": releaser_module.unreleased_reason(first),
                "next_command": (
                    f"dispatch a coordinator for plan {plan!r}, or release the "
                    f"request: reckon crew queue release --run {run_id} "
                    f"--reason '<why>'"
                ),
            }
        )
    return items


def resolve_obligation_session(project: str, session: str) -> str:
    """Resolve an exact identity or one unambiguous prefix of a known session."""
    from reckon.crew import directory, harness_sessions, station_obligations

    pointers = _live_pointers(project)
    sessions = obligation_snapshot.station_sessions(project)
    sessions.update(directory.dispatching_sessions(project, pointers))
    sessions.update(sessions_for_nudges(project, pointers))
    sessions.update(
        str(row.get("session") or "")
        for row in station_obligations.follower_rows(project)
    )
    sessions.update(station_obligations.live_host_sessions(project))
    sessions.update(harness_sessions.addresses())
    sessions.update(tree.parent.name for tree in _held_worktree_records(project))
    sessions.discard("")
    if session in sessions:
        return session
    matches = sorted(known for known in sessions if known.startswith(session))
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise CrewError(
            f"session {session!r} is ambiguous; matches: {', '.join(matches)}"
        )
    raise CrewError(f"unknown session {session!r} for project {project!r}")


@operational_read
def obligations(
    project: str, session: str, *, fields: Iterable[str] | None = None
) -> dict[str, Any]:
    """Return every current duty owed by one coordinator session.

    Live duty kinds are a projection of :func:`recovery.recover`; the
    promotable grace comes from the same resolved flight configuration used by
    dispatch.  The result is ordered oldest first so the first row is also the
    most urgent age signal.

    Every duty row is built here and projected here, through the one projection
    :func:`reckon.crew.query.project_run_rows`, so this view carries the section
    the run was dispatched for and refuses a field it does not have.

    The live pointers are read once and published for the length of the
    derivation, so every duty kind answers from one snapshot of the directory
    and a run in flight cannot appear in one duty and be absent from another
    read in the same view.
    """
    with live_pointer_snapshot(project):
        return _obligations_view(project, session, fields=fields)


def report_unread_stopped_runs(store: Any, project: str, *, now: datetime) -> bool:
    """Publish unread stopped work after the project's ordinary duties settle.

    The station's serial duty worker owns publication, so the report reads one
    committed fleet and cannot race an ordinary refresh. Its own informational
    row never supplies a reader or a debt: only an ordinary duty, an open lead
    decision, or work already in flight carries a stopped run.
    """
    from reckon.crew import lead_decisions, promotion, station_obligations

    _record_set_aside_obligations(store, project, now=now)
    stopped_classifications = {
        "blocked",
        "blocked-upstream",
        "needs-help",
        "abandoned",
        "failed",
        "interrupted",
        "exited-unfinished",
        "unreadable",
        "cut-off",
        "ended-without-manifest",
        "launch-failed",
        "refused-at-admission",
        "unwritten",
        "stalled",
        "stopped",
    }
    fleet = store.recorded_fleet(project)
    stopped = {
        run_id
        for run_id, row in fleet.items()
        if (row.get("recovery_classification") or row.get("state"))
        in stopped_classifications
        and not promotion.discard_recorded(run_id)
    }
    kind = "stopped-runs-without-reader"
    sessions = station_obligations.live_host_sessions(project) | {
        str(row["session"])
        for row in station_obligations.follower_rows(project)
        if row.get("live") and row.get("session")
    }
    if not sessions:
        return False
    documents = {
        session: station_obligations.stored_document(store.read_obligation(session))
        for session in sessions
    }
    readers: set[str] = set()
    for document in documents.values():
        if not document or document.get("project") != project:
            continue
        for field in ("obligations", "acknowledged"):
            for item in document.get(field) or ():
                if item.get("kind") == kind:
                    continue
                readers.add(str(item.get("run_id") or ""))
                readers.update(item.get("run_ids") or ())
    if stopped - readers:
        decisions = lead_decisions.read_decisions(project)
        for bucket in ("decisions", "pending", "taken_and_reversible", "plan_block"):
            for decision in decisions[bucket]:
                readers.update(decision.get("held_runs") or ())
                readers.update(decision.get("held_requests") or ())
        pointers = [
            row
            for row in store.pointer_fields().values()
            if row.get("project") == project
        ]
        for pointer in pointers:
            run_id = str(pointer.get("run_id") or "")
            if run_id not in stopped - readers:
                continue
            if (
                recovery_classification._review_run_in_flight(
                    pointer, pointers=pointers, now_seconds=now.timestamp()
                )[0]
                or _repair_round_in_flight(
                    pointer, process_alive=recovery.local_liveness(pointer)[0]
                )
                or promotion.promotion_in_flight(run_id)
            ):
                readers.add(run_id)
    unread = sorted(stopped - readers)
    changed = False
    for session, published in documents.items():
        original = (
            published if published and published.get("project") == project else None
        )
        if original is None:
            if not unread:
                continue
            original = obligation_snapshot.document_for(
                {
                    "project": project,
                    "session": session,
                    "obligations": [],
                    "acknowledged": [],
                    "summary": {"count": 0},
                },
                computed_at=now,
                stream_offset=0,
                producer=station_obligations._station_producer(store),
                findings=[],
            )
        before = list(original.get("obligations") or ())
        items = [item for item in before if item.get("kind") != kind]
        if unread:
            previous = next((item for item in before if item.get("kind") == kind), {})
            command = f"reckon crew view live --project {shlex.quote(project)}"
            items.append(
                {
                    "kind": kind,
                    "run_id": unread[0],
                    "run_ids": unread,
                    "age_since": previous.get("age_since") or now.isoformat(),
                    "detail": f"{len(unread)} stopped runs have no live reader: {', '.join(unread)}",
                    "next_command": command,
                    "informational": True,
                    "owed": False,
                }
            )
        if items == before:
            continue
        document = {
            **original,
            "obligations": items,
            "summary": {**(original.get("summary") or {}), "count": owed_count(items)},
        }
        store.write_obligation(
            session,
            {
                "identity": station_obligations.payload_identity(document),
                "document": document,
            },
            changed_at=now,
        )
        changed = True
    return changed


def _obligations_view(
    project: str, session: str, *, fields: Iterable[str] | None = None
) -> dict[str, Any]:
    """The duties of one session, read from the view's published pointers."""
    now = _utc_now()
    resolved = flight.resolve(project)
    config = resolved.config
    grace = parse_duration(
        str((config.get("fences") or {}).get("unreconciled_run_grace") or "15m")
    )
    reviews_in_flight = _live_review_runs(project, session)
    items: list[dict[str, Any]] = []
    items.extend(
        plan_review_unanswered_items_by_session(project, now=now).get(session, [])
    )
    from reckon.crew.fleet_supervisor import fleet_test_obligations

    items.extend(fleet_test_obligations(project, session, now=now))
    from reckon.crew import decision_answers

    items.extend(decision_answers.answered_items(project, session, now=now))
    pointers = {
        str(pointer.get("run_id") or ""): pointer for pointer in _live_pointers(project)
    }
    live_pointers = list(pointers.values())
    from reckon.crew.fleet_supervisor import producer_start_failure_obligations

    items.extend(
        producer_start_failure_obligations(
            project, session, now=now, pointers=live_pointers
        )
    )
    from reckon.crew.section_obligations import merged_section_items

    items.extend(merged_section_items(project, session, live_pointers, now=now))
    # Read once for the whole view, from the ordering the admission pass admits
    # by: a queued row and a queued review duty both report their place from
    # it, so every pointer is read once and no two duties can disagree about
    # which request goes first. A project with nothing queued orders nothing.
    placements = queue_admission.queued_placements(live_pointers, now=now)
    # Read once for the whole view, for the same reason: a queued row is told
    # from a stalled one by the verdict the admission pass last recorded for it,
    # so one reading serves every row this build makes.
    verdicts = admission_verdicts()
    for pointer in live_pointers:
        if pointer.get("phase") != queue_admission.HELD_PHASE:
            continue
        if str(pointer.get("session") or "") != session:
            continue
        hold = pointer.get("queue_hold") or {}
        started = parse_utc(hold.get("started_at"))
        if started is None or (now - started).total_seconds() <= 24 * 3600:
            continue
        run_id = str(pointer.get("run_id") or "")
        items.append(
            {
                "kind": "run-held",
                "run_id": run_id,
                "node": str((pointer.get("node") or {}).get("id") or ""),
                "plan": str(
                    pointer.get("plan") or (pointer.get("node") or {}).get("plan") or ""
                ),
                "age_seconds": int((now - started).total_seconds()),
                "reason": str(hold.get("reason") or ""),
                "next_command": f"reckon crew queue release --run {run_id}",
            }
        )
    # A request waiting on a run no project holds is listed under its own kind
    # rather than as a waiting row: the admission pass records the reason on
    # the pointer, and no pass will ever clear it. The wait itself is read from
    # the pass's own obligation record, so this view cannot disagree with the
    # reading that failed to resolve it.
    for pointer in live_pointers:
        details = queue_admission.unresolvable_wait_obligations(pointer)
        if not details:
            continue
        if str(pointer.get("session") or "") != session:
            continue
        run_id = str(pointer.get("run_id") or "")
        started = parse_utc(pointer.get("waits_at") or pointer.get("created_at"))
        items.append(
            {
                "kind": WAIT_UNRESOLVABLE_DUTY_KIND,
                "run_id": run_id,
                "node": str((pointer.get("node") or {}).get("id") or ""),
                "plan": str(
                    pointer.get("plan") or (pointer.get("node") or {}).get("plan") or ""
                ),
                "age_seconds": (int((now - started).total_seconds()) if started else 0),
                "reason": details[0],
                "next_command": (
                    f"fix the wait or drop the request: no project holds the run "
                    f"this request waits on, so it can never be released while "
                    f"the ref stands (reckon crew discard --run {run_id})"
                ),
            }
        )
    # A request whose upstream nobody has taken and whose sections have not
    # landed waits for work that will not start on its own. The pass records
    # those sections on the request and the live set answers whether any has
    # been taken since, so its owner is told exactly what to queue.
    for pointer in live_pointers:
        recorded = [str(ref) for ref in pointer.get("upstream_unbuilt") or ()]
        if not recorded:
            continue
        if str(pointer.get("session") or "") != session:
            continue
        unbuilt = stranded_wait.sections_still_unbuilt(
            recorded,
            project=str(pointer.get("project") or project),
            live=live_pointers,
        )
        if not unbuilt:
            continue
        run_id = str(pointer.get("run_id") or "")
        started = parse_utc(pointer.get("waits_at") or pointer.get("created_at"))
        named = ", ".join(unbuilt)
        items.append(
            {
                "kind": WAIT_UNBUILT_DUTY_KIND,
                "run_id": run_id,
                "node": str((pointer.get("node") or {}).get("id") or ""),
                "plan": str(
                    pointer.get("plan") or (pointer.get("node") or {}).get("plan") or ""
                ),
                "sections": unbuilt,
                "age_seconds": (int((now - started).total_seconds()) if started else 0),
                "reason": f"nobody has taken {named}",
                "next_command": (
                    f"queue {named}, or drop the request "
                    f"(reckon crew discard --run {run_id})"
                ),
            }
        )
    # A request whose upstream is still open and that nobody is building waits
    # for work no one has taken. The pass records the report on the request the
    # first time it crosses the threshold, so the row exists for an owner who is
    # looking and is never re-raised by a later pass.
    for pointer in live_pointers:
        if str(pointer.get("wait_class") or "") != "idle":
            continue
        if not pointer.get("idle_reported_at"):
            continue
        if str(pointer.get("session") or "") != session:
            continue
        run_id = str(pointer.get("run_id") or "")
        started = parse_utc(pointer.get("waits_at") or pointer.get("created_at"))
        # The pass files the upstream itself when the queue read says it may be
        # queued, so a row that survives is one whose upstream cannot be queued.
        # Its answer, not the instruction to queue, is what the owner is told.
        refused = [
            row
            for row in pointer.get("upstream_unqueued") or ()
            if isinstance(row, Mapping) and str(row.get("reason") or "")
        ]
        if refused:
            detail = "; ".join(
                f"{row.get('ref') or 'the upstream'}: {row['reason']}"
                for row in refused
            )
            next_command = (
                f"the upstream cannot be queued ({detail}); settle that or drop "
                f"the request (reckon crew discard --run {run_id})"
            )
        else:
            next_command = (
                f"queue the upstream this request waits on, or drop the "
                f"request (reckon crew discard --run {run_id})"
            )
        items.append(
            {
                "kind": WAIT_IDLE_DUTY_KIND,
                "run_id": run_id,
                "node": str((pointer.get("node") or {}).get("id") or ""),
                "plan": str(
                    pointer.get("plan") or (pointer.get("node") or {}).get("plan") or ""
                ),
                "age_seconds": (int((now - started).total_seconds()) if started else 0),
                "reason": str(pointer.get("wait_detail") or ""),
                "next_command": next_command,
            }
        )
    # A wait whose probe exceeded its run bound. The gate stopped the probe and
    # recorded one duty naming the run and the vector, so the owner is told
    # which probe to repair rather than left watching a wait that cannot lift.
    from reckon.crew import recovery_wait

    stopped_probes = {
        str(duty.get("run_id") or ""): duty
        for duty in recovery_wait.wait_probe_stopped_duties()
    }
    for pointer in live_pointers:
        run_id = str(pointer.get("run_id") or "")
        duty = stopped_probes.get(run_id)
        if duty is None or str(pointer.get("session") or "") != session:
            continue
        raised = duty.get("raised_at")
        items.append(
            {
                "kind": recovery_wait.WAIT_PROBE_STOPPED_DUTY_KIND,
                "run_id": run_id,
                "node": str((pointer.get("node") or {}).get("id") or ""),
                "plan": str(
                    pointer.get("plan") or (pointer.get("node") or {}).get("plan") or ""
                ),
                "age_seconds": (
                    int(max(0.0, now.timestamp() - float(raised)))
                    if isinstance(raised, (int, float))
                    else 0
                ),
                "reason": str(duty.get("detail") or ""),
                "probe": str(duty.get("probe") or ""),
                "next_command": (
                    f"repair the probe the wait declares, or carry the wait past "
                    f"it: reckon crew resume --run {run_id} --advice '<advice>'"
                ),
            }
        )
    # A request the pass removed because an upstream could never land. The
    # departure is recorded, so the owner is told why it went rather than left
    # to notice a request that is no longer there.
    for row in recent_upstream_retirements():
        if str(row.get("session") or "") != session:
            continue
        if str(row.get("project") or project) != project:
            continue
        items.append(
            {
                "kind": UPSTREAM_RETIRED_DUTY_KIND,
                "run_id": str(row.get("run_id") or ""),
                "node": str(row.get("node") or ""),
                "plan": str(row.get("plan") or ""),
                "age_seconds": 0,
                "reason": str(row.get("reason") or ""),
                "next_command": (
                    "the request was retired because its upstream can never land; "
                    "examine the discard record if the plan is expected to change"
                ),
            }
        )
    # Requests an admission pass held because a plan unit they read carries no
    # stored review are one duty per plan, not one per request: one composed
    # review answers every one of them, so the row names how many wait and the
    # command that releases them.
    items.extend(
        plan_review_owed_items(live_pointers, session=session, project=project, now=now)
    )
    # A request the most recent admission pass found held by a finished run:
    # the holder's own session is the one that can settle it, so the duty is
    # raised there rather than left to read as an ordinary wait. A session
    # unattended past the idle bound is not coming back on its own, so the
    # waiting request's session is told as well and can settle the holder or
    # ask the lead. Every reader takes the hold from the pointer, which the
    # pass wrote, rather than re-deriving the claim.
    classified = _classified_rows(project)
    classified_by_run = {str(row.get("run_id") or ""): row for row in classified}
    # A refused request charged to a session no live process carries reaches a
    # session that can answer it, rather than staying in a view nobody reads.
    orphaned, orphan_live_sessions = orphaned_refusal_readings(
        project, classified=classified, pointers=live_pointers, now=now
    )
    items.extend(
        _orphaned_refusals_for_session(
            orphaned,
            project_live_sessions=orphan_live_sessions,
            session=session,
        )
    )
    for pointer in live_pointers:
        if str(pointer.get("phase") or "") != queue_admission.QUEUED_PHASE:
            continue
        hold = queue_admission.recorded_pass_hold(pointer)
        holder = hold.get("holder")
        if not isinstance(holder, Mapping):
            continue
        holder_run = str(holder.get("run_id") or "")
        holder_pointer = pointers.get(holder_run)
        if not holder_run or holder_pointer is None:
            continue
        holder_row = classified_by_run.get(holder_run) or {}
        status = str(holder_row.get("manifest_status") or "").strip().lower()
        if status not in TERMINAL_MANIFEST_STATUSES:
            continue
        waiting_session = str(pointer.get("session") or "")
        holder_session = str(
            holder.get("session") or holder_pointer.get("session") or ""
        )
        if session == holder_session:
            pass
        elif session == waiting_session and holder_session:
            idle = _holder_idle_seconds(
                project,
                holder_session,
                [
                    candidate
                    for candidate in live_pointers
                    if str(candidate.get("session") or "") == holder_session
                ],
                now=now,
            )
            if idle is None or idle < HOLDER_IDLE_SECONDS:
                continue
        else:
            continue
        queued_at = parse_utc(pointer.get("queued_at"))
        age = int((now - queued_at).total_seconds()) if queued_at else 0
        waiting_run = str(pointer.get("run_id") or "")
        node = pointer.get("node") or {}
        holder_phase = str(holder.get("phase") or holder_pointer.get("phase") or "")
        item: dict[str, Any] = {
            "kind": HELD_BY_FINISHED_RUN_DUTY_KIND,
            "run_id": waiting_run,
            "node": str(node.get("id") or waiting_run),
            "plan": str(pointer.get("plan") or node.get("plan") or ""),
            "age_seconds": age,
            "holder_run_id": holder_run,
            "holder_session": holder_session,
            "holder_phase": holder_phase,
            "reason": (
                f"run {holder_run!r} (session {holder_session!r}, phase "
                f"{holder_phase!r}) has ended with the manifest status {status!r} "
                f"and its claim still fences a write path this request names, so "
                "nothing will launch it until that run is settled"
            ),
            "next_command": recovery_classification._promotion_command(
                holder_run,
                holder_pointer,
                list(holder_row.get("manifest_commits") or []),
            ),
        }
        held_path = str(holder.get("path") or "")
        if held_path:
            item["held_path"] = held_path
        items.append(item)
    inherited: dict[str, Mapping[str, Any]] = {}
    for row in classified:
        reading = duty_charge_reading(row, pointers.get(str(row.get("run_id") or "")))
        owner = reading["session"]
        if reading.get("inherited"):
            inherited[str(row.get("run_id") or "")] = reading
        # A pointer with no recorded owner is counted toward every session by
        # the closure, because an absent owner cannot prove the run belongs to
        # a peer. Listing it only for an exact owner match is what let a
        # complete plan-review run holding a live pointer be counted and yet
        # appear nowhere: the count named a run the list did not. This view
        # therefore takes the closure's own rule.
        if owner is None or (owner and owner != session):
            continue
        if (
            pointers.get(str(row.get("run_id") or ""), {}).get("phase")
            == queue_admission.HELD_PHASE
        ):
            continue
        # A reviewed run whose repair round is answering a blocking finding is
        # working again at the revision it delivered, so the classifier reads it
        # as running and owes no duty. The round is named here, before any other
        # reading, so a coordinator sees the reflex's work rather than a gap.
        repair_round = _repair_round_item(
            project, row, pointers.get(str(row.get("run_id") or "")), now=now
        )
        if repair_round is not None:
            items.append(repair_round)
            continue
        classification = str(row.get("classification") or "")
        recovery_reading = str(row.get("recovery_classification") or "")
        if classification == "queued":
            # A queued request is the lane's to launch, but it is not missing:
            # for as long as its pointer exists it is listed as waiting, beside
            # its place in the queue, so a coordinator reading this view sees
            # the request it dispatched rather than an absence. The place is
            # the admission pass's own, read from the ordering that pass
            # admits by, so this view cannot disagree with the lane about
            # which request goes first. A refusal naming the session is
            # listed under its own kind instead: nothing on the lane clears
            # that one, so the session owes the fix. The one refusal that is
            # not the session's to fix is a missing plan review already being
            # composed: that request waits on the review, so it keeps the
            # waiting reading and names the run that ends it.
            items.append(
                _queued_row_item(
                    row,
                    placements=placements,
                    verdicts=verdicts,
                    pointer=pointers.get(str(row.get("run_id") or "")),
                    live_pointers=live_pointers,
                    session=session,
                    now=now,
                )
            )
            continue
        kind = ""
        if classification == PRODUCER_GONE_STATUS:
            # Nothing alive can change what the probe reports, so this wait is
            # a decision rather than a wait: the duty carries the evidence and
            # the two remedies, and holds the turn open until one is taken.
            items.append(_producer_gone_item(row, now=now))
            continue
        if classification in REVIEW_CLASSIFICATION_KINDS:
            if (
                classification == "scoring"
                and str(row.get("run_id") or "") in reviews_in_flight
                and row.get("review_run_phase") != "working"
                and not (
                    pointers.get(str(row.get("run_id") or ""))
                    and _refused_delivered_review(
                        pointers[str(row.get("run_id") or "")]
                    )
                )
            ):
                continue
            item = _review_duty_item(
                project,
                row,
                pointers.get(str(row.get("run_id") or "")),
                now=now,
                grace=grace,
                live_pointers=live_pointers,
                placements=placements,
            )
            if item is not None:
                items.append(item)
            continue
        if recovery_reading == "stopped" and str(row.get("detail") or "").startswith(
            recovery_classification.SUPERVISOR_STOP_PREFIX
        ):
            item = _live_item(row, kind="force-stopped", now=now)
            item["reason"] = str(row["detail"])
            items.append(item)
            continue
        if recovery_reading in RECOVERY_CLASSIFICATION_DUTY_KINDS:
            kind = RECOVERY_CLASSIFICATION_DUTY_KINDS[recovery_reading]
        else:
            kind = CLASSIFICATION_DUTY_KINDS.get(classification, "")
        if kind:
            items.append(_live_item(row, kind=kind, now=now))
    # A duty charged to a session other than the one it was recorded under says
    # so on its own row: the new owner needs to know both who could not act on
    # it and why it reached them, or the row reads as work they dispatched.
    for item in items:
        reading = inherited.get(str(item.get("run_id") or ""))
        if reading is None:
            continue
        item["original_owner"] = str(reading["owner"])
        reason = str(reading.get("reason") or "")
        existing = str(item.get("reason") or "")
        item["reason"] = (
            f"{existing}; {reason}" if existing and reason else (existing or reason)
        )
    # A request the admission pass parks — waiting on an upstream section, or
    # held for a lane, an allowance or a retry back-off — is counted by the
    # closure for as long as its pointer stands, because it holds a write fence
    # until it is settled. No branch above lists one, so a session told a count
    # beside a shorter list was told that something is owed and shown nothing:
    # each such request is listed here, carrying the remedy its own reader
    # composed. A request waiting on an upstream section is built through the
    # publisher's own builder, which is what keeps this list and a sweep's
    # slice of it equal for the same files; anything else parked is listed
    # under the classification its reader gave it.
    listed = {str(item.get("run_id") or "") for item in items}
    # A run the dispatcher placed on a default lane carries the marker its
    # selection recorded, so the reason it was placed there is listed beside the
    # work rather than left on a payload only a dispatch's own output shows. The
    # row is a notice: the run is working, and nothing about it is waiting.
    defaulted_routes = _route_defaulted_items(
        classified, pointers, session=session, now=now
    )
    items.extend(defaulted_routes)
    listed.update(str(item.get("run_id") or "") for item in defaulted_routes)
    for row in classified:
        run_id = str(row.get("run_id") or "")
        if not run_id or run_id in listed:
            continue
        owner = str(row.get("session") or "")
        if owner and owner != session:
            continue
        pointer = pointers.get(run_id)
        if pointer is None:
            continue
        phase = str(pointer.get("phase") or "")
        if phase not in PARKED_REQUEST_PHASES:
            continue
        recorded = pointer.get("closure_disposition")
        disposition = (
            str(recorded.get("kind") or "") if isinstance(recorded, Mapping) else ""
        )
        if recovery.closure_disposition_valid(
            disposition, str(row.get("classification") or "")
        ):
            continue
        if phase in WAITING_UPSTREAM_PHASES:
            from reckon.crew import obligation_snapshot

            items.append(
                obligation_snapshot._upstream_hold_item(
                    sys.modules[__name__],
                    row,
                    pointer=pointer,
                    now=now,
                    phase=phase,
                    verdicts=verdicts,
                )
            )
        else:
            items.append(
                _live_item(
                    row,
                    kind=str(row.get("classification") or "") or "unreconciled",
                    now=now,
                )
            )
        listed.add(run_id)

    items.extend(
        _sub_floor_items(
            project,
            session,
            review_dispositions.declared_dimension_floors(config),
            now=now,
        )
    )
    items.extend(_held_worktrees(project, session, now=now))
    from reckon.crew.promotion_requests import (
        failure_obligations,
        unpublished_obligations,
    )

    items.extend(failure_obligations(project, session, now=now))
    # A commit a reckon service made on the primary branch and could not push
    # is the project's duty rather than a run's: every session working the
    # project reads the stale branch, so each is shown the same row until a
    # pass publishes them.
    items.extend(unpublished_obligations(project, now=now))
    items.extend(session_scratch_items(project, session, now=now))
    # A main checkout's index can stage a path as deleted while HEAD and the
    # working tree both hold the file, and the next plain commit there records
    # the deletion. The condition belongs to the project rather than to a run,
    # so every session working it is shown the same notice.
    disk_notice = _node_disk_notice(project)
    if disk_notice is not None:
        items.append(disk_notice)
    index_lag = _index_lag_notice(project, now=now)
    if index_lag is not None:
        items.append(index_lag)
    items.extend(_unlanded_source_items(project))
    # A held request no actor will release is the project's duty rather than its
    # dispatcher's: the dispatcher may have ended, and any live session working
    # the project can still dispatch the work or release the request. It is
    # appended last so a run that already owns a duty keeps its own row first.
    items.extend(unreleased_hold_items(live_pointers, project=project, now=now))
    # The lander's refusal and the promotion request's failure are two readings
    # of one attempt, so the session is shown one duty for it rather than one
    # per reading; the station's own sweep failure is a different cause and
    # keeps its row.
    items = list(_one_item_per_run_and_cause(items))
    acknowledgements = _acknowledgements_in_force(project, now=now)
    items, acknowledged = _partition_acknowledged(items, acknowledgements)
    items = _without_discarded_runs(items)
    items.sort(
        key=lambda item: (
            -int(item["age_seconds"]),
            str(item["run_id"]),
            str(item["kind"]),
        )
    )
    acknowledged.sort(
        key=lambda item: (
            str(item["until"]),
            str(item["run_id"]),
            str(item["kind"]),
        )
    )
    # Counted over the same population this view derives its rows from, so the
    # summary and the rows cannot disagree about which runs are live, and the
    # directory is not listed a second time inside one view. The count reads
    # through the shared ownerless partition, so a session that owns no row of
    # its own is still counted.
    unreconciled = runs.unreconciled_for_session(
        runs.drain_unreconciled_by_session(project, pointers=live_pointers),
        session,
    )
    items = [_with_action_form(item) for item in items]
    acknowledged = [_with_action_form(item) for item in acknowledged]
    sections = run_section_index([pointers.values()])
    # The summary is the three figures the published slice composes from the
    # same rows — the count, the oldest age and the unreconciled runs — because
    # the two surfaces are compared field for field. The count is the duties a
    # session owes: a wait no action of the session shortens is listed on its
    # own line and never added to the figure a reader takes as work to do. What
    # a counted duty names travels on the row's own ``run_ids``, which both
    # surfaces project.
    summary = {
        "count": owed_count(items),
        "oldest_age_seconds": max(
            (int(item["age_seconds"]) for item in items), default=0
        ),
        "unreconciled_runs": int(unreconciled),
    }
    delivery = recovery_classification.delivery_summary(classified, session=session)
    summary.update(
        {key: value for key, value in delivery.items() if key != "remove_pointers"}
    )
    view = {
        "project": project,
        "session": session,
        "obligations": project_run_rows(
            items,
            fields=fields,
            view="obligations",
            vocabulary=DUTY_ROW_FIELDS,
            sections=sections,
        ),
        "acknowledged": project_run_rows(
            acknowledged,
            fields=fields,
            view="obligations",
            vocabulary=DUTY_ROW_FIELDS,
            sections=sections,
        ),
        "remove_pointers": delivery["remove_pointers"],
        "summary": summary,
    }
    # Carried only when the session has one. The published snapshot is sliced
    # from fleet state and compared with this view field for field, and a
    # prompt reads the reset store itself rather than the payload, so a key
    # present on one surface and absent from the other would read as a
    # divergence where there is no difference.
    resets = recent_limit_resets(session)
    if resets:
        view["limit_resets"] = resets
    return view
