# ruff: noqa: I001, UP035
from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from reckon import clones, ledger, review_tiers
from reckon._timestamps import parse_utc
from reckon.crew import lane_document as _lane_document
from reckon.crew import plan_review, runs
from reckon.crew import review as review_module
from reckon.crew import review_need
from reckon.crew.node import (
    _TERMINAL_RUN_PHASES,
    CrewError,
    WatcherRequired,
)
from reckon.crew.open_run_index import operational_read, pointers as scoped_pointers
from reckon.crew.reports import (
    ManifestParseError,
    parse_manifest,
)
from reckon.crew.runs import (
    _list_live_records,
    _mutate_pointer,
    _utc_now,
    crew_home,
    list_live,
    node_field,
    read_pointer,
)
from reckon.node_exclusive_lock import LockHeld, exclusive_lock


# ── The review reflex: a scoring run runs the command it composed ───────────
# A run that reaches scoring has already had its whole review dispatch composed
# and returned as a string, and leaving it there is what left six runs waiting
# on one workstation at one moment and nine unreconciled across a working day.
# The reflex below runs that command instead of printing it. It is deliberately
# built on the same dispatch a coordinator would type, so every admission check
# — scope, member, follower, context fit, budget — decides the automatic path
# too: an automatic dispatch that bypasses admission is worse than a manual one
# that does not, because nobody is watching it.

# The pointer field recording what the reflex did, so a sweep can tell a review
# it already launched from one it has not, and so a reader can see why a run is
# still in scoring rather than guessing.
REVIEW_DISPATCH_FIELD = "review_dispatch"
FIGURE_REVIEW_DISPATCH_FIELD = "figure_review_dispatch"

# The classifications a figure review is composed for: a delivered run waiting
# on its text review, and one whose text review is stored but whose changed
# figures have none yet.
FIGURE_REVIEW_CLASSIFICATIONS = frozenset({"scoring", "promotable"})


def figure_review_retry_owed(record: Mapping[str, Any]) -> bool:
    """Whether a figure review was attempted for this run and never launched.

    A composition held on a congested or paused lane records its status with
    no review run, and nothing attempts it again once the text review has
    moved the run past scoring. A refusal is final for its inputs and is not
    retried here; every other unlaunched attempt is.
    """
    attempt = record.get(FIGURE_REVIEW_DISPATCH_FIELD)
    if not isinstance(attempt, Mapping):
        return False
    if attempt.get("run_id"):
        return False
    return str(attempt.get("status") or "") not in {"", "refused", "dispatched"}


# The pointer field recording the revision a run's own resume left behind. A
# resume carries a stopped run forward from the head it delivered, so the review
# and the promotion that read that revision speak for work the run has moved
# past. The field carries the head the run was resumed from and the instant it
# was resumed, so a duty reading against a review of that head is withdrawn
# while the run still carries it and returns, naming the head the run delivers
# next, once the run moves past it. It is distinct from ``auto_resume``, which
# records only the sweep's own automatic lifts and whose absence says nothing
# about a resume a person typed.
RESUME_SUPERSEDED_HEAD = "resume_superseded_head"

# The margin a manifest write must clear the recorded resume instant by before
# it reads as the resumed attempt's own delivery. The instant is stored at
# whole-second resolution, so a write inside the second the resume was stamped
# in cannot be ordered against it; reading only writes clear of that whole
# second keeps a manifest the resume itself rewrote from counting as a
# delivery. A record carrying the manifest generation the resume began from
# needs no margin, because that comparison uses the write times themselves.
RESUME_DELIVERY_SECONDS = 1.0


def resume_superseded_head(record: Mapping[str, Any]) -> str:
    """The revision a resume of this run replaced, or empty.

    Emptiness means no resume has left a head behind for this run, which is the
    answer for a run nobody has resumed and for one resumed before a head could
    be read from its tree.
    """
    stamped = record.get(RESUME_SUPERSEDED_HEAD)
    if not isinstance(stamped, Mapping):
        return ""
    return str(stamped.get("head") or "")


def resume_superseded_at(record: Mapping[str, Any]) -> datetime | None:
    """The instant this run was resumed from the head it left behind, or None."""
    stamped = record.get(RESUME_SUPERSEDED_HEAD)
    if not isinstance(stamped, Mapping):
        return None
    return parse_utc(stamped.get("at"))


def _resumed_attempt_delivered(record: Mapping[str, Any]) -> bool:
    """Whether the attempt a resume started has delivered at the head it carried.

    A resume carries a stopped run forward from the revision it delivered, and
    it resets a delivered manifest's status while the new attempt runs — see
    ``resumption._reset_delivered_manifest_status``. So a manifest that reads a
    delivered status and was written by the resumed attempt is that attempt's
    own verdict: the run has finished at the revision its resume replaced, and
    that revision is settled rather than still owed.

    Whether a write belongs to the attempt is decided by
    ``runs._manifest_freshness``, the one owner of that rule, compared against
    the manifest generation the resume door recorded before it started the
    attempt. The recorded resume instant only stands in for a record carrying
    no generation, and it is stored at whole-second resolution, so a write
    inside the second the resume was stamped in cannot be ordered against it.

    Every leg fails closed toward withholding — the direction the wait exists
    for: neither a generation nor a resume stamp, no readable manifest, a status
    outside the delivered pair, or a manifest not written by this attempt all
    read as an attempt still in flight, and the head stands superseded. The comparison is against
    the manifest's own write rather than anything a worker states about
    itself, because the status word alone cannot tell a fresh delivery from the
    head-reset copy the resume itself left behind.
    """
    resumed_at = resume_superseded_at(record)
    baseline_known = record.get("manifest_baseline_mtime_ns") is not None
    if resumed_at is None and not baseline_known:
        return False
    from reckon.crew.dispatch import _WORKER_DONE_MANIFEST_STATUSES

    # The resume records the manifest generation it began from, and whether a
    # write belongs to the attempt that began there is the question
    # ``runs._manifest_freshness`` already answers for the rest of the system.
    # The recorded instant is the fallback for a record that carries no
    # baseline, and it is stored at whole-second resolution, so a write
    # anywhere inside the second the resume was stamped in cannot be told from
    # the one the resume itself rewrote: a delivery is read only once the write
    # is clear of that whole second.
    resumed_ns = (
        int((resumed_at.timestamp() + RESUME_DELIVERY_SECONDS) * 1_000_000_000)
        if resumed_at is not None
        else 0
    )

    node = record.get("node")
    candidates: list[Path] = []
    for raw in (
        record.get("manifest_path"),
        node.get("manifest_path") if isinstance(node, Mapping) and node else None,
    ):
        text = str(raw or "").strip()
        if text:
            candidates.append(Path(text).expanduser())
    run_id = str(record.get("run_id") or "")
    if run_id:
        candidates.append(runs.run_dir(run_id) / runs.DEFAULT_MANIFEST_NAME)
    for manifest in candidates:
        try:
            text = manifest.read_text(encoding="utf-8")
            written_ns = manifest.stat().st_mtime_ns
        except OSError:
            continue
        try:
            status = str(
                parse_manifest(text, path=str(manifest)).get("status") or ""
            ).strip()
        except (ManifestParseError, ValueError):
            return False
        if status.lower() not in _WORKER_DONE_MANIFEST_STATUSES:
            return False
        if baseline_known:
            # Whether a write belongs to the attempt that began at the
            # recorded generation is the question runs._manifest_freshness
            # owns for the rest of the system, so it is asked rather than
            # answered again here. The owner resolves the manifest from the
            # record, so the candidate this read resolved is handed to it.
            present, fresh = runs._manifest_freshness(
                {**record, "manifest_path": str(manifest)}
            )
            # A repair round rewrites the manifest while it runs, so its
            # delivery can fail the baseline ordering while still being the
            # attempt's own last word. The supervisor's exit record for that
            # attempt settles it, and the classifier already reads the same
            # delivery as the run's own; without this the two readers split and
            # the delivery is never reviewed.
            return present and (fresh or _attempt_ended_after(record, written_ns))
        return written_ns > resumed_ns
    return False


def supersedes_head(record: Mapping[str, Any], head: str) -> bool:
    """Whether a resume of this run has left ``head`` behind and it still stands.

    True while the run carries the revision the resume superseded, which is the
    window in which a review or a promotion of that revision is owed nothing:
    the resume replaced them with a head only the run's own resumption can
    settle. A run whose worktree has moved on has delivered the head that
    settles it, so the comparison fails and the duties for the new head stand.

    A run that finishes the resumed attempt without a new commit settles the
    head just the same. The worker may be resumed only to record an outcome at
    the revision it already carried, and a delivery at that revision is the
    run's own last word on it: reading it as still superseded leaves a finished
    run with no review and no duty — the state this predicate would otherwise
    hold open indefinitely. So the pair that decides it is the head and whether
    the resumed attempt has delivered at that head; only a run carrying the
    superseded revision with no delivery since the resume is withheld.
    """
    superseded = resume_superseded_head(record)
    if not superseded or not head:
        return False
    if not same_revision(superseded, head):
        return False
    return not _resumed_attempt_delivered(record)


def _latest_resume_at(record: Mapping[str, Any]) -> datetime | None:
    """The newest instant this run is known to have been resumed, or None.

    Two records carry one and a reader needs whichever is newest: the sweep's
    own ``auto_resume`` stamp, and the superseded head a resume of any kind
    leaves. Reading one alone would misdate a resume the other recorded.
    """
    stamps: list[datetime] = []
    automatic = record.get("auto_resume")
    if isinstance(automatic, Mapping):
        automatic_at = parse_utc(automatic.get("at"))
        if automatic_at is not None:
            stamps.append(automatic_at)
    explicit = resume_superseded_at(record)
    if explicit is not None:
        stamps.append(explicit)
    return max(stamps, default=None)


def _review_dispatch_field(rubric: str | None = None) -> str:
    """The pointer field that records one review rubric's dispatches."""
    return (
        FIGURE_REVIEW_DISPATCH_FIELD
        if rubric == review_module.FIGURE_REVIEW_RUBRIC
        else REVIEW_DISPATCH_FIELD
    )


# The pointer field recording the one repair a finding-bearing review round
# dispatched. A round is the pair a review stands for — the run it reviewed and
# the head it read — so a second sweep over the same stored record reads this
# field and dispatches nothing, while a run reviewed again at a later head
# composes a different round and is free to dispatch its own repair. Named
# beside the review field because a reader asking why a run with findings is not
# yet repaired should find the answer on the reviewed run's own pointer.
REPAIR_DISPATCH_FIELD = "repair_dispatch"

# How many times one round may be resumed before the reflex stops. A resumed
# turn that ends without answering is retried once; a round that has been
# resumed this many times without its head moving is exhausted, so the sweep
# cannot spend lane capacity on it on every cadence forever. The count is read
# from the pointer's durable repair record, not from the entry-time mapping.
REPAIR_RESUME_LIMIT = 2

# The line every composed repair advice carries, and the marker a retry reads to
# tell a refusal from a mid-work death: a manifest quoting it has read a round's
# advice. It is written by :func:`_repair_resume_advice` from this one constant,
# so the marker and the advice it recognises cannot drift apart.
REPAIR_ADVICE_SCOPE_LINE = "Write scope for this round: "

# The line every composed repair advice opens with, naming the round it belongs
# to. The scope line above is identical in every round, so the round token is the
# marker a retry reads to tell a refusal of *this* round from a manifest quoting
# an earlier round's advice.
REPAIR_ROUND_TOKEN_LINE = "Repair round: "  # noqa: S105 - a manifest line prefix, not a credential


def _repair_round_token(round_id: str) -> str:
    """The advice line naming ``round_id``, as the retry reads it back from the
    manifest."""
    return REPAIR_ROUND_TOKEN_LINE + str(round_id or "")


# The pointer field recording every repair round the reflex has *opened* for a
# run. A round opens only when a repair actually starts — a resume or a
# dispatch — so a refusal, an awaiting-lane hold, a decline-only round and an
# exhausted retry each leave it unchanged and the round in hand free to be
# attempted again. The record is run-wide and durable: a new head reviewed after
# the first repair is a second round, and a run is repaired again until its
# round budget is spent, at which point it is escalated to its coordinator.
# Held beside the
# per-round field because the two answer different questions: the dispatch field
# says what happened to the head in hand, this says whether any round ever
# opened and how far it got.
REPAIR_ROUNDS_FIELD = "repair_rounds"

# The statuses under which a repair round opens. Only these advance the opened-
# round record; every other outcome is a refusal or a hold on the round already
# in hand.
REPAIR_ROUND_OPENING_STATUSES = frozenset({"resumed", "dispatched"})

# How many automatic repair rounds one run may open before the reflex stops and
# escalates the run to its coordinator. A round is one review-and-repair turn:
# the first review's repair is round one, a later head reviewed after that
# repair is round two, and so on. A run still carrying a blocking finding after
# the third round raises one escalation and opens no further round.
AUTOMATIC_REPAIR_ROUND_LIMIT = 3

# The pointer dispatch status the reflex records once the automatic repair
# budget is spent. Its presence is what names the scale escalation as one row
# rather than one per sweep: a sweep that reads it for the same round records
# nothing further.
REPAIR_ESCALATED_STATUS = "escalated"

# The dispatch role whose findings a repair acts on, and the node-id prefix a
# composed repair carries. A review of a review, an investigate run and a test
# run each carry findings a repair is not meant to act on, and a repair of a
# repair would open a further round for every link — the guard that names them
# lives at the point of use, importing the prefix from the composer so the two
# agree on one spelling rather than restating it.
REPAIR_SOURCE_ROLE = "implement"

# The flight key naming backends a review must never be composed onto. It is a
# routing rule rather than a preference: the composed lane is a fallback list,
# so an exclusion a fallback can step over cannot be honoured.
REVIEW_EXCLUDED_BACKENDS_KEY = "review_excluded_backends"

# The declared launch kind of a backend a coordinator attaches to a task it is
# already running, rather than one reckon spawns. A composed review names a run
# nothing will start.
IN_HARNESS_LAUNCH = "in-harness"


# The head suffix the review store writes onto a head-keyed record path is
# validated with the same pattern before the write, so the reader parses by the
# grammar the writer enforces.
_REVIEW_HEAD_PATTERN = re.compile(r"[0-9A-Fa-f]{7,64}")

# The goal line a composed plan review carries, which names the rubric the
# review was asked for: ``review the <rubric> of plan <slug>``. It is the one
# field on a live pointer that tells a design review and a content review of
# the same plan apart, because both compose under the plan's node id.
_PLAN_REVIEW_GOAL_RUBRIC_RE = re.compile(r"^review the (?P<rubric>[A-Za-z]+) of plan\s")


def _review_record_subject(path: Path) -> tuple[str, str]:
    """The reviewed run and head a granted record path spells, if either.

    The store writes two spellings — ``<run>.json`` at the legacy path and
    ``<run>.at-<head>.json`` when the head it read is named — and a reviewer
    is granted the reviewed run's own paths whatever it is called, so the path
    names the run it reviews even when the reviewer's node id does not. A tail
    that is not a head falls back to the legacy reading rather than dropping
    the path: a run id is free to contain the suffix's letters.
    """
    name = path.name
    if not name.endswith(".json"):
        return "", ""
    stem = name[: -len(".json")]
    run_id, separator, head = stem.rpartition(".at-")
    if not separator or not _REVIEW_HEAD_PATTERN.fullmatch(head):
        run_id, head = stem, ""
    return run_id.removesuffix(f".{review_module.FIGURE_REVIEW_RUBRIC}"), head


class _ReviewCandidateMap:
    """Which live pointers could stand for a run, filed once per snapshot read.

    :func:`_review_in_flight` asks, for one run, which live reviewer stands for
    its head. Answering that by walking every live pointer for every run makes
    one pass over P runs cost P² candidate reads: a 60 s record of the station's
    tick on 16 November still found 26% of the main thread in this walk after
    the per-candidate answers had been indexed — 160 delivered runs, each
    sweeping 200 live pointers. The walk is inverted here instead. Every pointer
    is filed once, under each record directory its granted paths name and — for
    a reviewer — under the run its declarations name, so a run's answer is read
    from the short lists its own identity selects.

    Filings keep the pointers' order in the read, because the rule returns the
    first candidate that matches and that first match is the answer: a hand
    dispatch, a figure review and a run review of one head can all appear in
    these lists, and only the read's own order separates them.
    """

    def __init__(self) -> None:
        self.by_directory: dict[Path, list[tuple[int, Mapping[str, Any]]]] = {}
        self.by_subject: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
        self.by_unresolved: list[tuple[int, Mapping[str, Any]]] = []

    def file_directory(
        self, directory: Path, position: int, pointer: Mapping[str, Any]
    ) -> None:
        """File a pointer under one record directory it was granted."""
        self.by_directory.setdefault(directory, []).append((position, pointer))

    def file_subject(
        self, reviewed: str, position: int, pointer: Mapping[str, Any]
    ) -> None:
        """File a review pointer under the run it stands for."""
        self.by_subject.setdefault(reviewed, []).append((position, pointer))

    def file_unresolved(self, position: int, pointer: Mapping[str, Any]) -> None:
        """File a reviewer that spells no subject for every query to read."""
        self.by_unresolved.append((position, pointer))

    def matches(
        self, directory: Path, run_id: str
    ) -> list[tuple[int, Mapping[str, Any]]]:
        """The pointers that could stand for one run, in the read's order.

        Three filings feed this: the record directories a pointer declares, the
        run its declarations or node id name, and the unresolved list for a
        reviewer that spells neither. The unresolved list is examined by every
        query because only the exact subject read inside the query can say what
        such a pointer stands for, and a query that skipped an unresolved
        reviewer could miss the review it owes its answer to.
        """
        buckets = [
            bucket
            for bucket in (
                self.by_directory.get(directory, ()),
                self.by_subject.get(run_id, ()),
                self.by_unresolved,
            )
            if bucket
        ]
        if not buckets:
            return []
        if len(buckets) == 1:
            return list(buckets[0])
        merged: list[tuple[int, Mapping[str, Any]]] = sorted(
            {entry[0]: entry for bucket in buckets for entry in bucket}.values()
        )
        return merged


class _ReviewInFlightIndex:
    """What one read of the live pointers answers about the reviews in flight.

    :func:`_review_in_flight` is asked once per classified run, and every ask
    walks the live pointers for the review standing at that run's head. Three
    things a candidate contributes cost filesystem checks: the directory a
    reviewed run keeps its review records in, which decides where its review's
    record was granted to be written; the subject a review pointer stands for;
    and the head a review dispatch composed for. Taken inside the walk they
    cost a couple of checks per candidate, so a pass over P pointers made on
    the order of P² checks and never finished on a fleet a restart had left
    full of pointers — measured 16 November, when the station's first tick
    after it restarted sat in this walk and its resident memory reached 8.5 GB.
    An index is built for one snapshot read and holds each of those answers.

    It also holds the walk itself, inverted: :class:`_ReviewCandidateMap` files
    every pointer once under what it could stand for, so a run's answer is a
    lookup in the lists its own id selects rather than a sweep of the fleet.
    Both callers of the rule — the classifier's duty pass and the obligation
    sweep — reach that index, so one read of the live pointers answers every
    question asked of it.

    The index is consulted only by a caller that passes a snapshot. A reader
    holding none builds one for its own read, so nothing is shared between
    calls: outside a tick every answer is derived from the pointers that call
    held, never from an earlier reading.
    """

    def __init__(self, pointers: Sequence[Mapping[str, Any]]) -> None:
        self._pointers = tuple(pointers)
        self._lock = threading.Lock()
        self._run_directories: dict[str, Path] = {}
        self._record_directories: dict[str, Path] = {}
        self._declarations: dict[int, dict[Path, set[str]]] = {}
        self._composed: dict[tuple[str, str], dict[str | None, str]] = {}
        self._subjects: dict[tuple[int, str], tuple[str, str]] = {}
        self._candidate_maps: dict[str, _ReviewCandidateMap] = {}
        self._standing: dict[tuple[str, str, str, str], str] = {}
        self._live_ids: set[str] | None = None

    def run_directory(self, run_id: str) -> Path:
        """The directory the run keeps its own files in, read once."""
        with self._lock:
            found = self._run_directories.get(run_id)
        if found is not None:
            return found
        directory = runs.run_dir(run_id)
        with self._lock:
            return self._run_directories.setdefault(run_id, directory)

    def record_directory(self, run_id: str) -> Path:
        """The directory the reviewed run keeps its review records in.

        A run the read holds a live pointer for is read from the runs root
        without an existence check: archiving a run refuses while its pointer
        stands, so a run that is still live in this read was never moved to the
        archive and its directory is the one under the runs root. Only a run
        this read has no pointer for is resolved through :func:`runs.run_dir`,
        which asks the filesystem where an archived run went. That keeps this
        answer identical to the one the walk read, at no check for the run the
        sweep is asking about.
        """
        with self._lock:
            found = self._record_directories.get(run_id)
        if found is not None:
            return found
        if run_id in self._live_run_ids():
            directory = review_module.run_review_record_directory(
                runs.runs_dir() / run_id
            )
        else:
            directory = review_module.run_review_record_directory(
                self.run_directory(run_id)
            )
        with self._lock:
            return self._record_directories.setdefault(run_id, directory)

    def _live_run_ids(self) -> set[str]:
        """The run ids this read holds a live pointer for, read once."""
        with self._lock:
            found = self._live_ids
        if found is not None:
            return found
        live = {
            str(pointer.get("run_id") or "")
            for pointer in self._pointers
            if str(pointer.get("run_id") or "")
        }
        with self._lock:
            self._live_ids = live
            return live

    def declared_records(self, pointer: Mapping[str, Any]) -> dict[Path, set[str]]:
        """The record names a pointer declares, grouped by their directory.

        The declared paths are the record locations the composer granted, so
        grouping them by directory is what lets a reviewed run ask whether this
        pointer was told to write its record there without building the paths
        again for every run that asks.
        """
        key = id(pointer)
        with self._lock:
            found = self._declarations.get(key)
        if found is not None:
            return found
        declared: dict[Path, set[str]] = {}
        node = pointer.get("node") or {}
        for path in node.get("write_paths") or ():
            record = Path(str(path))
            if str(path).startswith("{run_directory}/"):
                record = (
                    self.run_directory(str(pointer.get("run_id") or ""))
                    / str(path)[len("{run_directory}/") :]
                )
            declared.setdefault(record.parent, set()).add(record.name)
        with self._lock:
            return self._declarations.setdefault(key, declared)

    def composed_record_names(
        self, reviewed_run_id: str, reviewed_head: str
    ) -> dict[str | None, str]:
        """The record name each rubric composes for this reviewed head.

        The last name a composition produces is the head-keyed one when a head
        resolved and the headless one when it did not, which is the name a
        review declares for the head it read.
        """
        key = (reviewed_run_id, reviewed_head)
        with self._lock:
            found = self._composed.get(key)
        if found is not None:
            return found
        directory = self.run_directory(reviewed_run_id)
        composed = {
            candidate: Path(
                review_module.run_review_record_paths(
                    directory,
                    reviewed_run_id,
                    reviewed_head_sha=reviewed_head,
                    rubric=candidate,
                )[-1]
            ).name
            for candidate in (review_module.FIGURE_REVIEW_RUBRIC, None)
        }
        with self._lock:
            return self._composed.setdefault(key, composed)

    def subject(self, pointer: Mapping[str, Any], project: Any) -> tuple[str, str]:
        """The run and head the review pointer stands for, read once.

        :func:`_review_subject` reads the reviewed run's directory for every
        review a run's walk passes, so a snapshot answers it once per pointer
        instead of once per classified run.
        """
        key = (id(pointer), str(project))
        with self._lock:
            found = self._subjects.get(key)
        if found is not None:
            return found
        subject = _review_subject(pointer, str(project), pointers=self._pointers)
        with self._lock:
            return self._subjects.setdefault(key, subject)

    def candidate_map(self, project: Any) -> _ReviewCandidateMap:
        """The read's pointers filed by record directory and by reviewed run.

        Every pointer is filed once per project: its granted record directories
        as spelled, and the run its declarations or node id name as a review's
        subject. Both readings are string reading alone, because an index is
        otherwise priced at a directory read per reviewer — :func:`_review_subject`
        answers the subject exactly and pays a reviewed run's ``run_dir`` to do
        it, which is what made each new index cost filesystem checks even after
        the walk itself was inverted.

        A filing this cannot read is not dropped: a reviewer whose declarations
        and node id spell no run lands in the unresolved list every query also
        examines, and a query reads its exact subject before matching it, so the
        answer is :func:`_review_subject`'s whether or not this filed it.
        """
        key = str(project)
        with self._lock:
            found = self._candidate_maps.get(key)
        if found is not None:
            return found
        candidates = _ReviewCandidateMap()
        for position, pointer in enumerate(self._pointers):
            for directory in self.declared_records(pointer):
                candidates.file_directory(directory, position, pointer)
            reviewed = self.declared_reviewed_runs(pointer)
            if reviewed:
                for run_id in reviewed:
                    candidates.file_subject(run_id, position, pointer)
            else:
                candidates.file_unresolved(position, pointer)
        with self._lock:
            return self._candidate_maps.setdefault(key, candidates)

    def declared_reviewed_runs(self, pointer: Mapping[str, Any]) -> set[str]:
        """The runs a review pointer could stand for, read from what it spells.

        The dispatch grants a reviewer the record paths of the run it reviews,
        so those paths spell the subject; a reviewer dispatched under a node id
        minted from its subject spells it there instead. Both are read here, and
        the node-id spelling is matched against the read's own pointers when it
        names a node rather than a run, which is the one resolution this can do
        without the store.
        """
        spelled = {
            run_id
            for path in (pointer.get("node") or {}).get("write_paths") or ()
            if (run_id := _review_record_subject(Path(str(path)))[0])
        }
        node = pointer.get("node") or {}
        from reckon.crew.repair import round_node_source

        source = round_node_source(str(node.get("id") or ""), REVIEW_NODE_PREFIX)
        if not source:
            return spelled
        if source.startswith("r-"):
            spelled.add(source)
            return spelled
        for candidate in self._pointers:
            other = candidate.get("node") or {}
            if str(other.get("id") or "") == source:
                spelled.add(str(candidate.get("run_id") or ""))
        spelled.discard("")
        return spelled

    def standing_review(
        self, run_id: str, head: str, rubric: str | None, project: Any
    ) -> str:
        """The review run standing for this run at this head, or empty.

        The answer is the one :func:`_review_in_flight`'s walk returns, read
        from the pointers that could possibly return it rather than from all of
        them, and held for the rest of the read: one obligation sweep asks this
        of every live pointer, and a run's standing review does not change
        between two questions about the same head.
        """
        key = (run_id, head, str(rubric or ""), str(project))
        with self._lock:
            found = self._standing.get(key)
        if found is not None:
            return found
        answer = ""
        if run_id:
            directory = self.record_directory(run_id)
            for _position, pointer in self.candidate_map(project).matches(
                directory, run_id
            ):
                pointer_rubric = _review_pointer_rubric(
                    pointer, run_id, head, index=self
                )
                if pointer_rubric is not None:
                    if pointer_rubric != (rubric or ""):
                        continue
                    answer = str(pointer.get("run_id") or "")
                    break
                if not _is_review_run(pointer):
                    continue
                if rubric == review_module.FIGURE_REVIEW_RUBRIC:
                    continue
                reviewed, reviewed_head = self.subject(pointer, project)
                if (
                    reviewed
                    and reviewed == run_id
                    and _review_head_covers(reviewed_head, head)
                ):
                    answer = str(pointer.get("run_id") or "")
                    break
        with self._lock:
            return self._standing.setdefault(key, answer)


#: How many live-pointer reads keep their answers at once. A tick holds one
#: snapshot and a second reader its own; the bound keeps a long-lived process
#: from holding every read it has classified under a key its list no longer
#: occupies.
_REVIEW_INDEX_LIMIT = 4
_REVIEW_INDEX_CACHE: dict[int, tuple[Any, _ReviewInFlightIndex]] = {}
_REVIEW_INDEX_LOCK = threading.Lock()


def _review_index(
    pointers: Sequence[Mapping[str, Any]] | None,
) -> _ReviewInFlightIndex:
    """The index for one live-pointer read, shared by the runs it classifies.

    Keyed on the identity of the sequence a caller hands over, and holding that
    sequence so a later read's list, which may reuse the address, cannot answer
    from this one. A caller holding no snapshot — every reader outside a tick —
    passes its own list and is handed an index for it, so no answer is carried
    into another read.

    The sequence is the read's identity in the other direction too: a caller
    that mutates a pointer it has already asked about and asks again with the
    same list is served the answer it was given, so a caller changing what its
    list holds hands a new one, as a reader that re-read the pointer files
    between two asks does.
    """
    if pointers is None:
        return _ReviewInFlightIndex(())
    key = id(pointers)
    with _REVIEW_INDEX_LOCK:
        found = _REVIEW_INDEX_CACHE.get(key)
        if found is not None and found[0] is pointers:
            return found[1]
        index = _ReviewInFlightIndex(pointers)
        _REVIEW_INDEX_CACHE[key] = (pointers, index)
        while len(_REVIEW_INDEX_CACHE) > _REVIEW_INDEX_LIMIT:
            del _REVIEW_INDEX_CACHE[next(iter(_REVIEW_INDEX_CACHE))]
        return index


def _review_subject(
    pointer: Mapping[str, Any],
    project: str,
    *,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[str, str]:
    """The reviewed run and head a live review pointer stands for.

    Read from the record paths the reviewer was told to write, which the
    dispatch composes from the reviewed run: a review hand-launched under a
    coordinator's own node id still names the run it is scoring there, and a
    path that names a head is preferred over the legacy spelling because the
    head is the revision the review is evidence about. A reviewer granted none
    of the store's paths falls back to the run its node id spells, which is the
    reviewed run when a coordinator dispatched the review by hand; an id that
    resolves to nothing is left unresolved rather than guessed.
    """
    named_run = ""
    named_head = ""
    legacy_run = ""
    for path in _review_store_record_paths(pointer, project, pointers=pointers):
        run_id, head = _review_record_subject(path)
        if not run_id:
            continue
        if head and not named_run:
            named_run, named_head = run_id, head
        if not legacy_run:
            legacy_run = run_id
    if named_run:
        return named_run, named_head
    if legacy_run:
        return legacy_run, ""
    return _resolved_reviewed_run_id(pointer, project, pointers=pointers), ""


def _review_head_covers(reviewed_head: str, head: str) -> bool:
    """Whether a review that read ``reviewed_head`` stands for the head ``head``.

    A review whose dispatch composed no head — or a run whose own head could
    not be resolved — cannot be told apart from one standing at any revision,
    and reading the unnamed side as covering keeps every case the pair cannot
    discriminate exactly where a single-key recogniser left it. With both heads
    named, the review covers only the revision it read, compared with prefix
    tolerance so a short spelling still matches the full one it abbreviates.
    """
    reviewed = str(reviewed_head or "").strip()
    current = str(head or "").strip()
    if not reviewed or not current:
        return True
    return same_revision(reviewed, current)


def _recorded_review_is_live(recorded: Any) -> bool:
    """Whether a recorded dispatch still names a readable live review pointer.

    The reflex's dispatch record is read by two callers that must agree: the
    reflex consults it before composing another review, and the obligations
    reader consults it to decide whether the run still owes one. A pointer path
    that exists but cannot be read — truncated, not JSON, not an object, or
    unreadable by permission — names no run anybody can observe, so the review
    is not in flight and the run is free to be dispatched again. Failing the
    read closed is what keeps the two callers from splitting on exactly the case
    neither can resolve.
    """
    if not isinstance(recorded, Mapping):
        return False
    standing = str(recorded.get("run_id") or "")
    if not standing:
        return False
    try:
        read_pointer(standing)
    except (CrewError, OSError):
        return False
    return True


def _review_pointer_rubric(
    pointer: Mapping[str, Any],
    reviewed_run_id: str,
    reviewed_head: str,
    *,
    index: _ReviewInFlightIndex,
) -> str | None:
    """The rubric encoded by the review record paths on a live pointer.

    The composed review fields select the record paths, including the rubric
    suffix and reviewed head. Reading those declared paths identifies the
    rubric a live review will write without treating its node id as a type tag.

    The record names encode the reviewed run, head and rubric. Declarations
    under the reviewing run's directory carry the same identity as records
    filed under the reviewed run's directory, so either location can identify
    a standing review without granting access to the reviewed run.

    A review of a run whose head resolves must declare the head-keyed path the
    composer grants for that head, because that is where the dispatch it was
    launched with sends its record: a declaration naming an earlier revision is
    not this run's review at the head it carries now, and the legacy headless
    spelling does not stand for it either. Only when the run's head cannot be
    resolved does the headless declaration carry the match, because then there
    is no head to name and no declaration to tell apart from one at any
    revision.

    The head-keyed requirement is also what separates a review from a run that
    merely claims part of the record scope. A coordinator delegates a write
    claim over a run's review record to another run to force a refusal, and
    that pointer declares the headless path alone: no dispatch of this run
    composed it, so it must not answer as the review and silence the dispatch
    whose refusal is the point.

    ``index`` is the snapshot's own reading of the pointers and of the reviewed
    run's directory, so both are asked once for the snapshot rather than once
    per run that walks the pointers. That is what keeps a pass over P pointers
    from costing a directory read per candidate.
    """
    declared = index.declared_records(pointer)
    if not reviewed_run_id or not declared:
        return None
    inside = set(declared.get(index.record_directory(reviewed_run_id), ()))
    reviewer_id = str(pointer.get("run_id") or "")
    if reviewer_id:
        inside.update(declared.get(index.record_directory(reviewer_id), ()))
    if not inside:
        return None
    composed = index.composed_record_names(reviewed_run_id, reviewed_head)
    for candidate in (review_module.FIGURE_REVIEW_RUBRIC, None):
        if composed[candidate] in inside:
            return candidate or ""
    return None


def _readable_standing_review(review_run_id: str) -> Mapping[str, Any] | None:
    """The standing review's pointer, or None when nothing readable is there."""
    if not review_run_id:
        return None
    try:
        return read_pointer(review_run_id)
    except (CrewError, OSError):
        return None


def _discard_stranded_review(
    review_run_id: str,
    *,
    reason: str,
    fields: Mapping[str, Any] | None = None,
) -> str:
    """Discard a review pointer whose launch never spawned a worker.

    Returns a sentence recording what happened, for the reviewed run's own
    dispatch record. The discard leaves its departure marker in the review's
    run directory when the run has one, and in the shared discards spool when it
    does not — a review whose launch never spawned a worker has no run directory
    to hold it. The reason is written onto whichever marker was written, because
    the marker is the durable place a later reader asks why the pointer went.
    ``fields`` adds a caller's own facts to that same marker, so a retirement
    whose departure needs more than a sentence writes them here rather than
    reading the marker back and rewriting it. A
    discard that refuses or fails is reported rather than raised: the reflex is
    a sweep that must reach the rest of the fleet, and a pointer already gone
    is a release as much as one removed.
    """
    promotion_module = importlib.import_module("reckon.crew.promotion")
    try:
        promotion_module.discard(review_run_id)
    except (CrewError, OSError) as exc:
        return f"its discard was refused: {exc}"
    except Exception as exc:  # noqa: BLE001 - a release must not stop the sweep
        return f"its discard failed: {exc}"
    try:
        marker = next(
            path
            for path in (
                promotion_module.discard_record_path(review_run_id),
                promotion_module.discard_spool_path(review_run_id),
            )
            if path.is_file()
        )
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (StopIteration, OSError, ValueError):
        return "its pointer was discarded; no marker was readable to hold the reason"
    if isinstance(data, Mapping):
        data = dict(data)
        data["reason"] = reason
        if fields:
            data.update(fields)
        try:
            runs._write_json(marker, data)
        except OSError:
            return "its pointer was discarded; the reason could not be written"
    return "its pointer was discarded with the reason recorded"


def retire_withheld_reviews(
    project: str,
    *,
    now_seconds: float | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Retire review pointers whose launch spawned no worker, naming why.

    A review launch cut off between publishing its pointer and spawning a
    worker leaves a pointer holding a pre-spawn phase with no pid, no worker
    record, no stream and no launch log. Nothing is coming to finish it and
    nothing ends it, so it stands over the head it claimed until a coordinator
    discards it by hand. This sweep is the actor that ends it: once the
    stranded-launch bound has passed on the pointer's own clock, the pointer is
    discarded with a reason naming the phase it held and the bound it passed, so
    the head is free to be reviewed again and a reader finds why it went.

    A launch that is merely young is in flight, not stranded, so the bound is
    read from the pointer's own launch clock and a pointer that has not passed
    it is left alone. ``pointers`` lets a caller that has already read the live
    pointers pass its own read rather than have this walk them again.
    """
    moment = time.time() if now_seconds is None else now_seconds
    if pointers is None:
        pointers = _list_live_records(project=project)
    retired: list[dict[str, Any]] = []
    for pointer in pointers:
        if str(pointer.get("project") or "") not in ("", project):
            continue
        if not _is_review_run(pointer):
            continue
        if not _stranded_launch(pointer, now_seconds=moment):
            continue
        run_id = str(pointer.get("run_id") or "")
        if not run_id:
            continue
        age = _stranded_launch_age_seconds(pointer, now_seconds=moment)
        span = f"{age:.0f}s" if age is not None else "an unrecorded span"
        reason = (
            f"the review run {run_id!r} never spawned a worker: its pointer held "
            f"the pre-spawn phase {str(pointer.get('phase') or '')!r} for {span}, "
            f"past the {STRANDED_LAUNCH_BOUND_SECONDS}s bound, with no pid, worker "
            "record, stream or launch log in its run directory, so its launch was "
            "cut off before it started and the head it claimed is free to be "
            "reviewed again"
        )
        note = _discard_stranded_review(
            run_id, reason=reason, fields={"review_run_id": run_id}
        )
        retired.append(
            {
                "run_id": run_id,
                "reviewed_run_id": str(pointer.get("reviewed_run_id") or ""),
                "reason": reason,
                "discard": note,
            }
        )
    return retired


def _review_query_fields(record: Mapping[str, Any]) -> tuple[str, str]:
    """The head and project the in-flight rule keys on, read without composing.

    The rule asks two things of a run: the head a review of it would be about,
    and the project whose fleet answers. It used to read them out of the run's
    composed dispatch, which builds the reviewer's record paths, brief path,
    node id and budget first — filesystem checks and a head read paid for the
    whole command to return two values. The composed command is what a dispatch
    launches with, never what this rule keys on, so the two values are read
    here directly and the composition is left to the caller that launches.

    A plan review carries no head of its own: the composed dispatch for a plan
    names no ``head`` at all, and the rule keys on the empty head it read there,
    so a plan record answers the empty head here too rather than reading the
    plan document to compose a command nothing else in this rule uses.
    """
    if record.get("subject") == "plan":
        return "", str(record.get("project") or "")
    return _run_head_for_review(record), str(record.get("project") or "")


def _review_in_flight(
    record: Mapping[str, Any],
    *,
    rubric: str | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """The review run already standing for this run at this head, or empty.

    Recognition keys on the pair a review stands for — the run it reviews and
    the head it read — never on the reviewer's node id, which a hand dispatch
    chooses freely: a review hand-dispatched under a coordinator's own id is as
    much this run's standing review as one the reflex launched, and a review
    that read an earlier revision no longer stands for a run resumed past it.
    The dispatch record the reflex wrote is read first, because it is the
    precise answer and it carries the head the attempt composed for; a review
    launched by a coordinator by hand carries no record, so the live pointers
    are swept for one whose granted record paths name the same pair — and that
    sweep is not narrowed to runs that look like reviewers by their role or
    minted id, because a hand dispatch chooses both freely. The granted path is
    what the composer wrote for this run, so it names this run's review
    whatever the pointer calls itself. A recorded
    run whose pointer is gone is not in flight — the review died — and the
    reflex is free to dispatch again rather than wait on a run that no longer
    exists: a promoted or abandoned review leaves no live pointer, and a sweep
    that reads the missing one as a pointer to inspect raises out of the reflex
    rather than recomposing, failing on exactly the case it was written to
    route.

    ``pointers`` lets a caller that has already read the live pointers — a view
    deriving several duties from one snapshot — pass its own read rather than
    have this sweep read the directory again per run. Every reader that passes
    none reads the live pointers itself, so the answer is the same either way.

    The answer is kept per head in the index of that read, so the sweep that
    asks this of every live pointer, and the classifier that asks it of every
    pointer's own row, pay one read of the pointers between them rather than a
    walk each.
    """
    head, project = _review_query_fields(record)
    dispatch_field = _review_dispatch_field(rubric)
    recorded = record.get(dispatch_field)
    if isinstance(recorded, Mapping) and str(recorded.get("status") or "") == (
        "withdrawn"
    ):
        # A withdrawn attempt stands for nothing: the run's own resume moved the
        # head past it, so it is neither in flight nor a covering claim.
        recorded = None
    if isinstance(recorded, Mapping):
        standing = str(recorded.get("run_id") or "")
        if (
            standing
            and _review_head_covers(str(recorded.get("head") or ""), head)
            and _recorded_review_is_live(recorded)
        ):
            return standing
    if not project:
        return ""
    run_id = str(record.get("run_id") or "")
    if pointers is None:
        pointers = scoped_pointers(project=project)
    candidates = list_live(project=project) if pointers is None else pointers
    return _review_index(candidates).standing_review(run_id, head, rubric, project)


def _record_review_dispatch(
    run_id: str | Mapping[str, Any],
    *,
    status: str,
    reason: str,
    review_run_id: str = "",
    backend: str = "",
    reviewed_head: str = "",
    findings: Sequence[int] | None = None,
    asks: Sequence[Mapping[str, Any]] | None = None,
    claim: Mapping[str, Any] | None = None,
    rubric: str | None = None,
) -> None:
    """Write the reflex's outcome onto the run it acted for.

    A skip is recorded as loudly as a dispatch: a review which ran and wrote
    nothing is indistinguishable from one that was never dispatched, and a
    reflex that fires into that ambiguity re-fires against the same run forever.

    The backend the attempt targeted is recorded beside its outcome, because it
    is the only durable fact that lets the next attempt know which lane already
    dropped this run. A recorded run_id does not carry that: once the review
    dies its pointer is gone, and the run goes back to looking unattempted.

    The head the attempt composed for is recorded with the outcome, because an
    attempt about one revision must not read as covering a run that has since
    moved past it: the next sweep compares the recorded pair and sees that the
    standing review no longer speaks for the run's current head.
    """
    if not run_id:
        return
    dispatch_field = _review_dispatch_field(rubric)

    def record(pointer: dict[str, Any]) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "status": status,
            "reason": reason,
            "run_id": review_run_id or None,
            "backend": backend or None,
            "head": reviewed_head or None,
            "at": _utc_now(),
            "attempt": int((pointer.get(dispatch_field) or {}).get("attempt") or 0) + 1,
        }
        if asks:
            # A retry that re-asked the route question records both asks, so a
            # reader sees the lane that refused the review and the lane the
            # second answer named rather than only the outcome it produced.
            entry["asks"] = [dict(ask) for ask in asks]
        if claim:
            # A refusal on a claim names the run that holds it, so a later
            # sweep can tell a refusal whose cause still stands from one the
            # release has already lifted: the holder's own pointer answers.
            entry["claim"] = dict(claim)
        if findings is not None:
            # A refusal that names the findings it was raised on lets a reader
            # compose the command that lifts it without the stored review: the
            # record the findings came from can be delivered away while the
            # refusal still speaks, and a duty that named no command there
            # would promise a dispatch the refusal's own reason says will not
            # start.
            entry["findings"] = [int(index) for index in findings]
        pointer[dispatch_field] = entry
        return pointer

    if isinstance(run_id, Mapping):
        from reckon._store import write_json_atomically

        directory = plan_review.review_report_directory(
            run_id["project"], run_id["plan_slug"], run_id["run_id"]
        )
        write_json_atomically(
            directory / "dispatch.json",
            record({})[dispatch_field],
            indent=2,
            sort_keys=True,
            mode=None,
        )
    else:
        _mutate_pointer(run_id, record)


def _queue_router_held_review(
    record: Mapping[str, Any],
    *,
    node: Any,
    fields: Mapping[str, Any],
    config: Mapping[str, Any],
    backend: str,
    gate: Mapping[str, Any],
    allow_unreconciled_runs: bool,
) -> dict[str, Any] | None:
    """Store the review as a queued request when the dispatch left none behind.

    The dispatch queues a local router hold itself and the pointer rides the
    exception. A hold that reached this reflex without that pointer is the same
    hold and gets the same outcome here, written by the dispatch's own record
    builder and the queue's own writer so the admission pass launches it exactly
    as it launches one the dispatch stored.
    """
    from reckon.crew import runs as _runs

    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    launch_kind = str(
        ((config.get("backends") or {}).get(backend) or {}).get("launch") or "cli"
    )
    queued_record = dispatch_module._queued_request_record(
        run_id=str(fields.get("receipt_run_id") or _runs.new_run_id(node.id)),
        project=str(fields["project"]),
        node=node,
        repo_root=Path(str(record.get("repo") or "")),
        session=str(fields.get("session") or ""),
        backend_name=backend,
        launch_kind=launch_kind,
        lane_allowance=dict(gate),
        dispatch_options=_composed_review_options(
            record,
            allow_unreconciled_runs=allow_unreconciled_runs,
            reviewed_head=str(fields.get("head") or ""),
        ),
        queued_at=_utc_now(),
    )
    queued, position = _runs.queue_dispatch(queued_record)
    return {
        "run_id": str(queued.get("run_id") or ""),
        "position": position,
        "phase": str(queued.get("phase") or "queued"),
        "waits": [],
        "reason": gate.get("reason"),
    }


def _queue_review_without_producer(
    record: Mapping[str, Any],
    *,
    node: Any,
    fields: Mapping[str, Any],
    config: Mapping[str, Any],
    allow_unreconciled_runs: bool,
    remedy: str = "",
) -> dict[str, Any]:
    """Store a composed run review as a queued request when nothing will sweep.

    A review's reflex runs inside the producer's sweep, so a review composed
    while no producer stands is a brief on disk and no pointer for any reader:
    nothing in this process will launch it. Storing it as the queue's own
    request puts it where the admission pass launches it once a producer is
    back, and where the reviewed run's obligation row reads it as queued in the
    meantime. The queue's writer and the dispatch's own request builder are
    used, so a launch from it is the launch the composed dispatch would make.
    """
    from reckon.crew import runs as _runs

    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    project = str(fields["project"])
    backend = str(config.get("local_backend") or config.get("default_backend") or "")
    launch_kind = str(
        ((config.get("backends") or {}).get(backend) or {}).get("launch") or "cli"
    )
    hold = {
        "state": "producer-gone",
        "reason": (
            f"no producer is live for project {project!r}, so nothing would "
            "sweep this review; it is queued until a producer launches it"
            + (
                f" (arm one with `{remedy}`, which is safe against a producer "
                "that is already up)"
                if remedy
                else ""
            )
        ),
    }
    queued_record = dispatch_module._queued_request_record(
        run_id=str(fields.get("receipt_run_id") or _runs.new_run_id(node.id)),
        project=project,
        node=node,
        repo_root=Path(str(record.get("repo") or "")),
        session=str(fields.get("session") or ""),
        backend_name=backend,
        launch_kind=launch_kind,
        lane_allowance=hold,
        dispatch_options=_composed_review_options(
            record,
            allow_unreconciled_runs=allow_unreconciled_runs,
            reviewed_head=str(fields.get("head") or ""),
        ),
        queued_at=_utc_now(),
    )
    queued, position = _runs.queue_dispatch(queued_record)
    return {
        "run_id": str(queued.get("run_id") or ""),
        "position": position,
        "phase": str(queued.get("phase") or "queued"),
        "waits": [],
        "reason": hold["reason"],
    }


def _composed_review_directory(
    project: str, plan_slug: str, node: Mapping[str, Any]
) -> Path | None:
    """The composed report directory a plan review's write paths name.

    The composer grants the review the directory it writes its brief, snapshot,
    sidecar and report into, and that directory sits directly under the plan's
    report root. A pointer whose paths name no such directory yields ``None``
    rather than a guessed path.
    """
    root = plan_review._plan_review_report_root(project, plan_slug)
    for candidate in node.get("write_paths") or ():
        directory = Path(str(candidate))
        if directory.parent == root and directory.name:
            return directory
    return None


def _composed_review_run_id(
    project: str, plan_slug: str, node: Mapping[str, Any]
) -> str:
    """The review run id a queued pointer's write paths name, or ``""``.

    The composed report directory's name is the review run id the delivered
    record and its store are keyed by. A pointer whose paths name no such
    directory yields no id rather than a guessed one.
    """
    directory = _composed_review_directory(project, plan_slug, node)
    return "" if directory is None else directory.name


def join_admitted_plan_review(pointer: Mapping[str, Any], launched_run_id: str) -> str:
    """Join a queued plan review's composed directory to the run that launched it.

    A plan review composed while the lane held records its ``dispatch.json``
    with the request unlaunched — ``status: lane-paused`` and ``run_id: null`` —
    and the admission pass later launches it under a new run id. Nothing in that
    launch writes the id back, so promotion's join finds no run and the delivered
    report is never stored. Writing the launched id into the composed directory's
    sidecar is what makes the join resolve, and this runs on the one path every
    launch of a queued request passes, whichever pass or dispatch chose it.

    Returns the composed review run id it joined, or ``""`` when the pointer
    names no plan review or names no composed directory to join.
    """
    node = dict(pointer.get("node") or {})
    node_id = str(node.get("id") or "")
    prefix = PLAN_REVIEW_NODE_PREFIX
    if not node_id.startswith(prefix):
        return ""
    # A design review's id carries its rubric after the slug, so the slug comes
    # from the reader that owns that grammar rather than from a prefix strip.
    from reckon.crew.repair import round_node_source

    slug = round_node_source(node_id, prefix)
    project = str(pointer.get("project") or "")
    if not (slug and project and launched_run_id):
        return ""
    composed_run_id = _composed_review_run_id(project, slug, node)
    if not composed_run_id:
        return ""
    _record_review_dispatch(
        {"project": project, "plan_slug": slug, "run_id": composed_run_id},
        status="dispatched",
        reason=f"the queued review launched as run {launched_run_id}",
        review_run_id=launched_run_id,
    )
    return composed_run_id


def _object_id(text: str) -> str:
    """``text`` when it already names a git object id, otherwise empty."""
    return text if re.fullmatch(r"[0-9A-Fa-f]{40,64}", text) else ""


def _resolve_abbreviated_commit(repository: Path | None, text: str) -> str:
    """``text`` resolved to its full commit id through ``repository``, or empty.

    A manifest's commit entry is usually abbreviated, and the run's repository
    shares the object store its worktree wrote into, so the abbreviation still
    names the revision the run reached. An ambiguous or unknown abbreviation is
    left unresolved rather than guessed.
    """
    if repository is None or not text:
        return ""
    return _resolve_commit(repository, text)


def _newest_cited_revision(tree: Path | None, revisions: Sequence[str]) -> str:
    """The newest of ``revisions`` by ancestry in ``tree``, or empty.

    A manifest's ``commits:`` field is a citation list, not an ordered history,
    so its entries are compared by ancestry rather than read in the order they
    were written. One citation needs no query. A tree that cannot answer leaves
    the caller its other readers rather than guessing, and the query is bounded
    so a repository on a stalled filesystem cannot hold a caller open.
    """
    if not revisions:
        return ""
    if len(revisions) == 1:
        return revisions[0]
    if tree is None:
        return ""
    try:
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(tree),
                "rev-list",
                "--topo-order",
                "--max-count=1",
                *revisions,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = completed.stdout.split()
    if completed.returncode != 0 or not lines:
        return ""
    return lines[0]


def _record_carried_head(record: Mapping[str, Any]) -> str:
    """The head a run's own record names, for a worktree that has been reclaimed.

    A manifest's ``commits:`` field is a run's last word on the revisions it
    landed, but it is a citation list and not an ordered history: a worker may
    write it newest-first, oldest-first or in the order the work landed. The
    entries are therefore compared by ancestry and the newest is the head the
    run reached. Reading position instead picks the oldest commit of a
    newest-first list, which is the defect this reader and the promotion's
    head resolver exist to avoid — promotion reads its head through this same
    function, so a review and a promotion of one run cannot name different
    heads.

    An entry that is already an object id stands as itself where no tree can
    answer; otherwise it is resolved through the run's tree, whose object store
    the worktree wrote into before it was reclaimed, because workers cite
    abbreviated ids. An entry git cannot resolve unambiguously is skipped
    rather than guessed, and the pointer's own recorded head is read after the
    manifest, because a run that has not yet written one still names the
    revision it was dispatched against.
    """
    manifest = Path(str(record.get("manifest_path") or ""))
    try:
        data = parse_manifest(manifest.read_text())
    except (OSError, ManifestParseError):
        data = {}
    entries = data.get("commits") or []
    if isinstance(entries, str):
        entries = [entries]
    tree = _review_tree(record)
    revisions: list[str] = []
    for entry in entries:
        text = str(entry).strip()
        resolved = (
            _resolve_commit(tree, text, cached=True) if tree else _object_id(text)
        )
        if resolved and resolved not in revisions:
            revisions.append(resolved)
    newest = _newest_cited_revision(tree, revisions)
    if newest:
        return newest
    if revisions:
        return revisions[-1]
    return _object_id(str(record.get("head") or "").strip())


def _worktree_reclaimed(record: Mapping[str, Any]) -> bool:
    """Whether the run named a worktree that is no longer on disk."""
    worktree_raw = str(record.get("worktree") or "").strip()
    return bool(worktree_raw) and not Path(worktree_raw).is_dir()


# One sweep asks each live run for its reviewed head and tree from several
# readers — the classifier's in-flight check, the derivation and every session's
# slice — and every one of them asks the same question of the same run. The
# first reader in a region resolves it and the rest are answered from the
# result, so a sweep reads each run's tree once rather than once per reader.
# Outside a region each call resolves on its own, as it always has.
_REVIEW_HEAD_REGION: ContextVar[dict[str, tuple[str, Path | None]] | None] = ContextVar(
    "review_head_region", default=None
)


@contextmanager
def review_heads_resolve_once() -> Iterator[dict[str, tuple[str, Path | None]]]:
    """Share one resolution of each run's reviewed head and tree for a region.

    A nested region joins the cache already open rather than starting a fresh
    one, so a session's slice built inside a derivation reads the heads the
    derivation resolved and the whole sweep pays one resolution per live run.
    """
    active = _REVIEW_HEAD_REGION.get()
    if active is not None:
        yield active
        return
    cache: dict[str, tuple[str, Path | None]] = {}
    token = _REVIEW_HEAD_REGION.set(cache)
    try:
        yield cache
    finally:
        _REVIEW_HEAD_REGION.reset(token)


def _review_head_and_tree(
    record: Mapping[str, Any],
) -> tuple[str, Path | None]:
    """The head a review of this run is about, and the tree that sourced it.

    The head and the tree have to come from one source: a legacy review record
    naming no revision has the revision it read reconstructed from the tree's
    history, so a tree that did not supply the head would reconstruct against a
    history the head does not belong to and the two sources could disagree.
    While the worktree is readable it supplies both. Once it has been reclaimed
    the run's own record supplies the head, and there is no tree left to
    reconstruct against — ``None`` is returned rather than the shared checkout,
    whose HEAD is not this run's head. A reclaimed worktree whose record names
    no resolvable head therefore reads as no head at all: falling through to
    the repository would key the review on the checkout's HEAD, which is
    exactly the revision this run's review is not about. A record naming no
    worktree at all still resolves through its repository, the only reading
    left for it.

    Inside a :func:`review_heads_resolve_once` region the answer for a run is
    resolved once and the later readers of that same run are served it, so a
    sweep pays one resolution per live run rather than one per reader.
    """
    cache = _REVIEW_HEAD_REGION.get()
    run_id = str(record.get("run_id") or "")
    if cache is not None and run_id and run_id in cache:
        return cache[run_id]
    resolved = _resolve_review_head_and_tree(record)
    if cache is not None and run_id:
        cache[run_id] = resolved
    return resolved


def _resolve_review_head_and_tree(
    record: Mapping[str, Any],
) -> tuple[str, Path | None]:
    """Resolve one run's reviewed head and tree, reading its worktree."""
    if _worktree_reclaimed(record):
        return _record_carried_head(record), None
    return _reviewed_run_head(record), _review_tree(record)


def _run_head_for_review(record: Mapping[str, Any]) -> str:
    """The revision a review of this run is about: worktree head, or record head.

    The run's worktree is the authority while it is readable. Once that worktree
    has been reclaimed, ``_review_tree`` would fall back to the run's repository
    — the shared main checkout — whose HEAD is whatever that repository carries
    now rather than the revision this run reached, so a composed dispatch and a
    dropped-lane comparison would both key on the wrong commit. The run's own
    record then supplies the head instead, and a reclaimed record that names no
    resolvable head of its own reads as empty rather than borrowing the
    checkout's HEAD. A record that names no worktree at all still resolves
    through its repository, which for such a record is the only tree left to
    read.
    """
    return _review_head_and_tree(record)[0]


# A review is sized to the risk of a head move, not to the run it examines a
# second time. When a reviewed run gains commits, the stored review stands while
# those commits change no runtime source, and only a runtime-source commit earns
# a re-review — a light one scoped to that commit alone rather than a second
# full read of the whole run. The carry-forward is written to the run's own
# record so it satisfies the review requirement visibly, never as a silent
# absence that a reader would have to reconstruct.
CARRY_FORWARD_FIELD = "review_carry_forward"

# The window a resumed run is left to settle before the reflex dispatches a
# review of it. A review launched against a head a resume is about to move
# reads a revision the run no longer carries, so the reflex waits out the
# window before composing; a review already running when a resume lands
# finishes, and the head-move rule below decides what it means.
REVIEW_SETTLE_SECONDS = 300


def delivered_under_blocked_reading(row: Mapping[str, Any]) -> bool:
    """Whether a run stopped on its own blocker after committing work.

    A worker that writes a ``blocked`` manifest has finished delivering the
    commits it names: the manifest carries the head and the blocker, and the
    review of that work is owed exactly as a completed run's is. The
    classification reads such a run ``blocked`` rather than ``scoring``, so a
    review gate that admits only ``scoring`` never composes one, and the
    delivery is left unreviewed however long it waits.

    The blocking manifest is what tells this apart from the other readings that
    classify as blocked: a lane refusal, a killed retry and a run waiting on
    background work write no blocking manifest and name no commits of their
    own, so nothing is delivered for a review to read. A run with no commit in
    its manifest or past its base has delivered no head, and is left out too.

    A recorded delivery is required as well, because a manifest that stops on
    help after committing part of its work reads the same way. A run whose
    turn ended at a delivered state left the delivery receipt the census and
    the pane already key on, and a run that stopped mid-work to ask a question
    left none: that run is waiting on its coordinator's answer, and a review
    composed over it would read a head the resume is about to move.
    """
    if str(row.get("classification") or "") != "blocked":
        return False
    if str(row.get("manifest_status") or "") != "blocked":
        return False
    if not (
        row.get("manifest_commits") or int(row.get("commits_beyond_base") or 0) > 0
    ):
        return False
    run_id = str(row.get("run_id") or "")
    return bool(run_id) and bool(review_stage_instants(run_id).get("delivered_at"))


# The remote a clone records the integration branch under, and the branch names
# a remote uses for its primary line when its own ``HEAD`` is not set.
INTEGRATION_REMOTE = "origin"
INTEGRATION_BRANCHES = ("main", "master")


def _integration_ref(tree: Path | None) -> str:
    """The remote-tracking ref of the project's primary branch, or empty.

    Only a remote-tracking ref names what the integration branch holds. A local
    branch can sit behind it, so a range taken against the local branch lets the
    commits the integration branch already carries back into a run's own delta —
    which is the whole defect this ref exists to avoid. The remote's ``HEAD`` is
    its own name for its primary branch; when a clone carries none, the
    conventional branch names are tried. A repository with no such ref — no
    remote at all, most often — answers empty, and a caller reads the history as
    uncomparable rather than as an empty delta.
    """
    if tree is None:
        return ""
    try:
        head = subprocess.run(
            [
                "git",
                "symbolic-ref",
                "--quiet",
                f"refs/remotes/{INTEGRATION_REMOTE}/HEAD",
            ],
            cwd=tree,
            capture_output=True,
            text=True,
            check=False,
        )
        if not head.returncode:
            ref = head.stdout.strip()
            prefix = "refs/remotes/"
            if ref.startswith(prefix):
                return ref[len(prefix) :]
        for branch in INTEGRATION_BRANCHES:
            candidate = f"{INTEGRATION_REMOTE}/{branch}"
            probe = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", candidate],
                cwd=tree,
                capture_output=True,
                text=True,
                check=False,
            )
            if not probe.returncode:
                return candidate
    except OSError:
        return ""
    return ""


def _changed_paths_between(
    tree: Path | None, older: str, newer: str
) -> list[str] | None:
    """The paths that changed between two revisions, or None if git cannot say.

    None is the fail-safe: a history git cannot compare cannot be shown to
    change no runtime source, so the caller must read it as a runtime-source
    move and re-review rather than carry the stored review over an unread diff.
    """
    if tree is None or not older or not newer:
        return None
    try:
        completed = subprocess.run(
            ["git", "diff", "--name-only", f"{older}..{newer}"],
            cwd=tree,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode:
        return None
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


_FIGURE_IMAGE_SUFFIXES = frozenset({".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp"})


def _changed_figure_paths(record: Mapping[str, Any]) -> list[str]:
    """Images below a figures directory that this run added or changed.

    An uncomparable own-commit range is not an empty one. The own-commit reader
    answers ``None`` when there is no remote-tracking ref to exclude — a
    repository with no remote at all — and reading that as an empty delta
    reports no figure path for a run that changed one, so a lander owing a
    figure review lands on evidence nobody read. The base-to-head pair is the
    only comparison left then, so it is read instead. It can name a figure the
    integration branch brought in as the run's own, which asks for a review of
    a figure the run did not draw — the safe direction for a guard. The
    reverse, no figure review owed for a changed figure, is a fail-open.
    """
    tree = _review_tree(record)
    if tree is None:
        return []
    base = str(record.get("base_sha") or record.get("base") or "").strip()
    head = _reviewed_run_head(record)
    changed = clones.own_changed_paths(
        tree, base, head, integration_ref=_integration_ref(tree)
    )
    if changed is None:
        changed = _changed_paths_between(tree, base, head)
    if changed is None:
        return []
    images: list[str] = []
    for raw_path in changed:
        path = Path(raw_path)
        if (
            "figures" not in path.parts
            or path.suffix.lower() not in _FIGURE_IMAGE_SUFFIXES
            or not (tree / path).is_file()
        ):
            continue
        images.append(str(tree / path))
    return images


def _repo_relative_cited_path(value: str, roots: Sequence[Path | None]) -> str:
    """A finding's cited file as a repository-relative path, or empty.

    A reviewer may cite a path relative to the repository or absolute under the
    tree it read, and the two spellings name one file. Both are reduced to the
    repository-relative form the changed-path lists carry, so a cited path can
    be compared against a moved path without comparing two encodings of the
    same location. An absolute path under none of the known roots names no file
    in this repository and is dropped rather than compared against.
    """
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return ""
    candidate = Path(text)
    if candidate.is_absolute():
        for root in roots:
            if root is None:
                continue
            try:
                return str(candidate.relative_to(root)).replace("\\", "/")
            except ValueError:
                continue
        return ""
    while text.startswith("./"):
        text = text[2:]
    return text


def _review_delivered_paths(tree: Path, review: Mapping[str, Any]) -> list[str] | None:
    """The repo-relative paths the reviewed run delivered or a finding cites.

    The delivered diff is the pair the stored record itself carries, so it names
    the work that review is about, not whichever revision the run has since
    reached. Its findings cite the files the review found things in. ``None``
    means the delivered diff could not be read: the caller must treat the move
    as touching the run's own work rather than prove safety from the half it
    holds, because a history git cannot compare cannot be shown to leave the
    delivered work alone. A stored record that names no base is in that same
    case: without a base the delivered paths are unknown rather than empty, so
    an empty reading would carry a review nothing shows to be safe.
    """
    delivered: list[str] = []
    _, base, _, head = review_module.carried_revision_pair(review)
    base_sha = str(base or "").strip()
    head_sha = str(head or "").strip()
    if not base_sha:
        # No base means no pair to diff, so the delivered paths are unknown
        # rather than empty. Reading the absence as an empty diff would let a
        # move over the run's own deliverable carry a review nothing shows to
        # be safe, so it is read as unprovable, exactly as an uncomparable
        # pair is.
        return None
    changed = _changed_paths_between(tree, base_sha, head_sha)
    if changed is None:
        return None
    delivered.extend(changed)
    roots: list[Path | None] = [tree]
    reviewed_worktree = str(review.get("reviewed_worktree") or "").strip()
    if reviewed_worktree:
        roots.append(Path(reviewed_worktree))
    findings = review.get("findings")
    if isinstance(findings, Sequence) and not isinstance(findings, (str, bytes)):
        for finding in findings:
            if not isinstance(finding, Mapping):
                continue
            cited = _repo_relative_cited_path(str(finding.get("file") or ""), roots)
            if cited:
                delivered.append(cited)
    unique: list[str] = []
    for path in delivered:
        if path not in unique:
            unique.append(path)
    return unique


def review_head_move(record: Mapping[str, Any]) -> dict[str, Any]:
    """How a run's head moved past the head its stored review read.

    Empty when there is nothing to decide: no readable tree, no complete stored
    review, a review that already describes the run's current head, or a move
    between revisions git cannot compare. The changed paths are classified once,
    through :func:`reckon.review_tiers.changes_runtime_source`, so the reflex
    and the promotion gate cannot split on whether a moved commit is runtime
    source — a second classifier here is exactly the drift this shares instead.

    The head is the run's own — its worktree's while that is readable, its
    record's once the worktree has been reclaimed. A reclaimed record that
    names no resolvable head moves nowhere: reading the shared checkout's HEAD
    in its place would carry a review to a revision the run never reached.
    """
    tree = _review_tree(record)
    if tree is None:
        return {}
    head = _run_head_for_review(record)
    if not head:
        return {}
    project = str(record.get("project") or "")
    run_id = str(record.get("run_id") or "")
    stored = review_module.read_review(project, run_id)
    if stored is None or not _review_is_complete(stored):
        return {}
    reviewed_head = review_described_head(stored, tree=tree)
    if not reviewed_head or same_revision(reviewed_head, head):
        return {}
    paths = clones.own_changed_paths(
        tree, reviewed_head, head, integration_ref=_integration_ref(tree)
    )
    if paths is None:
        return {}
    delivered = _review_delivered_paths(tree, stored)
    if delivered is None:
        touches_delivered_work = True
        touched: list[str] = []
    else:
        delivered_set = set(delivered)
        touched = [path for path in paths if path in delivered_set]
        touches_delivered_work = bool(touched)
    return {
        "reviewed_head": reviewed_head,
        "head": head,
        "paths": paths,
        "changes_runtime_source": review_tiers.changes_runtime_source(paths),
        "touches_delivered_work": touches_delivered_work,
        "deliverable_paths": touched,
    }


def _diff_between(tree: Path | None, older: str, newer: str) -> str | None:
    """The text diff between two revisions, or None if git cannot give one."""
    if tree is None or not older or not newer:
        return None
    try:
        completed = subprocess.run(
            ["git", "diff", f"{older}..{newer}"],
            cwd=tree,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode:
        return None
    return completed.stdout


def _judge_head_move(
    record: Mapping[str, Any],
    move: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None,
) -> review_need.Verdict | None:
    """Whether a move the review rule would send back still needs a reviewer.

    Asked only when the stored review is clean — complete, at or above the
    floor and raising no finding. A review that raised findings is answered by
    the move, as a repair is, so the move is read whatever its size. The judge
    reads the move's diff against the run's goal and done-when; None means it
    was not asked, and the caller's rule stands.
    """
    from reckon import flight

    project = str(record.get("project") or "")
    run_id = str(record.get("run_id") or "")
    if not _review_accepts_promotion(review_module.read_review(project, run_id)):
        return None
    diff = _diff_between(_review_tree(record), move["reviewed_head"], move["head"])
    if not diff:
        return None
    node = record.get("node") or {}
    goal = str(node.get("goal") or "")
    done_when = str(runs.node_field(record, "done_when") or "")
    verdicts = review_need.judge(
        [
            review_need.Change(
                identity=run_id, reviewed="", present="", goal=done_when, diff=diff
            )
        ],
        subject=review_need.RUN_SUBJECT,
        goals={"goal": goal, "done_when": done_when},
        threshold=flight.review_need_threshold(config),
    )
    return verdicts.get(run_id)


def _blocking_findings(review: Mapping[str, Any]) -> int:
    """How many findings a stored review declared as blocking its landing."""
    return sum(
        1
        for finding in review_module.normalised_findings(review)
        if review_module.declared_severity(finding)
        == review_module.BLOCKING_FINDING_SEVERITY
    )


def _record_shadow_outcome(
    record: Mapping[str, Any], review: Mapping[str, Any]
) -> None:
    """Record what a judged review found, beside the judgement it was given.

    The judgement was written before the review was dispatched and the store
    keeps it; this is the half that makes the row a measurement rather than a
    guess. It is written when the review is read back, which is the first moment
    the reflex can see the outcome, and a review the shadow never judged writes
    nothing — a first review's outcome has no prediction to sit beside.
    """
    project = str(record.get("project") or "")
    dispatched = record.get(_review_dispatch_field()) or {}
    review_run_id = str(dispatched.get("run_id") or "") or str(
        review.get("review_run_id") or ""
    )
    if not project or not review_run_id:
        return
    findings = review_module.normalised_findings(review)
    blocking = _blocking_findings(review)
    review_need.record_outcome(
        project=project,
        review_run_id=review_run_id,
        outcome="blocking" if blocking else "clean",
        findings={"blocking": blocking, "findings": len(findings)},
    )


def _prior_review(project: str, run_id: str) -> dict[str, Any] | None:
    """The review a run already holds, or None when it holds none.

    A stored review is what makes the review now being dispatched a further
    review rather than a first one, so this read is the shadow's ordinal and not
    a second reading of the store for its own sake.
    """
    try:
        review = review_module.read_review(project, run_id)
    except (OSError, ValueError):
        return None
    return review if isinstance(review, Mapping) else None


def re_review_prediction(
    record: Mapping[str, Any], fields: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The judgement a further code review is dispatched on, and its inputs.

    None is returned for a first review, for a plan review and for a review of a
    review: the shadow measures re-reviews, and a row for a first review would
    corrupt the population the view counts. An unanswerable judge is *not* None
    — it is a prediction recorded as unavailable, so a service that is down is
    visible in the tally rather than quietly missing from it.
    """
    if record.get("subject") == "plan" or _is_review_node(record):
        return None
    project = str(fields.get("project") or "")
    run_id = str(record.get("run_id") or "")
    head = str(fields.get("head") or "")
    if not project or not run_id or not head:
        return None
    prior = _prior_review(project, run_id)
    if prior is None:
        return None
    tree = _review_tree(record)
    prior_head = review_described_head(prior, tree=tree)
    # A re-review that cannot be read is recorded as unmeasured, never as a low
    # probability: an empty diff here would reach the judge as "unchanged" and
    # come back as a confident zero, which is the one value the tally must not
    # invent. The reason travels with the row so the tally can say why.
    unmeasured = ""
    paths: list[str] | None = None
    diff = ""
    if not prior_head:
        unmeasured = "the earlier review names no resolvable revision"
    elif tree is None:
        unmeasured = "the run's tree is not readable"
    else:
        measured = _diff_between(tree, prior_head, head)
        if measured is None:
            unmeasured = "git cannot diff the earlier review's revision from this head"
        else:
            diff = measured
            paths = _changed_paths_between(tree, prior_head, head)
    node = record.get("node") or {}
    goal = str(node.get("goal") or "")
    done_when = str(runs.node_field(record, "done_when") or "")
    findings = review_module.normalised_findings(prior)
    prior_summary = {
        "review_run_id": str(prior.get("review_run_id") or ""),
        "reviewed_head_sha": prior_head,
        "status": str(prior.get("status") or ""),
        "total": prior.get("total"),
        "findings": findings,
        "blocking_findings": _blocking_findings(prior),
    }
    verdict = (
        review_need.Verdict(None, None, "unjudged", unmeasured)
        if unmeasured
        else review_need.predict_blocking(
            goal=goal,
            done_when=done_when,
            diff=diff,
            prior=prior_summary,
        )
    )
    return {
        "verdict": verdict,
        "inputs": {
            "goal": goal,
            "done_when": done_when,
            "reviewed_run_id": run_id,
            "head": head,
            "previous_reviewed_head": prior_summary["reviewed_head_sha"],
            "paths": list(paths or ()),
            "diff_chars": len(diff),
            "prior_review": prior_summary,
        },
    }


def record_re_review_prediction(
    record: Mapping[str, Any],
    fields: Mapping[str, Any],
    review_run_id: str,
) -> Path | None:
    """Judge a further review of this run and record the judgement on its row.

    The row is keyed by the review run, so the judgement is taken once that run
    exists to be judged: a review the lane held was not dispatched, and a row
    for it would put a guess in the tally with no review to answer it. Nothing
    here decides anything — the review has already been dispatched — so an
    unanswerable judge costs the row its probability and nothing else.
    """
    if not review_run_id:
        return None
    shadow = re_review_prediction(record, fields)
    if shadow is None:
        return None
    return review_need.record_prediction(
        project=str(fields.get("project") or ""),
        review_run_id=review_run_id,
        reviewed_run_id=str(record.get("run_id") or ""),
        verdict=shadow["verdict"],
        inputs=shadow["inputs"],
    )


def carry_review_forward(
    record: Mapping[str, Any], *, config: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """Carry a stored review forward over a data-only move, else light re-review.

    Returns None when the head did not move. This is the reflex's decision for a
    reviewed run that gained commits, and it is expressed through the same
    record selection every reader shares, so the classifier, the promotion gate
    and the obligation producer cannot disagree about which review a run owes.

    A move over paths that change neither runtime source nor any path the run
    delivered is carried: the stored record is re-stored at the run's new head,
    marked with the revision it came from and the paths the move touched, so a
    review exists at the head the run now carries and the run raises no review
    requirement.

    A move is not carried when it touches runtime source, or when it touches a
    path the reviewed diff changed or a stored finding cites. Runtime source
    earns a light re-review scoped to the new commit alone, as before. A move
    over the run's own deliverable or a finding's file is new work a reviewer
    must read: the review is not re-stamped onto a head no reviewer read, and
    the refusal is written to the run's record so a reader sees the head was
    left unreviewed on purpose.

    Either kind of move is carried after all when the stored review is clean
    and the review-need judge, reading the move's diff against the run's goal
    and done-when, answers that it needs no new review. The judgement is kept
    on the carried record. A judge that cannot answer leaves the rule above.

    A review bound to its reviewer's brief cannot be re-filed at another head.
    Such a move composes a light review of the delta instead, preserving the
    brief's revision constraint and the earlier record.
    """
    move = review_head_move(record)
    if not move:
        return None
    run_id = str(record.get("run_id") or "")
    project = str(record.get("project") or "")
    judged = (
        _judge_head_move(record, move, config=config)
        if move["changes_runtime_source"] or move["touches_delivered_work"]
        else None
    )
    carried_by_judgement = judged is not None and judged.required is False
    if move["changes_runtime_source"] and not carried_by_judgement:
        return {
            "run_id": run_id,
            "carried": False,
            "review_tier": review_tiers.LIGHT,
            "scope": list(move["paths"]),
            "paths": list(move["paths"]),
            "reviewed_head": move["reviewed_head"],
            "head": move["head"],
        }
    if move["touches_delivered_work"] and not carried_by_judgement:
        touched = list(move["deliverable_paths"])
        if touched:
            detail = "touches the delivered work: " + ", ".join(touched)
        else:
            detail = (
                "cannot be shown to leave the delivered work alone, because the "
                "reviewed diff could not be read"
            )
        declined = (
            f"the move {detail}; the stored review does not carry to the new head"
        )
        _mutate_pointer(
            run_id,
            lambda pointer: {
                **pointer,
                CARRY_FORWARD_FIELD: {
                    "carried": False,
                    "from": move["reviewed_head"],
                    "to": move["head"],
                    "paths": list(move["paths"]),
                    "deliverable_paths": touched,
                    "reason": declined,
                    "at": _utc_now(),
                },
            },
        )
        return {
            "run_id": run_id,
            "carried": False,
            "review_tier": review_tiers.LIGHT,
            "scope": list(move["paths"]),
            "paths": list(move["paths"]),
            "deliverable_paths": touched,
            "reason": declined,
            "reviewed_head": move["reviewed_head"],
            "head": move["head"],
        }
    raw = review_module.stored_record(
        project, run_id, reviewed_head_sha=move["reviewed_head"]
    )[1]
    if raw is None:
        return None
    carried = dict(raw)
    carried["reviewed_base_sha"] = move["reviewed_head"]
    carried["reviewed_head_sha"] = move["head"]
    carried["timestamp"] = _utc_now()
    carried["carried_forward"] = {
        "from": move["reviewed_head"],
        "to": move["head"],
        "paths": list(move["paths"]),
        "at": carried["timestamp"],
    }
    if carried_by_judgement:
        # The move changed what the rule alone would send back to a reviewer;
        # the judgement that let the review carry is kept beside it.
        carried["carried_forward"]["judged"] = {
            "probability": judged.probability,
            "source": judged.source,
        }
    brief_refusal = review_module.review_brief_head_refusal(carried)
    if brief_refusal:
        return {
            "run_id": run_id,
            "carried": False,
            "review_tier": review_tiers.LIGHT,
            "scope": list(move["paths"]),
            "paths": list(move["paths"]),
            "reviewed_head": move["reviewed_head"],
            "head": move["head"],
            "reason": brief_refusal,
        }
    review_module.store_review(carried)
    _mutate_pointer(
        run_id,
        lambda pointer: {
            **pointer,
            CARRY_FORWARD_FIELD: dict(carried["carried_forward"]),
        },
    )
    return {
        "run_id": run_id,
        "carried": True,
        "review_tier": review_tiers.NONE,
        "scope": list(move["paths"]),
        "reviewed_head": move["reviewed_head"],
        "head": move["head"],
        **(
            {"judged": dict(carried["carried_forward"]["judged"])}
            if carried_by_judgement
            else {}
        ),
    }


def review_settle_seconds_remaining(record: Mapping[str, Any]) -> float:
    """Seconds left before a resumed run is settled enough to review, or zero.

    A review dispatched against a head a resume is about to move reads a
    revision the run no longer carries, so the reflex waits the settle window
    out from the run's own resume stamp before composing. A run with no resume
    stamp is settled already.

    The stamp read is the newest resume of either kind, because a resume a
    coordinator drove with advice moves the head exactly as an automatic one
    does and records its own instant: reading the sweep's stamp alone would
    date such a run from whatever automatic resume it last had, and compose a
    review of the head the advice door was called to move past.
    """
    resumed_at = _latest_resume_at(record)
    if resumed_at is None:
        return 0.0
    elapsed = (datetime.now(tz=UTC) - resumed_at).total_seconds()
    return max(0.0, REVIEW_SETTLE_SECONDS - elapsed)


def withdraw_superseded_review(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """Withdraw a queued review the run's own resume has moved past.

    A review dispatch is queued against the head it composed for. Once the run
    is resumed, that head is the revision the resume replaced: the run continues
    from it toward a head only its own resumption settles, so the queued review
    speaks for a revision the run has finished with. The reflex records the
    attempt withdrawn rather than letting it stand, so the superseded attempt is
    visible and the run is free to be re-reviewed — or carried — at its new
    head. The attempt is ordered by the head it composed for, never by the
    instant its dispatch record was written: that record is written after the
    launch, so a review composed before a resume but recorded after it would
    otherwise read as newer than the resume and be kept. A dispatch that speaks
    for the head the run now carries, and one no resume has superseded, is left
    standing.

    Only an attempt that never started is withdrawn. A review whose worker has
    launched is running, and a running review finishes: its verdict reaches the
    run's new head through the carry-forward rule rather than being discarded
    here, so the review run's own launch record decides and the age of the
    dispatch record does not. A queued attempt that never started is withdrawn
    where it stands as well as recorded: its own pointer is discarded, carrying
    the reason, so the lane has nothing left to launch for a head the run has
    moved past — a withdrawal only recorded on the reviewed run would still be
    launched by the first admission pass to reach it.
    """
    run_id = str(record.get("run_id") or "")
    recorded = record.get(REVIEW_DISPATCH_FIELD)
    if not run_id or not isinstance(recorded, Mapping):
        return None
    if str(recorded.get("status") or "") == "withdrawn":
        return None
    if _latest_resume_at(record) is None:
        return None
    review_run_id = str(recorded.get("run_id") or "")
    if _review_worker_launched(review_run_id):
        # The review's own worker already launched, so the review is running:
        # it finishes and its verdict reaches the run's new head through the
        # carry-forward rule rather than being withdrawn here.
        return None
    head = _run_head_for_review(record)
    if _review_head_covers(
        str(recorded.get("head") or ""), head
    ) and not supersedes_head(record, head):
        # The attempt still speaks for the head the run carries, and no resume
        # has replaced that head, so it stands. A resume does replace it: the
        # head it leaves behind is one the run's own continuation settles, so a
        # review composed for it before the resume is withdrawn even while the
        # tree still shows that revision.
        return None
    reason = (
        "the run was resumed after this review was queued, so the review "
        "speaks for a head the run no longer carries; it is superseded by "
        "that resume"
    )
    discarded = ""
    if _recorded_review_is_live(recorded):
        discarded = _discard_stranded_review(review_run_id, reason=reason)
    _record_review_dispatch(run_id, status="withdrawn", reason=reason)
    return {
        "run_id": run_id,
        "withdrawn": True,
        "review_run_id": review_run_id,
        "head": head,
        "discarded": discarded,
    }


def _review_worker_launched(review_run_id: str) -> bool:
    """Whether the recorded review run ever spawned a worker to read the head.

    A review whose worker already launched is running and finishes; only an
    attempt that never started may be withdrawn when a resume moves the head
    past it. The review run's own worker record is the fact that decides it —
    the supervisor writes it at spawn, and it outlives the worker — so its
    presence says a review started and its absence (a queued attempt, or one
    refused before any worker existed) leaves the attempt open to withdrawal.
    """
    if not review_run_id:
        return False
    return _worker_record({"run_id": review_run_id}) is not None


def _review_attempt_withdrawn_before_launch(run_id: str) -> bool:
    """Whether a recorded review run never spawned a worker to read the head.

    An attempt whose run was withdrawn during setup — a claim, node name or
    worktree clash the supervisor refused before any worker existed — leaves an
    exit record saying the attempt ended during launch with no stream byte read.
    No review ever ran, so the lane is free to carry the next sweep's
    composition rather than being withheld as one that dropped the head.

    The worker record the supervisor writes at spawn decides that, not the exit
    record alone. A spawned worker killed before it wrote a single stream byte
    also leaves an exit record saying the launch ended with no stream record
    read, so classifying on that record alone frees the lane that did drop the
    head and recomposes onto it — the refusal loop this rule exists to bound.
    The presence of the worker record is positive evidence a worker launched,
    whatever the stream count, and withholds the lane.

    Only that positive evidence frees the lane. A run naming no id, or one whose
    records are gone, is left standing as an attempt that stood: recomposing
    onto a lane that did drop this exact head costs at most one refused
    dispatch, whereas wrongly withholding a lane leaves a run with no review at
    all.
    """
    if not run_id:
        return False
    if _worker_record({"run_id": run_id}) is not None:
        return False
    exit_record = _run_exit_record({"run_id": run_id})
    return exit_record is not None and _exit_record_is_launch_failure(exit_record)


def _failed_review_backend(
    record: Mapping[str, Any], *, rubric: str | None = None
) -> str:
    """The lane the run's most recent recorded attempt used for its current head.

    A recorded attempt that produced neither a stored nor an in-flight review
    has failed, and the caller reaches selection only when neither exists — so a
    backend the record names *for this head* is one the run has already been
    dropped by, and recomposing onto it repeats the attempt rather than
    advancing it.

    The attempt's status gates that reading: only a ``dispatched`` attempt ever
    reached a lane. A dispatch refused at admission, or one recorded as
    awaiting-lane, started nothing, so its named lane neither dropped the run
    nor is barred from the next sweep.

    The head the attempt composed for gates it too. A run that has since moved
    past the recorded revision is owed a different review, so the lane that
    dropped the earlier attempt is free to carry the new one: counting it as
    dropped would refuse the re-review on the very lane that carried the run.
    An attempt naming no head cannot be tied to the current head and is not
    counted either — the conservative direction, because recomposing onto a lane
    that did drop this exact head costs one refused dispatch, whereas wrongly
    withholding a lane leaves a run with no review at all.

    Finally an attempt withdrawn before a worker launched is not a drop the lane
    earned, as :func:`_review_attempt_withdrawn_before_launch` reads from the
    review run's own exit record; the caller has already established that no
    review stands for the head.
    """
    recorded = record.get(_review_dispatch_field(rubric))
    if not isinstance(recorded, Mapping):
        return ""
    if str(recorded.get("status") or "").strip() != "dispatched":
        return ""
    backend = str(recorded.get("backend") or "").strip()
    if not backend:
        return ""
    recorded_head = str(recorded.get("head") or "").strip()
    if not recorded_head:
        return ""
    current_head = _run_head_for_review(record)
    if not current_head or not same_revision(recorded_head, current_head):
        return ""
    if _review_attempt_withdrawn_before_launch(
        str(recorded.get("run_id") or "").strip()
    ):
        return ""
    return backend


def _review_backend_excluded(name: str, config: Mapping[str, Any]) -> bool:
    """Compare an exclusion's pair, or every model when it names a lane."""
    raw = {str(item).strip() for item in config.get(REVIEW_EXCLUDED_BACKENDS_KEY) or ()}
    if name in raw:
        return True
    if not raw:
        return False
    settings = (config.get("backends") or {}).get(name) or {}
    identity = ledger.normalize_identity({**settings, "backend": name})
    for excluded in raw:
        lane, key = ledger.resolve_name(excluded)
        if (
            lane
            and identity.get("lane") == lane
            and (excluded == lane or identity.get("model_key") == key)
        ):
            return True
    return False


def _lifted_backends(
    config: Mapping[str, Any], *, session: str | None = None
) -> set[str]:
    """Backends whose declared budget group is under a lift in force now.

    A lift is granted to spend a window faster than its configured pace, so a
    lane under one is a lane the fleet means to use: an exclusion written to
    keep a review off a lane it has been refused for is not meant to withhold
    the very lane the operator has opened, so the exclusion is read against the
    lifted set rather than the configured one.

    The lift is resolved through the one resolver the pace path reads, handed
    the group's freshest published reading and the asking session — the two
    arguments every other caller of that resolver passes. Resolving with no
    readings keeps a reset-anchored lift standing past the reset that ended it,
    because the observation that would show the rollover is the one withheld;
    and resolving with no session refuses every lift scoped to a session, so
    the session that granted one never reaches this reflex. Either way the
    reflex and the picker would read the same lane differently, which is the
    disagreement both are resolved through one rule to prevent. The reading is
    the one a grant itself projects from, so a lift is judged against the same
    figure it was opened on.
    """
    from reckon.crew import budget_group, budget_lift

    moment = datetime.now(UTC)
    groups = budget_group.declared_groups(config)
    lifted: set[str] = set()
    for group, members in groups.items():
        block = budget_lift.effective_budget(
            config,
            group=str(group),
            readings=budget_lift.published_readings(
                config, group=str(group), now=moment
            ),
            now=moment,
            session=session,
        )
        if block.get("lift_id"):
            lifted.update(str(member) for member in members)
    return lifted


def _review_excluded_backends(
    config: Mapping[str, Any], *, session: str | None = None
) -> set[str]:
    """Backends the flight configuration removes from review routing.

    Read as a rule about which lanes may carry a review rather than a
    preference: it is consulted before any ordering, so a fallback cannot walk
    around it. A lane under a lift in force is not excluded: a lifted lane is
    one the fleet means to spend, and its options are offered to a review with
    the guidance to prefer the lane's cheaper models. ``session`` is the
    coordinator session composing the review, threaded to the lift resolver so
    a lift scoped to that session is read as in force here exactly as it is in
    the picker's state.
    """
    raw = config.get(REVIEW_EXCLUDED_BACKENDS_KEY)
    names = {str(name).strip() for name in raw or () if str(name).strip()}
    excluded = names | {
        str(name)
        for name in config.get("backends") or {}
        if _review_backend_excluded(str(name), config)
    }
    return excluded - _lifted_backends(config, session=session)


def _review_in_harness_backends(config: Mapping[str, Any]) -> set[str]:
    """Configured backends whose declared launch is the calling harness itself.

    An in-harness backend is started by a coordinator attaching it to a task it
    already runs, so a review composed onto one is recorded, holds the review's
    write-path claim and never executes. Read from the backend declaration
    rather than from a name list, because a list is maintained by hand in every
    project layer and a layer that omits the name gets the unlaunchable review
    back.
    """
    backends = config.get("backends") or {}
    return {
        str(name)
        for name, settings in backends.items()
        if isinstance(settings, Mapping) and settings.get("launch") == IN_HARNESS_LAUNCH
    }


# How old a lane's own published reading may be before a review compose stops
# trusting it. The lane publishes its occupancy on its own clock and states the
# shelf life it suggests for the figure; this bound is the shorter of the two,
# because a reading that old describes a fleet that has since drained or filled
# and acting on it would hold work for a lane that is no longer busy.
LANE_READING_FRESH_SECONDS = 45


def _required_modalities(profile: str | None) -> tuple[str, ...]:
    """The input modalities a review profile requires, empty for none.

    No profile, or a profile such as ``text`` that requires nothing, leaves the
    review's lane selection untouched; a profile naming a modality is what
    turns the selection into a filter and carries the review exclusion's
    exemption.
    """
    if not profile:
        return ()
    from reckon import flight

    return flight.input_modalities_required(profile)


def _serves_profile(config: Mapping[str, Any], name: str, profile: str | None) -> bool:
    """Whether the named backend declares every modality ``profile`` requires.

    Absent profile means no modality is required, so every lane serves it. A
    named profile is read through :func:`reckon.flight.missing_input_modalities`,
    which maps the profile to the modalities it needs and reports the ones the
    lane does not declare; an empty report is a lane that can receive what the
    work sends.
    """
    if not _required_modalities(profile):
        return True
    from reckon import flight

    return not flight.missing_input_modalities(config, name, profile)


def _carries_review_profile(
    config: Mapping[str, Any], name: str, profile: str | None
) -> bool:
    """Whether the named lane may carry a review of this ``profile``.

    A review requiring no modality is not filtered here at all, so every lane
    answers True and the review exclusion alone decides. A review requiring a
    modality draws only from lanes that declare it *and* that
    :func:`reckon.ledger.is_unmetered_backend` reports as unmetered: a metered
    lane is never a figure-review destination, whatever image input it
    declares, because a modality-bearing review is meant to run on the free
    image lane.
    """
    if not _required_modalities(profile):
        return True
    return _serves_profile(config, name, profile) and ledger.is_unmetered_backend(name)


def _ordered_review_lanes(
    config: Mapping[str, Any],
    *,
    owning_backend: str = "",
    session: str | None = None,
    profile: str | None = None,
) -> list[str]:
    """Configured backends a composed review may run on, in preference order.

    The owning run's recorded backend leads when it is known and not excluded,
    because the review is of that run and the lane that carried it is the one
    its coordinator chose; the locally served backend follows, then the rest in
    a stable alphabetical order. Excluded backends never appear: a coordinator
    that has removed a backend from review routing must not see a fallback land
    on it, or the exclusion is a note rather than a rule. Every candidate,
    the preferred pair included, is judged through the resolver that reads an
    exclusion as a lane-and-model pair, so a lane named by an older spelling of
    that pair is removed exactly as its current spelling is, while a lane under a
    lift in force still survives, because the fleet has opened it. Neither does an
    in-harness backend, whatever any list says about it: a review composed onto
    one is a run nothing starts, which is the shape this ordering exists to
    prevent. The owning lane and the local lane lead even when the configuration
    no longer lists them, so a composed command names the lane the run was
    actually carried on rather than substituting one the reader did not choose;
    whether a named lane can be dispatched is dispatch's own check, not this
    ordering's.

    ``profile`` names what the review's work needs from its lane. When it is
    given, only a lane declaring every modality the profile requires *and*
    reported unmetered by :func:`reckon.ledger.is_unmetered_backend` is a
    candidate, and such a lane is exempt from the review exclusion: the
    exclusion would otherwise leave a figure review no lane at all, and the
    exclusion is a rule about reviews generally rather than a statement that a
    lane cannot receive what this review sends.
    The exemption is here, before the candidate list is built, so a review that
    needs a modality and a review that does not cannot be reconciled by
    different readings of the exclusion. A text review (no ``profile``, or one
    requiring nothing) is unchanged.
    """
    backends = config.get("backends") or {}
    excluded = _review_excluded_backends(config, session=session)
    lifted = _lifted_backends(config, session=session)
    in_harness = _review_in_harness_backends(config)
    requires = _required_modalities(profile)
    names = [
        str(name)
        for name in sorted(backends)
        if str(name) not in in_harness
        and _carries_review_profile(config, str(name), profile)
        # A review that requires no modality keeps the exclusion unchanged. A
        # review that requires one has already kept only the unmetered lanes
        # that declare it, and those are admitted here whatever the exclusion
        # says — the exemption the profile exists to carry.
        and (requires or str(name) not in excluded)
    ]
    local = str(config.get("local_backend") or "").strip()
    owning = str(owning_backend or "").strip()

    def excluded_for_review(name: str) -> bool:
        # An unmetered lane that declares what this review requires is admitted
        # whatever an exclusion says, because no other lane can serve the
        # review and withholding it would leave the figure unreviewed.
        if requires and _carries_review_profile(config, name, profile):
            return False
        # A lift in force opens the lane: the fleet means to spend it, so the
        # lane is admitted here whatever an exclusion says, and however the
        # exclusion spells it. Without a lift, every candidate is judged through
        # the pair resolver rather than by literal membership.
        if name in lifted:
            return False
        return name in excluded or _review_backend_excluded(name, config)

    ordered: list[str] = []
    for preferred in (owning, local):
        if (
            preferred
            and _carries_review_profile(config, preferred, profile)
            and not excluded_for_review(preferred)
            and preferred not in in_harness
            and preferred not in ordered
        ):
            ordered.append(preferred)
    ordered.extend(name for name in names if name not in ordered)
    return ordered


def _current_lane_reading(
    config: Mapping[str, Any], name: str
) -> dict[str, Any] | None:
    """The named lane's own published reading, while it still describes now.

    A backend may declare ``lane_document``: the JSON a serving lane republishes
    about its own occupancy. Only a current reading is returned. A document
    that is absent, unreadable or malformed answers None without raising, and
    so does a reading older than the lane's own declared shelf life or than
    :data:`LANE_READING_FRESH_SECONDS`; each of those reads as a lane the
    reflex has no measurement of, which is a lane it composes onto as before.
    The direction is deliberate: a missing reading must never hold work.
    """
    backends = config.get("backends") or {}
    settings = backends.get(name) if isinstance(backends, Mapping) else None
    if not isinstance(settings, Mapping):
        return None
    declared = str(settings.get("lane_document") or "").strip()
    if not declared:
        return None
    report = _lane_document.read_lane_document_file(declared)
    age = report.get("age_seconds")
    if report.get("stale") or isinstance(age, bool):
        return None
    if not isinstance(age, (int, float)) or age > LANE_READING_FRESH_SECONDS:
        return None
    return report


def _lane_over_ceiling(
    reading: Mapping[str, Any],
) -> tuple[int | float, int | float] | None:
    """The ``(running, ceiling)`` a reading reports at or over, else None.

    Both figures are needed and both must be numbers the document published: a
    document carrying a running count but no ceiling states no limit this lane
    measured itself against, and either figure missing leaves the lane usable
    rather than saturated, because a hold rests on a measurement and never on
    its absence.
    """
    running = reading.get("running")
    ceiling = reading.get("concurrent_requests")
    for value in (running, ceiling):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
    if running < ceiling:
        return None
    return running, ceiling


def _review_lane_plan(
    config: Mapping[str, Any],
    *,
    owning_backend: str = "",
    session: str | None = None,
    profile: str | None = None,
) -> tuple[list[str], tuple[str, int | float, int | float] | None]:
    """The review lanes still eligible, and the lane withholding the selection.

    The ordering is :func:`_ordered_review_lanes`; this pass then reads each
    candidate's own published reading and removes a lane its own document
    reports at or over the ceiling it computed for itself. A saturated lane
    cannot take the review now, so the next eligible candidate follows it —
    the reflex honours the destination lane's headroom rather than pinning
    work to a lane that is already over its own limit.

    The local lane is the exception, and the reason the withheld lane is
    returned rather than only dropped: a review is local-lane-shaped work,
    which stays on the local lane, so a saturated local lane with nothing
    eligible ahead of it withholds the selection instead of handing the review
    to a metered lane. The caller records the hold as ``awaiting-lane`` naming
    it, and a later sweep composes the review once the lane has drained.

    The lane that withholds the selection comes back with the counts its own
    document published, so the hold can name the figures it rests on.

    ``profile`` names what the review needs from its lane and is threaded to
    :func:`_ordered_review_lanes`, so a review requiring a modality draws only
    from lanes that declare it.
    """
    local = str(config.get("local_backend") or "").strip()
    eligible: list[str] = []
    for name in _ordered_review_lanes(
        config, owning_backend=owning_backend, session=session, profile=profile
    ):
        reading = _current_lane_reading(config, name)
        over = None if reading is None else _lane_over_ceiling(reading)
        if over is None:
            eligible.append(name)
            continue
        if name == local and not eligible:
            return [], (name, over[0], over[1])
    return eligible, None


def _review_lane_candidates(
    config: Mapping[str, Any],
    *,
    owning_backend: str = "",
    session: str | None = None,
    profile: str | None = None,
) -> list[str]:
    """Configured backends a composed review may run on, in selection order.

    The ordering and the rules that remove a backend from it are
    :func:`_ordered_review_lanes`; what this adds is the lane's own reading of
    itself. A candidate whose published document reports it running at or above
    its own concurrent-request ceiling is passed over while that reading is
    current, and a saturated local lane with no eligible candidate ahead of it
    yields no lane at all, so the review waits for that lane rather than moving
    to a metered one. A lane whose reading is stale, unreadable or absent keeps
    its place: the hold exists to avoid composing onto a lane measured over its
    limit, not to withhold work no document speaks about.

    ``profile`` names what the review needs from its lane, so a review requiring
    a modality draws only from lanes that declare it.
    """
    eligible, _withheld = _review_lane_plan(
        config, owning_backend=owning_backend, session=session, profile=profile
    )
    return eligible


def _no_lane_reason(
    run_id: str,
    config: Mapping[str, Any],
    *,
    owning_backend: str = "",
    kind: str,
    previous_lane: str = "",
    session: str | None = None,
    profile: str | None = None,
) -> str:
    """Why the composed ``kind`` for a run has no lane left, naming each rule.

    Each rule that removes a lane is worth naming on its own: a reader told only
    that no configured backend remains would look for a lane to add, when what
    the configuration actually says is that the lane is deliberately withheld
    (an exclusion), that the lane cannot be started at all (an in-harness
    launch) or that the lane is saturated by its own published figures. Either
    way the reader learns which lever to reach for rather than reading a hold
    that names no cause. The rules are the same for every run the reflex
    composes onto a lane — a review and the repair that answers it draw from one
    candidate list — so ``kind`` names which run is being held rather than which
    rules applied. ``previous_lane`` is the lane an attempt for the same work
    already used, and is empty where a kind places no lane by that rule.

    ``profile`` names what the review needs from its lane. When no unmetered
    backend declares the modality the review requires, that absence is the
    reason it has no lane, and it is named here as the modality rather than as
    a lane, because the lever the reader must reach for is an unmetered
    declaration, not the exclusion.
    """
    parts: list[str] = []
    requires = _required_modalities(profile)
    if requires and not any(
        _carries_review_profile(config, str(name), profile)
        for name in config.get("backends") or {}
    ):
        parts.append(
            f"no unmetered backend declares {' and '.join(requires)} input, "
            f"which the {profile} review requires"
        )
    withheld = _review_lane_plan(
        config, owning_backend=owning_backend, session=session, profile=profile
    )[1]
    if withheld is not None:
        lane, running, ceiling = withheld
        parts.append(
            f"backend {lane!r} is saturated at {running:g} running against its "
            f"{ceiling:g} concurrent_requests ceiling"
        )
    excluded = _review_excluded_backends(config, session=session)
    if excluded:
        parts.append(
            f"{REVIEW_EXCLUDED_BACKENDS_KEY} excludes "
            + ", ".join(sorted(excluded))
            + " from review routing"
        )
    in_harness = _review_in_harness_backends(config)
    if in_harness:
        parts.append(
            "backend(s) "
            + ", ".join(sorted(in_harness))
            + f" launch as {IN_HARNESS_LAUNCH} and cannot be started"
        )
    if previous_lane:
        parts.append(f"backend {previous_lane!r} already dropped it")
    detail = "; ".join(parts)
    reason = f"the {kind} for {run_id} has no eligible lane"
    return f"{reason} ({detail})" if detail else reason


# The dispatch statuses under which a review attempt was *held* on a lane
# rather than carried by one. A held attempt names a lane that took nothing
# from the run, so it is free to be re-routed; an attempt a lane actually
# carried and dropped is demoted by :func:`_failed_review_backend` instead, and
# the two records answer different questions.
HELD_REVIEW_DISPATCH_STATUSES = frozenset(
    {"lane-paused", "awaiting-lane", "roster-full"}
)


def _zero_slot_held_lane(
    record: Mapping[str, Any],
    *,
    config: Mapping[str, Any],
    session: str,
    rubric: str | None = None,
) -> str:
    """The lane a recorded hold names whose router grants this session nothing.

    The attempt's status gates the reading: only a hold names a lane that took
    no work from the run and so may be re-routed, and only a record for it is
    read at all. The lane's own published admission then decides: a router
    granting the session no worker is the case the route question exists for,
    and a lane publishing no figure holds nothing because absence of a signal
    is not exhaustion.
    When project weights are configured, the lane-wide worker allowance is
    authoritative and a zero per-session router share cannot reroute a review.
    A paused gate records the same status without a zero
    allowance, so the allowance check is what tells the two apart.
    """
    recorded = record.get(_review_dispatch_field(rubric))
    if not isinstance(recorded, Mapping):
        return ""
    if str(recorded.get("status") or "").strip() not in HELD_REVIEW_DISPATCH_STATUSES:
        return ""
    backend = str(recorded.get("backend") or "").strip()
    if not backend:
        return ""
    settings = (config.get("backends") or {}).get(backend)
    if not isinstance(settings, Mapping):
        return ""
    from reckon import flight
    from reckon.crew.dispatch_plan import _dispatch_lane_allowance

    allowance = _dispatch_lane_allowance(
        settings,
        session=session,
        weights_configured=flight.fair_use_weights_configured(config),
    )
    if allowance is None or not allowance.get("held"):
        return ""
    return backend


def _reroute_held_review(
    record: Mapping[str, Any],
    *,
    node: Any,
    fields: Mapping[str, Any],
    config: Mapping[str, Any],
    project: str,
    repo: str,
    owning_backend: str = "",
    profile: str | None = None,
    rubric: str | None = None,
) -> dict[str, Any] | None:
    """Ask the route question for a review the local lane held, once, with it out.

    The reflex composes a review onto the local lane deterministically, so a
    local lane whose router grants this session no worker re-queues the same
    review there on every sweep — the loop the plan records as the review
    re-queued twice on a lane that still granted the session no slot. The retry
    asks the same question the picker's own zero-slot re-ask asks, with the
    refusing lane left out of the offering, and the answer is the retry's: a
    route carries the review onto the lane the answer named, and a hold or a
    refusal is reported rather than stepped over.

    The question is asked only when the reflex can offer another lane at all.
    A fleet whose every other lane is review-excluded or in-harness has nothing
    to ask about, and the retry keeps its existing path — which re-queues on the
    local lane exactly as it did before — rather than asking a question whose
    only answer is the lane already in hand. A picker that did not decide (a
    timeout, an unreadable input) answers with a fallback rather than an answer,
    so that too keeps the existing path.

    None says the retry has nothing to add. A returned mapping carries
    ``backend`` when the answer routed the review, and ``refusing_lane`` with a
    ``reason`` when the answer held it; both carries ``asks``, naming the lane
    that refused the review beside the answer the second ask produced.
    """
    session = str(fields.get("session") or "")
    refusing = _zero_slot_held_lane(
        record, config=config, session=session, rubric=rubric
    )
    if not refusing:
        return None
    eligible = [
        name
        for name in _review_lane_candidates(
            config,
            owning_backend=owning_backend or refusing,
            session=session,
            profile=profile,
        )
        if name != refusing
    ]
    if not eligible:
        return None
    from reckon.crew import dispatch_picker

    lane = dispatch_picker.lane_family(config, refusing)
    selection = dispatch_picker._ask_excluding_lane(
        lane,
        {"action": "held", "backend": refusing, "lane": lane},
        node=node,
        config=config,
        project=project,
        repo=Path(repo),
        session=session,
    )
    action = str(selection.get("action") or "")
    backend = str(selection.get("backend") or "")
    if action == "fallback":
        return None
    asks = selection["asks"]
    if action == "route" and backend in (config.get("backends") or {}):
        return {"backend": backend, "asks": asks}
    return {
        "backend": "",
        "refusing_lane": refusing,
        "reason": (
            f"the route question for the review of {fields.get('run_id')} after "
            f"backend {refusing!r} granted session {session or 'unidentified'} no "
            f"worker was answered with {action or 'refuse'!r}, so the review is "
            "held rather than re-queued on the lane that refused it"
        ),
        "asks": asks,
    }


def _resolved_review_config(
    project: str, config: Mapping[str, Any] | None
) -> Mapping[str, Any]:
    """The flight config a review dispatch resolves its local lane against."""
    return runs.resolved_tick_config(project, config)


def _plan_review_pointer_slug(pointer: Mapping[str, Any]) -> str:
    """The plan a live plan-review pointer names, or "" when it names none.

    A design review's node id carries its rubric after the plan slug, so the
    slug is recovered through the reader that owns that grammar rather than by
    stripping the prefix here: one spelling of the identity, written by the
    composer and read by the same rule.
    """
    from reckon.crew.repair import round_node_source

    node = pointer.get("node")
    if not isinstance(node, Mapping):
        return ""
    return round_node_source(str(node.get("id") or ""), PLAN_REVIEW_NODE_PREFIX)


def _plan_review_rubric(pointer: Mapping[str, Any]) -> str:
    """The rubric a live plan-review pointer composes for, or "" when unread.

    A plan review's node id names the plan alone, so the two rubrics of one
    plan share it; the rubric is carried by the composed node's own goal line,
    which the composer writes as ``review the <rubric> of plan <slug>``. That
    goal is the declared identity of the review the pointer launched, so it
    answers for a queued request as it does for a running one, and it names no
    path a reviewer could have written differently.
    """
    node = pointer.get("node")
    if not isinstance(node, Mapping):
        return ""
    match = _PLAN_REVIEW_GOAL_RUBRIC_RE.match(str(node.get("goal") or ""))
    return match.group("rubric").lower() if match else ""


def _delivered_plan_review(project: str, plan_slug: str, run_id: str) -> bool:
    """Whether a plan review run's record is stored and readable.

    A plan review is stored as soon as its reviewer writes it, which happens
    before the run is promoted, so a record naming the run is the evidence that
    the review has delivered. The set of stored run ids is the store's own
    reading of its records — the one the promotion and the delivery readers
    share — so this asks the store rather than globbing it. That reader skips a
    file it cannot parse, so an unreadable record reads as absent here and the
    review keeps standing.
    """
    if not run_id:
        return False
    return run_id in plan_review._stored_review_run_ids(project, plan_slug)


def _plan_review_worker_finished(pointer: Mapping[str, Any]) -> bool:
    """Whether a live review pointer's worker has ended.

    A run whose phase is terminal has ended, and a run whose manifest carries a
    terminal status has delivered even when its pointer still holds an earlier
    phase: a reviewer writes its manifest before its last turn, and a promotion
    requested from a delivered run can leave the pointer behind. Neither says
    anything about the review's record — that is the store's answer — so a
    finished review with its record not yet stored reads here as delivered work
    rather than as a review still to come.
    """
    from reckon.crew.node import _TERMINAL_RUN_PHASES

    if str(pointer.get("phase") or "") in _TERMINAL_RUN_PHASES:
        return True
    return runs._round_has_delivered(pointer)


def _plan_review_reads_current(
    pointer: Mapping[str, Any], project: str, plan_slug: str
) -> bool:
    """Whether a working review still reads what a fresh compose would cover.

    The composed sidecar is the review's own account of what it composed for:
    the plan version and the per-unit digests it read. A review stands when it
    reads the plan's current version, or when every unit whose content changed
    since it composed is inside the scope it traces — a whole-plan review,
    which records no scope, reads every unit. Anything the reader cannot
    resolve answers that the review still stands, because composing a second
    review beside one nobody can account for is the wait this check exists to
    avoid, and a plan or sidecar that cannot be read is exactly that.
    """
    node = pointer.get("node") or {}
    directory = _composed_review_directory(project, plan_slug, node)
    if directory is None:
        return True
    try:
        sidecar = json.loads(
            (directory / plan_review._REVIEW_SIDECAR_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return True
    if not isinstance(sidecar, Mapping):
        return True
    path = _plan_review_plan_path(pointer, project, plan_slug)
    if path is None:
        return True
    try:
        document = path.read_text(encoding="utf-8")
    except OSError:
        return True
    from reckon import _plan_html

    current = int((_plan_html.read_state(document) or {}).get("version") or 0)
    if current and int(sidecar.get("plan_version") or 0) == current:
        return True
    digests = sidecar.get("section_digests")
    if not isinstance(digests, Mapping):
        return True
    changed = {
        unit
        for unit, digest in plan_review._section_digests(document).items()
        if digests.get(unit) != digest
    }
    if not changed:
        return True
    traced = sidecar.get(plan_review.TRACED_UNITS_KEY)
    if not traced:
        return True
    return changed <= set(plan_review._normalise_sections(traced))


def _plan_review_plan_path(
    pointer: Mapping[str, Any], project: str, plan_slug: str
) -> Path | None:
    """The plan file a review of ``plan_slug`` reads, or ``None``.

    The pointer's own recorded path answers first, because it is the file the
    compose read, and the repository the run names answers next, because every
    dispatched pointer carries it and its ``docs/plans`` tree is the mount's
    own layout. The project's mount registry is read last, once the two cheap
    answers failed, so the common read never parses it.
    """
    recorded = str(pointer.get("plan_path") or "").strip()
    if recorded and Path(recorded).is_file():
        return Path(recorded)
    repo = str(pointer.get("repo") or "").strip()
    if repo:
        candidate = Path(repo) / "docs" / "plans" / f"{plan_slug}.html"
        if candidate.is_file():
            return candidate
    from reckon import flight

    docs = flight.mounted_project_docs().get(project)
    if docs is not None:
        candidate = Path(docs) / "plans" / f"{plan_slug}.html"
        if candidate.is_file():
            return candidate
    return None


def _standing_plan_review(
    project: str,
    plan_slug: str,
    *,
    session: str = "",
    rubric: str | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """The live plan-review run standing for ``plan_slug``, or empty.

        One reader for the locked dispatch, the preview and the obligations view,
        so the answer a dry run reports, the answer the lock protects and the
        review a queued request is waiting on cannot be three spellings of the same
        scan. ``session`` keeps only a review that session composed, which is the
        one whose outcome that session reads as its own. ``pointers`` lets a caller
        already holding the live pointer set hand it over rather than have it read
        again, so the review a view names comes from the same reading as the row
        that names it.

    ``rubric`` narrows the answer to reviews of that rubric, so a design review
        and a content review of one plan — which read it independently — can be in
        flight together, while a second review of a rubric already running is still
        found and refused. A pointer whose rubric cannot be read keeps standing for
        every rubric: the reader must not compose a duplicate because a record it
        could not classify left the answer unknown. A caller with no rubric to
        state (an obligation asking whether any review of the plan is running) is
        answered by the plan alone.

        Only a review still working stands. Once its record is stored and readable
        the review has delivered, and what remains is its promotion, which is
        owed and listed as it is today; it does not hold the next round's compose.
        A review whose worker has ended stands for nothing either, whatever its
        record says: a review is stored only by its promotion, and only while it
        reads the plan's current version, or already reads every unit changed past
        the version it composed for. A review whose record is missing or
        unreadable, and one whose scope cannot be read, is still working, and
        keeps the gate.

        The narrowings compose, and the answer is the same whichever fires first:
        a review of the other rubric, one that has delivered, one whose worker has
        ended and one reading an older plan version than it covers are each
        skipped.

        A pointer whose ``node`` is not a mapping is skipped rather than read: this
        runs inside every session's obligations reading, and one malformed pointer
        on disk must not raise the reader out of listing everything else.
    """
    if pointers is None:
        pointers = scoped_pointers(project=project)
    live = list_live(project=project) if pointers is None else pointers
    wanted = str(rubric or "").strip().lower()
    for pointer in live:
        node = pointer.get("node")
        if not isinstance(node, Mapping):
            continue
        if _plan_review_pointer_slug(pointer) != plan_slug:
            continue
        if session and str(pointer.get("session") or "") != session:
            continue
        if wanted:
            standing_rubric = _plan_review_rubric(pointer)
            if standing_rubric and standing_rubric != wanted:
                continue
        run_id = str(pointer.get("run_id") or "")
        if _delivered_plan_review(project, plan_slug, run_id):
            continue
        if _plan_review_worker_finished(pointer):
            continue
        if not _plan_review_reads_current(pointer, project, plan_slug):
            continue
        return run_id
    return ""


def _plan_review_pointer_state(
    project: str, plan_slug: str, pointer: Mapping[str, Any]
) -> str:
    """Why one live plan-review pointer does or does not stand for its plan.

    The same three readings :func:`_standing_plan_review` skips a pointer for,
    returned as names rather than as a bare skip, so the answer a blocked
    compose gives can say which reading it applied: the record is stored
    (``delivered``), the worker has ended (``finished``), or the review reads a
    plan version the plan has written past (``superseded``). Anything else is
    ``working`` and stands for the plan.
    """
    run_id = str(pointer.get("run_id") or "")
    if _delivered_plan_review(project, plan_slug, run_id):
        return "delivered"
    if _plan_review_worker_finished(pointer):
        return "finished"
    if not _plan_review_reads_current(pointer, project, plan_slug):
        return "superseded"
    return "working"


def _settled_plan_review(
    project: str,
    plan_slug: str,
    *,
    rubric: str | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """The plan review that has stopped working but still holds the review node.

    A review whose record is stored has delivered, and one whose worker has
    ended has finished. Neither is in flight, so the compose gate lets the next
    review be attempted — but each leaves the run's live pointer on disk until
    its promotion ends the run, and a dispatch of that node is answered with
    the pointer it already has rather than launching a second run. Without this
    read, the compose composed a run directory, met that answer, and reported
    ``lane-paused`` while the directory stayed behind reading as a review that
    was still coming.

    So the pointer is named here, before anything is composed, with the one
    fact that stops it and the cause a reader can act on. A pointer whose phase
    is terminal is not returned: no run holds that node, so the dispatch is
    free to launch, and refusing it would invent a hold the node does not have.
    """
    from reckon.crew.node import _TERMINAL_RUN_PHASES

    if pointers is None:
        pointers = scoped_pointers(project=project)
    live = list_live(project=project) if pointers is None else pointers
    wanted = str(rubric or "").strip().lower()
    for pointer in live:
        node = pointer.get("node")
        if not isinstance(node, Mapping):
            continue
        if _plan_review_pointer_slug(pointer) != plan_slug:
            continue
        if wanted:
            standing_rubric = _plan_review_rubric(pointer)
            if standing_rubric and standing_rubric != wanted:
                continue
        if str(pointer.get("phase") or "") in _TERMINAL_RUN_PHASES:
            continue
        state = _plan_review_pointer_state(project, plan_slug, pointer)
        if state == "working":
            continue
        run_id = str(pointer.get("run_id") or "")
        return {
            "run_id": run_id,
            "state": state,
            "reason": _settled_plan_review_reason(run_id, state),
        }
    return None


def _settled_plan_review_reason(run_id: str, state: str) -> str:
    """The sentence a compose blocked by a settled review answers with."""
    from reckon.crew import promotion_requests

    record = promotion_requests.read_promotion(run_id)
    phase = str((record or {}).get("phase") or "")
    if phase in promotion_requests.QUEUED:
        return (
            f"the plan's earlier review run {run_id!r} has delivered and its "
            "promotion is requested, and its live pointer still holds this "
            "plan's review node; no second review is composed until that "
            "promotion ends it"
        )
    if state == "delivered":
        return (
            f"the plan's earlier review run {run_id!r} has delivered and still "
            "holds its live pointer; no second review is composed until its "
            "promotion ends it"
        )
    if state == "finished":
        return (
            f"the plan's earlier review run {run_id!r} has finished and still "
            "holds its live pointer; no second review is composed until its "
            "promotion ends it"
        )
    return (
        f"the plan's earlier review run {run_id!r} still holds its live pointer "
        "while reading a plan version the plan has written past; no second "
        "review is composed until that run ends"
    )


def _standing_review_report(
    record: Mapping[str, Any], *, run_id: str
) -> dict[str, Any] | None:
    """The report for the review already standing for this run, or None.

    None means the caller carries on: either no review stands for this run, or
    the standing one was a stranded launch and has just been released, so the
    review can be composed again for the same pair.

    A standing claim is answered before the reviewed run's own reading is
    judged, because the claim is a fact about the pair and not about the run's
    phase. A launch cut off between publishing its claim and spawning a worker
    leaves the *review's* pointer in a pre-spawn phase, and the reviewed run's
    pointer never advanced past that point either: answering the in-flight read
    only for a run that still reads as awaiting review returned "not awaiting
    review" forever, and nothing ever released the claim or composed the review
    again. A claim that may still be a young launch is reported rather than
    displaced — only one past the one stranded-launch bound is released.
    """
    in_flight = _review_in_flight(record)
    if not in_flight:
        return None
    standing = _readable_standing_review(in_flight)
    if standing is None or not _stranded_launch(standing, now_seconds=time.time()):
        return {
            "run_id": run_id,
            "dispatched": False,
            # An in-flight review is awaited, not refused: the lander reads a
            # refusal off this report and would otherwise record a duty telling
            # a coordinator to repair a review that is running normally.
            "reason": (
                f"a review of run {run_id!r} is already in flight as the live "
                f"run {in_flight!r}, so the head receives its one review"
            ),
            "review_run_id": in_flight,
        }
    # The standing claim is stranded: it never spawned a worker, so nothing is
    # coming to finish it or to release it, and the run cannot be reviewed
    # while it stands. The reflex releases it — the pointer is discarded with
    # the reason recorded — and the caller composes the review again.
    reason = (
        f"the review run {in_flight} was a stranded launch: its pointer "
        f"held the pre-spawn phase {str(standing.get('phase') or '')!r} "
        f"for more than {STRANDED_LAUNCH_BOUND_SECONDS}s with no worker "
        "record, stream or launch log, so its claim was released and the "
        "review composed again"
    )
    release_note = _discard_stranded_review(in_flight, reason=reason)
    _record_review_dispatch(
        run_id,
        status="released-stranded-launch",
        reason=f"{reason}; {release_note}",
        review_run_id=in_flight,
    )
    return None


def _dispatch_text_review_for_run(
    record: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    launcher: Callable[..., Any] | None = None,
    allow_unreconciled_runs: bool = True,
    prefer_local: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run the review dispatch a scoring run has already composed for itself.

    The return value is the reflex's own report, not a command: ``dispatched``
    says whether a review run is now in flight, ``run_id`` names it, and
    ``reason`` explains a false. Nothing here is raised for an ordinary refusal
    — a scope, member, follower, context-fit or budget refusal is *reported*
    and recorded against the run, because the caller is a sweep that must reach
    the rest of the fleet. The refusal itself still comes from dispatch, so the
    automatic path is refused exactly where a manual dispatch is rather than
    being waved through.

    ``allow_unreconciled_runs`` defaults on because a run awaiting review is
    itself an unreconciled run: past the grace window the fence refuses the
    review dispatch that is the only thing able to clear it, so the automatic
    path would deadlock on the runs it exists for. The waiver is recorded on
    the review run's own pointer by dispatch, naming the runs it waived, so the
    exception stays visible after the command that supplied it is gone.
    """
    if record.get("subject") == "plan":
        # The rubric this compose asks for, read from the record the same way
        # the composed fields read it, so the in-flight check refuses a second
        # review of this rubric and admits a review of the other one.
        rubric = str(record.get("rubric") or "design").strip().lower()
        if dry_run:
            # A preview takes no lock and creates nothing: the directory and
            # its lock file are themselves artifacts of a dispatch that has not
            # happened, and the in-flight read it guards is a plain read here.
            standing = _standing_plan_review(
                record["project"], record["plan_slug"], rubric=rubric
            )
            if standing:
                return {
                    "dispatched": False,
                    "review_run_id": standing,
                    "reason": "a plan review is already in flight as a live run",
                }
            return _dispatch_composed_review(
                record,
                _review_dispatch_fields(record, write=False),
                config=config,
                launcher=launcher,
                allow_unreconciled_runs=allow_unreconciled_runs,
                prefer_local=prefer_local,
                dry_run=True,
            )
        directory = plan_review.review_report_directory(
            record["project"], record["plan_slug"], record["run_id"]
        ).parent
        directory.mkdir(parents=True, exist_ok=True)
        # The lock spans the pointer check and launch across coordinator sessions.
        # It is taken without waiting: a held lock means another sweep is
        # composing this plan's review now, so this sweep has nothing to add and
        # moves on. Waiting held each session's sweep behind the holder's whole
        # dispatch, and a session whose sweep is held never reaches its own
        # code reviews.
        with ExitStack() as stack:
            try:
                stack.enter_context(
                    exclusive_lock(directory / "dispatch.lock", blocking=False)
                )
            except LockHeld:
                return {
                    "dispatched": False,
                    "review_run_id": None,
                    "reason": "another sweep is composing this plan's review now",
                }
            standing = _standing_plan_review(
                record["project"], record["plan_slug"], rubric=rubric
            )
            if standing:
                return {
                    "dispatched": False,
                    "review_run_id": standing,
                    "reason": "a plan review is already in flight as a live run",
                }
            # A review that has delivered or finished stands for nothing, so the
            # gate above let this compose reach here — but its pointer still
            # holds the review node, and the dispatch would answer with that run
            # instead of launching. Read it before anything is composed, so the
            # answer names the cause and no run directory is left behind.
            settled = _settled_plan_review(
                record["project"], record["plan_slug"], rubric=rubric
            )
            if settled is not None:
                return {
                    "run_id": str(record.get("run_id") or ""),
                    "dispatched": False,
                    "refused": True,
                    "standing_review_run_id": settled["run_id"],
                    "reason": settled["reason"],
                }
            # The composed fields are held so the one exit below can discard the
            # run directory they composed when the dispatch launched nothing:
            # every refusal and hold the dispatch can return reads as not
            # dispatched, so one check covers them all rather than a removal
            # copied into each branch.
            fields = _review_dispatch_fields(record)
            report = _dispatch_composed_review(
                record,
                fields,
                config=config,
                launcher=launcher,
                allow_unreconciled_runs=allow_unreconciled_runs,
                prefer_local=prefer_local,
                dry_run=False,
            )
            if not report.get("dispatched"):
                report = _discard_composed_plan_review(fields, report)
            return report
    run_id = str(record.get("run_id") or "")
    if _is_review_node(record):
        return {
            "run_id": run_id,
            "dispatched": False,
            "reason": (
                "the run is itself a review, so dispatching its review would "
                "compose a review of a review"
            ),
        }
    standing_report = _standing_review_report(record, run_id=run_id)
    if standing_report is not None:
        return standing_report
    row = classify_pointer(record)
    from reckon.crew.pending_landing import pending_repair_head

    repair_head = pending_repair_head(record)
    if (
        row["classification"] != "scoring"
        and not repair_head
        and not delivered_under_blocked_reading(row)
    ):
        return {
            "run_id": run_id,
            "dispatched": False,
            "reason": f"the run is not awaiting review ({row['classification']})",
        }
    review, review_error = _stored_review(record)
    if review:
        # The review is stored, which is the moment its outcome becomes known:
        # a row the shadow judged is completed here, and any other review
        # writes nothing.
        _record_shadow_outcome(record, review)
    if review is not None or review_error:
        # A stored review is evidence, readable or not. Regenerating over an
        # unparseable one would discard what the reviewer actually wrote, so
        # the run is left for its coordinator with the reason named.
        return {
            "run_id": run_id,
            "dispatched": False,
            "review_status": "unreadable" if review_error else "present",
            "reason": (
                "a review is already stored for this run and is not a complete "
                "parse; repair or replace it rather than dispatching a second"
            ),
        }
    # The standing claim was answered before the run's own reading was judged
    # (see :func:`_standing_review_report`), so a review that reaches here is
    # one the caller may compose. A move the stored review no longer covers is
    # either carried forward — data-only commits, no re-review — or re-reviewed
    # lightly, scoped to the commits that changed runtime source. Only a run
    # with no review at all (or a move git cannot compare) falls through to the
    # full review below.
    # A merge resolution owes a review of the delivered resolution itself;
    # carrying the parent's review would leave that resolution unread.
    move = None if repair_head else carry_review_forward(record, config=config)
    if move is not None and move["carried"]:
        reason = (
            "the run gained only commits that change no runtime source, so its "
            "stored review is carried forward to the new head " + move["head"][:12]
        )
        _record_review_dispatch(
            run_id,
            status="carried-forward",
            reason=reason,
            reviewed_head=move["head"],
        )
        return {**move, "dispatched": False, "reason": reason}
    delta = move if move is not None else None

    fields = _review_dispatch_fields(record, delta=delta)
    # A review keys on the pair it stands for — the run it reviews and the head
    # it read — so a run whose worktree has been reclaimed and whose record
    # names no resolvable head composes nothing. Falling through here would
    # dispatch a review of the shared checkout's HEAD, which is not this run's
    # head, and every review of that revision would leave the run still owing
    # one: the loop this composition exists to refuse.
    if not fields["head"] and _worktree_reclaimed(record):
        reason = (
            f"the run's worktree {str(record.get('worktree') or '').strip()} "
            "has been reclaimed and its record names no resolvable head, so no "
            "review composes; the run must name the head it reached before a "
            "review can key on it"
        )
        _record_review_dispatch(run_id, status="refused", reason=reason)
        return {
            "run_id": run_id,
            "dispatched": False,
            "refused": True,
            "reason": reason,
        }
    return _dispatch_composed_review(
        record,
        fields,
        config=config,
        launcher=launcher,
        allow_unreconciled_runs=allow_unreconciled_runs,
        prefer_local=prefer_local,
        dry_run=dry_run,
    )


def _dispatch_figure_review_for_run(
    record: Mapping[str, Any],
    images: Sequence[str],
    *,
    config: Mapping[str, Any] | None,
    launcher: Callable[..., Any] | None,
    allow_unreconciled_runs: bool,
    prefer_local: bool,
    dry_run: bool,
) -> dict[str, Any]:
    """Dispatch a read-only figure review for changed figure images."""
    run_id = str(record.get("run_id") or "")
    rubric = review_module.FIGURE_REVIEW_RUBRIC
    if not run_id or _is_review_node(record):
        return {"run_id": run_id, "dispatched": False, "reason": "not a scoring run"}
    row = classify_pointer(record)
    from reckon.crew.pending_landing import pending_repair_head

    # A stored text review moves a run from scoring to promotable while its
    # figure review can still be owed, and the lander refuses the run until one
    # is stored at its head, so promotable is a run this review still serves.
    # A delivered run whose manifest reads blocked is served too: it committed
    # its work and its delivery receipt was recorded, which the predicate checks.
    if (
        row["classification"] not in FIGURE_REVIEW_CLASSIFICATIONS
        and not pending_repair_head(record)
        and not delivered_under_blocked_reading(row)
    ):
        return {
            "run_id": run_id,
            "dispatched": False,
            "reason": f"the run is not awaiting review ({row['classification']})",
        }
    fields = _review_dispatch_fields(record, delta=None, rubric=rubric, images=images)
    if not fields["head"] and _worktree_reclaimed(record):
        reason = (
            f"the run's worktree {str(record.get('worktree') or '').strip()} "
            "has been reclaimed and its record names no resolvable head, so no "
            "figure review composes"
        )
        _record_review_dispatch(
            run_id,
            status="refused",
            reason=reason,
            rubric=rubric,
        )
        return {
            "run_id": run_id,
            "dispatched": False,
            "refused": True,
            "reason": reason,
        }
    try:
        stored = review_module.read_review(
            fields["project"],
            run_id,
            reviewed_head_sha=fields["head"] or None,
            rubric=rubric,
        )
    except (OSError, ValueError) as exc:
        stored = None
        review_error = str(exc)
    else:
        review_error = ""
    if stored is not None:
        return {
            "run_id": run_id,
            "dispatched": False,
            "review_status": "present",
            "reason": "a figure review is already stored for this run and head",
        }
    if review_error:
        return {
            "run_id": run_id,
            "dispatched": False,
            "review_status": "unreadable",
            "reason": f"the stored figure review could not be read: {review_error}",
        }
    in_flight = _review_in_flight(record, rubric=rubric)
    if in_flight:
        return {
            "run_id": run_id,
            "dispatched": False,
            "reason": (
                f"a figure review of run {run_id!r} is already in flight as the "
                f"live run {in_flight!r}, so the head receives its one review"
            ),
            "review_run_id": in_flight,
        }
    return _dispatch_composed_review(
        record,
        fields,
        config=config,
        launcher=launcher,
        allow_unreconciled_runs=allow_unreconciled_runs,
        prefer_local=prefer_local,
        dry_run=dry_run,
    )


def _undisposed_blocking_findings(
    review: Mapping[str, Any],
) -> list[tuple[int, Mapping[str, Any]]]:
    """The blocking findings of a stored review that no disposition answers.

    The enumeration is :func:`reckon.crew.repair.blocking_finding_dispositions`,
    the one reader that pairs each blocking finding with its original index and
    the disposition recorded against it, so the index a refusal prints is the
    index ``crew dispose --finding`` answers. A finding whose disposition is
    anything but ``open`` has been answered — folded into a node, or exempted
    with a reason — and raises nothing here.
    """
    from reckon.crew import repair as repair_module

    return [
        (index, finding)
        for index, finding, disposition in repair_module.blocking_finding_dispositions(
            review
        )
        if disposition == "open"
    ]


def _finding_dispose_commands(
    project: str,
    run_id: str,
    index: int,
    *,
    review: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """The two commands that answer one blocking finding by its index.

    The rendering is the disposition writer's own rendering, so the command a
    disposition duty row prints for a dimension and the command a refusal
    prints for a finding are one function's output. The disposition either
    command writes is the one :func:`blocking_finding_dispositions` reads back,
    so the command a refusal prints is the one that lifts the refusal.

    ``review`` is the stored record the finding was raised on. A run may be
    reviewed under more than one rubric and each family is stored beside the
    others, so the record is the only place the family and the round are known:
    a figure review's finding is answered by index into the figure record and
    naming that round, and a command composed without them names no record the
    verb can select. A caller holding no record renders the text form exactly
    as before.
    """
    from reckon.crew import review_dispositions as review_dispositions_module

    rubric: str | None = None
    review_run_id: str | None = None
    if isinstance(review, Mapping):
        rubric = str(review.get("rubric") or "").strip().lower() or None
        review_run_id = str(review.get("review_run_id") or "").strip() or None
    return review_dispositions_module.dispose_commands(
        project,
        run_id,
        f"--finding {index}",
        review_run_id=review_run_id,
        rubric=rubric,
    )


def _open_review_refusal(
    record: Mapping[str, Any], *, dry_run: bool
) -> dict[str, Any] | None:
    """Refuse to start a review while the run's newest review owes an answer.

    A review round dispatched over a head whose previous review still carries a
    blocking finding with no disposition is a round certain to repeat that
    finding, so the round is refused before anything is composed. The state is
    read through :func:`reckon.crew.review_lifecycle.lifecycle` — the one
    derivation that decides whether a stored review is still ``open`` — so a
    later change to ``_run_open`` reaches this refusal too, and a run whose
    review has landed or been superseded falls through to the rest of the
    dispatch. A plan review and a review of a review are not run reviews and are
    left alone: neither carries a node's findings.

    The findings the refusal names are enumerated through
    :func:`reckon.crew.repair.blocking_finding_dispositions`, the reader that
    pairs each blocking finding with its index and disposition, so an answered
    finding no longer refuses and the command the refusal prints is one the
    disposition writer accepts.
    """
    if record.get("subject") == "plan" or _is_review_node(record):
        return None
    run_id = str(record.get("run_id") or "")
    project = str(record.get("project") or "")
    if not run_id or not project:
        return None
    from reckon.crew import repair as repair_module
    from reckon.crew import review_lifecycle as review_lifecycle_module

    try:
        stored_reviews = [
            stored
            for _path, stored in review_module.stored_records_for_run(project, run_id)
        ]
    except (OSError, ValueError):
        # A store that cannot be read is not evidence that a finding is
        # undisposed, so the dispatch is left to its own readers rather than
        # refused on a reading nobody could complete.
        return None
    if not stored_reviews:
        return None
    from reckon.crew.open_run_index import has_row

    closed = has_row(project, run_id)
    for stored in stored_reviews:
        if (
            review_lifecycle_module.lifecycle(
                stored, run_closed=closed, later_records=tuple(stored_reviews)
            )
            != review_lifecycle_module.OPEN
        ):
            continue
        undisposed = _undisposed_blocking_findings(stored)
        if not undisposed:
            continue
        # The finding's place is the repair composer's own rendering of it, so
        # the refusal and the repair brief name one location the same way; the
        # fallback covers a finding the reviewer gave no file for.
        described: list[str] = []
        for index, finding in undisposed:
            place = repair_module._finding_location(finding) or "the review's findings"
            fold, exempt = _finding_dispose_commands(
                project, run_id, index, review=stored
            )
            described.append(f"{place} — dispose it with `{fold}` or `{exempt}`")
        rendered = "; ".join(described)
        reason = (
            f"run {run_id!r} cannot be reviewed: its newest review carries "
            f"{len(undisposed)} blocking finding(s) with no disposition, so a "
            f"review dispatched now would repeat them: {rendered}"
        )
        if not dry_run:
            # The head is recorded because this refusal speaks for the revision
            # the run carries now: an entry that named no head could not be told
            # apart from one recorded against a revision the run has left, and
            # a duty reading it would either answer for a head nobody refused or
            # fall back to the reflex's window on a refusal that will repeat.
            _record_review_dispatch(
                run_id,
                status="refused",
                reason=reason,
                reviewed_head=_run_head_for_review(record),
                findings=[index for index, _finding in undisposed],
            )
        return {
            "run_id": run_id,
            "dispatched": False,
            "refused": True,
            "reason": reason,
            "undisposed_findings": [index for index, _finding in undisposed],
            # The record the findings were raised on, so a reader that holds
            # only this report can compose the same command the reason names:
            # a figure review's findings are answered on its own record.
            "review_rubric": review_module._review_record_rubric(stored),
            "review_run_id": str(stored.get("review_run_id") or "").strip(),
        }
    return None


def _claim_the_refusal_names(exc: CrewError) -> dict[str, Any] | None:
    """The run and path a write-scope refusal names, or None.

    Only a refusal that names both a holder and the path it holds is stored:
    the pair is what a later sweep asks the holder's own pointer about, so a
    refusal recording neither would answer no question the sweep could put to
    it.
    """
    run_id = str(getattr(exc, "run_id", "") or "")
    path = str(getattr(exc, "claimed_path", "") or "")
    if not run_id or not path:
        return None
    return {"run_id": run_id, "path": path}


def claim_refusal_still_holds(claim: Mapping[str, Any]) -> bool:
    """Whether the claim a refused review dispatch named still fences its paths.

    The holder is asked through its own live pointer and the disposition every
    other claim reader uses, so a holder that has been promoted, discarded or
    stopped with an empty worktree releases the review exactly as it releases
    any other dispatch. A holder whose pointer cannot be read names no run
    anybody can observe, so it holds nothing.
    """
    from reckon.crew.node import claim_disposition

    holder = str(claim.get("run_id") or "")
    if not holder:
        return False
    try:
        pointer = read_pointer(holder)
    except (CrewError, OSError):
        return False
    if not pointer:
        return False
    return bool(claim_disposition(pointer).binding)


def _release_delivered_review_claim(
    record: Mapping[str, Any],
    fields: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """End each delivered review run whose claim fences this dispatch's paths.

    A later review of the same run names the headless record path the earlier
    review declared, so a finished review's claim on that path refuses the
    dispatch that follows it — and a finished review's recorded worktree is
    gone, so the claim reads as work nobody can inspect and stands until
    somebody ends the run by hand. A review's whole deliverable is the record
    it stored, so once that record parses and its own manifest reads complete
    the run has nothing left to write: it is ended here by the very promotion
    its self-promotion sweep would reach, in the order the dispatch needs it —
    before this dispatch's scope is judged. A reviewer that has not delivered
    has not reached that state, keeps its claim, and the refusal stands.
    """
    from reckon.crew.node import claim_disposition
    from reckon.crew.recovery_review_acceptance import promote_review_run_itself

    project = str(record.get("project") or "")
    if not project:
        return []
    wanted = {
        Path(str(path)).name
        for path in fields.get("write_paths") or ()
        if Path(str(path)).parent.name == review_module.RUN_REVIEW_RECORD_DIRNAME
    }
    released: list[dict[str, Any]] = []
    for pointer in list_live(project=project):
        if not _is_review_run(pointer):
            continue
        node = pointer.get("node")
        declared = {
            Path(str(path)).name
            for path in (node.get("write_paths") if isinstance(node, Mapping) else ())
            or ()
            if Path(str(path)).parent.name == review_module.RUN_REVIEW_RECORD_DIRNAME
        }
        if not declared & wanted:
            continue
        if not claim_disposition(pointer).binding:
            continue
        promotion = promote_review_run_itself(pointer, config=config)
        if not promotion or not promotion.get("promoted"):
            continue
        released.append(
            {
                "run_id": str(pointer.get("run_id") or ""),
                "record_path": str(promotion.get("record_path") or ""),
                "reason": (
                    "its record is complete and stored, so it has nothing left "
                    "to write and its claim was released"
                ),
            }
        )
    return released


def stored_claim_refusal(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The hold a refused review dispatch still stands under, or None.

    A refusal on a claim is the one refusal a later sweep can lift by itself:
    the cause is another run's claim, and that run's own record says whether it
    still stands. While it does, the reflex composes nothing rather than
    re-asking the same question every sweep and recording the same refusal. On
    the sweep after the holder releases, this returns None and the dispatch
    composes again. A refusal recorded before the run's head moved speaks for a
    revision the run has left behind, so it holds nothing.
    """
    recorded = record.get(REVIEW_DISPATCH_FIELD)
    if not isinstance(recorded, Mapping):
        return None
    if str(recorded.get("status") or "") != "refused":
        return None
    claim = recorded.get("claim")
    if not isinstance(claim, Mapping):
        return None
    if not claim_refusal_still_holds(claim):
        return None
    head = str(_review_dispatch_fields(record)["head"] or "")
    if not _review_head_covers(str(recorded.get("head") or ""), head):
        return None
    holder = str(claim.get("run_id") or "")
    held_path = str(claim.get("path") or "")
    return {
        "run_id": str(record.get("run_id") or ""),
        "dispatched": False,
        "held_claim": True,
        "claim_run_id": holder,
        "reason": (
            f"the review is held: run {holder!r} still claims "
            f"{held_path or 'the review record'}, so the reflex composes it "
            "again on the sweep after that run releases the claim"
        ),
    }


# ── A refusal composed for the same inputs is not composed again ────────────
# A review is composed for every awaiting run on every sweep, and its
# composition asks questions whose answers move only when the run, its review
# records or its lane do: a budget verdict over the lane's whole run history, a
# roster snapshot, a scope read. Measured on 18 November, a sweep spent 34.2% of
# the station's samples in this pass and 19.2% of them inside the composition
# itself, on runs whose attempt had already been refused for the reason it was
# refused on the previous pass.
#
# So a refinement remembers the refusal and the inputs that composition read,
# and does not compose again while those inputs still hold the same values: the
# run's own pointer, the records its review would be filed in, and the lane
# documents its lanes publish their admission in. Those are three cheap reads
# in place of one composition.
#
# Those three are not everything a refusal can rest on, though. The lane's
# budget verdict is a projection over run history, the roster is a snapshot of
# member health, and a plan subject's plan document is a file of its own: a
# hold from any of them lifts without touching this run's pointer, records or
# lanes, and nothing here would notice. So the memory is bounded in time as
# well as in inputs — a refusal is trusted for a minute and then reached again,
# which keeps the saving at one composition per awaiting run per minute instead
# of one per sweep, while a review held on budget is composed again soon after
# the hold lifts rather than never.
#
# The memory is per process — like the refusal line the station writes once per
# identity — so a restarted station composes each run once more, which is the
# safe direction: a composition that succeeds is what a run's review needs, and
# a refusal names the condition a coordinator would have acted on anyway. A
# refusal that names another run's claim is not remembered here at all, because
# its cause is that run's record rather than this one's inputs, and
# :func:`stored_claim_refusal` already answers it, on the sweep after the
# holder releases.
_REFUSED_COMPOSITIONS: OrderedDict[
    str, tuple[tuple[Any, ...], dict[str, Any], float]
] = OrderedDict()
_REFUSED_COMPOSITIONS_LOCK = threading.Lock()
_REFUSED_COMPOSITIONS_LIMIT = 4096
#: The longest a remembered refusal is trusted with its inputs unchanged. A
#: minute is about how long a budget hold or a roster wobble is worth trusting;
#: it costs one composition per awaiting run per minute in place of one per
#: sweep.
_REFUSED_COMPOSITION_RETRY_SECONDS = 60.0


def _file_identity(path: Path) -> tuple[Any, ...]:
    """The stat identity of ``path``, or its absence, without raising.

    A lane document that is absent is an identity in its own right: a lane that
    starts publishing its admission must read as a changed input, so the
    absence is returned as a value rather than as an error.
    """
    from reckon.file_memo import file_signature

    try:
        return file_signature(path)
    except OSError:
        return ("absent",)


def _lane_admission_identity(
    config: Mapping[str, Any] | None,
) -> tuple[tuple[Any, ...], ...]:
    """The identities of the lane documents the configured lanes publish.

    A lane publishes its own admission in the JSON its ``lane_document`` names —
    the running count against the ceiling it computed for itself — so a lane
    draining or filling is a write to that file and nothing else. A backend
    declaring no document is left out: it publishes no admission, and reading a
    store here would be the composition's own work rather than a cheap read of
    it.
    """
    backends = (config or {}).get("backends") or {}
    if not isinstance(backends, Mapping):
        return ()
    parts: list[tuple[Any, ...]] = []
    for name, settings in sorted(
        (str(name), value) for name, value in backends.items()
    ):
        declared = ""
        if isinstance(settings, Mapping):
            declared = str(settings.get("lane_document") or "").strip()
        if declared:
            parts.append((name, declared, _file_identity(Path(declared).expanduser())))
    return tuple(parts)


def _review_record_identity(project: str, run_id: str) -> tuple[Any, ...]:
    """The identities of the records this run's review would be filed among.

    The store's own index answers per reviewed run, so another run's record
    landing moves no part of this identity and this run's record landing moves
    all of it — which is the difference between a sweep that recomposes one run
    and one that recomposes the fleet.
    """
    if not (project and run_id):
        return ()
    from reckon.crew import review_records

    try:
        return review_records.review_entries_signature(project, run_id)
    except (CrewError, OSError, ValueError):
        # A store that cannot be read is not evidence that nothing changed, so
        # the identity is one no remembered attempt can match: the composition
        # runs again and reads the store itself.
        return (("unreadable",),)


def _composition_identity(
    record: Mapping[str, Any], *, config: Mapping[str, Any] | None
) -> tuple[Any, ...]:
    """The cheaply readable inputs a review composition for this run rests on."""
    run_id = str(record.get("run_id") or "")
    project = str(record.get("project") or "")
    return (
        run_id,
        _file_identity(runs.pointer_path(run_id)),
        _review_record_identity(project, run_id),
        _lane_admission_identity(_resolved_review_config(project, config)),
    )


def _remember_composed_refusal(
    record: Mapping[str, Any],
    report: Mapping[str, Any],
    *,
    claim: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> None:
    """Keep the refusal this pass composed against the inputs read for it.

    The identity is taken after the refusal has been recorded on the pointer,
    so the sweep that reads it next compares against the pointer the record
    itself left behind.

    A refusal that names another run's claim is not kept, and the claim comes
    from the refusal itself rather than from the report: whether the holder
    still fences its paths is that run's state, not one of this run's three
    inputs, so a remembered refusal would outlive the release — the pointer,
    this run's records and its lanes' admission would all still match, and the
    run would never be composed again. The sweep composes instead and asks
    :func:`stored_claim_refusal`, which reads the holder's own pointer.
    """
    run_id = str(record.get("run_id") or "")
    if not run_id or claim:
        return
    identity = _composition_identity(record, config=config)
    with _REFUSED_COMPOSITIONS_LOCK:
        _REFUSED_COMPOSITIONS[run_id] = (identity, dict(report), time.monotonic())
        _REFUSED_COMPOSITIONS.move_to_end(run_id)
        while len(_REFUSED_COMPOSITIONS) > _REFUSED_COMPOSITIONS_LIMIT:
            _REFUSED_COMPOSITIONS.popitem(last=False)


def _settled_composed_refusal(
    record: Mapping[str, Any], *, config: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """The refusal this run's last composition reached, while its inputs hold.

    ``None`` means this pass has to compose: nothing was refused for the run,
    or one of the three inputs the refusal was decided on has moved since — its
    pointer, its review records or its lanes' published admission — or the
    refusal has stood longer than :data:`_REFUSED_COMPOSITION_RETRY_SECONDS`,
    which is the bound that reaches it again when the hold it names rests on
    something this identity does not watch, such as the lane's budget verdict,
    the roster or a plan's own document. The report returned is the refusal the
    composition produced, so a reader sees what it would have seen had the
    composition run, and one key marks that no composition was spent reaching
    it.
    """
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return None
    with _REFUSED_COMPOSITIONS_LOCK:
        remembered = _REFUSED_COMPOSITIONS.get(run_id)
    if remembered is None:
        return None
    identity, report, composed_at = remembered
    if identity != _composition_identity(record, config=config):
        return None
    if time.monotonic() - composed_at >= _REFUSED_COMPOSITION_RETRY_SECONDS:
        return None
    return {**report, "settled_refusal": True}


def _attempt_ended_after(record: Mapping[str, Any], written_ns: int) -> bool:
    """Whether the attempt the pointer names ended and wrote this manifest.

    A resumed attempt's delivery is normally ordered against the manifest
    baseline the resume recorded. Repair tooling rewrites the manifest while an
    attempt runs, so a delivery written after a rewrite can fail that ordering
    while still being the attempt's own last word. The supervisor's exit record
    for the attempt is independent evidence that the attempt is over, so it
    settles the delivery when the manifest was written during or after the
    attempt's own launch.
    """
    attempt = record.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool):
        return False
    data = _run_exit_record(record, f"attempt-{attempt}-exit.json", require_run_id=True)
    if data is None:
        return False
    if int(data.get("attempt") or 0) != attempt:
        return False
    launched = parse_utc(data.get("launched_at"))
    if launched is None:
        return False
    return written_ns >= int(launched.timestamp() * 1_000_000_000)


def _promoted_delivery_refusal(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """Refuse a settled promotion while allowing its verified merge repair."""
    if record.get("subject") == "plan" or _is_review_run(record):
        return None
    run_id = str(record.get("run_id") or "")
    project = str(record.get("project") or "")
    if not run_id or not project:
        return None
    from reckon import ledger
    from reckon.crew import merge, pending_landing

    unreadable = False
    try:
        row = pending_landing._promotion_evidence(
            project, run_id, root=str(record.get("repo") or "") or None
        )
    except (
        OSError,
        ValueError,
        RuntimeError,
        ledger.LedgerError,
        merge.MergeError,
    ) as exc:
        unreadable = True
        reason = f"promotion evidence is unreadable: {exc}; no review is composed"
    else:
        if row is None:
            return None
        repair_head = pending_landing.pending_repair_head(record)
        promoted_head = pending_landing._reviewed_head(row)
        if (
            repair_head
            and promoted_head
            and not same_revision(repair_head, promoted_head)
        ):
            return None
        reason = f"run {run_id!r} is promoted; no review is composed"
    return {
        "run_id": run_id,
        "dispatched": False,
        "refused": True,
        "reason": reason,
        "promotion_evidence_unreadable": unreadable,
    }


def _settled_delivery_refusal(
    record: Mapping[str, Any], *, dry_run: bool
) -> dict[str, Any] | None:
    """Why no review is composed because the run's delivery is not settled.

    These guards sit before composition, so a reader holding only the open
    review refusal could not see them: a duty then promised the reflex would
    compose, while every sweep refused for a reason the duty never read. Both
    the dispatch and the read-only predicate ask this one question, and the
    dispatch records the refusal so a duty can name it.

    Every leg fails toward withholding: a resume still launching, a process the
    pointer says is running, a resumed attempt that has not delivered, or a
    deferred obligation all leave the review undispatched until the state
    clears.
    """
    if record.get("subject") == "plan" or _is_review_run(record):
        return None
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return None
    from reckon.crew import obligations, resumption

    reason = ""
    if resumption.launch_mark_holds(record):
        reason = "the run has a resume launching; its delivery is not settled"
    elif runs.record_process_alive(record) is True:
        reason = (
            "the run's recorded process is still running; its delivery is not settled"
        )
    elif record.get("attempt_kind") == "resume" and not _resumed_attempt_delivered(
        record
    ):
        reason = "the resumed attempt has not delivered; no review is composed"
    elif run_id in obligations._acknowledgements_in_force(
        str(record.get("project") or ""), now=datetime.now(UTC)
    ):
        reason = "the run's obligations are deferred; no review is composed"
    if not reason:
        return None
    if not dry_run:
        _record_review_dispatch(run_id, status="refused", reason=reason)
    return {
        "run_id": run_id,
        "dispatched": False,
        "refused": True,
        "reason": reason,
    }


def _is_measurement_run(record: Mapping[str, Any]) -> bool:
    """Whether this run was dispatched to build and gate without landing."""
    marker = record.get("measure_only")
    if isinstance(marker, Mapping):
        return True
    return bool(str(marker or "").strip())


def _measurement_run_refusal(
    record: Mapping[str, Any], *, dry_run: bool
) -> dict[str, Any] | None:
    """Why no review is composed for a measurement run, or None for any other run.

    A measurement run replays work that has already landed, so a review of it
    would spend a reviewer on a delivery nobody merges and would leave the
    landing pass a verdict to make about a run that must never land. The
    dispatch records the run as one on its own pointer, and this reads that
    record rather than inferring the kind of run from its role or its manifest.
    """
    if record.get("subject") == "plan" or _is_review_run(record):
        return None
    run_id = str(record.get("run_id") or "")
    if not run_id or not _is_measurement_run(record):
        return None
    reason = (
        "the run is a measurement run: it builds and gates, and nothing reviews "
        "or lands it"
    )
    if not dry_run:
        _record_review_dispatch(run_id, status="refused", reason=reason)
    return {
        "run_id": run_id,
        "dispatched": False,
        "refused": True,
        "measure_only": True,
        "reason": reason,
    }


def _coordinator_hold_refusal(
    record: Mapping[str, Any], *, dry_run: bool
) -> dict[str, Any] | None:
    """Why no review is composed for a run its coordinator is holding, or None.

    A coordinator holds a delivered run when it means to carry a correction
    before the run lands. A review composed while the hold is unreleased reads
    the head that is about to be corrected, so each correction costs two
    reviews — one of the head being corrected and one of the corrected head.
    The reflex therefore composes nothing while the hold covers the run's
    delivered head, and composes again for that head once the hold no longer
    does — released, or left behind by a resume whose attempt has since
    delivered a new head. A hold is composed against one revision only when it
    names one; a hand-taken hold names none and covers every delivery. A plan
    review and a review of a review are not run deliveries and are left alone.
    """
    if record.get("subject") == "plan" or _is_review_run(record):
        return None
    from reckon.crew import resume as resume_module

    hold = resume_module.delivery_hold(record)
    if hold is None:
        return None
    # A hold taken by a resume names the revision that resume delivered, and
    # that is the only delivery a resume's hold defers. Once the resumed
    # attempt delivers a new head, the hold covers nothing this run still
    # carries — the lander already reads it that way through
    # ``resume.covers_delivery`` — so refusing to review the new head on the
    # strength of the old hold leaves the run owed a review no pass will
    # compose, for as long as the hold is on the record. A hold taken by hand
    # names no head and covers every delivery until it is released, so its
    # refusal stands. A head that cannot be read keeps the refusal: a reader
    # that cannot show the hold has stopped covering the delivery withholds.
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return None
    named_head = str(hold.get("head") or "").strip()
    if named_head:
        head = _run_head_for_review(record)
        if head and not resume_module.covers_delivery(hold, head):
            return None
    by = str(hold.get("by") or resume_module.DEFAULT_HOLDER)
    taken_for = str(hold.get("reason") or "").strip()
    reason = (
        f"run {run_id!r} is held by {by}"
        + (f": {taken_for}" if taken_for else "")
        + "; no review is composed until the hold is released"
    )
    if not dry_run:
        _record_review_dispatch(run_id, status="held", reason=reason)
    return {
        "run_id": run_id,
        "dispatched": False,
        "held": True,
        "reason": reason,
    }


def review_dispatch_refusal(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The refusal :func:`dispatch_review_for_run` would return, read without writing.

    A reader that reports why a review has not started asks the question the
    dispatch asks before it composes anything, so a change to the refusal
    reaches the report too rather than leaving a copy of the rule to drift. The
    dispatch itself records a refusal on the run it acted for; a reader that
    only reports must not write, so this form leaves the record untouched.
    """
    promoted = _promoted_delivery_refusal(record)
    if promoted is not None:
        return promoted
    measured = _measurement_run_refusal(record, dry_run=True)
    if measured is not None:
        return measured
    held = _coordinator_hold_refusal(record, dry_run=True)
    if held is not None:
        return held
    settled = _settled_delivery_refusal(record, dry_run=True)
    if settled is not None:
        return settled
    return _open_review_refusal(record, dry_run=True)


def _resume_superseded_refusal(
    record: Mapping[str, Any], *, dry_run: bool
) -> dict[str, Any] | None:
    """Refuse to compose a review for a head the run's own resume superseded.

    A run that was resumed can still read as delivered at the revision it was
    resumed from — its manifest was written before the resume and the worker
    carrying it on has not written the next one yet. A review composed against
    that head reads a revision the run is finished with, and the sweep would
    spend a member and a lane on work whose answer the resume has already
    invalidated. The reflex therefore withholds the composition while the run
    still carries the head its resume replaced, and composes again for the head
    the run delivers next. A plan review and a review of a review are not run
    deliveries and are left alone.
    """
    if record.get("subject") == "plan" or _is_review_run(record):
        return None
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return None
    head = _run_head_for_review(record)
    if not supersedes_head(record, head):
        return None
    reason = (
        f"run {run_id!r} was resumed and still carries {head}, the head its "
        "resume superseded; no review is composed for it until it delivers a "
        "new head"
    )
    if not dry_run:
        _record_review_dispatch(run_id, status="withdrawn", reason=reason)
    return {
        "run_id": run_id,
        "dispatched": False,
        "refused": True,
        "reason": reason,
        "superseded_head": head,
    }


@operational_read(live_reader=lambda: list_live(project=None))
def dispatch_review_for_run(
    record: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    launcher: Callable[..., Any] | None = None,
    allow_unreconciled_runs: bool = True,
    prefer_local: bool = False,
    dry_run: bool = False,
    review_held: bool = False,
) -> dict[str, Any]:
    """Dispatch the text review and, when needed, its separate figure review.

    ``review_held`` composes a review of a run its coordinator is holding. The
    reflex defers such a run, because the hold usually means a correction is
    coming; a coordinator that asks for the review by name is holding the run
    against landing and needs the review of the head it holds. The hold still
    stops the run landing.
    """
    lifecycle = record
    if record.get("subject") != "plan" and not _is_review_run(record):
        run_id = str(record.get("run_id") or "")
        # A sweep's snapshot can predate a resume begun during classification.
        # Guards read the current attempt; composition keeps caller inputs.
        try:
            lifecycle = read_pointer(run_id)
        except CrewError:
            if runs.pointer_path(run_id).exists():
                raise
        record = {**lifecycle, **record}
    refusal = _promoted_delivery_refusal(lifecycle)
    if refusal is not None:
        if refusal.get("promotion_evidence_unreadable") and not dry_run:
            # A standing review has its own launch lifecycle even when its
            # source run's promotion evidence cannot be read. Keep a young
            # launch in flight and release a stranded claim before refusing
            # composition; neither outcome starts another review.
            standing = _standing_review_report(
                record, run_id=str(record.get("run_id") or "")
            )
            if standing is not None:
                return standing
        return refusal
    refusal = _measurement_run_refusal(lifecycle, dry_run=dry_run)
    if refusal is not None:
        return refusal
    refusal = (
        None if review_held else _coordinator_hold_refusal(lifecycle, dry_run=dry_run)
    )
    if refusal is not None:
        return refusal
    refusal = _settled_delivery_refusal(lifecycle, dry_run=dry_run)
    if refusal is not None:
        return refusal
    refusal = _resume_superseded_refusal(lifecycle, dry_run=dry_run)
    if refusal is not None:
        return refusal
    refusal = _open_review_refusal(record, dry_run=dry_run)
    if refusal is not None:
        return refusal
    held = stored_claim_refusal(record)
    if held is not None:
        return held
    if not dry_run:
        # The refusal a composition for this run already reached is not reached
        # again while the run, its records and its lanes' admission hold the
        # values that composition read. A preview composes regardless: it is
        # asked to show what a dispatch would decide now.
        settled = _settled_composed_refusal(record, config=config)
        if settled is not None:
            return settled
    text_report = _dispatch_text_review_for_run(
        record,
        config=config,
        launcher=launcher,
        allow_unreconciled_runs=allow_unreconciled_runs,
        prefer_local=prefer_local,
        dry_run=dry_run,
    )
    if record.get("subject") == "plan" or _is_review_node(record):
        return text_report
    images = _changed_figure_paths(record)
    if not images:
        return text_report
    figure_report = _dispatch_figure_review_for_run(
        record,
        images,
        config=config,
        launcher=launcher,
        allow_unreconciled_runs=allow_unreconciled_runs,
        prefer_local=prefer_local,
        dry_run=dry_run,
    )
    return {
        **text_report,
        "text_review": text_report,
        "figure_review": figure_report,
    }


def _discard_composed_run_brief(fields: Mapping[str, Any]) -> None:
    """Remove a run review's composed brief when the dispatch left no request.

    A run review's brief is written into the reviewed run's directory before
    the lane decides, so a refusal left the composition's only durable trace:
    the reviewed run's root held a brief for a review nothing will launch, and
    a reader finding it could not tell it from a review still to come. The
    brief is composed afresh by the next dispatch, so removing it on a refusal
    loses nothing; the directory goes too when the brief was its only content,
    so a refused review leaves the reviewed run's root as it found it.

    A queued or dispatched review keeps its brief: the queued pointer launches
    from that path, and a dispatched review's worker reads it.
    """
    brief = str(fields.get("brief") or "").strip()
    if not brief:
        return
    path = Path(brief)
    if path.name not in runs.REBUILT_BRIEF_NAMES:
        return
    try:
        path.unlink(missing_ok=True)
        parent = path.parent
        # The composition also brings the review's record directory into being
        # so the reviewer's fence binds a directory that exists. A refusal
        # launched no reviewer, so it goes too — but only while it is empty,
        # because an earlier review's stored record lives there and is not this
        # dispatch's to remove.
        record_directory = review_module.run_review_record_directory(parent)
        if record_directory.is_dir() and not any(record_directory.iterdir()):
            record_directory.rmdir()
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        # A removal that fails leaves the brief a reader can still find, which
        # is a lesser defect than ending the sweep: the answer that refused the
        # review is what the coordinator acts on.
        return


def _queued_pointer_names_directory(project: str, directory: Path) -> bool:
    """Whether a queued pointer names the brief inside this composed directory.

    The decision is read from the pointer, not from the dispatch report: a held
    compose that queues the request leaves a pointer whose node names the brief
    this directory holds, and that pointer launches from the brief once the lane
    admits it. A report whose ``queued`` key is dropped, or a caller that reads
    the report without that key, then loses nothing — the brief is kept for the
    pointer that will read it, and removed only when no queued pointer names it.
    """
    if not project:
        return False
    target = Path(directory)
    for pointer in _list_live_records(project=project, phase="queued"):
        brief = str(node_field(pointer, "brief") or "").strip()
        if brief and Path(brief).parent == target:
            return True
    return False


def _discard_composed_plan_review(
    fields: Mapping[str, Any], report: Mapping[str, Any]
) -> dict[str, Any]:
    """Remove the plan-review run directory a dispatch composed but did not launch.

    A plan-review attempt composes its run directory — the brief, the plan
    snapshot and the sidecar — before the lane admits it, so the caller that
    composed it discards it here once when the dispatch launched nothing, rather
    than a removal copied into each of the dispatch's refusal branches. Only the
    directory this call created is removed: a run directory that already existed
    when the fields were composed leaves the returned report untouched. A
    removal that fails is not swallowed — it is named on the report under
    ``discard_error`` with the path and the error, so a caller can see what was
    left behind. A hold that queued the request keeps the directory: the queued
    pointer names the brief inside it and reads it when the lane admits the run.
    That keep is judged from the pointer — see
    :func:`_queued_pointer_names_directory` — so a report that dropped the
    ``queued`` key does not remove a brief a queued launch will read. A report
    that still carries the ``queued`` key keeps the directory as well, so a
    caller that has not yet been moved off the report shape loses nothing.
    """
    if not fields.get("report_directory_created") or report.get("queued"):
        return dict(report)
    directory = Path(str(fields.get("write_path") or ""))
    if _queued_pointer_names_directory(str(fields.get("project") or ""), directory):
        return dict(report)
    try:
        shutil.rmtree(directory)
    except OSError as exc:
        return {**report, "discard_error": {"path": str(directory), "error": str(exc)}}
    return dict(report)


def _composed_review_options(
    record: Mapping[str, Any],
    *,
    allow_unreconciled_runs: bool,
    reviewed_head: str = "",
) -> dict[str, Any]:
    """The dispatch options a composed review launches under.

    A plan review composes under one node id for every revision of the plan, so
    an earlier review of the same plan is not a previous attempt of this one.
    Marking a plan review's compose ``fresh_review``
    tells ``dispatch()`` to record a first attempt rather than a redispatch. The
    marker rides these options onto the queued record the admission pass replays,
    so a review the lane holds and later launches records a first attempt too. A
    run review keys on the head it read, so it carries no such marker.
    """
    options: dict[str, Any] = {"allow_unreconciled_runs": allow_unreconciled_runs}
    if record.get("subject") == "plan":
        options["fresh_review"] = True
    elif reviewed_head:
        # Admission must cut the same tree the composed review names, even
        # when the primary branch advances while the request is queued.
        options["base"] = reviewed_head
    points = record.get("priority")
    if isinstance(points, int) and not isinstance(points, bool) and points > 0:
        # The points a review was submitted with ride the same options as the
        # other request fields, so the queued record the admission pass replays
        # carries the priority the caller gave it while it waits. A review's
        # prioritised place is read from this field by the queue's ordering.
        options["priority"] = int(points)
    return options


WRITE_GRANTS_HEADING = "Reviewed run's write scope (every grant and its source)"


def _write_grants_block(record: Mapping[str, Any]) -> str:
    """The reviewed run's write scope with each path's grant source, or "".

    A reviewer judges scope discipline against the manifest's orientation
    paths, which are the ones the dispatch wrote. A path the run's own worker
    widened to is not in that record, so without this block a self-grant reads
    to the review as an out-of-scope change. Listing every declared path beside
    the source of its grant lets the review count a self-grant as inside the
    scope it was given.
    """
    from reckon.crew.dispatch_claims import declared_write_grants

    grants = declared_write_grants(record)
    if not grants:
        return ""
    lines = [WRITE_GRANTS_HEADING + ":"]
    for grant in grants:
        reason = f" — {grant['reason']}" if grant["reason"] else ""
        lines.append(f"  {grant['path']} (source: {grant['source']}){reason}")
    if any(grant["source"] == "worker" for grant in grants):
        lines.append(
            "A path whose source is worker is a self-grant: the run's own worker "
            "widened its claim to it and recorded why, so a change there is "
            "inside the run's declared scope."
        )
    return "\n".join(lines)


def _list_write_grants_in_brief(
    record: Mapping[str, Any], fields: Mapping[str, Any]
) -> None:
    """Append the grant list to a run review's composed brief, once.

    The fields composer writes the brief before the dispatch decides whether it
    launches, so the grant list is added on that file here rather than inside
    the composition. A brief already carrying the heading is left alone, so the
    same dispatch composed twice does not grow the text.
    """
    block = _write_grants_block(record)
    if not block:
        return
    brief = str(fields.get("brief") or "").strip()
    if not brief:
        return
    path = Path(brief)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    if WRITE_GRANTS_HEADING in text:
        return
    text = text.rstrip("\n") + "\n\n" + block + "\n"
    try:
        path.write_text(text, encoding="utf-8")
    except OSError:
        return
    if isinstance(fields, dict):
        fields["brief_text"] = text


def _dispatch_composed_review(
    record: Mapping[str, Any],
    fields: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None,
    launcher: Callable[..., Any] | None,
    allow_unreconciled_runs: bool,
    prefer_local: bool,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compose and launch one review under the claim on the head it reads.

    A run's review is dispatched from three surfaces — a session's reflex, the
    station's sweep and a coordinator's command — and every one of them decides
    whether a review is in flight by reading the live pointers. That decision is
    a check followed by an act, so two dispatchers that read before either
    publishes both find nothing and both launch, and the delivered head receives
    two reviews where the endpoint asks for one. The claim taken here is what
    the check cannot be: it is keyed on exactly what a review stands for — the
    reviewed run, the head it read and the review kind — so one dispatcher
    composes and the rest refuse naming it, while a code review and a figure
    review of one head take different claims and do not refuse each other.

    A plan review is left to its own dispatch lock, and a preview launches
    nothing, so neither takes a claim.
    """
    if dry_run or record.get("subject") == "plan":
        return _launch_composed_review(
            record,
            fields,
            config=config,
            launcher=launcher,
            allow_unreconciled_runs=allow_unreconciled_runs,
            prefer_local=prefer_local,
            dry_run=dry_run,
        )
    claim, refusal = _take_review_head_claim(
        record, rubric=str(fields.get("rubric") or "")
    )
    if refusal is not None:
        _discard_composed_run_brief(fields)
        return refusal
    report: dict[str, Any] = {}
    try:
        report = _launch_composed_review(
            record,
            fields,
            config=config,
            launcher=launcher,
            allow_unreconciled_runs=allow_unreconciled_runs,
            prefer_local=prefer_local,
            dry_run=dry_run,
        )
        if claim is not None:
            claim.note(report)
    finally:
        if claim is not None:
            claim.release()
        # A refusal wrote no pointer and no run directory, so the brief the
        # composition wrote must not outlive it. A queued or dispatched report
        # keeps it: the pointer launches from that path.
        if not report.get("dispatched") and not report.get("queued"):
            _discard_composed_run_brief(fields)
    return report


# ── The claim one review of one head is composed under ──────────────────────
#
# The claim is an exclusive create keyed on the pair a review stands for — the
# run it reviews and the head it read — plus the review kind, so the kernel
# decides which dispatcher launches the review and every other dispatcher reads
# the holder's record and refuses naming it. It is released once the review's
# pointer exists, and a holder that dies leaves a record whose pid and start
# time no longer name a process, so a later dispatch moves that claim aside and
# takes the head rather than leaving a killed dispatcher fencing it for ever.

REVIEW_CLAIM_LABEL_PREFIX = "review"

# How long a refused dispatch waits for the holder to publish the review run it
# launched, so the refusal can name it. The holder writes its record at the
# exclusive create and names the review run once its dispatch returns, so this
# bound is the launch it is waiting on.
_REVIEW_CLAIM_READS = 100
_REVIEW_CLAIM_INTERVAL_SECONDS = 0.02


def _review_head_claim_path(project: str, run_id: str, head: str, rubric: str) -> Path:
    """The file whose exclusive creation gates one review of one head.

    The claim sits in the node-dispatch claim directory under a prefix of its
    own, so one sweep of that directory covers a review claim left by a dead
    dispatcher exactly as it covers a node claim left by one.
    """
    from reckon.crew.dispatch_claims import NODE_DISPATCH_CLAIM_DIRECTORY

    kind = rubric or "text"
    identity = f"{project}\x00{run_id}\x00{head}\x00{kind}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{run_id}-{kind}").strip("-")[:52]
    return (
        crew_home()
        / NODE_DISPATCH_CLAIM_DIRECTORY
        / f"{REVIEW_CLAIM_LABEL_PREFIX}-{label or 'head'}-{digest}.json"
    )


def _review_claim_is_abandoned(
    path: Path, holder: Mapping[str, Any], *, now_seconds: float | None = None
) -> bool:
    """Whether a live holder has stopped launching without reviewing the head.

    A holder that dies leaves a pid no process answers, so its claim is moved
    aside on that alone. A holder that lives but ended its dispatch without
    publishing a review names no review run, and its claim is all that is left
    of it: every later dispatch reads a live pid and refuses the head. A claim
    that is still being composed is young, so the claim's own creation clock
    separates the two, and past the bound the dispatcher applies to a launch
    that spawned no worker, a claim naming no review is abandoned. A claim that
    names its review is never abandoned on age: the holder published the review
    it launched, and a later dispatch refuses naming that run.
    """
    from reckon.crew.recovery_liveness import STRANDED_LAUNCH_BOUND_SECONDS

    if str(holder.get("review_run_id") or "").strip():
        return False
    started = parse_utc(str(holder.get("created_at") or ""))
    if started is None:
        try:
            started_seconds = path.stat().st_mtime
        except OSError:
            return False
    else:
        started_seconds = started.timestamp()
    moment = time.time() if now_seconds is None else now_seconds
    return moment - started_seconds > STRANDED_LAUNCH_BOUND_SECONDS


def _review_still_running(review_run_id: str) -> bool:
    """Whether a standing review's run has not reached a terminal phase.

    A dispatch that takes the claim after a predecessor released it is either
    racing a review that is still running — the case the released claim cannot
    see — or following one that has finished, which a caller is entitled to
    re-review. A pointer that is gone names no running review, so a promoted or
    abandoned one does not hold the head.
    """
    try:
        pointer = read_pointer(review_run_id)
    except (CrewError, OSError):
        return False
    return str(pointer.get("phase") or "") not in _TERMINAL_RUN_PHASES


def _fresh_review_record(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """The reviewed run's pointer as it stands now, or ``record`` if unreadable."""
    try:
        fresh = read_pointer(str(record.get("run_id") or ""))
    except (CrewError, OSError):
        return record
    return fresh or record


def _review_head_claim_refusal(
    record: Mapping[str, Any],
    *,
    head: str,
    rubric: str,
    winner: str,
    claim_path: Path,
    holder: Mapping[str, Any],
) -> dict[str, Any]:
    """The refusal a dispatch answers when another dispatcher owns the head."""
    run_id = str(record.get("run_id") or "")
    kind = "figure review" if rubric == review_module.FIGURE_REVIEW_RUBRIC else "review"
    at_head = f" at head {head[:12]}" if head else ""
    if winner:
        reason = (
            f"a {kind} of run {run_id!r}{at_head} is already in flight as run "
            f"{winner!r}, so this dispatch was refused and the head receives "
            f"one review"
        )
    else:
        reason = (
            f"a {kind} of run {run_id!r}{at_head} is being composed by another "
            f"dispatcher (pid {holder.get('pid') or 'unknown'}), so this "
            f"dispatch was refused and the head receives one review"
        )
    return {
        "run_id": run_id,
        "dispatched": False,
        "refused": True,
        "review_run_id": winner or None,
        "reason": reason,
        "review_head_claim": str(claim_path),
    }


def _await_named_winner(
    record: Mapping[str, Any],
    *,
    head: str,
    rubric: str,
    claim_path: Path,
    holder: Mapping[str, Any],
) -> dict[str, Any]:
    """Name the review the claim's holder launched, waiting briefly for it.

    The holder names its review run on the claim once its dispatch returns, and
    publishes the review's own pointer before that. Either read names it; the
    wait is bounded because a refusal that named only the holder's pid would
    leave a coordinator unable to tell which review won.
    """
    from reckon.crew.dispatch_claims import _read_node_dispatch_claim

    for _attempt in range(_REVIEW_CLAIM_READS):
        named = str(_read_node_dispatch_claim(claim_path).get("review_run_id") or "")
        if named:
            return _review_head_claim_refusal(
                record,
                head=head,
                rubric=rubric,
                winner=named,
                claim_path=claim_path,
                holder=holder,
            )
        standing = _review_in_flight(
            _fresh_review_record(record), rubric=rubric or None
        )
        if standing:
            return _review_head_claim_refusal(
                record,
                head=head,
                rubric=rubric,
                winner=standing,
                claim_path=claim_path,
                holder=holder,
            )
        time.sleep(_REVIEW_CLAIM_INTERVAL_SECONDS)
    return _review_head_claim_refusal(
        record,
        head=head,
        rubric=rubric,
        winner="",
        claim_path=claim_path,
        holder=holder,
    )


class _ReviewHeadClaim:
    """The held exclusive claim over one review of one delivered head."""

    def __init__(self, path: Path, record: Mapping[str, Any]) -> None:
        self.path = path
        self.record = dict(record)

    def note(self, report: Mapping[str, Any] | None) -> None:
        """Name the review run this claim launched, so a refusal can name it."""
        review_run_id = str((report or {}).get("review_run_id") or "")
        if not report or not report.get("dispatched") or not review_run_id:
            return
        updated = {
            **self.record,
            "review_run_id": review_run_id,
            "status": str(report.get("status") or "dispatched"),
        }
        from reckon._store import write_json_atomically

        try:
            write_json_atomically(self.path, updated, mode=0o644)
        except OSError:
            # A refusal that cannot name the review still names its holder, so a
            # failed note degrades the refusal rather than the claim.
            return

    def release(self) -> None:
        """Give the head up, so a later dispatch may review it."""
        self.path.unlink(missing_ok=True)


def _take_review_head_claim(
    record: Mapping[str, Any], *, rubric: str
) -> tuple[_ReviewHeadClaim | None, dict[str, Any] | None]:
    """Take the one claim that lets a dispatch compose this head's review.

    A dispatch that loses the exclusive create reads the holder's record and
    refuses naming the review it launched. A holder whose process is gone, or
    whose pid now names another process, no longer owns the head, and its claim
    is moved aside so one dead dispatcher cannot fence the run for ever; a claim
    that names no holder at all gets a short grace period for its writer's
    record to land before it is reclaimed. A holder that lives but ended its
    dispatch without naming a review leaves a claim whose pid stays alive, so a
    claim naming no review that is older than the launch bound is abandoned and
    the next dispatch takes the head; a claim inside its launch, or one naming
    the review it launched, is honoured as before.
    """
    head, project = _review_query_fields(record)
    run_id = str(record.get("run_id") or "")
    if not run_id or not project:
        # Nothing to key a claim on: the rest of the dispatch answers why.
        return None, None
    from reckon.crew.dispatch_claims import (
        _NODE_CLAIM_ATTEMPTS,
        _claim_holder_is_alive,
        _empty_claim_is_stale,
        _process_start_time,
        _read_node_dispatch_claim,
        _reclaim_stale_node_dispatch_claim,
    )

    path = _review_head_claim_path(project, run_id, head, rubric)
    path.parent.mkdir(parents=True, exist_ok=True)
    holder_record = {
        "run_id": run_id,
        "project": project,
        "head": head,
        "rubric": rubric,
        "review_run_id": None,
        "pid": os.getpid(),
        "process_start_time": _process_start_time(os.getpid()),
        "created_at": _utc_now(),
    }
    for _attempt in range(_NODE_CLAIM_ATTEMPTS):
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            holder = _read_node_dispatch_claim(path)
            if (
                _claim_holder_is_alive(holder)
                and not _empty_claim_is_stale(path, holder)
                and not _review_claim_is_abandoned(path, holder)
            ):
                return None, _await_named_winner(
                    record, head=head, rubric=rubric, claim_path=path, holder=holder
                )
            # Another dispatch may have reclaimed and republished between the
            # read and the move; moving that claim aside would leave two owners,
            # so this dispatch re-reads rather than displacing a claim it did
            # not judge stale.
            if _read_node_dispatch_claim(path) != holder:
                continue
            _reclaim_stale_node_dispatch_claim(path, holder)
            continue
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(holder_record, handle)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        # A predecessor may have published its review and released between this
        # dispatch's read and its exclusive create, so the new holder asks once
        # whether a review is still running for the pair before it composes a
        # second one. A review that has reached a terminal phase is not
        # running: a later dispatch is entitled to compose a re-review of a
        # head whose review finished, which is how a run is reviewed again
        # after a repair.
        standing = _review_in_flight(
            _fresh_review_record(record), rubric=rubric or None
        )
        if standing and _review_still_running(standing):
            path.unlink(missing_ok=True)
            return None, _review_head_claim_refusal(
                record,
                head=head,
                rubric=rubric,
                winner=standing,
                claim_path=path,
                holder=holder_record,
            )
        return _ReviewHeadClaim(path, holder_record), None
    return None, _review_head_claim_refusal(
        record,
        head=head,
        rubric=rubric,
        winner="",
        claim_path=path,
        holder={"pid": "another dispatcher"},
    )


def _review_delivery_fields(
    fields: Mapping[str, Any], reviewer_id: str
) -> dict[str, Any]:
    """Declare record delivery in the reviewing run before dispatch admission."""
    directory = review_module.run_review_record_directory(runs.run_dir(reviewer_id))
    paths = [
        str(directory / Path(str(path)).name)
        for path in fields.get("write_paths") or ()
    ]
    return {
        **fields,
        "receipt_run_id": reviewer_id,
        "write_path": paths[0] if paths else str(fields.get("write_path") or ""),
        "write_paths": paths,
    }


def _launch_composed_review(
    record: Mapping[str, Any],
    fields: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None,
    launcher: Callable[..., Any] | None,
    allow_unreconciled_runs: bool,
    prefer_local: bool,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Launch either review subject from the shared fields and dispatch path."""
    run_id = str(record.get("run_id") or "")
    dispatch_subject = record if record.get("subject") == "plan" else run_id
    if record.get("subject") != "plan":
        reviewer_id = runs.new_run_id(
            str(fields.get("node_id") or f"review-of-{run_id}")
        )
        fields = _review_delivery_fields(fields, reviewer_id)
        if not dry_run:
            from reckon.crew.stage_receipts import record_stage

            record_stage(run_id, "review_requested", attempt=reviewer_id)
    if record.get("subject") != "plan":
        _list_write_grants_in_brief(record, fields)
    rubric = str(fields.get("rubric") or "")
    profile = rubric if rubric == review_module.FIGURE_REVIEW_RUBRIC else None

    def record_dispatch(**values: Any) -> None:
        _record_review_dispatch(dispatch_subject, rubric=rubric or None, **values)

    project = fields["project"]
    repo = str(record.get("repo") or "")
    if not project or not repo:
        reason = "the run records no project or repository to dispatch against"
        record_dispatch(
            status="refused",
            reason=reason,
            reviewed_head=fields["head"],
        )
        return {"run_id": run_id, "dispatched": False, "reason": reason}

    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    from reckon.crew.dispatch import BudgetHold, LaneHeld, LanePaused, RosterFull
    from reckon.crew.node import TaskNode

    resolved = _resolved_review_config(project, config)
    if (record.get("subject") != "plan" or record.get("local")) and not profile:
        try:
            from reckon import flight

            resolved = flight.select_local_backend(resolved)
        except Exception as exc:  # noqa: BLE001 - the configured lane is the reason
            reason = f"the local lane is unavailable: {exc}"
            record_dispatch(
                status="awaiting-lane",
                reason=reason,
                reviewed_head=fields["head"],
            )
            return {
                "run_id": run_id,
                "dispatched": False,
                "awaiting_lane": True,
                "reason": reason,
            }

    node = TaskNode(
        id=fields["node_id"],
        goal=fields["goal"],
        plan=fields["plan"],
        section=fields["section"],
        brief=str(fields.get("brief") or ""),
        role="review",
        spec_level="exact",
        done_when=fields["done_when"],
        write_paths=list(fields["write_paths"]),
        time_budget=fields["time_budget"],
        images=list(fields.get("images") or ()),
    )
    lane_asks: list[Mapping[str, Any]] | None = None
    if record.get("subject") == "plan":
        lane = _composed_review_lane(project, record, resolved)
        if lane is None:
            reason = _no_lane_reason(
                run_id, resolved, kind="review", session=fields["session"]
            )
            record_dispatch(
                status="awaiting-lane",
                reason=reason,
                reviewed_head=fields["head"],
            )
            return {
                "run_id": run_id,
                "dispatched": False,
                "awaiting_lane": True,
                "reason": reason,
            }
        on_local_lane = "--local" in lane
        backend = lane[-1] if lane else str(resolved.get("default_backend") or "")
    else:
        # The continuous reflex can try another eligible lane after one drops a
        # review. Recovery's explicit sweep stays on the local lane unless the
        # reviewed node declared another, and waits if that lane is unavailable.
        local_lane = str(resolved.get("local_backend") or "").strip()
        owning_lane = str(record.get("backend") or "").strip()
        if prefer_local:
            declared_node = record.get("node") or {}
            declaration = declared_node.get("lane_declaration") or {}
            owning_lane = str(declaration.get("backend") or "").strip()
        previous_lane = _failed_review_backend(record, rubric=rubric or None)
        reroute = _reroute_held_review(
            record,
            node=node,
            fields=fields,
            config=resolved,
            project=project,
            repo=repo,
            owning_backend=owning_lane,
            profile=profile,
            rubric=rubric or None,
        )
        if reroute is not None and not reroute.get("backend"):
            # The answer with the refusing lane left out held the review. It is
            # reported as it stands rather than stepped over: a retry that
            # overrode Jev would be the same deterministic composition this
            # question exists to replace.
            reason = str(reroute["reason"])
            refusing = str(reroute.get("refusing_lane") or "")
            record_dispatch(
                status="awaiting-lane",
                reason=reason,
                backend=refusing,
                reviewed_head=fields["head"],
                asks=reroute.get("asks"),
            )
            return {
                "run_id": run_id,
                "dispatched": False,
                "awaiting_lane": True,
                "backend": refusing,
                "reason": reason,
                "asks": reroute.get("asks"),
            }
        if reroute is not None:
            backend = str(reroute["backend"])
            on_local_lane = backend == local_lane
            lane_asks = reroute.get("asks")
        else:
            candidates = [
                name
                for name in _review_lane_candidates(
                    resolved,
                    owning_backend=owning_lane,
                    session=fields["session"],
                    profile=profile,
                )
                if name != previous_lane
                and (profile or not prefer_local or name == (owning_lane or local_lane))
            ]
            if not candidates:
                reason = _no_lane_reason(
                    run_id,
                    resolved,
                    owning_backend=owning_lane,
                    kind="review",
                    previous_lane=previous_lane,
                    session=fields["session"],
                    profile=profile,
                )
                record_dispatch(
                    status="awaiting-lane",
                    reason=reason,
                    backend=previous_lane,
                    reviewed_head=fields["head"],
                )
                return {
                    "run_id": run_id,
                    "dispatched": False,
                    "awaiting_lane": True,
                    "backend": previous_lane,
                    "reason": reason,
                }
            backend = candidates[0]
            on_local_lane = backend == local_lane

    # The review leaves the composed lane to Jev as freely as a coordinator's
    # --backend does: a lane named with no model offers its own models, and the
    # one the pick names is applied to the resolution the launch reads. The lane
    # itself is unchanged, and a lane declaring no choice, a local review and a
    # flight not routing through the picker all ask nothing.
    review_lane_selection: dict[str, Any] | None = None
    if backend and not on_local_lane:
        from reckon.crew.dispatch_picker import (
            build_picker_inputs,
            lane_model_selection,
            lane_names_a_choice,
            resolve_picker_authority,
        )

        if lane_names_a_choice(resolved, backend):
            review_repo = Path(repo)
            (
                review_records,
                review_verdicts,
                review_budget,
                review_input_errors,
            ) = build_picker_inputs(
                project, resolved, review_repo, session=fields["session"]
            )
            review_authority, review_authority_error = resolve_picker_authority(
                project, review_repo
            )
            resolved, review_lane_selection = lane_model_selection(
                node=node,
                config=resolved,
                backend=backend,
                project=project,
                repo=review_repo,
                session=fields["session"],
                records=review_records,
                verdict_inputs=review_verdicts,
                budget_snapshot=review_budget,
                input_errors=review_input_errors,
                authority=review_authority,
                authority_error=review_authority_error,
            )

    # A later review of the same run names the record path an earlier review
    # declared, so a finished review whose own run has not ended yet would
    # refuse the dispatch its successor exists to make. A dry run promises to
    # write nothing, so it reports the claim it would meet rather than ending
    # the run underneath it.
    released_reviews = (
        []
        if dry_run
        else _release_delivered_review_claim(record, fields, config=resolved)
    )

    if dry_run:
        # The plan review's brief is composed rather than given, so a preview
        # holds its text while a dispatch writes it. The resolver reads the
        # brief to digest it, so the composed text is staged into a scratch
        # copy for that read and removed with the call: the preview reaches the
        # verdict a real dispatch reaches, the digest is over the bytes the
        # real brief would carry, and the report root is left untouched. The
        # staged path is never the path the preview reports.
        staged_brief: tempfile.TemporaryDirectory[str] | None = None
        if record.get("subject") == "plan" and fields.get("brief_text"):
            staged_brief = tempfile.TemporaryDirectory(prefix="plan-review-preview-")
            staged_path = Path(staged_brief.name) / "brief.md"
            staged_path.write_text(str(fields["brief_text"]), encoding="utf-8")
            node.brief = str(staged_path)
        try:
            resolution = dispatch_module.plan_dispatch(
                run_id=str(fields.get("receipt_run_id") or "") or None,
                node=node,
                config=resolved,
                project=project,
                repo=repo,
                session=fields["session"],
                base=str(fields.get("head") or "HEAD")
                if record.get("subject") != "plan"
                else "HEAD",
                local=on_local_lane,
                backend_override=backend or None,
                route="deterministic",
            )
        finally:
            if staged_brief is not None:
                node.brief = str(fields.get("brief") or "")
                staged_brief.cleanup()
        return {
            "dispatched": False,
            "dry_run": True,
            "refused": not resolution.validation.ok,
            **resolution.as_dict(),
            "argv": _review_dispatch_tokens(
                fields,
                lane
                if record.get("subject") == "plan"
                else ["--local"]
                if on_local_lane
                else ["--backend", backend],
            ),
        }
    try:
        if record.get("subject") != "plan":
            from reckon.crew.node import ScopeConflict, claim_disposition

            # The supervisor publishes by subject and head, so a live claim on
            # those names still holds even when delivery directories differ.
            published = {
                Path(path).name: path
                for path in fields["write_paths"]
                if Path(path).parent.name == review_module.RUN_REVIEW_RECORD_DIRNAME
                and Path(path).name.startswith(f"{run_id}.")
            }
            for pointer in list_live(project=project):
                peer = pointer.get("node") or {}
                for declared in peer.get("write_paths") or ():
                    path = Path(str(declared))
                    if (
                        path.parent.name == review_module.RUN_REVIEW_RECORD_DIRNAME
                        and path.name in published
                        and claim_disposition(pointer).binding
                    ):
                        raise ScopeConflict(
                            run_id=str(pointer.get("run_id") or ""),
                            node_id=str(peer.get("id") or ""),
                            candidate_path=published[path.name],
                            claimed_path=str(declared),
                        )
        launched = dispatch_module.dispatch(
            run_id=str(fields.get("receipt_run_id") or "") or None,
            node=node,
            project=project,
            repo=repo,
            config=resolved,
            session=fields["session"],
            base=str(fields.get("head") or "HEAD")
            if record.get("subject") != "plan"
            else "HEAD",
            launcher=launcher,
            watch_required=True,
            local=on_local_lane,
            backend_override=backend
            if record.get("subject") == "plan" or not on_local_lane
            else None,
            # A run review's lane is the one the reflex followed the reviewed
            # run onto, so the route it hands dispatch is recorded as such: the
            # admission pass may rebind it onto the local lane when that lane is
            # held. A plan review's lane comes from the project's review
            # configuration rather than from a run, and a lane a coordinator
            # named is recorded by dispatch's own default.
            lane_origin=dispatch_module.REVIEW_FOLLOWS_RUN_ORIGIN
            if record.get("subject") != "plan"
            # A review whose only eligible lane was local already is local, and
            # nothing is rebinding it.
            and not on_local_lane
            else "",
            unreconciled_override=allow_unreconciled_runs,
            route="deterministic",
            picker_selection=review_lane_selection,
            # A review held by the lane is recorded as a queued request and
            # relaunched later by the admission pass, which rebuilds the
            # unreconciled waiver from these options. Passing the waiver here
            # alone would be lost with the request: the relaunch would then
            # refuse the review for the very run it exists to reconcile.
            dispatch_options=_composed_review_options(
                record,
                allow_unreconciled_runs=allow_unreconciled_runs,
                reviewed_head=str(fields.get("head") or ""),
            ),
        )
    except BudgetHold as exc:
        reason = f"the {backend} lane is unavailable: {exc}"
        record_dispatch(
            status="awaiting-lane",
            reason=reason,
            backend=backend,
            reviewed_head=fields["head"],
        )
        return {
            "run_id": run_id,
            "dispatched": False,
            "awaiting_lane": True,
            "backend": backend,
            "lane": getattr(exc, "verdict", None),
            "reason": reason,
        }
    except LanePaused as exc:
        # The lane's own gate says paused, or cannot be answered: the reflex
        # launches nothing and reports the gate it read. It is not a refusal —
        # the run is still owed a review, and the reflex re-fires once the gate
        # opens — so the report carries the lane-paused error and the reason
        # rather than reading as a run that no longer owes one.
        gate = dict(exc.gate)
        reason = (
            str(gate.get("detail") or "").strip()
            or str(gate.get("reason") or "").strip()
            or f"the {backend} lane gate is {gate.get('state')!r}"
        )
        record_dispatch(
            status="lane-paused",
            reason=reason,
            backend=backend,
            reviewed_head=fields["head"],
        )
        report = {
            "run_id": run_id,
            "dispatched": False,
            "error": "lane-paused",
            "backend": backend,
            "lane_gate": gate,
            "reason": reason,
        }
        # A router hold on the local lane queues the request: the queued pointer
        # launches later from the brief in the composed run directory, so the
        # report names the queued run and the caller keeps that directory. The
        # dispatch normally carries that pointer on the exception. A hold that
        # reaches here without one must still leave the review queued rather
        # than merely held: the run it reviews waits for a slot, not for this
        # reflex to fire again. A shut gate is the other half of the split —
        # LanePaused without LaneHeld — and queues nothing.
        queued = getattr(exc, "queued", None)
        if not queued and on_local_lane and isinstance(exc, LaneHeld):
            try:
                queued = _queue_router_held_review(
                    record,
                    node=node,
                    fields=fields,
                    config=resolved,
                    backend=backend,
                    gate=gate,
                    allow_unreconciled_runs=allow_unreconciled_runs,
                )
            except (CrewError, OSError) as exc2:
                # The reflex is a sweep: an automatic caller walks the
                # delivered records with no handler around it, so a refused or
                # failed queue write must be reported here rather than ending
                # the project's whole review pass.
                reason = f"the held review could not be queued: {exc2}"
                record_dispatch(
                    status="lane-paused",
                    reason=reason,
                    backend=backend,
                    reviewed_head=fields["head"],
                )
                report["reason"] = reason
                return report
        if queued:
            report["queued"] = dict(queued)
        return report
    except RosterFull as exc:
        # The placement reservation's roster is at its cap: every seat the
        # allocation was sized for is held by a resident worker, so no worker
        # for this review can be placed right now. A seat is freed when one of
        # those workers ends, which is what the queued request waits for — the
        # review is written as a queued request and launches from the brief its
        # composed directory already holds, rather than being refused and
        # costing the run it reviews the review it is owed.
        gate = {
            "detail": str(exc),
            "reason": (
                "the placement reservation's roster is full "
                f"({exc.occupancy}/{exc.limit})"
            ),
        }
        try:
            queued = _queue_router_held_review(
                record,
                node=node,
                fields=fields,
                config=resolved,
                backend=backend,
                gate=gate,
                allow_unreconciled_runs=allow_unreconciled_runs,
            )
        except (CrewError, OSError) as exc2:
            # The reflex is a sweep: a refused or failed queue write is
            # reported here rather than ending the project's whole review pass.
            reason = f"the roster-full review could not be queued: {exc2}"
            record_dispatch(
                status="refused",
                reason=reason,
                backend=backend,
                reviewed_head=fields["head"],
            )
            return {
                "run_id": run_id,
                "dispatched": False,
                "refused": True,
                "backend": backend,
                "reason": reason,
            }
        reason = str(gate["reason"])
        record_dispatch(
            status="roster-full",
            reason=reason,
            backend=backend,
            reviewed_head=fields["head"],
        )
        return {
            "run_id": run_id,
            "dispatched": False,
            "backend": backend,
            "error": "lane-paused",
            "lane_gate": gate,
            "queued": dict(queued or {}),
            "reason": reason,
        }
    except CrewError as exc:
        # A review's reflex runs inside the producer's sweep, so a project with
        # no producer has no sweep: the launch is refused for exactly that, and
        # a refusal would leave the composed brief dark — composed on disk with
        # no pointer any reader lists. It is written as the queue's own request
        # instead, which the admission pass launches once a producer is back and
        # which the reviewed run's obligation row reads as queued meanwhile.
        if isinstance(exc, WatcherRequired) and not exc.watch.get("watcher_live"):
            queued = _queue_review_without_producer(
                record,
                node=node,
                fields=fields,
                config=resolved,
                allow_unreconciled_runs=allow_unreconciled_runs,
                remedy=str(exc.watch.get("ensure_line") or ""),
            )
            record_dispatch(
                status="queued",
                reason=queued["reason"],
                review_run_id=queued["run_id"],
                backend=backend,
                reviewed_head=fields["head"],
            )
            return {
                "run_id": run_id,
                "dispatched": False,
                "queued": queued,
                "review_run_id": queued["run_id"],
                "backend": backend,
                "reason": queued["reason"],
            }
        # Scope, member, follower, context-fit, plan visibility and competence
        # refusals all arrive here. The automatic path must not be the one place
        # they are skipped, so the refusal is recorded and reported rather than
        # caught and shrugged off.
        claim = _claim_the_refusal_names(exc)
        record_dispatch(
            status="refused",
            reason=str(exc),
            backend=backend,
            reviewed_head=fields["head"],
            claim=claim,
        )
        report = {
            "run_id": run_id,
            "dispatched": False,
            "refused": True,
            "backend": backend,
            "reason": str(exc),
        }
        # The composition this pass paid for is remembered against the inputs
        # it read, so the next sweep over a run nothing has moved is answered
        # from here rather than by composing the same refusal again. The
        # refusal is recorded on the pointer first, because the pointer's own
        # identity is one of those inputs.
        _remember_composed_refusal(record, report, claim=claim, config=resolved)
        return report

    review_run_id = str(launched.get("run_id") or "")
    record_re_review_prediction(record, fields, review_run_id)
    record_dispatch(
        status="dispatched",
        reason=f"the review dispatched automatically as run {review_run_id}",
        review_run_id=review_run_id,
        backend=backend,
        reviewed_head=fields["head"],
        asks=lane_asks,
    )
    return {
        "run_id": run_id,
        "dispatched": True,
        "backend": backend,
        "review_run_id": review_run_id,
        "scope": fields.get("scope"),
        "review_tier": fields.get("review_tier"),
        "reason": f"dispatched the composed review as run {review_run_id}",
        **({"released_reviews": released_reviews} if released_reviews else {}),
        **({"dispatch": launched} if record.get("subject") == "plan" else {}),
    }


# ── The request, the launch, and the wait between them ─────────────────────
# A delivered run cannot land until it is reviewed, and the request that starts
# the review is made by the crew rather than by its coordinator. Two latencies
# decide how long that takes, and reading them as one figure is what left the
# cause of a slow review unestablished: the request can be late, or it can be
# made on time and then wait for a lane, a member or a budget. The receipts name
# a distinct instant for each stage, so the census below reports the delivery to
# request interval and the request to launch interval apart, and names every
# delivered run whose request was never made with the reason its own record
# gives. Its report is the figure this section's measure is judged on.
#
# The obligation is stated against the same clock a person reads: a delivered
# run with no request after this long is no longer a reflex about to fire but a
# request nothing is going to make.
REVIEW_REQUEST_DEADLINE_SECONDS = 600

# The window a request is meant to land inside. A request that takes longer is
# not a failure — the review still starts — but it is a delay the report names,
# because a median inside the window and one request a quarter of an hour late
# are compatible, and the quantiles alone let a reader conclude otherwise.
REVIEW_REQUEST_WINDOW_SECONDS = 120


def _stage_percentile(values: Sequence[float], quantile: float) -> float | None:
    """A quantile of the stage sample, read by the profile's own rule.

    The percentile the census quotes is the run-time profile's — the module that
    already owns how this repository reads a distribution over stage samples —
    so a change there reaches the census instead of leaving a second convention
    to drift beside it. Imported here rather than at module scope because the
    profile reaches the dispatcher, which imports this module while it loads.
    """
    from reckon.crew import run_time_profile

    return run_time_profile._percentile(values, quantile)


def review_stage_instants(run_id: str) -> dict[str, str | None]:
    """The first instant of each handoff the receipts hold for one run.

    The first instant wins: a retried stage leaves a second receipt, and the
    request this census measures is the one the run was first asked for. A
    receipt the journal could not read is a gap, so its stage stays ``None``
    rather than becoming a zero-length interval.
    """
    from reckon.crew import stage_receipts

    instants: dict[str, str | None] = {
        "delivered_at": None,
        "requested_at": None,
        "launched_at": None,
        "started_at": None,
    }
    wanted = {
        "delivery_recorded": "delivered_at",
        "review_requested": "requested_at",
        "review_admitted": "launched_at",
        "review_started": "started_at",
    }
    for row in stage_receipts.read_receipts(run_id):
        field = wanted.get(str(row.get("stage") or ""))
        if field is None or row.get("at") is None or instants[field] is not None:
            continue
        instants[field] = str(row["at"])
    return instants


def _lag_seconds(left: str | None, right: str | None) -> float | None:
    """The interval between two stored instants, or ``None`` when it is unknown.

    Unknown covers three readings, and none of them is a duration: either
    instant missing, and a right-hand instant earlier than its left-hand one.
    A receipted request that precedes its delivery is out of order, not a
    zero-length interval, and reporting it as zero is the same claim the census
    refuses to make about a delivery it never saw.
    """
    start = parse_utc(left)
    end = parse_utc(right)
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds()


def _request_evidenced(record: Mapping[str, Any] | None) -> bool:
    """Whether the run's own record says a review was already asked for.

    The receipt is the instant of the request; the pointer's recorded dispatch is
    the fact of it. A run dispatched before the receipts existed has a request
    with no instant for it, so the census reports that gap apart from the
    obligation, which claims no request was made at all.
    """
    if not isinstance(record, Mapping):
        return False
    recorded = record.get(REVIEW_DISPATCH_FIELD)
    if not isinstance(recorded, Mapping):
        return False
    return str(recorded.get("status") or "") in {"dispatched", "withdrawn"}


def _is_review_subject(run_id: str, record: Mapping[str, Any] | None) -> bool:
    """Whether this run is itself a review, which owes no review of its own.

    The pointer answers when it is live; a run whose pointer is gone is read
    from its id, which carries the node id the dispatch gave it.
    """
    if any(
        f"-{prefix}" in run_id
        for prefix in (REVIEW_NODE_PREFIX, PLAN_REVIEW_NODE_PREFIX)
    ):
        return True
    if isinstance(record, Mapping) and record:
        try:
            return _is_review_run(record)
        except (CrewError, OSError, ValueError):
            return False
    return False


def _delivery_in_flight(record: Mapping[str, Any] | None) -> bool:
    """Whether a live attempt is still working this run's delivery.

    A delivered run whose review is withheld because its resumed attempt is
    still working is not a sweep failure: nothing is wrong with it, and the row
    would send a coordinator to inspect a run that is simply unfinished. The
    attempt's own exit receipt is the proof it ended — the immutable account of
    one attempt, unlike a phase word a writer can restore onto a live pointer —
    so an ended attempt is never read as in flight. With no ending receipt the
    worker is asked: a process the table proves gone is not working; a live one
    is; and where the table cannot say, the run's own stream answers whether a
    turn is still being produced.

    The reading is scoped to a resumed attempt, which is the case a review is
    withheld for the run's own repair. A delivered run of any other attempt
    kind is judged by the ordinary obligations, so a run nobody is working on
    is still reported.
    """
    if not isinstance(record, Mapping) or not record:
        return False
    if str(record.get("attempt_kind") or "") != "resume":
        return False
    if record.get("attempt") is None:
        # A resumed pointer that records no attempt number cannot be ordered
        # against an exit receipt, so nothing proves the attempt has ended.
        return True
    from reckon.crew.dispatch_launch import _attempt_ending_receipt
    from reckon.crew.process_liveness import turn_in_progress

    if _attempt_ending_receipt(record, record):
        return False
    alive = runs.record_process_alive(record)
    if alive is False:
        return turn_in_progress(record)
    return True


#: How the write-time scope audit's finding begins. A run held for its scope
#: carries the offending paths and the widen command in the finding, so a reader
#: can tell that hold from one the run is held for on another ground.
SCOPE_HOLD_DETAIL_PREFIX = "committed path outside declared scope:"


def _scope_hold_detail(record: Mapping[str, Any] | None) -> str:
    """The scope finding a delivered run is held for, or ``""`` for any other run.

    The write-time audit writes its verdict onto the run's own pointer: the
    orientation check records every finding, and the pointer's detail carries
    the finding while the run is blocked for it. A run the audit held therefore
    carries the offending paths and the command that widens its declaration in
    its own record, and a duty that reports the absent review names that cause
    rather than leaving a coordinator to infer it from the run's phase.
    """
    if not isinstance(record, Mapping) or not record:
        return ""
    orientation = record.get("orientation_check")
    if isinstance(orientation, Mapping) and orientation.get("matched") is False:
        detail = str(orientation.get("detail") or "")
        if detail.startswith(SCOPE_HOLD_DETAIL_PREFIX):
            return detail
    detail = str(record.get("detail") or "")
    if str(record.get("phase") or "") == "blocked" and detail.startswith(
        SCOPE_HOLD_DETAIL_PREFIX
    ):
        return detail
    return ""


def _unrequested_reason(record: Mapping[str, Any] | None, *, session: str) -> str:
    """Why a delivered run's review was never requested, from its own record.

    Three readings, in the order that keeps the reason closest to the evidence:
    the reflex's own recorded dispatch, the refusal its dispatch rule would
    return now, and finally the liveness of the session that owes the request.
    A delivered run whose session has no armed follower is the case that leaves
    the request unmade with nothing recorded at all, because no sweep ever
    reached the run to refuse it.

    A run the write-time audit held for its scope is reported first, because its
    finding is the cause the other readings only restate: the run's record names
    the paths the declaration does not carry and the command that widens it, and
    a reader of the duty acts on that instead of looking for a request that
    cannot be made until the scope moves.
    """
    if not isinstance(record, Mapping) or not record:
        return (
            "the run has no live pointer, so no sweep reaches it to ask for its review"
        )
    # A run the write-time audit held for its scope is held out of review by
    # that finding rather than by an absent request. Naming it is what tells a
    # coordinator which paths hold the run and how to widen the declaration; the
    # generic reasons below say none of that.
    scope_detail = _scope_hold_detail(record)
    if scope_detail:
        return f"the run is held for its write scope: {scope_detail}"
    recorded = record.get(REVIEW_DISPATCH_FIELD)
    if isinstance(recorded, Mapping) and str(recorded.get("reason") or ""):
        return (
            f"the review reflex recorded {recorded.get('status') or 'no dispatch'}: "
            f"{recorded['reason']}"
        )
    try:
        refusal = review_dispatch_refusal(record)
    except (CrewError, OSError, ValueError) as exc:
        refusal = {"reason": f"the run's dispatch rule could not be read: {exc}"}
    if isinstance(refusal, Mapping) and str(refusal.get("reason") or ""):
        return str(refusal["reason"])
    project = str(record.get("project") or "")
    if session and project:
        try:
            state = runs.follower_state(project, session)
        except (OSError, ValueError, CrewError):
            state = {}
        if not state.get("live"):
            return (
                f"no armed follower serves session {session!r}, so no sweep "
                "requests this run's review"
            )
    return (
        "no sweep has requested this run's review and the run records no "
        "dispatch to explain why"
    )


def review_request_census(
    run_ids: Sequence[str],
    *,
    now: datetime | None = None,
    deadline_seconds: int = REVIEW_REQUEST_DEADLINE_SECONDS,
    window_seconds: int = REVIEW_REQUEST_WINDOW_SECONDS,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Report the delivery, request and launch instants of delivered runs.

    ``rows`` carries one entry per delivered run with both intervals, so a late
    request and a slow launch are told apart by the reader rather than inferred
    from a total. ``late_requests`` names every run whose request took longer
    than ``window_seconds``, because a median inside the window and a request a
    quarter of an hour late are compatible, and the quantiles alone let a reader
    conclude otherwise. ``obligations`` carries every delivered run with no
    request after ``deadline_seconds``, each with the reason its own record
    gives. ``in_flight`` carries the delivered runs whose absent request is
    withheld because a live attempt is still working them, so they raise no
    duty. A run whose delivery was never recorded is not in any of the lists:
    nothing is known about it, and a zero-length interval would be a claim the
    receipts do not support.
    """
    moment = now if now is not None else datetime.now(tz=UTC)
    live = {
        str(pointer.get("run_id") or ""): pointer
        for pointer in (pointers if pointers is not None else list_live())
    }
    rows: list[dict[str, Any]] = []
    obligations: list[dict[str, Any]] = []
    in_flight: list[dict[str, Any]] = []
    request_lags: list[float] = []
    launch_lags: list[float] = []
    unrecorded: list[dict[str, Any]] = []
    late: list[dict[str, Any]] = []
    for run_id in run_ids:
        # A review is never asked for a review of itself, so a review run is not
        # a delivered run that owes a request. Without this a census of the fleet
        # would report every reviewer as an unrequested delivery, which is an
        # absence of requests where no request is due.
        if _is_review_subject(run_id, live.get(run_id)):
            continue
        instants = review_stage_instants(run_id)
        delivered_at = instants["delivered_at"]
        if not delivered_at:
            continue
        request_lag = _lag_seconds(delivered_at, instants["requested_at"])
        launch_lag = _lag_seconds(instants["requested_at"], instants["launched_at"])
        row = {
            "run_id": run_id,
            "delivered_at": delivered_at,
            "requested_at": instants["requested_at"],
            "launched_at": instants["launched_at"],
            "started_at": instants["started_at"],
            "request_lag_seconds": request_lag,
            "launch_lag_seconds": launch_lag,
        }
        rows.append(row)
        if request_lag is None and instants["requested_at"]:
            # A request receipted before the delivery it belongs to is out of
            # order, which is an interval nobody can quote rather than a request
            # nobody made: it is counted with the unrecorded requests so the
            # obligation list stays a statement about requests that are absent.
            unrecorded.append(
                {
                    "run_id": run_id,
                    "delivered_at": delivered_at,
                    "status": "out-of-order",
                    "review_run_id": None,
                }
            )
            continue
        if request_lag is None:
            age = _lag_seconds(delivered_at, moment.isoformat())
            age = int(age) if age is not None else 0
            record = live.get(run_id)
            if _request_evidenced(record):
                # The receipt is the instant, and the pointer's own record is the
                # evidence. A run dispatched before the receipts existed has a
                # request and no instant for it, which is a gap in the clock and
                # not an absence of the request: it is reported apart rather than
                # as an obligation nothing could ever clear.
                dispatched = dict((record or {}).get(REVIEW_DISPATCH_FIELD) or {})
                unrecorded.append(
                    {
                        "run_id": run_id,
                        "delivered_at": delivered_at,
                        "status": str(dispatched.get("status") or ""),
                        "review_run_id": dispatched.get("run_id"),
                    }
                )
                continue
            if age >= int(deadline_seconds):
                if _delivery_in_flight(record):
                    # The review is withheld because the run's resumed attempt
                    # is still working, so the absent request is work in flight
                    # rather than a failure: it appears here and raises no duty.
                    in_flight.append(
                        {
                            "run_id": run_id,
                            "delivered_at": delivered_at,
                            "age_seconds": age,
                            "session": str((record or {}).get("session") or ""),
                        }
                    )
                    continue
                obligations.append(
                    {
                        "run_id": run_id,
                        "delivered_at": delivered_at,
                        "age_seconds": age,
                        "session": str((record or {}).get("session") or ""),
                        "reason": _unrequested_reason(
                            record, session=str((record or {}).get("session") or "")
                        ),
                    }
                )
            continue
        request_lags.append(request_lag)
        if request_lag > int(window_seconds):
            late.append(
                {
                    "run_id": run_id,
                    "delivered_at": delivered_at,
                    "requested_at": instants["requested_at"],
                    "request_lag_seconds": request_lag,
                }
            )
        if launch_lag is not None:
            launch_lags.append(launch_lag)
    return {
        "rows": rows,
        "counts": {
            "delivered": len(rows),
            "requested": len(request_lags),
            "launched": len(launch_lags),
            "unrequested": len(rows) - len(request_lags) - len(unrecorded),
            "request_unrecorded": len(unrecorded),
        },
        "request_lag_seconds": {
            "p50": _stage_percentile(request_lags, 0.50),
            "p90": _stage_percentile(request_lags, 0.90),
            "max": max(request_lags) if request_lags else None,
        },
        "launch_lag_seconds": {
            "p50": _stage_percentile(launch_lags, 0.50),
            "p90": _stage_percentile(launch_lags, 0.90),
            "max": max(launch_lags) if launch_lags else None,
        },
        "request_unrecorded": unrecorded,
        "request_window_seconds": int(window_seconds),
        "late_requests": late,
        "in_flight": in_flight,
        "deadline_seconds": int(deadline_seconds),
        "obligations": obligations,
    }


from .recovery_classification import (  # noqa: E402
    classify_pointer,
)
from .recovery_liveness import (  # noqa: E402
    STRANDED_LAUNCH_BOUND_SECONDS,
    _exit_record_is_launch_failure,
    _run_exit_record,
    _stranded_launch,
    _stranded_launch_age_seconds,
    _worker_record,
)
from .recovery_review_acceptance import (  # noqa: E402
    _review_accepts_promotion,
)
from .recovery_review_delivery import (  # noqa: E402
    _is_review_run,
    _resolved_reviewed_run_id,
    _review_store_record_paths,
)
from .recovery_review_subject import (  # noqa: E402
    _composed_review_lane,
    _is_review_node,
    _resolve_commit,
    _review_dispatch_fields,
    _review_dispatch_tokens,
    _review_is_complete,
    _review_tree,
    _reviewed_run_head,
    _stored_review,
    review_described_head,
    same_revision,
)
from .recovery_vocabulary import (  # noqa: E402
    PLAN_REVIEW_NODE_PREFIX,
    REVIEW_NODE_PREFIX,
)
