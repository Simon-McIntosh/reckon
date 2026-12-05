# ruff: noqa: UP035
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from reckon._timestamps import parse_utc
from reckon.crew import runs
from reckon.crew.fleet_node import remaining_seconds
from reckon.crew.node import (
    LOG_STALE_AFTER_SECONDS,
)
from reckon.crew.process_liveness import (
    LIVENESS_RECORDED_PID,
    LIVENESS_UNKNOWN,
    LivenessReading,
    record_process_liveness,
)
from reckon.crew.reports import (
    TERMINAL_MANIFEST_STATUSES,
    ManifestParseError,
    parse_manifest,
)
from reckon.crew.runs import (
    _manifest_freshness,
    _process_start_time,
    _stream_quiet_seconds,
)

process_alive = runs.process_alive
# The size each readable manifest last had, with the moment it was read, keyed by
# the run and attempt that owns the path. A file that shrank since that read is
# the signature of a truncating rewrite caught between the truncate and the
# write, so the previous reading stands — earlier than a normal rewrite, before
# its mtime has moved — and it expires with the same short window so it can
# never hold the unwritten reading back forever.
_MANIFEST_SIZES_READ: dict[str, tuple[int, float]] = {}
# A reader classifies every run it is shown, over days, so the size memory is
# capped and drops its least recently touched entry.
MANIFEST_SIZE_MEMORY_MAX = 256


# The run directory's own record of the worker's pid. A supervised launch
# writes the supervisor's pid on the pointer and the worker's pid here, so the
# two answer different questions: the pointer pid says whether the launcher
# still lives, this record says whether the work does.
WORKER_RECORD_NAME = "worker.json"

# The phases a run holds before its worker has been spawned and observed. A run
# that died in one of them recorded no worker and no exit, so its pointer pid
# going silent is not proof that any work stopped.
_PRE_SPAWN_PHASES = frozenset({"starting", "launching", "launcher", "dispatching"})

# A launch cut off between composing its record and spawning its worker leaves
# a pointer holding a pre-spawn phase and nothing else: no pid, no worker
# record, no stream and no launch log in its run directory. Nothing about it is
# in flight — there is no process to observe and no session to resume — and
# nothing about it ends either, so it holds whatever claim it took, a lane or a
# review another run is told is covered, for as long as the pointer lives. Past
# this bound the absence of any launch evidence is itself the reading and the
# pointer is a stranded launch. The bound matches the quiet window a dispatched
# run is given before it reads as stalled, so a launch that never spawned is
# called stranded on the same clock as one that spawned and went silent.
STRANDED_LAUNCH_BOUND_SECONDS = 900

# Inside the stranded bound a live local holder that predates its claim keeps
# the launch, because the holder is what is still composing the launch. That
# liveness answers a different question than the one a reader needs, though: it
# proves the holder is alive, not that its launch is still happening. A
# long-lived door — the admit service, the watcher, a station — publishes a
# claim and then outlives every launch it starts, so a launch it took and never
# spawned keeps the same claim for the door's whole life: nothing advances the
# step, no worker record appears, and nothing frees the claim because the
# holder is still there. The step's own clock is therefore the reading that
# outranks the holder. Past this ceiling with the claim still at a pre-worker
# step, no spawn evidence and no advance, the launch is an unreached one and is
# released for redispatch whatever process published it.
LAUNCH_SPAN_CEILING_SECONDS = 3600.0


def _observed_phase(
    phase: str,
    *,
    alive: bool | None,
    worker_alive: bool | None,
    worker_record_names_pid: bool,
    ended_exit: Mapping[str, Any] | None,
    manifest_status: str,
    commits_beyond_base: int,
    stream_shows_work: bool = False,
) -> str:
    """The phase a run's own evidence supports, not the last writer's label.

    A pointer's phase is written by the launcher: a supervisor sets it at spawn,
    and a run whose launch was interrupted can keep a pre-spawn label for its
    whole life. Where the stored phase is still one of those labels, the run's
    own evidence decides instead — a live worker record or retained commits
    show the launch got past starting. A live supervisor or stream alone does
    not: the supervisor may still be between admission and worker spawn, and a
    stream can be inherited from an earlier attempt. A terminal verdict on a
    gone process shows it finished. With no evidence at all the label stands:
    nothing has happened yet, and inventing an advance would be as wrong as
    inventing an end.

    A delivered manifest is itself evidence the launch got past starting: a
    worker cannot report a verdict before it has run. That holds whatever the
    process table says, so a delivered report never falls back to the
    launcher's pre-spawn label, which would render a finished run as
    dispatched. A process still reported alive outranks the report — the
    classifier reads that pairing as a deferred outcome, not a finished run —
    so the phase is working then.

    A worker record answers for every phase it was read in, not only while its
    process lives: the supervisor writes it once the worker is spawned, so its
    presence means the launch happened whatever the process table now says. An
    answer of "gone" is therefore evidence of the advance too, and only a
    record that names no pid leaves the label standing. Reading the answer as
    proof only while it was ``True`` let the phase fall back to the pre-spawn
    label the moment the worker exited, so a run that had already been reported
    working was reported dispatched again. Presence is the launch evidence and
    is read without the host gate that liveness carries: whether the pid can be
    probed *here* decides only whether the worker is alive now, while a record
    sitting in the run's directory proves the launch happened wherever it did,
    so a run whose launching host is another machine still advances past
    starting and is never rendered dispatched for it.

    An assistant record in the run's newest stream answers the same way, and it
    is the evidence left when nothing else has been written: the phase advances
    only when ``observe`` folds the stream, so a worker that has been thinking
    and editing for an hour keeps the label its launcher set until a reader
    happens to run one. The record is the worker's own first turn rather than a
    stream's mere existence, which an earlier attempt can leave behind, and it
    is consulted last so the stronger answers above decide first.
    """
    if phase not in _PRE_SPAWN_PHASES:
        return phase
    if manifest_status in TERMINAL_MANIFEST_STATUSES:
        return "working" if alive is True else "complete"
    if ended_exit is not None:
        return "complete"
    if worker_record_names_pid or commits_beyond_base:
        return "working"
    if stream_shows_work:
        return "working"
    return phase


def _carries_orientation_write(text: str, data: Mapping[str, Any]) -> bool:
    """Whether a manifest body is a worker's orientation write and nothing more.

    Every dispatch records where it is working before it has a status, so a body
    carrying the orientation keys and no status line is a run one minute into its
    life rather than a delivery that failed to declare a verdict. The raw body is
    read because the manifest reader requires a status key. A parsed body is
    accepted too, so a reader that once tolerated a missing status still lands
    here.

    A body with a ``status:`` line is not this case at all: whatever it says,
    the file has moved past its orientation write.
    """
    if data and data.get("orientation_worktree"):
        return not str(data.get("status") or "").strip()
    if "orientation_worktree" not in text:
        return False
    return not any(line.startswith("status:") for line in text.splitlines())


def _manifest_carries_no_verdict_yet(text: str, data: Mapping[str, Any]) -> bool:
    """Whether a manifest body holds no verdict a reader can act on yet.

    Several bodies read this way. The orientation write is the first — the tree,
    the base revision and the write paths, before any status exists. A body
    written loosely enough that the reader refuses it (a list field joined with
    a separator the parser does not accept, or a status word outside the
    vocabulary) is the same absence read from a later moment: the worker is
    mid-turn and the verdict it will write is not there yet. An unsubstituted
    status template is the same again, for a worker that has not replaced its
    placeholder. Only a body carrying a status the reader recognises is a
    written verdict, and this answers false for that.
    """
    if _carries_orientation_write(text, data):
        return True
    status = str(data.get("status") or "").strip().lower()
    if status in TERMINAL_MANIFEST_STATUSES:
        return False
    return bool(text.strip())


def _orientation_write_of_a_run_in_motion(
    record: Mapping[str, Any],
    *,
    alive: bool | None,
    worker_alive: bool | None,
    manifest_text: str,
    manifest_data: Mapping[str, Any],
) -> bool:
    """Whether a run in motion holds a manifest with no written verdict yet.

    The file alone cannot answer this: a stub and the first minute of a turn are
    the same bytes, and the difference is whether the worker is still writing
    them. The body's own reading — the orientation write, a body the reader
    refuses, or an unsubstituted template — says a verdict is missing; only this
    worker's motion says whether it is still coming. Liveness is that difference
    where it can be read, and it must be a positive answer — a worker whose
    process is gone left its stub behind as the missing verdict it may well be,
    and the word for that stands. Beside liveness the reading wants the evidence
    the phase derivation uses for the same run, so the two surfaces cannot
    disagree: a worker record naming a pid, or an assistant turn in the run's
    newest stream, says the launch got past starting.

    Liveness can also be *unknown*, and that is not the same as gone. A run
    launched on another host carries a pid this reader's process table cannot
    look up, so no answer comes back — most often because the reader classifies
    a producer's fleet from a different login node. Reading that silence as an
    end draws a working run halted the moment it opens its manifest and sends a
    reader to resume work in flight. The run's own stream decides instead: a
    worker still writing has an assistant turn in its newest stream, and one
    written inside the stall window the stall clock already applies is a run in
    motion. A proven-gone process is still refused above that, and a proven-live
    one is decided as before.
    """
    if alive is False:
        return False
    if not _manifest_carries_no_verdict_yet(manifest_text, manifest_data):
        return False
    if alive is True:
        if worker_alive is True:
            return True
        return _newest_stream_shows_work(record)
    return _newest_stream_in_motion(record)


def _newest_stream_quiet_seconds(
    record: Mapping[str, Any], *, now_seconds: float | None = None
) -> int | None:
    """How long the run's newest stream has been silent, or None with no stream.

    The stream's own clock, with no attempt bound applied: a caller asking
    whether the worker that wrote this stream is still writing wants the
    stream's silence, which no record written by a later launch can shorten.
    """
    found = _record_newest_stream(record)
    if found is None:
        return None
    moment = time.time() if now_seconds is None else now_seconds
    return max(0, int(moment - found[1]))


def _newest_stream_in_motion(
    record: Mapping[str, Any],
    *,
    now_seconds: float | None = None,
    from_stream_alone: bool = False,
) -> bool:
    """Whether a run whose liveness is unknown is producing output right now.

    The reading a run launched elsewhere gets in place of a process-table
    answer: the newest stream carries an assistant turn and was written inside
    the stall window the stall clock already applies, so a reader on this host
    sees the same thing a proven-live worker shows rather than a halt. A stream
    that is too old, or holds no assistant turn, answers false — the run may be
    in flight elsewhere, but nothing here shows it, and the missing verdict
    stands as unwritten. No window is introduced: the same
    :data:`LOG_STALE_AFTER_SECONDS` bound that decides a stalled run decides
    this one.

    ``from_stream_alone`` drops the attempt bound. A caller deciding whether a
    run's *previous* worker has stopped asks about the stream, and the attempt
    clock is dated from the record a launch publishes for the attempt it is
    starting — so a door reading that clock after starting its own attempt sees
    a run launched this instant and reads three hours of silence as output. That
    record is the new attempt's, and is no evidence about the worker that wrote
    the stream.
    """
    if not _newest_stream_shows_work(record):
        return False
    if from_stream_alone:
        silence = _newest_stream_quiet_seconds(record, now_seconds=now_seconds)
        return silence is not None and silence <= LOG_STALE_AFTER_SECONDS
    moment = time.time() if now_seconds is None else now_seconds
    return _run_stream_quiet_seconds(record, now_seconds=moment) <= (
        LOG_STALE_AFTER_SECONDS
    )


def _worker_record(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The run's own worker record, or None when none was written or readable."""
    try:
        data = json.loads((_run_directory(record) / WORKER_RECORD_NAME).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, Mapping) else None


def _worker_record_liveness(record: Mapping[str, Any]) -> bool | None:
    """Whether the worker pid the run recorded for itself is still running.

    None answers "nothing to ask": no worker record, an unreadable one, or one
    naming no pid. Reported as its own fact rather than folded into the
    pointer's answer, because a supervisor that has exited before its worker
    takes the pointer pid with it while the work continues.

    The worker record carries no host of its own, so its pid is meaningful only
    on the machine that issued it: a number live here is no evidence about a run
    launched *elsewhere*, and reading it as one hands a foreign run a life this
    host cannot support. The read is therefore refused only for a run whose own
    launching host names a different machine. An unnamed host is not refused:
    the resumed-attempt deferral this fact exists for reads a run whose pointer
    cannot be resolved here, and a pointer written before the launching host was
    recorded names none, so refusing it would leave exactly the resumed run the
    deferral was built for with no liveness at all. The pid itself is decided by
    ``runs.record_process_alive``, which owns the start-tick comparison that
    keeps a recycled number from reading as the registered worker.
    """
    data = _worker_record(record)
    if data is None:
        return None
    if _record_is_known_foreign(record):
        return None
    return runs.record_process_alive(data, process_alive)


def _worker_launch_seconds(record: Mapping[str, Any]) -> float | None:
    """The instant the run's current worker record says it was launched."""
    data = _worker_record(record)
    if data is None:
        return None
    raw = str(data.get("launched_at") or "").strip()
    if not raw:
        return None
    launched = parse_utc(raw)
    return launched.timestamp() if launched is not None else None


def _manifest_written_before(manifest: Path, started_seconds: float | None) -> bool:
    """Whether the manifest's last write precedes the instant given.

    Unreadable evidence answers False on both sides — a manifest the reader
    cannot date, or an attempt nothing dates, never invents a comparison.
    """
    if started_seconds is None:
        return False
    try:
        written = manifest.stat().st_mtime
    except OSError:
        return False
    return written < started_seconds


def _manifest_predates_the_current_attempt(
    record: Mapping[str, Any], manifest: Path
) -> bool:
    """Whether the manifest was last written before the current attempt began.

    The single owner of that question. A manifest last written before the
    current attempt began cannot be that attempt's report, whether the run is
    being read for promotion or for its state. Two records can date the current
    attempt and either is authoritative when it is the only one present: the
    worker record's launch, which the supervisor writes when it spawns the
    attempt, and the attempt record's start, which the resume writes before the
    supervisor can spawn anything. The worker's launch is read first because a
    worker that started after the manifest cannot have written it, and the
    attempt's start answers for the window before that worker registers.
    """
    started = _worker_launch_seconds(record)
    if started is None:
        started = _attempt_started_seconds(record)
    return _manifest_written_before(manifest, started)


def _worker_launched_after_manifest(record: Mapping[str, Any], manifest: Path) -> bool:
    """Whether the run's current worker started after the manifest was written.

    A resumed attempt reuses its run directory, so the manifest beside the
    pointer may be the judgement an earlier turn left. Its own launch time is
    the fact that separates the two: a worker that started after the manifest
    was last written cannot have written it, so a terminal status the file still
    carries belongs to the superseded attempt rather than to the worker running
    now. Unreadable evidence answers False — the reading never invents a launch
    it did not observe. This is the same comparison
    :func:`_manifest_predates_the_current_attempt` answers with the attempt
    clock added, restricted here to the worker's own launch because a promotion
    defers only on a worker it can see.
    """
    return _manifest_written_before(manifest, _worker_launch_seconds(record))


def _int_or_none(value: Any) -> int | None:
    """A recorded number, or None when the record carries none to read."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _worker_record_pid(record: Mapping[str, Any]) -> int | None:
    """The pid the run's own worker record names, or None when it names none."""
    data = _worker_record(record)
    if data is None:
        return None
    return _int_or_none(data.get("pid"))


def _process_children(pid: Any) -> list[int] | None:
    """The pids the kernel lists as a process's own children, or None.

    The kernel's child list is read rather than every process's parent field,
    because one worker's children cost a read each while a host-wide scan costs
    a read per process on the machine. Every thread's list is read: a child may
    have been forked by a thread rather than by the process's first one. None
    answers "could not be read" — the process has gone, or this kernel does not
    publish the list — and is not the same answer as a process with no
    children, so a caller never reports an absence it did not observe.
    """
    number = _int_or_none(pid)
    if number is None:
        return None
    tasks = Path("/proc") / str(number) / "task"
    try:
        thread_ids = [entry.name for entry in tasks.iterdir()]
    except OSError:
        return None
    children: list[int] = []
    read_any = False
    for thread_id in thread_ids:
        try:
            listed = (tasks / thread_id / "children").read_text()
        except OSError:
            continue
        read_any = True
        children.extend(int(token) for token in listed.split() if token.isdigit())
    return children if read_any else None


def _live_descendant(pid: Any) -> bool:
    """Whether a running process has a running process under it.

    A worker waiting on a job — a build, a scheduler reservation, a probe — is
    a worker whose own stream says nothing while the child does the work, so a
    live child is the evidence on this host that something is still moving.
    One level of the child list answers the whole question: a process's
    children are reparented the moment it exits, so a running grandchild is
    always listed under a running child, and a child the kernel has finished is
    a table entry its parent has not yet reaped rather than a process running
    anything.
    """
    children = _process_children(pid)
    if children is None:
        return False
    return any(runs.process_alive(child) is True for child in children)


def _process_reading(
    alive: bool | None,
    *,
    liveness_proven: bool,
    exit_record: Mapping[str, Any] | None,
) -> str:
    """The three-way process state a row states in words.

    One reading, because three callers quote it and they must not disagree: a
    stalled row says which situation its stall is, and the resume offer asks
    whether the end was observed before it is made. A life is only the first of
    the three; death is claimed only where something observed it — a pid checked
    on the reading host, which the row's own ``liveness_proven`` records, or the
    supervisor's exit record, which survives a pointer nobody updated and a pid
    no other machine can look up. A stored answer carried because the launching
    host could not be shown to be this host is neither observation, and neither
    is no answer at all, so those read as unproven rather than as a death.
    """
    if alive is True:
        return "alive"
    if alive is False and (liveness_proven is True or exit_record is not None):
        return "process gone"
    return "liveness unknown"


def _record_newest_stream(record: Mapping[str, Any]) -> tuple[Path, float] | None:
    """A record's newest stream, through the shared reader."""
    return newest_stream(_run_directory(record), include=(record.get("log_path"),))


def _run_stream_mtime(record: Mapping[str, Any]) -> float | None:
    """The newest write to any of the run's streams, or None when there is none.

    The stream is where an engine's own output lands, so its mtime is the one
    fact about a run that says it is producing something right now. Every
    stream a run has is considered, so a resumed or lane-changed run ages
    against the file it is writing now rather than the one it started with.
    Absent or unreadable is None rather than a zero: a run with no stream has
    taken no measurement, and a missing file must not read as infinitely stale.
    """
    found = _record_newest_stream(record)
    return found[1] if found is not None else None


# The run directory's own record of the current attempt's identity. A
# supervisor writes it before the attempt's worker can start, so it names the
# moment the attempt now running began even when the pointer predates the field.
ATTEMPT_RECORD_NAME = "attempt.json"


def _attempt_started_seconds(record: Mapping[str, Any]) -> float | None:
    """When the run's current attempt began, or None when nothing records it.

    Two records carry the moment, and the later one is the current attempt's.
    The pointer carries ``attempt_started_at`` once a supervisor wrote it, but a
    resume rewrites the pointer after it publishes the new attempt's identity,
    so in the window between them the pointer still dates the attempt that
    already ended while the attempt record beside it already names the new one.
    Reading the pointer first therefore dates a just-resumed run from its
    predecessor, so the predecessor's quiet reads as the run's own and it is
    drawn stalled. The attempt record is written when the attempt begins, so the
    later of the two that parse is the one the run is actually on, and neither
    record alone can date it earlier than it began.

    Absent from both means the run has no attempt clock, and its quiet time
    then falls back to the launch window a fresh dispatch gets. A run carrying
    only one of the two is still dated from that one.
    """
    candidates = [record.get("attempt_started_at")]
    try:
        marker = json.loads(
            (_run_directory(record) / ATTEMPT_RECORD_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        marker = None
    if isinstance(marker, Mapping):
        candidates.append(marker.get("attempt_started_at"))
    starts = []
    for raw in candidates:
        if not raw:
            continue
        started = parse_utc(str(raw))
        if started is not None:
            starts.append(started.timestamp())
    if not starts:
        return None
    return max(starts)


def _current_attempt_number(record: Mapping[str, Any]) -> int | None:
    """The attempt the run's attempt record names, or None when no record does.

    A resume publishes the attempt record before its supervisor can spawn a
    worker, so that record is the run's own statement that the attempt began. A
    run with no attempt record has no attempt identity to compare a worker
    record against, and is read from its pointer alone.
    """
    return _attempt_record_number(record)


def _attempt_record_number(record: Mapping[str, Any]) -> int | None:
    """The attempt the run's attempt record names, or None when there is none."""
    try:
        marker = json.loads(
            (_run_directory(record) / ATTEMPT_RECORD_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(marker, Mapping):
        return None
    return _int_or_none(marker.get("attempt"))


def _worker_record_names_attempt(record: Mapping[str, Any], attempt: int) -> bool:
    """Whether the run's worker record carries the attempt number given.

    The worker record is written once the supervisor spawns the attempt's
    worker, so its attempt number says which process it describes. A record
    naming another number belongs to an attempt that has already ended.
    """
    data = _worker_record(record)
    return data is not None and _int_or_none(data.get("attempt")) == attempt


def _exit_record_names_attempt(record: Mapping[str, Any], attempt: int) -> bool:
    """Whether the run's exit record is the one the attempt given recorded.

    The supervisor stamps the attempt number onto every receipt it writes, so a
    record naming another number belongs to an attempt that has already ended.
    An unstamped record names nothing and so is not evidence about this attempt.
    """
    data = _run_exit_record(record)
    if data is None:
        return False
    recorded = _int_or_none(data.get("attempt"))
    return recorded == attempt


def _attempt_awaits_its_worker(record: Mapping[str, Any]) -> bool:
    """Whether the deferral holds: the attempt has recorded nothing of its own.

    A resume advances the run by publishing the new attempt's identity and
    retiring the previous attempt's canonical worker and exit records, all
    before its supervisor can spawn anything. In the window that follows, the
    attempt record names attempt N and no worker record exists, while the
    pointer still carries attempt N-1's pid and phase because nothing has
    rewritten them yet. That pid is an earlier attempt's process, so its
    absence says nothing about attempt N, and reading it as attempt N's death
    draws a run that is only starting as halted.

    A run that has no attempt record answers False: it has no new attempt for
    the pointer to be silent about, and is classified from its pointer exactly
    as it always was. An attempt whose worker record exists answers False too —
    dead or alive, that record is the process the run is being read from.

    An exit record naming attempt N ends the deferral: that attempt has
    recorded its own end, and any end it recorded is the reading a reader
    wants.
    """
    attempt = _current_attempt_number(record)
    if attempt is None:
        return False
    if _worker_record_names_attempt(record, attempt):
        return False
    return not _exit_record_names_attempt(record, attempt)


def _stranded_attempt_clause(record: Mapping[str, Any]) -> str:
    """The reason a resumed attempt that wrote no worker record is stranded."""
    age = (
        f"more than {STRANDED_LAUNCH_BOUND_SECONDS}s"
        if _attempt_started_seconds(record) is not None
        else "an unrecorded span"
    )
    return (
        f"a stranded launch: the current attempt has held no worker record, "
        f"stream or launch log of its own for {age}, so the resume was cut off "
        "before it spawned and nothing recorded an end"
    )


def _resumed_launch_is_stranded(
    record: Mapping[str, Any], *, now_seconds: float
) -> bool:
    """Whether a resumed attempt has awaited its worker past the launch bound.

    :func:`_stranded_launch` reads a pointer that named no process, and a
    resumed run's pointer always names the earlier attempt's, so it can never
    catch this case. The deferral carries the same bound itself: within it the
    run reads as starting, and past it the pointer holds a claim no worker
    backs, which is the stranded-launch reading.
    """
    if not _attempt_awaits_its_worker(record):
        return False
    started = _attempt_started_seconds(record)
    if started is None:
        return False
    return now_seconds - started > STRANDED_LAUNCH_BOUND_SECONDS


def _claim_registered_seconds(record: Mapping[str, Any]) -> float | None:
    """When the run's dispatch claim was registered, or None when nothing records it.

    The claim is written beside the pointer before the launch composes anything
    else, and a launch refused anywhere after that point removes both. So a
    claim left in the run directory is a launch that was admitted and then
    stopped before its supervisor existed, and the instant it names is the
    earliest moment the run can be dated from.

    The read belongs to ``reckon.crew.dispatch_claims``, beside the claim's
    writer, and every caller reaches that one reader: it validates the claim
    against the run it names, and a second copy here would be free to drift from
    it about the same file.
    """
    # Imported here rather than at module scope: the launch module reaches into
    # this one for liveness readings, so a module-scope import would be a cycle.
    from reckon.crew.dispatch_launch import _claim_registration_for_worker

    raw = _claim_registration_for_worker(
        _run_directory(record), str(record.get("run_id") or "")
    )
    registered = parse_utc(raw)
    return registered.timestamp() if registered is not None else None


def _claim_records_its_holder(record: Mapping[str, Any]) -> bool:
    """Whether the run's claim names the process whose liveness decides it.

    A station launch publishes ``holder_pid`` and ``holder_host`` beside its
    claim's registration instant, and :func:`_launch_claim_holder_is_alive`
    judges the launch by that process. A claim carrying no holder names no
    process at all, so this host has nothing to call gone for it.
    """
    from reckon.crew.dispatch_claims import read_claim

    claim = read_claim(_run_directory(record), str(record.get("run_id") or ""))
    return bool(claim.get("holder_pid")) and bool(claim.get("holder_host"))


def _claim_or_creation_seconds(record: Mapping[str, Any]) -> float | None:
    """When a launch with no attempt clock began, or None when nothing dates it.

    The attempt clock is the launch's own statement of when it began, and it is
    the reading whenever it exists. A cli launch cut off between composing its
    pointer and spawning its supervisor writes no attempt record, so it holds
    no attempt clock at all and would read as one in flight forever. Such a
    launch is still dated: first from the claim its dispatch registered in the
    run directory, and failing that from the pointer's own ``created_at``, and a
    run holding neither is left undated.

    An ``in-harness`` launch is dated only from a claim that names its holder.
    That kind covers both a station launch, which publishes the holder process
    beside the claim, and a run whose liveness belongs to the harness that
    called the dispatch: the second leaves no process on this host to find gone,
    so a claim without a holder proves nothing about it and the pointer keeps
    the reading it had.
    """
    if str(record.get("launch") or "") == "in-harness" and not (
        _claim_records_its_holder(record)
    ):
        return None
    claimed = _claim_registered_seconds(record)
    if claimed is not None:
        return claimed
    created = parse_utc(str(record.get("created_at") or ""))
    return created.timestamp() if created is not None else None


def _stranded_launch_age_seconds(
    record: Mapping[str, Any], *, now_seconds: float
) -> float | None:
    """Seconds since the launch clock began, or None when the run holds no clock.

    The clock is the current attempt's own start where a caller recorded one.
    A launch cut off before it composed that record holds only the claim its
    dispatch published, and a station launch composes its pointer through the
    same path a cli launch does, so the fallback is not the launch kind's:
    every launch that recorded no attempt start is dated from its claim or its
    creation, less the ``in-harness`` pointer whose claim names no holder (see
    :func:`_claim_or_creation_seconds`). Without it such a launch never ages,
    and a station launch that stopped at ``claim-published`` with its holder
    gone is held as in flight for as long as its pointer lives, which is what
    leaves nothing to redispatch it.
    """
    started = _attempt_started_seconds(record)
    if started is None:
        started = _claim_or_creation_seconds(record)
    if started is None:
        return None
    return now_seconds - started


def _launch_claim_holder_is_alive(record: Mapping[str, Any]) -> bool:
    """Whether this host can prove the claim still belongs to a live process."""
    from reckon.crew.dispatch_claims import read_claim
    from reckon.crew.gc import _process_start_epoch

    claim = read_claim(_run_directory(record), str(record.get("run_id") or ""))
    if claim.get("holder_host") != _reading_host():
        return False
    pid = claim.get("holder_pid")
    launched = parse_utc(str(claim.get("launched_at") or ""))
    if not isinstance(pid, int) or pid <= 0 or launched is None:
        return False
    if process_alive(pid) is not True:
        return False
    started = _process_start_epoch(pid)
    return started is not None and started <= launched.timestamp()


def _budget_reports_a_reading(budget: Any) -> bool:
    """Whether a pointer's budget block holds a measurement, not the placeholder.

    ``reckon._backends.unknown_budget`` is what every pointer is composed with
    before anything launches, so its presence on a pointer is the launcher's own
    act. What an observer that folded a worker's stream adds is one of the
    block's readings: a headroom label other than unknown, a numeric
    utilisation, a token count, a cost, a rate-limit window, a threshold verdict
    or a refusal. A block holding none of them measures nothing.

    A block that is present but empty, or absent, likewise reports no reading.

    An observer can also fold a stream and find no rate-limit event, which yields
    the same shapeless block. That costs nothing here: the stream it folded is
    itself spawn evidence through :func:`_record_newest_stream`, and a fold that
    observes nothing is not a fact about a worker's spawn; the composition
    placeholder is the same shape and must not be read as one.
    """
    if not isinstance(budget, Mapping):
        return False
    if str(budget.get("headroom") or "").strip() not in ("", "unknown"):
        return True
    if budget.get("refusal"):
        return True
    tokens = budget.get("tokens")
    if tokens is not None and tokens != {}:
        return True
    for key in (
        "cost_usd",
        "utilisation_pct",
        "rate_limit_type",
        "rate_limit_period_minutes",
        "resets_at",
        "threshold_status",
        "surpassed_threshold",
    ):
        if budget.get(key) is not None:
            return True
    return False


def _spawn_evidence(record: Mapping[str, Any]) -> bool:
    """Whether the launch left anything showing that a worker was started.

    A pre-spawn phase is the launcher's label, and it stops describing a run the
    moment the run's own records show a spawn: a pid, the supervisor's worker
    record, a stream, the launch log a worker was started against, or the budget
    an observer folded from that worker's stream. Any one of them is evidence
    the run reached a worker, whose liveness and outputs the reading then has to
    consult. A phase label left behind while the worker ran is a stale label,
    not an unstarted request, so a reader asking whether a pointer is still
    waiting to start asks this first.

    This is the same evidence :func:`_stranded_launch` calls a launch somewhere
    in flight, read on its own because the two questions are different: a launch
    still composing and a launch whose worker has come and gone both carry it,
    and only the age separates them.

    A budget counts only when it carries a reading. Every pointer is composed
    with the placeholder :func:`reckon._backends.unknown_budget` before anything
    launches, so its mere presence is the launcher's own act and not evidence of
    a worker — a compose that stopped before spawning holds one too.
    """
    if record.get("pid"):
        return True
    if _budget_reports_a_reading(record.get("budget")):
        return True
    if _worker_record(record) is not None:
        return True
    if _record_newest_stream(record) is not None:
        return True
    stderr_path = str(record.get("stderr_path") or "").strip()
    return bool(stderr_path) and Path(stderr_path).exists()


def _claim_step_age_seconds(
    record: Mapping[str, Any], *, now_seconds: float
) -> float | None:
    """Seconds since the launch's claim last advanced its step."""
    from reckon.crew.dispatch_claims import LAUNCHED_STEPS, read_claim

    claim = read_claim(_run_directory(record), str(record.get("run_id") or ""))
    if str(claim.get("step") or "") in LAUNCHED_STEPS:
        return None
    step_at = parse_utc(str(claim.get("step_at") or ""))
    if step_at is None:
        return None
    return now_seconds - step_at.timestamp()


def _launch_span_ceiling_exceeded(
    record: Mapping[str, Any], *, now_seconds: float
) -> bool:
    """Whether the launch's claim has stood at a pre-worker step past the ceiling.

    The step advances when the launch reaches its worker, so a claim still at a
    pre-worker step after the ceiling has not advanced for an hour. A claim that
    advanced, or one that records no step clock, is left to the rules that read
    its holder.
    """
    age = _claim_step_age_seconds(record, now_seconds=now_seconds)
    return age is not None and age > LAUNCH_SPAN_CEILING_SECONDS


def _stranded_launch(record: Mapping[str, Any], *, now_seconds: float) -> bool:
    """Whether a launch that recorded nothing stopped happening past the bound.

    The phases a launch holds before it spawns are shared with a launch that is
    merely young, so the age alone cannot decide and neither can the phase:
    what separates the two is evidence. A spawned worker leaves a worker record,
    a stream, or a launch log in the run directory, so a pointer whose session
    wrote any of them is somewhere in flight whatever its phase says. With none
    of them written and the clock past the bound, the claim holder decides:
    a live local process that began no later than the claim is still composing
    the launch. A newer process with the same pid does not own that claim.
    A holder on another host supplies no local liveness evidence.

    The clock is the current attempt's own start, which the launch composes on
    the pointer before spawning anything, and failing that the claim or creation
    instant the launch leaves behind. A pointer holding neither has nothing to
    age it and is left as one in flight.

    The holder does not decide alone. A long-lived door keeps its claim alive
    however long its launch has been dead, so a claim still at a fresh step is
    also dated from its step: past the ceiling with the step unadvanced, the
    launch never reached its worker whatever process published the claim, and
    the absence of an advance is the reading.
    """
    if str(record.get("phase") or "") not in _PRE_SPAWN_PHASES:
        return False
    if _spawn_evidence(record):
        return False
    if _launch_span_ceiling_exceeded(record, now_seconds=now_seconds):
        return True
    age = _stranded_launch_age_seconds(record, now_seconds=now_seconds)
    if age is None:
        return False
    return age > STRANDED_LAUNCH_BOUND_SECONDS and not _launch_claim_holder_is_alive(
        record
    )


def _run_stream_quiet_seconds(record: Mapping[str, Any], *, now_seconds: float) -> int:
    """Quiet time for a run, from its current attempt's own log and launch.

    Two clocks bound the reading, and the later of them decides. One is the
    newest stream the run has written: a resume or a superseded attempt writes
    a new file while the pointer keeps naming the old one, so the newest stream
    is the attempt's own output where one exists, and a fresh resume or lane
    change keeps the run working. The other is the attempt's launch, taken from
    the attempt record when a supervisor published one and otherwise from the
    same pointer-and-creation clock a fresh dispatch falls back to.

    A superseded attempt's stream must not age the run. A run resumed seconds
    ago reads ``stalled`` when its predecessor's stream is old and the resumed
    attempt has not written its own log yet, because the reading came from the
    attempt that already ended. Capping the stream's silence at the launch
    clock keeps such a run inside the window a fresh dispatch gets, and the
    clock grows with the run, so a resume that never writes its own log still
    stalls once that window has genuinely elapsed.
    """
    found = _record_newest_stream(record)
    if found is None:
        quiet = _stream_quiet_seconds(record, now_seconds=now_seconds)
    else:
        quiet = max(0, int(now_seconds - found[1]))
    attempt_started = _attempt_started_seconds(record)
    if attempt_started is None:
        # Nothing recorded when the attempt began, so the launch window a
        # fresh dispatch gets is the only launch clock there is: the pointer a
        # resume just rewrote, or the run's creation moment.
        launch = _stream_quiet_seconds(record, now_seconds=now_seconds)
    else:
        launch = max(0, int(now_seconds - attempt_started))
    return min(quiet, launch)


def _declared_wait_age_seconds(
    *,
    started_seconds: float,
    stream_mtime: float | None,
    now_seconds: float,
) -> int:
    """Age a declared wait, without counting time the run was writing output.

    A worker that is producing output is not parked, whatever its manifest
    declares. Measured 2026-09-18: a run was escalated from waiting to
    wait-aged at 1804 seconds while its newest stream file was zero minutes
    old and still growing, because the age was read from the declaration and
    nothing compared it against the run's own output. The clock that matters
    is therefore the later of the two, so a declaration sitting above a live
    stream stays young until the output actually stops — which is what makes
    wait-aged usable as a recovery trigger rather than a reading a coordinator
    has to take a second measurement to disbelieve.
    """
    latest = started_seconds
    if stream_mtime is not None and stream_mtime > latest:
        latest = stream_mtime
    return max(0, int(now_seconds - latest))


# A wait's observation is the probe's own output line, matched against the
# declared terminal states. A probe that prints a structured document can never
# produce such a state: the last line of ``sacct --json`` is a closing brace.
# The recommended scheduler query prints one state named on the command line
# instead, and the refusal names it rather than the fault alone.
_SACCT_STRUCTURED_OUTPUT_FLAGS = ("--json", "--parsable", "--parsable2")
_SACCT_STATE_FORM = "sacct -n -X -o State -j"


def _wait_probe_prints_structured_output(probe: Sequence[str]) -> str:
    """The structured-output flag a probe carries, or "" when it prints states.

    A probe's observation is compared against its ``wait_terminal`` states, so a
    probe printing a JSON document or a machine-parsable table hands the reader
    its last line — ``}`` for ``sacct --json`` — which no state can equal.
    Measured 2026-10-13: a run declared ``["sacct", "--json", "-j", "1284803"]``
    with terminal ``["COMPLETED", ...]``, so its observation was ``}`` and it
    sat waiting about three hours after the job had completed. Only the
    ``sacct`` program is read here: the flags are shared with other tools whose
    output a caller may legitimately match, and a scheduler query is what a
    wait declaration carries far more often than anything else.

    The program is taken from the words the probe actually runs, so the same
    query reached through a shell or an interpreter's code string is read as
    the plain vector is.
    """
    if not probe:
        return ""
    command, words = _wait_probe_program_words(probe)
    tokens = [command, *words]
    for index, token in enumerate(tokens):
        if Path(token).name != "sacct":
            continue
        for item in tokens[index + 1 :]:
            flag = str(item).split("=", 1)[0]
            if flag in _SACCT_STRUCTURED_OUTPUT_FLAGS:
                return flag
        return ""
    return ""


def _wait_observation_defect(observed: Any) -> str:
    """Name a probe observation that cannot be a state token, or "".

    The observation is the line a wait's terminal list is matched against, so
    an observation carrying no word character at all — empty, or punctuation
    alone such as the ``}`` that closes a JSON document — can never equal a
    declared state and the wait can never lift. Read at classification so the
    row and the live view show it instead of a silent park. A probe that could
    not answer is a separate reading (``unavailable``) that carries a word, and
    is left to the row's own detail line.
    """
    if not isinstance(observed, str):
        return ""
    if any(character.isalnum() for character in observed):
        return ""
    return (
        f"wait-key defect: the wait probe observed {observed!r}, which carries "
        "no word-like state token, so it can never equal a declared terminal "
        "state and the wait cannot lift; make the probe print a state name"
    )


def _manifest_wait(
    manifest_data: Mapping[str, Any],
    manifest: Path,
    *,
    now_seconds: float,
    stale_after_seconds: int,
    stream_mtime: float | None = None,
    previous_lift: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return the external-wait declaration a manifest actually holds.

    None means the manifest holds no wait — either it is not waiting at all, or
    it carries the four wait fields without a wait in them. A worker recording
    where it stands at orientation is not a parked run during an orientation:
    reading the mere presence of the fields as a declaration put healthy
    workers in the waiting column, aged them into wait-aged, and offered them
    to the resume sweep, which resumed them on a probe that was trivially
    true. A declaration whose condition names no wait, or whose probe cannot
    report a pending state, is therefore no declaration at all.

    A declaration that survives both readings still ages against the run's own
    output: a worker whose stream is still being written is producing, not
    parked, so the age of its wait is measured from the newer of the wait's
    declaration and the last stream write.

    A declaration whose terminal list names a state its own probe reports while
    the awaited job is still live is refused rather than honoured: it can never
    report a pending state, so it reads satisfied on every sweep and offers its
    run to the resume loop forever. The offending token is named in the refusal
    so the repair is a one-line edit rather than a reread of the probe.

    A declaration whose probe cannot fail is refused as invalid, with the
    probe named, and for the same reason: it names nothing outside the worker
    — ``echo pending``, ``git rev-parse HEAD`` — so it reports the same thing
    whatever the awaited work is doing and can neither end a wait nor report
    one still pending. The refusal names the probe rather than reducing the
    declaration to nothing, because the shape is one a worker can repair from
    the row.

    A condition takes one of two shapes. An argument vector is the one a
    scheduler query needs; ``wait_file`` is the ordinary one, because a worker
    waits for a job's log far more often than for a scheduler to report that
    the job left the queue. It names one path or an array of paths, and its
    probe and terminal are derived from those paths rather than declared, so
    the declaration reads as a wait in the same shape as any other. Two
    readers then answer it, and they are not one implementation: the sweep's
    reader in ``reckon/crew/resumption.py`` runs the derived vector and its
    ``exit:0`` sentinel and is the one that lifts a park, while
    ``_run_wait_condition_probe`` below looks for the paths directly and
    returns a row naming the ones still missing. Both must read the same
    declaration, and a case in ``tests/test_wait_shapes.py`` pins the lift
    through the sweep because a case that stops at the classifier's reader
    cannot show a run is ever resumed.

    A probe that is present but unreadable is refused by naming the shapes the
    reader does accept, and never reduced to the absence of a probe: a worker
    whose declaration was discarded reported to a coordinator as a worker that
    had declared nothing, which is a failure invisible at the moment it could
    still be repaired.

    ``previous_lift`` is the pointer's record of the last condition that lifted
    this run. A declaration identical to the one already lifted, arriving again
    after the worker re-parked, is the same condition reporting terminal a
    second time without ending: a wait-key defect, marked on the wait so the
    reader sees why the lift loop is stopped instead of watching it repeat.
    """
    if str(manifest_data.get("status") or "").strip().lower() != WAITING_STATUS:
        return None
    condition = str(manifest_data.get("wait_condition") or "").strip()
    declared_probe = _wait_probe(manifest_data.get("wait_probe"))
    files = _wait_file_paths(manifest_data.get("wait_file"))
    declared_terminal = _wait_terminal_values(manifest_data.get("wait_terminal"))
    if _wait_condition_declares_no_wait(condition):
        return None
    if _wait_probe_is_a_no_op(declared_probe):
        return None
    # A file condition's end is its paths' existence, so the terminal the
    # reader matches is derived rather than declared: one probe path answers
    # both shapes, and a file condition needs no exit-code sentinel written by
    # hand for the sweep that lifts it to read.
    terminal = declared_terminal or (["exit:0"] if files else [])
    probe = _wait_file_probe(files) if files else declared_probe
    resume_brief = str(manifest_data.get("resume_brief") or "").strip()
    missing = [
        name
        for name, value in (
            ("wait_condition", condition),
            ("wait_probe", probe),
            ("wait_terminal", terminal),
            ("resume_brief", resume_brief),
        )
        if not value
    ]
    # A shape the reader does not understand is refused by naming what it does
    # accept, so the declaration reaches the follower as something to repair
    # rather than as a worker that declared nothing.
    missing.extend(
        reason
        for reason in (
            _wait_probe_shape_refusal(manifest_data.get("wait_probe")),
            _wait_file_shape_refusal(manifest_data.get("wait_file")),
        )
        if reason
    )
    if files and declared_probe:
        missing.append("either wait_probe or wait_file, not both: a wait has one shape")
    if declared_probe and _wait_probe_cannot_fail(declared_probe):
        # A probe that runs but cannot differ is satisfied unconditionally, so
        # a wait resting on it reads the same however the awaited work is
        # doing. The refusal names the probe and the references the reader
        # accepts, because the repair is a one-line edit to the declaration.
        interpreter = _wait_probe_interpreter_code(declared_probe)
        if interpreter:
            program, _ = interpreter
            missing.append(
                f"wait_probe {[str(item) for item in declared_probe]!r} cannot "
                f"fail: the probe runs the interpreter {program} whose code "
                "string names no reference the reader recognises — no job id, "
                f"pid, port or path; {_WAIT_ACCEPTED_SHAPES}; a scheduler query "
                f"prints one state with {_SACCT_STATE_FORM} <id>"
            )
        else:
            missing.append(
                f"wait_probe {[str(item) for item in declared_probe]!r} cannot "
                "fail: it names nothing outside the worker — no job id, pid, port "
                "or path — so its result cannot differ between sweeps and it tests "
                f"nothing; {_WAIT_ACCEPTED_SHAPES}"
            )
    if files and declared_terminal:
        missing.append(
            "wait_terminal alongside wait_file, where the condition ends when "
            "its paths exist"
        )
    structured_form = _wait_probe_prints_structured_output(declared_probe)
    if structured_form:
        # A probe that prints a structured document hands its last line to the
        # reader, so the declaration can never lift. The refusal names the
        # replacement form because the repair is a one-line edit to the probe.
        missing.append(
            f"wait_probe {[str(item) for item in declared_probe]!r} prints "
            f"structured output ({structured_form}), whose last line is never "
            f"a state a wait_terminal can name; use {_SACCT_STATE_FORM} <id> "
            "instead"
        )
    unemitted = _wait_terminal_names_no_probe_state(declared_terminal)
    if unemitted:
        missing.append(
            f"wait_terminal listing {unemitted!r}, an exit-code sentinel "
            f"rather than a state the probe prints; {_WAIT_ACCEPTED_SHAPES}"
        )
    live_token = _wait_terminal_names_a_live_state(terminal, probe)
    if live_token:
        missing.append(
            f"wait_terminal listing {live_token!r}, a state the probe reports "
            "while the awaited job is still live"
        )
    started = None
    started_value = str(manifest_data.get("wait_started_at") or "").strip()
    if started_value:
        timestamp_value = _unquote_wait_declaration_scalar(started_value)
        started = parse_utc(timestamp_value)
        if started is None:
            missing.append("readable wait_started_at")
    if started is None:
        try:
            started_seconds = manifest.stat().st_mtime
        except OSError:
            started_seconds = now_seconds
    else:
        started_seconds = started.timestamp()
    age_seconds = _declared_wait_age_seconds(
        started_seconds=started_seconds,
        stream_mtime=stream_mtime,
        now_seconds=now_seconds,
    )
    expected_seconds, expected_error = _wait_expected_seconds(
        manifest_data, default_seconds=stale_after_seconds
    )
    if expected_error:
        missing.append(expected_error)
    signature = _wait_declaration_signature(condition, probe, terminal, resume_brief)
    wait_key_defect = ""
    if structured_form:
        wait_key_defect = (
            f"wait-key defect: wait_probe "
            f"{[str(item) for item in declared_probe]!r} prints structured "
            f"output ({structured_form}), so its observation can name no state "
            f"token; use {_SACCT_STATE_FORM} <id> instead"
        )
    if (
        not wait_key_defect
        and isinstance(previous_lift, Mapping)
        and previous_lift.get("trigger") == signature
    ):
        wait_key_defect = (
            "wait-key defect: this declaration already lifted the run and has "
            "come back unchanged, so its terminal state "
            f"({', '.join(terminal) or 'unset'}) did not end the wait; the "
            "lift loop stays stopped until the declaration changes"
        )
    return {
        "condition": condition,
        "probe": probe,
        "terminal": terminal,
        "files": files,
        "resume_brief": resume_brief,
        "started_at": started_value
        or datetime.fromtimestamp(started_seconds, tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "age_seconds": age_seconds,
        "expected_horizon_seconds": expected_seconds,
        "overdue": age_seconds > expected_seconds,
        "signature": signature,
        "valid": not missing,
        "error": "missing or invalid " + ", ".join(missing) if missing else "",
        "wait_key_defect": wait_key_defect,
    }


#: A cancelled job's state, in the spellings a scheduler prints it. Slurm's
#: ``CANCELLED+`` marks a batch step of the cancelled job.
_WAIT_CANCELLED_STATES = frozenset({"cancelled", "canceled", "cancelling", "canceling"})

#: An elapsed time of nothing at all: the job held its allocation for no time.
_WAIT_ZERO_ELAPSED = frozenset({"00:00:00", "0:00:00", "0-00:00:00"})

#: The answers a probe gives when it reported no state at all: a missing or
#: unreadable value is not a live one, but it is not ``absent`` either — the
#: condition is pending on the paths or on the scheduler and nothing has said
#: otherwise. Only a probe that reported nothing lands here, and only a state
#: is read from what it did report.
_WAIT_STATE_NOT_REPORTED = frozenset({"", "unavailable", "unknown", "none", "absent"})


def _wait_probe_live_state(wait: Mapping[str, Any], observation: Any) -> str:
    """The state a wait's own probe reported while the awaited work has not ended.

    A ``wait_file`` condition declares no probe of its own — this reader derives
    one from the paths, and their absence is the wait's own state rather than
    anything the awaited work said about itself — so a file condition reports no
    live state here.

    What counts as "ended" is the declaration's own terminal list, not a
    vocabulary this reader carries.
    :data:`reckon.crew.process_liveness._JOB_LIVE_STATES` and
    :data:`reckon.crew.recovery_wait._WAIT_LIVE_STATE_TOKENS` name the states
    the two readers already know, and neither is complete: a scheduler prints
    ``QUEUED``, ``REQUEUED``, ``RESIZING`` and ``SIGNALING`` as well, and a
    vocabulary that has to grow before a reading works reintroduces the default
    horizon exactly when a new spelling appears. So the answer decides: a state
    the declaration does not name as terminal is a live one, whatever it is
    called, and the name is carried through for the row.
    """
    if wait.get("files") or not _wait_probe_answered(observation):
        return ""
    if not isinstance(observation, Mapping):
        return ""
    observed = str(observation.get("observed") or "").strip()
    if not observed or observed.casefold() in _WAIT_STATE_NOT_REPORTED:
        return ""
    lines = [line.strip() for line in observed.splitlines() if line.strip()]
    if not lines or _wait_answer_names_terminal(wait, lines, lines[-1]):
        return ""
    return lines[0].split(maxsplit=1)[0].strip("\"'()[]{}:;,").casefold()


def _wait_probe_suspect(
    wait: Mapping[str, Any], observation: Any
) -> dict[str, Any] | None:
    """A wait probe naming a job that the scheduler cancelled before it ran.

    A job cancelled in the queue reports ``CANCELLED`` with an elapsed time of
    zero: nothing of the awaited work ever ran, so the state names the
    allocation's cancellation rather than the end of the condition the wait is
    on. A declaration lists ``CANCELLED`` among its terminal states — it is a
    way a job ends — and the reading then matches it and offers the run a
    resume, which is how a dispersed worker was woken against a job that never
    started. The reading is returned here as its own fact so the row can say
    the probe is suspect instead of reporting a terminal state.
    """
    if wait.get("files") or not _wait_probe_answered(observation):
        return None
    probe = [str(item) for item in (wait.get("probe") or ())]
    jobs = _wait_probe_job_ids(probe)
    if not jobs:
        return None
    observed = str(observation.get("observed") or "")
    words = [word.strip("\"'()[]{}:;,").casefold() for word in observed.split()]
    cancelled = next(
        (
            word
            for word in words
            if word.split("+")[0] in _WAIT_CANCELLED_STATES or word.startswith("cancel")
        ),
        "",
    )
    zero = next((word for word in words if word in _WAIT_ZERO_ELAPSED), "")
    if not cancelled or not zero:
        return None
    return {
        "state": cancelled,
        "observed": observed,
        "jobs": list(jobs),
        "detail": (
            f"the wait probe names job {', '.join(jobs)} and reported "
            f"{observed!r}: {cancelled!r} with no elapsed time, so the job was "
            "cancelled before it started and its state names the allocation's "
            "cancellation rather than the end of what this wait is on"
        ),
    }


def _wait_probe_reported_limit(wait: Mapping[str, Any], observation: Any) -> int | None:
    """The job's own time limit, in seconds, as the wait's probe reports it.

    The scheduler is the only party that knows how long a job may run, and a
    probe that asks for that field reports it beside the state: ``%L`` in a
    midday ``squeue`` format, ``Timelimit`` in an ``sacct`` one. A declaration
    that asks for neither is a declaration that never named a limit, so nothing
    is read here and the reader's default stays in force.

    The parse is :func:`reckon.crew.fleet_node.remaining_seconds`, the one
    owner of the scheduler's ``[DD-]HH:MM:SS`` wall clock and of its unbounded
    token, so a spelling learning there reaches this reading too.
    """
    if wait.get("files") or not _wait_probe_answered(observation):
        return None
    probe = [str(item) for item in (wait.get("probe") or ()) if str(item).strip()]
    if not _wait_probe_job_ids(probe):
        return None
    asked = " ".join(probe).casefold()
    if "%l" not in asked and "timelimit" not in asked and "time_limit" not in asked:
        return None
    if not _wait_probe_live_state(wait, observation):
        return None
    if not isinstance(observation, Mapping):
        return None
    observed = str(observation.get("observed") or "")
    for word in observed.replace(",", " ").split():
        limit = remaining_seconds(word.strip("\"'()[]{}:;"))
        if limit:
            return limit
    return None


def _wait_judged_against_itself(
    wait: dict[str, Any], observation: Any, *, horizon_declared: bool
) -> dict[str, Any]:
    """Judge a wait's overdue flag against its own limit and its own probe.

    A declaration's own horizon is the limit the wait named for itself, so the
    flag is what it always was: the age against that horizon. A declaration that
    names no horizon is held to the limit the scheduler reports for the job its
    probe names, when the probe asks the scheduler for that limit at all;
    ``horizon_declared`` says which of the two is in force. Measured
    2026-11-14: a multi-hour compute wait was read overdue and sent to
    "investigate" at 900 s while its probe reported the job RUNNING, so the
    reader had held a scheduler's job to a bound invented for a log file.

    While the probe reports a live state there is nothing to investigate, so the
    limit the scheduler reports for that job is the one in force rather than the
    reader's default. A probe that stops answering, or answers with something
    that is not a live state, is read against the horizon exactly as before, and
    a probe that names no job or asks for no limit leaves the default in force:
    the reading is the scheduler's own limit, not a general reprieve from the
    clock, so a wait nobody reported a limit for still ages into the alarm that
    reports it.

    The probe's own reading is also where a suspect declaration is caught, so
    the row and the overdue flag are judged on one answer rather than two.
    """
    wait["probe_live_state"] = _wait_probe_live_state(wait, observation) or None
    wait["suspect_probe"] = _wait_probe_suspect(wait, observation)
    if not horizon_declared:
        limit = _wait_probe_reported_limit(wait, observation)
        if limit is not None and wait.get("age_seconds") is not None:
            wait["expected_horizon_seconds"] = limit
            wait["overdue"] = float(wait["age_seconds"]) > limit
    return wait


def external_wait(
    record: Mapping[str, Any],
    *,
    now_seconds: float | None = None,
    stale_after_seconds: int = LOG_STALE_AFTER_SECONDS,
) -> dict[str, Any] | None:
    """Read a fresh external-wait declaration from one live pointer."""
    manifest = Path(str(record.get("manifest_path") or ""))
    _present, fresh = _run_chain_manifest_freshness(record)
    if not fresh:
        return None
    try:
        data = parse_manifest(manifest.read_text(encoding="utf-8"))
    except (OSError, ManifestParseError):
        return None
    moment = _utc_seconds() if now_seconds is None else float(now_seconds)
    return _manifest_wait(
        data,
        manifest,
        now_seconds=moment,
        stale_after_seconds=stale_after_seconds,
        stream_mtime=_run_stream_mtime(record),
        previous_lift=record.get("auto_resume"),
    )


def parked_on_declared_wait(
    record: Mapping[str, Any],
    *,
    now_seconds: float | None = None,
) -> dict[str, Any] | None:
    """The wait a run's worker is parked on, or None when it is not parked.

    A parked run has ended its turn: its manifest declares a wait the fleet's
    reader honours, and no worker this host can observe is still running it.
    The declaration is not enough on its own — a manifest keeps a wait block
    after the worker has been resumed — so a worker that is still running is
    not parked, whatever the stale declaration beside it says.

    A declaration the reader refuses is no park either: its probe cannot lift
    it, so the run waits on a repair rather than on its condition, and treating
    it as parked would admit a resume against work that never ended.

    A reservation newer than the worker record is no park either. Between a
    resume being admitted and its worker writing the run's worker record, the
    record still describes the attempt that parked, so a reading taken from the
    record alone would free the reservation the resume had just taken and admit
    a second launch beside a worker that is on disk nowhere yet. The reservation
    names the attempt it took, so a reservation for a later attempt than the
    record's — or one written after the record was — is held.

    Both the reservation door and the resume doors read this, so a parked run
    is refused by none of them for looking alive and by all of them once its
    worker is.
    """
    wait = external_wait(record, now_seconds=now_seconds)
    if wait is None or not wait.get("valid"):
        return None
    reservation = _latest_reservation(record)
    # The pointer's pid names the supervisor for a supervised launch, and an
    # idle supervisor is exactly what a parked run has beside it. The worker is
    # the process the declaration speaks for, so its liveness is read from the
    # run's own worker record instead.
    worker = dict(record)
    worker.pop("pid", None)
    worker.pop("pid_start_time", None)
    if live_worker_reading(worker).alive is True:
        return None
    if reservation is not None and _reservation_outruns_worker(record, reservation):
        return None
    return wait


def _latest_reservation(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The highest-numbered launch reservation in the run's own directory.

    The file family, its name pattern and its payload reader all belong to
    ``reckon.crew.dispatch_launch``, which writes them. This module asks that
    owner rather than parsing the names again, so a reservation is one thing
    to both the launch that takes it and the parked reading that weighs it.
    """
    from reckon.crew.dispatch_launch import latest_reservation

    try:
        directory = _run_directory(record)
    except (OSError, ValueError):
        return None
    found = latest_reservation(directory)
    return None if found is None else found[2]


def _reservation_outruns_worker(
    record: Mapping[str, Any], reservation: Mapping[str, Any]
) -> bool:
    """Whether a reservation was taken after the run's worker record landed.

    The attempt number is the primary key: a resume reserves the attempt after
    the one whose worker record stands, so a reservation naming a later attempt
    is a launch whose worker has not written itself down yet. Where either side
    names no attempt, the reservation's own stamp is compared with the worker
    record's write time, which answers the same question one layer lower.
    """
    worker = _worker_record(record)
    if worker is None:
        return True
    reserved_attempt = _int_or_none(reservation.get("attempt"))
    worker_attempt = _int_or_none(worker.get("attempt"))
    if reserved_attempt is not None and worker_attempt is not None:
        return reserved_attempt > worker_attempt
    reserved_stamp = parse_utc(reservation.get("at"))
    reserved_at = reserved_stamp.timestamp() if reserved_stamp is not None else None
    written_at = _worker_record_mtime(record)
    if reserved_at is None or written_at is None:
        return False
    return reserved_at > written_at


def _worker_record_mtime(record: Mapping[str, Any]) -> float | None:
    """When the run's worker record was last written, or None when it is absent."""
    try:
        return (_run_directory(record) / WORKER_RECORD_NAME).stat().st_mtime
    except (OSError, ValueError):
        return None


def _reading_host() -> str:
    """The host this reader runs on, for gating process-table lookups."""
    return socket.gethostname()


def _launched_on_this_host(record: Mapping[str, Any]) -> bool:
    """Whether this host is the one that issued the record's pid.

    A pointer written before the launching host was recorded names none, and an
    unnamed host cannot be shown to be this one.
    """
    return (
        record.get("launcher_host") is not None
        and str(record.get("launcher_host")) == _reading_host()
    )


def _record_is_known_foreign(record: Mapping[str, Any]) -> bool:
    """Whether the record names a launching host that is a different machine.

    Distinct from :func:`_launched_on_this_host`, which also answers false for
    an unnamed host. A pointer with no launching host cannot be *shown* to be
    this host, but neither can it be shown to be another one, so a pid read that
    is safe to refuse on proof of a foreign machine is left to run on the mere
    absence of a name: an unnamed pointer predates the field, and its records
    are read as they always were rather than being refused for a host that was
    never written down.
    """
    host = record.get("launcher_host")
    return host is not None and str(host) != _reading_host()


def _node_job_rows(output: str) -> list[tuple[str, str, str]] | None:
    """The node's job answer as ``(job id, state, start)`` rows, or None.

    One line that does not carry exactly the three selected fields makes the
    whole answer unusable: reading the rest as if the unreadable line were
    absent would report a foreign worker gone on an answer this reader never
    understood.
    """
    rows: list[tuple[str, str, str]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        fields = [field.strip() for field in line.split("|", 2)]
        if len(fields) != 3 or not fields[0]:
            return None
        rows.append((fields[0], fields[1], fields[2]))
    return rows


def _nothing_working_the_run(
    record: Mapping[str, Any], jobs_output: str | None
) -> tuple[bool, dict[str, Any]]:
    """Whether the node's job answer shows no job that can be this run's.

    Answers ``(gone, relied_on)``. A job is live only while its state is one
    ``process_liveness`` owns as in flight, so a terminal job of any name has
    left the queue and cannot hold a worker. Where the record names the launcher
    job, that job's own answer decides, and any other job on the node is beside
    the point — a peer's debug job landing on the same node says nothing about
    this run. Where it names none, every job on the node has to be dismissed,
    and a live one is dismissed only by a start time that is after the launch:
    a job that began after the worker was launched cannot be the allocation the
    worker runs inside.

    ``relied_on`` names the facts the answer was read against, so the reading can be
    checked afterwards with nothing but what the record and the answer hold.

    Where the record names the launcher job, an answer that does not list it is
    read as the job having left the queue: the scheduler lists a finished job
    only for its retention window, so the state a purged job would report is not
    in the answer at all. That verdict rests on the answer having been taken,
    which is the distinction between this shape and a query that failed.
    """
    from reckon.crew.process_liveness import _JOB_LIVE_STATES

    if jobs_output is None:
        return False, {"basis": None, "reason": "the job query could not be read"}
    rows = _node_job_rows(jobs_output)
    if rows is None:
        return False, {"basis": None, "reason": "a job line did not parse"}
    launcher_job = str(record.get("launcher_job_id") or "").strip()
    if launcher_job:
        named = [row for row in rows if row[0] == launcher_job]
        if not named:
            # ``squeue --states all`` lists a finished job only for the
            # scheduler's own retention window, so a run read minutes after its
            # allocation ended finds the job gone from the answer rather than
            # reporting a terminal state. An answer that was taken and does not
            # name the job is the queue saying the job is no longer in it, and
            # that is the run's allocation having left the queue — the case
            # this reading exists for. An answer that could not be taken is the
            # case above and keeps the run unknown.
            return True, {
                "basis": "launcher-job",
                "launcher_job_id": launcher_job,
                "launcher_job_state": None,
                "reason": "the node's answer does not name the launcher job, so it has left the queue",
            }
        state = named[0][1]
        gone = state.casefold() not in _JOB_LIVE_STATES
        return gone, {
            "basis": "launcher-job",
            "launcher_job_id": launcher_job,
            "launcher_job_state": state,
        }
    live = [
        (job_id, state, started)
        for job_id, state, started in rows
        if state.casefold() in _JOB_LIVE_STATES
    ]
    if not live:
        # Nothing on the node is in flight, so no job there can hold the
        # worker and the launch instant is not needed to dismiss any of them.
        return True, {"basis": "node-jobs", "live_jobs": []}
    launched = parse_utc(record.get("launched_at"))
    if launched is None:
        return False, {
            "basis": "node-jobs",
            "reason": "the record names no readable launch instant",
        }
    live_after_launch: list[dict[str, Any]] = []
    for job_id, state, started in live:
        moment = parse_utc(started)
        if moment is None:
            return False, {
                "basis": "node-jobs",
                "reason": f"job {job_id} is live and its start time does not parse",
            }
        if moment <= launched:
            return False, {
                "basis": "node-jobs",
                "reason": f"job {job_id} is live and started at or before the launch",
                "job_id": job_id,
                "started_at": started,
            }
        live_after_launch.append(
            {"job_id": job_id, "state": state, "started_at": started}
        )
    return True, {
        "basis": "node-jobs",
        "launched_at": record.get("launched_at"),
        "live_jobs_started_after_launch": live_after_launch,
    }


def _run_home_holds_records(directory: Path) -> bool:
    """Whether a run's directory already exists and holds something in it.

    A run's directory is its durable home, made when the run is dispatched and
    removed when the run is discarded. A classification of a pointer is a read,
    and the two things it may write there — its memo and the launcher-host
    observation — may not be what brings the home into being. An absent
    directory and an empty one are both outside a home: filling either would
    make a discard find a directory to leave its marker in, so a pointer that
    merely vanished would read as a discard and a run whose home was removed
    would be resurrected on the next sweep.
    """
    try:
        return any(directory.iterdir())
    except OSError:
        return False


def launcher_host_is_gone(record: Mapping[str, Any]) -> bool:
    """Prove a foreign compute launcher holds no job working this run.

    Slurm's node inventory excludes login hosts, whose processes outlive jobs,
    so the node's own job answer is what is read. A worker dies with the
    allocation it ran inside, and the node's answer is read for that
    allocation: the launcher job the record names, or, for a record written
    before the field existed, every job on the node dismissed as terminal or as
    having started after the launch. Any job that could still be the run's, an
    unrecognised node, an unreadable answer or a failed query keeps liveness
    unknown. The observation is written before it licenses recovery, so a
    launch cannot rely on an answer that nobody can later read.
    """
    from reckon.crew.process_liveness import _run_scheduler_query

    if not _record_is_known_foreign(record):
        return False
    host = str(record.get("launcher_host") or "")
    node = host.split(".", 1)[0]
    if not node or not all(char.isalnum() or char in "-_" for char in node):
        return False
    node_query = ["scontrol", "show", "node", node, "--oneliner"]
    # The start time rides the same query because a record naming no launcher
    # job can only dismiss a live job by when that job began.
    jobs_query = [
        "squeue",
        "--noheader",
        "--user",
        str(os.getuid()),
        "--nodelist",
        node,
        "--states",
        "all",
        "--format",
        "%i|%T|%S",
    ]
    node_output = None
    jobs_output = None
    try:
        node_output = _run_scheduler_query(node_query)
        if node_output is not None and f"NodeName={node}" in node_output.split():
            jobs_output = _run_scheduler_query(jobs_query)
    except (OSError, subprocess.SubprocessError):
        pass
    gone, relied_on = _nothing_working_the_run(record, jobs_output)
    observation = {
        "run_id": record.get("run_id"),
        "attempt": record.get("attempt"),
        "host": host,
        "user_id": os.getuid(),
        "observed_at": datetime.now(UTC).isoformat(),
        "node_query": node_query,
        "node_output": node_output,
        "jobs_query": jobs_query,
        "jobs_output": jobs_output,
        "relied_on": relied_on,
        "process_gone": gone,
    }
    directory = _run_directory(record)
    if not _run_home_holds_records(directory):
        # The observation is written before it licenses recovery, but it is
        # evidence a run keeps in its own home. A pointer whose directory is
        # gone or empty is not that run any more, and writing here would make
        # the directory its home — leaving, behind a read, a run that never had
        # a home for a discard to find.
        return False
    try:
        runs._write_json(
            directory / "launcher-host-observation.json",
            observation,
            create_parents=False,
        )
    except OSError:
        return False
    # The record is the caller's own copy of a listing's record, or the mutable
    # pointer a writing reader read, so the observation lands where that caller
    # can read it. A record that refuses the write is a shared view reaching a
    # writer, which is the defect this line exists to surface rather than hide.
    record["launcher_host_observation"] = observation  # type: ignore[index]
    return observation["process_gone"]


def _recorded_end_of_the_current_attempt(record: Mapping[str, Any]) -> bool:
    """Whether the run's exit record ends the attempt whose worker it names.

    The exit record is written by the run's supervisor when the worker it held
    exits, so it is the account of the work's end rather than a missing pid. It
    answers for the attempt it names, and it ends the run only where the worker
    the record itself names is one the process table no longer holds. A record
    naming no attempt is not this attempt's end, and a record whose worker is
    still held describes a process that has not left. A resumed run's
    predecessor record names the attempt before this one and is not this
    attempt's end either — the live reading outranks all three shapes.
    """
    attempt = _current_attempt_number(record)
    if attempt is None:
        return False
    exit_record = _run_exit_record(record)
    if exit_record is None:
        return False
    if _int_or_none(exit_record.get("attempt")) != attempt:
        return False
    worker_pid = _int_or_none(exit_record.get("worker_pid"))
    if worker_pid is None:
        return False
    return not runs.process_alive(worker_pid)


def local_liveness(record: Mapping[str, Any]) -> tuple[bool | None, bool]:
    """The liveness this host can stand behind for one live pointer.

    Returns ``(alive, proven)``. A foreign compute launcher is proven gone
    when the scheduler reports no job holding its node for this user; the
    recorded scheduler answer is independent of this host's process table.
    Otherwise the process table answers only when the
    record's launching host is this host: a pid is meaningful only on the
    machine that issued it, and the crew home is shared across login nodes, so
    asking a foreign process table — or carrying an answer taken there —
    fabricates a verdict in both directions. Where the launching host cannot be
    shown to be this host the stored answer is kept and ``proven`` is false,
    which is no evidence either way rather than proof of death, and every
    consumer that reads liveness from a pointer reads it here so one run cannot
    read two ways across the views that render it.

    A pointer pid that is gone does not yet end the work. The pointer names the
    supervisor for a supervised launch while the worker pid lives on the run
    directory's own worker record, and a supervisor that exits before its
    worker takes the pointer pid with it — the recorded pid then answers for a
    process that is gone while the work continues. The worker record is asked
    next, on the same terms: it carries no host of its own and numbers are
    reused across machines, so only a run launched here is read alive from it.

    An answer of "alive" is narrowed once more, and only there. The pid the
    pointer carries is the supervisor's, and the supervisor outlives the worker
    it spawned: it stays alive after the worker exits, so a process table
    answering "alive" for that pid can be answering about the launcher rather
    than about the work. The run's own exit record is the account of the end,
    written by the process that held the worker's wait, and it is read against
    the attempt now running and the worker that attempt stood up. Where the
    record names neither, or names a worker this host still holds, it describes
    an end that is not this attempt's and the live process outranks it, exactly
    as before the record was read at all.
    """
    if launcher_host_is_gone(record):
        return False, True
    launched_here = _launched_on_this_host(record)
    if launched_here and record.get("pid"):
        # The launched pid's kernel state is the authority at this instant, and
        # the recorded start tick rules out a reused pid. A zombie entry answers
        # not alive, composing with the narrowed probe rather than reviving an
        # older answer.
        alive = runs.record_process_alive(record)
        expected_start = record.get("pid_start_time")
        if alive is True and expected_start is not None:
            alive = _process_start_time(record.get("pid")) == expected_start
        proven = True
    else:
        alive = record.get("process_alive")
        proven = False
    if launched_here and alive is not True and _worker_record_liveness(record) is True:
        alive = True
        proven = True
    if (
        launched_here
        and alive is not True
        and _worker_record(record) is not None
        and _env_scan_run_pid(record) is not None
    ):
        # Both recorded pids are gone: the pointer's supervisor and the pid the
        # worker record names. A worker started through an intermediary is
        # reparented away from both, so the environment mark is the last place
        # the run's own process can be found — without which a live run reads
        # as ended and is classified from its manifest as complete or scoring.
        alive = True
        proven = True
    if (
        launched_here
        and alive is None
        and record.get("phase") == "stopped"
        and record.get("stopped_at")
        and "stop_exit_recorded" not in record
        and record.get("alive_after") == []
        and record.get("pid")
        and not record.get("job_id")
        and runs.record_process_alive(record, process_alive) is False
    ):
        # A stop predating exit receipts can carry a scheduler placement with
        # no job identifier. On its launch host the stopped tree and dead pid
        # settle that end; a real scheduler job or a living worker outranks it.
        # A stop that attempted to file a receipt must supply that receipt,
        # rather than letting a failed write masquerade as a legacy stop.
        alive = False
    if alive is True and proven and _recorded_end_of_the_current_attempt(record):
        # The pid this host answered alive for is the supervisor's, and the
        # record says the worker it held has left. Both halves are observed
        # here — the worker the record names was asked of this host's process
        # table and nothing holds it — so the run reads as a proven death.
        return False, True
    return alive, proven


def live_worker_reading(record: Mapping[str, Any]) -> LivenessReading:
    """The run's live worker together with the arm that found it.

    :func:`live_worker_pid` answers only a pid, which is all a caller that
    refuses *because* something holds the run needs. A refusal that names the
    holder needs more than a number: the recorded pid is the worker's own only
    in the recorded-pid arm. Where the session walk found the worker that pid
    is dead, and where the run was placed it names the scheduler client, so a
    refusal worded from it points a reader at a process that is not working
    the run. This composes the same reads in the same order and keeps the arm
    each answered from.

    A reading that is not alive carries no worker to name: the run is dead,
    unknown, or was launched on a machine that cannot be shown to be this one.
    A placed run is answered by its scheduler job alone. Its recorded pid names
    the scheduler client, so the pid probe is never consulted for it, and a
    scheduler that cannot answer leaves the arm placed with liveness unknown
    rather than letting the client's pid stand in for the worker.
    """
    if not _launched_on_this_host(record):
        gone = launcher_host_is_gone(record)
        return LivenessReading(LIVENESS_UNKNOWN, False if gone else None)
    # The pointer arm is taken only where the record carries a pid, as
    # :func:`live_worker_pid` has always required: the arm it reports says how
    # that pid read, not whether a pid was written at all.
    pointer_pid = _int_or_none(record.get("pid"))
    reading = record_process_liveness(record)
    if pointer_pid is not None and reading.alive is True:
        return reading
    worker_pid = _worker_record_pid(record)
    if worker_pid is not None and _worker_record_liveness(record) is True:
        # The supervisor's worker record names the worker itself, so this arm
        # holds a pid exactly as the recorded-pid arm does.
        return LivenessReading(LIVENESS_RECORDED_PID, True, pid=worker_pid)
    if _worker_record(record) is not None:
        # The same environment reach ``local_liveness`` uses, named here so a
        # refusal that stops a resume over a reparented worker can point at the
        # process it found rather than at a pid the table no longer holds.
        env_pid = _env_scan_run_pid(record)
        if env_pid is not None:
            return LivenessReading(LIVENESS_RECORDED_PID, True, pid=env_pid)
    return reading


def live_worker_pid(record: Mapping[str, Any]) -> int | None:
    """The pid this host observes still holding the run, or None.

    :func:`local_liveness` answers *whether* the run's process lives; a
    refusal that stops a resume over a living worker is checkable only if it
    also says *which* process, because the reader who receives it can then ask
    the process table the same question. This composes the same two reads in
    the same order — the pointer's pid, then the worker record the supervisor
    writes beside the stream, which is where a run whose supervisor exited
    ahead of its worker keeps the process that still runs it — and returns
    which of them answered. A pid is meaningful only on the machine that
    issued it, so a record that cannot be shown to be this host's names
    nothing here. None means no pid answered: either the run is not alive, or
    its liveness came from a stored answer that carries no process to name.

    A caller that must say *how* the worker was found reads
    :func:`live_worker_reading` instead, which keeps the arm. This keeps its
    own answers so every existing caller, such as the lift refusal that names
    a pid, reads exactly what it read before.
    """
    if not _launched_on_this_host(record):
        return None
    pointer_pid = _int_or_none(record.get("pid"))
    if pointer_pid is not None and runs.record_process_alive(record) is True:
        return pointer_pid
    worker_pid = _worker_record_pid(record)
    if worker_pid is not None and _worker_record_liveness(record) is True:
        return worker_pid
    if _worker_record(record) is not None:
        # The same environment reach ``local_liveness`` uses, named here so a
        # refusal that stops a resume over a reparented worker can point at the
        # process it found rather than at a pid the table no longer holds.
        return _env_scan_run_pid(record)
    return None


def _env_scan_run_pid(record: Mapping[str, Any]) -> int | None:
    """A live process whose environment names this run, or None.

    The supervisor's worker record names the process the supervisor spawned,
    and where a lane starts its worker through an intermediary that process is
    the intermediary: it exits while the worker runs on, reparented to init and
    outside any process group a stop can signal. The recorded pid is then gone
    while the run works, and neither the pointer's pid nor the worker record
    can say so. The environment mark a launcher writes into every process it
    starts for the run is the reach for that worker, so a run left with no
    other life is asked whether any process still carries the mark. The reach
    is narrowed to this run's own crew home — this process's, which is the home
    the record was read from — so a process carrying another crew home's run id
    is not named as this run's worker. A scan of
    this user's process table costs a read per process, so it is asked only
    after the cheaper reads have failed, and only for a run whose own record
    shows a worker existed. A foreign run is never read here: a number is
    meaningful only on the machine that issued it. The walk is taken from the
    beat's own reading of the table, so the first run scanned in a beat walks
    it once and every other run scanned in the same beat is answered from that
    map, without a listing of ``/proc`` of its own. Inside a sweep, whose pass
    can outlast many beats, the same answer comes from the region the sweep
    opened: one walk serves every scan it makes, so the cost of a refresh is
    one listing rather than one per run.
    """
    run_id = str(record.get("run_id") or "")
    if not run_id or _record_is_known_foreign(record):
        return None
    from reckon.crew.routing import _processes_owning_run

    own_pid = os.getpid()
    for candidate in _processes_owning_run(
        run_id, runs.crew_home(), from_beat_map=True
    ):
        if candidate == own_pid:
            continue
        if process_alive(candidate) is True:
            return candidate
    return None


def _run_chain_manifest_freshness(record: Mapping[str, Any]) -> tuple[bool, bool]:
    """Judge delivery against the first dispatch across the attempt chain."""
    try:
        attempt = int(record.get("attempt") or 1)
        attempt_baseline = int(record["manifest_baseline_mtime_ns"])
    except (KeyError, TypeError, ValueError):
        return _manifest_freshness(record)
    first_dispatch = parse_utc(str(record.get("created_at") or ""))
    if first_dispatch is None:
        return _manifest_freshness(record)
    if attempt <= 1:
        return _manifest_freshness(record)
    first_dispatch_ns = (
        int(first_dispatch.timestamp()) * 1_000_000_000
        + first_dispatch.microsecond * 1_000
    )
    if attempt_baseline <= first_dispatch_ns:
        return _manifest_freshness(record)

    # Every attempt in one run shares the first dispatch as its time boundary.
    # A manifest written by any attempt is newer than that boundary and remains
    # readable as a handover, whatever status it carries. A manifest predating
    # the run stays older, so the freshness gate still rejects an unrelated
    # artifact instead of crediting it as this run's outcome. The resumed
    # attempt's own start time cannot serve here: the handover necessarily
    # predates the attempt that inherits it.
    chain_record = dict(record)
    chain_record["manifest_baseline_mtime_ns"] = first_dispatch_ns
    return _manifest_freshness(chain_record)


# The run directory's account of how a worker's process ended, written by the
# per-run supervisor in :mod:`reckon.crew.dispatch`. The supervisor is the only
# process holding the worker's parentage, so this file is where an exit is
# recorded even when the pointer is never updated again — and unlike a pid it
# stays meaningful on a machine that never launched the worker.
EXIT_RECORD_NAME = "exit.json"


def _run_exit_record(
    record: Mapping[str, Any],
    name: str = EXIT_RECORD_NAME,
    *,
    require_run_id: bool = False,
) -> dict[str, Any] | None:
    """The supervisor's exit record for a run, or None when there is none.

    Read verbatim and defensively: a file that cannot be read or parsed, or
    that names a different run, is absent rather than an error, so a damaged
    record classifies a run on its other evidence instead of refusing it.

    ``name`` selects which receipt in the run directory is read. The canonical
    ``exit.json`` sits beside the current worker record; a retired attempt
    leaves the same payload under ``attempt-N-exit.json``, and a resume retires
    one into the other. Both are read here so the two shapes cannot answer on
    different terms.

    ``require_run_id`` asks for the stricter reading a launch guard needs: the
    receipt must name this run. The default stays lenient for the callers that
    classify a run on its other evidence, where a receipt that omits a run id
    is still this run's own.
    """
    run_id = str(record.get("run_id") or "")
    try:
        payload = json.loads(
            (_run_directory(record) / name).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(payload, Mapping):
        return None
    recorded = str(payload.get("run_id") or "")
    if require_run_id:
        if not run_id or recorded != run_id:
            return None
        return dict(payload)
    if run_id and recorded and recorded != run_id:
        return None
    return dict(payload)


def _exit_record_end_phrase(exit_record: Mapping[str, Any]) -> str:
    """How the recorded process ended, in the record's own terms."""
    if exit_record.get("signal") is not None:
        name = exit_record.get("signal_name") or f"signal {exit_record['signal']}"
        return f"ended by {name}"
    exit_code = exit_record.get("exit_code")
    if exit_code is None:
        return "ended with no wait status recorded"
    return f"exited with code {exit_code}"


def _exit_record_is_launch_failure(exit_record: Mapping[str, Any]) -> bool:
    """Whether the record itself says the launch never reached a model."""
    if str(exit_record.get("ended_during") or "") == "launch":
        return True
    try:
        return int(exit_record.get("stream_records_seen")) == 0
    except (TypeError, ValueError):
        return False


def _interruption_evidence(
    record: Mapping[str, Any],
    *,
    phase: str,
    process_alive: bool | None,
    liveness_proven: bool,
    exit_record: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Return why unfinished work stopped involuntarily, plus retained commits.

    A recorded wait status or exit record is direct evidence that a signal
    ended the worker. Where no exit was recorded, death alone is ambiguous: an
    orphaned pointer already records that no terminal event arrived, while
    commits beyond the dispatch base prove an apparently working run left
    recoverable work behind. A deliberate stop or a recorded
    completion/promotion always outranks either inference, and a recorded exit
    outranks the death inferences: it is the end itself rather than a reading
    of a vanished pid, so a run that chose its exit is not an interruption.

    Retained work is inferred from the liveness reading alone, so the reading
    has to be one this host can stand behind: the crew home is shared across
    login nodes and a pid answers only on the host that issued it, so a stored
    answer from another observer is no reading here. Consumed without that
    qualification it lets a worker still running on its own machine read as an
    interruption of the work it is holding. An ending the run itself recorded is
    unaffected: it is read through the exit record, or through the phase an
    observer wrote beside the reading, and neither rests on the reading alone.
    """
    if phase in {"complete", "promoted", "stopped"} or record.get("promoted_at"):
        return None, 0

    signal_number = None
    signal_name = None
    signal_exit_code = None
    wait_status = record.get("wait_status")
    if isinstance(wait_status, Mapping) and wait_status.get("signal") is not None:
        signal_number = wait_status.get("signal")
        signal_name = str(wait_status.get("signal_name") or f"signal {signal_number}")
        signal_exit_code = wait_status.get("exit_code")
    elif exit_record is not None and exit_record.get("signal") is not None:
        # The pointer carries no wait status: that field is written by the
        # launcher holding the wait, and a supervisor-launched worker's exit
        # lands in the run directory instead. Same fact, recorded by the
        # process that collected it.
        signal_number = exit_record.get("signal")
        signal_name = str(exit_record.get("signal_name") or f"signal {signal_number}")
        signal_exit_code = exit_record.get("exit_code")
    if signal_number is not None:
        return (
            {
                "reason": "signal",
                "signal": signal_number,
                "signal_name": signal_name,
                "exit_code": signal_exit_code,
            },
            0,
        )

    if process_alive is not False:
        return None, 0
    if exit_record is not None:
        return None, 0
    if phase == "orphaned":
        return (
            {
                "reason": "dead-pid-no-exit",
                "signal": None,
                "signal_name": None,
                "exit_code": None,
            },
            0,
        )

    if not liveness_proven:
        return None, 0

    commits = _commits_beyond_base(record)
    if commits:
        return (
            {
                "reason": "dead-pid-with-retained-work",
                "signal": None,
                "signal_name": None,
                "exit_code": None,
            },
            commits,
        )
    return None, 0


def _seconds_since_dispatch(record: Mapping[str, Any], moment: float) -> float | None:
    """Seconds between the run's dispatch and ``moment``, or None when unknown.

    The dispatch is the pointer's ``created_at``, recorded by the launcher. A
    missing or unparseable stamp is None rather than zero: a run whose launch
    time cannot be read has taken no measurement, and a zero would place every
    such run outside the launch window on no evidence.
    """
    dispatched = parse_utc(str(record.get("created_at") or ""))
    if dispatched is None:
        return None
    return moment - dispatched.timestamp()


def _within_launch_window(record: Mapping[str, Any], moment: float) -> bool:
    """Whether the run is still inside the window after its own dispatch.

    A negative elapsed time — a clock that moved backwards, or a caller passing
    a moment before the launch — is not inside the window: the guard covers the
    run's own first minutes and nothing a future time is asked to invent.
    """
    elapsed = _seconds_since_dispatch(record, moment)
    return elapsed is not None and 0 <= elapsed < LAUNCH_WINDOW_SECONDS


def _manifest_may_be_mid_rewrite(
    record: Mapping[str, Any], manifest: Path, manifest_error: str, moment: float
) -> bool:
    """Whether a manifest that cannot be parsed is plausibly being rewritten.

    Workers write manifests in place rather than atomically, so a reader can
    catch a file between the truncate and the write: it is unparseable, and it
    either moved seconds ago or is smaller than the size the last readable read
    saw. Both are the absence of a verdict in transit, not an absence of
    delivery, so the reader treats the file as unchanged rather than reading its
    contents as a refusal. Only a parse failure qualifies — a readable manifest
    is a verdict whatever the writer would do next.

    Both signatures are bounded by the same short window, and neither can hold a
    reading back past it. The mtime signature is measured from the file's own
    modification; the size signature is measured from the read that recorded the
    larger size. Without that second bound a path that once held a bigger
    readable manifest would suppress the unwritten reading for as long as it
    stayed unreadable and smaller, which is exactly the shape of a retry reusing
    its run directory's manifest, and the run would never be reported at all.
    """
    if not manifest_error:
        return False
    try:
        stat = manifest.stat()
    except OSError:
        return False
    if moment - stat.st_mtime < MANIFEST_REWRITE_WINDOW_SECONDS:
        return True
    remembered = _MANIFEST_SIZES_READ.get(_manifest_size_key(record, manifest))
    if remembered is None:
        return False
    size, recorded_at = remembered
    return (
        moment - recorded_at < MANIFEST_REWRITE_WINDOW_SECONDS and stat.st_size < size
    )


def _manifest_size_key(record: Mapping[str, Any], manifest: Path) -> str:
    """The identity of one run's view of one manifest path.

    A retry writes the same path, so the path alone would let it inherit the
    size a predecessor left behind and suppress its own reading. The key carries
    the run and the attempt, and falls back to the dispatch stamp for a pointer
    that records no attempt, so a redispatch starts with nothing remembered.
    """
    run_id = str(record.get("run_id") or "")
    attempt = record.get("attempt")
    if attempt is None:
        attempt = str(record.get("created_at") or "")
    return f"{run_id}::{attempt}::{manifest}"


def _remember_manifest_size(key: str, size: int, moment: float) -> None:
    """Record the last readable size of a manifest under its run's identity.

    A long-lived reader classifies every run it sees, so the memory is capped
    and evicts the least recently touched entry. The map's own bound is the
    policy: holding entries only for runs that currently hold a live pointer
    would tie this cache to a fleet read it does not otherwise need, and would
    drop the entry for a run whose pointer is briefly unreadable.
    """
    _MANIFEST_SIZES_READ.pop(key, None)
    _MANIFEST_SIZES_READ[key] = (size, moment)
    while len(_MANIFEST_SIZES_READ) > MANIFEST_SIZE_MEMORY_MAX:
        oldest = next(iter(_MANIFEST_SIZES_READ))
        del _MANIFEST_SIZES_READ[oldest]


def _absence_of_a_verdict_is_transient(
    record: Mapping[str, Any],
    manifest: Path,
    manifest_error: str,
    moment: float,
) -> bool:
    """Whether a live run's missing written verdict is too early to report.

    Two windows cover it: the launch window after dispatch, before the worker
    has had time to write anything, and a manifest caught mid-rewrite. In both
    the run has not failed to deliver — it has not finished writing — so the
    caller keeps its liveness reading instead of naming it unwritten.
    """
    return _within_launch_window(record, moment) or _manifest_may_be_mid_rewrite(
        record, manifest, manifest_error, moment
    )


from .recovery_vocabulary import (  # noqa: E402
    LAUNCH_WINDOW_SECONDS,
    MANIFEST_REWRITE_WINDOW_SECONDS,
    WAITING_STATUS,
)
from .recovery_wait import (  # noqa: E402
    _WAIT_ACCEPTED_SHAPES,
    _newest_stream_shows_work,
    _run_directory,
    _unquote_wait_declaration_scalar,
    _wait_answer_names_terminal,
    _wait_condition_declares_no_wait,
    _wait_declaration_signature,
    _wait_expected_seconds,
    _wait_file_paths,
    _wait_file_probe,
    _wait_file_shape_refusal,
    _wait_probe,
    _wait_probe_answered,
    _wait_probe_cannot_fail,
    _wait_probe_interpreter_code,
    _wait_probe_is_a_no_op,
    _wait_probe_job_ids,
    _wait_probe_program_words,
    _wait_probe_shape_refusal,
    _wait_terminal_names_a_live_state,
    _wait_terminal_names_no_probe_state,
    _wait_terminal_values,
    newest_stream,
)
from .recovery_watch import (  # noqa: E402
    _commits_beyond_base,
    _utc_seconds,
)
