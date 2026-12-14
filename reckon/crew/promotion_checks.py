from __future__ import annotations

# Imports below the definitions resolve sibling cycles after names are bound.
# ruff: noqa: E402
import json
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any

from reckon import (
    _backends,
    _store,
    flight,
    ledger,
    review_tiers,
)
from reckon._plan_html import section_record_id
from reckon._schema import is_implementable_section
from reckon._timestamps import parse_iso
from reckon.crew import manifest_faults, plan_review, rollout
from reckon.crew import review as review_module
from reckon.crew.dispatch import (
    _backend_settings,
)
from reckon.crew.node import (
    _TERMINAL_RUN_PHASES,
    NEGATIVE_CONTROL_FIELD,
    NEGATIVE_CONTROL_NONE,
    CrewError,
    brief_owner_state,
    is_test_path,
    negative_control_is_none,
    negative_control_reason,
    role_may_write_repository_paths,
)
from reckon.crew.plan_review import _is_run_comment
from reckon.crew.repair import round_node_source
from reckon.crew.reports import (
    TERMINAL_MANIFEST_STATUSES,
    ManifestParseError,
    parse_manifest,
)
from reckon.crew.routing import (
    _git,
    _signal_process_group,
    run_directory_of,
)
from reckon.crew.runs import (
    _manifest_freshness,
    drain,  # noqa: F401 - importable so a caller can substitute the fleet reading's drain
    pointer_path,
    process_alive,
    read_pointer,
    record_process_alive,
)
from reckon.evidence import EXECUTABLE_SECTION_ROLES


def _plan_review_plan_slug(node_id: str, prefix: str) -> str:
    """The plan a plan-review node id names, or ``""`` when it names none.

    Read through the function that owns the node-id grammar rather than by
    slicing the prefix off here, because a design review writes its rubric after
    the slug. A slice would read the rubric as part of the plan and promote the
    review against a plan that does not exist.
    """
    return round_node_source(str(node_id or ""), prefix)


@dataclass(frozen=True)
class StreamMeasures:
    """Measurements recoverable from a run's ordered event streams."""

    completed_at: str | None
    completion_source: str | None
    worker_seconds: int | None
    budget: dict[str, Any]
    session_id: str | None
    # The rate the run generated at, read from the same terminal observation the
    # budget comes from. It has to be carried out of here because the streams it
    # is derived from are the run's, and nothing downstream re-parses them.
    throughput: dict[str, Any] = field(default_factory=dict)
    # The client rollout receipt's own wall span, in seconds: the same quantity
    # clive's event span measures, read from the client's per-request record
    # where an exec stream carries no timestamps to bound it from. None when no
    # receipt measured the span, so an unmeasured run is never read as a zero.
    rollout_seconds: int | None = None
    # The composition ``worker_seconds`` was summed from when a run spans more
    # than one attempt — ``stream_events+rollout_receipts`` and its single-part
    # forms. None for a single-attempt run, whose row keeps the source name
    # every reader already keys on; the promotion derives that name as before.
    worker_seconds_source: str | None = None


def _zone_aware_stream_timestamp(timestamp: object) -> datetime | None:
    """The moment a stream event states, kept only when it names its zone.

    A stamp that carries a ``Z`` suffix or a numeric offset is a moment the
    event placed; one that names no zone is dropped, so the span this feeds is
    measured only from moments that stated where they were rather than from an
    assumption of UTC.
    """
    parsed = parse_iso(timestamp)
    if parsed is None or parsed.tzinfo is None:
        return None
    return parsed


def _measured_rollout_receipt(session_id: str, run_id: str | None) -> Any | None:
    """The receipt for one codex session, kept only when it measured the span.

    The lookup is confined to the run's own harness home, so a run that resumed
    on codex many times measures its own clients rather than whichever home
    sorts last. A receipt that measured no span is dropped rather than folded
    in as a zero: an unmeasured client must not relabel a stream's own report,
    so its absence stays the explicit unmeasured state the caller falls back
    from.
    """
    if not session_id:
        return None
    try:
        candidate = rollout.read_rollout_receipt(session_id, run_id=run_id or None)
    except (OSError, ValueError):
        return None
    if isinstance(getattr(candidate, "generation_seconds", None), float) and isinstance(
        getattr(candidate, "machine_seconds", None), float
    ):
        return candidate
    return None


def _terminal_stream_data(
    record: Mapping[str, Any],
) -> StreamMeasures:
    """Resolve completion from events, then stream mtimes, across all turns."""
    budget = dict(record.get("budget") or {})
    if record.get("launch") != "cli":
        return StreamMeasures(None, None, None, budget, None)

    run_id = str(record.get("run_id") or "").strip() or None
    backend_name = str(record.get("backend") or "")
    backend = _backend_settings(record, None)
    path = Path(str(record.get("log_path") or ""))
    paths = _run_streams(path)
    if not paths:
        return StreamMeasures(None, None, None, budget, None)

    timestamps: list[tuple[datetime, str]] = []
    session_id = None
    throughput: dict[str, Any] = {}
    # The client-owned rollout receipt, read by the same authority
    # _harvest_lane_receipt uses, joins this observe_log call to the model span
    # it already measures. The exec stream cannot separate inference from tool
    # wait, so without the join the stored throughput block carries no span for
    # a codex run whose rollout does. Only a receipt that actually measured the
    # span is folded in: one that measured nothing must not relabel the stream's
    # own report, so an absent rollout leaves the span explicitly unmeasured
    # rather than claimed.
    record_session = str(record.get("session_id") or "").strip()
    receipt = _measured_rollout_receipt(record_session, run_id)
    rollout_seconds = (
        None
        if receipt is None
        else int(receipt.generation_seconds + receipt.machine_seconds)
    )
    # Each attempt the run made, measured on its own. A stream that carries
    # event timestamps is dated by its last one and spans first-to-last; a
    # stream that carries none — a codex client stream — is dated by its file
    # modification time and its worker time read from its own rollout receipt.
    # The run's end is the latest attempt's end, never an earlier one's, and
    # its worker time is the sum of every attempt's own span.
    attempt_ends: list[tuple[datetime, str]] = []
    event_spans: list[int] = []
    session_spans: dict[str, int] = {}
    for candidate in paths:
        observation = _backends.observe_log(
            backend_name=backend_name,
            backend=backend,
            log_path=candidate,
            receipt=receipt,
        )
        if observation.terminal:
            budget = dict(observation.budget)
            # The last turn that finished, not a fold across turns: the spans a
            # resume reports are its own, and adding them to an earlier turn's
            # would rate tokens against a clock that never ran for them.
            throughput = dict(observation.throughput)
        session_id = observation.session_id or session_id
        first, last = _backends.cached_stream_timestamp_bounds(
            candidate, _zone_aware_stream_timestamp
        )
        if first is not None:
            timestamps.append(first)
        if last is not None:
            timestamps.append(last)
        if first is not None and last is not None:
            event_spans.append(max(0, int((last[0] - first[0]).total_seconds())))
            attempt_ends.append((last[0], "terminal_event"))
            continue
        # No event timestamps bound this attempt. Its file's own modification
        # time is the end its writer left, and its session's receipt carries the
        # worker span the stream cannot. The session is the one observe_log just
        # read from this same stream — a codex client's thread_id, which the
        # observation carries as its session_id — rather than a second reading
        # of the stream's records.
        stream_session = observation.session_id
        if stream_session:
            span_receipt = _measured_rollout_receipt(stream_session, run_id)
            if span_receipt is not None:
                session_spans.setdefault(
                    stream_session,
                    int(span_receipt.generation_seconds + span_receipt.machine_seconds),
                )
        try:
            written = candidate.stat().st_mtime
        except OSError:
            written = None
        if written is not None:
            attempt_ends.append(
                (datetime.fromtimestamp(written, tz=timezone.utc), "stream_mtime")
            )
    if receipt is not None:
        # A span the receipt measured belongs on the row even where the stream
        # reached no terminal record of its own: a killed codex run still has a
        # measured model span, and the throughput block is where the span is
        # read. A terminal observation's figures are already the receipt's, so
        # this only fills the gap rather than overwriting one reading with another.
        throughput.setdefault("generation_seconds", float(receipt.generation_seconds))
        throughput.setdefault("machine_seconds", float(receipt.machine_seconds))
    if len(paths) > 1 and attempt_ends and (event_spans or session_spans):
        # A run that made more than one attempt is measured across all of them:
        # its end is the latest attempt's end rather than an intermediate or
        # first attempt's, and its worker time is the sum of each attempt's own
        # span, so a run that moved lane or resumed many times is not recorded
        # as the length of whichever attempt happened to carry timestamps.
        end, end_source = max(attempt_ends, key=lambda item: item[0])
        parts: list[str] = []
        if event_spans:
            parts.append("stream_events")
        if session_spans:
            parts.append("rollout_receipts")
        return StreamMeasures(
            end.isoformat(timespec="seconds").replace("+00:00", "Z"),
            end_source,
            sum(event_spans) + sum(session_spans.values()),
            budget,
            session_id,
            throughput,
            None,
            worker_seconds_source="+".join(parts),
        )
    if timestamps:
        first = min(timestamps, key=lambda item: item[0])
        last = max(timestamps, key=lambda item: item[0])
        return StreamMeasures(
            last[1],
            "terminal_event",
            max(0, int((last[0] - first[0]).total_seconds())),
            budget,
            session_id,
            throughput,
            rollout_seconds,
        )

    newest = max(candidate.stat().st_mtime for candidate in paths)
    completed = (
        datetime.fromtimestamp(newest, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    return StreamMeasures(
        completed,
        "stream_mtime",
        None,
        budget,
        session_id,
        throughput,
        rollout_seconds,
    )


_STREAM_SETTLE_POLL_SECONDS = 0.05


_STREAM_SETTLE_QUIESCENCE_SECONDS = 0.2


_STREAM_SETTLE_MAX_SECONDS = 2.0


def _newest_stream_mtime(paths: Iterable[Path]) -> float:
    """Return the newest modification time across a run's stream files."""
    mtimes = [candidate.stat().st_mtime for candidate in paths if candidate.is_file()]
    return max(mtimes) if mtimes else 0.0


def _wait_out_stream_tail(paths: Iterable[Path]) -> None:
    """Boundedly wait for a closed writer's stream tail, returning once quiet.

    The stream's newest mtime is polled until it has not advanced for the
    quiescence window, or the hard ceiling elapses, whichever comes first. A
    stream whose newest write already predates the window is already quiet and
    returns without any wait. The ceiling guarantees a truncated stream — a
    writer that died mid-tail, or one whose terminal record never lands —
    cannot hold a promotion past the bound.
    """
    candidates = [path for path in paths if path.is_file()]
    if not candidates:
        return
    newest = _newest_stream_mtime(candidates)
    if time.time() - newest >= _STREAM_SETTLE_QUIESCENCE_SECONDS:
        return
    deadline = time.monotonic() + _STREAM_SETTLE_MAX_SECONDS
    last_mtime = newest
    stable_since: float | None = None
    while True:
        observed = time.monotonic()
        if (
            stable_since is not None
            and observed - stable_since >= _STREAM_SETTLE_QUIESCENCE_SECONDS
        ):
            return
        if observed >= deadline:
            return
        time.sleep(_STREAM_SETTLE_POLL_SECONDS)
        current = _newest_stream_mtime(candidates)
        if current != last_mtime:
            last_mtime = current
            stable_since = None
        elif stable_since is None:
            stable_since = time.monotonic()


def _end_live_writer_for_settle(record: Mapping[str, Any]) -> bool:
    """End a still-writing run before the fold, so its terminal tail is readable.

    A prompt promotion that finds the run's process alive is about to end that
    same process in the release step after the fold; it ends it here instead,
    before the observation, so the bounded settle can fold the terminal record
    the writer flushes on shutdown rather than a file mtime. Gated exactly like
    the release's own signal — a fresh terminal manifest and a live process —
    so a promotion that would not have signalled it (a run with no manifest, or
    a launch this settle never applies to) leaves the writer untouched and the
    observation takes its pre-existing live-process shape. Returns whether the
    writer was ended and the observation should therefore settle regardless.
    """
    if str(record.get("launch") or "") != "cli":
        return False
    if not _release_terminal_manifest(record):
        return False
    pid = record.get("pid")
    if record_process_alive(record, process_alive) is not True:
        return False
    try:
        _signal_process_group(
            int(pid),
            record.get("pid_start_time"),
            run_dir=run_directory_of(record),
            reason="promotion-settle",
        )
    except (ProcessLookupError, PermissionError, OSError, CrewError):
        return False
    return True


def _promotion_terminal_observation(
    record: Mapping[str, Any], *, settle_even_if_alive: bool = False
) -> StreamMeasures:
    """Read a finished run's stream after a bounded settle for its terminal tail.

    A worker writes its manifest before the harness reaches its terminal turn
    record, so a prompt promotion can read the stream in that gap and fold a
    completion taken from a file mtime — losing the run's own timing and token
    figures from the ledger. Once the run's process has exited the writer can
    only be flushing, so promotion waits out a short quiescence of the stream
    and re-reads it. A process still alive is normally never waited on: its
    stream is legitimately mid-write, and its behaviour here is unchanged. The
    exception is a writer this promotion has already ended (settle_even_if_alive)
    — signalling it means its tail is on its way, so waiting is both safe and
    bounded. A stream that never receives a terminal record still folds the
    mtime fallback, and the bounded wait guarantees a truncated stream cannot
    hang a promotion.
    """
    if str(record.get("launch") or "") != "cli":
        return _terminal_stream_data(record)
    if record_process_alive(record, process_alive) is True and not settle_even_if_alive:
        return _terminal_stream_data(record)
    path = Path(str(record.get("log_path") or ""))
    _wait_out_stream_tail(_run_streams(path))
    return _terminal_stream_data(record)


def _recoverable_session(record: Mapping[str, Any]) -> dict[str, str] | None:
    """The session a resume could still continue, and where it was found.

    The shared resolution consults the pointer, stream and promoted ledger.
    A pointer carrying no id cannot establish that the run is unresumable.
    """
    from reckon.crew.resumption import resolve_session

    resolution = resolve_session(
        str(record.get("run_id") or ""),
        record=record,
        project=str(record.get("project") or ""),
        root=record.get("repo"),
    )
    if not resolution["resolved"]:
        return None
    return {
        "session_id": str(resolution["session_id"]),
        "source": str(resolution["source"]),
    }


def _require_resume_waiver(
    run_id: str,
    *,
    verdict: str,
    waiver_reason: str,
    classification: str,
    recoverable_session: Mapping[str, str] | None,
) -> dict[str, str] | None:
    """Refuse a promotion that would delete a resume path, unless it is stated.

    Promotion removes the pointer, and the pointer is where a resume finds the
    session it continues. A run that stopped without finishing is exactly the
    one whose session is worth keeping — a provider refusal classifies as
    blocked and leaves a session holding every turn of the worker's
    orientation, which promotion then discards while reporting success.

    So the two facts are checked together, before anything irreversible runs: a
    blocked classification and a session either source can still reach. A
    passing gate is never touched, and neither is any other terminal state. A
    caller who genuinely wants the discard states why, and the reason lands on
    the ledger row so a deliberate one is afterwards distinguishable from an
    accident.
    """
    if verdict == "passed":
        return None
    if classification != "blocked":
        return None
    found = recoverable_session
    if found is None:
        return None
    reason = str(waiver_reason).strip()
    if reason:
        return {**found, "reason": reason}
    raise CrewError(
        f"run {run_id!r} is classified blocked and its session "
        f"{found['session_id']} is still recoverable from the {found['source']}, "
        "so promoting it would delete the only record a resume needs. Continue "
        f"it with `reckon crew resume --run {run_id} --advice <answer>`, or "
        "promote anyway with --waive-resume-path REASON stating why the "
        "session is being discarded"
    )


def _fresh_manifest(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """Parse a run's manifest when it is present and fresh, else None.

    The two guards below key on what the worker wrote, so both must read the
    same file. A run with no manifest, or one whose manifest postdates the
    reason the run is being judged, is left to the arms that read its absence;
    an unparseable file is a delivery defect with its own refusal.
    """
    manifest_present, fresh = _manifest_freshness(record)
    if not manifest_present or not fresh:
        return None
    try:
        parsed = parse_manifest(
            Path(str(record["manifest_path"])).read_text(encoding="utf-8")
        )
    except (OSError, KeyError, ValueError):
        return None
    return dict(parsed)


# How long a promotion waits for a review run's manifest before refusing. A
# review is promoted the moment its record parses, which is a few seconds
# before the worker writes its manifest as it finishes its own turn, so the
# bound has to cover that write without holding a promotion behind a worker
# that never writes one: seconds rather than minutes.
REVIEW_MANIFEST_WAIT_SECONDS = 20.0
_REVIEW_MANIFEST_POLL_SECONDS = 0.25


def _await_review_manifest(
    run_id: str,
    record: Mapping[str, Any],
    *,
    seconds: float = REVIEW_MANIFEST_WAIT_SECONDS,
) -> None:
    """Wait a bound for a review run's manifest, then refuse naming the file.

    A review run's manifest states the node, the status and the commits a
    promotion reads, so a promotion that starts before the file exists is
    judging a run whose own account of itself has not been written yet. The
    review loop promotes as soon as the record parses, which is a few seconds
    before the worker writes its manifest, so the ordinary case is a manifest
    that appears while the promotion waits — refusing at once would turn a
    timing race into an operator's repair.

    Only the absence is waited on: a manifest that is present but older than
    the attempt is a staleness question the freshness reader already answers,
    and waiting cannot change what is on disk. A run that declares no manifest
    path has nothing to wait for, and a non-review run keeps its present
    behaviour, because this bound exists for the one promotion the fleet starts
    itself.
    """
    from reckon.crew.recovery_review_delivery import _is_review_run

    if not _is_review_run(record):
        return
    declared = str(record.get("manifest_path") or "").strip()
    if not declared:
        return
    manifest = Path(declared).expanduser()
    deadline = time.monotonic() + max(float(seconds), 0.0)
    while True:
        try:
            if manifest.is_file():
                return
        except OSError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_REVIEW_MANIFEST_POLL_SECONDS, remaining))
    raise CrewError(
        f"run {run_id!r} has not written its manifest at {manifest} and did not "
        f"within {seconds:g}s of the promotion being called, so the promotion "
        "has no account of the run to read. Write the manifest there and "
        "promote again"
    )


def _manifest_repository_paths(record: Mapping[str, Any]) -> tuple[str, ...]:
    """The paths a run's manifest declares inside the run's own repository.

    This is the question the review gate asks — did the run change the
    repository a reviewer would have to read? — answered from the same field
    the commit-for-changed-manifest guard reads, and by the same resolution
    rule, so the two refusals cannot disagree about what a run wrote. A
    manifest that names no path, or only paths outside the repository, is a
    run that changed nothing there.
    """
    manifest = _fresh_manifest(record)
    if manifest is None:
        return ()
    if _changed_paths_declare_no_paths(manifest, record, _manifest_text(record)):
        return ()
    return _changed_paths_inside_repository(manifest, record)


def _require_recognised_manifest_status(run_id: str, record: Mapping[str, Any]) -> None:
    """Refuse a promotion whose manifest carries no status the reader accepts.

    The status vocabulary is the reader's, not the worker's, and the review
    gate reaches a completed run only through the exact word ``complete``. So a
    worker that writes a plausible synonym — ``awaiting-orchestrator-review``,
    ``implemented-not-closed``, a bare ``done`` — exempts its own run from that
    review without any signal it has done so: the reader refuses the file, the
    classifier falls through to a reading keyed on a dead process, and the run
    then promotes as though its status had said something the reader accepts.

    The reader's own refusal already names the rejected word and the recognised
    vocabulary, so it is carried forward here rather than re-derived, and the
    run id is put in front of it so the refusal names the run it is about. A
    manifest that is absent or not fresh has no verdict to judge and is left to
    the arms that read its absence.
    """
    manifest_present, fresh = _manifest_freshness(record)
    if not manifest_present or not fresh:
        return
    try:
        text = Path(str(record["manifest_path"])).read_text(encoding="utf-8")
    except (OSError, KeyError):
        return
    try:
        parse_manifest(text)
    except ManifestParseError as refusal:
        raise ManifestParseError(
            f"run {run_id!r} cannot be promoted: {refusal}"
        ) from refusal


def _require_no_manifest_fault(run_id: str, record: Mapping[str, Any]) -> None:
    """Refuse a manifest fault the worker's own check already names.

    A fault that is still in the file at promotion is a fault the worker could
    not repair, so the refusal here repeats the reason the check emits rather
    than describing the same defect a second way: the rule is asked once and its
    own text is carried forward, with the run id in front of it. The faults this
    covers are the ones judged from the manifest alone — an arm revision that is
    prose or the beginning of an object id, and a gate command naming an
    absolute path under the temporary directory or no program a shell can
    start, or a gate line that is a sentence rather than a command.

    The rules are asked through :func:`manifest_faults.judged_faults`, so the
    run's own gate declaration stands in place of the recorded command and a
    review run's line, which describes a stored record rather than a command, is
    left unjudged — the same reading the delivery check takes.

    A manifest that is absent or not fresh has no verdict to judge and is left
    to the arms that read its absence.
    """
    manifest = _fresh_manifest(record)
    if manifest is None:
        return
    from reckon.crew.promotion_records import gate_declaration

    declared = gate_declaration(record).get("command", "")
    reasons = [
        fault.reason
        for fault in manifest_faults.judged_faults(
            manifest,
            role=str(record.get("role") or ""),
            declared_gate_command=declared,
        )
    ]
    if not reasons:
        return
    raise CrewError(f"run {run_id!r} cannot be promoted: " + "; ".join(reasons))


def _commit_added_paths(tree: Path, commit: str) -> tuple[str, ...]:
    """The paths one commit adds, read from that commit's own diff.

    A commit's diff names the paths the commit moved, so the read costs the
    change rather than the tree's whole file list, which is what a base-to-head
    listing costs on a repository carrying thousands of files.
    """
    result = _git(
        tree,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "--diff-filter=A",
        "--name-only",
        "-r",
        commit,
        check=False,
    )
    if result.returncode:
        return ()
    return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())


def _commit_holds_path(tree: Path, commit: str, path: str) -> bool:
    return _git(tree, "cat-file", "-e", f"{commit}:{path}", check=False).returncode == 0


def _revision_is_readable(tree: Path, revision: str) -> bool:
    """Whether ``revision`` resolves to a commit ``tree`` can read."""
    probe = _git(tree, "rev-parse", "--verify", f"{revision}^{{commit}}", check=False)
    return probe.returncode == 0


def _is_ancestor(tree: Path, ancestor: str, descendant: str) -> bool:
    return (
        _git(
            tree, "merge-base", "--is-ancestor", ancestor, descendant, check=False
        ).returncode
        == 0
    )


def _record_worktree_head(record: Mapping[str, Any]) -> str | None:
    """The committed head of the run's own worktree, when the record names one."""
    from reckon.crew.promotion_release import _record_worktree

    worktree = _record_worktree(record)
    if worktree is None:
        return None
    resolved = _git(worktree, "rev-parse", "--verify", "HEAD^{commit}", check=False)
    if resolved.returncode:
        return None
    return resolved.stdout.strip() or None


def _reviewed_head(tree: Path, record: Mapping[str, Any], cited: Sequence[str]) -> str:
    """The commit whose tree is the run's reviewed head.

    The twin is judged on what the run delivers, not each commit it moved
    through: a run that adds a rasterised copy in one commit and removes it in
    a later one delivers a head holding only the SVG, and charging the earlier
    commit would refuse it for work the head no longer carries.

    The run's own worktree is that head whenever the record still names one,
    because it is the tree the run worked in and its committed head is what it
    hands over. A record whose worktree is gone falls back to the cited
    commits, taking one no other cited commit descends from — the tip a linear
    run pushes — so a released worktree still answers about the run's own
    change rather than about the integration branch.
    """
    worktree_head = _record_worktree_head(record)
    if worktree_head is not None:
        return worktree_head
    for commit in cited:
        descends_elsewhere = any(
            other != commit and _is_ancestor(tree, commit, other) for other in cited
        )
        if not descends_elsewhere:
            return commit
    return cited[-1]


def _recorded_base_revision(record: Mapping[str, Any]) -> str:
    """The revision the run started from, as its manifest or record names it.

    The manifest's ``orientation_base_sha`` is the revision the run oriented
    at, so it answers what the run already found in the tree. The live run
    record's ``base_sha`` is the fallback for a run whose manifest is gone.
    """
    manifest_path = str(record.get("manifest_path") or "")
    if manifest_path:
        try:
            declared = parse_manifest(Path(manifest_path).read_text(encoding="utf-8"))
        except (OSError, KeyError, ValueError):
            declared = {}
        base = str(declared.get("orientation_base_sha") or "").strip()
        if base:
            return base
    return str(record.get("base_sha") or "").strip()


def _png_twin_findings_in_run_commits(record: Mapping[str, Any]) -> list[str]:
    """The PNG twins on the run's reviewed head, that the base tree did not hold.

    The twin is read from the tree the run delivers rather than from each
    commit it moved through. A run that adds a rasterised copy in one commit
    and removes it in a later one delivers a head holding only the SVG, and
    judging the additions charged that run for work its head no longer
    carries — a run that could only comply by rewriting its history. The
    figure rule asks about the tree: the page renders the SVG, and a PNG copy
    beside it drifts out of step. A PNG the base tree already held is not this
    run's to answer for.

    A run that cites no commit delivers nothing to a commit and carries no
    finding. A record naming no readable tree measures no tree either: the
    tree belongs to the run, not to the directory the promotion happens to run
    in. An unreadable base leaves the check unarmed rather than charging the
    run for copies it cannot be shown to have added.
    """
    tree = _record_tree(record)
    if tree is None:
        return []
    declared = [str(entry).strip() for entry in _declared_manifest_commits(record)]
    if not declared:
        return []
    resolved = _resolve_commits(
        cwd=tree, revisions=declared, run_id=str(record.get("run_id") or "")
    )
    if not resolved:
        return []
    base = _recorded_base_revision(record)
    if base and not _revision_is_readable(tree, base):
        return []
    head = _reviewed_head(tree, record, resolved)
    candidates = {
        path
        for commit in resolved
        for path in _commit_added_paths(tree, commit)
        if path.endswith(".png")
    }
    findings: list[str] = []
    for png in sorted(candidates):
        if base and _commit_holds_path(tree, base, png):
            continue
        if not _commit_holds_path(tree, head, png):
            continue
        svg = png[:-4] + ".svg"
        if not _commit_holds_path(tree, head, svg):
            continue
        findings.append(
            f"{png} adds a PNG twin of the SVG figure {svg} in the same "
            "directory; the figure rule keeps one SVG per figure and bans a "
            "PNG copy beside it, because the page renders the SVG and the copy "
            f"drifts out of step, so remove {png}"
        )
    return findings


def _require_no_png_twin_of_an_svg(run_id: str, record: Mapping[str, Any]) -> None:
    """Refuse a promotion whose reviewed head carries a PNG twin of an SVG figure.

    The figure rule keeps one SVG per figure and bans a PNG copy beside it,
    because the reckon page renders the SVG and the copy drifts out of step. A
    worker that rasterises its SVG to look at it leaves exactly that copy in the
    tree, and the same finding reaches the worker through ``crew check
    --manifest`` while it can still remove it. The check reads the tree at the
    run's reviewed head rather than each commit's additions, so a copy the run
    added earlier and removed before its head is not charged, and a PNG already
    present at the base is not the run's to answer for.
    """
    findings = _png_twin_findings_in_run_commits(record)
    if findings:
        raise CrewError(f"run {run_id!r} cannot be promoted: " + "; ".join(findings))


def _newest_figure_review(project: str, run_id: str) -> Mapping[str, Any] | None:
    """The run's newest figure review, or ``None`` when it carries none.

    A figure review is a run review filed under the figure rubric, so the
    store's own rubric-keyed read is the one selection that reaches it: the
    text-review readers exclude figure records by design, and reading the text
    selection here would answer with the wrong subject. This returns ``None``
    both for a run carrying no figure review and for one whose figure review
    cannot be parsed, so a caller that acts on the absence must ask
    :func:`_unreadable_figure_review_records` which of the two it holds — the
    reader refuses to raise a hand-written record met mid-write, and silence
    collides with the answer for a run that has no figure review at all.
    """
    try:
        return review_module.read_review(
            project, run_id, rubric=review_module.FIGURE_REVIEW_RUBRIC
        )
    except (OSError, ValueError):
        return None


def _figure_review_files(project: str, run_id: str) -> set[Path]:
    """The files this run's figure review could sit in, named as figure records.

    The two trees the store reads are enumerated by the store's own path rules:
    the staging store files a figure record under the reviewed run with the
    rubric in the name, and this project's committed reviews tree files it under
    the run's own directory. A glob for the run's own name reaches a record
    whether the store's writer wrote it or a reviewer wrote it by hand, which is
    the shape the store's content-keyed read exists to serve. The staging store
    is absent for a project with no store, and the committed tree for a project
    whose docs directory is not mounted, so each is enumerated only where it
    resolves.
    """
    paths: set[Path] = set()
    staging = review_module.review_store_root() / project
    if staging.is_dir():
        paths.update(
            path
            for path in staging.glob(f"{run_id}*.json")
            if _names_a_figure_record(path)
        )
    committed = review_module.committed_review_root(project)
    if committed is not None:
        run_directory = committed / review_module.COMMITTED_RUN_DIRNAME / run_id
        if run_directory.is_dir():
            paths.update(run_directory.glob("figure.*.json"))
    return paths


def _names_a_figure_record(path: Path) -> bool:
    """Whether a record file's name marks it as a figure review.

    The store writes the rubric into the name of every figure record — as
    ``.figure`` before the revision suffix in the staging store and as a
    ``figure.`` prefix in the committed tree — so the name is the one fact about
    an unreadable file: its content cannot be consulted to learn which rubric it
    was filed under.
    """
    return f"{review_module.FIGURE_REVIEW_RUBRIC}." in path.name


def _unreadable_figure_review_records(
    project: str, run_id: str
) -> list[dict[str, str]]:
    """Name every figure-review file for this run that cannot be read.

    A run carrying no figure review and a run whose figure review cannot be
    parsed both make the store's reader answer ``None``, and taking the second
    for the first is a fail-open: the record that could not be read may hold an
    undisposed blocking finding, and the promotion proceeds on a figure review
    nobody read. The two are told apart by whether a figure record exists for
    the run — this enumerates the files that could be one and reports the ones
    that do not parse — never by catching the reader's error, which cannot say
    which absence it met.

    The candidates are the files this run's figure review could sit in, plus
    the files the store met and could not read while reading it: the committed
    tree answers first and a read that names no revision returns on it alone, so
    a committed record that does not parse is reported from the store's own
    account of the read rather than from that could-sit-in enumeration. A file
    counts only when its name marks it as a figure record, so a text review met
    mid-write stays outside this guard.
    """
    skipped: list[dict[str, str]] = []
    review_module.stored_record(
        project, run_id, rubric=review_module.FIGURE_REVIEW_RUBRIC, skipped=skipped
    )
    candidates = {Path(entry["path"]) for entry in skipped}
    candidates.update(_figure_review_files(project, run_id))
    failures: list[dict[str, str]] = []
    for path in sorted(candidates, key=str):
        if not _names_a_figure_record(path):
            continue
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            failures.append(
                {"path": str(path), "error": f"{type(error).__name__}: {error}"}
            )
    return failures


def _describe_read_failures(failures: Sequence[Mapping[str, str]]) -> str:
    """Render each unreadable record as the file it sits in and its error."""
    return "; ".join(f"{entry['path']}: {entry['error']}" for entry in failures)


def _describe_blocking_findings(findings: Sequence[Mapping[str, Any]]) -> str:
    """Render each blocking finding as the figure it concerns and its claim."""
    rendered = []
    for finding in findings:
        path = str(finding.get("file") or "").strip()
        line = str(finding.get("line") or "").strip()
        where = f"{path}:{line}" if path and line else path or "<figure unnamed>"
        rendered.append(f"{where} — {str(finding.get('text') or '').strip()}")
    return "; ".join(rendered)


def _require_no_undisposed_blocking_figure_finding(
    run_id: str, record: Mapping[str, Any]
) -> None:
    """Refuse a promotion whose newest figure review leaves a blocking finding open.

    A figure review protects nothing unless promotion reads it: the other review
    guards key on a stored record's status and reviewed head, so a figure review
    carrying a blocking finding satisfies them and the defect it names lands
    unrepaired. The severity is read through the one owner that decides it
    (:func:`reckon.crew.repair.blocking_findings`), which is also the list that
    honours a disposition, so an answered finding no longer refuses and the two
    readers cannot disagree about which findings became work.

    The refusal names the figure path and the finding's own claim, because a
    figure defect is fixed by opening the figure: an operator told only that a
    blocking finding exists has to search the review record to learn which
    drawing is wrong. A run that carries no figure review is left exactly as it
    is, and text reviews keep their present behaviour — this guard reads the
    figure rubric alone.

    A figure review that cannot be read refuses too, naming the record file and
    the error the store met. The store reports an unreadable record the same way
    it reports no record at all, so acting on that silence would land a run whose
    figure review — the one thing that could hold a blocking finding — was never
    read. The two are told apart by whether a figure record exists for the run,
    not by catching the read failure.
    """
    project = str(record.get("project") or "").strip()
    if not project:
        return
    unreadable = _unreadable_figure_review_records(project, run_id)
    if unreadable:
        raise CrewError(
            f"run {run_id!r} cannot be promoted: it carries a figure review that "
            f"cannot be read — {_describe_read_failures(unreadable)}. An unreadable "
            "figure review may hold a blocking finding with no disposition, so the "
            "run does not land on a reading nobody could complete: repair or remove "
            "the record, or say why the run may land anyway"
        )
    figure = _newest_figure_review(project, run_id)
    if figure is None:
        return
    from reckon.crew import repair as repair_module

    blocking = repair_module.blocking_findings(figure)
    if not blocking:
        return
    raise CrewError(
        f"run {run_id!r} cannot be promoted: its newest figure review carries "
        f"{len(blocking)} blocking finding(s) with no disposition: "
        f"{_describe_blocking_findings(blocking)}. Answer each finding before "
        "the run lands, so the figure it names is repaired or the reason it is "
        "not is recorded"
    )


def _declared_dimension_floors(project: str, root: str | Path | None) -> dict[str, int]:
    """The dimension floors the project's resolved flight config declares.

    A config that cannot be resolved declares nothing, so a promotion on a host
    whose flight layer is unreadable reports no owed repair rather than refusing
    over a lookup it cannot make. The resolution is the one the rest of
    promotion makes, so the standard an owed repair is read against is the
    standard the project declared rather than one compiled in here.
    """
    from reckon.crew import review_dispositions

    try:
        config = flight.resolve(project or None, checkout_path=root).config
    except (flight.FlightConfigError, OSError, ValueError):
        return {}
    return review_dispositions.declared_dimension_floors(config)


def owed_floor_repair(
    run_id: str,
    record: Mapping[str, Any],
    reviewed: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The sub-floor dimensions a promotion lands with no repair answering them.

    A dimension below its declared floor is a finding with a disposition of its
    own, so a review's total can be high while that dimension sits unanswered.
    The review reflex composes one repair round for such a record, and no floor
    repair round starts for a run once its promotion has begun — so a promotion
    that lands the run while the round is still owed settles a run whose floor
    repair will never be opened. Naming it here is what tells the coordinator
    the work is still owed, rather than leaving it to surface later as commits
    in a worktree with no landing path.

    The floors come from the project's resolved flight config and the scores
    from the ledger block the promotion already read. A block with no dimension
    below a declared floor — the ordinary case — answers with no further store
    read. Where one does, the stored record is read to honour dispositions: a
    dimension answered as folded or exempted is no longer owed, and that answer
    is recorded on the record rather than on the block.

    Returns ``{}`` when nothing is owed, and otherwise
    ``{"dimensions": [...], "note": "..."}``, each dimension row carrying its
    name, its score and its floor. A record that cannot be read keeps the
    dimensions the block already showed: an unreadable answer is not an answer,
    and the promotion gate refuses an unreadable review before this is reached.
    """
    project = str(record.get("project") or "")
    block = reviewed if isinstance(reviewed, Mapping) else {}
    if not project or not block:
        return {}
    floors = _declared_dimension_floors(project, record.get("repo"))
    if not floors:
        return {}
    from reckon.crew import review_dispositions

    rows = review_dispositions.sub_floor_dimensions(block, floors)
    if not rows:
        return {}
    from reckon.crew.recovery_review_subject import select_review_for_head

    head = str(block.get(review_module.REVIEWED_HEAD_KEY) or "").strip()
    if run_id and head:
        try:
            stored, _other = select_review_for_head(project, run_id, head)
        except (OSError, ValueError):
            stored = None
        if isinstance(stored, Mapping):
            rows = review_dispositions.sub_floor_dimensions(stored, floors)
            if not rows:
                return {}
    named = "; ".join(
        f"{row['dimension']} scored {row['score']} below its floor {row['floor']}"
        for row in rows
    )
    return {
        "dimensions": [
            {
                "dimension": str(row["dimension"]),
                "score": int(row["score"]),
                "floor": int(row["floor"]),
            }
            for row in rows
        ],
        "note": (
            f"the review leaves {named}. No floor repair round starts once a run is "
            "promoted, so this obligation needs a node of its own"
        ),
    }


def _require_worker_stopped_before_promotion(
    run_id: str,
    record: Mapping[str, Any],
    *,
    waiver_reason: str,
) -> dict[str, str] | None:
    """Refuse promoting a run whose worker is still alive and not finished.

    Promotion deletes the live pointer, so a run promoted while its own process
    is still running carries on with no pointer, no follower row and no
    obligation to any coordinator — an orphaned process whose worktree cannot be
    reclaimed until it exits. The guard fires on the conjunction that makes that
    harm real: the recorded process is alive *and* this attempt has delivered no
    finished verdict of its own — it has written no manifest, its manifest
    states a status that is not terminal, or the terminal status on file belongs
    to an attempt the live one superseded. A run whose process has exited, or
    whose manifest is this attempt's own and reads complete, blocked or failed,
    promotes as before.

    A resumed attempt reuses its run directory, so the manifest beside the
    pointer may be the verdict a superseded turn left. Its own launch time is
    the fact that separates the two: a worker that started after the manifest
    was last written cannot have written it, so a terminal status still on the
    file states nothing about the attempt now running and the guard reads that
    attempt as unfinished. A worker started before the manifest keeps the
    reading its record already earns. The comparison is recovery's own, so the
    classifier that defers such a run and the gate that refuses to promote it
    cannot disagree about which attempt a manifest belongs to.

    A manifest that is absent, or older than the baseline this attempt began
    from, is no verdict on the work running now: the attempt has written
    nothing, so the guard reads it as unfinished for the same reason it reads a
    non-terminal status that way, and the live-run waiver is the only way to
    land it. A resumed attempt is the ordinary shape of that — its baseline is
    the inherited manifest's own mtime, so an inherited status is never fresh
    for it — and refusing there is the harm this guard exists for, because
    promotion would delete the live pointer under the worker the resume just
    started.

    ``waiver_reason`` is the operator's own statement of why the run may be
    promoted anyway, and it is recorded on the promoted row rather than erased.
    An unconditional waiver would stop meaning anything, so a waiver offered
    against a run with nothing to waive is itself refused.
    """
    from reckon.crew.recovery import _worker_launched_after_manifest

    manifest = _fresh_manifest(record)
    status = (
        "" if manifest is None else str(manifest.get("status") or "").strip().lower()
    )
    reason = str(waiver_reason).strip()
    superseded = (
        manifest is not None
        and status in TERMINAL_MANIFEST_STATUSES
        and _worker_launched_after_manifest(record, Path(str(record["manifest_path"])))
    )
    live = record_process_alive(record, process_alive) is True and (
        manifest is None or status not in TERMINAL_MANIFEST_STATUSES or superseded
    )
    if not live:
        if reason:
            raise CrewError(
                f"run {run_id!r} has no live, in-progress worker to waive for "
                f"--waive-live-run {reason!r}"
            )
        return None
    if reason:
        return {"reason": reason, "pid": str(record.get("pid")), "status": status}
    if manifest is None:
        reading = "no manifest written by this attempt is on file"
    elif superseded:
        reading = (
            f"its manifest's {status!r} status was written before this attempt was "
            "launched, so it reads a superseded attempt rather than the work running "
            "now"
        )
    else:
        reading = f"its manifest status is {status!r}"
    raise CrewError(
        f"run {run_id!r} cannot be promoted: its recorded worker process "
        f"{record.get('pid')} is still alive and {reading}. Promotion would "
        "delete the live pointer and orphan the worker. Wait for the process to "
        "exit, or state why it may land anyway with --waive-live-run REASON"
    )


def _paired_partner_run_id(record: Mapping[str, Any]) -> str:
    """The run id of the arm this record is paired with, or the empty string.

    A paired dispatch launches two arms from one base and records the pairing
    from each side: the primary arm names the shadow in ``paired_shadow_run_id``
    because it is not itself a shadow, and the shadow arm names the primary
    through its shadow lineage exactly as a standalone shadow does. Either
    field resolves the partner, so one reader serves both arms.

    A run that names neither is unpaired and is not held. A shadow lineage is
    not by itself a pairing: a shadow dispatched through ``crew shadow``
    against an already-promoted primary names a primary whose pointer is gone,
    and the caller reads that absence as the terminal partner it is.
    """
    paired = str(record.get("paired_shadow_run_id") or "").strip()
    if paired:
        return paired
    lineage = record.get("lineage")
    if isinstance(lineage, Mapping) and lineage.get("kind") == "shadow":
        return str(lineage.get("primary_run_id") or "").strip()
    return ""


def _partner_phase(partner_run_id: str) -> str | None:
    """The phase a partner's live pointer names, or ``None`` when it is gone.

    A pointer that is absent means the partner has been promoted, so it is
    terminal and holds nothing back. A pointer that is present but unreadable
    is not the same fact: it states no phase, and this returns the empty string
    so the caller refuses rather than reading an unreadable live record as a
    finished one.
    """
    if not pointer_path(partner_run_id).exists():
        return None
    try:
        pointer = read_pointer(partner_run_id)
    except CrewError:
        return ""
    return str(pointer.get("phase") or "")


def _require_partner_terminal_before_promotion(
    run_id: str, record: Mapping[str, Any]
) -> dict[str, str] | None:
    """Refuse to promote a paired arm while its partner is still non-terminal.

    A paired dispatch starts both arms from one base so neither can find the
    other's landed answer. That only holds if neither arm lands first: were the
    first arm to finish promoted, main would hold its result while the second
    was still working, and the second could copy it from the main checkout
    exactly as a shadow dispatched after a merge can. So an arm whose partner's
    pointer is present and names a phase outside the terminal set is refused
    here, before any store is written, naming the partner and the phase it is
    in. Once the partner's pointer is terminal, or gone because the partner has
    already been promoted, the arm promotes as it does today.
    """
    partner_run_id = _paired_partner_run_id(record)
    if not partner_run_id:
        return None
    phase = _partner_phase(partner_run_id)
    if phase is None:
        return {"partner_run_id": partner_run_id, "partner_phase": "gone"}
    if phase in _TERMINAL_RUN_PHASES:
        return {"partner_run_id": partner_run_id, "partner_phase": phase}
    stated = phase or "a phase its pointer does not name"
    raise CrewError(
        f"paired arm {run_id!r} cannot be promoted: its partner "
        f"{partner_run_id!r} is still running ({stated}), so promoting this arm "
        "now would put its result in the main checkout while the partner is "
        "still working, and the partner could read it from there. Wait for the "
        "partner to finish, or promote this arm once the partner's pointer is "
        "terminal"
    )


def _capability_risk_of(capability: Any) -> str:
    """The risk a plan or section record declares, or empty when none does."""
    if not isinstance(capability, Mapping):
        return ""
    requirements = capability.get("requirements")
    if not isinstance(requirements, Mapping):
        return ""
    return str(requirements.get("risk") or "").strip()


def _run_capability_risk(record: Mapping[str, Any], *, root: str | Path | None) -> str:
    """The capability risk the run's plan or its section declares.

    A section's own declaration is read first because a plan can carry a
    moderate risk overall while the one section a run lands against is where a
    guard or a fence lives, and a run's review is sized to the risk it actually
    touched. An elevated declaration at either level forces the fuller review,
    so the two are not averaged: whichever names an elevated risk wins.
    """
    state = _plan_state_for_run(record, fallback_root=root)
    if not state:
        return ""
    section_risk = ""
    wanted = section_record_id((record.get("node") or {}).get("section"))
    sections = state.get("sections")
    if isinstance(sections, (list, tuple)):
        for section in sections:
            if not isinstance(section, Mapping):
                continue
            if str(section.get("id") or "") == wanted:
                section_risk = _capability_risk_of(section.get("capability"))
                break
    plan_risk = _capability_risk_of(state.get("capability"))
    for risk in (section_risk, plan_risk):
        if review_tiers.elevated_risk(risk):
            return risk
    return section_risk or plan_risk


def _light_changed_line_ceiling(project: str, root: str | Path | None) -> int:
    """The light tier's changed-line ceiling from the resolved flight config.

    The threshold rides the ``review.tiers`` flight key, so a host or project
    layer retunes it without a code change. A config that cannot be resolved —
    a malformed host layer, an unreadable shipped default — falls back to the
    shipped ceiling rather than failing a promotion over a lookup.
    """
    config: Mapping[str, Any] | None
    try:
        config = flight.resolve(project or None, checkout_path=root).config
    except (flight.FlightConfigError, OSError, ValueError):
        config = None
    ceiling, _budget = flight.review_tier_thresholds(config)
    return ceiling


def _review_changed_scope(
    run_id: str,
    record: Mapping[str, Any],
    commit_list: Sequence[str],
) -> tuple[tuple[str, ...], int | None, bool]:
    """The paths a run changed, their changed-line count, and whether measured.

    Read the same way the ledger row's own scope is read: from each cited
    commit's own diff, so a head that merged the integration branch is not
    charged the branch's paths. A run that cites no commit — a report-only or
    review run — falls back to the repository paths its manifest declares, and
    its line count is left unmeasured, which the resolver reads as over the
    ceiling and so as the fuller review.

    The third element says whether the run's own declarations gave the tier
    anything to judge at all. A run that cites no commit and declares no path
    whatever has not said it changed nothing — it has said nothing, which is a
    different statement, and a reviewer cannot read a diff the run never named.
    Such a silent scope is reported unmeasured so the caller grants the fuller
    review rather than the lighter one. A record that names no readable tree
    measures no commit either: the diff belongs to the run's own tree, and the
    directory the promotion happens to run in cannot supply it.

    The cumulative diff carries the same distinction. When the cited commits'
    diff cannot be read — a first commit has no parent to diff against, and a
    missing object or a transient git error reads the same way — it reports an
    empty path list marked unavailable, and that empty list is not a measured
    run that changed nothing. Reading it as measured would hand the tier
    resolver no paths and record a runtime-source run as owing no review, so
    the unavailable mark is carried out as unmeasured instead.
    """
    tree = _record_tree(record)
    if commit_list:
        if tree is None:
            return (), None, False
        resolved = _resolve_commits(cwd=tree, revisions=commit_list, run_id=run_id)
        cumulative = _committed_scope(cwd=tree, commits=resolved, run_id=run_id)
        lines = cumulative.changed_lines
        changed_lines = (
            int(lines["added"]) + int(lines["removed"])
            if lines.get("available", True)
            else None
        )
        return cumulative.paths, changed_lines, bool(lines.get("available", True))
    declared = _fresh_manifest(record)
    declares_paths = bool(
        declared
        and declared.get("changed_paths")
        and not _changed_paths_declare_no_paths(
            declared, record, _manifest_text(record)
        )
    )
    return _manifest_repository_paths(record), None, declares_paths


def _with_the_runs_whole_change(
    record: Mapping[str, Any], commit_list: Sequence[str]
) -> list[str]:
    """The cited commits plus every commit the run made from its base to its head.

    The tier decides whether a run owes a review, so it must see everything the
    run changed, not only the commits a manifest or a coordinator happened to
    cite. Measured on 15 November: a run whose code commit rewrote runtime
    source cited only its docs-only evidence commit at one reading, resolved to
    tier none, and was offered for promotion without a review. Adding the base
    to head commits can only widen the measured change, so the tier never reads
    lighter than the run's whole change. A record naming no readable tree or
    base keeps the tier to the cited commits alone, as before, and so does a
    role that may not write repository paths: a verifier's tree is the tier's
    own graded tree, so its history is the work being graded rather than the
    verifier's change, and reading it as the run's work would charge a review
    of code the run is measuring rather than writing.
    """
    cited = [str(commit) for commit in commit_list if str(commit).strip()]
    from reckon.crew.recovery import _pointer_role

    if not role_may_write_repository_paths(_pointer_role(record)):
        return cited
    tree = _record_tree(record)
    base = str(record.get("base_sha") or "").strip()
    if tree is None or not base:
        return cited
    result = _git(tree, "rev-list", "--no-merges", f"{base}..HEAD", check=False)
    if result.returncode:
        return cited
    seen = set(cited)
    whole = list(cited)
    for commit in result.stdout.split():
        if commit not in seen:
            seen.add(commit)
            whole.append(commit)
    return whole


def _run_review_tier(
    run_id: str,
    record: Mapping[str, Any],
    *,
    commit_list: Sequence[str],
    root: str | Path | None,
) -> str:
    """Resolve this run's review tier from what it actually changed.

    The four inputs the tier is decided from are read here rather than passed
    in: the run's changed paths and their changed-line count at the promoted
    head, the specification level its node declares, and the capability risk
    its plan or section declares. The light ceiling is the resolved flight
    value, so the threshold is not a literal in this module.

    A run whose own declarations measure nothing is granted the fuller review
    rather than the lighter one: silence about what changed is not evidence that
    what changed was safe, and the tier resolver would otherwise read an empty
    path list as a run that touched no runtime source.
    """
    changed_paths, changed_lines, measured = _review_changed_scope(
        run_id, record, _with_the_runs_whole_change(record, commit_list)
    )
    if not measured:
        return review_tiers.FULL
    node = record.get("node") or {}
    return review_tiers.review_tier(
        changed_paths,
        changed_lines,
        str(node.get("spec_level") or ""),
        _run_capability_risk(record, root=root),
        light_changed_lines=_light_changed_line_ceiling(
            str(record.get("project") or ""), root
        ),
    )


def _review_is_owed(
    record: Mapping[str, Any],
    *,
    verdict: str,
    classification: str,
    review: Mapping[str, Any] | None,
    review_tier: str,
    stale_head: str = "",
    role: str | None = None,
) -> bool:
    """Whether a promotion of this run is refused for want of a review.

    One expression, read by the gate that raises the refusal and by the dry run
    that reports it, so the report and the refusal cannot disagree about which
    runs owe a review: a second copy of this condition is the same defect with
    a longer fuse, because nothing fails when the copies drift.

    The obligation follows the delivery and the tier, not the role name — a
    deployed run whose changes include runtime source has produced work a
    reviewer must read, whatever role carried it — except for the review role
    itself, whose own deliverable is the review it wrote for another run. An
    unmeasured or unknown tier is read as the fuller review, so a caller that
    could not resolve one never opens a lighter path by silence.
    """
    from reckon.crew.recovery import REVIEW_ROLE, _pointer_role

    if role is None:
        role = _pointer_role(record)
    delivered = _release_terminal_manifest(record)
    review_required = (
        classification == "scoring"
        or (classification == "promotable" and bool(stale_head))
        or delivered
    )
    tier = str(review_tier or review_tiers.FULL)
    return bool(
        verdict == "passed"
        and review_required
        and role != REVIEW_ROLE
        and tier != review_tiers.NONE
        and not (review and review.get("status") == "parsed")
    )


def _reviews_the_dry_run_owes(
    run_id: str,
    record: Mapping[str, Any],
    *,
    verdict: str,
    classification: str,
    review: Mapping[str, Any] | None,
    review_tier: str,
    promoted_head: str,
    stale_head: str = "",
) -> list[dict[str, Any]]:
    """The review a promotion of this run would refuse for want of, as a fact.

    A dry run's ``would_file_reviews`` answers a different question — which
    delivered records a filing would move into the store — so a run owing a
    review nobody has written yet read as no review being needed. The entry
    names the run, the tier that decided the review is owed and the head it must
    read, so a coordinator can dispatch that review without a second query.
    """
    if not _review_is_owed(
        record,
        verdict=verdict,
        classification=classification,
        review=review,
        review_tier=review_tier,
        stale_head=stale_head,
    ):
        return []
    entry: dict[str, Any] = {
        "run_id": run_id,
        "tier": str(review_tier or review_tiers.FULL),
        "head": str(promoted_head or ""),
    }
    if stale_head:
        entry["stale_head"] = str(stale_head)
    return [entry]


def _require_review_waiver(
    run_id: str,
    record: Mapping[str, Any],
    *,
    verdict: str,
    classification: str,
    review: Mapping[str, Any] | None,
    review_action: str,
    waiver_reason: str,
    review_tier: str = "",
    promoted_head: str = "",
    stale_head: str = "",
    manifest_commits: Sequence[str] = (),
) -> dict[str, str] | None:
    """Refuse an unreviewed promotion of a run that owes a review.

    The gate follows what the run changed, not the role name: a passing run
    whose changes include runtime source has produced work a reviewer must
    read, whatever role carried it. The tier is computed from the run's own
    changed paths, changed-line count, declared spec level and declared
    capability risk, so a node that changes no runtime source — a test, plan,
    evidence, research-data or figure node — promotes unreviewed with its tier
    recorded on the row as the reason no review exists, while a runtime-source
    node is refused until a review is stored or a waiver states why it may land.
    The implement role is no longer singled out: a source-touching test or
    documentation node earns the same review the implement role does, and the
    tier is what separates them. The review role is exempt, because the review
    it wrote for another run is its own deliverable; requiring another review
    would recurse without a stopping point.

    The obligation is read from the delivery this promotion is proceeding on —
    a terminal manifest written for this attempt — and not from the live-pointer
    classification. The classifier's ``running`` arm means only that a live
    process could still supersede the manifest, so it defers the run's outcome;
    a delivered run whose worker has not stopped yet therefore classifies as
    neither ``scoring`` nor ``promotable``, and a gate that read the obligation
    off that classification disarmed itself for exactly those runs: they
    promoted unreviewed with no waiver, and a waiver offered for one was refused
    as a waiver of nothing.

    ``review`` is the record whose own comment says it read ``promoted_head``; a
    record of a different revision does not satisfy the gate. When such a record
    exists, its head arrives as ``stale_head`` so the refusal can name both
    revisions: an operator told only that no review is stored looks for a record
    that is already on disk, and one told which two revisions disagree knows the
    review must be recomposed against the new head.

    The classification alone cannot carry the decision, because the classifier
    reads the store without naming a revision and so counts a review of an
    earlier head as a complete review of the run. A parsed record at a different
    head is therefore promotable and unreviewed at once, and the head comparison
    — which only this gate makes — is what separates them.
    """
    from reckon.crew.recovery import (
        _pointer_role,
        _review_dispatch_action,
    )

    role = _pointer_role(record)
    reason = str(waiver_reason).strip()
    delivered = _release_terminal_manifest(record)
    unreviewed = _review_is_owed(
        record,
        verdict=verdict,
        classification=classification,
        review=review,
        review_tier=review_tier,
        stale_head=stale_head,
        role=role,
    )
    if unreviewed:
        if reason:
            return {"reason": reason}
        if delivered and classification not in ("scoring", "promotable"):
            # A deferred delivery's classification names an action for the run's
            # own lifecycle — observe it, answer its blocker — rather than one
            # that produces a review. The refusal asks for a review, so it names
            # the review dispatch rather than sending the operator to watch a
            # run that has already delivered.
            review_action = _review_dispatch_action(record)
        # The operator who cites the revisions their manifest names is refused
        # because the stored review read a revision the list does not carry. The
        # refusal names that reviewed head as the value to cite, so the way to a
        # promotion is one flag rather than a search for which of two revisions
        # the store meant.
        cite_reviewed_head = ""
        if (
            stale_head
            and promoted_head
            and not any(
                str(candidate).strip()
                and (
                    str(candidate).strip() == stale_head
                    or stale_head.startswith(str(candidate).strip())
                    or str(candidate).strip().startswith(stale_head)
                )
                for candidate in manifest_commits
            )
        ):
            cite_reviewed_head = stale_head
        raise CrewError(
            _unreviewed_refusal(
                run_id,
                review_action,
                promoted_head,
                stale_head,
                classification=classification,
                cite_reviewed_head=cite_reviewed_head,
            )
        )
    # A stored review is not by itself the positive control a gated promotion
    # requires: the record must show that the reviewer re-derived a number the
    # node claims, re-ran the node's gate at the head it read, and confirmed the
    # declared negative control reddens for the claimed reason. A record that
    # scores well and carries none of those is an approval, and a promotion
    # resting on it is the formality this rule exists to refuse. The check runs
    # only where a review was presented: the unreviewed refusal above already
    # names the review a run without one owes, and a waiver answers that case.
    # A waiver cannot stand in for a review that is present, because the
    # promotion then rests on the record rather than on the absence of one.
    if review is not None and str(review.get("status") or "") == "parsed":
        from reckon.crew import review as review_module

        shortfall = review_module.positive_control_shortfall(review)
        asked = review.get(review_module.POSITIVE_CONTROL_ASKED_KEY, True) is not False
        if shortfall and asked:
            raise CrewError(
                f"run {run_id!r} has a stored review that is not a positive "
                f"control: it lacks {', '.join(shortfall)} — a gated "
                "promotion requires the review to re-derive at least one number "
                "the node claims from the committed receipt, re-run the node's "
                "gate at the head it read, and state the outcome of the "
                "control it declares (a mutation that reddened a test, or a "
                "statistical control that was rejected, failed or held). "
                "Re-store the review "
                "with the REDERIVED, GATE_RERUN and CONTROL_CHECK lines its "
                "brief asks for"
            )
    if reason:
        raise CrewError(
            f"run {run_id!r} has no unreviewed promotion for "
            f"--waive-unreviewed-promotion {reason!r} to waive"
        )
    return None


def _require_standing_suite(
    project: str,
    review_tier: str,
    root: str | Path | None,
) -> None:
    """Refuse a lighter promotion while the project's declared suite is held.

    A per-node gate runs only the tests a node's brief names, so a project whose
    default command stopped at collection can keep promoting unseen; the
    project's own suite is the check that sees the whole tree, and the lighter
    tiers wait on it. The tier is the one promotion has already resolved from
    what the run changed, so a ``full`` review -- which reads the run for
    itself -- is never held, and the tier is neither re-derived nor copied here.

    The reason comes from the project's recorded suite runs: the latest one
    failed to collect or overran its budget and no later waiver has lifted it.
    The refusal names that reason together with both ways out, so an operator is
    not left to guess which command answers the node. A run whose record names
    no project owns no declared suite and is not held.
    """
    if not project:
        return
    from reckon.crew import standing_suite

    reason = standing_suite.hold_reason(root, review_tier, project)
    if reason is None:
        return
    raise CrewError(
        f"standing suite holds this promotion: {reason}; record a passing run "
        f"with `reckon crew suite run --project {project}` or record a lead "
        f"waiver with `reckon crew suite waive --project {project} --reason TEXT`"
    )


class _PromotionRefusalError(CrewError):
    """One refusal carrying several failed preconditions.

    A sweep inside a nested helper raises this so an enclosing sweep can flatten
    the parts into its own ordered list: the message a caller reads is composed
    once, from every failure in the order the promotion checks them.
    """

    def __init__(self, refusals: Sequence[BaseException]) -> None:
        super().__init__(_combined_refusal_text(refusals))
        self.refusals = list(refusals)


def _require_domain_invariant_checks(
    run_id: str,
    project: str,
    node: Mapping[str, Any] | None,
    *,
    repository: str | Path | None,
    waiver_reason: str = "",
    timeout_seconds: float | None = None,
    replay_directory: str | Path | None = None,
) -> dict[str, Any] | None:
    """Refuse a promotion whose repository's declared invariants do not hold.

    A repository declares, beside each domain rule, the command whose zero exit
    means the rule holds. Those commands are replayed here through the same
    integration replay the project's suite command goes through, against the
    tree that ships, so the rule a node's result must satisfy is measured on the
    result rather than only carried in its brief. The refusal names the
    invariant id — the handle the repository's own declaration uses — and the
    log the check's output was captured to.

    A project that declares no invariant, and a node whose write paths match
    none of them, run nothing: this guard is inert until a repository opts in.
    An unreadable or unusable declaration is not an empty one, so a config that
    cannot be read raises rather than promoting a node whose rules were never
    matched.
    """
    from reckon.crew import promotion_gate
    from reckon.crew.domain_rules import rules_for

    if not project or not node or repository is None:
        return None
    checkout = Path(repository).expanduser().resolve()
    rules = rules_for(
        project,
        node,
        checkout_path=str(checkout),
    )
    checks = tuple(
        invariant
        for invariant in rules.invariants
        if str(invariant.check or "").strip()
    )
    if not checks:
        return None
    rows = promotion_gate.replay_domain_invariant_checks(
        invariants=checks,
        repository=checkout,
        replay_directory=(
            Path(replay_directory)
            if replay_directory is not None
            else run_directory_of({"run_id": run_id})
        ),
        timeout_seconds=timeout_seconds,
        changed_paths=tuple(str(path) for path in node.get("write_paths") or ()),
    )
    failing = tuple(row for row in rows if not row["ok"])
    if not failing:
        return None
    text = promotion_gate.domain_check_refusal_text(rows)
    if waiver_reason.strip():
        return {
            "run_id": run_id,
            "project": project,
            "waived_invariants": [row["id"] for row in failing],
            "reason": waiver_reason.strip(),
            "checks": [dict(row) for row in rows],
        }
    raise CrewError(
        f"run {run_id!r} does not satisfy the domain invariants declared for the "
        f"paths it writes: {text}. Fix the result, or waive the guard with a "
        "stated reason"
    )


def _combined_refusal_text(refusals: Sequence[BaseException]) -> str:
    """Render every failure, keeping the first one's wording verbatim first.

    A caller that matches on the leading refusal keeps matching, and the rest
    follow in the order the promotion checks them so the operator reads them in
    the sequence the code runs them.
    """
    first, *rest = refusals
    if not rest:
        return str(first)
    listed = "\n".join(f"  - {refusal}" for refusal in rest)
    return (
        f"{first}\n\nThis promotion also fails {len(rest)} further "
        f"precondition(s), in the order the promotion checks them:\n{listed}"
    )


def _require_independently(checks: Sequence[Callable[[], Any]]) -> list[Any]:
    """Run independent preconditions together, refusing once with every failure.

    Each check returns its product; every check runs even after an earlier one
    has refused, because the facts behind them are independent, and then one
    refusal carries all of them in the order given. A check whose inputs come
    from an earlier check's success is not listed as independent — the caller
    keeps it after this sweep, where it is judged only once its inputs hold.
    """
    refusals: list[BaseException] = []
    products: list[Any] = []
    for check in checks:
        try:
            products.append(check())
        except (CrewError, ledger.LedgerError) as refusal:
            products.append(None)
            if isinstance(refusal, _PromotionRefusalError):
                refusals.extend(refusal.refusals)
            else:
                refusals.append(refusal)
    if refusals:
        if len(refusals) == 1:
            raise refusals[0]
        raise _PromotionRefusalError(refusals)
    return products


def _require_gate_check_precondition(
    gate_check: Mapping[str, Any] | None,
    *,
    gate: str,
    require_gate_check: bool,
) -> None:
    """Refuse a passing gate with no check before the landing path runs.

    ``ledger.build_record`` enforces the same requirement as the backstop for
    every caller that assembles a record, so the wording is taken from that
    check and raised here as the same error: a promotion that fails only this
    precondition reports exactly what it reported before.
    """
    if not require_gate_check or str(gate).strip().lower() != "passed":
        return
    missing = ledger.gate_check_missing_fields(gate_check)
    if missing:
        raise ledger.LedgerError(
            "a passing gate requires the check that produced it; missing "
            + ", ".join(missing)
        )


# The two spellings an absent review is refused under, kept as constants so a
# reader below matches the text the refusal writes rather than a copy of it that
# drifts. The first means no review is stored at all; the second means the store
# holds a review of a different revision.
MISSING_REVIEW_REFUSAL = "no complete independent review is stored"
STALE_REVIEW_REFUSAL = "no review of the promoted revision is stored"


def refusal_awaits_a_review(refusal: BaseException | str) -> bool:
    """Whether every reason a promotion gave for refusing is an absent review.

    A run refused only because the review that would licence it is not stored
    yet is waiting, not failing: its review may be queued behind the same
    promotion service. Callers that keep such a request queued need to separate
    that case from a run refused for anything else, and from one whose refusal
    carries several reasons of which the absent review is only the first.

    The reasons are read from the aggregated refusal's own parts when it carries
    them, so a refusal raised for a stale suite beside a missing review is not
    mistaken for a run waiting on its review.
    """
    parts = list(getattr(refusal, "refusals", ()) or ())
    if not parts:
        parts = [refusal]
    missing = (MISSING_REVIEW_REFUSAL, STALE_REVIEW_REFUSAL)
    return bool(parts) and all(
        any(text in str(part) for text in missing) for part in parts
    )


def _unreviewed_refusal(
    run_id: str,
    review_action: str,
    promoted_head: str,
    stale_head: str,
    *,
    classification: str = "scoring",
    cite_reviewed_head: str = "",
) -> str:
    """State why an unreviewed promotion is refused, naming both revisions.

    A run promoted on the strength of a review of an earlier revision is the
    failure this gate exists for, and an operator who reads only "no review is
    stored" goes looking for a record that is already on disk. Naming the
    revision the promotion asserts beside the one the stored record read makes
    the repair obvious: the review must be recomposed against the new head.

    The classification is the one the refusal was reached under, so a delivery
    that owes a review while its process is still running is reported as the
    deferred run it is, rather than under the scoring word the gate's other arm
    usually reaches. It is stated beside the absent review rather than as its
    cause: a run is classified from its own record, so "classified running
    because no review is stored" would read as a claim that producing a review
    changes the classification the run already holds.
    """
    revision = (
        f"the stored review read revision {stale_head[:12]} and this promotion "
        f"asserts {promoted_head[:12]}: {STALE_REVIEW_REFUSAL}"
        if stale_head and promoted_head
        else MISSING_REVIEW_REFUSAL
    )
    citation = (
        " The manifest's own commit list predates the revision the review read: "
        f"pass --commit {cite_reviewed_head} to cite {cite_reviewed_head[:12]} "
        f"as the promoted revision, or recompose the review against "
        f"{promoted_head[:12]} and cite that"
        if cite_reviewed_head
        else ""
    )
    return (
        f"run {run_id!r} is classified {classification}; {revision}.{citation} "
        f"Produce it with `{review_action}`, or promote anyway with "
        "--waive-unreviewed-promotion REASON stating why this run may land "
        "without review"
    )


def _review_outcome_summary(stored: Mapping[str, Any]) -> str:
    """Summarise a stored review as the outcome a promotion records.

    The two figures are the ones a review run's own deliverable carries — the
    total all dimensions sum to and the count of findings — so the summary
    is derived from the record rather than restated by hand. A review whose
    score is withheld (an unparsed or dimension-incomplete record) has no total
    to name, and a summary that invented one would read as a measured score.
    """
    total = stored.get("total")
    findings = stored.get("findings")
    count = len(findings) if isinstance(findings, Sequence) else 0
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return f"review stored with no total score; {count} finding(s)"
    return f"review scored {int(total)}, {count} finding(s)"


def _plan_review_outcome_summary(stored: Mapping[str, Any]) -> str:
    """Summarise a stored plan review as the outcome a promotion records.

    A plan review's own deliverable is its findings rather than a score, so the
    two figures it carries are the count of findings and the count of those that
    would change the plan. Both are read from the stored record, which the store
    built from the delivered report, rather than restated by hand. A finding
    whose would-change verdict the report never stated carries ``None``, which is
    not a yes, so an unstated verdict is not counted as one.
    """
    findings = stored.get("findings")
    findings = findings if isinstance(findings, Sequence) else ()
    would_change = sum(
        1
        for finding in findings
        if isinstance(finding, Mapping) and finding.get("would_change") is True
    )
    return (
        f"plan review stored with {len(findings)} finding(s), "
        f"{would_change} of which would change the plan"
    )


def _stored_review_outcome(stored: Mapping[str, Any]) -> str:
    """Summarise a stored review under the summary its own kind carries.

    A plan review and a run review hold different figures — findings against a
    score — so a summary picked without asking which kind the record is would
    name a figure the record does not hold. The plan slug is what the plan-review
    store keys on and the run-review store never writes, so its presence tells
    the two apart without a second lookup.
    """
    if str(stored.get("plan_slug") or ""):
        return _plan_review_outcome_summary(stored)
    return _review_outcome_summary(stored)


def _delivered_plan_review_for_run(
    project: str, plan_slug: str, run_id: str
) -> dict[str, Any] | None:
    """The delivered report a plan review run left, or ``None``.

    A plan review's report directory is named for the composed review id rather
    than the crew run that produced it, so the run's own id does not name the
    record — the directory's ``dispatch.json`` does. This is the join between a
    promoting run and the report it delivered, held here alone: the store reader
    that commits the record and the refusal reader that holds the report path
    both resolve their delivery through it, so a change to how a delivery is
    joined reaches both rather than one.
    """
    for sidecar in plan_review.delivered_reports(project, plan_slug):
        composed = str(sidecar.get("review_run_id") or "")
        if (
            review_module._plan_review_crew_run_id(project, plan_slug, composed)
            == run_id
        ):
            return sidecar
    return None


def _plan_review_promotion_outcome(run_id: str, project: str, plan_slug: str) -> str:
    """The default outcome a promoting plan review takes from its own report.

    A plan review declares no head-keyed record path — the head it read is the
    plan content, keyed by version and fingerprint rather than by a commit — so
    the run-review delivery conditions describe a runner-up it never was. Its
    delivery is the report at its write path and the record the plan-review store
    builds from that report, and that record is the outcome.

    The two ways the report cannot yield a record are refused separately, each
    naming what the coordinator must look at: a report carrying no ``RUBRIC`` or
    ``FINDING`` line holds no review however well formed it is, and a report that
    carries them and that the store still refuses is refused with the store's own
    reason rather than with a summary of a review that was never stored.
    """
    root = plan_review._plan_review_report_root(project, plan_slug)
    delivery = _delivered_plan_review_for_run(project, plan_slug, run_id)
    if delivery is None:
        raise CrewError(
            f"run {run_id!r} is a plan review of {plan_slug!r} with no delivered "
            f"report under {root}, so --outcome has no default to take; store the "
            "report or write what failed or why the evidence could not be produced"
        )
    report_path = str(delivery.get("report_path") or "")
    composed = str(delivery.get("review_run_id") or "")
    if not delivery.get("stored"):
        for refused in plan_review.store_delivered_reviews(project, plan_slug):
            if str(refused.get("review_run_id") or "") == composed:
                raise CrewError(
                    f"run {run_id!r} is a plan review of {plan_slug!r} whose "
                    f"report {report_path} the review store refused: "
                    f"{refused.get('store_error')}; store the report or write what "
                    "failed or why the evidence could not be produced"
                )
    found = review_module.record_for_review_run(project, composed)
    if found is None:
        raise CrewError(
            f"run {run_id!r} is a plan review of {plan_slug!r} whose delivered "
            f"report {report_path} the review store holds no record for, so "
            "--outcome has no default to take; store the report or write what "
            "failed or why the evidence could not be produced"
        )
    return _plan_review_outcome_summary(found[1])


#: The delivery condition a review record fails when the ``review_run_id`` it
#: carries is not this run's exact id. That field names the run that produced
#: the record, and a record can carry the name with the node's trailing hash
#: suffix left off, so the name is resolved to a run rather than compared as
#: text.
_NAMED_REVIEW_CONDITION = "record names a different review run"


def _known_run_ids() -> set[str]:
    """Every run id this machine can see, from live pointers and run homes."""
    from reckon.crew.runs import crew_home, live_dir, runs_dir

    found: set[str] = set()
    for directory, suffix in (
        (live_dir(), ".json"),
        (runs_dir(), ""),
        (crew_home() / "archive" / "runs", ""),
    ):
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if suffix and name.endswith(suffix):
                name = name[: -len(suffix)]
            if name:
                found.add(name)
    return found


def _resolve_named_review_run(
    record: Mapping[str, Any],
    project: str,
    refusal: Mapping[str, Any],
    run_id: str,
) -> tuple[dict[str, Any] | None, Path | None]:
    """Judge a record's shortened review-run name by the run it reaches.

    A record's ``review_run_id`` names the run that produced it, and that name
    can arrive with the hash suffix a run's id ends in left off. The delivery
    verdict compares the name with the run's id as text, which refuses a
    record that holds the whole review for a reason that is about how the run
    is spelled rather than about anything missing. The name is a run id, so it
    is resolved: a name that reaches exactly one run — this one — delivers the
    record at the path the verdict already found, provided the record was
    written after this run was dispatched. A name that reaches no run, or more
    than one, stays refused, and the refusal names the runs it reached so a
    coordinator can see what has to be disambiguated.

    Returns ``(None, path)`` when the name reaches this run, otherwise the
    refusal to raise and no path.
    """
    from reckon.crew.recovery_review_delivery import (
        _read_review_record,
        _review_dispatch_instant,
    )

    path = Path(str(refusal.get("path") or ""))
    read = _read_review_record(path)
    if read is None:
        return dict(refusal), None
    body, mtime = read
    named = str(body.get("review_run_id") or "").strip()
    if not named or named == run_id or not run_id.startswith(named + "-"):
        return dict(refusal), None
    reached = sorted(
        candidate for candidate in _known_run_ids() if candidate.startswith(named + "-")
    )
    if len(reached) > 1:
        return (
            {
                "delivered": False,
                "condition": _NAMED_REVIEW_CONDITION,
                "path": str(path),
                "detail": (
                    f"the name {named} stored at {path} reaches more than one "
                    f"run: {', '.join(reached)}"
                ),
                "remedy": refusal.get("remedy", ""),
            },
            None,
        )
    if reached != [run_id]:
        return dict(refusal), None
    dispatched = _review_dispatch_instant(record, project)
    if dispatched is None or mtime <= dispatched:
        written = datetime.fromtimestamp(mtime, UTC).isoformat()
        known = (
            "is unknown"
            if dispatched is None
            else f"is {datetime.fromtimestamp(dispatched, UTC).isoformat()}"
        )
        return (
            {
                "delivered": False,
                "condition": "record written before the dispatch",
                "path": str(path),
                "detail": (
                    f"stores a record at {path} written at {written}, before "
                    f"this run was dispatched at {known}, so it is an earlier "
                    "round's verdict"
                ),
                "remedy": "re-dispatch the review so it writes a fresh record",
            },
            None,
        )
    return None, path


def _resolve_promotion_outcome(
    run_id: str,
    record: Mapping[str, Any],
    *,
    verdict: str,
    outcome: str = "",
) -> str:
    """Return the outcome text a promotion records, defaulting a review run's.

    A non-passing gate must land with a summary of what failed or why the
    deliverable could not be produced, so an empty outcome is refused. A review
    run's summary already exists in its deliverable, so the demand is met from
    the stored review's total score and finding count instead of requiring the
    operator to restate a figure the review store holds. Every other run still
    refuses, and a review run that has not delivered refuses too, because a
    summary composed from nothing would read as evidence. That refusal names the
    one delivery condition that failed, with the record path it concerns and the
    remedy that condition calls for, so a coordinator is told which condition to
    act on rather than that the record cannot be read.

    A plan review is told from a run review by the node id its dispatch minted:
    the two kinds read different subjects, so the run-review delivery conditions
    — a head-keyed record path for the revision the review read — describe a head
    a plan review never had, and applying them refused every plan review
    promoted without a hand-typed outcome. A plan review's default comes from its
    own report and the record the plan-review store builds from it instead.

    A queue-launched run reaches promotion through the admission pass, and its
    record can arrive rebuilt from its surviving run directory when no live
    pointer remains — a rebuild that carries neither the role nor the node id a
    review is recognised by. Such a record is not read as a run that is no
    review: the review store's index is keyed by the review run that produced
    each record, so a record naming this run is proof the run was a review and is
    its stored review, which is what the default is composed from.
    """
    supplied = str(outcome).strip()
    if verdict == "passed" or supplied:
        return supplied
    from reckon.crew import recovery
    from reckon.crew.recovery_review_delivery import (
        _report_review_delivery,
        review_delivery_refusal,
    )

    project = str(record.get("project") or "")
    node_id = str((record.get("node") or {}).get("id") or "")
    if recovery._is_review_run(record):
        report = _report_review_delivery(record)
        if report is not None:
            return report["outcome"]
    prefix = recovery.PLAN_REVIEW_NODE_PREFIX
    plan_slug = _plan_review_plan_slug(node_id, prefix)
    if plan_slug:
        return _plan_review_promotion_outcome(run_id, project, plan_slug)
    if not recovery._is_review_run(record):
        stored = review_module.record_for_review_run(project, run_id)
        if stored is not None:
            return _stored_review_outcome(stored[1])
        raise CrewError(
            "a non-passing gate requires --outcome; write what failed or why "
            "the evidence could not be produced"
        )
    refusal = review_delivery_refusal(record, project)
    named_path: Path | None = None
    if (
        refusal is not None
        and str(refusal.get("condition") or "") == _NAMED_REVIEW_CONDITION
    ):
        refusal, named_path = _resolve_named_review_run(
            record, project, refusal, run_id
        )
    if refusal is not None:
        raise CrewError(
            f"run {run_id!r} is a review run refused for delivery: "
            f"{refusal['condition']}; {refusal['detail']}; {refusal['remedy']}"
        )
    if named_path is None:
        delivered = recovery._delivered_review_record(record, project)
        if delivered is None:
            raise CrewError(
                f"run {run_id!r} is a review run whose stored review cannot be "
                "read, so --outcome has no default to take; store the review or "
                "write what failed or why the evidence could not be produced"
            )
        _, named_path = delivered
    path = named_path
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        stored = None
    if not isinstance(stored, Mapping):
        raise CrewError(
            f"run {run_id!r} is a review run whose stored review at {path} "
            "does not parse, so --outcome has no default to take; store the "
            "review or write what failed or why the evidence could not be "
            "produced"
        )
    return _review_outcome_summary(stored)


def plan_impl_at(
    project: str,
    plan: str,
    root: str | Path | None,
) -> float | None:
    """Return a plan's persisted impl, or None when unset or unreadable.

    A plan that has never carried a ``plan-impl`` scalar reads as unset rather
    than as zero, so a promotion can tell "the plan never moved" from "the plan
    has no impl to compare".
    """
    if not project or not plan:
        return None
    try:
        state, _version = _store.read_plan(project, plan, root, artifact_type="plan")
    except (OSError, ValueError, _store.OpError):
        return None
    return _plan_impl_from_state(state)


def _plan_impl_from_state(state: Any) -> float | None:
    if not isinstance(state, Mapping) or state.get("type") != "plan":
        return None
    value = state.get("impl")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _plan_root_for_run(
    record: Mapping[str, Any], *, fallback_root: str | Path | None
) -> str | Path | None:
    """The repository holding the plan this run was dispatched against.

    The authority's plan repository is preferred over the ledger checkout — a
    caller may point ``--checkout-path`` at another tree. The impl comparison
    and the declaration lookup both resolve their plan through this one root,
    so a promotion cannot read a declaration from one tree and an impl from
    another.
    """
    root: str | Path | None = fallback_root
    authority = record.get("authority")
    if isinstance(authority, Mapping):
        plan_authority = authority.get("plan")
        if isinstance(plan_authority, Mapping) and plan_authority.get("repository"):
            root = str(plan_authority["repository"])
    return root


def _plan_state_for_run(
    record: Mapping[str, Any], *, fallback_root: str | Path | None
) -> dict[str, Any]:
    """Read the run's plan from the repository its dispatch authority names.

    The impl comparison must read the plan the run was dispatched against, so
    the authority's plan repository is preferred over the ledger checkout — a
    caller may point ``--checkout-path`` at another tree.
    """
    project = str(record.get("project") or "")
    plan = str((record.get("node") or {}).get("plan") or "")
    if not project or not plan:
        return {}
    root = _plan_root_for_run(record, fallback_root=fallback_root)
    try:
        state, _version = _store.read_plan(project, plan, root, artifact_type="plan")
    except (OSError, ValueError, _store.OpError):
        return {}
    return state if isinstance(state, Mapping) else {}


def _landed_sections(state: Mapping[str, Any]) -> set[str]:
    """Return the sections a landing comment already records.

    A promoted run appends one section comment under a run-derived id, so the
    presence of that id is the plan's own record that work landed against the
    section. A comment written for any other reason carries another id and
    says nothing about a landing. This records run outcomes, not document-card
    shape or section closure.
    """
    comments = state.get("comments")
    if not isinstance(comments, Mapping):
        return set()
    landed: set[str] = set()
    for raw_section, entries in comments.items():
        if not isinstance(entries, (list, tuple)):
            continue
        for entry in entries:
            if isinstance(entry, Mapping) and _is_run_comment(entry.get("id")):
                landed.add(str(raw_section).strip())
                break
    return landed


def _plan_remaining_sections(state: Mapping[str, Any]) -> list[str]:
    """Return the plan's sections that still have work to land.

    A landing already recorded on a section is subtracted, so the refusal
    names work a reader can still pick up rather than a section that has been
    delivered. The schema predicate first selects declared work, which remains
    outstanding until reclassification regardless of landings; subtraction
    applies only to this pickup list. A plan that has not persisted a
    classification falls back to the section identities its gates and comment
    anchors name.
    """
    landed = _landed_sections(state)
    declarations = state.get("section_declarations")
    if isinstance(declarations, Mapping):
        return sorted(
            section
            for section, classification in declarations.items()
            if is_implementable_section(classification)
            and str(section).strip() not in landed
        )
    from reckon._schema import declared_section_identities

    return sorted(declared_section_identities(state) - landed)


_IMPL_MOVE_EXEMPT_CLASSIFICATIONS = frozenset({"negative-result", "correct-refusal"})


_IMPL_MOVE_CORRECTIVE_ATTEMPT_KINDS = frozenset({"resume", "redispatch"})


def _require_brief_owner(
    run_id: str,
    record: Mapping[str, Any],
    *,
    plan_link: str,
    unplanned_reason: str,
) -> dict[str, Any] | None:
    """Refuse an implement-role brief run that names no owner for its change.

    A brief run has no plan section to move, so nothing joins a product change
    to the plan it belongs to unless the promotion says so. An implement-role
    brief run may land only with one of two discharges: ``--plan-link <slug>``
    naming the plan whose product it changed, or ``--unplanned-reason <text>``
    stating why it changed no plan. A non-implementing role needs neither, and a
    plan run records its owner through the plan itself. Both discharges name the
    flag a reader would pass, so the refusal is answered in one word of work.

    Which runs owe the owner is :func:`reckon.crew.node.brief_owner_state`, the
    same rule the dispatch refusal reads, so the two cannot disagree about it;
    only the sentence each states differs.

    The returned block is the discharge the row records. A run the rule never
    asked for — no brief, a named plan, a role that executes no section —
    records nothing, while a brief implementing run records the flag supplied at
    landing or the value its dispatch already stored.
    """
    node = record.get("node") or {}
    # A flag given here is an operator correcting the link at landing, so it
    # wins; otherwise the discharge is the one the dispatch recorded, which is
    # the whole point of recording it — the run a coordinator dispatched with a
    # plan link lands without being asked twice for the same value.
    link = str(plan_link).strip() or str(record.get("plan_link") or "").strip()
    reason = (
        str(unplanned_reason).strip()
        or str(record.get("unplanned_reason") or "").strip()
    )
    applies, owed_by = brief_owner_state(
        brief=node.get("brief") or "",
        plan=node.get("plan") or "",
        role=record.get("role") or "",
        plan_link=link,
        unplanned_reason=reason,
    )
    if owed_by:
        raise CrewError(
            f"implement-role brief run {run_id!r} names neither a plan link nor "
            "an unplanned reason; pass --plan-link <slug> naming the plan whose "
            "product it changed, or --unplanned-reason <text> stating why it "
            "changed no plan"
        )
    if not applies:
        return None
    return {"plan_link": link, "unplanned_reason": reason}


def _require_impl_moved(
    run_id: str,
    record: Mapping[str, Any],
    *,
    gate: str,
    failure_classification: str,
    no_impl_change: str,
    plan_state: Mapping[str, Any],
    plan_repo: str | Path | None = None,
) -> dict[str, Any]:
    """Compare the plan's impl at promotion against the value at dispatch.

    Landing work is supposed to advance the plan it lands against, and nothing
    in the landing path made the plan move: plans sat at zero percent while
    nodes landed against them one after another, so this converts the habit
    into a check. Every exemption is named in the returned record, and the
    refusal names the flag that waives it so recording a reason is one word of
    work.
    """

    role = str(record.get("role") or "")
    node = record.get("node") or {}
    plan = str(node.get("plan") or "")
    recorded = record.get("plan_impl_at_dispatch")
    if isinstance(recorded, (int, float)) and not isinstance(recorded, bool):
        recorded_value = float(recorded)
    else:
        recorded_value = None
    check: dict[str, Any] = {
        "plan": plan,
        "at_dispatch": recorded_value,
        "at_complete": None,
    }
    # A brief-only run names no plan section, so there is no plan impl to move
    # and nothing for this guard to read. The skip is named here rather than
    # left to the empty-plan branch so a reader of the row sees the run's
    # carrier as the reason, not an absent plan that might read as a defect. A
    # brief beside a plan section is plan work and its impl is expected to move.
    if str(node.get("brief") or "").strip() and not plan:
        check["verdict"] = "exempt"
        check["reason"] = "brief-names-no-plan"
        return check
    if role not in EXECUTABLE_SECTION_ROLES:
        check["verdict"] = "exempt"
        check["reason"] = f"role-not-enforced:{role or 'unknown'}"
        return check
    if str(failure_classification).strip().lower() in _IMPL_MOVE_EXEMPT_CLASSIFICATIONS:
        check["verdict"] = "exempt"
        check["reason"] = f"failure-classification:{failure_classification}"
        return check
    attempt_kind = str(record.get("attempt_kind") or "").strip().lower()
    if attempt_kind in _IMPL_MOVE_CORRECTIVE_ATTEMPT_KINDS:
        check["verdict"] = "exempt"
        check["reason"] = f"corrective-run:{attempt_kind}"
        return check
    # A dispatch may name the promoted run it repairs with ``--repairs``. The
    # movement that run produced belongs to the run being repaired, so the
    # same exemption the attempt-kind corrective forms carry applies, and the
    # repaired run is named so a reader can follow the chain.
    repaired_run = str(record.get("repairs") or "").strip()
    if repaired_run:
        check["verdict"] = "exempt"
        check["reason"] = f"corrective-run:repairs:{repaired_run}"
        return check

    if str(gate).strip().lower() != "passed":
        check["verdict"] = "exempt"
        check["reason"] = "gate-not-passing"
        return check
    if not plan:
        check["verdict"] = "exempt"
        check["reason"] = "node-names-no-plan"
        return check
    if not plan_state:
        check["verdict"] = "exempt"
        check["reason"] = "plan-unreadable"
        return check
    current = _plan_impl_from_state(plan_state)
    check["at_complete"] = current
    if recorded_value is None:
        # A run dispatched before this check existed carries no value to
        # compare; it is exempt rather than treated as a plan that never moved.
        check["verdict"] = "exempt"
        check["reason"] = "no-impl-recorded-at-dispatch"
        return check
    if current is None:
        check["verdict"] = "exempt"
        check["reason"] = "plan-records-no-impl"
        return check
    if current != recorded_value:
        check["verdict"] = "moved"
        return check
    # A section's impl moves when its declaration moves, and the declaration
    # moves at landing: the last open node of a section closes it, so its impl
    # moves as that landing is written rather than before the check reads. A
    # node that leaves siblings open cannot move impl either, and lands with the
    # section still implementable. Both therefore land without an override; a
    # section already declared done, or a plan run naming no section, is still
    # held to the movement this check exists to require.
    from reckon.crew.dispatching.measurement import (
        _section_declaration as _dispatch_section_declaration,
    )

    project = str(record.get("project") or "")
    declared = _dispatch_section_declaration(
        project,
        plan,
        repo=plan_repo,
        section=str(node.get("section") or record.get("section") or ""),
    )
    if declared == "implementable":
        check["verdict"] = "section-open"
        check["reason"] = "section-implementable"
        return check
    if str(no_impl_change).strip():
        check["verdict"] = "waived"
        check["reason"] = str(no_impl_change).strip()
        return check
    remaining = _plan_remaining_sections(plan_state)
    listed = ", ".join(remaining) if remaining else "(none declared)"
    from .recovery_classification import _promotion_command

    remedy = _promotion_command(run_id, record, ())
    if "crew complete" in remedy:
        remedy += " --no-impl-change REASON"
    raise CrewError(
        f"run {run_id!r} promotes a passing {role} run, but plan {plan!r} impl "
        f"did not move: {recorded_value:g} at dispatch and {current:g} at "
        f"completion. Sections still to land: {listed}. Advance the plan's impl "
        f"as the work lands. Inspect or complete the run with `{remedy}`; "
        f"--no-impl-change REASON records why it did not move on the ledger; if the "
        f"plan's impl is not this run's to move, state that reason"
    )


def _negative_control_log_text(
    log_path: str, *, manifest_path: str
) -> tuple[str | None, str]:
    """Read the red log a declaration names, resolving it against the manifest.

    A worker writes a path relative to the manifest it delivered, so a relative
    value is resolved there rather than against the promoting process's working
    directory, which would read as a missing file for every manifest on disk.
    """
    raw = str(log_path or "").strip()
    if not raw:
        return None, ""
    path = Path(raw).expanduser()
    if not path.is_absolute() and manifest_path:
        path = Path(manifest_path).expanduser().parent / path
    try:
        return path.read_text(encoding="utf-8"), str(path)
    except (OSError, UnicodeError):
        return None, str(path)


def _control_failure_ids(log_text: str) -> set[str]:
    """The failing tests a control log names, as canonical node ids.

    Only the ids the log enumerates are a fact: a runner's summary saying how
    many tests failed states that something did fail, not which test, and the
    comparison needs the identity rather than the tally. The log is read through
    the review module's format-aware reader, so both sides of the comparison are
    canonical and one log cannot be read two ways there and here: a pytest log
    yields its ``FAILED``/``ERROR`` node ids and a ctest log the entries of its
    failure block, keyed by test name. A log in neither format names nothing the
    reader can read, so the empty set is returned — the caller then adds no
    failure against the reference arm and refuses the control as one never shown
    to fail, which is the safe direction for a control whose text is unreadable.
    """
    ids = review_module.gate_log_failure_ids(log_text)
    return ids if ids is not None else set()


def _baseline_suite_failure_ids(manifest: Mapping[str, Any] | None) -> set[str] | None:
    """The failing tests the manifest records for the baseline, or ``None``.

    The baseline is the fallback arm a control is compared against when the
    manifest records no readable head arm. A manifest that recorded no
    ``baseline_suite`` at all observed nothing, so every failure its control
    names is one the baseline does not.

    An arm that is recorded but does not declare its run complete is a
    different fact: the run may have been interrupted, so the ids it lists are
    not the set it failed and the arm says nothing about what it passed.
    Completion is asked the way the head arm asks it — a literal ``True``,
    never a truthy stand-in — so an arm that omits ``completed`` or carries
    null is unreadable here, and ``None`` says so. Reading such an arm as
    complete would either trust the ids of a half-run or, read as an empty set,
    admit every control it was meant to refuse. ``None`` therefore decides no
    control: the caller falls through to the head arm when one is readable, and
    refuses when neither is.

    The ``failure_ids`` the arm lists are read the way the head reader reads
    them: a list of non-empty strings. An unreadable shape is unreadable here
    too, for the same reason the completion key is — a value read as a set of
    ids but that is not one says nothing. A ``failure_ids`` recorded as a JSON
    string would otherwise iterate as its characters and admit a control the
    same manifest in list form refuses, and a non-iterable value would raise
    out of the gate; both return ``None``.
    """
    observation = None if manifest is None else manifest.get("baseline_suite")
    if not isinstance(observation, Mapping):
        return set()
    if observation.get("completed") is not True:
        return None
    failure_ids = observation.get("failure_ids")
    if not isinstance(failure_ids, list) or any(
        not isinstance(test_id, str) or not test_id.strip() for test_id in failure_ids
    ):
        return None
    return {review_module.canonical_node_id(test_id.strip()) for test_id in failure_ids}


def _head_suite_failure_ids(manifest: Mapping[str, Any] | None) -> set[str] | None:
    """The failing tests the manifest records for the head arm, or ``None``.

    The head arm is the run's own after measurement: the same suite over the
    tree the change landed in. It is the arm a control has to be compared
    against, because it answers the question the control exists to ask — does
    the mutation redden a test the changed code passes? The baseline answers a
    different one. A node whose tests were written before the repair has every
    new case failing at the base by design, so a baseline comparison refuses
    exactly the sound controls that redden those cases.

    ``None`` means no readable head arm is recorded: an absent ``after_suite``,
    an observation that does not declare its run complete, or one whose
    ``failure_ids`` cannot be read as a list of ids says nothing about what the
    head arm passed. Reading such an arm as failing nothing would admit every
    control, so the caller falls back to the baseline comparison instead.

    Completion is asked the way the strict arm validator and the manifest report
    ask it — a literal ``True``, never a truthy stand-in — so an arm that omits
    the key or carries null is unreadable here and decides nothing.
    """
    observation = None if manifest is None else manifest.get("after_suite")
    if not isinstance(observation, Mapping):
        return None
    if observation.get("completed") is not True:
        return None
    failure_ids = observation.get("failure_ids")
    if not isinstance(failure_ids, list) or any(
        not isinstance(test_id, str) or not test_id.strip() for test_id in failure_ids
    ):
        return None
    return {review_module.canonical_node_id(test_id.strip()) for test_id in failure_ids}


def _require_declared_negative_control(
    run_id: str,
    record: Mapping[str, Any],
    *,
    gate: str,
    manifest: Mapping[str, Any] | None,
    manifest_path: str,
    waiver_reason: str = "",
    measure: bool = True,
) -> dict[str, Any]:
    """Refuse a passing gate on a check whose red log shows nothing break.

    A node whose write paths include a test file declares the mutation that
    check must fail against. The declaration is discharged at promotion by a
    manifest that carries the path to the log that mutation produced: the pair
    of logs is the positive and negative control of one measurement.

    The log is judged on two facts about the run it captured, not on how it is
    worded: the run failed, and the log names at least one failing test id the
    head arm does not fail. The failure is the runner's own record, so a
    terminal ``EXIT=<n>`` line is one way the log shows it and not the only one:
    a pytest ``FAILED <id>`` list beside its ``N failed`` summary shows the same
    fact when no capture line was appended. A log that records neither refuses.
    The head arm is the
    run's own after measurement, so a control that reddens a case written
    before the repair is admitted even though the baseline, taken over the
    unfixed tree, fails that case too; the baseline comparison decides only
    when the manifest records no readable head arm. An arm is readable only when
    it declares its run complete — a literal ``True``, never a truthy stand-in —
    so neither an ``after_suite`` nor a ``baseline_suite`` that omits the key or
    carries null decides anything, and when both are unreadable the control is
    refused rather than admitted against a comparison that was never made.
    Neither fact is inferred —
    a log with no exit record and a log naming no failing test id each state
    too little to admit the control, and a bare failing count is not
    evidence that either fact holds. Wording cannot carry either fact, so a
    declaration pasted into a log whose run exited zero is refused, and neither
    can a log whose run merely repeated the failures the compared arm already had.
    A landing that finds no log admitting the control runs the declared mutation
    itself; a dry run measures nothing, so it reports ``would-measure`` and names
    what the landing would do rather than starting that measurement.
    The declaration stays on the node record and on the verdict row beside the
    log path, so a person compares the two — the instrument for *is this the
    right mutation*, which no comparison of text can be. A declaration of
    ``none`` with its reason is an explicit escape rather than a silent one, so
    it is recorded on the row rather than refused.
    """

    check: dict[str, Any] = {"verdict": "exempt"}
    node = record.get("node") or {}
    if not isinstance(node, Mapping):
        check["reason"] = "node-writes-no-test-path"
        return check
    test_paths = sorted(
        str(path) for path in node.get("write_paths") or () if is_test_path(str(path))
    )
    if not test_paths:
        check["reason"] = "node-writes-no-test-path"
        return check
    check["test_paths"] = test_paths
    declaration = str(node.get(NEGATIVE_CONTROL_FIELD) or "").strip()
    if not declaration:
        # A run dispatched before this check existed carries no field to read;
        # it is exempt rather than treated as a node that declared nothing.
        check["verdict"] = "exempt"
        check["reason"] = "no-negative-control-declared"
        return check
    if str(gate).strip().lower() != "passed":
        check["verdict"] = "exempt"
        check["reason"] = "gate-not-passing"
        return check
    if negative_control_is_none(declaration):
        reason = negative_control_reason(declaration)
        if not reason:
            raise CrewError(
                f"run {run_id!r} declares its negative control as "
                f"{NEGATIVE_CONTROL_NONE!r} in the {NEGATIVE_CONTROL_FIELD} field "
                "without the reason it applies. A check that admits no applicable "
                f"mutation states so as `{NEGATIVE_CONTROL_NONE}: <reason>`, and "
                "the reason is what a later reader has to judge"
            )
        check["verdict"] = "none-recorded"
        check["declaration"] = declaration
        check["reason"] = reason
        return check

    check["declaration"] = declaration
    delivered = (
        "" if manifest is None else str(manifest.get("negative_control_log") or "")
    )
    check["log"] = delivered
    head_ids = _head_suite_failure_ids(manifest)
    baseline_ids = _baseline_suite_failure_ids(manifest)
    # The head arm decides the control whenever it is readable; the baseline is
    # the fallback only when it is not. ``None`` from either reader means the arm
    # is unreadable, so when both are unreadable nothing is left to compare
    # against and the control cannot be admitted on a comparison that was never
    # made: ``reference_ids`` stays ``None`` and the refusal below carries it.
    if head_ids is not None:
        reference_ids: set[str] | None = head_ids
    else:
        reference_ids = baseline_ids
    if baseline_ids is not None:
        check["baseline_failure_ids"] = sorted(baseline_ids)
    if head_ids is not None:
        check["head_failure_ids"] = sorted(head_ids)
    if reference_ids is None:
        check["comparison_arm"] = "none"
    elif head_ids is None:
        check["comparison_arm"] = "baseline_suite"
    else:
        check["comparison_arm"] = "after_suite"

    # The log the manifest names is read first and kept whenever it admits the
    # control. A run that named a lint log, kept only its exit line, or named
    # nothing at all kept the red log elsewhere in its own directory as often as
    # not, and the declaration is discharged by the run recorded rather than by
    # the field's spelling: a log beside the manifest that shows the mutation
    # failing is admitted, and the log used is written on the row.
    text = ""
    resolved = ""
    source = ""
    named_resolved = ""
    named_text: str | None = None
    if delivered:
        named_text, named_resolved = _negative_control_log_text(
            delivered, manifest_path=manifest_path
        )
        check["resolved_log"] = named_resolved
        if named_text is not None:
            # Kept so a refusal describes the log the manifest named even when
            # another log is the one admitted.
            text, resolved = named_text, named_resolved
    if named_text is not None and _control_log_added_failure_ids(
        named_text, reference_ids
    ):
        text, resolved, source = named_text, named_resolved, "manifest"
    else:
        beside = _run_directory_control_log(
            Path(manifest_path).expanduser().parent if manifest_path else None,
            reference_ids=reference_ids,
            skip=[Path(named_resolved)] if named_resolved else (),
        )
        if beside is not None:
            text, resolved = beside
            source = "run-directory"

    # With no log anywhere in the run's directory, the landing takes the
    # reading itself: the declared mutation is run over the tree the repair is
    # absent from, and its failures are the control the log would have carried.
    measured_observation: Mapping[str, Any] | None = None
    if not source and not measure:
        # A dry run evaluates guards and writes nothing; measuring the mutation
        # would start the same job a real promotion starts, which a dry run
        # promises not to do. The control is reported as one the landing would
        # measure rather than as one that failed.
        check["verdict"] = "would-measure"
        check["reason"] = (
            "the run kept no log that admits the control, so the landing would "
            "run the declared mutation itself; a dry run measures nothing"
        )
        return check
    if not source:
        measured = _measured_control(run_id, record, test_paths)
        if measured is not None and measured.get("unreadable"):
            check["control_measure_unreadable"] = str(measured.get("unreadable"))
        elif measured is not None:
            observation = measured.get("control_suite") or {}
            measured_observation = observation
            check["control_suite"] = dict(observation)
            if reference_ids is not None and review_module.failure_ids_covered(
                reference_ids, set(observation.get("failure_ids") or [])
            ):
                source = "landing-measure"
                resolved = str(observation.get("log_path") or "")
                try:
                    text = Path(resolved).read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    text = ""
    check["control_log_source"] = source or "none"
    if source:
        check["resolved_log"] = resolved

    if source == "landing-measure" and measured_observation is not None:
        recorded_exit = measured_observation.get("exit_status")
        run_failed = recorded_exit not in (None, 0)
        control_ids = {
            review_module.canonical_node_id(str(test_id).strip())
            for test_id in (measured_observation.get("failure_ids") or [])
            if str(test_id).strip()
        }
    else:
        recorded_exit = _recorded_exit_status(text)
        run_failed = _control_run_shows_a_failure(text, recorded_exit)
        control_ids = _control_failure_ids(text)
    added = (
        []
        if reference_ids is None
        else sorted(review_module.failure_ids_covered(reference_ids, control_ids))
    )
    check["control_exit_status"] = recorded_exit
    check["control_run_failed"] = run_failed
    check["control_failure_ids"] = sorted(control_ids)
    check["added_failure_ids"] = added
    # Both facts have to come from something only the run could have written: a
    # run that reports no failure in either its capture status or its runner's
    # own output says nothing about whether it failed, and one naming no failing
    # test id says nothing about what broke. Neither is inferred — a repeated
    # declaration beside either is exactly the shape the removed wording rule
    # could not tell from a measurement — so an unrecorded fact refuses the
    # declaration rather than admitting it.
    if not run_failed:
        if recorded_exit == 0:
            unexplained = "it records EXIT=0, so its run did not fail"
        else:
            unexplained = (
                "it records no EXIT status and its runner output reports no "
                "failure, so whether its run failed is unknown"
            )
    elif not control_ids:
        unexplained = "it names no failing test id, so what broke is unknown"
    elif reference_ids is None:
        unexplained = (
            "no readable comparison arm is recorded — neither after_suite nor "
            "baseline_suite declares the run complete — so it adds no failure "
            "against an arm the gate can read, and the failure it names "
            f"({', '.join(sorted(control_ids))}) is one nothing compares"
        )
    elif head_ids is not None and not added:
        unexplained = (
            "it adds no failure to the head arm's: every test it names "
            f"({', '.join(sorted(control_ids))}) is one the head arm also fails"
        )
    elif not added:
        unexplained = (
            "it adds no failure to the baseline's: every test it names "
            f"({', '.join(sorted(control_ids))}) is one the baseline already fails"
        )
    else:
        unexplained = ""
    if not source:
        # No log the run kept admits the control, so the refusal says what was
        # looked at — the named log and the run's own directory — rather than
        # only what a path holds: a run whose log lived beside its manifest is
        # refused here only when that directory holds no red log either.
        if not delivered:
            unexplained = (
                "its manifest names no negative_control_log, and no log in the "
                "run's own directory adds a failing test id to the comparison arm"
            )
        elif named_text is None:
            unexplained = (
                f"negative_control_log {delivered!r} cannot be read, and no log "
                "in the run's own directory adds a failing test id to the "
                "comparison arm"
            )
        else:
            unexplained = (
                f"the log at {named_resolved!r} shows no failed control run: "
                f"{unexplained}; no log in the run's own directory adds a failing "
                "test id to the comparison arm"
            )
        measured_problem = check.get("control_measure_unreadable")
        if measured_problem:
            unexplained = (
                f"{unexplained}; the landing could not measure the mutation "
                f"itself either: {measured_problem}"
            )
        elif measured_observation is not None:
            unexplained = (
                f"{unexplained}; the landing ran the declared mutation itself and "
                "it failed no test the comparison arm passes"
            )
    if unexplained:
        refusal = (
            f"run {run_id!r} declares the mutation {declaration!r} but no log of "
            f"that run shows it failing: {unexplained}. A control "
            "is admitted on its facts alone — a non-zero exit record and at least "
            "one failing test id the head arm does not fail, falling back to the "
            "baseline's failing ids only when the manifest records no readable "
            "head arm, an arm being readable only when it declares its run "
            "complete — and neither fact is "
            "inferred from the log's wording or from a bare failing count. Re-run "
            "the declared mutation and keep the log it produced, with the "
            "capture's EXIT=<n> record and the runner's own list of which tests "
            "failed, or use --waive-negative-control REASON to record why the "
            "control may be accepted without it"
        )
        if waiver_reason:
            check["verdict"] = "waived"
            check["reason"] = waiver_reason
            return check
        raise CrewError(refusal)
    check["verdict"] = "matched"
    return check


def _refuse_commits_for_a_shadow(
    run_id: str, record: Mapping[str, Any], commits: Sequence[str]
) -> None:
    """Refuse a shadow run presenting commits: its evidence is a patch, not code."""
    if _is_shadow(record) and any(str(sha).strip() for sha in commits):
        raise CrewError(
            f"shadow run {run_id!r} is commitless evidence; --commit is refused"
        )


def _landing_scope_products(
    run_id: str,
    record: Mapping[str, Any],
    *,
    shadow: bool,
    node: Mapping[str, Any],
    commits: Sequence[str],
    accepted_paths: Mapping[str, str] | None,
) -> dict[str, Any]:
    """The scope facts a landing row records, refusing an out-of-role commit.

    A verifier may read the repository it grades but writes only its manifest,
    report and logs, so a cited commit that changes repository paths under a
    non-writing role is refused here rather than recorded as the verifier's
    work. A shadow asserts no code, so its scope is its patch. Everything the
    row carries is returned rather than recomputed, so the refusal and the row
    it would have written cannot disagree. The tree the scope is measured in is
    the run's own, resolved through :func:`_tree_for_measurement`: a patch or a
    citation belongs to the run's tree, never to the directory the promotion
    happens to run in.
    """
    if shadow:
        artifact = _write_shadow_patch(record)
        return {
            "shadow_patch": str(artifact),
            "changed_lines": _shadow_patch_stat(
                artifact, cwd=_tree_for_measurement(record, run_id)
            ),
            "scope_acceptances": [],
        }
    if not commits:
        return {"shadow_patch": "", "changed_lines": None, "scope_acceptances": []}
    tree = _tree_for_measurement(record, run_id)
    from reckon.crew.promotion_evidence import _merge_repair_scope
    from reckon.crew.promotion_scope import _descendant_commit

    head = _descendant_commit(tree, commits)
    cumulative = _merge_repair_scope(record, tree=tree, head=head)
    if cumulative is None:
        cumulative = _committed_scope(cwd=tree, commits=commits, run_id=run_id)
    acceptances: list[dict[str, str]] = []
    if cumulative.changed_lines.get("available", True):
        if (
            not role_may_write_repository_paths(str(record.get("role") or ""))
            and cumulative.paths
        ):
            raise CrewError(
                f"run {run_id!r} has role 'test', but its cited commit "
                "changes repository paths: "
                + ", ".join(cumulative.paths)
                + ". A verifier may read the repository it grades, but "
                "writes only its manifest, report, and logs outside the "
                "repository; dispatch an implement node for source edits"
            )
        declared = node.get("write_paths") or ()
        before_acceptance = record.get("accepted_scope_before_widening")
        if before_acceptance is not None:
            # The claim has already moved, but the reason must answer for the
            # path that was outside the scope when the coordinator accepted it.
            if not isinstance(before_acceptance, list) or not set(
                before_acceptance
            ).issubset(set(declared)):
                raise CrewError(
                    f"run {run_id!r} records an invalid claim before accepted paths"
                )
            declared = before_acceptance
        # The declaration is a hint: only a path whose class a merge cannot
        # reconcile needs a coordinator's acceptance, so a companion source file
        # beside the declared one lands on its own. The audit's own predicate is
        # asked for the path-and-kind pairs, so a promotion refusal names the
        # same kind the write-time audit names rather than deciding it apart.
        needed = _declaration_needed_paths(
            _outside_declared_scope(
                _scope_paths_at_head(
                    record, tree=tree, head=head, paths=cumulative.paths
                ),
                declared,
                record=record,
                tree=tree,
            ),
            record=record,
            tree=tree,
        )
        if needed:
            acceptances = _accepted_scope_exceptions(
                run_id,
                needed,
                accepted_paths,
                record=record,
                tree=tree,
                commits=commits,
            )
    return {
        "shadow_patch": "",
        "changed_lines": cumulative.changed_lines,
        "scope_acceptances": acceptances,
    }


def _landing_preconditions(
    run_id: str,
    record: Mapping[str, Any],
    *,
    checkout: Path | None,
    ledger_root: str | Path | None,
    commits: Sequence[str],
    gate: str,
    failure_classification: str,
    no_impl_change: str,
    plan_link: str,
    unplanned_reason: str,
    boundary_waiver: str,
    negative_control_waiver: str | None,
    accepted_paths: Mapping[str, str] | None,
    gate_check: Mapping[str, Any] | None,
    require_gate_check: bool,
    measure: bool = True,
) -> dict[str, Any]:
    """Judge every precondition the landing checks, refusing once with all.

    The checks are independent of one another — each reads the record, the
    run's tree or its plan — so a promotion failing several reports them
    together rather than one per call, in the order the landing path checks
    them today. The one dependency is the citations: the changed-scope and
    role checks diff the commits a promotion presents, so a citation that does
    not resolve leaves them unjudged and they run only once it does. A run
    whose row is already in the ledger re-promotes through the already-promoted
    path, which checks none of this, so the probe below returns before any of
    them run.
    """
    project = str(record.get("project") or "")
    node = record.get("node") or {}
    shadow = _is_shadow(record)
    from reckon.crew.open_run_index import row_for_run

    existing = row_for_run(project, run_id, ledger_root)
    if existing is not None:
        return {"already_landed": True}

    refusals: list[BaseException] = []

    def attempt(check: Callable[[], Any]) -> tuple[bool, Any]:
        try:
            return True, check()
        except (CrewError, ledger.LedgerError) as refusal:
            refusals.append(refusal)
            return False, None

    attempt(lambda: _require_committable_checkout(checkout, run_id))

    commit_list = list(_presented_commits_without_a_declaration(record, commits))
    shadow_ok, _ = attempt(
        lambda: _refuse_commits_for_a_shadow(run_id, record, commit_list)
    )
    resolved_ok = True
    resolved: Sequence[str] = []
    if commit_list:
        resolved_ok, resolved = attempt(
            lambda: _resolve_commits(
                cwd=_tree_for_measurement(record, run_id),
                revisions=commit_list,
                run_id=run_id,
            )
        )
    if not resolved_ok:
        # The changed-scope and role checks diff the cited commits, so an
        # unresolvable citation leaves them unjudged: this pair stays
        # sequential, after the citation itself is judged.
        commit_list = []
        resolved = []
    elif resolved:
        # The row records the canonical revisions the citations resolved to —
        # an abbreviated sha or a tag is admitted as a citation, never as the
        # value a later reader resolves again.
        commit_list = [str(canonical) for canonical in resolved]

    scope_products: dict[str, Any] = {
        "shadow_patch": "",
        "changed_lines": None,
        "scope_acceptances": [],
    }
    if shadow_ok and resolved_ok:
        _ok, measured = attempt(
            lambda: _landing_scope_products(
                run_id,
                record,
                shadow=shadow,
                node=node,
                commits=tuple(resolved),
                accepted_paths=accepted_paths,
            )
        )
        if measured:
            scope_products = measured

    _ok, boundary_waived = attempt(
        lambda: _require_repository_tree_boundary(
            run_id, record, waiver_reason=boundary_waiver
        )
    )
    plan_state = _plan_state_for_run(record, fallback_root=ledger_root)
    plan_repo = _plan_root_for_run(record, fallback_root=ledger_root)
    _ok, brief_owner = attempt(
        lambda: _require_brief_owner(
            run_id, record, plan_link=plan_link, unplanned_reason=unplanned_reason
        )
    )
    _ok, impl_move = attempt(
        lambda: _require_impl_moved(
            run_id,
            record,
            gate=gate,
            failure_classification=failure_classification,
            no_impl_change=no_impl_change,
            plan_state=plan_state,
            plan_repo=plan_repo,
        )
    )
    attempt(lambda: _require_no_undisposed_blocking_figure_finding(run_id, record))

    attempt(lambda: _await_review_manifest(run_id, record))

    manifest_path = str(record.get("manifest_path") or "")
    manifest_text: str | None = None
    manifest: Mapping[str, Any] | None = None
    if manifest_path:
        try:
            manifest_path_text = Path(manifest_path).read_text(encoding="utf-8")
        except OSError:
            manifest_text = None
        else:
            manifest_text = manifest_path_text
    if manifest_text is not None:
        try:
            manifest = parse_manifest(manifest_text)
        except (KeyError, ValueError, OSError):
            manifest = None
    waiver_reason = (
        "" if negative_control_waiver is None else str(negative_control_waiver).strip()
    )

    def _negative_control_check() -> dict[str, Any]:
        if negative_control_waiver is not None and not waiver_reason:
            raise CrewError("--waive-negative-control requires a non-empty reason")
        control = _require_declared_negative_control(
            run_id,
            record,
            gate=gate,
            manifest=manifest,
            manifest_path=manifest_path,
            waiver_reason=waiver_reason,
            measure=measure,
        )
        if negative_control_waiver is not None and control["verdict"] != "waived":
            raise CrewError(
                f"run {run_id!r} has no negative-control match refusal for "
                f"--waive-negative-control {waiver_reason!r} to waive"
            )
        return control

    _ok, negative_control = attempt(_negative_control_check)
    attempt(
        lambda: _require_gate_check_precondition(
            gate_check, gate=gate, require_gate_check=require_gate_check
        )
    )

    if refusals:
        if len(refusals) == 1:
            raise refusals[0]
        raise _PromotionRefusalError(refusals)

    return {
        "already_landed": False,
        "commits": commit_list,
        "shadow_patch": scope_products["shadow_patch"],
        "changed_lines": scope_products["changed_lines"],
        "scope_acceptances": scope_products["scope_acceptances"],
        "boundary_waived": boundary_waived,
        "brief_owner": brief_owner,
        "impl_move": impl_move,
        "manifest": manifest,
        "manifest_text": manifest_text,
        "negative_control": negative_control,
    }


def _staging_review_record_by_run(
    project: str, run_id: str, record: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """The staged review record a review run delivered, found by its own id.

    A plan review is stored by the plan-review store rather than as a scored run
    review, so the run-store lookup the run-review path uses does not find it.
    Both kinds name the review run that produced them, which is the one stable
    key they share, so the lookup is served by the review store's own index for
    that key rather than by walking the project directory — a whole-store pass
    per promotion is the cost the index removes.

    A plan review's record is keyed by the composed review run id its report
    directory carries, which is not the id of the crew run that produced it, so
    the index lookup by the promoting run's id finds nothing for a plan review.
    Its delivered report names the promoting run, and is the join between them,
    so the run's own record resolves the report and the record it delivered.

    A code review's record is keyed by the neighbourhood it read rather than by
    any run id, so the index lookup finds nothing for it either. Its delivery is
    stored here and returns no payload: a code review names neither a plan nor a
    reviewed run, so it is not committed to the staging-to-committed tree.
    """
    if record is not None and _code_review_key_for_promoting_run(record):
        _store_code_review_for_promoting_run(project, record)
        return None
    node_id = str(((record or {}).get("node") or {}).get("id") or "")
    if node_id.startswith(plan_review.PORTFOLIO_NODE_PREFIX):
        key = node_id.removeprefix(plan_review.PORTFOLIO_NODE_PREFIX)
        for sidecar in plan_review.delivered_portfolio_reviews(project):
            if sidecar.get("scope_key") == key:
                if not sidecar.get("stored"):
                    plan_review._store_deliveries([sidecar])
                break
        return None
    found = review_module.record_for_review_run(project, run_id)
    if found is not None:
        return found[1]
    if record is None:
        return None
    if _code_review_key_for_promoting_run(record):
        _store_code_review_for_promoting_run(project, record)
        return None
    return _plan_review_record_for_promoting_run(project, run_id, record)


def _code_review_key_for_promoting_run(record: Mapping[str, Any]) -> str:
    """The neighbourhood key a promoting run's code review read, or ``""``.

    A code review's node id carries the store's own ``review-code-`` prefix, and
    the neighbourhood key is the suffix after it. The promoting run's id carries
    the same key, so either resolves it; the node id is read because it is the
    identity the dispatch minted. A run that is not a code review yields the
    empty string, so a caller can tell a code review from a plan review or a run
    review without a second lookup.
    """
    from reckon.crew import review_dispositions

    node_id = str((record.get("node") or {}).get("id") or "")
    if not node_id.startswith(plan_review.CODE_REVIEW_NODE_PREFIX):
        return ""
    return review_dispositions.code_review_identity(node_id)


def _store_code_review_for_promoting_run(
    project: str, record: Mapping[str, Any]
) -> None:
    """Store the code review a promoting run delivered, in the staging store.

    A code review is keyed by the neighbourhood it read rather than by the run
    that composed it: the composed run id and the promoting run id differ, so
    the store index lookup by the promoting run's id finds nothing. Both ids
    carry the neighbourhood key, and the delivered report directory carries a
    ``code-review.json`` sidecar naming that key, so the delivery is the join
    between the promoting run and the record it delivered.

    Nothing is returned to commit. A code review names neither a plan nor a
    reviewed run, so ``store_committed_review`` refuses it and a landing that
    carried one would roll back. It stays in the staging store, where the
    findings view and ``crew dispose`` read it and where a plan build already
    stores it. The delivery is stored through the refusal-recording loop the
    plan-review path uses, so a delivery the store refuses records its reason on
    its own sidecar and promotion proceeds with nothing committed for it. A
    delivery already stored, or one with no matching report directory, is left
    alone.
    """
    key = _code_review_key_for_promoting_run(record)
    if not key:
        return
    matched: Mapping[str, Any] | None = None
    for sidecar in plan_review.delivered_code_reviews(project):
        if str(sidecar.get("neighbourhood_key") or "") != key:
            continue
        matched = sidecar
        break
    if matched is None or matched.get("stored"):
        return
    plan_review._store_deliveries([matched])


def _plan_review_record_for_promoting_run(
    project: str, run_id: str, record: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The plan-review record whose delivered report names the promoting run.

    A plan review's record is keyed by the composed review run id its report
    directory carries, which differs from the crew run that produced it, so a
    lookup by the promoting run's own id finds nothing. The report's
    ``dispatch.json`` names that crew run, so the delivered report is the join
    between the promoting run and the record it delivered — resolved by
    :func:`_delivered_plan_review_for_run`, the one owner of that join. Its
    report directory is resolved from the plan the run's node names, and its
    report is stored first when no stored record carries its id yet — a plan
    build runs the same step, so the record is reachable from the staging store
    as well as from the commit. A run whose node names no plan, or a plan with
    no delivered report naming the run, yields nothing.
    """
    from reckon.crew import recovery

    node_id = str((record.get("node") or {}).get("id") or "")
    prefix = recovery.PLAN_REVIEW_NODE_PREFIX
    if not node_id.startswith(prefix):
        return None
    plan_slug = _plan_review_plan_slug(node_id, prefix)
    if not plan_slug:
        return None
    matched = _delivered_plan_review_for_run(project, plan_slug, run_id)
    if matched is None:
        return None
    if not matched.get("stored"):
        # Store through the refusal-recording reader, so a delivery the store
        # refuses — a composed-but-undelivered report carrying no RUBRIC or
        # FINDING line — records its reason on the sidecar and leaves promotion
        # running with nothing committed for that round, rather than aborting
        # the landing with an unhandled exception.
        plan_review.store_delivered_reviews(project, plan_slug)
    found = review_module.record_for_review_run(
        project, str(matched.get("review_run_id") or "")
    )
    return found[1] if found is not None else None


def _composed_plan_review_directory(
    project: str, plan_slug: str, record: Mapping[str, Any]
) -> tuple[Path | None, str]:
    """The composed report directory the run's write paths name, and its run id.

    A plan review's write paths name the report directory it was composed, which
    is the identity it keeps whether or not the directory's ``dispatch.json``
    names the run that launched it. A path naming a file inside a directory
    under the report root resolves to that directory, so either spelling of the
    grant is read. The second element is the run the directory's own sidecar
    names, empty when it names none. A run whose write paths name no directory
    under the plan's report root yields ``None``.
    """
    root = plan_review._plan_review_report_root(project, plan_slug)
    for declared in (record.get("node") or {}).get("write_paths") or ():
        candidate = Path(str(declared))
        directory = (
            candidate
            if candidate.parent == root
            else candidate.parent
            if candidate.parent.parent == root
            else None
        )
        if directory is None or not directory.name:
            continue
        return directory, review_module._plan_review_crew_run_id(
            project, plan_slug, directory.name
        )
    return None, ""


def _delivered_report_in(
    directory: Path, project: str, plan_slug: str
) -> dict[str, Any] | None:
    """The delivered report under ``directory``, and whether the store holds it.

    The store joins a delivery by the directory it was written from rather than
    by the run that launched it, so a report whose ``dispatch.json`` names no
    run is still stored — by the plan build's pass — under the directory's own
    name. Reading the delivery back here is what stops a receipt reporting a
    review as unstored when the store already holds it.
    """
    for sidecar in plan_review.delivered_reports(project, plan_slug):
        if Path(str(sidecar.get("report_path") or "")).parent == directory:
            return sidecar
    return None


def _plan_review_store_outcome(
    project: str, run_id: str, record: Mapping[str, Any]
) -> dict[str, Any] | None:
    """What the plan-review store did with a promoting plan review's report.

    A plan review's promotion reaches the store through
    :func:`_plan_review_record_for_promoting_run`, and the store records its
    outcome on the delivery it read: ``stored`` once a record carries the
    delivery's id, ``store_error`` with the reason when it refused. The outcome
    is read back off that delivery, so the receipt reports what the store wrote
    rather than a second inference over the same files.

    A run that is not a plan review yields ``None``, so its receipt carries no
    such field. A promoting plan review whose composed report names no run —
    where promotion finds no delivery to join at all — is read back from the
    store by its composed directory before anything is said about it: a plan
    build stores a delivery under the directory it was written from, so such a
    review may be stored with no run to join. Only when no stored record
    carries it does the receipt name the composed directory and the run id it
    fails to name.
    """
    from reckon.crew import recovery

    node_id = str((record.get("node") or {}).get("id") or "")
    prefix = recovery.PLAN_REVIEW_NODE_PREFIX
    if not node_id.startswith(prefix):
        return None
    plan_slug = _plan_review_plan_slug(node_id, prefix)
    if not plan_slug:
        return None
    delivery = _delivered_plan_review_for_run(project, plan_slug, run_id)
    if delivery is not None:
        if delivery.get("stored"):
            return {"status": "written"}
        reason = str(delivery.get("store_error") or "").strip()
        if not reason:
            reason = (
                f"the delivered report {delivery.get('report_path')} carries no "
                "record in the plan-review store, and the store recorded no "
                "refusal for it"
            )
        return {"status": "failed", "error": reason}
    directory, named = _composed_plan_review_directory(project, plan_slug, record)
    if directory is None:
        return {
            "status": "failed",
            "error": (
                "the plan review's write paths name no composed report directory "
                f"under {plan_review._plan_review_report_root(project, plan_slug)}, "
                "so promotion never reached the plan-review store"
            ),
        }
    stored = _delivered_report_in(directory, project, plan_slug)
    if stored is not None and stored.get("stored"):
        return {"status": "written"}
    if not named:
        error = (
            f"the composed report directory {directory} names no run id, so "
            f"promotion could not join it to run {run_id!r} and no stored "
            "record carries the review"
        )
    elif named != run_id:
        error = (
            f"the composed report directory {directory} names run {named!r} "
            f"rather than run {run_id!r}, so the review was not stored"
        )
    else:
        error = (
            f"the composed report directory {directory} names run {run_id!r} "
            "but carries no delivered report, so there was no review to store"
        )
    return {
        "status": "failed",
        "error": error,
        "composed_directory": str(directory),
    }


def _misdelivered_plan_review_directories(
    project: str, run_id: str, record: Mapping[str, Any]
) -> tuple[Path, Path] | None:
    """The assigned and misdelivered report directories of an off-path delivery.

    A plan-review run is composed a report directory whose ``dispatch.json``
    names the crew run that runs it, and the run is told to write ``report.md``
    there. A run that writes it into a directory named for its own id instead
    leaves the composed directory holding its dispatch and sidecar but no
    report, so the delivery sits beside no sidecar and is read by neither
    promotion nor the store — the review is lost silently.

    Returns ``(assigned, misdelivered)`` when both conditions hold: the composed
    directory naming the run exists and carries no report, and a sibling
    directory under the same report root, named for the run's own id, carries
    one. Every other case yields ``None`` — a delivered report, a run that
    delivered no report anywhere, a run whose composed directory cannot be
    found, and any run that is not a plan review — so those promote as before.
    The composed directory is found by the same ``dispatch.json`` join the
    record lookup uses, applied across the plan's whole report root rather than
    to the delivered subset.
    """
    from reckon.crew import recovery

    node_id = str((record.get("node") or {}).get("id") or "")
    prefix = recovery.PLAN_REVIEW_NODE_PREFIX
    if not node_id.startswith(prefix):
        return None
    plan_slug = _plan_review_plan_slug(node_id, prefix)
    if not plan_slug:
        return None
    root = plan_review._plan_review_report_root(project, plan_slug)
    if not root.is_dir():
        return None
    assigned: Path | None = None
    for directory in sorted(root.iterdir()):
        if not directory.is_dir():
            continue
        if (
            review_module._plan_review_crew_run_id(project, plan_slug, directory.name)
            == run_id
        ):
            assigned = directory
            break
    if assigned is None:
        return None
    if (assigned / plan_review._REVIEW_REPORT_NAME).is_file():
        return None
    misdelivered = root / run_id
    if not (misdelivered / plan_review._REVIEW_REPORT_NAME).is_file():
        return None
    return assigned, misdelivered


def _require_plan_review_delivered_in_its_directory(
    project: str, run_id: str, record: Mapping[str, Any]
) -> None:
    """Refuse a plan review that wrote its report outside its assigned directory.

    The composed directory is where a plan-review run is told to write
    ``report.md``; a report delivered anywhere else is lost, because the store
    and promotion both join the delivery through the composed directory's
    sidecar. The refusal names both directories so the coordinator moves the
    report into place and promotes again.
    """
    directories = _misdelivered_plan_review_directories(project, run_id, record)
    if directories is None:
        return
    assigned, misdelivered = directories
    raise CrewError(
        f"plan-review run {run_id} was assigned the report directory {assigned} "
        f"but delivered its report.md into {misdelivered}, a directory named for "
        "the run itself, so the review sits beside no sidecar and cannot be "
        f"stored; move {misdelivered / plan_review._REVIEW_REPORT_NAME} into "
        f"{assigned} and promote again"
    )


def _committed_review_rounds(
    project: str, reviewed_run_id: str, root: str | Path | None
) -> tuple[set[str], set[str]]:
    """The review ids and reviewed heads already committed for a reviewed run.

    A promotion commits every staged round of the subject, so a later promotion
    of the same subject meets rounds it has already landed. The committed files
    are the record of that: each carries the review run id it was filed under —
    the named id of the run that produced it, or the derived legacy id of an
    unnamed round — and the reviewed head it read. Both are returned so a staged
    round already present is recognised whatever id it was filed under and is
    not written again, which is what keeps a disposition or an answer recorded
    on its committed copy from being overwritten by the staging bytes. A project
    with no committed tree, or a reviewed run with no committed directory, has
    nothing committed and returns two empty sets.
    """
    ids: set[str] = set()
    heads: set[str] = set()
    committed_root = review_module.committed_review_root(project, root=root)
    if committed_root is None:
        return ids, heads
    directory = (
        Path(committed_root) / review_module.COMMITTED_RUN_DIRNAME / reviewed_run_id
    )
    if not directory.is_dir():
        return ids, heads
    for path in directory.glob("*.json"):
        ids.add(path.stem)
        stored = _read_json_object(path)
        if stored is None:
            continue
        _, _, head_carried, head_sha = review_module.carried_revision_pair(stored)
        if head_carried and head_sha:
            heads.add(head_sha.strip().lower())
    return ids, heads


def _delivered_review_payloads_for_commit(
    record: Mapping[str, Any],
    project: str,
    run_id: str,
    *,
    root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Every stored review record a promoting review run should commit.

    A review run's deliverable is the record it stored beside the subject it
    read, and that record is one round of that subject's review: the run makes
    no repository commit of its own, so landing it is the moment the round can
    be landed. A subject reviewed more than once — a first review, then a
    repair round and its re-review at a new head — leaves one round per head in
    the host staging store, and every one of them is the subject's review. So
    the promotion commits every stored round of the subject, across all heads
    and all review run ids, not only the round this run selected for the head
    it promotes; the earlier rounds would otherwise survive only in the staging
    store and nowhere that travels with the plan and the ledger.

    The subject is resolved from the run's node id (a plan review reviews a
    plan and names no reviewed run), and its rounds are enumerated from the
    staging store. The round this run delivered is included whether or not the
    store index already lists it, so a record filed off the run's own path is
    still committed. A plan review, whose subject is a plan, contributes the
    single round this run produced. A run that is not a review contributes
    nothing and lands as before. Rounds are deduplicated by review run id, the
    key the committed file is filed under, so the delivered round and the same
    round read from the index commit once.

    The round this run delivered is filed under the promoting run's id. A
    record a reviewer wrote by hand can lose its own ``review_run_id``, and
    since the promoting run is exactly the run that produced that round its id
    is the correct key: refusing would abandon the round the run was minted to
    deliver, and filing it under the reviewed run would collide across two
    review runs of one subject. A round the index returns that is neither this
    run's own delivered round nor carries a review run id of its own is keyed by
    the derived legacy id of its own bytes, the same derivation the host importer
    uses, and marked ``review_run_id_source: derived`` — so every round of the
    subject lands rather than surviving only in the staging store.

    The committed tree a round is compared against is the caller's ``root`` —
    the same root the landing writes into — so the already-committed skip and
    the write agree on one tree even when that root differs from the run's own
    repository; a caller that names no root falls back to the record's repo.

    Two staged rounds are the same round and are not filed twice. A reviewer
    writes its one record to both of the paths its dispatch grants, so the same
    bytes sit at the delivered path and at a sibling; a staged record whose
    bytes equal the delivered record's is not filed again. And a staged round
    the committed tree already holds for the subject — under the named id of
    the run that produced it, or under the derived legacy id of its bytes — is
    not written again, so a disposition or an answer recorded on its committed
    copy survives the promotion rather than being rewritten from the staging
    bytes. A staged round not yet committed is committed as before, under its
    derived legacy id.

    The store refuses a record it cannot key or time; this function does not
    filter such a record out, because the refusal must reach the caller as a
    rolled-back landing rather than as a silently dropped round.
    """
    from reckon.crew import recovery
    from reckon.crew.recovery_review_delivery import _with_derived_total

    if not recovery._is_review_run(record):
        return []
    payloads: list[dict[str, Any]] = []
    seen: set[str] = set()

    def include(payload: Mapping[str, Any] | None) -> None:
        if not payload:
            return
        payload = _with_derived_total(payload)
        key = str(payload.get("review_run_id") or "").strip()
        if key:
            if key in seen:
                return
            seen.add(key)
        payloads.append(dict(payload))

    delivered = recovery._delivered_review_record(
        record, str(record.get("project") or "")
    )
    delivered_path = delivered[1] if delivered is not None else None
    delivered_bytes: bytes | None = None
    if delivered_path is not None:
        delivered_payload = _read_json_object(delivered_path)
        if (
            delivered_payload
            and not str(delivered_payload.get("review_run_id") or "").strip()
        ):
            delivered_payload = {**delivered_payload, "review_run_id": run_id}
        include(delivered_payload)
        try:
            delivered_bytes = Path(delivered_path).read_bytes()
        except OSError:
            delivered_bytes = None
    reviewed_run_id = recovery._resolved_reviewed_run_id(record, project)
    # The rounds are read from the same tree the caller will write them into,
    # so the already-committed skip sees what the landing has already stored.
    # A caller that names no root falls back to the run's own repository.
    rounds_root = root if root is not None else record.get("repo")
    committed_ids, committed_heads = (
        _committed_review_rounds(project, reviewed_run_id, rounds_root)
        if reviewed_run_id
        else (set(), set())
    )
    if reviewed_run_id:
        for path, stored in review_module.stored_records_for_run(
            project, reviewed_run_id
        ):
            staged_path = Path(path)
            if delivered_path is not None and staged_path == Path(delivered_path):
                continue
            # The reviewer wrote one record to both granted paths, so the same
            # bytes sit at the delivered path and at a sibling. A staged record
            # whose bytes equal the delivered record's is that same round and is
            # not filed again; without this the one round itself is filed twice.
            if delivered_bytes is not None:
                try:
                    if staged_path.read_bytes() == delivered_bytes:
                        continue
                except OSError:
                    pass
            # A round the committed tree already holds for this subject — under
            # the named id of the run that produced it, or under the derived
            # legacy id of its bytes — is not written again, so a disposition or
            # an answer recorded on its committed copy survives the promotion
            # rather than being rewritten from the staging bytes.
            _, _, head_carried, head_sha = review_module.carried_revision_pair(stored)
            if (
                head_carried
                and head_sha
                and head_sha.strip().lower() in committed_heads
            ):
                continue
            named_id = str(stored.get("review_run_id") or "").strip()
            if named_id:
                if named_id in committed_ids:
                    continue
                include(stored)
                continue
            # The round carries no review run id of its own, so it cannot be
            # keyed by one. Its bytes key it stably instead: file it under the
            # derived legacy id — the same derivation the host importer uses —
            # so the round is committed rather than surviving only in the staging
            # store. A round already committed under that id is skipped.
            derived_id = review_module.derived_legacy_review_run_id(
                staged_path.read_bytes()
            )
            if derived_id in committed_ids:
                continue
            include(
                {
                    **stored,
                    "review_run_id": derived_id,
                    "review_run_id_source": "derived",
                }
            )
    if not payloads:
        # A plan review names no reviewed run and its own round was not found
        # through the delivered lookup, so the store index for the review run
        # id is the remaining way to reach it.
        include(_staging_review_record_by_run(project, run_id, record))
    return payloads


from reckon.crew.promotion_evidence import (
    _committed_scope,
    _control_log_added_failure_ids,
    _control_run_shows_a_failure,
    _manifest_text,
    _measured_control,
    _presented_commits_without_a_declaration,
    _recorded_exit_status,
    _run_directory_control_log,
    _scope_paths_at_head,
)
from reckon.crew.promotion_records import (
    _read_json_object,
    _release_terminal_manifest,
)
from reckon.crew.promotion_release import (
    _record_tree,
    _tree_for_measurement,
)
from reckon.crew.promotion_scope import (
    _accepted_scope_exceptions,
    _changed_paths_declare_no_paths,
    _changed_paths_inside_repository,
    _declaration_needed_paths,
    _declared_manifest_commits,
    _is_shadow,
    _outside_declared_scope,
    _require_committable_checkout,
    _require_repository_tree_boundary,
    _resolve_commits,
    _run_streams,
    _shadow_patch_stat,
    _write_shadow_patch,
)
