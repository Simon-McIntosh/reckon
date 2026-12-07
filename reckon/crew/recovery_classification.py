# ruff: noqa: I001, UP035
from __future__ import annotations

import contextlib
import hashlib
import json
from reckon.crew.recovery_cut_off import cut_off_detail, omp_cut_off
import re
import shlex
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from reckon import ledger
from reckon._timestamps import parse_utc
from reckon.crew.node import (
    INTERRUPTED_RUN_PHASE,
    LOG_STALE_AFTER_SECONDS,
    CrewError,
)
from reckon.crew.reports import (
    NON_TERMINAL_MANIFEST_STATUSES,
    TERMINAL_MANIFEST_STATUSES,
    ManifestParseError,
    manifest_status_is_template,
    parse_manifest,
)

#: The word a promoted run reads while its delivered head is not on the primary
#: branch. It is the delivered state rather than a landed one: promotion writes
#: a ledger row, and only the merge puts the change on a branch. The word is
#: shared by the lifecycle classification and the fleet verdict so a row cannot
#: report the same run as two different outcomes.
PROMOTED_UNMERGED_STATE = "complete"

# The supervisor's own cause, carried verbatim to the pane and the duty.
SUPERVISOR_STOP_PREFIX = "supervisor force-stopped: "


def _is_measurement_run(record: Mapping[str, Any]) -> bool:
    """Whether dispatch marked this run to build and gate without landing."""
    marker = record.get("measure_only")
    return isinstance(marker, Mapping) or bool(str(marker or "").strip())


def _manifest_is_the_predecessor_attempts_report(
    record: Mapping[str, Any],
    manifest: Path,
    *,
    manifest_status: str,
    alive: bool | None,
    worker_alive: bool | None,
    now_seconds: float,
) -> bool:
    """Whether the manifest beside the pointer is an earlier attempt's report.

    ``crew resume`` reuses a run's directory and the manifest a previous turn
    left, and the reset before a resume clears only the supervisor's done words:
    a ``blocked``, ``waiting`` or ``in-progress`` status stays on the file. Read
    from that word alone the resumed attempt is drawn as its predecessor's
    outcome — a live attempt shown blocked, an obligation raised to resolve a
    blocker the resume already resolved.

    The comparison itself has one owner,
    :func:`reckon.crew.recovery_liveness._manifest_predates_the_current_attempt`,
    which dates the attempt from the worker's launch or the attempt record's
    start. This reads it, and adds the three facts a state reading needs and a
    promotion reading does not.

    The first is that the run has published the attempt the manifest would have
    to belong to. The resume window is what makes a manifest ambiguous, and the
    record that opens it lives in the run directory: a run whose own records
    name no current attempt has nothing newer for its manifest to predate, and
    is read from its pointer alone exactly as before. The current attempt is
    resolved from the claim a resume takes as well as from the attempt record,
    because the claim is the first thing a resume writes and the only thing
    naming the new attempt while the attempt record is still to come. An attempt
    that has recorded an end of its own is read from that end and not from the
    manifest, so a real halt inside the window still governs. Outside the window
    the manifest stands untouched, whatever a liveness reading says about it.

    The second is that the manifest offers no progress word. A run that reports
    itself working has already said it has no verdict, so there is nothing to
    withdraw, and dropping that word would take away the one thing that keeps a
    resumed launch from reading as a run abandoned without a manifest.

    The third is that the attempt is live or moving, because the word only
    stops describing the run while something is there to replace it. A
    proven-live worker, a live worker record, or an attempt still inside the
    quiet window a fresh dispatch gets — read through
    :func:`reckon.crew.recovery_liveness._run_stream_quiet_seconds`, which caps
    the stream's silence at the attempt clock — is live or moving. An attempt
    quiet past the window is left to the readings that name an end, so this
    never revives a run nothing holds. The pointer's own pid is deliberately not
    consulted: inside the resume window it is its predecessor's, so its death is
    not this attempt's.
    """
    attempt = _current_attempt_number(record)
    if attempt is None:
        return False
    if _exit_record_names_attempt(record, attempt):
        return False
    if manifest_status in NON_TERMINAL_MANIFEST_STATUSES:
        return False
    if not _manifest_predates_the_current_attempt(record, manifest):
        return False
    if alive is True or worker_alive is True:
        return True
    return (
        _run_stream_quiet_seconds(record, now_seconds=now_seconds)
        <= LOG_STALE_AFTER_SECONDS
    )


# The command a refusal quotes as its remedy, in backticks. A gate states the
# remedy by naming it, so the remedy travels with the refusal rather than being
# spelled again by the reader. A review command is preferred when one is quoted,
# because the plan-review gate's refusal carries its `reckon crew review`
# invocation beside other bare verbs ("then `reckon crew dispatch`").
_QUOTED_COMMAND = re.compile(r"`(reckon [a-z][^`]*)`")
_QUOTED_REVIEW_COMMAND = re.compile(r"`(reckon crew review[^`]*)`")

# The exception class the admission pass stamps at the head of a stored
# failure, ``<ClassName>: <text>``. The name says whose refusal the record
# holds, which the text cannot: a refusal quotes the commands that clear it,
# and a quoted command may carry the dispatching session's own id as one of its
# arguments without the session being the subject of the refusal.
_STAMPED_REFUSAL_CLASS = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*): ")

# Refusals whose subject is the dispatching session. A follower condition is
# stamped as the private subclass beside its public base, and either spelling
# answers with the command that arms the follower.
_SESSION_SUBJECT_REFUSALS = frozenset({"_FollowerAdmissionUnmet", "WatcherRequired"})

# A refusal that names finished runs the coordinator must settle before more
# work is admitted. No amount of arming a follower clears it.
_UNRECONCILED_RUNS_REFUSAL = "UnreconciledRuns"

# One run's line inside that refusal, as ``node.UnreconciledRuns`` renders each
# of them: ``- <run_id>: <next action>``. The action is that run's own remedy,
# read from the refusal rather than composed again here.
_UNRECONCILED_RUN_LINE = re.compile(r"^-\s+(\S+):\s+(.+)$", re.MULTILINE)

# The clauses a queued request's refused launch is reported under. A refusal of
# the lane is the common one; a refusal of a condition of the dispatching
# session is the other, and both leave the request queued. The snapshot carries
# the same words, so the reader that draws the refusal recognises it by the
# text written here rather than spelling the prefix a second time.
QUEUED_REFUSAL_PREFIX = "the queued launch was refused: "
QUEUED_REFUSAL_SESSION_PREFIX = (
    "the last admission attempt was refused for a condition of this session "
    "rather than of the lane: "
)
QUEUED_REFUSAL_PREFIXES = (QUEUED_REFUSAL_PREFIX, QUEUED_REFUSAL_SESSION_PREFIX)

# A queued request whose refused launch named a live run's write claim. The
# holder's landing releases the request, so the reading names the holder and the
# path and publishes no command: nothing this session runs shortens the wait,
# and a command printed here would send a coordinator to act on a peer's claim.
QUEUED_REFUSAL_SCOPE_PREFIX = (
    "the last admission attempt was refused because a live run claims a write "
    "path this request needs: "
)

# A scope refusal names both facts the row publishes: the path the live claim
# covers and the run that holds it, as the claim family renders them. An exact
# claim says its run conflicts with a live claim; a directory claim says its
# path overlaps one. Both phrasings are read here, because a claim kind the
# class walk recognises must also have its holder read, or the row falls back to
# the anonymous waiting reading and loses the subject of the wait.
_SCOPE_CLAIM = re.compile(
    r"(?:with|overlapping the) live claim (?P<path>'[^']*') held by run (?P<run>'[^']*')"
)


def _scope_claim_classes() -> frozenset[str]:
    """The refusals that name a live run's write claim on a path.

    The family is walked from ``ScopeConflict`` rather than typed out, so a
    coarser claim kind — a directory claim overlapping a peer's exact path — is
    recognised as a claim too. Recognising it matters here because a claim is
    the one refusal the queued reading can settle. That reading names the holder
    and the path it fences and publishes no command, whereas the code that
    treats a refusal as the session's own publishes one that names another run.
    """
    from reckon.crew.node import ScopeConflict

    names = {ScopeConflict.__name__}
    pending = list(ScopeConflict.__subclasses__())
    while pending:
        subclass = pending.pop()
        names.add(subclass.__name__)
        pending.extend(subclass.__subclasses__())
    return frozenset(names)


def _wait_refusal_classes() -> frozenset[str]:
    """The refusals that leave a queued request waiting rather than in debt.

    ``QueueFull`` says the session already holds its share of queued
    dispatches, ``RosterFull`` that the placement reservation's seats are all
    taken, and a ``ScopeConflict`` says a live run claims a write path the
    request needs. A slot or a seat opens, or that run ends, whichever the
    refusal names; nothing the session arms clears any of them, so they keep
    the waiting reading and the retry back-off they are stored with. The roster
    refusal quotes ``reckon crew complete`` for an occupying run, which read as
    the request's own duty on every coordinator's checklist.

    The class family is walked rather than typed out, because a coarser claim
    kind — a directory claim overlapping a peer's exact path — is the same wait
    and would otherwise fall back to the text search, where the refusal's own
    guidance quotes a dispatch command and reads as a session duty. All of them
    name the session or quote commands, so none is legible from its text alone.
    """
    from reckon.crew.dispatch_admission import RosterFull
    from reckon.crew.runs import QueueFull

    return frozenset({QueueFull.__name__, RosterFull.__name__}) | _scope_claim_classes()


def _remedy_command_stated_by(text: str) -> str | None:
    """The command a refusal quotes as the one that clears it, if it quotes one.

    A gate refuses in prose and names the command that clears it in backticks,
    so the command is read from the refusal's own text rather than reproduced
    by whoever reads it. The longest quoted command is taken, because a refusal
    may name a bare verb beside the full invocation that carries its arguments
    — the plan-review gate quotes its whole ``reckon crew review`` line and, in
    the guidance that follows, the shorter verb alone.
    """
    for pattern in (_QUOTED_REVIEW_COMMAND, _QUOTED_COMMAND):
        commands = pattern.findall(text)
        if commands:
            return max(commands, key=len)
    return None


def _stamped_refusal_class(text: str) -> str | None:
    """The class name the admission pass stamped at the head of a failure."""
    stamped = _STAMPED_REFUSAL_CLASS.match(text)
    return stamped.group(1) if stamped else None


def _unreconciled_runs_remedy(text: str) -> dict[str, str] | None:
    """The remedy an ``UnreconciledRuns`` refusal states, read from its lines.

    The refusal names each finished run beside the action that settles it, and
    the first named run that still has a live pointer is the one to publish:
    the coordinator must reconcile that run before the pass admits the queued
    request, and that reconciliation is what the refusal itself asks for. A
    named run whose pointer is gone has already been reconciled since the
    refusal was recorded — promotion removes the pointer — so its action is no
    longer owed and the next named run that is still live is read instead. When
    none of them is live the refusal has been answered by the time this is
    read, and no remedy stands: the queued request keeps its waiting reading
    and admission re-tests it on its next pass.

    An absent pointer is the only evidence that a run has been reconciled. A
    pointer that is there but cannot be read — invalid JSON, or a value that is
    not an object — says nothing of the sort: the run is still on disk and its
    reconciliation may still be owed, so it keeps the duty and its action is
    published exactly as it was before. The question is whether the pointer
    exists, not whether it parses.
    """
    from reckon.crew.runs import pointer_path, read_pointer

    for named in _UNRECONCILED_RUN_LINE.finditer(text):
        run_id, action = named.group(1), named.group(2).strip()
        try:
            read_pointer(run_id)
        except CrewError:
            if not pointer_path(run_id).exists():
                continue
        return {
            "detail": (
                f"the queued launch was refused because the project holds "
                f"finished runs whose reviews are still owed, and {run_id} is "
                f"the first the refusal names that is still live: {text}"
            ),
            "next_command": action,
        }
    return None


def _plan_review_remedy_is_answered(command: str) -> bool:
    """Read the named finding's answer before repeating a stored refusal."""
    from reckon.crew import plan_review

    try:
        words = shlex.split(command)
        if words[:3] != ["reckon", "crew", "review"]:
            return False
        project, plan, finding = (
            words[words.index(option) + 1]
            for option in ("--project", "--plan", "--answer")
        )
        for review in reversed(plan_review.list_plan_reviews(project, plan)):
            if finding in plan_review.finding_ids(review):
                return finding not in plan_review.unanswered_findings(review)
    except (ValueError, IndexError, OSError, CrewError):
        # An unreadable answer is no evidence that the duty has been cleared.
        return False
    return False


def _scope_claim_holder(record: Mapping[str, Any], text: str) -> tuple[str, str] | None:
    """The run and path a scope refusal names, from the refusal or the hold.

    The refusal text carries both, as the refusal that refused the launch
    rendered them. A record whose stored text names neither falls back to the
    hold the admission pass recorded on the pointer, which carries the same two
    facts as fields. Neither source is composed here: a second spelling of the
    holder would drift from the reading this row reports.
    """
    from reckon.crew.queue_admission import recorded_pass_hold

    found = _SCOPE_CLAIM.search(text)
    if found is None:
        hold = recorded_pass_hold(record)
        holder = hold.get("holder")
        if not isinstance(holder, Mapping):
            return None
        run_id = str(holder.get("run_id") or "").strip()
        path = str(holder.get("path") or "").strip()
        if run_id and path:
            return run_id, path
        return None
    return found.group("run").strip("'"), found.group("path").strip("'")


def _refusal_superseded_by_hold(record: Mapping[str, Any], recorded_at: str) -> bool:
    """Whether the pointer carries a later hold that answers this refusal.

    The admission pass rewrites a queued request's recorded hold whenever what
    holds it changes, so a hold stamped after the refusal's own record is the
    pass's later answer to the condition the refusal named. Only a hold that
    leaves the request queued answers it: a refusal verdict on the pointer names
    a condition still standing, and an undated refusal cannot be ordered against
    anything, so both keep the duty.
    """
    from reckon.crew.queue_admission import HOLD_VERDICTS, recorded_pass_hold

    refused_at = parse_utc(recorded_at)
    if refused_at is None:
        return False
    hold = recorded_pass_hold(record)
    verdict = str(hold.get("verdict") or "").strip()
    # Backoff postpones another attempt at the same refusal; it supplies no
    # evidence that the refusal's condition has cleared.
    if verdict == "held-on-retry-backoff" or verdict not in HOLD_VERDICTS:
        return False
    held_at = parse_utc(hold.get("recorded_at"))
    return held_at is not None and held_at > refused_at


def _queued_failure_remedy(record: Mapping[str, Any]) -> dict[str, str] | None:
    """The remedy for a queued request the session itself must unblock.

    A queued request waits on the lane by default, and that reading is the one
    a coordinator acts on: the lane will launch it when a slot frees, and the
    session has only to wait. An admission attempt refused by a condition of
    the session — a follower that is not registered, a delivery that reaches
    nothing, a plan whose review is missing — is the one case no amount of
    waiting clears, and the refusal sits in the pointer's ``failure`` where
    neither the live view nor the obligations view read it.

    A lane hold is told apart by its own message: it is the lane speaking and
    is left to the waiting reading. A ``QueueFull`` refusal says the session
    already holds its share of queued dispatches, so it keeps the waiting
    dispatch, owns no command that clears it and is not the session's own
    debt. A ``ScopeConflict`` — any subclass of it included, a directory claim
    among them — is read for the run and path it names and published as a wait
    on that holder, whose landing releases the request: publishing a
    text-searched command for it would send a coordinator to act on a peer's
    claim. Any other
    refusal is surfaced, and the remedy is the one the refusal itself states.
    Whose refusal it is comes from the exception class the admission pass
    stamps at the head of the stored
    failure, never from a search of its whole text — a refusal quotes the
    commands that clear it, and a quoted command can carry this session's id
    without the session being its subject. A follower condition keeps the
    follower the session arms. An ``UnreconciledRuns`` refusal names finished
    runs waiting on reconciliation and publishes the first named run's own
    action that still has a live pointer, the review dispatch the refusal
    names for it; when none of them is live the refusal has already been
    answered, and it keeps the waiting reading rather than falling through to
    the text search, where its own ``--allow-unreconciled-runs`` guidance
    quotes a dispatch command. A refusal that is neither,
    but quotes the command which clears it — the ``reckon crew review`` a
    plan-review gate names — publishes that command. A refusal with no remedy
    to read keeps the waiting reading rather than raising a duty with no
    command behind it.

    The command is the one the rest of the crew arms a session with, taken from
    the helper that owns it rather than spelled again here: a reader who runs
    the published line and a reader who runs the dispatch record's attach line
    have to be running the same command, and two spellings of it drift.
    """
    failure = record.get("failure")
    if not failure:
        return None
    from reckon.crew.queue_admission import (
        _failure_text,
        _is_lane_hold,
        _is_node_contract_refusal,
        _is_permanent_launch_refusal,
    )
    from reckon.crew.watch_unit import _watch_attach_line

    if _is_lane_hold(failure):
        return None
    if _is_node_contract_refusal(failure):
        # The refusal quotes the dispatch remedy for a node contract, and that
        # command is not what clears a queued request: its contract is repaired
        # with ``crew queue edit``, which the obligations view publishes from
        # the pointer. Reading the quoted dispatch line here would tell a
        # session to re-dispatch a request that is still queued, and would mask
        # the contract duty that view owns. One pass's reading is not a finding
        # at all, so the waiting reading is the true one until a second pass
        # agrees and the contract duty is raised.
        return None
    text = _failure_text(failure)
    refusal_class = _stamped_refusal_class(text)
    recorded_at = str(record.get("failure_at") or "")
    if _is_permanent_launch_refusal(failure):
        # The request names a fact only an edit to the plan (or its removal)
        # clears: its section is declared done, its plan is terminal, or its
        # section is gone. No pass and no lane moves any of these, so this is
        # published as one duty carrying the refusal and the change that clears
        # it rather than left on a retry that can only repeat it.
        detail, _, remedy = text.partition("; ")
        return {
            "detail": f"{QUEUED_REFUSAL_PREFIX}{detail}",
            "next_command": remedy.strip(),
            "recorded_at": recorded_at,
        }
    if refusal_class in _scope_claim_classes():
        # A claim names the run whose landing releases the request, and no
        # command this session runs shortens that wait.
        claim = _scope_claim_holder(record, text)
        if claim is None:
            return None
        run_id, path = claim
        return {
            "detail": (
                f"{QUEUED_REFUSAL_SESSION_PREFIX}run {run_id!r} holds the write path "
                f"{path!r} this request needs, so that run's landing releases it and "
                f"no command here clears the wait: {text}"
            ),
            "next_command": "",
            "recorded_at": recorded_at,
            "holder_run_id": run_id,
            "held_path": path,
        }
    if _refusal_superseded_by_hold(record, recorded_at):
        return None
    if refusal_class in _wait_refusal_classes():
        return None
    if refusal_class == _UNRECONCILED_RUNS_REFUSAL:
        # No live run among those named means the refusal has already been
        # answered, and that many of the words here are the refusal's own
        # guidance: the default reading is the waiting one.
        remedy = _unreconciled_runs_remedy(text)
        if remedy is not None:
            remedy["recorded_at"] = recorded_at
        return remedy
    session = str(record.get("session") or "").strip()
    # The class decides whose refusal this is. The text alone cannot: a
    # refusal quotes the commands that clear it, and one of those commands can
    # carry this session's id as an argument while the refusal is about
    # something else entirely. An unstamped failure predates the stamp and has
    # no class to read, so it keeps the text search it had. "WatcherRequired"
    # is the public base of the follower condition, and an unstamped failure
    # raising under that name is the same condition.
    if refusal_class in _SESSION_SUBJECT_REFUSALS or (
        refusal_class is None and session and session in text
    ):
        project = str(record.get("project") or "").strip()
        # The plain follower name is what the record falls back to when no
        # attach line was written, and it is also all a process with no
        # resolvable console script can name: the same condition that refuses
        # the helper is what would make an absolute path to it unrunnable.
        # Classification reads a project's whole pointer set, so it publishes
        # the duty it found rather than raising.
        command = "reckon crew follow"
        if project:
            with contextlib.suppress(CrewError):
                command = _watch_attach_line(project, session=session)
        detail = f"{QUEUED_REFUSAL_SESSION_PREFIX}{text}"
    else:
        command = _remedy_command_stated_by(text)
        if command is None:
            return None
        if (
            refusal_class == "PlanReviewMissingError"
            and _plan_review_remedy_is_answered(command)
        ):
            return None
        detail = f"{QUEUED_REFUSAL_PREFIX}{text}"
    return {"detail": detail, "next_command": command, "recorded_at": recorded_at}


def _filed_review_record(
    record: Mapping[str, Any], *, alive: bool | None
) -> tuple[Path, Path] | None:
    """A review run's latest filed review record, and the store record it names.

    A review run's deliverable is the review it writes for another run, and the
    per-run supervisor files each delivered record into the store as its worker
    exits, recording where it put them in the per-attempt file named by
    ``REVIEW_FILED_RECORD_NAME`` beside the exit record. That receipt is the
    run's own account that a review reached the store, and it survives on the
    shared home where the pointer's pid does not — so a review whose process has
    ended but whose manifest never advanced past a working word is read from the
    record it filed rather than from the status it never wrote.

    Read only when the process is observed to have ended and the run is a
    review: a reviewer still in its turn has at most an earlier attempt's filed
    record, and a run of any other role files none. The record named is the
    first store entry :func:`_review_is_complete` accepts — a stored review
    holding every measurement its rubric demands, read through the one
    predicate that owns that question rather than a spelling of its own, and
    with its claim verdicts folded to the canonical key first by the same
    :func:`reckon.crew.review.with_canonical_claims` the store's read path
    applies, so a claims record a reviewer wrote by hand is read on the answers
    it gave — keyed
    on the attempt the run's own marker names so a record filed by a superseded
    attempt cannot stand in for the attempt running now. Returns the receipt's
    path and the store record's path, or None when nothing eligible is filed.
    """
    if alive is not False:
        return None
    if _pointer_role(record) != REVIEW_ROLE:
        return None
    attempt = _current_attempt_number(record)
    if attempt is None:
        return None
    # Imported here rather than at module scope: the supervisor's module reaches
    # back into the recovery package, so a top-level import would close the loop.
    from reckon.crew.dispatch_launch import REVIEW_FILED_RECORD_NAME
    from reckon.crew.review import with_canonical_claims

    filed_path = (
        _run_directory(record) / f"attempt-{attempt}-{REVIEW_FILED_RECORD_NAME}"
    )
    try:
        payload = json.loads(filed_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, Mapping):
        return None
    run_id = str(record.get("run_id") or "")
    recorded = str(payload.get("run_id") or "")
    if run_id and recorded and recorded != run_id:
        return None
    if _int_or_none(payload.get("attempt")) != attempt:
        return None
    for entry in payload.get("filed") or ():
        stored_path = Path(str(entry))
        try:
            stored = json.loads(stored_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(stored, Mapping) and _review_is_complete(
            with_canonical_claims(stored)
        ):
            return filed_path, stored_path
    return None


def _stored_review_record_delivered(record: Mapping[str, Any]) -> bool:
    """Whether the store holds the complete record a review run filed.

    The review run's own manifest is not the record a review delivers; the
    record in the store is. Read through the delivery module's one predicate,
    so a classification cannot disagree with the promotion gate about what a
    given review run delivered. A refusal raised by that reader is no delivery,
    which is the same answer its ``False`` gives.
    """
    from reckon.crew.recovery_review_delivery import review_record_delivered

    try:
        return review_record_delivered(record)
    except (CrewError, OSError, ValueError):
        return False


def _the_probe_did_not_answer(observation: Mapping[str, Any] | None) -> bool:
    """Whether the declared condition's probe produced no answer at all.

    A probe that prints a state matching no declared terminal is answering:
    the run is still waiting on something that may yet arrive, and the sweep
    lifts it when the state it prints becomes terminal. A probe that exits
    non-zero or cannot run reported nothing about the condition, so no later
    sweep will see a terminal state and the wait cannot end itself.

    The question is read from the structured ``answered`` flag the probe
    reader sets, never from its detail text: the text is prose for a person
    and changes whenever the reader's wording does, so a decision resting on
    it would break silently on that change. A probe result carrying no flag
    is one that answered, because it produced the state it reports.
    """
    return observation is not None and not _wait_probe_answered(observation)


def _wait_declaration_missing_keys(wait: Mapping[str, Any]) -> list[str]:
    """The required keys a refused wait declaration lacks, in the reader's order.

    Derived from the parsed declaration rather than re-read from the refusal
    text, so the row names the field a repair must add whatever wording the
    refusal happens to carry. A declaration that names no probe may still be a
    declaration that should have used ``wait_file`` instead, so the two shapes
    are named together: the repair adds one or the other, and naming both tells
    the reader a file condition is also accepted.
    """
    missing: list[str] = []
    if not str(wait.get("condition") or "").strip():
        missing.append("wait_condition")
    if not wait.get("probe") and not wait.get("files"):
        missing.append("wait_probe or wait_file")
    if not wait.get("terminal"):
        missing.append("wait_terminal")
    if not str(wait.get("resume_brief") or "").strip():
        missing.append("resume_brief")
    return missing


#: How long a declared wait's probe value must have stood still, over a run
#: with no live process, before nobody is left to change it. A file wait's
#: probe answers the same value for as long as the wait is healthy, so the
#: value alone cannot say the producer is gone; the run's own process tree and
#: this bound together are what can.
WAIT_PRODUCER_GONE_SECONDS = 15 * 60

#: The classification a waiting run is given when nothing that could lift it
#: is alive: no process of the run, a probe value that has not moved, and no
#: scheduler job still holding the work.
PRODUCER_GONE_STATUS = "producer-gone"

#: The recovery verb a producer-gone run resolves to. It is not in the shared
#: vocabulary because the vocabulary names lifecycle states; this reading is a
#: stop the coordinator decides, and investigating it is the remedy.
PRODUCER_GONE_VERB = "investigate"

#: What one scheduler query about a wait's jobs established, kept apart because
#: only one of the four readings says anything about whether the work has ended.
_SCHEDULER_NO_JOBS = "no-jobs"
_SCHEDULER_LISTED = "listed"
_SCHEDULER_UNLISTED = "unlisted"
_SCHEDULER_UNASKABLE = "unaskable"

#: Standing for "the scheduler has not been asked yet", so a caller that has
#: already asked can hand its answer down rather than put the question twice.
_NOT_READ = object()


def _wait_probe_history(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The probe observations the sweep has recorded for a wait, oldest first.

    Entries are kept by the sweep on the pointer rather than by this reader, so
    a classifier that runs on another login node sees the same history a sweep
    on the launching node wrote. An entry with no readable instant names no
    observation the clock can be measured from and is dropped.
    """
    raw = record.get("wait_probe_history")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    history: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        at = parse_utc(entry.get("at"))
        if at is None:
            continue
        history.append(
            {
                "at": at.timestamp(),
                "observed": str(entry.get("observed") or ""),
                "answered": entry.get("answered") is not False,
            }
        )
    history.sort(key=lambda item: item["at"])
    return history


def _wait_value_still_seconds(
    record: Mapping[str, Any],
    *,
    wait: Mapping[str, Any],
    observation: Mapping[str, Any] | None,
    now_seconds: float,
) -> float | None:
    """How long the probe has reported the same thing, in seconds.

    A probe that is answering is still when the value it reports now is the
    one it has reported continuously since the oldest entry of the current run
    in the history. A probe that is not answering reports nothing at all, so
    its clock runs from the last observation it did report, or from when the
    wait began when it never reported one: a worker killed outright leaves a
    declaration and no answer behind it.

    None means the stillness is unproven, and an unproven clock never carries a
    reading that something has stopped: a probe that answered and left no
    history has a value this host has never seen hold still, so the wait's own
    age says nothing about the value. That fallback is kept only for a probe
    that never answered at all.
    """
    answered = [entry for entry in _wait_probe_history(record) if entry["answered"]]
    observed: str | None = None
    if observation is not None and observation.get("answered") is not False:
        observed = str(observation.get("observed") or "")
    reference: float | None
    if observed is None:
        if answered:
            reference = answered[-1]["at"]
        else:
            age = wait.get("age_seconds")
            reference = (
                now_seconds - float(age) if isinstance(age, (int, float)) else None
            )
    else:
        reference = None
        for entry in answered:
            if entry["observed"] != observed:
                reference = None
            elif reference is None:
                reference = entry["at"]
    if reference is None:
        return None
    return max(0.0, now_seconds - reference)


def _scheduler_jobs_reading(probe: Sequence[Any]) -> tuple[str, tuple[str, ...]]:
    """How the scheduler answered about the jobs a wait's probe names.

    The job ids come from the shared probe reader, so every shape a wait is
    written in names its jobs: an ``squeue`` vector, a ``sacct`` vector, an
    interpreter's code string reaching either, and a script handed a
    comma-separated batch of ids. Reading them from the probe's own head
    instead would ask the scheduler nothing about the shapes whose command is
    not ``squeue``, and their silence is indistinguishable from jobs that have
    ended.

    A wait may name a batch, so the question is asked about all of them in one
    query and answered as listed as soon as the scheduler lists any. The batch
    is why the answer is not a single job's: one completed job beside five
    still running is a healthy wait, and reading it per job would call the wait
    dead on the one that finished.

    The four readings are kept apart because they support different claims. No
    job is named: the scheduler was never consulted. The scheduler listed a
    job: the wait has something left to lift it. It listed none: the question
    was put and answered. It could not be asked at all, because the command is
    absent or refused the query: nothing was measured, so the row must say the
    scheduler could not be asked rather than that no job is alive.
    """
    job_ids = _wait_probe_job_ids(probe)
    if not job_ids:
        return (_SCHEDULER_NO_JOBS, ())
    try:
        result = subprocess.run(
            ["squeue", "-h", "-j", ",".join(job_ids)],
            capture_output=True,
            text=True,
            check=False,
            timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        return (_SCHEDULER_UNASKABLE, job_ids)
    if result.returncode != 0:
        return (_SCHEDULER_UNASKABLE, job_ids)
    if (result.stdout or "").strip():
        return (_SCHEDULER_LISTED, job_ids)
    return (_SCHEDULER_UNLISTED, job_ids)


def _scheduler_job_alive(probe: Sequence[Any]) -> bool | None:
    """Whether the scheduler still lists any job a wait's probe names.

    None means the wait names no scheduler job, or the scheduler could not be
    asked: an unreadable answer is not evidence the jobs are gone, so it never
    contributes to calling the run abandoned.
    """
    state = _scheduler_jobs_reading(probe)[0]
    if state == _SCHEDULER_LISTED:
        return True
    if state == _SCHEDULER_UNLISTED:
        return False
    return None


#: The run's launch step is listed by the scheduler that placed it.
LAUNCH_STEP_PRESENT = "present"
#: The scheduler answered, and lists no step for this run's launch.
LAUNCH_STEP_GONE = "gone"


def _launch_step_command(record: Mapping[str, Any]) -> list[str] | None:
    """The step-list query for a run whose launch runs as a placed step.

    A launch that is not a step — a worker a held allocation's own batch step
    spawned, or a process this host forked — has no step of its own to look for,
    so this answers None and the run is left to the liveness readings that can
    describe it. The run's recorded argv is the step's one statement of itself,
    and it lives in the run directory rather than on the pointer.

    The query names the job and the step, because a reservation's job also
    carries the steps of every other run placed in it. Both halves are needed
    for a different reason. ``--jobs`` bounds the question to the allocation;
    ``--name`` is what makes the answer about this run alone, since each launch
    composes the run's id as its step's name and the stop path addresses the
    same name. Naming the step in the query is not an optimisation: the shared
    scheduler reader answers one line, the last, so an unfiltered listing of a
    busy reservation would drop this run's step whenever another step printed
    after it, and a step that is still listed would read as gone.
    """
    from reckon.crew import runs as runs_module
    from reckon.crew.process_signal import _step_argv, argv_uses_step

    run_id = str(record.get("run_id") or "")
    if not run_id:
        return None
    try:
        directory = runs_module.run_dir(run_id)
    except (CrewError, OSError):
        return None
    argv = _step_argv(directory)
    if not argv_uses_step(argv):
        return None
    job_ids = [
        str(word).removeprefix("--jobid=")
        for word in argv
        if str(word).startswith("--jobid=")
    ]
    if len(job_ids) != 1 or not job_ids[0].isdigit():
        return None
    return [
        "squeue",
        "--steps",
        "-h",
        "--jobs",
        job_ids[0],
        f"--name={run_id}",
        "--format=%i %j",
    ]


def _launch_step_state(record: Mapping[str, Any], *, runner=None) -> str | None:
    """Whether the scheduler still lists the step a run's launch took.

    ``None`` is "the question could not be put, or would mean nothing": a launch
    that composes no step, a scheduler absent or refusing the query, and an
    answer no reader can pair with a step name. None never settles a run, because
    a question nobody answered is not evidence that anything ended.

    The answers come from one instrument, the scheduler's own step listing, so a
    step that finished, was cancelled with its allocation, or never started reads
    the same way: the step list no longer names it. What this keeps apart is a
    step the scheduler still holds, which is a worker that may write again.
    """
    from reckon.crew.process_liveness import _ask_scheduler

    argv = _launch_step_command(record)
    if argv is None:
        return None
    run_id = str(record.get("run_id") or "")
    output = _ask_scheduler(argv, runner)
    if output is None:
        return None
    steps: list[tuple[str, str]] = []
    for line in str(output).splitlines():
        parts = line.split(maxsplit=1)
        if not parts:
            continue
        if len(parts) == 1:
            # A listing this reader cannot pair with a name says nothing about
            # which step is this run's; reading the id alone as an answer would
            # call every run in a shared reservation settled at once.
            return None
        step_id, name = parts[0].strip(), parts[1].strip()
        if step_id.endswith((".batch", ".extern")):
            continue
        steps.append((step_id, name))
    if any(name == run_id or run_id.startswith(name) for _step, name in steps):
        return LAUNCH_STEP_PRESENT
    return LAUNCH_STEP_GONE


def _producer_gone_verdict(
    record: Mapping[str, Any],
    *,
    wait: Mapping[str, Any],
    observation: Mapping[str, Any] | None,
    alive: bool | None,
    liveness_proven: bool,
    now_seconds: float,
    scheduler_alive: bool | object | None = _NOT_READ,
) -> dict[str, Any] | None:
    """Whether a waiting run's producer is provably gone, and on what evidence.

    Three facts must hold together. The run has no live process and that is a
    definite reading this host can stand behind — a stored answer carried for a
    run launched elsewhere is not death and keeps the run waiting. The probe's
    value has not changed for ``WAIT_PRODUCER_GONE_SECONDS``, so nothing is
    still producing the thing the wait watches. And the wait names no scheduler
    job the scheduler still lists, because a run with no process is normal
    while the job it started is running — and a long job answers the same state
    for hours, so the value's stillness is exactly what a healthy wait looks
    like.

    None means any of those is unmet, unproven, or unreadable: a scheduler that
    could not be asked and a stillness the history does not establish both keep
    the run waiting, because neither is evidence that anything has stopped.
    """
    if alive is not False or liveness_proven is not True:
        return None
    # A wait that names jobs is only settled by a scheduler that answered and
    # listed none of them; a scheduler that could not be asked leaves their
    # liveness unknown rather than absent. A wait naming no job asks nothing of
    # the scheduler, so its silence says nothing either way.
    probe = wait.get("probe") or ()
    if _wait_probe_job_id(probe) is not None:
        if scheduler_alive is _NOT_READ:
            scheduler_alive = _scheduler_job_alive(probe)
        if scheduler_alive is not False:
            return None
    # Read only once the question is settled: which jobs the scheduler was
    # asked about is the row's evidence, not part of the gate.
    job_ids = _wait_probe_job_ids(probe)
    still = _wait_value_still_seconds(
        record, wait=wait, observation=observation, now_seconds=now_seconds
    )
    if still is None or still < WAIT_PRODUCER_GONE_SECONDS:
        return None
    return {
        "still_seconds": int(still),
        "observed": (observation or {}).get("observed"),
        "probe": [str(item) for item in probe],
        "terminal": list(wait.get("terminal") or ()),
        # The jobs the scheduler was asked about, so the row can say what was
        # consulted instead of asserting no job is alive on a question nobody
        # put. An empty list is the wait that names none of them.
        "scheduler_jobs": [str(job_id) for job_id in job_ids],
    }


def _exit_record_ends_the_current_attempt(
    record: Mapping[str, Any], exit_record: Mapping[str, Any] | None
) -> bool:
    """Whether the run's exit record is the current attempt's own receipt.

    A resumed run reuses the run directory, so a record left by the attempt a
    resume replaced must not stand for the attempt now running. The attempt
    number stamped on the record is what separates them; a run that records no
    attempt at all has only one attempt, so the record it holds is that
    attempt's.
    """
    if exit_record is None:
        return False
    attempt = _current_attempt_number(record)
    if attempt is None:
        return True
    return _exit_record_names_attempt(record, attempt)


def _review_in_flight_phase(phase: str) -> bool:
    """Whether a review run in ``phase`` is in flight for its subject.

    A review that has been dispatched and has not reached a terminal phase
    stands for its subject's review whether or not it has filed the record
    yet, and this is exactly the window in which a second dispatch of the same
    review is refused by the lane naming the run that already holds it. The
    pre-spawn spellings are read from the one import that owns them rather than
    restated, so a spellings change reaches this reader with the rest.
    """
    return phase in _PRE_SPAWN_PHASES or phase in {"queued", "working"}


def _review_run_in_flight(
    record: Mapping[str, Any],
    *,
    pointers: Sequence[Mapping[str, Any]] | None = None,
    now_seconds: float | None = None,
) -> tuple[str, str]:
    """The dispatched review standing for this run's head, and its phase.

    The recogniser is the reflex's own — the reviewed run and the head the
    review read — so the classifier and the reflex cannot split on whether a
    run is still owed a review. The review run's own pointer supplies the
    phase, because the subject's row reports how far that review has got, and
    a phase outside :func:`_review_in_flight_phase` means the review ended:
    the store answers for a filed record, and a review that died without one
    leaves the run owed a review again.

    ``pointers`` is the view's own read of the live pointers, handed over by a
    caller classifying several rows from one snapshot. The recogniser accepts
    it for the same reason: without it every row lists the project's live
    pointers again, so one live-view read over N rows would read the directory
    N more times. A caller holding no snapshot passes none and the recogniser
    reads them itself, so the answer is the same either way.

    A pre-spawn phase is also where a launch that never spawned sits, and that
    pointer stands for nothing: the recogniser still finds the pointer in the
    pre-spawn spellings, and :func:`_stranded_launch` answers that no worker was
    ever spawned for the claim. Such a review no longer stands for its subject,
    so the row carries the review-dispatch remedy instead of pointing at a run
    that will never file a record. :func:`_review_in_flight` is left unchanged
    because the release branch in ``dispatch_review_for_run`` needs it to find
    exactly this pointer and discard it. A review inside the bound, or one whose
    launch evidence is written, is still reported in flight.

    ``("", "")`` is the answer for every case the reader cannot resolve — no
    review, an unreadable pointer, or a phase that is not in flight — so a row
    never loses the dispatch it would otherwise print over a review it cannot
    see.
    """
    try:
        review_run_id = _review_in_flight(record, pointers=pointers)
    except (CrewError, OSError, ValueError):
        return "", ""
    if not review_run_id:
        return "", ""
    pointer = _review_pointer(review_run_id)
    phase = str(pointer.get("phase") or "") if pointer is not None else ""
    if not _review_in_flight_phase(phase):
        return "", ""
    moment = _utc_seconds() if now_seconds is None else float(now_seconds)
    if pointer is not None and _stranded_launch(pointer, now_seconds=moment):
        return "", ""
    return review_run_id, phase


#: The phases a review run's pointer carries once its review is written and
#: nothing but a promotion remains. A review holds its pointer through them, so
#: it is still readable while it is no longer working on the revision.
DELIVERED_REVIEW_PHASES = frozenset({"complete"})


def _review_pointer_delivered(pointer: Mapping[str, Any] | None) -> bool:
    """Whether a review run's own pointer records the review as delivered.

    A delivered review holds its pointer until a promotion lands its record, so
    the phase is what separates "still working on the revision" from "waiting
    to be landed", and it is read here so both surfaces that ask share one
    vocabulary.
    """
    if not isinstance(pointer, Mapping):
        return False
    return str(pointer.get("phase") or "") in DELIVERED_REVIEW_PHASES


def _review_pointer(review_run_id: str) -> Mapping[str, Any] | None:
    """A review run's own pointer, or None when no reader can resolve it.

    The review's pointer is the only place its own progress is written, so the
    subject's row reads the phase from it rather than inferring one from the
    dispatch that composed the review, and the stranded-launch reading is taken
    from the same mapping: one read answers both questions about the pointer.
    """
    from reckon.crew.open_run_index import pointers
    from reckon.crew.runs import read_pointer

    snapshot = pointers()
    if snapshot is not None:
        return next(
            (row for row in snapshot if row.get("run_id") == review_run_id), None
        )

    try:
        pointer = read_pointer(review_run_id)
    except (CrewError, OSError):
        return None
    return pointer if isinstance(pointer, Mapping) else None


def _review_in_flight_action(run_id: str, review_run_id: str, phase: str) -> str:
    """The action for a scoring run whose review is already dispatched.

    A second dispatch of the same review is refused by the lane naming the run
    that already holds it, so the row offers the read of that run instead: the
    coordinator sees which review stands for this run and how far it has got,
    rather than a command that cannot run.
    """
    return (
        f"the review for {run_id} is in flight as {review_run_id} "
        f"(phase: {phase}); read it with `reckon crew observe --run {review_run_id}`"
    )


def _missing_pointer_recorded(exit_record: Mapping[str, Any] | None) -> str | None:
    """The live pointer a launch-failure record says went missing, if it does.

    The supervisor stamps why a launch ended before a worker existed on the
    run's exit record. A pointer that went missing and a command that cannot be
    run reach that boundary as the same event and want opposite recoveries, so
    the record's own ``kind`` decides which remedy is offered: a missing
    pointer names a record a reader should go and look for, and only that kind
    carries the path the record was expected at.

    ``None`` means the record does not name a missing pointer at all, which
    keeps every other launch failure on the command-and-PATH remedy.
    """
    if exit_record is None:
        return None
    block = exit_record.get("launch_failure")
    if not isinstance(block, Mapping):
        return None
    if str(block.get("kind") or "") != "pointer-missing":
        return None
    return str(block.get("pointer_path") or "").strip()


def _stored_lane_sentence(
    record: Mapping[str, Any], classification: str
) -> tuple[str, str]:
    """The lane's verdict sentence as the request stored it, and when.

    A queued request carries it under ``reason``, dated by the moment it was
    queued; a held request carries the hold's own reason beside the stamp the
    hold started at. The stamp is what makes a stored sentence readable: the
    same words describe a different lane at a different moment, so a sentence
    shown beside a current reading has to say when it was recorded.
    """
    from reckon.crew.queue_admission import HELD_PHASE

    if classification == HELD_PHASE:
        hold = record.get("queue_hold")
        hold_mapping = hold if isinstance(hold, Mapping) else {}
        sentence = str(hold_mapping.get("reason") or "").strip()
        stamp = hold_mapping.get("started_at")
    else:
        sentence = str(record.get("reason") or "").strip()
        stamp = record.get("queued_at")
    recorded_at = str(stamp or record.get("created_at") or "").strip()
    return sentence, recorded_at


def _lane_admission_detail(
    record: Mapping[str, Any],
    classification: str,
    detail: str,
    lane_reading: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Compose one waiting request's lane-admission detail.

    With the view's reading in hand, the row states the allowance the lane
    publishes now, and keeps its stored sentence only as the record of what it
    said when it was written, dated by the moment it was recorded. Without a
    reading there is nothing current to report, so the stored sentence stands
    alone, dated; it is never shown undated, because an undated sentence read a
    day later is indistinguishable from a present one.
    """
    sentence, recorded_at = _stored_lane_sentence(record, classification)
    if lane_reading is None:
        if not sentence:
            return None
        when = recorded_at or "an unrecorded time"
        return {
            "detail": f"{detail} (recorded at {when})",
            "allowance": None,
            "source": "",
            "observed_at": None,
        }
    parts: list[str] = []
    composed = str(lane_reading.get("detail") or "").strip()
    if composed:
        parts.append(composed)
    observed_at = str(lane_reading.get("observed_at") or "").strip()
    if observed_at:
        parts.append(f"the lane document was read at {observed_at}")
    if sentence:
        when = recorded_at or "an unrecorded time"
        parts.append(f"the verdict recorded at {when} read: {sentence}")
    if not parts:
        return None
    return {
        "detail": "; ".join(parts),
        "allowance": lane_reading.get("allowance"),
        "source": str(lane_reading.get("source") or ""),
        "observed_at": observed_at or None,
    }


#: How long the revision a checkout's primary branch carried is reused. A sweep
#: classifies every live row within one pass, so a short window reads the branch
#: once for the whole pass and still notices a merge that lands between passes.
_PRIMARY_REVISION_TTL_SECONDS = 5.0

#: The ancestry answers already taken, keyed by the checkout, the delivered head
#: and the primary revision the answer was taken against. Ancestry of a fixed
#: pair is fixed, so an answer stays true until the branch moves, which changes
#: the key. Cleared wholesale at the limit rather than evicted one by one: the
#: entries are cheap to recompute and a sweep repopulates what it still needs.
_ANCESTRY_MEMO: dict[tuple[Any, ...], bool] = {}
_ANCESTRY_MEMO_LIMIT = 4096

#: The primary revision last read from each checkout, with the moment it was
#: read, so one pass over many rows of one project asks git once.
_PRIMARY_REVISION_MEMO: dict[tuple[Any, ...], tuple[float, str]] = {}


def _checkout_identity(checkout: Path) -> tuple[Any, ...]:
    """The cache key that names one checkout *instance* rather than one path.

    A path can be emptied and made a repository again — a worktree reclaimed
    and reused, a temporary tree replaced — and the new repository shares
    nothing with the old one but its name. The git directory's identity is what
    separates them, so a cached revision is never carried across the change.
    """
    try:
        entry = (checkout / ".git").stat()
    except OSError:
        return (str(checkout),)
    return (str(checkout), entry.st_dev, entry.st_ino)


def _primary_branch_revision(checkout: Path, moment: float) -> str:
    """The commit ``checkout``'s primary branch carries, or empty when unreadable."""
    key = _checkout_identity(checkout)
    cached = _PRIMARY_REVISION_MEMO.get(key)
    if cached is not None and 0 <= moment - cached[0] <= _PRIMARY_REVISION_TTL_SECONDS:
        return cached[1]
    revision = ""
    if checkout.is_dir():
        from reckon.crew import merge
        from reckon.crew.recovery import _resolve_commit

        try:
            branch = merge._current_branch(checkout)
        except merge.MergeError:
            branch = "HEAD"
        revision = _resolve_commit(checkout, branch)
    _PRIMARY_REVISION_MEMO[key] = (moment, revision)
    return revision


def _head_on_primary_branch(checkout: Path, head: str, moment: float) -> bool | None:
    """Whether ``head`` is reachable from ``checkout``'s primary branch.

    ``None`` is the answer whenever the question could not be asked — an
    unreadable checkout, an unresolvable head, a git failure — because a broken
    probe must not be reported as a merge that is owed.

    The answer is cached by the pair it was taken against. A sweep draws every
    live row and each row that is promoted asks the same two questions, so the
    cache is what keeps the branch read and the ancestry walk off the per-row
    path: a tick costs one ``rev-parse`` per checkout and one ancestry walk per
    distinct delivered head. The walk itself is the review store's own probe, so
    the repository has one answer to "is this commit reachable from that one"
    rather than a copy per caller.
    """
    primary = _primary_branch_revision(checkout, moment)
    if not primary or not head:
        return None
    key = (_checkout_identity(checkout), head, primary)
    cached = _ANCESTRY_MEMO.get(key)
    if cached is not None:
        return cached
    from reckon.crew import plan_review

    try:
        on_branch = plan_review._commit_is_ancestor(checkout, head, primary)
    except (OSError, ValueError):
        on_branch = None
    if on_branch is None:
        return None
    if len(_ANCESTRY_MEMO) >= _ANCESTRY_MEMO_LIMIT:
        _ANCESTRY_MEMO.clear()
    _ANCESTRY_MEMO[key] = on_branch
    return on_branch


def _delivered_head(
    record: Mapping[str, Any], *, row: Mapping[str, Any] | None = None
) -> tuple[Path | None, str, bool]:
    """The repository a run's head lands in, the head its row names, and whether it read one.

    The head comes from the run's own ledger row rather than from its worktree,
    because the row is what promotion wrote: the promoted revision when it
    recorded one, and otherwise the last commit it promoted. The row is found
    through the ledger's own ownership resolution, which is the same one
    promotion writes it under, so a run implementing one project's plan in
    another repository's checkout is still found.

    ``row`` is that row when the caller already holds it. The departure reader
    reads the row to choose a word, so re-reading it from a root the record
    does not name would answer about a ledger the caller never consulted.

    The third answer separates a row that was read from one that was not. A row
    read and naming no commit is a completion that delivered nothing — there is
    no head to place on a branch, so it owes no merge. A row that could not be
    read leaves the head unknown, which is an unverified landing rather than a
    settled one.
    """
    project = str(record.get("project") or "")
    run_id = str(record.get("run_id") or "")
    if not project or not run_id:
        return None, "", False
    from reckon.crew.node import claim_repository

    checkout = claim_repository(record)
    if row is None:
        try:
            from reckon.crew.pending_landing import _promotion_evidence

            root = ledger._run_ledger_root(project, str(record.get("repo") or ""))
            row = _promotion_evidence(project, run_id, root=root)
        except (OSError, ValueError, RuntimeError, ledger.LedgerError, CrewError):
            return checkout, "", False
    if not isinstance(row, Mapping) or str(row.get("run_id") or "") != run_id:
        return checkout, "", False
    promoted = str(row.get("promoted_revision") or "").strip()
    if promoted:
        return checkout, promoted, True
    commits = [str(commit).strip() for commit in (row.get("commits") or ())]
    return checkout, next((commit for commit in reversed(commits) if commit), ""), True


def _promoted_awaiting_merge(
    record: Mapping[str, Any],
    *,
    moment: float,
    row: Mapping[str, Any] | None = None,
) -> str:
    """The sentence for a promoted run whose merge is still owed, or empty.

    Two facts say a promotion's change is on no branch. ``crew complete --land``
    writes one record per landing under the crew home before it promotes and
    removes it only once the delivered head is on the primary branch, so a
    record that still exists marks a landing in flight; its status names repair
    when the pass recorded a merge conflict and a plain merge otherwise. The
    record alone is not enough: a promotion that ended before writing one leaves
    a ledger row and a head no branch carries, and a run reads landed only when
    its head is an ancestor of the primary branch. So the head's ancestry is
    asked whatever the record says, and it fails closed: when the branch, the
    head or the walk cannot be read, the landing is unverified rather than
    landed, because a reader who believes a landed row stops attending to the
    run.
    """
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return ""
    from reckon.crew import pending_landing

    try:
        record_path = pending_landing._record_path(run_id)
    except (OSError, ValueError):
        return ""
    pending = pending_landing._read(record_path)
    status = ""
    if pending is not None:
        status = (
            "awaiting-merge-repair"
            if pending.get("merge_conflict")
            else "awaiting-merge"
        )
    checkout, head, row_read = _delivered_head(record, row=row)
    if row_read and not head:
        # A completion that delivered no commits has nothing to place on a
        # branch, so it owes no merge and stays settled.
        return ""
    on_branch = (
        _head_on_primary_branch(checkout, head, moment)
        if checkout is not None
        else None
    )
    if on_branch is True:
        # A branch carries the head, so the run has landed and a record left
        # behind describes a merge that has since finished.
        return ""
    if on_branch is False:
        if status:
            return (
                "the run is promoted and awaits its merge: its pending landing "
                f"reads {status}"
            )
        return (
            "the run is promoted and awaits its merge: its delivered head is not "
            "on the primary branch"
        )
    if status:
        return (
            "the run is promoted and awaits its merge: its landing is unverified "
            f"and its pending landing reads {status}"
        )
    return (
        "the run is promoted and awaits its merge: its landing is unverified, "
        "the head's ancestry could not be read"
    )


#: The reading of a turn that ended before the worker acted. A print-mode worker
#: gets no turn after the one it is in, so a stream whose whole content is one
#: assistant message with no tool call is a run that stopped rather than one
#: that failed: nothing was attempted, nothing reported a fault, and the session
#: survives to continue. The text the message carried is the only account of
#: why the run stopped there, so the row quotes it.
ENDED_WITHOUT_ACTING = "ended-without-acting"

#: A message whose own words name a request that failed — a refused connection,
#: a prompt past the window — is not a premature end: continuing it would send
#: the same request again, so the row carries the error the message names.
_FIRST_TURN_ERROR_RE = re.compile(
    r"^\s*(?:API Error\b|Prompt is too long\b|Error:)", re.IGNORECASE
)

#: How much of a message a row quotes. The pane draws one line, so a long one is
#: clipped rather than left to overflow the cell it has to fit.
_QUOTED_TEXT_LIMIT = 200


def _quoted_stream_text(text: str) -> str:
    """One line of a worker's message, clipped, ready for a row to quote."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= _QUOTED_TEXT_LIMIT:
        return collapsed
    return collapsed[: _QUOTED_TEXT_LIMIT - 1].rstrip() + "…"


def _assistant_record_text(event: Mapping[str, Any]) -> str | None:
    """The text one assistant record carries, or None when it called a tool.

    A record holding a tool call answers None: the worker acted, and whatever it
    said beside the call is not the whole of its turn.
    """
    message = event.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, list):
        return None
    texts: list[str] = []
    for block in content:
        if not isinstance(block, Mapping):
            continue
        if block.get("type") == "tool_use":
            return None
        if block.get("type") == "text":
            value = str(block.get("text") or "").strip()
            if value:
                texts.append(value)
    return "\n".join(texts).strip()


def _record_carries_tool_result(event: Mapping[str, Any]) -> bool:
    """Whether one stream record answers a tool the worker called."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, list):
        return False
    return any(
        isinstance(block, Mapping) and block.get("type") == "tool_result"
        for block in content
    )


def _first_turn_without_action(record: Mapping[str, Any]) -> tuple[str, str] | None:
    """What a run's stream says it ended on, when one turn ended before acting.

    ``("premature", text)`` for a stream holding exactly one assistant record,
    no tool call and no error; ``("error", text)`` when that record, or the
    result after it, names an error; None for every other stream, including one
    whose single turn used a tool, which is a run that acted and so a different
    reading.

    The stream is read forwards and abandoned at the first record that
    contradicts the shape — a tool call, a tool result, a second assistant
    record — so a long stream costs only the records before that point. Only a
    dead run's stream is read, and only after every manifest, wait, phase and
    budget reading above has had its say.
    """
    found = _record_newest_stream(record)
    if found is None:
        return None
    text = ""
    assistant_records = 0
    try:
        with found[0].open("rb") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(event, Mapping):
                    continue
                kind = event.get("type")
                if kind == "assistant":
                    assistant_records += 1
                    if assistant_records > 1:
                        return None
                    said = _assistant_record_text(event)
                    if said is None:
                        return None
                    text = said
                elif kind == "user":
                    if _record_carries_tool_result(event):
                        return None
                elif kind == "result" and event.get("is_error"):
                    failure = str(event.get("result") or event.get("error") or "")
                    failure = " ".join(failure.split())
                    if not failure:
                        return None
                    return ("error", failure)
    except OSError:
        return None
    if assistant_records != 1 or not text:
        return None
    if _FIRST_TURN_ERROR_RE.match(text):
        return ("error", text)
    return ("premature", text)


def _stuck_verdict_for(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """Ask the drain view's stuck verdict about one pointer.

    Imported inside the function that uses it, because ``runs`` imports this
    module and a module-scope import would close the loop.
    """
    from reckon.crew import runs as runs_module

    return runs_module.stuck_verdict(record)


#: The phases a run holds before and while its worker writes. A pointer still in
#: one of these with no launch step and a stream that stopped is the reading
#: :func:`_settled_evidence` settles; every other phase already says what the
#: run is, or is past the work this reading is about.
SETTLE_PHASES = frozenset({"starting", "working"})


def _settle_quiet_after_seconds(record: Mapping[str, Any]) -> float:
    """The quiet bound this run's project is settled against, in seconds."""
    from reckon.crew import runs as runs_module
    from reckon import flight

    project = str(record.get("project") or "")
    config = (
        runs_module.resolved_tick_config(project)
        if project
        else flight.resolve().config
    )
    return flight.settle_quiet_after_seconds(config)


def _settled_evidence(
    record: Mapping[str, Any],
    *,
    alive: bool | None,
    worker_alive: bool | None,
    descendant_alive: bool | None,
    now_seconds: float,
    step_runner=None,
) -> dict[str, Any] | None:
    """The evidence that a live-looking pointer has nothing behind it, or None.

    A pointer reads live for two different reasons, and only one of them is a
    worker. A run whose launch step has left the scheduler and whose stream has
    stopped growing behind the recorded attempt clock is a run that ended without
    delivering, whatever its phase says: the pointer's launch writer set the
    phase and nothing will advance it, because the process that would have done
    so is gone. The other reason is a worker that is alive and quiet, which is a
    worker, so any positive liveness reading cancels this one.

    The bound is measured from :func:`_run_stream_quiet_seconds`, which caps the
    stream's silence at the attempt's own clock: a run resumed five minutes ago
    is young however old its predecessor's stream is. Nothing here concludes an
    end from age alone, which is why the step has to be gone, and why an
    unreadable scheduler leaves the pointer alone.
    """
    if str(record.get("phase") or "") not in SETTLE_PHASES:
        return None
    if alive is True or worker_alive is True or descendant_alive is True:
        return None
    quiet = _run_stream_quiet_seconds(record, now_seconds=now_seconds)
    bound = int(_settle_quiet_after_seconds(record))
    if bound <= 0 or quiet <= bound:
        return None
    if _launch_step_state(record, runner=step_runner) != LAUNCH_STEP_GONE:
        return None
    found = _record_newest_stream(record)
    return {
        "step_state": LAUNCH_STEP_GONE,
        "quiet_seconds": int(quiet),
        "quiet_after_seconds": bound,
        "stream": (
            str(found[0]) if found is not None else str(record.get("log_path") or "")
        ),
    }


def _wait_no_reader_will_run(
    fields: Mapping[str, Any], qualified_status: str
) -> dict[str, str] | None:
    """The declared wait a manifest carries that nothing can probe.

    A wait can be declared beside a working status rather than the declared
    wait, with its probe written as prose naming a scheduler job instead of as
    an argument vector. The waiting reader acts only on a manifest whose status
    is the declared wait, and the reader that runs a probe refuses this shape,
    so neither sweep nor resume lifts the run: nothing outside a coordinator
    can act on the declaration at all. The status word and the probe text are
    returned together, because they are the coordinator's whole repair.
    """
    declared_probe = str(fields.get("wait_probe") or "").strip()
    declared_file = str(fields.get("wait_file") or "").strip()
    condition = str(fields.get("wait_condition") or "").strip()
    if not (declared_probe or declared_file or condition):
        return None
    refusal = _wait_probe_shape_refusal(fields.get("wait_probe")) or (
        _wait_file_shape_refusal(fields.get("wait_file"))
    )
    if not refusal:
        return None
    declared = declared_probe or declared_file or condition
    return {
        "status": qualified_status,
        "wait": declared,
        "refusal": refusal,
    }


def first_reported_line(*texts: str) -> str:
    """The first non-empty line of the launcher's own report, or ``""``.

    A refusal announces itself on its first line and what follows is the
    reporter's own retry or stack detail, so the first line is the cause a
    reader acts on where the tail is only the tail's fate. One reader serves
    every launch reading — a launch failure's recorded ``stderr_tail`` and a
    resume's launcher log — so the two cannot come to disagree about which line
    of the same log is the reason.
    """
    for text in texts:
        for line in str(text or "").splitlines():
            stripped = line.strip()
            if stripped:
                return stripped[:500]
    return ""


def _resume_without_a_started_turn(
    record: Mapping[str, Any], *, now_seconds: float
) -> dict[str, Any] | None:
    """A resumed attempt whose worker has begun no turn, or None.

    Deferred: the resumption module imports this one for the wait producer
    bound, so the read is taken where it is used rather than at load.
    """
    from reckon.crew.resumption import resume_without_a_started_turn

    return resume_without_a_started_turn(record, now_seconds=now_seconds)


def classify_pointer(
    record: Mapping[str, Any],
    *,
    stale_after_seconds: int = LOG_STALE_AFTER_SECONDS,
    now_seconds: float | None = None,
    condition_test: Callable[[Mapping[str, Any], Mapping[str, Any]], Any] | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
    lane_reading: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify one live pointer, without touching it.

    Pure and read-only, so the same judgement serves an MCP read and
    :func:`recover`. Liveness is established at the moment of use: when the
    record's launching host is this host the process table is asked now, and
    otherwise the stored answer is carried and marked unproven. The recorded
    launching host is the pointer's ``launcher_host`` field, spelled with
    ``socket.gethostname()`` on the machine that launched the run. Delivery
    comes from the manifest's status, because a terminal stream event only says
    the worker's turn ended. It does not say the node completed successfully.

    ``pointers`` is the live-pointer snapshot a view is classifying several
    rows from, so recognising an already-dispatched review reads that snapshot
    instead of listing the directory once per row. A caller with one record and
    no snapshot passes none and every read is taken itself.

    ``lane_reading`` is the one reading of the lane document a view took for the
    whole response it is composing. A request that is waiting on a lane records
    the sentence the dispatcher composed at that moment, and replaying it later
    reports the row against a lane that has moved since. Given the view's own
    reading, the row's lane-admission detail is composed from it; the stored
    sentence is kept beside it, dated by the moment it was recorded, so a reader
    can still see what the row said when it was stored.
    """
    run_id = str(record.get("run_id") or "")
    phase = str(record.get("phase") or "")
    # Read once here because the manifest read records when it happened, and
    # every reading below is ordered against the same instant.
    moment = _utc_seconds() if now_seconds is None else float(now_seconds)
    manifest = Path(str(record.get("manifest_path") or ""))
    manifest_file_present, manifest_present = _run_chain_manifest_freshness(record)
    # The memo is keyed on the files this classification reads, so it is
    # resolved from the same paths the reads below use: a key taken from a
    # differently resolved path would describe a read nobody made.
    memo = _read_classification_memo(record)
    memo_inputs = _classification_inputs(
        record, Path(str(record.get("log_path") or ""))
    )
    memo_key = _classification_key(memo_inputs)
    memo_fresh = memo.get("key") == memo_key
    manifest_data: dict[str, Any] = {}
    manifest_error = ""
    manifest_digest: str | None = None
    manifest_text = ""
    if manifest_present and memo_fresh:
        served_manifest = memo.get("manifest")
        if isinstance(served_manifest, Mapping):
            manifest_text = str(served_manifest.get("text") or "")
            manifest_data = dict(served_manifest.get("data") or {})
            manifest_digest = served_manifest.get("digest")
            manifest_error = str(served_manifest.get("error") or "")
            _remember_manifest_size(
                _manifest_size_key(record, manifest),
                int(served_manifest.get("size") or 0),
                moment,
            )
            manifest_present = bool(served_manifest.get("present"))
        else:
            manifest_present = False
    elif manifest_present:
        try:
            manifest_text = manifest.read_text()
            manifest_data = parse_manifest(manifest_text)
            # A content digest lets a watcher tell a rewrite that changed
            # something from a touch that did not. Computed from the same read
            # that parsed the status, so the digest and the verdict can never
            # describe different versions of the file.
            manifest_digest = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
            # The last size a readable manifest had, with the moment of this
            # read, so a later read that finds the file smaller recognises a
            # truncating rewrite earlier than the mtime signature would.
            _remember_manifest_size(
                _manifest_size_key(record, manifest),
                len(manifest_text.encode("utf-8")),
                moment,
            )
        except (OSError, ManifestParseError) as exc:
            # The file exists but no reader can judge it: an unreadable file is
            # a condition of the delivery, not an exception in the classifier.
            # Collecting it here keeps the refusal text (the parse error) in a
            # channel the classification branches read, so a manifest that
            # declares a format and is not readable degrades to its own outcome
            # rather than escaping this function and failing every ticker
            # refresh for every session.
            manifest_error = str(exc)
        memo["manifest"] = {
            "text": manifest_text,
            "data": manifest_data,
            "digest": manifest_digest,
            "error": manifest_error,
            "size": len(manifest_text.encode("utf-8")),
            "present": True,
        }
    manifest_reported_status = str(manifest_data.get("status") or "").strip().lower()
    # The orientation write is the first thing every dispatch writes: the tree,
    # the base revision and the write paths, before any status exists. A body
    # carrying those keys and no readable status is a run in progress, not a
    # delivery a reader has to repair, so it reaches the unwritten handling
    # beside the template. The body is read whole because the status is required
    # before any field reaches the classifier, so a reader that refused it may
    # have refused a file whose only sin was being one minute old.
    manifest_unwritten = manifest_status_is_template(
        manifest_reported_status
    ) or _carries_orientation_write(manifest_text, manifest_data)
    # The dispatch contract prints all terminal choices as a placeholder. It
    # is evidence that the worker never wrote a verdict, not a fourth spelling
    # of one, so no terminal predicate may see it as delivered state.
    manifest_status = "" if manifest_unwritten else manifest_reported_status
    manifest_derived = str(manifest_data.get("derived") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if manifest_derived:
        # A recovery artifact preserves evidence; it is not delivery by the
        # worker and therefore cannot satisfy the promotion precondition.
        manifest_present = False
        manifest_digest = None
    manifest_commits = list(manifest_data.get("commits") or [])
    manifest_blockers = list(manifest_data.get("blockers") or [])
    needs_help = manifest_data.get("needs_help")
    # Completed runs retain the same history count as interrupted ones even
    # when a repair rewrote the manifest without its earlier commit citations.
    commits_beyond_base = (
        _commits_beyond_base(record)
        if manifest_status in TERMINAL_MANIFEST_STATUSES
        else 0
    )
    # Liveness is read at the moment it is used, not carried from the fleet
    # read that loaded the pointer, through the one host-gated reading every
    # consumer shares.
    alive, liveness_proven = local_liveness(record)
    local_reading = liveness_proven
    # The worker record is read again for the descendant check below, which
    # asks whether anything runs under the worker: that answer is about the
    # pid's children rather than about the run's liveness.
    worker_alive = _worker_record_liveness(record)
    # Whether anything runs under the worker is the second half of the same
    # question, so it is read here rather than by each consumer: the pid asked
    # is the process the work happens in, which for a supervised launch is the
    # worker the supervisor spawned and not the pointer's own pid. A supervisor
    # holds its worker as a child for as long as it lives, so asking the
    # pointer's pid whether anything runs below it would answer yes for every
    # supervised run and tell a reader nothing. A pid is worth asking about
    # only on the host that issued it: a run launched elsewhere asks nothing,
    # and the row then carries no descendant reading rather than a foreign
    # process table's opinion of some other machine's pid.
    worker_pid: int | None = None
    if local_reading and alive is True:
        worker_pid = _worker_record_pid(record) if worker_alive is True else None
        if worker_pid is None:
            worker_pid = _int_or_none(record.get("pid"))
    descendant_alive = _live_descendant(worker_pid) if worker_pid is not None else None
    # The run's own supervisor records the worker's exit in the run directory,
    # and that account survives a pointer nobody updates and a pid no machine
    # but the launching one can look up. It is consulted only where the process
    # table has not answered that the worker is still there, because a resumed
    # attempt reuses the run directory and the record an earlier attempt left
    # behind must not call the new worker dead. Where the pid cannot answer, the
    # record is the proof of the end that a bare pid never was, so the run stops
    # being inferred dead from a missing process and is read from its record.
    exit_record = _run_exit_record(record)
    ended_exit = exit_record if exit_record is not None and alive is not True else None
    if ended_exit is not None:
        alive = False
    forced_exit = ended_exit.get("forced_exit") if ended_exit else None
    current_attempt = _current_attempt_number(record)
    supervisor_stop_reason = (
        str(forced_exit.get("reason") or "unspecified")
        if isinstance(forced_exit, Mapping)
        and (current_attempt is None or ended_exit.get("attempt") == current_attempt)
        and manifest_status not in TERMINAL_MANIFEST_STATUSES
        else ""
    )
    # A review run whose worker has ended is read from the review it filed
    # rather than from the working word its manifest may still carry: the
    # supervisor files each delivered record into the store and records where,
    # and that receipt outlives a manifest the worker never advanced. Computed
    # from the pointer and the attempt marker alone, so the readings below that
    # withdraw a predecessor's manifest word cannot take this evidence with
    # them.
    filed_review = _filed_review_record(record, alive=alive)
    # A review's record is its whole deliverable, and the record outranks the
    # run's own manifest. A reviewer's manifest is rewritten in place, so a
    # reader can meet it mid-write and find no field it can parse; the filed
    # record still answers what the run delivered, and reading the unparseable
    # file instead drew a help row for a review that needed nothing. The
    # supervisor's filed receipt is asked first because it is the run's own
    # account; when there is none — a duplicate or a promoted review whose
    # record reached the store by another path — the store's delivery predicate
    # answers the same question, and every reading below that would name the
    # run as halted is withheld by this one.
    stored_review_record = (
        filed_review is None
        and alive is False
        and _pointer_role(record) == REVIEW_ROLE
        and _stored_review_record_delivered(record)
    )
    # A manifest a previous attempt wrote is not this attempt's report; while the
    # current attempt lives or moves the run is read from that liveness rather
    # than from the old status word. Computed here, after the exit record has
    # narrowed liveness, so a run whose attempt recorded its own end is never
    # revived by the guard.
    manifest_predates_attempt = _manifest_is_the_predecessor_attempts_report(
        record,
        manifest,
        manifest_status=manifest_status,
        alive=alive,
        worker_alive=worker_alive,
        now_seconds=moment,
    )
    # The liveliest stream the run has, taken through the shared reader, so a
    # resumed or lane-changed run is aged against what it is writing now rather
    # than the first file the pointer named. Absent a non-empty stream the
    # pointer's own log path is still used, so an empty stream file keeps
    # reporting its own age rather than none at all.
    stream_reading = _record_newest_stream(record)
    log = Path(str(record.get("log_path") or ""))
    if stream_reading is not None:
        log = stream_reading[0]
    age = None
    if log.is_file():
        age = max(0, int(_utc_seconds() - log.stat().st_mtime))
    # Superseded-by-newer-activity applies to an ordinary non-terminal report
    # that is not yet a verdict. A declared wait is different: the manifest is
    # the authority for what the worker is parked on, and its process may stay
    # alive briefly or exit immediately without changing that condition.
    # Terminal-looking reports are handled below: the live process outranks
    # every worker-reported outcome regardless of file recency, and the
    # manifest becomes authoritative when that process exits.
    if (
        manifest_status
        and manifest_status not in TERMINAL_MANIFEST_STATUSES
        and manifest_status != WAITING_STATUS
        and alive is True
        and log.is_file()
        and manifest.is_file()
        and log.stat().st_mtime_ns > manifest.stat().st_mtime_ns
    ):
        manifest_present = False
        manifest_data = {}
        manifest_digest = None
        manifest_status = ""
        manifest_commits = []
        manifest_blockers = []
        needs_help = None
    if manifest_predates_attempt:
        # The manifest is the predecessor attempt's report, so this attempt has
        # delivered no verdict yet. Its word is dropped, so every reading below
        # classifies from the current attempt's liveness rather than from an
        # outcome that attempt never reached, and raises no blocked duty.
        #
        # The pointer's own liveness goes with it. Inside the resume window the
        # pid it carries belongs to the attempt before this one, so a table that
        # reports it gone is reporting the predecessor's end, not this attempt's;
        # read as this attempt's it falls to the arm that names an abandoned run
        # for a run whose attempt has only just started. Liveness is therefore
        # left unknown here and the attempt is read from its own clock, exactly
        # as a run on another host is. An attempt that recorded an end of its own
        # never reaches this point: the deferral that gates it stands down for
        # any attempt with a worker or exit record of its own.
        manifest_present = False
        manifest_data = {}
        manifest_digest = None
        manifest_status = ""
        manifest_reported_status = ""
        manifest_commits = []
        manifest_blockers = []
        needs_help = None
        # Liveness follows the word, for the reason the block above states.
        alive = None
        worker_alive = None
    # A provider refusal makes an otherwise-abandoned run a block: the process
    # is gone but the stop is triageable (a named backend, limit and reset) and
    # resumable once the limit lifts. Detected from the same stream observe
    # reads, so the two paths agree.
    with _memo_published(record, memo):
        budget = _stream_budget(record)
    refusal_block = (
        _refusal_block(record, budget)
        if budget is not None and budget.get("refusal")
        else None
    )
    # A spent lane writes retries, not a refusal event; its mid-flight shape is
    # read alongside the refusal and only when no refusal already explains the
    # stop, so the two dead-lane readings never compete for the same run. The
    # budget is resolved once above, so both gates share a single stream read. A
    # background wait is checked only when neither already explains the stop:
    # all three name a process that is gone but resumable, and the lane reason
    # is the most triageable of the three when more than one is present.
    retry_block = (
        _stream_retry_block(record, budget)
        if budget is not None and not budget.get("refusal")
        else None
    )
    # Terminal retry exhaustion on an unmetered lane: the budget block carries
    # lane_backpressure and a retry count where the metered exhaustion carries
    # a refusal, so the two dead-lane readings stay on their own gates and a
    # live or recovered run never reaches a block through either.
    exhaustion_block = (
        _stream_exhaustion_block(record, budget)
        if budget is not None and not budget.get("refusal")
        else None
    )
    # A rejected rate-limit window is a hold time lifts, not a refusal a person
    # resolves: the event names the window and its reset, so the run pauses
    # until the window turns over rather than blocking for a coordinator.
    budget_hold = _budget_hold_block(record, budget)
    with _memo_published(record, memo):
        background_wait = (
            None
            if (refusal_block or retry_block or budget_hold)
            else _background_wait_signal(record)
        )
    # A refusal at admission is read from the stream's own marks, not from the
    # budget block: it is not a spend refusal — nothing was requested — and the
    # block carries no budget to refuse from. It is resolved here so the
    # dead-process chain consults the stream once for the shape. Only a run whose
    # process is gone can reach that arm, so the read is taken only when it can
    # be used: a live run never pays for a scan whose verdict the chain discards.
    admission_refusal = (
        None
        if (
            refusal_block
            or retry_block
            or exhaustion_block
            or budget_hold
            or alive is not False
        )
        else _admission_refusal(record, memo=memo)
    )
    terminal = phase in ("complete", "failed")
    # A manifest that is not this attempt's report declares no wait for it: the
    # declaration belongs to the attempt that wrote it, which has ended.
    wait = (
        _manifest_wait(
            manifest_data,
            manifest,
            now_seconds=moment,
            stale_after_seconds=stale_after_seconds,
            stream_mtime=_run_stream_mtime(record),
            previous_lift=record.get("auto_resume"),
        )
        if manifest_present
        else None
    )
    if wait is not None and not wait["valid"]:
        # An incomplete wait declaration is a reading failure carried on the
        # row whatever the process state: a gone run reads unreadable from it,
        # a live run reads running from liveness with the same text beside it,
        # so both readings share one refusal instead of each arm re-deriving it.
        manifest_error = str(wait["error"])
    wait_observation: dict[str, Any] | None = None
    # The evidence behind a producer-gone reading, carried on the row so the
    # obligation can name the probe, the value it is stuck on and for how long.
    wait_verdict: dict[str, Any] | None = None
    if wait is not None and wait["valid"]:
        observe_condition = (
            _run_wait_condition_probe if condition_test is None else condition_test
        )
        try:
            wait_observation = _wait_condition_observation(
                observe_condition(record, wait),
                terminal_values=list(wait["terminal"]),
            )
        # A probe is untrusted external input. Any ordinary fault says nothing
        # about either the condition or the worker, so it becomes unknown and
        # the run stays waiting; abandoned remains reserved for proof of death.
        except Exception as exc:  # noqa: BLE001
            wait_observation = {
                "state": "unknown",
                "observed": "unavailable",
                "answered": False,
                "detail": f"condition probe could not answer: {exc}",
            }
        # The wait is judged against itself here, before any arm reads it: the
        # horizon it declared, or the limit the scheduler reports for the job
        # its probe names when that probe asked for it. A declaration that
        # names no such limit keeps the reader's default, so the exemption is
        # the scheduler's own number and not a general reprieve from the clock.
        # A probe naming a job cancelled with no elapsed time is reported as
        # suspect — not terminal — because that state names the allocation's
        # cancellation rather than the end of what the wait is on.
        wait = _wait_judged_against_itself(
            wait,
            wait_observation,
            horizon_declared=any(
                field in manifest_data for field in _WAIT_HORIZON_FIELDS
            ),
        )
        if wait.get("suspect_probe"):
            wait_observation = {
                **wait_observation,
                "state": "unknown",
                "detail": (
                    f"{wait['suspect_probe']['detail']}; no terminal state has "
                    "been reported for this wait"
                ),
            }
    # A live worker may hold no written verdict yet, because the reader caught
    # its manifest between a rewrite's truncate and write. That is not a
    # delivery a reader must repair, but naming it unwritten in that instant
    # makes a working run flicker, so the reading is held back while the file is
    # clearly mid-rewrite. Past that window a live run whose manifest still
    # carries no readable verdict is genuinely unwritten, which keeps the
    # word's purpose. An absent manifest is deliberately left alone: a live run
    # with no manifest at all is already classified by the stall and liveness
    # arms, and re-labelling it here would take that reading away from it.
    if alive is True:
        if _absence_of_a_verdict_is_transient(record, manifest, manifest_error, moment):
            manifest_unwritten = False
        elif manifest_present and not manifest_reported_status and bool(manifest_error):
            manifest_unwritten = True
            manifest_status = ""
    terminal_at = None
    terminal_age_seconds = None
    # A terminal manifest is provisional while a worker that could have
    # superseded it is alive. The pointer's own pid proves that on the host that
    # launched the run, but a resumed attempt often carries no such proof: the
    # run directory and its manifest are reused, and the pointer's process
    # reading can be left unproven, so the stale verdict would otherwise be read
    # as delivery — a working run counted as unpromoted and offered a promotion
    # that would delete its live pointer. The worker's own record is the second
    # proof: a worker launched after the manifest was last written cannot have
    # written it, so a terminal status still on the file belongs to the
    # superseded attempt. Only the launch time is compared; a worker started
    # before the manifest keeps the classification its record already earns.
    superseded_manifest = (
        alive is not True
        and worker_alive is True
        and _worker_launched_after_manifest(record, manifest)
    )
    # The liveness test is hoisted above the chain as one verdict, and every
    # reading that could call a run unreadable — a present-but-unparseable
    # manifest or an incomplete wait declaration — consults it here rather than
    # testing liveness for itself, so the guarantee cannot decay into per-arm
    # guards as manifest readings are added.
    #
    # A reading of unknown is not a reading of gone. The pid a run carries is
    # meaningful only on the host that issued it, so a run launched elsewhere
    # answers unknown to this reader's process table — most often because the
    # producer classifying a fleet sits on a different login node than the
    # worker it launched. Treated as gone, that silence reaches the unreadable
    # arm while the worker is mid-write, and a working run is drawn halted. The
    # run's own stream is what settles it, exactly as the orientation-write
    # exemption settles the same unknown: an assistant turn written inside the
    # stall window is a run in motion, and one in motion is not gone. No second
    # window is introduced — the stream reading is the shared helper the
    # stall clock already stands on. A process observed to have ended is gone
    # whatever its stream holds, so only an unknown reading consults the stream.
    process_gone = alive is False or (
        alive is None and not _newest_stream_in_motion(record, now_seconds=moment)
    )
    # The same three-way reading the stalled detail states, taken here from the
    # same evidence so the two surfaces cannot call one run alive and gone at
    # once. The offer of a resume is gated on it rather than on ``process_gone``,
    # which is true of an unproven reading as well as of an observed end:
    # resuming on an unproven reading is the reading's most expensive misread,
    # because nobody observed the process the resume is predicated on.
    process_reading = _process_reading(
        alive, liveness_proven=liveness_proven, exit_record=ended_exit
    )
    # A delivered run is deferred — held at ``running``, owing no review — while
    # the worker that wrote its verdict may still be finishing. That reading was
    # taken from ``alive is True`` alone, which is proven only on the host that
    # issued the pid; a producer classifying the fleet from another node reads a
    # worker's liveness as unknown, so a delivered worker still in its final
    # turn read ``scoring`` and raised a review duty the reflex was about to
    # discharge itself. So for a delivered (``complete``) manifest the deferral
    # consults the hoisted verdict rather than liveness alone: it answers the
    # question the deferral means to ask — is the worker gone — from the process
    # table where it can and from the run's own stream where it cannot. The
    # stream-aware verdict holds only that verdict; every other terminal word
    # defers on proven liveness alone, so a moving stream never hides a blocked
    # or failed stop.
    #
    # The exit record is the other half of the question, and it crosses nodes on
    # the shared home where a pid cannot. It is folded into the hoisted verdict:
    # a present record forces ``alive`` to false, so ``process_gone`` is true
    # and the deferral does not fire. An exited worker on another node therefore
    # reads ``scoring`` at once rather than waiting a quarter of an hour for its
    # stream to pass the stall window.
    # A terminal verdict is provisional while its writer is provably alive: a
    # worker that is still running outranks the status word on its file. A
    # superseded manifest is deferred for the same reason whatever its word,
    # because that verdict belongs to a previous attempt and says nothing about
    # the one now running.
    #
    # The stream-aware term is the delivered verdict's alone. A ``complete``
    # manifest whose worker sits on another node — liveness unknown, but the
    # stream moving and no exit record — is still finishing its final turn, so
    # holding it at ``running`` keeps a review duty off a worker the reflex is
    # about to release. A ``blocked`` or ``failed`` verdict is not a delivery:
    # it is the stop itself, and holding it at ``running`` on the strength of a
    # moving stream would hide that stop from every reader — most sharply from
    # promotion, where it would carry a blocked run with a live session past the
    # resume-path refusal it must still meet while deleting the pointer a resume
    # needs. Only a proven-alive process, not a moving stream, defers those.
    # The word the attempt itself wrote is the exception, and it is narrow. A
    # worker that wrote an interim ``blocked`` and went on writing has not
    # stopped, so a reader sent to that word is sent to a blocker the worker is
    # still working through. The term needs the manifest to postdate the
    # attempt's own start, so a word carried over from the attempt a resume
    # replaced, or written by the coordinator's repair beside it, is not deferred
    # by it; and it needs the stream to be moving, so a stop nobody is writing
    # any more is still the stop it is.
    own_terminal_word_provisional = (
        alive is None
        and not process_gone
        and _current_attempt_number(record) is not None
        and not _manifest_predates_the_current_attempt(record, manifest)
    )
    deferred_outcome = manifest_status in TERMINAL_MANIFEST_STATUSES and (
        alive is True
        or superseded_manifest
        or (manifest_status == "complete" and not process_gone)
        or own_terminal_word_provisional
    )
    interruption = None
    interruption_commits = 0
    if manifest_status not in TERMINAL_MANIFEST_STATUSES:
        interruption, interruption_commits = _interruption_evidence(
            record,
            phase=phase,
            process_alive=alive,
            liveness_proven=liveness_proven,
            exit_record=ended_exit,
        )
        commits_beyond_base = interruption_commits
    # A worker whose end the run itself recorded — the supervisor's exit
    # record, not an inference from a vanished pid — and whose worktree carries
    # commits past its base while the manifest still reads a working status
    # delivered work whose verdict word was never written. The end is a
    # receipt, the worktree holds the work, and nothing about the stop is
    # ambiguous, so the run reads as its own state rather than as a block: the
    # coordinator replaces the missing verdict and the work lands through the
    # ordinary gate. An interruption claims a death nothing recorded and stays
    # its own reading, because a killed worker's remedy is its surviving
    # session rather than a verdict word.
    exited_unfinished = False
    if (
        alive is False
        and interruption is None
        and ended_exit is not None
        and manifest_status in NON_TERMINAL_MANIFEST_STATUSES
    ):
        commits_beyond_base = _commits_beyond_base(record)
        exited_unfinished = commits_beyond_base > 0
    review: dict[str, Any] | None = None
    review_error = ""
    if manifest_status == "complete" and not deferred_outcome:
        served_review = memo.get("review") if memo_fresh else None
        if isinstance(served_review, Mapping):
            stored_review = served_review.get("record")
            review = dict(stored_review) if isinstance(stored_review, Mapping) else None
            review_error = str(served_review.get("error") or "")
            # The files that answer was read past travel with it: a served
            # classification made no read, and without these a later derivation
            # of the same fleet reports no finding while the sweep that wrote
            # the memo named the path.
            for finding in served_review.get("findings") or ():
                note_read_failure(finding)
        else:
            # The read's own findings are captured here so the memo can carry
            # them, then noted to the region the caller opened around this call.
            with collect_read_failures() as read_failures:
                review, review_error = _stored_review(record)
            memo["review"] = {
                "record": review,
                "error": review_error,
                "findings": [dict(entry) for entry in read_failures],
            }
            for finding in read_failures:
                note_read_failure(finding)
    review_complete = _review_is_complete(review)
    # The branch that decides whether the run still owes a review is the only
    # one that pays for recognising a dispatched review, so the pair starts
    # empty and every other row carries it empty.
    in_flight_review: tuple[str, str] = ("", "")
    # A manifest's terminal word is the run's outcome unless something on disk
    # still contradicts it (a live process, a superseded body, or a completion
    # whose process end cannot be proven). Named once because the pre-spawn
    # reading below is bounded by it as well: a pointer whose phase was last
    # written at launch must not outrank an outcome the worker wrote after.
    terminal_verdict = (
        manifest_status in TERMINAL_MANIFEST_STATUSES and not deferred_outcome
    )
    if terminal_verdict:
        terminal_seconds = manifest.stat().st_mtime
        terminal_at = (
            datetime.fromtimestamp(terminal_seconds, tz=UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        terminal_age_seconds = max(0, int(moment - terminal_seconds))

    # Observation and recovery share the same orientation verdict. Work in
    # motion is still classified from liveness before any delivered outcome.
    orientation_record = dict(record)
    if manifest_status == "complete" and not deferred_outcome:
        from reckon.crew.dispatch_sessions import _apply_orientation_check

        if memo_fresh and isinstance(memo.get("orientation_check"), Mapping):
            orientation_record["orientation_check"] = memo["orientation_check"]
        reported_orientation = manifest_data
        prior_orientation = orientation_record.get("orientation_check")
        issued_orientation = {
            "orientation_worktree": str(record.get("worktree") or ""),
            "orientation_base_sha": str(record.get("base_sha") or ""),
            "orientation_write_paths": (record.get("node") or {}).get("write_paths")
            or [],
        }
        recheck_without_echoes = (
            isinstance(prior_orientation, Mapping)
            and prior_orientation.get("matched") is False
            and not any(manifest_data.get(name) for name in issued_orientation)
        )
        if recheck_without_echoes:
            # Optional echoes can be absent from a later attempt's manifest.
            # Recheck a retained refusal against the issued tree and commits.
            reported_orientation = {**manifest_data, **issued_orientation}
        _apply_orientation_check(
            orientation_record, None, reported=reported_orientation
        )
        if recheck_without_echoes:
            orientation_record["orientation_check"]["echoes_absent"] = True
        memo["orientation_check"] = orientation_record.get("orientation_check")
    orientation_check = orientation_record.get("orientation_check")

    # Classification order: the process is consulted before the manifest
    # reading. A worker whose process is alive is classified from that life and
    # never as unreadable, so a strictness added for manifests at rest cannot
    # misreport work in progress; the manifest and its status become
    # authoritative only once the process is gone.
    marker = None
    needs_help_complete_value = None
    session_refusal: dict[str, str] | None = None
    # Set only by the premature-end arm below, and read by the recovery reading
    # so a turn that ended before the worker acted carries the premature end
    # rather than the abandoned word its dead process would otherwise give it.
    premature_end: tuple[str, str] | None = None
    # Set only by the launch-failure arm below: the first line of the launch
    # error, so a reader of an obligation sees the cause without opening the
    # launch log it was recorded in. None means the launch recorded no error to
    # quote, which is a different reading from an error whose text is empty.
    launch_error: str | None = None
    # Set only by that same arm: the launch recorded an end before a model was
    # reached, which is the fact a remedy turns on. A stranded launch also reads
    # ``launch-failed`` but recorded no end at all, so the two are not the same
    # reading and the duty must not treat them alike.
    ended_during_launch = False
    # Set only by the settle arm below: the evidence a pointer that read live
    # with no worker behind it carried, so the row says what was measured
    # rather than only that something was concluded.
    settled: dict[str, Any] | None = None
    # The request phase vocabulary is owned by the admission module, which
    # imports the recovery readers at module level; naming it here at import
    # time would close that loop, so it is named where it is read.
    from reckon.crew.queue_admission import (
        BLOCKED_UPSTREAM_PHASE,
        HELD_PHASE,
        QUEUED_PHASE,
        WAITING_UPSTREAM_PHASES,
    )

    # The one stuck verdict every surface reads. The pass history is read
    # through its own memoised reader, so a view classifying many requests
    # parses the log once and every row is judged from the same reading,
    # exactly as the drain view and the stop hook judge it.
    stuck = _stuck_verdict_for(record) if phase else None

    # A pre-spawn launch whose phase says it has not started is not waiting to
    # start on that label alone: the pre-spawn reading needs a launch that has
    # spawned nothing, and the liveness arms read the rest — a launch whose
    # worker has come and gone from that worker's own liveness and output, which
    # is a failed launch the admission pass then releases or returns to the
    # queue.
    #
    # The pre-spawn phrase is the launcher's label and a stale one, so it cannot
    # be trusted alone. A run that reached its worker carries a pid, a worker
    # record, a stream or a launch log, and any of those outranks the label:
    # reading them as a request that has not started held a refused, unreadable
    # or dead run at ``running`` for as long as its pointer lived, and left
    # ``fleet_verdict`` free to match the same row abandoned, so one row
    # stated two outcomes and neither surface could be acted on. A pointer
    # already recorded dead is not waiting to start either, whatever label it
    # still carries: a killed run keeps the phase it held when it died, so
    # honouring the label there would let a pre-spawn word outrank the process.
    #
    # A pointer carrying a manifest is not waiting to start either, whatever its
    # phase label still says and even when it shows no spawn evidence: the
    # manifest is the worker's own record, written only by a worker that was
    # spawned, so a launch whose label never advanced would otherwise read as a
    # claim awaiting a worker for as long as it lived and its manifest's outcome
    # would never be read. The manifest and its status decide the reading,
    # exactly as they do for a pointer in any other phase.
    #
    # A manifest carrying a verdict is the same kind of receipt, and that
    # precedence is applied below as well: ``pre_spawn_reads_as_claim`` withholds
    # the claim as soon as the manifest reaches a terminal status, so a completed
    # run whose pointer still reads ``starting`` is read from its manifest,
    # exactly as a queued request that recorded a launch clock is read from its
    # liveness rather than its label.
    pre_spawn_waiting = (
        phase in _PRE_SPAWN_PHASES
        and alive is not False
        and not _spawn_evidence(record)
        and not manifest_present
        and not terminal_verdict
        and not _stranded_launch(record, now_seconds=moment)
    )
    # A pre-spawn phase is a reading of a claim, and a claim is all it is: the
    # manifest is written by the worker the claim is waiting for, so a pointer
    # whose manifest already carries a verdict word has delivered and is read
    # from it. Without that precedence the phase label outranked every arm
    # below, and a completed run left at its launcher's last phase read as
    # running — invisible to the reader that dispatches the review a scoring
    # run owes, which is what the phase reading was never about.
    pre_spawn_reads_as_claim = (
        pre_spawn_waiting and manifest_status not in TERMINAL_MANIFEST_STATUSES
    )
    # A parked phase is the launcher's statement that the request is waiting to
    # start, and it means that only while the pointer records no worker: a pid
    # or a launch clock on a queued request is a request that has launched, and
    # its liveness rather than its old label decides the reading. Without this
    # a phase label could not be left behind, and a launched request whose
    # label had not yet advanced read as the wait it had already passed.
    launched = bool(record.get("pid")) or bool(record.get("launched_at"))
    if phase in WAITING_UPSTREAM_PHASES and not launched:
        classification = phase
        # A request held on a section it waits for is stored, not launched, and
        # no lane slot will release it: what releases it is the upstream section
        # landing, which the admission pass reads back from this same pointer.
        # The two waiting phases are told apart because their remedies differ --
        # one is released by time, the other never is.
        waits = [str(ref) for ref in record.get("waits") or ()]
        waiting_on = ", ".join(waits) or "an upstream section"
        if phase == BLOCKED_UPSTREAM_PHASE:
            detail = str(record.get("reason") or "") or (
                f"a section this request waits on can no longer land: {waiting_on}"
            )
            action = f"recover or drop this request: {waiting_on}"
        else:
            detail = str(record.get("reason") or "") or (
                f"waiting for {waiting_on} to land"
            )
            # A section owns every run that names it, so a request can wait on
            # it while one of those runs ends failed. The pass that judged the
            # wait recorded the runs still on their way, and naming them is
            # what tells this row apart from one whose section is gone.
            working = [str(run) for run in record.get("upstream_live") or () if run]
            if working:
                detail += f" ({', '.join(working)} live on it)"
            # The admission pass classes the wait by what could release it, so
            # the account a reader shows is derived from that class rather than
            # parsed back out of the refs.
            wait_detail = str(record.get("wait_detail") or "")
            if wait_detail:
                detail = wait_detail
            action = f"wait for {waiting_on} to land"
    elif phase == HELD_PHASE and not launched:
        classification = HELD_PHASE
        hold = record.get("queue_hold")
        reason = str(hold.get("reason") or "") if isinstance(hold, Mapping) else ""
        detail = "request held before launch"
        if reason:
            detail += f": {reason}"
        action = f"reckon crew queue release --run {run_id}"
    elif phase == QUEUED_PHASE and not launched:
        classification = "queued"
        session_refusal = _queued_failure_remedy(record)
        if session_refusal is not None:
            detail = session_refusal["detail"]
            action = session_refusal["next_command"]
        else:
            detail = str(record.get("reason") or "waiting for a local lane slot")
            action = "wait for a local lane slot"
    elif pre_spawn_reads_as_claim:
        # Claimed by its launcher with no worker yet: the phase reading stands,
        # as it does for a queued request, and it is reported as running, the
        # reading such a run carried before the liveness arms were skipped for
        # it. Without a classification here the arms below were skipped too,
        # and the read raised for every row of the project. A claim whose
        # manifest already carries a verdict is not a claim — it delivered, and
        # the arms below read what it delivered.
        classification = "running"
        detail = (
            f"the launcher has claimed this run ({phase}) and has not started "
            "its worker yet"
        )
        action = f"reckon crew observe --run {run_id}"
    # A request that has not launched has no process, no stream and no manifest
    # for the arms below to read, and reading that absence as evidence would
    # report a stored request as a run. Its phase reading stands instead; the
    # stuck verdict still speaks, because it is about the wait rather than
    # about a worker.
    unlaunched = (
        phase in {QUEUED_PHASE, HELD_PHASE}
        or phase in WAITING_UPSTREAM_PHASES
        or pre_spawn_reads_as_claim
    ) and not launched
    if unlaunched and stuck is None:
        pass
    elif stuck is not None:
        # The request is stuck on a wait that will not resolve by itself, so
        # the row names the one stuck verdict's reason rather than the phase's
        # own sentence.
        detail = f"stuck: {stuck['reason']}"
        action = "escalate this stuck request; the wait cannot resolve by itself"
    elif filed_review is not None:
        # The reviewer's process has ended and its latest attempt filed a
        # parsed review into the store, which is the review run's whole
        # deliverable. The word its manifest still carries — most often the
        # working word it never advanced past — is superseded by that receipt,
        # so the run reads delivered and promotable rather than still working,
        # and a coordinator is pointed at the record that was filed instead of
        # at a worker that has already ended.
        filed_path, stored_path = filed_review
        classification = "promotable"
        detail = (
            f"the {REVIEW_ROLE} run's worker has ended and attempt "
            f"{_current_attempt_number(record)} filed a review record holding "
            f"every measurement its rubric demands ({stored_path}) at "
            f"{filed_path}; the run reads "
            "delivered whatever its manifest's status word says"
        )
        action = (
            f"promote the completed {REVIEW_ROLE} run; its filed review is at "
            f"{stored_path}"
        )
    elif stored_review_record:
        # The reviewer has ended and the store holds the complete record it
        # filed, so the run delivered whatever its own manifest says — or
        # whatever a reader met of it mid-write. Reading the file instead named
        # the run unreadable and raised a help row for a review that owed
        # nothing, which is the gap this arm closes.
        classification = "promotable"
        detail = (
            f"the {REVIEW_ROLE} run's worker has ended and the store holds the "
            "complete record it filed; the record is the run's deliverable, so "
            "it reads delivered whatever its own manifest says"
        )
        action = (
            f"promote the completed {REVIEW_ROLE} run; its filed review is in the store"
        )
    elif _attempt_awaits_its_worker(record) and (
        not manifest_status or manifest_status in NON_TERMINAL_MANIFEST_STATUSES
    ):
        # A resume publishes the new attempt's identity and retires the
        # previous attempt's canonical worker and exit records before its
        # supervisor can spawn anything. In the window that follows the pointer
        # still carries the earlier attempt's exited process, and the run
        # directory still holds that attempt's exit record and its stream,
        # while the attempt the run is now on has recorded no process and no
        # end of its own. Read from that evidence the predecessor's end is
        # drawn as this attempt's, and a run that is only starting is read
        # halted.
        #
        # The reading is deferred to the attempt's own clock instead — the
        # deferral the producer's death branch applies, taken here as well so
        # the end readings composed from the pointer (an interruption, an
        # exited worker whose work is committed) cannot draw the run halted
        # before that branch is reached. A manifest that carries a verdict word
        # of its own still outranks this arm: a resumed attempt is deferred
        # only while nothing on disk says the run has reached an outcome.
        classification = "running"
        detail = (
            "the run's current attempt has recorded no process and no end of "
            "its own yet; it is read as starting rather than as the end of the "
            "attempt the pointer still names"
        )
        action = f"reckon crew observe --run {run_id}"
    elif supervisor_stop_reason:
        classification = "stopped"
        detail = SUPERVISOR_STOP_PREFIX + supervisor_stop_reason
        action = f"inspect the worktree at {record.get('worktree')} before resuming"
    elif (
        cut_off := omp_cut_off(
            record, manifest_status=manifest_status, exit_record=ended_exit, stream=log
        )
    ) is not None:
        classification = "cut-off"
        detail = (
            f"the omp worker {_exit_record_end_phrase(ended_exit)} before its "
            f"manifest reached an outcome; last tool call: {cut_off_detail(cut_off)}"
        )
        action = (
            f"reckon crew resume --run {run_id} --advice 'continue the unfinished work'"
        )
    elif interruption is not None:
        classification = INTERRUPTED_RUN_PHASE
        signal_name = interruption.get("signal_name")
        if signal_name:
            detail = (
                f"the worker process ended by {signal_name} "
                f"(signal {interruption['signal']}) before the run completed"
            )
        elif interruption["reason"] == "dead-pid-with-retained-work":
            detail = (
                "the worker process is gone with no recorded exit and the "
                f"worktree carries {interruption_commits} commit"
                f"{'s' if interruption_commits != 1 else ''} beyond the dispatch base"
            )
        else:
            detail = (
                "the worker process is gone with no recorded exit; its pointer "
                "had already recorded that no terminal event arrived"
            )
        action = "resolve the surviving session before choosing a recovery"
    elif exited_unfinished:
        classification = "exited-unfinished"
        detail = (
            f"the worker {_exit_record_end_phrase(ended_exit)} with "
            f"{commits_beyond_base} commit"
            f"{'s' if commits_beyond_base != 1 else ''} beyond its recorded "
            f"base, but the manifest at {manifest} still reads "
            f"{manifest_status!r}; the work is committed and no verdict word "
            "says so"
        )
        action = (
            f"reckon crew repair --run {shlex.quote(run_id)} --status complete "
            "--reason '<the verdict the worker reached>'"
            if completion_offer(record, repair=True)
            else f"reckon crew observe --run {shlex.quote(run_id)}"
        )
    elif (
        alive is False
        and manifest_status not in TERMINAL_MANIFEST_STATUSES
        and manifest_status != WAITING_STATUS
        and (
            unnameable_wait := _wait_no_reader_will_run(
                manifest_data, manifest_reported_status or manifest_status
            )
        )
        is not None
    ):
        # A worker that ended on a wait it declared but nothing can probe: the
        # status is a working word rather than the declared wait, and the probe
        # is a shape the reader refuses. No sweep will lift it and no resume can
        # run it, so the run reads unreadable — the declaration is what is wrong
        # — and the row carries both texts the coordinator has to repair,
        # because "fix the wait" names nothing a session can act on alone.
        classification = "unreadable"
        detail = (
            f"the worker ended with manifest status {unnameable_wait['status']!r} "
            f"and a wait nothing can probe: {unnameable_wait['refusal']} "
            f"(declared {unnameable_wait['wait']!r}); the run was left waiting on "
            f"the manifest at {manifest} and no sweep or resume lifts it"
        )
        action = (
            f"read {manifest}; replace the status with the verdict the worker "
            "reached and re-declare the wait as "
            f"{_WAIT_ACCEPTED_SHAPES} if it is still being awaited"
        )
    elif manifest_unwritten:
        classification = "running"
        if _carries_orientation_write(manifest_text, manifest_data):
            # The first write of every dispatch, read while the worker is still
            # filling in the rest of the manifest. There is no verdict to repair
            # and no placeholder to replace; the run is simply early.
            detail = (
                f"the manifest at {manifest} carries the run's orientation write "
                "and no status yet; the worker is early in its turn"
            )
            action = f"reckon crew observe --run {run_id}"
        else:
            detail = (
                f"the manifest template at {manifest} is present but its status "
                "placeholder was never replaced"
            )
            action = (
                f"reckon crew resume --run {run_id} --advice "
                "write the manifest's current status before continuing"
            )
        if manifest_error:
            # A live run whose manifest is present but refused carries no
            # verdict to repair, and the refusal is the fact a reader needs: it
            # names what about the body the strict reader would not accept, so
            # the row is pointed at the run rather than at a status line the
            # file does not yield.
            detail = (
                f"the run is live and its manifest at {manifest} carries no "
                f"verdict a reader can act on: {manifest_error}"
            )
            action = f"reckon crew observe --run {run_id}"
        elif not manifest_present:
            # A live run with no manifest at all carries no verdict to repair,
            # so the reader is pointed at the run rather than at a file that
            # does not exist.
            detail = (
                f"the run is live and has no written verdict at {manifest}; "
                "the worker has not delivered a status yet"
            )
            action = f"reckon crew observe --run {run_id}"
    elif deferred_outcome:
        classification = "running"
        detail = "the process is alive"
        action = f"reckon crew observe --run {run_id}"
    elif (
        manifest_status == "complete"
        and isinstance(orientation_check, Mapping)
        and orientation_check.get("matched") is False
    ):
        classification = "blocked"
        detail = str(
            orientation_check.get("detail") or "orientation could not be verified"
        )
        action = f"inspect the worktree at {record.get('worktree')} before promoting run {run_id}"
    elif manifest_status == "complete":
        if _is_measurement_run(record):
            classification = "promotable"
            detail = (
                "the worker manifest reports completion; this is a measurement "
                "run, so no review is owed and it is ready for promotion"
            )
            action = _promotion_command(
                run_id, record, manifest_commits, placeholders=True
            )
        elif _pointer_role(record) == REVIEW_ROLE:
            # A review run's deliverable is the review it wrote for another
            # run, so it is not itself awaiting review. The exemption is the
            # role the run carried, not the presence of a stored review: a run
            # that never had a review attached still reads as scoring when its
            # role could have had one, and the reflex keeps dispatching for it.
            # Without this arm the scoring branch composes a dispatch whose
            # source node is this run, whose review run completes and scores in
            # turn — an unbounded chain of reviews reviewing reviews, each one
            # a real dispatch against a real member.
            classification = "promotable"
            detail = (
                "the worker manifest reports completion; the run is the "
                f"{REVIEW_ROLE} it dispatched with, so the review it wrote is "
                "its deliverable and no review of this run is required"
            )
            action = (
                f"promote the completed {REVIEW_ROLE} run once its verdict is "
                "read; the run is not itself reviewed"
            )
        elif review_complete:
            classification = "promotable"
            detail = (
                "the worker manifest reports completion and an independent "
                "parsed review is attached; the run is ready for promotion"
            )
            action = _promotion_command(
                run_id, record, manifest_commits, placeholders=True
            )
        else:
            classification = "scoring"
            # A review already dispatched stands as this run's review in
            # flight: the lane refuses a second dispatch of it naming the run
            # that holds it, so the row reads that run rather than offering a
            # command that cannot run. A review whose own pointer is a
            # stranded launch stands for nothing, and the dispatch is offered
            # again because it releases that pointer.
            in_flight_review = _review_run_in_flight(
                record, pointers=pointers, now_seconds=moment
            )
            if review_error:
                review_detail = f"the stored review could not be read: {review_error}"
            elif review is None:
                review_detail = "no independent review is attached"
            else:
                review_detail = (
                    f"the attached review is {review.get('status') or 'incomplete'}"
                )
            if in_flight_review[0]:
                detail = (
                    "the worker manifest reports completion and its review is "
                    f"in flight as {in_flight_review[0]} "
                    f"(phase: {in_flight_review[1]}); the run is not promotable "
                    "until that review files its record"
                )
            else:
                detail = (
                    "the worker manifest reports completion, but "
                    f"{review_detail}; an independent review must be produced "
                    "before promotion"
                )
            action = (
                _review_in_flight_action(run_id, *in_flight_review)
                if in_flight_review[0]
                else _review_dispatch_action(record)
            )
    elif manifest_status == "blocked":
        classification = "blocked"
        # A blocked transition explains itself from the best source available,
        # in order: the worker's own escape-hatch question (already parsed and
        # complete — the sentence a coordinator can answer in one turn), then
        # the manifest's blockers, then a generic fallback. A bare-punctuation
        # result (a block-scalar indicator misread as its value, upstream)
        # explains nothing, so it is treated as absent too.
        needs_help_complete = isinstance(needs_help, Mapping) and bool(
            needs_help.get("complete")
        )
        headline = str(needs_help.get("headline") or "") if needs_help_complete else ""
        blocker = "; ".join(manifest_blockers)
        reason_text = headline or blocker or "the manifest reports a blocker"
        if not re.search(r"[A-Za-z0-9]", reason_text):
            reason_text = "the manifest reports a blocker"
        needs_help_complete_value = needs_help_complete
        detail = f"the worker manifest reports blocked: {reason_text}"
        # The manifest says what the worker was doing when it stopped; a
        # provider refusal says when anything can be attempted at all. When
        # both are present the manifest arm must not crowd the refusal out:
        # the refusal names the condition that gates recovery, so it is added
        # with its reset and the reader is told which must clear first. The
        # classification and the manifest reason both stay — a NEEDS-HELP
        # question on a spent lane still needs its answer, and an operator
        # simply cannot act on it until the lane clears.
        if refusal_block:
            lane = (
                f"backend {refusal_block['backend']!r} refused the turn on a "
                f"{refusal_block['limit_kind']}; reset {refusal_block['resets_at']}"
            )
            detail += (
                f"; the provider refusal must clear first — {lane} — no resume "
                "may be attempted before it does"
            )
        if needs_help_complete:
            marker = "?"
            action = f"reckon crew resume --run {run_id} --advice <answer>"
        else:
            marker = "!"
            action = f"read {manifest}; resolve the blocker before resuming the run"
        if refusal_block:
            # The lane, not the worker, owns the stop: a resume attempted before
            # the reset is refused on budget, so the offered resume is gated on
            # the lane clearing rather than proposed as work the operator can do
            # today. The recovery sweep resumes blocked runs, so the same command
            # stays the correct next action under that gate.
            action += " once the lane clears"
    elif manifest_status == "failed":
        classification = "failed"
        failure = "; ".join(manifest_blockers) or "the worker manifest reports failure"
        detail = f"the worker manifest reports failed: {failure}"
        action = (
            f"read {manifest} and launch log {record.get('stderr_path')}; "
            "repair or redispatch the run"
        )
    elif wait is not None and wait["valid"]:
        classification = WAITING_STATUS
        # One scheduler query answers both questions this branch asks: whether
        # any job still holds the wait, and whether the row must say the
        # scheduler could not be asked. Asking once keeps a sweep from putting
        # the same question twice when the scheduler is slow or absent.
        probe_words = wait.get("probe") or ()
        named_jobs = _wait_probe_job_ids(probe_words)
        scheduler_alive = _scheduler_job_alive(probe_words) if named_jobs else None
        if (
            wait_observation
            and wait_observation["state"] == "met"
            and process_reading == "process gone"
        ):
            detail = (
                f"ready to resume: {wait['condition']} reported "
                f"{wait_observation['observed']!r}, a declared terminal state"
            )
            action = f"reckon crew resume --run {run_id} --advice continue"
        elif wait_observation and wait_observation["state"] == "met":
            # The condition is met, but nothing observed the worker's process
            # end. A live worker is still writing the run and a second worker on
            # it would collide with the first; a worker whose liveness nothing
            # established is not a death, so the offer would rest on a reading
            # nobody took. Both wait on the process rather than offering the
            # resume, and the row names which reading it is holding.
            detail = (
                f"waiting on {wait['condition']}: the probe reported "
                f"{wait_observation['observed']!r}, a declared terminal state, "
                f"but the process reading is {process_reading!r}, so no lift is "
                "offered until the process is observed to have ended"
            )
            action = (
                f"the recovery sweep lifts run {run_id} once its process is "
                "observed to have ended"
            )
        elif _the_probe_did_not_answer(wait_observation) and (
            _exit_record_ends_the_current_attempt(record, ended_exit)
        ):
            # The sweep resumes a declared wait only on a terminal probe
            # answer. This worker recorded its own end and its probe reported
            # nothing about the condition — the command could not run, or it
            # ran and failed — so no later sweep will see the terminal state
            # and the wait cannot end itself. The row is drawn halted and the
            # only action left is named beside the probe's failure, instead of
            # promising a mechanism that will never act on this run.
            classification = "stalled"
            detail = (
                f"waiting {wait['age_seconds']}s on {wait['condition']}; the "
                f"condition probe did not answer — "
                f"{wait_observation['detail']} — and the worker "
                f"{_exit_record_end_phrase(ended_exit)}, so no later sweep can "
                "lift this run"
            )
            action = (
                f"reckon crew resume --run {run_id} --advice "
                "continue past the declared wait, whose condition probe "
                "cannot answer"
            )
        elif (
            verdict := _producer_gone_verdict(
                record,
                wait=wait,
                observation=wait_observation,
                alive=alive,
                liveness_proven=liveness_proven,
                now_seconds=moment,
                scheduler_alive=scheduler_alive if named_jobs else _NOT_READ,
            )
        ) is not None:
            # Nothing that could lift this wait is alive. A file wait's probe
            # answers the same exit code for as long as the wait is healthy, so
            # the value alone proves nothing; the run's own process tree, the
            # stillness of that value past the bound and the absence of a
            # scheduler job holding the work are what say nobody is left to
            # produce the thing waited on. The row stops reading as working and
            # the session owes a decision, because no later sweep will lift it.
            classification = PRODUCER_GONE_STATUS
            scheduler_jobs = verdict.get("scheduler_jobs") or []
            if scheduler_jobs:
                # The scheduler answered and listed none of the jobs the wait
                # names, so the row can say that rather than assert an absence
                # it never looked for. The batch is named in full because one
                # completed job beside five still running is a healthy wait,
                # and a reader must be able to see which ones were asked about.
                scheduler_clause = (
                    f"and the scheduler listed none of the {len(scheduler_jobs)} "
                    f"jobs the wait names ({', '.join(scheduler_jobs)}), so no "
                    "later sweep can lift it"
                )
            else:
                scheduler_clause = (
                    "and the wait names no scheduler job, so the scheduler was "
                    "not consulted and its silence says nothing about whether "
                    "the work has ended"
                )
            detail = (
                f"waiting {wait['age_seconds']}s on {wait['condition']}; the "
                f"run's own process is gone — no process of the run is alive "
                f"and the probe {verdict['observed']!r} has not changed for "
                f"{verdict['still_seconds']}s — {scheduler_clause}; terminal "
                f"when the probe reports {', '.join(verdict['terminal'])}"
            )
            action = (
                f"reckon crew resume --run {run_id} --advice continue to carry "
                f"the wait past the end of the run's own process, or discard "
                f"the run with reckon crew discard --run {run_id}"
            )
            wait_verdict = verdict
        else:
            observation_detail = (
                wait_observation["detail"]
                if wait_observation is not None
                else "the condition probe did not answer"
            )
            # A wait that names jobs leaves the scheduler's answer owed, and a
            # query that could not be put leaves it unanswered. The row says
            # so rather than answering it with an absence nobody measured.
            if named_jobs and scheduler_alive is None:
                observation_detail = (
                    f"{observation_detail}; the scheduler could not be asked "
                    f"about the {len(named_jobs)} jobs the wait names "
                    f"({', '.join(named_jobs)}), so its silence says nothing "
                    "about whether they are still running"
                )
            detail = (
                f"waiting {wait['age_seconds']}s on {wait['condition']}; "
                f"{observation_detail}; terminal when the probe reports "
                f"{', '.join(wait['terminal'])}"
            )
            action = (
                f"the recovery sweep will resume run {run_id} when the condition "
                "test reports a terminal state"
            )
        if wait.get("suspect_probe"):
            # The probe names a job the scheduler cancelled before it ran, so
            # its state names the allocation's cancellation rather than the end
            # of what the wait is on. Reporting it as terminal would offer the
            # run a resume against work that never started, so the row carries
            # the suspect reading itself and offers the declaration's repair.
            suspect = wait["suspect_probe"]
            detail = (
                f"waiting {wait['age_seconds']}s on {wait['condition']}; the "
                f"probe is suspect — {suspect['detail']} — so no terminal state "
                "has been reported for this wait"
            )
            action = (
                f"edit the wait declaration in {manifest} to probe the job that "
                f"actually runs the work, or decide with reckon crew resume "
                f"--run {run_id} --advice '<what to tell the worker>' whether a "
                "job that never started ends the wait"
            )
        if wait.get("wait_key_defect"):
            # The declaration lifted this run once already and came back
            # unchanged, so its terminal state is not ending anything. The
            # sweep already refuses a second lift for the same declaration; the
            # row says why rather than reading as an ordinary pending wait.
            detail = (
                f"{wait['wait_key_defect']} (waiting {wait['age_seconds']}s on "
                f"{wait['condition']})"
            )
            action = (
                f"edit the wait declaration in {manifest} so its terminal list "
                "names a state the probe cannot report while the job is live"
            )
    elif wait is not None and process_gone:
        classification = "unreadable"
        absent_keys = _wait_declaration_missing_keys(wait)
        names_absent = (
            "lacks " + ", ".join(absent_keys)
            if absent_keys
            else "carries a field the reader refused"
        )
        detail = (
            f"the manifest at {manifest} declares an external wait but is "
            f"incomplete: it {names_absent} ({manifest_error})"
        )
        action = (
            f"repair the waiting declaration in {manifest} — it {names_absent} "
            f"— then reckon crew resume --run {run_id} --advice "
            "'<what to tell the worker>'"
        )
    elif phase == "stopped":
        classification = "stopped"
        detail = "the run was intentionally stopped"
        action = (
            f"inspect the worktree at {record.get('worktree')} and discard when safe"
        )
    elif budget_hold and alive is not True:
        # A rate-limit window that rejected the turn is the clearest case of
        # the who-lifts-it rule: the request was refused on a window the
        # provider resets on its own cadence, so time lifts the hold and no
        # person is needed. The paused verdict names the reset as its wake.
        # Deliberately not routed through the sweep claim the refusal arm makes:
        # a rejected window is not a formal refusal, so the sweep is not the
        # mechanism that lifts it — the reset is, and that is what is named.
        # A live process is never classified paused on this signal: it is still
        # running, and if it goes quiet the stall gate names the rejected
        # window as a wait rather than a hang. This arm owns the dead-process
        # reading, where a vanished run's last word was the rejection.
        classification = "paused"
        hold = (
            f"{budget_hold['limit_kind']} window refusals on backend "
            f"{budget_hold['backend']!r} reset {budget_hold['resets_at']}"
        )
        detail = (
            f"paused: {hold}; the hold ages out when the window resets and "
            "the run proceeds from there"
        )
        action = (
            f"resume run {run_id} once the window reset at "
            f"{budget_hold['resets_at']} lifts the hold"
        )
    elif refusal_block:
        # A refusal stays blocked rather than paused even when the limit has a
        # reset: the recovery sweep auto-resumes only runs classified blocked
        # (resumption gates on it), so a paused refusal would wait for a reset
        # nothing acts on. The who-lifts-it rule is therefore applied to the
        # window hold that carries its own expiry — the budget_hold arm above —
        # while a prose or retry exhaustion refusal remains a decision the
        # coordinator must make: it is not a wait that lifts itself.
        classification = "blocked"
        block = (
            f"backend {refusal_block['backend']!r} refused the turn on a "
            f"{refusal_block['limit_kind']}; reset {refusal_block['resets_at']}"
        )
        # The block states what was delivered so a reader does not conclude
        # nothing happened. A run killed with no manifest has nothing to show;
        # one whose manifest never reached a verdict still names its delivery
        # in the file, and pointing at it is the difference between a blocked
        # run and a vanished one.
        if not manifest_file_present:
            delivery = "no manifest was delivered and nothing has landed yet"
        else:
            delivery = (
                "the in-progress manifest at "
                f"{manifest} records what was already delivered"
            )
        detail = f"blocked: {block}; {delivery}"
        action = f"reckon crew resume --run {run_id} once the limit lifts"
    elif alive is False and exhaustion_block:
        # A dead run whose unmetered lane ended its retries in refusal is the
        # same stop as a metered budget refusal: the lane owns it, so the row
        # names the lane and offers resume rather than reading as abandonment.
        # The terminal-error shape sets it apart from the mid-flight retry arm
        # below, which names the retry count of a run still in flight when it
        # died — the exhausted run's own lane already refused, so the reading
        # keeps the refusal phrasing instead.
        classification = "blocked"
        block = (
            f"backend {exhaustion_block['backend']!r} refused the turn on a "
            f"{exhaustion_block['limit_kind']} (consumer queue backpressure) "
            f"after {exhaustion_block['retries']} retries"
        )
        if not manifest_file_present:
            delivery = "no manifest was delivered and nothing has landed yet"
        else:
            delivery = (
                "the in-progress manifest at "
                f"{manifest} records what was already delivered"
            )
        detail = f"blocked: {block}; {delivery}"
        action = f"reckon crew resume --run {run_id} once the lane recovers"
    elif alive is False and retry_block:
        # A dead process whose stream ended mid-retry is a lane kill, not a
        # vanished worker: the budget block names the retry count, the process
        # table says the worker is gone, and the lane that refused is the most
        # triageable stop a fleet can suffer. Liveness is the verdict, never the
        # count alone — a live worker mid-retry-burst is exactly the
        # two-runs-that-succeeded case and reads running, not blocked — and
        # phase is not consulted, because a finished or killed run can still
        # carry a starting phase in its pointer. The next action offers resume
        # rather than discard because the lane, not the worker, owns the stop.
        classification = "blocked"
        block = (
            f"backend {retry_block['backend']!r} rate-limited the run "
            f"{retry_block['retries']} times and its process died mid-retry "
            f"({retry_block['limit_kind']})"
        )
        if not manifest_file_present:
            delivery = "no manifest was delivered and nothing has landed yet"
        else:
            delivery = (
                "the in-progress manifest at "
                f"{manifest} records what was already delivered"
            )
        detail = f"blocked: {block}; {delivery}"
        action = f"reckon crew resume --run {run_id} once the lane recovers"
    elif background_wait:
        # A vanished process is not the same fact as a crashed one: the run
        # directory itself says it was waiting on background work when it
        # ended, so it resumes rather than reading as abandoned and inviting a
        # redispatch that throws away an intact session. Whether it blocks or
        # pauses is the who-lifts-it rule: a run whose in-progress manifest
        # names committed work is parked on its own job and resumes when that
        # job ends, so it pauses; one with nothing committed needs a reader to
        # decide, so it stays blocked.
        if not manifest_file_present:
            delivery = "no manifest was delivered and nothing has landed yet"
        else:
            delivery = (
                "the in-progress manifest at "
                f"{manifest} records what was already delivered"
            )
        if manifest_commits:
            # The who-lifts-it rule, on the parked case: the run is waiting on
            # its own background job, its committed work is safe in the tree,
            # and the job ends on its own — so it pauses and names the end of
            # that work as the wake. The resume action is the follow-through
            # once the job ends, not the reason it paused.
            classification = "paused"
            detail = (
                f"paused: {background_wait}; the committed work is safe and the "
                "run resumes when the background work it was waiting on ends"
            )
            action = (
                f"resume run {run_id} when the background work it was waiting on ends"
            )
        else:
            classification = "blocked"
            detail = f"blocked: {background_wait}; {delivery}"
            action = f"reckon crew resume --run {run_id}"
    elif manifest_error and manifest_present and process_gone:
        # The third manifest outcome next to absent and readable-and-terminal:
        # a file that is present but that no supported reader can parse is
        # neither a delivered record nor an absence. The name states what the
        # reader is to do, and the refusal text (the parse error, naming the
        # format the file declared and why it was rejected) travels in the same
        # manifest_error channel the abandoned arm used so the operator's next
        # question is answerable one turn before the run can be judged.
        # A positively live process outranks this reading: the worker is still
        # in flight and its half-written or mid-write manifest is a condition of
        # that work, not an unreadable delivery, so the run reads running and a
        # reader answers where it is rather than reporting it unreadable.
        classification = "unreadable"
        detail = (
            f"the manifest at {manifest} is present but could not be read: "
            f"{manifest_error}"
        )
        # The named object is the manifest: the file is what needs repair, and
        # the abandoned instruction (which points at the launch log and offers
        # redispatch) must never read as the remedy for a file that exists.
        action = (
            f"the manifest at {manifest} cannot be read — repair or replace "
            "it before judging the run"
        )
    elif manifest_status in NON_TERMINAL_MANIFEST_STATUSES:
        # A worker-reported working status is evidence of life, not death. What
        # the process table says now happened after the worker's last word, so
        # the row reads working — the status stays on it rather than being
        # dropped — and never abandoned, whatever state the process is in.
        classification = "running"
        if alive is True:
            detail = (
                f"the worker manifest reports it is still working: {manifest_status}"
            )
        elif alive is False:
            detail = (
                f"the worker manifest reports it was still working "
                f"({manifest_status}) when the process ended; the run is not "
                "reported dead"
            )
        else:
            detail = (
                f"the worker manifest reports it is still working: {manifest_status}; "
                "worker process liveness is unknown"
            )
        action = f"reckon crew observe --run {run_id}"
    elif alive is False and _commits_beyond_base(record):
        # Committed work is proof the worker delivered, and the fact lives in
        # git rather than in any manifest format, so it survives a missing or
        # unreported manifest. A dead process with commits past its base to
        # show is not a vanished worker; it reads running and names the
        # committed work as what survived.
        commits_beyond_base = _commits_beyond_base(record)
        classification = "running"
        detail = (
            f"the worktree at {record.get('worktree')} carries "
            f"{commits_beyond_base} commit"
            f"{'s' if commits_beyond_base != 1 else ''} beyond its recorded "
            "base; the delivered work survives in git"
        )
        action = (
            f"inspect the worktree at {record.get('worktree')}; the committed "
            "work is safe and can be promoted or resumed once a manifest "
            "documents it"
        )
    elif alive is False and admission_refusal is not None:
        # A run the backend refused at admission is named for what it is rather
        # than folded into the abandoned bucket. The process is gone and no
        # manifest was delivered in both cases, but here the stop is that no
        # model ever served a turn — a fact the stream states and the generic
        # bucket cannot, so a reader is spared diagnosing a vanish as the lane
        # fault they already know about. The narrow arm sits beside the
        # abandoned reading and takes nothing from it: a genuine vanish carries
        # none of these marks and still reads abandoned.
        classification = "refused-at-admission"
        detail = (
            "refused at admission: the backend returned no turn "
            f"({admission_refusal['reason']!r}, terminal reason "
            f"{admission_refusal['terminal_reason']!r}) with every token "
            "counter zero; no model was reached"
        )
        action = (
            f"read the refusing stream {record.get('log_path')} and launch log "
            f"{record.get('stderr_path')}; the run never reached a model, and a "
            "resume replaces the pointer, so keep the stream as the durable "
            "record of the refusal"
        )
    elif terminal and alive is False:
        # Abandoned requires positive proof of death: the process table says
        # the worker is gone AND nothing eligible for promotion was delivered.
        # The stored phase alone is the last writer's label, not evidence, so
        # it only participates when the process verdict confirms it.
        classification = "abandoned"
        if manifest_derived:
            delivery = "only a recovery-derived manifest exists"
        elif not manifest_present:
            delivery = "no manifest was delivered"
        else:
            # A present-but-unreadable manifest never reaches this arm: it is
            # intercepted above as its own outcome before the terminal reading
            # can fold it into abandoned.
            delivery = f"the manifest status {manifest_status!r} is not usable"
        detail = (
            f"the stored phase is terminal but {delivery}; nothing is eligible "
            "for promotion"
        )
        action = (
            f"reckon crew resume --run {run_id} --advice "
            f"{shlex.quote(f'review {manifest} and replace it with a worker-written manifest')}"
            if manifest_derived
            else (
                f"read launch log {record.get('stderr_path')}; inspect the worktree at "
                f"{record.get('worktree')} and redispatch if needed"
            )
        )
    elif terminal:
        # A terminal stored phase is not a dead run while the process table
        # has not confirmed death. An alive process outranks the stored phase,
        # and a pid whose liveness cannot be checked is no proof of death
        # either, so the run is never called abandoned here and its action
        # never advises redispatch — duplicating a live worker is the cost
        # this arm exists to stop.
        if alive is True:
            classification = "running"
            detail = "the process is alive despite the terminal stored phase"
        else:
            classification = "running"
            detail = (
                "the stored phase is terminal but process liveness could not be "
                "proven; the pointer is left in place pending a manifest or "
                "evidence of death"
            )
        action = f"reckon crew observe --run {run_id}"
    elif phase == "launch-failed" or (
        ended_exit is not None and _exit_record_is_launch_failure(ended_exit)
    ):
        # A launch that never wrote a stream record reached no model, so this
        # is an infrastructure fault rather than a worker turn. It sits on its
        # own state so a reader sees it apart from a working run, and the lift
        # refuses it until a person acts. The exit record decides this from the
        # run directory, so a run whose pointer never reached the launch-failed
        # phase is read the same way as one the launcher labelled.
        failures = list(record.get("launch_failures") or ())
        latest = failures[-1] if failures else {}
        # The first line of the launch error is the cause a reader acts on: a
        # scheduler refusal announces itself on the first line and what follows
        # is its own retry or stack detail. The last line is the tail's fate
        # rather than its reason, which is what a tail-quoting reader used to
        # report.
        launch_error = first_reported_line(
            str(latest.get("stderr_tail") or ""),
            str((ended_exit or {}).get("detail") or ""),
        )
        cause = launch_error or "the process exited before any turn"
        classification = "launch-failed"
        ended_during_launch = True
        if failures:
            detail = (
                f"the launch for backend "
                f"{latest.get('backend') or record.get('backend')!r} "
                f"exited with status {latest.get('exit_status')} before writing any "
                f"stream record ({cause}); {len(failures)} launch failure"
                f"{'s' if len(failures) != 1 else ''} recorded; no model was reached"
            )
        else:
            # The phase and the failure list are written by the launcher and the
            # exit record by the supervisor, so a pointer can hold the phase with
            # neither of the others behind it. Nothing was recorded to name then,
            # and naming an end anyway would be an invention.
            recorded_end = (
                _exit_record_end_phrase(ended_exit)
                if ended_exit is not None
                else "ended without a recorded exit"
            )
            detail = (
                f"the launch for backend {record.get('backend')!r} "
                f"{recorded_end} before writing any "
                f"stream record ({cause}); no model was reached"
            )
        # The launch-failure record separates the two causes: a pointer that
        # went missing under an admitted launch is a record to go and look for,
        # while a command that cannot be run is a command and a PATH to fix.
        missing_pointer = _missing_pointer_recorded(ended_exit)
        if missing_pointer is not None:
            where = f" at {missing_pointer}" if missing_pointer else ""
            action = (
                f"the launch found no live pointer{where}; resume {run_id} by "
                f"hand with `reckon crew resume --run {run_id}` — the lift loop "
                "stays stopped until then"
            )
        else:
            action = (
                f"fix the command and PATH for backend "
                f"{latest.get('backend') or record.get('backend')!r}, then launch "
                f"a fresh attempt with `reckon crew resume --run {run_id} "
                f"--advice continue` — the lift loop stays stopped until then"
            )
    elif _stranded_launch(record, now_seconds=moment):
        # A launch cut off between composing its record and spawning a worker
        # leaves a pointer holding a pre-spawn phase and nothing else: no pid,
        # no worker record, no stream, no launch log. Nothing about it is in
        # flight and nothing about it ends, so without this reading it holds
        # whatever claim it took for as long as the pointer lives. The
        # launch-failed word is the one that already says no model was reached;
        # the clause adds what that arm cannot, that not even an end was
        # recorded, because here there was nothing to record one from.
        classification = "launch-failed"
        age = _stranded_launch_age_seconds(record, now_seconds=moment)
        host = str(record.get("launcher_host") or "").strip()
        # The host and the age are what a coordinator acts on: a review
        # dispatched on another machine and never started is composed again
        # there, and the span says whether it stalled at once or later.
        held = f"{age:.0f}s" if age is not None else "an unrecorded span"
        where = f" on {host}" if host else ""
        detail = (
            "a stranded launch: the pointer"
            f"{where} has held the pre-spawn phase "
            f"{str(record.get('phase') or '')!r} for {held} since its launch clock "
            f"began, past the {STRANDED_LAUNCH_BOUND_SECONDS}s bound, with no "
            "worker record, "
            "stream or launch log in its run directory, so the launch was cut off "
            "before it spawned and nothing recorded an end"
        )
        action = (
            f"compose run {run_id} again; the pointer holds a claim no run "
            "backs, and a review it claimed is released by the reflex"
        )
    elif (
        settled := _settled_evidence(
            record,
            alive=alive,
            worker_alive=worker_alive,
            descendant_alive=descendant_alive,
            now_seconds=moment,
        )
    ) is not None:
        # A pointer that reads live with nothing behind it keeps its reviewed
        # run from being reviewed again and counts as a live run in the lane's
        # own figures. The phase says starting or working because its launch
        # writer said so, and nothing has written since: the step that worker
        # ran in has left the scheduler, and the stream has not grown for longer
        # than the settle bound. A worker that is alive and quiet is not this
        # case — the launch step being gone is what separates it — so the run is
        # read as the worker that ended without delivering, which is the phase
        # that already exists for it, and its owner is told once.
        classification = INTERRUPTED_RUN_PHASE
        quiet_hours = settled["quiet_seconds"] / 3600.0
        bound_hours = settled["quiet_after_seconds"] / 3600.0
        detail = (
            f"settled: the launch step is gone — the scheduler lists no step for "
            f"run {run_id!r} in its job — and the stream at {settled['stream']} "
            f"has not grown for {quiet_hours:.1f} h, past the {bound_hours:.1f} h "
            "settle bound; the pointer reads live with no worker behind it, so "
            "nothing will advance it"
        )
        action = (
            f"reckon crew resume --run {run_id} --advice continue to carry the "
            "settled run on, or dispatch its work fresh"
        )
    elif (
        alive is False
        and (first_turn := _first_turn_without_action(record)) is not None
    ):
        # A print-mode worker gets no turn after the one it is in, so a stream
        # whose whole content is one message with no tool call is a run that
        # stopped rather than one that failed: nothing was attempted, nothing
        # reported a fault, and the session survives to continue. Naming that
        # reading is what separates resuming the run from diagnosing a failure
        # that never happened. A message whose own words name an error is the
        # opposite case and keeps the error, because continuing it would send
        # the same request again.
        #
        # Reached only after every manifest, wait, phase and budget arm above
        # has had its say, so a run that delivered or declared something is
        # never read from its stream's shape alone.
        kind, ended_text = first_turn
        quote = _quoted_stream_text(ended_text)
        if kind == "error":
            classification = "failed"
            detail = (
                "the worker's only turn ended on an error, with no tool call "
                f"before it: {quote!r}"
            )
            action = (
                f"read launch log {record.get('stderr_path')}; repair the "
                "launch or redispatch the run"
            )
        else:
            classification = INTERRUPTED_RUN_PHASE
            premature_end = (kind, ended_text)
            detail = (
                "a premature end: the worker's only turn carried one message "
                "and no tool call, and nothing followed it, so the turn ended "
                f"before the worker acted; it ended on {quote!r}"
            )
            action = f"reckon crew resume --run {run_id} --advice continue"
    elif (
        alive is not False
        and (not_started := _resume_without_a_started_turn(record, now_seconds=moment))
        is not None
    ):
        # A resume records its launcher's pid and the working phase as soon as
        # it spawns, so a launcher that is merely waiting — an srun client on a
        # step the scheduler never started — reads as a live worker for as long
        # as it waits, and nothing resumes the run. A turn begun is what makes
        # a resumed run working; absent one past the bound, this is the launch
        # that never started, and the launcher's own words are the reason.
        classification = "launch-failed"
        waited = not_started["age_seconds"]
        bound = not_started["bound_seconds"]
        launch_error = str(not_started["waiting_reason"] or "").strip()
        detail = (
            "a resume that never started: the launch has begun no turn in "
            f"{waited}s, past the {bound}s bound, while its launcher "
            f"{not_started.get('launcher_pid')!r} was never observed to end; "
            f"the launcher's own reason: {launch_error}"
        )
        # No end was recorded, so the remedy is the resume that carries the
        # attempt on rather than a discard: a run whose launcher is still
        # waiting has nothing to throw away, and its session survives.
        action = f"reckon crew resume --run {run_id} --advice continue"
    elif alive is True:
        classification = "running"
        detail = "the process is alive"
        action = f"reckon crew observe --run {run_id}"
    elif alive is False:
        # The deliverable is read before the process, so this arm reaches only
        # a run with nothing to show. Every manifest reading that a killed
        # worker can leave behind — a complete status behind a parsed review, a
        # non-terminal status, an unreadable file, committed work past base,
        # a refusal or a lane stop in the stream — is arbitrated above this
        # point and never falls here, because a dead process says nothing about
        # what the run delivered before it died.
        classification = "abandoned"
        if ended_exit is not None:
            # The end is recorded rather than inferred from a vanished pid, so
            # the row states how the process ended and when, and the reader is
            # not left to reconstruct it from a launch log.
            detail = (
                f"the worker process {_exit_record_end_phrase(ended_exit)} "
                f"(recorded at {ended_exit.get('exited_at') or 'an unrecorded moment'}) "
                "without a complete manifest; nothing is eligible for promotion"
            )
        else:
            detail = (
                "the process is gone without a complete manifest; nothing is eligible "
                "for promotion"
            )
        action = (
            f"read launch log {record.get('stderr_path')}; the worktree at "
            f"{record.get('worktree')} is left in place for review and is never "
            "force-removed"
        )
    else:
        classification = "running"
        # An unknown liveness has two causes, and the sentence that fits one
        # misdescribes the other. A pid-less run launched in the coordinator's
        # own harness belongs to it; they are reported as running because no
        # process table here will ever say otherwise. A run whose pointer names
        # another machine reaches this arm too, and is a worker on that host
        # rather than one in this harness — so it is named by the host that
        # issued it. The arm is reached whatever the stream's state: a delivered
        # foreign run whose stream is in motion is deferred above, a foreign run
        # whose stream has gone quiet is read as gone by the arms above this
        # one, and what arrives here is only the unknown liveness itself.
        if _record_is_known_foreign(record):
            host = str(record.get("launcher_host"))
            # This arm is reached whatever the stream's state, so the sentence
            # states what the stream actually is rather than assuming motion: a
            # foreign run whose newest stream is past the stall window is quiet,
            # and saying it moves would be false.
            if _newest_stream_in_motion(record, now_seconds=moment):
                detail = (
                    f"a run on {host}: its liveness is unknown on this host and its "
                    "stream is moving, so it is reported as running"
                )
            else:
                detail = (
                    f"a run on {host}: its liveness is unknown on this host and its "
                    "stream has been quiet, so it is reported as running"
                )
        else:
            detail = (
                "an in-harness run: liveness belongs to the calling harness, so it "
                "is reported as running until a manifest appears"
            )
        action = f"reckon crew observe --run {run_id}"

    session_resolution = None
    resume_remedy = None
    if classification in RESUMPTION_READING_CLASSIFICATIONS:
        session_resolution = _blocked_session_resolution(record, run_id)
    if classification == INTERRUPTED_RUN_PHASE and session_resolution is not None:
        resume_remedy = _resume_remedy(session_resolution, run_id)
        if resume_remedy is not None:
            action = resume_remedy["command"]
            detail = (
                f"{detail}; session {resume_remedy['session_id']!r} survives in "
                f"the {resume_remedy['source']} record"
            )
        else:
            absent_evidence = str(
                session_resolution.get("detail")
                or "no session id was found in the available run evidence"
            )
            action = (
                f"inspect the worktree at {record.get('worktree')}, then redispatch "
                "the unfinished work"
            )
            detail = f"{detail}; redispatch is required because {absent_evidence}"
    if session_resolution is not None and (
        refusal_block is not None
        or retry_block is not None
        or exhaustion_block is not None
    ):
        resume_remedy = _resume_remedy(session_resolution, run_id)
        if resume_remedy is None:
            absent_evidence = str(
                session_resolution.get("detail")
                or "no session id was found in the available run evidence"
            )
            detail = f"{detail}; no resume remedy: {absent_evidence}"
            if action.startswith("reckon crew resume"):
                action = (
                    f"inspect the worktree at {record.get('worktree')} and launch "
                    "log; no session id is available to resume"
                )
    if classification in {"stopped", "abandoned"} and session_resolution is not None:
        resume_remedy = _resume_remedy(session_resolution, run_id)
        if resume_remedy is not None:
            # The run is over as a process but its session still holds every
            # turn, so the remedy is to continue it rather than discard or
            # redispatch the work it had already done. An arm whose own advice
            # is already a resume keeps it: the run holding only a
            # recovery-derived manifest must still be told to replace that
            # artifact, which is part of resuming rather than an alternative to
            # it, and the surviving session is named beside that advice.
            if not action.startswith("reckon crew resume"):
                action = resume_remedy["command"]
            detail = (
                f"{detail}; session {resume_remedy['session_id']!r} survives in "
                f"the {resume_remedy['source']} record"
            )

    if classification == "stopped" and supervisor_stop_reason:
        # Repair the stale terminal phase as blocked before resuming unfinished
        # work; declaring completion here would assert a verdict nobody wrote.
        repair = (
            f"reckon crew repair --run {run_id} --status blocked --reason "
            f"{shlex.quote(SUPERVISOR_STOP_PREFIX + supervisor_stop_reason)}"
        )
        action = f"{repair} && {action}"
    hold = refusal_block or exhaustion_block or retry_block or budget_hold
    if classification == "stopped" and supervisor_stop_reason:
        recovery_classification = "stopped"
    elif premature_end is not None:
        recovery_classification = ENDED_WITHOUT_ACTING
    elif classification == INTERRUPTED_RUN_PHASE:
        recovery_classification = INTERRUPTED_RUN_PHASE
    elif manifest_unwritten:
        # A live worker between its orientation write and its first status has
        # not failed to deliver, and the phase is already read from its stream;
        # the recovery word is read from the same evidence, or a run whose
        # stream is growing renders unwritten and a reader is sent to resume
        # work in flight. Motion is what buys the reading — see
        # :func:`_orientation_write_of_a_run_in_motion`.
        if _orientation_write_of_a_run_in_motion(
            record,
            alive=alive,
            worker_alive=worker_alive,
            manifest_text=manifest_text,
            manifest_data=manifest_data,
        ):
            recovery_classification = classification
        else:
            recovery_classification = "unwritten"
    elif classification in {"blocked", "paused"} and hold is not None:
        recovery_classification = "held"
    elif classification == "blocked" and needs_help_complete_value:
        recovery_classification = "needs-help"
    elif (
        classification == WAITING_STATUS
        and wait_observation is not None
        and wait_observation.get("state") == "met"
        and process_reading == "process gone"
    ):
        # Ready is the one classification that reads as an offer, and the
        # recovery a reader acts on is chosen from it. A met condition whose
        # worker's end nothing observed is therefore a wait: the run is held by
        # a process no reading has seen end, so it classifies as waiting and
        # the remedy stays the wait's own.
        recovery_classification = "ready"
    elif classification == WAITING_STATUS and wait and wait.get("overdue"):
        recovery_classification = "wait-aged"
    else:
        recovery_classification = classification
    if recovery_classification == PRODUCER_GONE_STATUS:
        recovery_verb = PRODUCER_GONE_VERB
    elif recovery_classification == ENDED_WITHOUT_ACTING:
        # The session survives a turn that ended before it acted, so the verb is
        # the one that continues it rather than the redispatch a lost session
        # would need.
        recovery_verb = "resume"
    else:
        recovery_verb = RECOVERY_VERBS[recovery_classification]
    if resume_remedy is not None and recovery_classification in {
        INTERRUPTED_RUN_PHASE,
        "stopped",
        "abandoned",
    }:
        # These arms otherwise advise disposing of the run — discard it, or
        # redispatch its work. A session that survives means the turns come
        # back with it, so continuing is the remedy.
        recovery_verb = "resume"
    if classification == "stopped" and supervisor_stop_reason:
        recovery_verb = "repair"

    lifting_condition = None
    if classification == WAITING_STATUS and wait is not None:
        lifting_condition = (
            f"{wait['condition']} reports one of {', '.join(wait['terminal'])}"
        )
    elif classification == "paused":
        if budget_hold is not None:
            lifting_condition = (
                f"the {budget_hold['limit_kind']} window resets at "
                f"{budget_hold['resets_at']}"
            )
        elif background_wait:
            lifting_condition = "the background work named by the row ends"
        else:
            lifting_condition = DEFAULT_LIFTING_CONDITIONS["paused"]

    timing = _budget_timing(record, now_seconds=now_seconds)
    timing.update(_budget_overrun_cause(record, timing, now_seconds=now_seconds))
    observed_phase = _observed_phase(
        phase,
        alive=alive,
        worker_alive=worker_alive,
        worker_record_names_pid=_worker_record_pid(record) is not None,
        ended_exit=ended_exit,
        manifest_status=manifest_status,
        commits_beyond_base=commits_beyond_base,
        # Read only where the label is still pre-spawn, which is the one case
        # the answer can change: every other phase the classifier reaches
        # already reads as the work it names, and the run's streams are not
        # read to confirm a label that says working.
        stream_shows_work=(
            phase in _PRE_SPAWN_PHASES and _newest_stream_shows_work(record)
        ),
    )
    lane_cause, stream_ended_at = (
        _terminal_lane_signal(record) if alive is False else (None, None)
    )
    exit_ended_at = (
        str(ended_exit.get("exited_at") or "") if ended_exit is not None else ""
    )
    lane_ended_at = next(
        (
            stamp
            for stamp in (exit_ended_at, stream_ended_at, terminal_at)
            if parse_utc(stamp)
        ),
        None,
    )
    identity = ledger.normalize_identity(record)
    classified = {
        "lane": identity.get("lane"),
        "model_key": identity.get("model_key"),
        "run_id": run_id,
        "backend": str(record.get("backend") or ""),
        "lane_cause": lane_cause,
        "lane_ended_at": lane_ended_at,
        "lane_event": None,
        "project": record.get("project"),
        # Several coordinator sessions share one project, so every read of a
        # run has to say whose it is. Without it a session reading the live
        # view cannot tell its own fleet from a peer's, and acting on a peer's
        # row is worse than not seeing it.
        "session": record.get("session"),
        "plan": (record.get("node") or {}).get("plan"),
        "node": (record.get("node") or {}).get("id"),
        "classification": classification,
        # Cause and remedy are separate from the compatibility lifecycle
        # grouping above. This pair is the authoritative instruction surface:
        # readers act on the verb and use the classification to understand why.
        "recovery_classification": recovery_classification,
        "recovery": recovery_verb,
        "lifting_condition": lifting_condition,
        "resets_at": (
            str(hold.get("resets_at") or "unknown")
            if recovery_classification == "held" and hold is not None
            else None
        ),
        # The phase the run's own evidence supports. The launcher's label is
        # kept beside it under ``stored_phase``: it is what the pointer last
        # recorded, and a reader comparing the two sees why a run left the
        # pre-spawn bucket without anything having run ``observe``.
        "phase": observed_phase,
        "stored_phase": phase,
        # The stored phase is the last launcher's label; the effective phase is
        # what the run's own evidence supports, so a run whose pointer never
        # advanced past starting reads from its stream and its process; it does
        # not sit in a pre-spawn label for its whole life.
        "effective_phase": (
            INTERRUPTED_RUN_PHASE
            if classification == INTERRUPTED_RUN_PHASE
            else "stopped"
            if classification == "stopped" and supervisor_stop_reason
            else observed_phase
        ),
        "interruption": interruption,
        "settled": settled,
        # The run directory's own account of the worker's exit, when it was
        # consulted: carried whole so a reader sees the receipt — signal, exit
        # code, whether a model was reached, and when the supervisor wrote it —
        # rather than a verdict with no record behind it. None when no record
        # exists or a live process outranked it.
        "exit_record": ended_exit,
        "process_alive": alive,
        # Whether a line runs under the worker, carried beside its own liveness
        # because the two are one reading taken at one seam. None is "nothing
        # was asked": no pid this host may look at, or no live worker to look
        # under, so a reader never sees an absence where a check never ran.
        "process_descendant_alive": descendant_alive,
        # False when the stored answer was carried because the launching host
        # could not be shown to be this host, or there is no pid to ask about.
        # An unproven answer is not death, so a reader needing certainty reads
        # this field rather than treating a stale stored value as a verdict.
        "liveness_proven": liveness_proven,
        "manifest_present": manifest_present,
        "manifest_file_present": manifest_file_present,
        "manifest_fresh": manifest_present,
        "manifest_path": str(manifest) if str(manifest) != "." else "",
        # A living worker's complete or failed report remains on disk but is
        # not exposed as an outcome. The single-event watcher consumes this
        # field, so returning the raw report here would call the run terminal
        # while the classification and ticker correctly call it live.
        "manifest_status": None if deferred_outcome else manifest_status or None,
        # Keep the worker's raw spelling alongside the effective status. A
        # live process defers terminal-looking placeholders, while the one-shot
        # watcher still needs to recognise a fresh completion written by the
        # resumed attempt it is waiting for.
        "manifest_reported_status": manifest_reported_status or None,
        "orientation_check": orientation_check,
        "manifest_derived": manifest_derived,
        "manifest_commits": manifest_commits,
        # Committed work past the recorded base, read from git on the abandoned
        # tail only. A surface that would otherwise read the same run dead
        # consults this field, so classification and the pane never disagree.
        "commits_beyond_base": commits_beyond_base,
        # The refusal text when a present manifest could not be read, carried on
        # the row so a surface that discards nothing has it one field away.
        "manifest_error": manifest_error or None,
        # A content digest of the manifest as read, so a watcher can tell a
        # rewrite that changed something from a touch that did not. None when
        # no manifest was present or readable, so absence never looks like a
        # digest to compare against.
        "manifest_digest": manifest_digest,
        # Review presence and readability are separate facts. An emitted review
        # that did not parse is evidence to repair, never an absent review that
        # can be silently regenerated without showing what the reviewer wrote.
        # A review run that is in flight is present too: it exists, it is
        # working on this run's head, and re-dispatching it would be refused.
        "review_present": review is not None
        or bool(review_error)
        or bool(in_flight_review[0]),
        "review_status": (
            "unreadable"
            if review_error
            else str(review.get("status") or "") or None
            if review is not None
            else None
        ),
        # The review run standing for this run's head while it is in flight,
        # and the phase it is in, so a reader names the review it is waiting on
        # instead of inferring one from the dispatch that composed it.
        "review_run_id": in_flight_review[0] or None,
        "review_run_phase": in_flight_review[1] or None,
        "review_error": review_error or None,
        "terminal_at": terminal_at,
        "terminal_age_seconds": terminal_age_seconds,
        "log_age_seconds": age,
        "log_fresh": None if age is None else age <= stale_after_seconds,
        **timing,
        "worktree": record.get("worktree"),
        "detail": detail,
        # The first line of the launch error, when the launch recorded one. A
        # surface that quotes the cause in an obligation reads it here instead
        # of re-deriving it from the launch log.
        "launch_error": launch_error or None,
        "ended_during_launch": ended_during_launch,
        "next_action": action,
        # The reason the one stuck verdict gives, carried beside the
        # classifier's own, so a reader of this row and a reader of the drain
        # view or the hook text are told the same thing about the same request.
        "stuck": stuck is not None,
        "stuck_reason": str(stuck.get("reason") or "") if stuck else None,
        # What could release a request held upstream, as the admission pass
        # resolved it. The pass is the one place the wait is judged; this row
        # carries its answer rather than deriving a second one.
        "wait_class": record.get("wait_class") or None,
        # Set only for a blocked run: "?" when the escape-hatch question is
        # complete enough that `reckon crew resume --advice` can answer it,
        # "!" when the reader has to read the manifest itself. The fact behind
        # it travels too so the renderer derives the glyph instead of persisting it.
        "marker": marker,
        "needs_help_complete": needs_help_complete_value,
        "external_wait": wait,
        "wait_age_seconds": wait.get("age_seconds") if wait else None,
        "wait_overdue": wait.get("overdue") if wait else None,
        "wait_condition_state": (
            wait_observation.get("state") if wait_observation is not None else None
        ),
        "wait_observed": (
            wait_observation.get("observed") if wait_observation is not None else None
        ),
        # A declaration that lifted its run and came back unchanged is the
        # defect the lift loop's own stop cannot name; carried on the row so a
        # reader sees why the run is still parked rather than inferring it. A
        # probe whose observation carries no state token is the same defect read
        # from the probe's own output instead of the declaration, and the two
        # are joined here so a reader sees one field whatever the cause.
        "wait_key_defect": (
            (
                wait.get("wait_key_defect")
                or _wait_observation_defect(
                    wait_observation.get("observed")
                    if wait_observation is not None
                    else None
                )
            )
            or None
        )
        if wait
        else None,
    }
    if classification in {QUEUED_PHASE, HELD_PHASE} and session_refusal is None:
        lane_detail = _lane_admission_detail(
            record, classification, classified["detail"], lane_reading
        )
        if lane_detail is not None:
            classified["detail"] = lane_detail["detail"]
            classified["lane_allowance"] = lane_detail["allowance"]
            classified["lane_allowance_source"] = lane_detail["source"]
            classified["lane_reading_observed_at"] = lane_detail["observed_at"]
    if wait is not None and wait_verdict is not None:
        # The evidence behind a producer-gone reading. It travels inside the
        # wait the row already carries rather than as a new row field, because
        # the row's field set is declared once and a key added here would be
        # served by the view and refused by the pre-flight read.
        wait["producer_gone"] = wait_verdict
    if session_refusal is not None:
        # A queued request the session itself must unblock. Carried whole so a
        # surface projecting duties reads one verdict rather than re-deriving
        # it from the refusal text.
        classified["session_refusal"] = session_refusal
    if session_resolution is not None:
        classified["session_resolution"] = session_resolution
    if resume_remedy is not None:
        classified["resume_remedy"] = resume_remedy
    # Lifecycle and fleet attention are distinct vocabularies. Publish both
    # from this observation so consumers never reread a stream or process to
    # derive the fleet's verdict, while lifecycle callers retain their contract.
    classified["fleet_verdict"] = _watch_verdict(
        record, classified, moment=moment, stall_seconds=stale_after_seconds
    )
    settled = classified["fleet_verdict"]["state"]
    awaiting_merge = (
        _promoted_awaiting_merge(record, moment=moment)
        if settled in FLEET_SETTLED_STATES
        else ""
    )
    if awaiting_merge:
        # A ledger row records the promotion; it does not put the delivered
        # head on the primary branch. Until the landing record is gone, or the
        # head's ancestry says a branch carries it, the run is delivered and
        # reads that way, naming what the merge is still waiting on, so a
        # coordinator is not told to stop attending to a change no branch
        # carries yet.
        detail = awaiting_merge
        classified["fleet_verdict"] = {
            **classified["fleet_verdict"],
            "state": PROMOTED_UNMERGED_STATE,
            "recovery_classification": PROMOTED_UNMERGED_STATE,
            "detail": detail,
        }
        classified["classification"] = PROMOTED_UNMERGED_STATE
        classified["detail"] = detail
        classified["next_action"] = f"reckon crew observe --run {run_id}"
    elif settled in FLEET_SETTLED_STATES and record.get("worktree"):
        # Integration settles the change; a workspace with unsafe evidence still
        # owes a repair. Use the release pass's own reader for that refusal.
        from reckon.crew.pending_landing import landed_workspace_refusal

        checkout, head, row_read = _delivered_head(record)
        refusal = ""
        if row_read and head and checkout is not None:
            try:
                refusal = landed_workspace_refusal(
                    record, checkout, _primary_branch_revision(checkout, moment)
                )
            except (CrewError, OSError, ValueError) as exc:
                refusal = str(exc)
        if refusal:
            detail = "workspace release refused: " + refusal
            classified["classification"] = "unreadable"
            classified["recovery_classification"] = "unreadable"
            classified["recovery"] = "repair"
            classified["detail"] = detail
            classified["next_action"] = (
                f"repair workspace release for {run_id}: {refusal}"
            )
            classified["fleet_verdict"] = {
                **classified["fleet_verdict"],
                "state": "blocked",
                "recovery_classification": "unreadable",
                "detail": detail,
            }
        else:
            classified["classification"] = settled
    elif settled in FLEET_SETTLED_STATES:
        # The ledger's word also names the lifecycle reading, so a committed
        # completion cannot read as two different outcomes on one row.
        classified["classification"] = settled
    classified["delivery"] = _delivery_reading(record, classified)
    if classified["delivery"].get("status") == "promotion-queued":
        classified["fleet_verdict"] = {
            **classified["fleet_verdict"],
            "state": "promotion-queued",
            "recovery_classification": "promotion-queued",
            "detail": "promotion has been requested; waiting for the promotion service",
        }
    # The memo is written from the key the reads were made under, so a reader
    # that finds this file again serves it only while every input still holds
    # the identity it had here. The stream's own state travels whatever the key
    # says: it is where the next read resumes from, and the records it has
    # already folded are the same records whether or not anything else moved.
    memo["key"] = memo_key
    memo["inputs"] = memo_inputs
    _write_classification_memo(record, memo)
    return classified


def _delivery_reading(
    record: Mapping[str, Any], row: Mapping[str, Any]
) -> dict[str, Any]:
    """Read the promotion debt only after the live classifier establishes delivery."""
    classification = str(row.get("classification") or "")
    if classification in FLEET_SETTLED_STATES:
        return {"status": "landed"}
    # ``scoring`` is a delivered run whose independent review has not filed its
    # classified record yet: the pane draws its row in the delivered family. An
    # empty reading for it left the fleet counters counting no delivery while
    # the row's own word said delivered, so one row carried a delivered count
    # the drawn bucket contradicted. Both delivered classifications are read
    # here, and a queued promotion under review moves the promotion records
    # rather than the delivered figure, exactly as for ``promotable``.
    if classification not in ("promotable", "scoring"):
        return {}
    from .promotion_requests import QUEUED, read_promotion

    request = read_promotion(str(record.get("run_id") or ""))
    if request.get("phase") in QUEUED:
        return {
            "status": "promotion-queued",
            "requested_at": request.get("requested_at"),
            "phase": request["phase"],
        }
    return {"status": "delivered"}


def delivery_summary(
    rows: Sequence[Mapping[str, Any]],
    *,
    session: str | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Count one classified population and locate its oldest promotion request.

    ``pointers`` — the fleet reading the caller already holds — is passed to the
    queue report, so counting a population inside a fleet read lists no fleet.
    """
    selected = [
        row
        for row in rows
        if session is None or not row.get("session") or row.get("session") == session
    ]
    delivered = [
        row
        for row in selected
        if (row.get("delivery") or {}).get("status") == "delivered"
    ]
    queued = [
        row
        for row in selected
        if (row.get("delivery") or {}).get("status") == "promotion-queued"
    ]
    landed = sorted(
        str(row["run_id"])
        for row in selected
        if (row.get("delivery") or {}).get("status") == "landed"
    )
    position = None
    requested_at = None
    if queued:
        from .promotion_requests import promotion_queue_report

        oldest = min(
            queued,
            key=lambda row: (
                str((row.get("delivery") or {}).get("requested_at") or ""),
                str(row.get("run_id") or ""),
            ),
        )
        places = {
            row["run_id"]: row["position"]
            for row in promotion_queue_report(pointers=pointers)["requests"]
        }
        position = places.get(oldest["run_id"])
        requested_at = (oldest.get("delivery") or {}).get("requested_at")
    return {
        "delivered": len(delivered),
        "promotion_queued": len(queued),
        "oldest_promotion_position": position,
        "oldest_promotion_requested_at": requested_at,
        "landed_pointers": len(landed),
        "remove_pointers": landed,
    }


def refused_landing_remedy(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The repair or set-aside disposition owed by a current refused landing.

    A refusal belongs to the head it judged. A changed head is judged afresh;
    an unreadable head cannot justify retiring the refusal by completion.
    """
    from .recovery_review_dispatch import _review_head_and_tree

    landing = record.get("admission_landing")
    if not isinstance(landing, Mapping) or landing.get("status") != "refused":
        return None
    head, _tree = _review_head_and_tree(record)
    refused_head = str(landing.get("head") or "")
    if head and refused_head and not same_revision(head, refused_head):
        return None
    run_id = shlex.quote(str(record.get("run_id") or ""))
    if not head:
        return {"next_command": f"reckon crew observe --run {run_id}"}
    guard = str(landing.get("guard") or "").strip()
    remedy = str(landing.get("remedy") or "").strip()
    from . import landing_measure

    if landing_measure.unmeasured_guard(guard):
        # The gate's command never started in the landing tree, so nothing was
        # measured and no repair to the delivery or the worker can change that.
        # The disposition is a command made runnable from the repository, and
        # the offer names the command to declare rather than advising a resume
        # that would meet the same unstartable command again.
        command = str(landing.get("command") or "").strip()
        if command:
            return {
                "next_command": (
                    f"reckon crew declare-gate --run {run_id} "
                    f"--command {shlex.quote(command)}"
                )
            }
        return {"next_command": f"reckon crew observe --run {run_id}"}
    if (
        guard.startswith("red-suite:")
        or "merged-head gate" in guard.casefold()
        or remedy
    ):
        return {
            "next_command": (
                f"reckon crew resume --run {run_id} --advice "
                + shlex.quote("Repair and remeasure the gate.")
            )
        }
    return {
        "next_command": "",
        "set_aside": True,
        "choices": ["Repair the run", "Adopt the run", "Retire the run"],
    }


def _promotion_command(
    run_id: str,
    record: Mapping[str, Any],
    manifest_commits: Sequence[Any],
    *,
    placeholders: bool = False,
) -> str:
    """The completion command a promotable run is promoted by.

    One composition for both surfaces that offer a promotion: the classifier's
    own action for a completed run whose review is in hand, and the duty a run
    the tier rule owes no review carries. A duty that composed its own copy
    would drift from the classifier's — most of all on the two reads it is
    easy to leave out, the canonicalisation of the citations against the
    run's own tree and the base-citation case below.

    A delivered report needs no passing executable gate. Commitless outcomes
    come from the manifest, and --wait makes the offered call finish promotion
    rather than merely enqueue it.

    A current refused landing offers its repair or a lead decision before any
    completion, so a weaker gate verdict cannot retire the refusal.

    Citations come from the run's history beyond its base, with the manifest
    as the fallback when that range is unreadable or empty. They are
    canonicalised against the run's tree, so a commit the
    tree cannot resolve is dropped rather than offered. A run that changed
    nothing records its dispatch base as its only commit, and promotion
    refuses a citation of the base — the base predates the run — so the offer
    names the declaration a commitless run promotes under instead of the
    citation that reproduces the refusal.

    Whether the run changed anything is read from its worktree, not from the
    prose of its manifest: a delivered report lives outside every repository
    (under the run's own directory, or beside a store), and naming it in
    ``changed_paths`` is what a read-only run declares, not evidence against
    the declaration instead. So the offer states the commitless form when the
    worktree still sits on its base with no changed path inside the
    repository, which is the same reading promotion applies.

    A citation offer states the gate verdict its own evidence supports: the
    run's recorded suite arm when that arm measured the current head, and
    ``not-run`` otherwise, because asserting ``passed`` from an unmeasured
    revision would offer a command promotion refuses. Withdrawing the offer
    entirely would leave the run's commits unoffered, so the citation is kept
    and the verdict is what narrows.

    ``placeholders`` selects the reader of the commitless declaration. The
    classifier shows its offer to a coordinator who fills in what the run
    produced and why it produced no commit, so its reason and outcome are left
    as placeholders. An obligation's command is replayed verbatim by the tool
    surface, which carries no placeholder at all, so that surface reads the
    run's own manifest for the outcome and states the measured reason.
    """
    from .promotion import _promotion_commits
    from .promotion_checks import _fresh_manifest
    from .promotion_evidence import _worktree_unchanged_since_base
    from .promotion_scope import _changed_paths_inside_repository
    from .recovery_review_delivery import _is_review_run

    if not completion_offer(record, repair=True):
        return f"reckon crew observe --run {shlex.quote(run_id)}"
    refusal = refused_landing_remedy(record)
    if refusal is not None:
        return str(refusal["next_command"])
    manifest = _fresh_manifest(record) or {}
    if _is_review_run(record):
        # The verb derives a review run's outcome from its own record, which is
        # a better summary than any the offer could state, so none is advised.
        return _completion_command(run_id, gate="not-run")
    if not manifest_commits:
        manifest_commits = manifest.get("commits") or ()
    commits = _canonical_commits(
        _review_tree(record), _promotion_commits(record, manifest_commits)
    )
    base = str(record.get("base_sha") or "").strip()
    cites_only_the_base = bool(commits) and (
        len(commits) == 1 and base and same_revision(commits[0], base)
    )
    if cites_only_the_base:
        # A citation of the base is refused; the commitless declaration is the
        # only form left, and it is true only of a worktree that still sits on
        # the base with nothing of the run inside the repository. A run whose
        # tree moved keeps no offer: a citation of the base would reproduce the
        # refusal and no commit of its own was recorded to offer instead.
        if not (
            _worktree_unchanged_since_base(record)
            and not _changed_paths_inside_repository(manifest, record)
        ):
            return f"reckon crew observe --run {shlex.quote(run_id)}"
        if placeholders:
            reason = "<why the run produced no commit>"
            outcome = "<what the run produced>"
        else:
            reason = (
                "The run changed no repository file; its worktree still sits "
                "on its dispatch base."
            )
            outcome = str(
                manifest.get("landing")
                or manifest.get("checkpoint")
                or "Completed the run without repository changes."
            )
        return _completion_command(
            run_id, gate="not-run", no_commit=reason, outcome=outcome
        )
    if not commits:
        if not completion_offer(record):
            return f"reckon crew observe --run {shlex.quote(run_id)}"
        return _completion_command(run_id, gate="passed")
    verdict = "passed" if completion_offer(record) else "not-run"
    return _completion_command(
        run_id,
        gate=verdict,
        commits=commits,
        outcome="" if verdict == "passed" else _nonpassing_outcome(manifest),
    )


def _completion_command(
    run_id: str,
    *,
    gate: str,
    commits: Sequence[Any] = (),
    outcome: str = "",
    failure_classification: str = "",
    no_commit: str = "",
    wait: bool = True,
    land: bool = False,
) -> str:
    """One ``complete`` invocation, composed once for every surface that offers it.

    The classifier's action, the duty an obligation row repeats and a stored
    promotion request's replay all name this verb, and each of them must state
    the options the verb requires without stating one the others do not. The
    gate decides the rest: a failing gate is refused without its classification,
    a non-passing gate without a summary, and a passing gate takes neither.

    ``outcome`` is left empty only where the verb derives its own summary (a
    review run's record), so an empty summary is never advised as a blank.
    ``land`` adds the landing the refusal is offering when the completion the
    coordinator must run is also the one that publishes the work.
    """
    action = f"reckon crew complete --run {shlex.quote(run_id)} --gate {gate}"
    if wait:
        action += " --wait"
    if land:
        action += " --land"
    if no_commit:
        action += f" --no-commit {shlex.quote(no_commit)}"
    for commit in commits:
        action += f" --commit {shlex.quote(str(commit))}"
    classification = str(failure_classification).strip()
    if gate == "failed" and classification:
        action += f" --failure-classification {shlex.quote(classification)}"
    summary = str(outcome).strip()
    if gate != "passed" and summary:
        action += f" --outcome {shlex.quote(_bounded_outcome(summary))}"
    return action


# The most an advised outcome may occupy. An obligation row repeats the whole
# command against a bounded 400-byte reply and its reason yields to the
# command's length, so a summary taken whole from a long landing line empties
# the reason the row exists to name.
_ADVISED_OUTCOME_LIMIT = 32


def _bounded_outcome(outcome: str) -> str:
    """One advised outcome, shortened to what an obligation row can carry.

    The manifest keeps the whole statement; the advised outcome carries its
    opening, which is enough for the verb's summary and leaves the row its
    reason.
    """
    text = " ".join(str(outcome).split())
    if len(text) <= _ADVISED_OUTCOME_LIMIT:
        return text
    return text[: _ADVISED_OUTCOME_LIMIT - 3].rstrip() + "..."


def _nonpassing_outcome(manifest: Mapping[str, Any]) -> str:
    """The summary an advised non-passing promotion carries, never empty.

    The run's landing line is what it says it produced; a manifest without one
    (or with only a checkpoint) falls back to the cause of the verdict, because
    the verb refuses an empty summary and the offer must be runnable as
    printed.
    """
    stated = str(manifest.get("landing") or manifest.get("checkpoint") or "").strip()
    # A manifest that states neither is summarised by the cause of the verdict;
    # the composer shortens whatever this returns to what a reply can carry.
    return stated or "no passing gate arm was recorded"


def completion_offer(record: Mapping[str, Any], *, repair: bool = False) -> bool:
    """Whether this attempt's evidence permits offering a completion.

    A repair changes a manifest verdict rather than asserting a gate result,
    but neither form may settle an attempt that has not delivered. A terminal
    report must postdate the recorded worker launch to establish that delivery.
    Passing gates belong to a revision, so a manifest's completed head arm
    must name the tree's current head before a promotion can assert passed.
    """
    from .promotion import discard_recorded
    from .promotion_checks import _fresh_manifest
    from .recovery_liveness import _worker_launch_seconds
    from .recovery_review_dispatch import _review_head_and_tree
    from .resumption import _live_attempt_number

    run_id = str(record.get("run_id") or "")
    if str(record.get("phase") or "") == "discarded" or (
        run_id and discard_recorded(run_id)
    ):
        return False
    manifest = _fresh_manifest(record) or {}
    if _live_attempt_number(record) is not None or local_liveness(record)[0] is True:
        if (
            str(manifest.get("status") or "") not in TERMINAL_MANIFEST_STATUSES
            or _worker_launch_seconds(record) is None
            or _manifest_predates_the_current_attempt(
                record, Path(str(record.get("manifest_path") or ""))
            )
        ):
            return False
    if repair:
        return True
    head, _tree = _review_head_and_tree(record)
    after = manifest.get("after_suite")
    return bool(
        head
        and isinstance(after, Mapping)
        and after.get("completed") is True
        and type(after.get("exit_status")) is int
        and after["exit_status"] == 0
        and same_revision(str(after.get("revision") or ""), head)
        and str(after.get("command") or "").strip()
        and (after.get("log_path") or after.get("log_digest"))
    )


from .recovery_liveness import (  # noqa: E402
    STRANDED_LAUNCH_BOUND_SECONDS,
    _PRE_SPAWN_PHASES,
    _absence_of_a_verdict_is_transient,
    _attempt_awaits_its_worker,
    _current_attempt_number,
    _manifest_predates_the_current_attempt,
    _carries_orientation_write,
    _exit_record_end_phrase,
    _exit_record_is_launch_failure,
    _exit_record_names_attempt,
    _int_or_none,
    _interruption_evidence,
    _live_descendant,
    _manifest_size_key,
    _manifest_wait,
    _newest_stream_in_motion,
    _observed_phase,
    _orientation_write_of_a_run_in_motion,
    _process_reading,
    _record_is_known_foreign,
    _record_newest_stream,
    _remember_manifest_size,
    _run_chain_manifest_freshness,
    _run_exit_record,
    _run_stream_mtime,
    _run_stream_quiet_seconds,
    _spawn_evidence,
    _stranded_launch,
    _stranded_launch_age_seconds,
    _wait_judged_against_itself,
    _wait_observation_defect,
    _worker_launched_after_manifest,
    _worker_record_liveness,
    _worker_record_pid,
    local_liveness,
)
from .recovery_memo import (  # noqa: E402
    _classification_inputs,
    _classification_key,
    _memo_published,
    _read_classification_memo,
    _terminal_lane_signal,
    _write_classification_memo,
)
from .recovery_review_dispatch import _review_in_flight  # noqa: E402
from .recovery_review_subject import (  # noqa: E402
    _canonical_commits,
    _review_dispatch_action,
    _review_is_complete,
    _review_tree,
    _stored_review,
    same_revision,
)
from .recovery_stream import (  # noqa: E402
    DEFAULT_LIFTING_CONDITIONS,
    _admission_refusal,
    _blocked_session_resolution,
    _budget_hold_block,
    _budget_overrun_cause,
    _budget_timing,
    _refusal_block,
    _resume_remedy,
    _stream_budget,
    _stream_exhaustion_block,
    _stream_retry_block,
)
from .recovery_vocabulary import (  # noqa: E402
    RECOVERY_VERBS,
    RESUMPTION_READING_CLASSIFICATIONS,
    REVIEW_ROLE,
    WAITING_STATUS,
)
from .recovery_wait import (  # noqa: E402
    _WAIT_ACCEPTED_SHAPES,
    _wait_probe_answered,
    _WAIT_HORIZON_FIELDS,
    _background_wait_signal,
    _newest_stream_shows_work,
    _run_directory,
    _run_wait_condition_probe,
    _wait_condition_observation,
    _wait_file_shape_refusal,
    _wait_probe_job_id,
    _wait_probe_job_ids,
    _wait_probe_shape_refusal,
)
from .recovery_watch import (  # noqa: E402
    FLEET_SETTLED_STATES,
    _commits_beyond_base,
    _pointer_role,
    _utc_seconds,
    _watch_verdict,
)
from .review_records import (  # noqa: E402
    collect_read_failures,
    note_read_failure,
)
