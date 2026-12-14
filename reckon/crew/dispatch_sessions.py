# ruff: noqa: I001, UP035
from __future__ import annotations
import json
import signal
import socket
import subprocess
from pathlib import (
    Path,
)
from typing import (
    Any,
    Iterable,
    Mapping,
    Sequence,
)
from reckon import (
    _backends,
    flight,
)
from reckon.crew import lane_login_watch
from reckon.crew.node import (
    _TERMINAL_RUN_PHASES,
    CompetenceLimit,
    CrewError,
    TaskNode,
    member_in_flight_verdict,
)
from reckon.crew.prompts import (
    time_fence_statement,
)
from reckon.crew.recovery import (
    PLAN_REVIEW_NODE_PREFIX,
    REVIEW_NODE_PREFIX,
    _pointer_role,
    _resolve_commit,
    resume_window_refusal,
)
from reckon.crew.repair import (
    round_node_source,
)
from reckon.crew.routing import (
    _agent_configuration,
    _budget_verdict,
    _competence_verdict,
    _processes_holding,
    _run_process_pids,
    _signal_process_group,
    resolve_dispatch_authority,
    resolve_dispatch_ledger_root,
    resolved_grace_multiple,
    signal_worker,
)
from reckon.crew.runs import (
    _manifest_freshness,
    _manifest_mtime_ns,
    _mutate_pointer,
    _process_start_time,
    _utc_now,
    capture_run_session,
    dispatch_field,
    node_definition,
    process_alive,
    read_pointer,
    record_process_alive,
    resolve_run_path,
    run_dir,
    unmergeable_patterns,
)
from reckon.crew.worker_behaviour import IMPLEMENT_ROLE


def _shadow_mask_paths(
    lineage: Mapping[str, Any] | None, primary: Mapping[str, Any] | None, project: str
) -> tuple[str, ...]:
    """The primary's readable surfaces a shadow launch must not see.

    A shadow is re-run at its primary's base so the two arms can be compared,
    which is only meaningful when the shadow never read the primary's records:
    its run directory, its review record files and its worktree hold its
    reasoning and its numbers rather than its landed code. The surfaces are
    resolved through ``promotion_scope._primary_read_surfaces``, the same
    function the contamination scan reads them from, so the launch fence and
    the scan cannot disagree about what a shadow could have read. The empty
    tuple is returned for a run whose lineage is not a shadow, or when the
    primary's row is not in hand — there is then nothing to mask.
    """
    if not (isinstance(lineage, Mapping) and lineage.get("kind") == "shadow"):
        return ()
    if not isinstance(primary, Mapping) or not project:
        return ()
    from reckon.crew.promotion_scope import _primary_read_surfaces

    run_directory, review_records, worktree = _primary_read_surfaces(primary, project)
    return tuple(path for path in (run_directory, worktree, *review_records) if path)


def _shadow_primary_row(
    lineage: Mapping[str, Any] | None, record: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    """The committed ledger row a shadow's lineage names, or ``None``.

    A shadow is dispatched against a promoted primary, so its row is in the
    ledger the run records into, and the line the launch resolver reads is the
    one ``_shadow_stream_contamination`` reads at promotion: the lineage's
    ``primary_run_id`` matched against the committed rows of the run's own
    project. A run whose lineage is not a shadow, or whose primary is not
    found, resolves no row and so composes no masks.
    """
    if not (isinstance(lineage, Mapping) and lineage.get("kind") == "shadow"):
        return None
    primary_run_id = str(lineage.get("primary_run_id") or "")
    project = str(record.get("project") or "")
    if not primary_run_id or not project:
        return None
    from reckon import ledger

    from reckon.crew.open_run_index import row_for_run

    try:
        return row_for_run(project, primary_run_id)
    except (OSError, ValueError, KeyError, ledger.LedgerError):
        return None


def _shadow_masks_for_record(record: Mapping[str, Any]) -> tuple[str, ...]:
    """The surfaces to mask for a launching run record, resolved from its lineage."""
    lineage = record.get("lineage")
    return _shadow_mask_paths(
        lineage if isinstance(lineage, Mapping) else None,
        _shadow_primary_row(lineage if isinstance(lineage, Mapping) else None, record),
        str(record.get("project") or ""),
    )


def _pace_readings(record: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    """The run's own pace-row clocks as one lift reading, or ``None``.

    A reset-anchored lift ends when a clock's utilisation falls between two
    observations, so the budget verdict a resume or a lane change takes is
    judged against the clocks the run was paced by rather than a fresh reading
    that could have moved under it: the row carries the clocks the dispatch was
    judged against, which is exactly the reading a lift's recorded reset is
    compared to. A run carrying no pace row, or one whose clocks were not read,
    contributes no reading rather than an empty one.
    """
    pace_row = record.get("pace")
    if not isinstance(pace_row, Mapping):
        return None
    clocks = pace_row.get("clocks")
    if not isinstance(clocks, Mapping) or not clocks:
        return None
    return [clocks]


# Workers launch inside the fence. Every worker launch — a fresh dispatch, an
# in-place resume and a lane-change redispatch alike — sits behind a read-only
# overlay of the operator's dot directories, so a worker cannot write the
# coordinator's home, project state or plan store; the run's own write roots are
# re-bound writable over that overlay, including a linked worktree's git
# directory and its repository's shared object store, so a fenced worker can
# still commit the work it was dispatched to do; each run then adopts its own
# harness home, seeded from the operator's settings and instruction files so the
# run's hooks and guidance are still read.
#
# One launch is deliberately outside the overlay: the lane-availability probe in
# reckon/crew/resumption.py (_request_lane_availability) composes its launch with
# fence=False. It issues the smallest supported model request to classify whether
# a lane serves, so it runs no worker and writes nowhere the overlay protects; it
# exists to decide routing rather than to do a run's work, and the fence binds a
# run's worktree and run directory, neither of which a probe has.
FENCE_WORKERS = True


def attach(run_id: str, task: str) -> dict[str, Any]:
    """Bind an in-harness dispatch to its live pointer.

    Reckon cannot spawn the calling harness's delegation primitive, so the
    harness dispatches its own task and reports the identity back here. That
    binding is what makes an in-harness run observable on the same surface as a
    spawned one.
    """

    def bind(record: dict[str, Any]) -> dict[str, Any]:
        if record.get("launch") != "in-harness":
            raise CrewError(
                f"run {run_id!r} is a {record.get('launch')!r} launch; attach binds "
                "an in-harness task, and a spawned run already has its pid"
            )
        if record.get("task"):
            raise CrewError(
                f"run {run_id!r} is already attached to task {record['task']!r}; "
                "a second binding would hide which worker holds the write scope"
            )
        if not str(task).strip():
            raise CrewError("attach requires a non-empty task identifier")
        record["task"] = str(task).strip()
        record["attached_at"] = _utc_now()
        record["phase"] = "working"
        return record

    return _mutate_pointer(run_id, bind)


def _stored_phase_survives(stored_phase: str, observed_phase: str) -> bool:
    """Whether a fold keeps a phase the run already reached, unopened.

    Two stored phases are final for their pointer and a fold may not reopen
    them: a terminal phase, which the supervisor wrote once the worker exited,
    and ``launch-failed``, which records that the worker exited before its
    first event and stops a further lift until a person acts. An observation
    that derives a different phase from a stream, a manifest or a dead pid
    folds over a run whose own evidence already settled it.
    """
    return _terminal_phase_survives(stored_phase, observed_phase) or (
        stored_phase == LAUNCH_FAILED_PHASE and observed_phase != LAUNCH_FAILED_PHASE
    )


def _terminal_phase_survives(stored_phase: str, observed_phase: str) -> bool:
    """Whether a fold keeps a terminal phase the supervisor already stored.

    The supervisor is the one writer of a terminal stored phase: it sets the
    delivered manifest's status once the worker exits, and a run that has
    finished stays finished. A late observation reads the run's own stream, and
    a stream that was rewritten or truncated, or a stream whose terminal event
    the observer did not reach, reports a live phase for a run that has already
    ended. Folding that over the stored terminal phase would show a finished
    run as still running, so a terminal stored phase is kept against a
    non-terminal observation.
    """
    return (
        stored_phase in _TERMINAL_RUN_PHASES
        and observed_phase not in _TERMINAL_RUN_PHASES
    )


def observe(run_id: str, *, config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    from reckon.crew.query import _resumability
    from reckon.crew.recovery import _apply_budget_watchdog
    from reckon.crew.reports import parse_manifest

    """Fold a run's on-disk evidence back into its pointer and return it.

    Reads the event stream, the manifest path and process liveness, then writes
    the derived phase, session id and budget block into the record. Everything
    it reports is recoverable from disk, so a fresh session can observe a run it
    did not dispatch.
    """

    def fold(record: dict[str, Any]) -> dict[str, Any]:
        # Resolve before folding the stream into the pointer so the answer says
        # where the session was recovered rather than always reporting pointer.
        session = _current_harness_session(record, config=config)
        backend_name = str(record.get("backend") or "")
        manifest = Path(record.get("manifest_path") or "")
        manifest_file_present, manifest_fresh = _manifest_freshness(record)
        record["manifest_file_present"] = manifest_file_present
        record["manifest_fresh"] = manifest_fresh
        record["manifest_present"] = manifest_fresh
        record["process_alive"] = record_process_alive(record, process_alive)
        record["observed_at"] = _utc_now()
        stored_phase = str(record.get("phase") or "")
        stopped = stored_phase == "stopped"

        # A held dispatch is stored before anything launches, so its pointer
        # carries no log path. Reading an absent path observes the working
        # directory, which is not an event stream and raises, so the fold
        # observes a cli pointer only when it names one; a pointer without a
        # log path keeps its stored fields and the classifier reads it queued.
        log_path = str(record.get("log_path") or "").strip()
        if record.get("launch") == "cli" and log_path:
            backend = _backend_settings(record, config)
            observation = _backends.observe_log(
                backend_name=backend_name,
                backend=backend,
                log_path=log_path,
            )
            data = observation.as_dict()
            record["budget"] = data["budget"]
            record["events"] = data["events"]
            record["exit_status"] = data["exit_status"]
            record["final_message"] = data["final_message"]
            record["throughput"] = data["throughput"]
            # What the worker called, by shape: the run store records how much
            # of the editing went through a tool rather than the harness's own
            # file-change items.
            if data["tools"]:
                record["tools"] = data["tools"]
            observed_phase = "stopped" if stopped else data["phase"]
            if _stored_phase_survives(stored_phase, observed_phase):
                # The run finished under the supervisor's terminal phase; a
                # stream that reports it as live does not reopen it.
                observed_phase = stored_phase
            record["phase"] = observed_phase
            if (
                not stopped
                and record.get("attempt_kind") == "resume"
                and record["process_alive"] is True
                and record["phase"] in _TERMINAL_RUN_PHASES
            ):
                record["phase"] = "working"
            record["session_id"] = data["session_id"] or session.get("session_id")
            if data["detail"]:
                record["detail"] = data["detail"]
            final_file = Path(record.get("final_message_path") or "")
            if not record["final_message"] and final_file.is_file():
                record["final_message"] = final_file.read_text().strip() or None
            if (
                not stopped
                and data["phase"] in ("starting", "working")
                and record["process_alive"] is False
                and not _stored_phase_survives(stored_phase, "orphaned")
            ):
                # A dead process with no terminal event is a recoverable orphan,
                # not a finished run. An empty log counts because argument
                # failures can exit before the first event is written. A run the
                # supervisor already finished is neither: its terminal stored
                # phase stands and a spent pid does not reopen it. A zero-length
                # stream whose stderr carries a message is the third case: the
                # worker exited before its first turn and wrote the reason where
                # the launcher's reap could quote it but nothing read it, so the
                # reason is read here and the run is classified as the launch
                # failure it was instead of as an orphan with no cause.
                failure = _empty_stream_launch_failure(record, data)
                if failure is not None:
                    record["phase"] = LAUNCH_FAILED_PHASE
                    cause = str(failure["stderr_tail"]).strip().splitlines()[-1]
                    record["detail"] = (
                        "the worker exited before writing any stream record; "
                        f"stderr: {cause}"
                    )
                    failures = list(record.get("launch_failures") or ())
                    failures.append(failure)
                    record["launch_failures"] = failures
                    if failure.get("kind") == lane_login_watch.LANE_LOGIN_FAILURE_KIND:
                        lane_login_watch.mark_login_dead(
                            str(failure.get("backend") or ""),
                            refusal=str(failure.get("lane_login_refusal") or ""),
                            run_id=str(record.get("run_id") or ""),
                            dialect=str(failure.get("dialect") or ""),
                        )
                else:
                    record["phase"] = "orphaned"
                    record["detail"] = (
                        "process exited without a terminal event in its log; "
                        f"check {record.get('stderr_path')}"
                    )
        elif record.get("task") and record["manifest_present"] and not stopped:
            manifest_status = str(
                parse_manifest(manifest.read_text()).get("status") or ""
            ).strip()
            if manifest_status and not _stored_phase_survives(
                stored_phase, manifest_status
            ):
                record["phase"] = manifest_status

        _apply_budget_watchdog(record, config)
        _apply_orientation_check(record, manifest if manifest_fresh else None)

        worktree = str(record.get("worktree") or "").strip()
        resumable, reason = _resumability(
            session,
            worktree_exists=bool(worktree) and Path(worktree).is_dir(),
            process_alive=record["process_alive"],
        )
        record["session_source"] = session["source"]
        record["session_resolution"] = session
        record["resumable"] = resumable
        record["resumable_reason"] = reason
        record["resume_session_id"] = session["session_id"] if resumable else None
        # The pointer records the session id the run carried, or names why it
        # carried none. A bare null left a reader unable to tell a run whose
        # stream had not been read from one whose stream had no id to give, and
        # that ambiguity is what promoted five resumable runs.
        absence = _capture_session_absence(record, session)
        if absence is None:
            record.pop("session_id_absent", None)
        else:
            record["session_id_absent"] = absence

        capture = capture_run_session(record)
        if capture is not None:
            record["session_capture"] = capture
        return record

    return _mutate_pointer(run_id, fold)


def _orientation_substance(
    record: Mapping[str, Any], reported: Mapping[str, Any]
) -> list[str]:
    """Verify the issued tree, ancestry and commit scope independently of echoes."""
    from reckon.crew.promotion_scope import (
        _declaration_needed_paths,
        _outside_declared_scope,
    )
    from reckon.crew.promotion_evidence import _committed_scope
    from reckon.crew.reports import _COMMIT_IDENTIFIER_TOKEN

    worktree = Path(str(record.get("worktree") or ""))
    if not record.get("worktree") or not worktree.is_dir():
        return [f"worktree {str(worktree)!r} is unavailable"]
    top, error = _worktree_git_read(worktree, "rev-parse", "--show-toplevel")
    if error or top is None or Path(top.stdout.strip()).resolve() != worktree.resolve():
        return [
            f"worktree {str(worktree)!r} cannot be verified: {error or 'not a git root'}"
        ]
    base = str(record.get("base_sha") or "")
    ancestor, error = _worktree_git_read(
        worktree, "merge-base", "--is-ancestor", base, "HEAD"
    )
    if error or ancestor is None:
        return [
            f"base {base!r} is not a verified ancestor of the worktree head: {error}"
        ]
    for commit in reported.get("commits") or ():
        # An object identifier can establish foreign work. Free-text absence
        # declarations and citation descriptions are validated by promotion.
        tokens = str(commit).split(maxsplit=1)
        candidate = tokens[0].strip("`") if tokens else ""
        if not _COMMIT_IDENTIFIER_TOKEN.fullmatch(candidate):
            continue
        ancestor, error = _worktree_git_read(
            worktree, "merge-base", "--is-ancestor", candidate, "HEAD"
        )
        if error or ancestor is None:
            return [
                f"commit {commit!r} is not in worktree {str(worktree)!r} history: {error}"
            ]
    # Measure every run commit, including paths a later commit deletes, with
    # the same merge accounting promotion uses for its scope verdict.
    revisions, error = _worktree_git_read(
        worktree, "rev-list", "--first-parent", "--reverse", f"{base}..HEAD", "--"
    )
    if error or revisions is None:
        return [f"worktree commits could not be read: {error}"]
    commits = revisions.stdout.splitlines()
    paths: tuple[str, ...] = ()
    if commits:
        try:
            scope = _committed_scope(cwd=worktree, commits=commits)
        except CrewError as exc:
            return [f"worktree commit paths could not be verified: {exc}"]
        if not scope.changed_lines.get("available", True):
            return [f"worktree commit paths could not be read: {scope.changed_lines}"]
        paths = scope.paths
    outside = _outside_declared_scope(
        paths,
        (record.get("node") or {}).get("write_paths") or (),
        record=record,
        tree=worktree,
    )
    # A declared path says where a change is expected, not where it may land.
    # The worktree isolates the run's edit and the merge reconciles it, so a
    # source, test or document file delivered beside the declared one is not a
    # defect. What still refuses is the class a merge cannot reconcile and a
    # location outside the run's own repository, and the refusal names which.
    run_id = str(record.get("run_id") or "")
    return [
        scope_finding(path, kind, run_id)
        for path, kind in _declaration_needed_paths(
            outside, record=record, tree=worktree
        )
    ]


def scope_finding(path: str, kind: str, run_id: str) -> str:
    """The orientation finding for one committed path the run did not declare.

    The finding names the remedy, because the manifest's own path fields look
    like the place to declare a companion path and are not what this check
    reads: the run's declared write scope is, and ``crew widen`` adds to it.
    """
    finding = f"committed path outside declared scope: {path} ({kind})"
    if not run_id:
        return finding
    return (
        f"{finding}; declare it with "
        f"`reckon crew widen --run {run_id} --write-path {path}`"
    )


def _apply_orientation_check(
    record: dict[str, Any],
    manifest: Path | None,
    *,
    reported: Mapping[str, Any] | None = None,
) -> None:
    """Repair an echoed field only when the pointer and commit history agree."""
    from reckon.crew.recovery_memo import _worktree_head_identity
    from reckon.crew.reports import parse_manifest

    if reported is None:
        if manifest is None:
            return
        reported = parse_manifest(manifest.read_text())
    names = ("orientation_worktree", "orientation_base_sha", "orientation_write_paths")
    if not any(reported.get(name) for name in names):
        return

    raw_paths = reported.get("orientation_write_paths", [])
    try:
        decoded_paths = json.loads(str(raw_paths))
    except json.JSONDecodeError:
        decoded_paths = raw_paths
    reported_paths: Any = (
        sorted(decoded_paths)
        if isinstance(decoded_paths, list)
        and all(isinstance(path, str) for path in decoded_paths)
        else raw_paths
    )
    expected = {
        "worktree": str(record.get("worktree") or ""),
        "base_sha": str(record.get("base_sha") or ""),
        "write_paths": sorted(
            str(path) for path in (record.get("node") or {}).get("write_paths") or ()
        ),
    }
    actual = {
        "worktree": str(reported.get("orientation_worktree") or ""),
        "base_sha": str(reported.get("orientation_base_sha") or ""),
        "write_paths": reported_paths,
    }
    mismatches = [name for name in expected if actual[name] != expected[name]]
    status = str(reported.get("status") or "").strip().lower()
    inputs = {
        "expected": expected,
        "reported": actual,
        "status": status,
        "commits": list(reported.get("commits") or ()),
        "head": _worktree_head_identity(Path(expected["worktree"])),
    }
    prior = record.get("orientation_check")
    if isinstance(prior, Mapping) and prior.get("inputs") == inputs:
        check = dict(prior)
    else:
        findings = (
            _orientation_substance(record, reported)
            if mismatches or status == "complete"
            else []
        )
        detail = "; ".join(findings)
        if findings and mismatches:
            detail += "; orientation mismatch: " + "; ".join(
                f"{name} expected={json.dumps(expected[name], sort_keys=True)} "
                f"reported={json.dumps(actual[name], sort_keys=True)}"
                for name in mismatches
            )
        check = {
            "checked_at": _utc_now(),
            "matched": not findings,
            "inputs": inputs,
            "mismatches": mismatches,
            "expected": expected,
            "reported": actual,
            "detail": detail,
        }
        if mismatches and not findings:
            check["repaired_echo"] = {
                name: {"expected": expected[name], "reported": actual[name]}
                for name in mismatches
            }
    record["orientation_check"] = check
    if check["matched"] is False:
        record["phase"] = "blocked"
        record["detail"] = check["detail"]
    elif _is_cleared_orientation_detail(record.get("detail"), prior):
        # A passing check retires the finding an earlier check wrote, whatever
        # phase the run has since been given: a widened scope or a repaired
        # echo leaves the run's own status to decide its phase, and a finding
        # left behind would be read as a live refusal by every later sweep.
        if record.get("phase") == "blocked":
            record["phase"] = status
        record.pop("detail", None)


#: How the orientation check's own findings begin, so a passing check can tell
#: a finding it wrote earlier from a detail another stage recorded.
_ORIENTATION_DETAIL_PREFIXES = (
    "committed path outside declared scope:",
    "orientation mismatch:",
)


def _is_cleared_orientation_detail(detail: Any, prior: Any) -> bool:
    """Whether a run's detail is an orientation finding a passing check retires."""
    text = str(detail or "")
    if not text:
        return False
    if (
        isinstance(prior, Mapping)
        and prior.get("matched") is False
        and text == str(prior.get("detail") or "")
    ):
        return True
    return text.startswith(_ORIENTATION_DETAIL_PREFIXES)


def _record_node_id(record: Mapping[str, Any]) -> str:
    """The node id a run record names, whether it stores the block or the id.

    A live pointer carries the node definition under ``node`` while a promoted
    row stores the id alone there and keeps the definition beside it, so a
    reader of either shape takes the same id from either spelling.
    """
    node = record.get("node")
    if isinstance(node, Mapping):
        return str(node.get("id") or "")
    return str(node or "")


def _record_plan(record: Mapping[str, Any]) -> str:
    """The plan a run record serves, from the node block or the row's own key."""
    node = record.get("node")
    if isinstance(node, Mapping) and node.get("plan"):
        return str(node["plan"])
    return str(record.get("plan") or "")


def _reviewed_run_index(records: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Every source spelling a record set names, resolved to the reviewed run's id.

    One application of the rule :func:`_reviewed_run_id` states, built over the
    whole set at once: a source that is a run id resolves to itself, and a
    source that is a node id resolves to the run id of the latest record
    carrying that node. A reader resolving many sources over one set builds this
    once and looks up, rather than scanning the set per source; the answer for
    each source is the one the per-source rule gives.
    """
    items = list(records)
    latest: dict[str, tuple[str, str]] = {}
    index: dict[str, str] = {}
    for record in items:
        node_id = _record_node_id(record)
        if not node_id:
            continue
        run_id = str(record.get("run_id") or "") or node_id
        stamp = str(record.get("completed_at") or record.get("created_at") or "")
        held = latest.get(node_id)
        # The latest stamp wins, and the later record of an equal stamp wins
        # with it, which is the order the per-source rule's sort keeps.
        if held is None or stamp >= held[0]:
            latest[node_id] = (stamp, run_id)
    for node_id, (_stamp, run_id) in latest.items():
        index[node_id] = run_id
    # A run id answers as itself even where another record's node id spells the
    # same text, so the run ids are written last.
    for record in items:
        run_id = str(record.get("run_id") or "")
        if run_id:
            index[run_id] = run_id
    return index


def _reviewed_run_id(source: str, records: Iterable[Mapping[str, Any]]) -> str:
    """Resolve what a review node's source names to the reviewed run's id.

    The review reflex composes a review node's id from the record of the run it
    reviews, so the remainder after the prefix is that run's node id where it
    has one and its run id otherwise. Both spellings resolve here to the
    reviewed run's id: a re-review of one run therefore continues the earlier
    review's session, while a review of a different run starts fresh even when
    the two share a node lineage.
    """
    if not source:
        return ""
    return _reviewed_run_index(records).get(source, source)


def _task_identity(
    record: Mapping[str, Any],
    project: str,
    records: Iterable[Mapping[str, Any]],
) -> tuple[str, ...]:
    """The task a run belongs to, which is what a session may be continued for.

    An implement, test or investigate run's task is its (project, plan, node
    id); a review's is the run it reviews. Two dispatches may therefore share a
    task without sharing a legacy roster member, and a member may hold sessions
    of several tasks — which is exactly why the member is the wrong key.

    A plan review's task is the plan it reviews, taken from the slug its node id
    carries rather than from a reviewed run, because a plan review names no run.
    Either kind of review of one plan — a design review and a content review —
    therefore shares one key, which is accepted because both review the same
    plan.
    """
    from reckon.crew.recovery import _is_review_run

    node_id = _record_node_id(record)
    if _is_review_run(record):
        if node_id.startswith(PLAN_REVIEW_NODE_PREFIX):
            slug = round_node_source(node_id, PLAN_REVIEW_NODE_PREFIX)
            return ("plan-review", str(project), slug)
        source = round_node_source(node_id, REVIEW_NODE_PREFIX)
        return ("review", str(project), _reviewed_run_id(source, records) or node_id)
    return ("node", str(project), _record_plan(record), node_id)


def _run_stream_path(record: Mapping[str, Any]) -> Path | None:
    """The stream this run wrote, from its recorded path or its run directory."""
    log = str(record.get("log_path") or "").strip()
    if log:
        return Path(log)
    run_id = str(record.get("run_id") or "").strip()
    if run_id:
        return run_dir(run_id) / "stream.jsonl"
    return None


def _session_too_large_to_continue(record: Mapping[str, Any]) -> str | None:
    """Name why a prior run's session cannot be continued, or None.

    Two endings leave a transcript the endpoint will refuse again: the prompt
    was too long for the model's window, or a compaction announced itself and
    never completed a boundary, so the session is still over the window. Both
    are read from the run's own stream, because a run is promoted only on
    success and the very endings that disqualify its session are the ones no
    promoted row records.
    """
    stream = _run_stream_path(record)
    if stream is None:
        return None
    compaction_announced = False
    boundary_seen = False
    refusal = ""
    try:
        handle = stream.open(encoding="utf-8", errors="replace")
    except OSError:
        return None
    with handle:
        for line in handle:
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(event, Mapping):
                continue
            kind = str(event.get("type") or "")
            if kind == "system":
                subtype = str(event.get("subtype") or "")
                if (
                    subtype == "status"
                    and str(event.get("status") or "") == "compacting"
                ):
                    compaction_announced = True
                elif subtype == "compact_boundary":
                    boundary_seen = True
            elif kind == "result":
                if event.get("is_error") and "Prompt is too long" in str(
                    event.get("result") or ""
                ):
                    refusal = "Prompt is too long"
                elif str(event.get("terminal_reason") or "") == "blocking_limit":
                    refusal = "blocking_limit"
    if refusal:
        return (
            f"the run ended with {refusal!r}, so its session is too large to continue"
        )
    if compaction_announced and not boundary_seen:
        return (
            "the run announced a compaction that never completed a boundary, "
            "so its session is still too large to continue"
        )
    return None


def _prior_same_task_run(
    identity: tuple[str, ...],
    records: Iterable[Mapping[str, Any]],
    *,
    project: str,
) -> Mapping[str, Any] | None:
    """The most recent prior run of one task that carried a session id.

    Ordered by completion so a redispatch continues the attempt it succeeds
    rather than an older branch of the same task. A shadow run is skipped: it
    is a parallel lineage of the task rather than a prior attempt of it, and
    continuing its conversation would carry the shadow's context into the work
    it was only meant to inform.
    """
    from reckon.crew.resumption import resolve_session

    runs = list(records)
    candidates = []
    for record in runs:
        lineage = record.get("lineage")
        if isinstance(lineage, Mapping) and lineage.get("kind") == "shadow":
            continue
        if _task_identity(record, project, runs) != identity:
            continue
        session = resolve_session(
            str(record.get("run_id") or ""),
            record=record,
            project=project,
            root=record.get("repo"),
        )
        if not session["resolved"]:
            continue
        candidates.append(record)
    if not candidates:
        return None
    candidates.sort(
        key=lambda item: str(item.get("completed_at") or item.get("created_at") or "")
    )
    return candidates[-1]


def _prior_session_still_held(
    prior: Mapping[str, Any], live_pointers: Iterable[Mapping[str, Any]]
) -> str | None:
    """Why the prior run's session cannot be continued, or None when it can.

    A session id is a single-writer resource: the backend's thread store
    refuses a second writer for a thread another process still holds, and the
    refused launch exits before its first event. A prior run that is still a
    live pointer is judged by the member guard's own verdict, so the semantic
    that refuses a dispatch onto a busy member is the one that withholds its
    session: the session may be continued only once its worker is proven gone
    on this host. A committed record is a run that has ended, so it carries no
    such question and its session stays continueable; a live pointer whose
    worker is running, or whose liveness cannot be established here, withholds
    the session — continuity is worth less than the node.
    """
    run_id = str(prior.get("run_id") or "")
    live = next(
        (
            pointer
            for pointer in live_pointers
            if str(pointer.get("run_id") or "") == run_id
        ),
        None,
    )
    if live is None:
        return None
    verdict = member_in_flight_verdict(live)
    if not verdict.blocks:
        return None
    return (
        "its worker has not been proven stopped, so continuing its session "
        f"could collide with a live writer ({verdict.reason})"
    )


def _task_session_resolution(
    node: Any,
    project: str,
    *,
    committed_runs: Iterable[Mapping[str, Any]] = (),
    live_pointers: Iterable[Mapping[str, Any]] = (),
    harness: str = "",
) -> dict[str, Any]:
    """Resolve this dispatch's prior same-task session, or name none.

    Selection is keyed to the installation, never to the roster: the session a
    dispatch continues is the one an earlier run *of this task* left behind,
    read from the committed run records and the live pointers. A member that
    last ran another node therefore offers nothing to a new node — the defect
    this removes — and continuing a conversation is decided by what the task
    did, not by which member happened to carry it.

    A prior run whose own stream ended too large to continue is withheld rather
    than composed, and the withholding names it, so a reader sees the refusal
    rather than a bare absence. A prior run that is still a live pointer whose
    worker has not been proven stopped is withheld the same way: its session is
    still held by a writer, and this run starts a fresh conversation instead of
    colliding with it. The substitution is reported rather than silent.
    """
    from reckon.crew.resumption import resolve_session

    records = [*committed_runs, *live_pointers]
    identity = _task_identity(
        {
            "node": {
                "id": str(getattr(node, "id", "") or ""),
                "plan": str(getattr(node, "plan", "") or ""),
            },
            "role": str(getattr(node, "role", "") or ""),
            "session_id": "",
        },
        project,
        records,
    )
    prior = _prior_same_task_run(identity, records, project=project)
    if prior is None:
        return {"session_id": None, "withheld": None}
    session = resolve_session(
        str(prior.get("run_id") or ""),
        record=prior,
        project=project,
        root=prior.get("repo"),
    )
    session_id = str(session.get("session_id") or "").strip()
    owner = str(
        prior.get("session_harness")
        or prior.get("dialect")
        or (prior.get("agent") or {}).get("dialect")
        or ""
    )
    held = _prior_session_still_held(prior, live_pointers)
    if held is not None:
        disqualifier = held
    elif harness and owner != harness:
        disqualifier = (
            f"its session belongs to harness {owner or 'unknown'!r}, not {harness!r}"
        )
    else:
        disqualifier = _session_too_large_to_continue(prior)
    if disqualifier is not None:
        return {
            "session_id": None,
            "withheld": {
                "session_id": session_id or None,
                "owner": None,
                "reason": (
                    f"the prior run {prior.get('run_id')!r} of this task left a "
                    f"session that cannot be continued: {disqualifier}"
                ),
            },
        }
    result: dict[str, Any] = {"session_id": session_id, "withheld": None}
    prior_manifest = _recorded_manifest_path(prior, str(prior.get("run_id") or ""))
    home = _backends.harness_home(owner, resolve_run_path(prior_manifest).parent)
    if home is not None:
        result["session_home"] = str(home)
    return result


def _dispatch_session_absence(
    backend: Mapping[str, Any],
    *,
    reused: str | None,
    withheld: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Name why a freshly dispatched run carries no session id, or None.

    Dispatch is the first of the two points a session id can be attached, and
    a run that reaches it without one must not record a bare null — which reads
    as a verdict on a run that has simply not got one yet. The three situations
    want different operator responses, so each is named: no earlier run of this
    task left a session to continue, one did and its stream ended too large to
    continue, or the resolved backend cannot resume at all. Observation
    replaces this with the id the run's own stream supplies, or with the point
    the capture reached.
    """
    if reused:
        return None
    if withheld:
        return {
            "point": "dispatch-same-task-session-withheld",
            "reason": str(withheld.get("reason") or ""),
        }
    if not backend.get("session_reuse"):
        return {
            "point": "dispatch-session-not-reuseable",
            "reason": (
                "the resolved backend records no session reuse, so no earlier "
                "session is offered to this run"
            ),
        }
    return {
        "point": "dispatch-no-same-task-session",
        "reason": (
            "no earlier run of this task left a session to continue, so the "
            "run starts a fresh conversation"
        ),
    }


def _capture_session_absence(
    record: Mapping[str, Any], session: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Name the point a run's session-id capture reached, or None when it did.

    Called on every observation, so a run that resolves a session records the
    id and drops any earlier absence, and a run that resolves none names which
    of the distinct situations produced it: a launch with no stream to carry
    one, a stream not yet readable, or a stream read and found without one. The
    last is the case that made resume structurally unavailable, and it is a
    measurement rather than an outage — the backend simply has not announced an
    id for this run.
    """
    if session.get("session_id"):
        return None
    if str(record.get("launch") or "") != "cli":
        return {
            "point": "harness-launch",
            "reason": (
                "a session id is read from a backend stream and this launch "
                "writes none, so nothing will ever capture one for it"
            ),
        }
    log = Path(str(record.get("log_path") or ""))
    if not log.is_file():
        return {
            "point": "stream-unreadable",
            "reason": (
                f"the recorded stream {str(log)!r} is not a readable file, so "
                "there was nothing to read a session id from"
            ),
        }
    return {
        "point": "stream-without-id",
        "reason": (
            "the run's own stream was read and carries no session id, so the "
            "backend has not announced one for this run"
        ),
    }


def _current_harness_session(
    record: Mapping[str, Any], *, config: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Resolve only sessions owned by the run's current harness.

    A fresh harness boundary excludes earlier streams even when their event
    vocabulary is readable by the new parser. Once this harness captures a
    session, its pointer also permits recovery across its own resume streams.
    """
    from reckon.crew.resumption import resolve_session

    run_id = str(record.get("run_id") or "")
    resolved = resolve_session(run_id, record=record)
    if record.get("launch") != "cli":
        return resolved
    owner = str(record.get("session_harness") or "")
    boundary = record.get("lane_change") or {}
    changed_harness = boundary.get("session") == "fresh" and boundary.get(
        "from_harness"
    ) != boundary.get("to_harness")
    if not owner and not changed_harness:
        return resolved
    backend = _backend_settings(record, config)
    harness = _backends.dialect_for(backend).name
    if (not changed_harness and (not owner or owner == harness)) or (
        resolved["resolved"] and owner == harness
    ):
        return resolved
    observation = _backends.observe_log(
        backend_name=str(record.get("backend") or ""),
        backend=backend,
        log_path=record.get("log_path", ""),
    )
    found = observation.session_id
    reason = (
        f"the current harness {harness!r} has no captured session; sessions "
        "from another harness cannot be continued"
    )
    return {
        "run_id": run_id,
        "session_id": found,
        "resolved": bool(found),
        "source": "stream" if found else None,
        "consulted": ["current-harness-stream"],
        "detail": None if found else reason,
        "withheld": None
        if found
        else {
            "session_id": resolved.get("session_id") or boundary.get("session_id"),
            "reason": reason,
        },
    }


def _names_the_fence(command: str) -> bool:
    """Whether a recorded command names the fence wrapper rather than a harness.

    The fence binary's own name is matched, bare or absolute.
    """
    return bool(command) and Path(command).name == _backends.FENCE_BINARY


def _harness_behind_the_fence(argv: Any) -> str:
    """The harness command a composed, fenced argv carries, or "".

    A fenced launch is ``<fence> <binds...> -- <harness> ...``, optionally
    behind a scheduler a placement prefixed. The fence element is located first
    and the separator searched for after it, because a scheduler's own options
    may carry a bare ``--`` and its separator is not the fence's. An argv with
    no fence element is not a fenced composition this can read.
    """
    if not isinstance(argv, (list, tuple)):
        return ""
    start = next(
        (
            index
            for index, token in enumerate(argv)
            if Path(str(token)).name == _backends.FENCE_BINARY
        ),
        None,
    )
    if start is None or "--" not in argv[start:]:
        return ""
    tail = argv[argv.index("--", start) + 1 :]
    return str(tail[0]).strip() if tail else ""


def _backend_settings(
    record: Mapping[str, Any], config: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Rebuild the settings a recorded run's stream is read with.

    Two authorities carry different parts of the rebuild, and dropping either
    corrupts the reading. The recorded command is the ground truth for the
    harness, so a run stays observable after its config layer changes — except
    where it names the fence, which is a wrapper rather than a harness: the
    composed argv's first element and the harness are different commands, and
    a rebuild of a command line around the fence is a rebuild of the harness.
    The configured lane supplies the window, the model, the effort and the
    declared input modalities, without which a stream-announced window
    substitutes as the utilisation's denominator, a resumed turn launches
    without its recorded model, and a resumed figure run drops the declaration
    that lets its lane name the image instead of refusing it. The two
    are merged rather than one derived from the other, and a value the row
    recorded itself wins the merge: the row is the authority for what it was
    measured against, which a fresh config lookup cannot answer for a run
    already in flight.
    """
    backends = (config or {}).get("backends") or {}
    configured = backends.get(record.get("backend"))
    argv = dispatch_field(record, "argv")
    # The harness is read from the record's own explicit field rather than from
    # argv[0]. A placed launch prefixes the scheduler onto the argv, so the
    # first word of a placed run's argv names the scheduler, and a reader
    # taking the harness from it translates the wrong lane — the launch itself
    # succeeded, and only the identity a later reader infers is wrong. A record
    # written before the field existed falls back to argv[0], which is the
    # harness for every launch that was not placed.
    command = str(record.get("command") or "").strip()
    if not command and isinstance(argv, list) and argv:
        command = str(argv[0])
    # The field is written from the composed argv's first element, which is the
    # fence binary for every launch since the fence became the composition
    # default. Feeding that back as the harness composes a fence inside a fence
    # — bubblewrap is handed its own harness flags and the worker never starts
    # — so the fence name is refused here rather than translated. The field
    # stays authoritative for a run launched unfenced and for a placed launch,
    # where it is the only place the harness was recorded beside the scheduler.
    if _names_the_fence(command):
        command = ""
    # The record's own composition is the second authority, ahead of the
    # configured lane: the harness the argv carries behind its fence is the
    # same fact the explicit field holds for a run that was not fenced, and a
    # lane whose command has since changed must not redefine what an in-flight
    # run was launched as.
    inner_harness = _harness_behind_the_fence(argv)
    if command:
        settings: dict[str, Any] = {"launch": "cli", "command": command}
    elif inner_harness:
        settings = {"launch": "cli", "command": inner_harness}
    elif isinstance(configured, Mapping):
        settings = dict(configured)
    else:
        raise CrewError(
            f"run {record.get('run_id')!r} records no argv and its backend is not "
            "in the supplied config, so its stream cannot be read"
        )
    # The identity the launch resolved to, recorded beside the command. It is
    # consulted when the command's own stem names no dialect, which is the case
    # a placed run produces; a record naming only its lane still resolves.
    identity = (
        str(record.get("dialect") or "").strip()
        or str(record.get("backend") or "").strip()
    )
    # The directories the launched plan resolved for its backend. The rebuilt
    # settings carry the harness identity and the lane's window, and a rebuild
    # from the record's own command drops every other key. The record is the
    # authority for what this run searched, so a resumed attempt composes its
    # worker PATH from the same directories even where the configured lane has
    # since lost a declaration the run's first launch resolved.
    recorded_search_path = record.get("backend_search_path")
    if isinstance(recorded_search_path, list) and recorded_search_path:
        settings["search_path"] = [str(item) for item in recorded_search_path]
    if identity:
        settings.setdefault("dialect", identity)
    for key in ("usable_input_window", "model", "effort", "input_modalities"):
        if isinstance(configured, Mapping) and configured.get(key) is not None:
            settings.setdefault(key, configured[key])
    agent = record.get("agent")
    if isinstance(agent, Mapping):
        for key in ("usable_input_window", "model", "effort"):
            if agent.get(key) is not None:
                settings[key] = agent[key]
    return settings


def _relaunch_backend_settings(
    record: Mapping[str, Any],
    backend: dict[str, Any],
    config: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """The settings a resume launches with, and whether its launcher moved.

    A run pointer records the absolute path its first launch resolved, and a
    launcher installed elsewhere leaves that path behind — sometimes still an
    executable, when the old install's binary was not removed — while the flight
    layer resolves the same backend to its new one. Trusting a recorded path
    because it resolves launches the launcher the run has been moved off, which
    is wrong for the same reason the moved-path refusal was: only the flight
    layer answers what this backend resolves to now.

    So the flight layer's entry for the run's backend is composed exactly as a
    fresh dispatch composes from it, and its resolution is adopted whenever it
    differs from the one the recorded command produces. The two are compared as
    resolved executables rather than as strings, because a record may name a
    bare command while the flight layer names an absolute path to the same
    binary — a difference in spelling, not in the launcher that runs.

    The recorded command stays the composition when the flight layer resolves
    to the same executable, so a resume of an unchanged install composes what it
    always did. A flight layer that names no command for the backend, or names
    one that resolves nowhere, leaves the recorded command to the pre-flight,
    whose refusal names the recorded path and every search path it consulted.

    The choice has exactly three cases, and the second value says whether the
    launch moved from the recorded command, so the run record keeps that fact
    rather than leaving a reader to compare two spellings of one binary.
    """
    backend_name = str(record.get("backend") or "")
    try:
        recorded_resolved: str | None = preflight_launch_command(
            backend_name, backend, fence=FENCE_WORKERS
        )
        recorded_refusal: LaunchResolutionError | None = None
    except LaunchResolutionError as refusal:
        recorded_resolved = None
        recorded_refusal = refusal

    candidate: dict[str, Any] | None = None
    live_resolved: str | None = None
    backends = (config or {}).get("backends") or {}
    configured = backends.get(record.get("backend"))
    if isinstance(configured, Mapping):
        live_command = str(configured.get("command") or "").strip()
        if live_command:
            # The replacement's own declaration is what a fresh dispatch would
            # search, so a directory the moved install added reaches this read
            # rather than the one the run's first launch resolved.
            proposed = {**backend, "command": live_command}
            for key in ("search_path", "environment"):
                if configured.get(key):
                    proposed[key] = configured[key]
            try:
                live_resolved = preflight_launch_command(
                    backend_name, proposed, fence=FENCE_WORKERS
                )
                candidate = proposed
            except LaunchResolutionError:
                candidate = None
                live_resolved = None

    if candidate is not None and (
        recorded_resolved is None or live_resolved != recorded_resolved
    ):
        # Case one: the flight layer resolves this backend to a different
        # executable than the recorded command does, so its entry is launched.
        return candidate, True
    if recorded_resolved is not None:
        # Case two: both spellings resolve to one executable, so the recorded
        # composition stands and the launch has not moved.
        return backend, False
    # Case three: neither resolves. The pre-flight's refusal names the recorded
    # path and every search path it consulted.
    assert recorded_refusal is not None, "a recorded command either resolves or refuses"
    raise recorded_refusal


def _recorded_manifest_path(record: Mapping[str, Any], run_id: str) -> str:
    """The manifest path a launch rebuilt from a live pointer must carry.

    A pointer records the path twice — the top-level field a dispatch writes
    and the node definition it was written from — and a record may hold
    neither, or a value that is not absolute. Every launch composed from the
    record derives the run's directory from this path: the harness home and
    the fence roots are both built from its parent, and a path that names no
    location anchors them to the directory of whichever process rebuilt the
    launch instead of to the run. The run directory is the fallback because it
    is absolute by construction; the worker record the run's own supervisor
    writes into it is read first, since that record names the run the launch
    belongs to.
    """
    node = record.get("node")
    candidates = [record.get("manifest_path")]
    if isinstance(node, Mapping):
        candidates.append(node.get("manifest_path"))
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text and Path(text).is_absolute():
            return text
    directory = run_dir(run_id)
    try:
        worker = json.loads(
            (directory / WORKER_RECORD_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        worker = None
    if isinstance(worker, Mapping):
        text = str(worker.get("manifest_path") or "").strip()
        if text and Path(text).is_absolute():
            return text
    return str(directory / "manifest.md")


def _carry_declared_placement(
    backend: dict[str, Any],
    record: Mapping[str, Any],
    config: Mapping[str, Any] | None,
) -> None:
    """Put the lane's declared placement onto a rebuilt backend, in place.

    A resumed run is placed exactly as a dispatch is: its worker belongs in the
    one shared allocation the host holds, and the placement that says so is a
    property of the lane it resumes into rather than of the row it was recorded
    on. The recorded row stays authoritative for the command the run launched
    as, so only the placement is taken from the configured lane — a rebuilt
    backend that already carries one keeps it, and a lane declaring none adds
    nothing, which leaves an unplaced run launched as it always was.
    """
    if flight.placement_for(backend) is not None:
        return
    configured = ((config or {}).get("backends") or {}).get(
        str(record.get("backend") or "")
    )
    placement = flight.placement_for(configured)
    if placement is not None:
        backend["placement"] = placement


def _carry_fence_unprotected(
    record: dict[str, Any],
    plan: _backends.LaunchPlan | None,
    config: Mapping[str, Any] | None,
) -> None:
    """Record the defaults this run's composed fence leaves writable.

    The list is written only when the fence actually composed and a layer named
    a default under ``unprotected_paths``, and removed when it did not, so a run
    carries the key exactly when its fence leaves a default out. A resume and a
    lane change recompose the fence from the resolved config, so the run's own
    record follows the fence its current attempt launched inside rather than the
    one the prior attempt did.
    """
    removed = _backends.fence_unprotected_paths(config=config)
    if removed and _plan_composed_the_fence(plan):
        record["fence_unprotected_paths"] = [str(path) for path in removed]
    else:
        record.pop("fence_unprotected_paths", None)


#: The words a provider uses to map a launch. Only a ``turn.failed`` whose own
#: error message begins with this text is a model-capacity refusal: the account
#: is not spent and only the one model is unavailable, so the remedy is another
#: model of the same lane rather than a different lane. The same words quoted
#: anywhere else in the stream are prose, not the event, and are never read here.
MODEL_CAPACITY_REFUSAL_PREFIX = "Selected model is at capacity"


def _terminal_capacity_scan(
    state: tuple[str, str], events: Sequence[Mapping[str, Any]]
) -> tuple[str, str]:
    """Fold a stream's records into its latest terminal event's kind and detail.

    The verdict is the last terminal event's, so an earlier one is replaced
    rather than remembered: a stream that recovered after a failure is not a
    refusal. Folding forward is what lets the reader answer from the state it
    already holds instead of reading the stream again from its first record.
    """
    kind, detail = state
    for event in events:
        name = str(event.get("type") or "")
        if name not in _TERMINAL_STREAM_KINDS:
            continue
        kind = name
        detail = _backends._error_detail(event)
    return (kind, detail)


def _latest_attempt_capacity_refusal(record: Mapping[str, Any]) -> str | None:
    """The launched model when the latest attempt ended in a capacity turn.failed.

    The stream's own terminal event is the authority, read from the end: the
    first terminal event decides, so a clean end or any other terminal failure
    declines whatever prose the stream also carries. Only a ``turn.failed`` whose
    error message begins with the capacity prefix names the refusal. Returns the
    model id the attempt launched, or ``None`` for any other ending.

    The answer is a fold over the stream's records, held per stream for the
    version last read, so a steady tick folds only what the stream gained, and
    a stream whose records the events cache dropped for size costs no whole
    read to re-answer.
    """
    log_path = str(record.get("log_path") or "").strip()
    if not log_path or not Path(log_path).exists():
        return None
    kind, detail = _backends.cached_stream_fold(
        log_path, "capacity-refusal", _terminal_capacity_scan, ("", "")
    )
    if kind != "turn.failed" or not detail.startswith(MODEL_CAPACITY_REFUSAL_PREFIX):
        return None
    agent = record.get("agent")
    model = ""
    if isinstance(agent, Mapping):
        model = str(agent.get("model") or "").strip()
    return model or None


#: The event kinds that end a stream. Only the latest of these decides how an
#: attempt ended; the others are read the same way ``observe`` reads them, so a
#: refusal is recognised on the event rather than on any text beside it.
_TERMINAL_STREAM_KINDS = frozenset(
    ("turn.completed", "turn.failed", "thread.error", "error", "stream.error")
)


def _capacity_resume_swap(
    record: Mapping[str, Any], config: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Choose the model a capacity-refused run resumes on, or decline.

    A resume of a run whose latest attempt was refused for model capacity must
    relaunch another model of the same lane, keeping the session. The refused
    model is the attempt's recorded model mapped to its lane key through the
    lane's declared models, and it is left out of the ask. When the ask holds,
    fails, times out, or names the refused or an undeclared model, the resume
    takes the lane's first declared model other than the refused one.

    Declines — returning ``None`` — whenever the last attempt ended any other
    way, the lane declares no other model, or the recorded model maps to no
    declared key, each of which leaves the resume on its recorded model.
    """
    refused_model = _latest_attempt_capacity_refusal(record)
    if not refused_model or not isinstance(config, Mapping):
        return None
    backend = str(record.get("backend") or "").strip()
    if not backend:
        return None
    from reckon.crew import dispatch_picker as picker

    lane = picker.lane_of_backend(config, backend)
    declared = picker.lane_declared_models(config, lane)
    block = (config.get("lanes") or {}).get(lane)
    models = block.get("models") if isinstance(block, Mapping) else None
    if not declared or not isinstance(models, Mapping):
        return None
    refused_key = next(
        (
            key
            for key in declared
            if str((models.get(key) or {}).get("model") or "").strip() == refused_model
        ),
        "",
    )
    if not refused_key:
        return None
    others = tuple(key for key in declared if key != refused_key)
    if not others:
        return None
    selection: Mapping[str, Any] | None = None
    try:
        node = _recorded_task_node(record)
    except CrewError:
        node = None
    if node is not None and picker.lane_names_a_choice(config, lane):
        _applied, selection = picker.lane_model_selection(
            node=node,
            config=config,
            backend=lane,
            project=str(record.get("project") or ""),
            repo=Path(str(record.get("repo") or ".")),
            session=str(record.get("session") or ""),
            exclude=(refused_key,),
        )
    chosen_key = ""
    if isinstance(selection, Mapping) and str(selection.get("action") or "") == "route":
        named = str(selection.get("model") or "").strip()
        if named in others:
            chosen_key = named
    if not chosen_key:
        chosen_key = others[0]
    entry = models.get(chosen_key)
    entry = entry if isinstance(entry, Mapping) else {}
    chosen_model = str(entry.get("model") or "").strip()
    if not chosen_model:
        return None
    return {
        "lane": lane,
        "refused_model": refused_model,
        "refused_key": refused_key,
        "model": chosen_model,
        "effort": entry.get("effort"),
        "model_key": chosen_key,
        "selection": selection,
    }


def resume_plan(
    run_id: str,
    advice: str,
    *,
    config: Mapping[str, Any] | None = None,
) -> _backends.LaunchPlan:
    """Build the invocation that answers a stuck worker in its own session.

    Session reuse is load-bearing rather than an optimisation: the advice only
    makes sense to a worker that still remembers what it tried, so the resumed
    turn must carry the prior context rather than restate it.

    A resumption is judged against the full ceiling rather than the reserved
    portion, because answering a stuck worker is the expenditure the reserve was
    withheld for. It is still held at a genuinely spent quota — a resume into one
    fails anyway, and reporting the reset time is more use than the rejection.
    """
    # A resumed worker writes to the same node-local scratch a dispatch does, so
    # the resume is held at the same floor, before any run state is touched. The
    # check is read through the dispatch plan module so a caller that answers it
    # for the dispatch door answers it here too, and the refusal names whose
    # bytes could be reclaimed rather than only how many are free.
    from reckon.crew import dispatch_plan as _dispatch_plan_module

    _dispatch_plan_module.require_worker_scratch_headroom(config or {})
    record = read_pointer(run_id)
    if record.get("launch") != "cli":
        raise CrewError(f"run {run_id!r} is not a spawned run; resume it in-harness")
    if config is None:
        # The station's and producers' sweeps resume without passing settings.
        # The fence is composed from these settings, so a resume built from none
        # carries no flight-named fence program, and a job its worker submits to
        # a node without bubblewrap refuses before its task starts. The run's
        # own project settings are what its dispatch was fenced with.
        config = flight.resolve(str(record.get("project") or "") or None).config
    # A stop that could not settle the run's scheduler step leaves work running
    # where this host cannot see it, so the reason is read before any liveness
    # probe: the local process may be gone while the step still works, and the
    # generic refusal would name neither the step nor the command that ends it.
    from reckon.crew import resumption as _resumption

    step_refusal = _resumption.surviving_step_refusal(record)
    if step_refusal is not None:
        _resumption.store_refused_advice(run_id, advice)
        raise step_refusal
    from reckon.crew.recovery_liveness import _record_is_known_foreign

    if (
        not _record_is_known_foreign(record)
        and record_process_alive(record, process_alive) is True
    ):
        from reckon.crew import resumption as _resumption

        _resumption.store_refused_advice(run_id, advice)
        raise _resumption.live_process_refusal(record, reading="alive")
    # A launch is not atomic with the check above: the plan is built and the
    # process spawned before the attempt's pid is folded onto the pointer, so a
    # second door reading this record inside that window would see a run whose
    # recorded process has ended and start a worker beside one already starting.
    # The in-flight marker the launching process sets closes the window, and the
    # advice this refusal would otherwise drop is kept for the run.
    from reckon.crew import resumption as _resumption

    in_flight = _resumption.live_attempt_refusal(run_id, record)
    if in_flight is not None:
        _resumption.store_refused_advice(run_id, advice)
        raise in_flight
    # The ledger and budget lookups below run against the project's own mount,
    # so a run recorded in another repository is refused here and a run whose
    # record names none falls back to the mount rather than to whatever
    # checkout the resuming session happens to stand in.
    resume_project = str(record.get("project") or "")
    resume_root = record.get("repo")
    if resume_project and project_mount_repository(resume_project) is not None:
        resume_root = resolve_project_repository(
            resume_project, resume_root, flag="the run's recorded repository"
        )
    # The pointer is a cache. A stream may already carry the captured session
    # while the next observation has not folded it into that cache yet.
    session = _current_harness_session(record, config=config)
    session_id = str(session.get("session_id") or "")
    fresh_reason = session.get("withheld")
    if not session["resolved"] and not fresh_reason:
        raise CrewError(
            f"run {run_id!r} has no session id in any authority: "
            f"{session.get('detail') or 'no session authority resolved'}"
        )
    backend = _backend_settings(record, config)
    # A run whose latest attempt was refused for model capacity relaunches
    # another model of the same lane. The recorded model and effort would
    # otherwise win the merge below, so the swap is applied to the settings the
    # launch is built from, exactly where the resume reads its model.
    capacity_swap = _capacity_resume_swap(record, config)
    if capacity_swap is not None:
        backend["model"] = capacity_swap["model"]
        if capacity_swap["effort"] is not None:
            backend["effort"] = capacity_swap["effort"]
    _carry_declared_placement(backend, record, config)
    _carry_declared_gate_documents(backend, record, config)
    lane_gate = _dispatch_lane_gate(backend)
    if lane_gate["state"] in _LANE_GATE_WAITING_STATES:
        raise LanePaused(lane_gate)
    verdict = _budget_verdict(
        project=resume_project,
        root=resume_root,
        config=config,
        backend_name=str(record.get("backend") or ""),
        backend=backend,
        purpose="resume",
        session=session_id or None,
        readings=_pace_readings(record),
    )
    if verdict["held"]:
        raise _actionable_budget_hold(verdict, config=config)
    # A resumed turn re-sends the session's whole context, so a session grown
    # past the lane's input window dies at the endpoint with the attempt file
    # already open, and an attempt whose worker dies at once leaves a delivered
    # manifest reading stale to promotion. The count is the run's own last
    # recorded request input rather than an estimate, and the gate is consulted
    # before the plan is built and before anything is written, so a session the
    # lane cannot hold is refused with a fresh repair node as the remedy.
    window_refusal = resume_window_refusal(
        run_id, record, backend=backend, config=config
    )
    if window_refusal is not None:
        raise window_refusal
    # A second worker on one run is the collision this refuses, and a hand-typed
    # resume starts a worker exactly as the sweep does. The guard above refuses
    # only a process this host found alive, so a run whose end nothing observed —
    # a worker on another machine, or a pointer that never recorded a process —
    # would otherwise be resumed as though its worker were dead. The reading is
    # the sweep's own helper rather than a second composition of it, so what
    # counts as an observed end cannot drift between the two doors, and the
    # refusal names the reading it is holding. Consulted after the launcher's
    # other guards, so the reason reported for a run that fails several is the
    # one the sweep would report for it as well.
    from reckon.crew.resumption import _observed_end_refusal

    observed_end = _observed_end_refusal(record)
    if observed_end is not None:
        _resumption.store_refused_advice(run_id, advice)
        raise observed_end
    backend.setdefault("sandbox", record.get("sandbox"))
    # The plan is built — and its executable resolved — before anything is
    # written, so an unresolvable backend refuses a resume exactly as it
    # refuses a dispatch: no pointer field, no advice file, no stream. A
    # recorded command the launcher has left behind is replaced here by the one
    # the flight layer resolves for this backend now.
    backend, launcher_moved = _relaunch_backend_settings(record, backend, config)
    attempt_started_at = _utc_now()
    manifest_path = _recorded_manifest_path(record, run_id)
    # A refusal that was carrying advice while the run's previous attempt still
    # held the session left the text in the run directory. This is the attempt
    # that delivers it: it is prepended to whatever the caller brings now, so
    # the answer the run was last given is not lost between attempts.
    delivered = _resumption.consume_refused_advice(run_id)
    if delivered:
        advice = f"{delivered}\n\n{advice}".strip()
    resumed_prompt = (
        _lane_prompt(record, advice, fresh_reason["reason"], continued=False)
        if fresh_reason
        else advice
    )
    plan = resolve_launch_executable(
        _backends.launch_plan(
            backend_name=str(record.get("backend") or ""),
            backend=backend,
            prompt=_restate_time_fence(
                resumed_prompt,
                record,
                attempt_started_at=attempt_started_at,
                config=config,
            ),
            worktree=str(record.get("worktree") or "."),
            manifest_path=manifest_path,
            writable_directories=_fence_write_roots(
                backend=backend,
                repository=str(record.get("repo") or "."),
                run_directory=run_dir(run_id),
                manifest_path=manifest_path,
                worktree=record.get("worktree"),
                declared_write_paths=(record.get("node") or {}).get("write_paths")
                or (),
            ),
            resume_session=session_id or None,
            images=(record.get("node") or {}).get("images") or (),
            fence=FENCE_WORKERS,
            fence_config=config,
            # The set is the node's, so a resume reconnects the worker to the
            # same servers the dispatch did rather than to whatever the flight's
            # default list says now.
            worker_mcp_set=str((record.get("node") or {}).get("mcp_set") or ""),
            # A resume continues the same node, so it owes what that node was
            # dispatched for rather than the implement default: a review run
            # resumed without its role would owe a review of its own.
            behaviour_role=_pointer_role(record) or IMPLEMENT_ROLE,
            unmergeable_patterns=_resume_unmergeable_patterns(record),
            masked_paths=_shadow_masks_for_record(record),
        )
    )
    # The command this attempt launches, read from the composed argv before a
    # placement prefixes a scheduler onto it. Recorded beside the pointer's own
    # ``command``, so a launcher that moved is visible on the run afterwards.
    launched_command = str(plan.argv[harness_command_index(plan.argv)])
    # A resume runs where a dispatch runs. A placement-declaring backend's
    # resumed worker must be a step in the one shared allocation a dispatch
    # joins, not a child of the coordinator, so the placement is resolved
    # exactly as a dispatch resolves it — holding or adopting the reservation,
    # then prefixing the overlapping step that names its job id.
    plan = resolve_backend_placement(
        plan, backend, resume_project or None, payload=record
    )
    plan = _worker_runtime_plan(
        plan,
        run_id=run_id,
        manifest_path=manifest_path,
        attempt_started_at=attempt_started_at,
        coordinator_session=coordinator_session(record),
    )

    def capture(current: dict[str, Any]) -> dict[str, Any]:
        if "launcher_host_observation" in record:
            current["launcher_host_observation"] = record["launcher_host_observation"]
        # The held reservation's reach statement, resolved above onto the
        # pointer this attempt read, so the pointer persisted below carries it.
        if "placement_reservation" in record:
            current["placement_reservation"] = record["placement_reservation"]
        _carry_fence_unprotected(current, plan, config)
        # The pointer's fence flag describes the attempt that just launched, not
        # the one before it, so a resumed run records what this composition did
        # exactly as the primary dispatch does.
        current["fenced"] = _plan_composed_the_fence(plan)
        # The pointer's own ``command`` stays the path its first launch
        # recorded; this names what the attempt actually runs, so a launcher
        # that moved is visible without reading the launch log.
        current["launched_command"] = launched_command
        # Whether the launcher-move decision changed the executable. Recorded
        # from the choice itself, which compares resolved executables, so a
        # reader is not left to compare two spellings of the same binary.
        current["launcher_moved"] = launcher_moved
        current["session_resumed"] = _launched_prior_session(plan) is not None
        # A capacity swap moved the model, not the lane, so the record gains a
        # model_changes entry beside lane_changes rather than a lane change: the
        # lane itself is untouched. The recorded model key must move with the
        # model, because the ledger prefers it over agent.model and a key left
        # naming the refused model would credit this attempt's outcome to it.
        if capacity_swap is not None:
            agent = dict(current.get("agent") or {})
            agent["model"] = capacity_swap["model"]
            if capacity_swap["effort"] is not None:
                agent["effort"] = capacity_swap["effort"]
            current["agent"] = agent
            current["model_key"] = capacity_swap["model_key"]
            changes = [dict(item) for item in current.get("model_changes") or ()]
            changes.append(
                {
                    "lane": capacity_swap["lane"],
                    "from_model": capacity_swap["refused_model"],
                    "from_model_key": capacity_swap["refused_key"],
                    "to_model": capacity_swap["model"],
                    "to_model_key": capacity_swap["model_key"],
                    "reason": "model-capacity",
                }
            )
            current["model_changes"] = changes
        if fresh_reason:
            current["session_id"] = None
            current["session_harness"] = None
            current["session_model"] = None
            current["session_withheld"] = fresh_reason
        # Only dispatch measures repository context fit. Resuming a session or
        # starting a replacement must not claim that measurement took place.
        current["context_fit"] = {
            "checked": False,
            "state": "unchecked",
            "window_tokens": backend.get("usable_input_window"),
            "detail": (
                "the resume request proceeds without re-verifying context fit; only "
                "dispatch performs that check against the current repository"
            ),
        }
        return current

    # The pointer write and the launch mark are one hold. Taken separately, a
    # promotion starting between them would read a pointer this resume had
    # already rewritten, and the mark's own refusal would fire after the write
    # it exists to prevent.
    with _resumption.hold_against_promotion(run_id):
        _mutate_pointer(run_id, capture)
        # The attempt's pid is not on the pointer until the caller records it,
        # so this marker closes the window between here and that write: a
        # second door reading the pointer in between sees a launch in flight
        # and refuses, and record_resumption drops the marker once the attempt
        # is recorded.
        _resumption.mark_resume_launching(run_id)
    return plan


def _recorded_task_node(record: Mapping[str, Any]) -> TaskNode:
    """Rebuild the immutable dispatch request stored on a live run."""
    # The refusal is tested on the record's own node, before hydration: the
    # accessor answers a dict for every record, so a pointer carrying no node
    # would otherwise rebuild as an empty task instead of being refused.
    if not isinstance(record.get("node"), Mapping):
        raise CrewError(f"run {record.get('run_id')!r} records no node definition")
    data = node_definition(record)
    return TaskNode(
        id=str(data.get("id") or ""),
        goal=str(data.get("goal") or ""),
        plan=str(data.get("plan") or ""),
        section=str(data.get("section") or ""),
        brief=str(data.get("brief") or ""),
        brief_sha256=str(data.get("brief_sha256") or ""),
        brief_path=str(data.get("brief_path") or ""),
        role=str(data.get("role") or record.get("role") or "implement"),
        spec_level=str(data.get("spec_level") or ""),
        done_when=str(data.get("done_when") or ""),
        write_paths=[str(path) for path in data.get("write_paths") or ()],
        # The rebuild names each field it keeps, so one left out here is a
        # field the re-estimate never sees: an anchored path would be charged
        # a reference cost again, and a regenerated path would look written.
        regenerate_paths=[str(path) for path in data.get("regenerate_paths") or ()],
        anchor_paths=[str(path) for path in data.get("anchor_paths") or ()],
        time_budget=str(data.get("time_budget") or ""),
        manifest_path=str(
            data.get("manifest_path") or record.get("manifest_path") or ""
        ),
        negative_control=str(data.get("negative_control") or ""),
        mcp_set=str(data.get("mcp_set") or ""),
        estimated_hours=data.get("estimated_hours"),
        requires_decisions=[str(key) for key in data.get("requires_decisions") or ()],
        images=[str(path) for path in data.get("images") or ()],
    )


# How long one read-only git query inside a worktree may take. A handoff
# reading must not block a lane change, so it takes this default; a stop saves
# the tree's uncommitted work to disk and can afford the longer budget below.
_WORKTREE_GIT_READ_SECONDS = 10.0


def _worktree_git_read(
    worktree: Path, *arguments: str, timeout: float = _WORKTREE_GIT_READ_SECONDS
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    """Run one bounded, read-only git query inside an inherited worktree."""
    try:
        result = subprocess.run(
            ["git", *arguments],
            cwd=worktree,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        return result, detail or f"git {' '.join(arguments)} exited {result.returncode}"
    return result, None


def _inherited_worktree_reading(record: Mapping[str, Any]) -> str:
    """Describe a lane successor's retained worktree without blocking handoff."""
    taken_at = _utc_now()
    worktree_value = str(record.get("worktree") or "").strip()
    worktree = Path(worktree_value) if worktree_value else None
    lines = [
        "INHERITED WORKTREE READING (measured fact)",
        f"Reading taken at: {taken_at}",
        f"Worktree: {worktree_value or '(unset)'}",
    ]
    if worktree is None or not worktree.is_dir():
        return "\n".join(
            [
                *lines,
                "Inherited worktree could not be read.",
                "Reason: the recorded path does not exist or is not a directory.",
            ]
        )

    head_result, head_error = _worktree_git_read(
        worktree, "rev-parse", "--verify", "HEAD"
    )
    status_result, status_error = _worktree_git_read(
        worktree,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--no-renames",
    )
    summary_result, summary_error = _worktree_git_read(
        worktree,
        "diff",
        "--stat",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "HEAD",
        "--",
    )
    failure = head_error or status_error or summary_error
    if failure:
        return "\n".join(
            [
                *lines,
                "Inherited worktree could not be read.",
                f"Reason: {' '.join(str(failure).splitlines())}",
            ]
        )

    assert head_result is not None
    assert status_result is not None
    assert summary_result is not None
    head = head_result.stdout.strip()
    status = status_result.stdout.rstrip("\n")
    recorded_base = str(record.get("base_sha") or record.get("base") or "")
    lines.extend(
        [f"Head commit: {head}", f"Recorded base: {recorded_base or 'not recorded'}"]
    )
    if recorded_base:
        resolved_base = _resolve_commit(worktree, recorded_base)
        if not resolved_base:
            lines.append(
                "Head differs from recorded base: unknown; the recorded base could "
                f"not be resolved ({recorded_base!r} is not a commit)."
            )
        else:
            differs = "yes" if head != resolved_base else "no"
            lines.append(f"Head differs from recorded base: {differs}.")
    else:
        lines.append("Head differs from recorded base: unknown; no base was recorded.")

    if not status:
        lines.extend(
            [
                "Porcelain status: clean (no entries).",
                "Per-file change summary: no changes.",
            ]
        )
        return "\n".join(lines)

    lines.extend(["Porcelain status:", status, "Per-file change summary:"])
    summary = summary_result.stdout.rstrip("\n")
    if summary:
        lines.append(summary)
    untracked = [
        entry[3:]
        for entry in status.splitlines()
        if len(entry) >= 4 and entry.startswith("?? ")
    ]
    lines.extend(f"{path} | untracked" for path in untracked)
    if not summary and not untracked:
        lines.extend(
            f"{entry[3:]} | status {entry[:2]}"
            for entry in status.splitlines()
            if len(entry) >= 4
        )
    lines.append(
        "Checkpoint instruction: Commit the inherited changes before continuing; "
        "an inherited diff is the only copy of that work and a later refusal or "
        "death takes it."
    )
    return "\n".join(lines)


def _lane_prompt(
    record: Mapping[str, Any], advice: str, reason: str, *, continued: bool
) -> str:
    """Return either same-session advice or a complete fresh-start prompt."""
    if continued:
        return advice or f"Continue on the selected backend. Reason: {reason}"
    prompt_path = Path(str(record.get("prompt_path") or ""))
    if not prompt_path.is_file():
        raise CrewError(
            f"run {record.get('run_id')!r} needs a fresh session but its original "
            "prompt is unavailable"
        )
    original = prompt_path.read_text(encoding="utf-8")
    continuation = advice or "Continue the assigned work from its retained worktree."
    reading = _inherited_worktree_reading(record)
    return (
        f"{original.rstrip()}\n\n"
        "EXECUTION BACKEND CHANGED\n"
        f"Reason: {reason}\n\n"
        f"{reading}\n\n"
        "COORDINATOR ADVICE (instruction; passed through unchanged)\n"
        f"{continuation}"
    )


def _restate_time_fence(
    prompt: str,
    record: Mapping[str, Any],
    *,
    attempt_started_at: str,
    config: Mapping[str, Any] | None = None,
) -> str:
    """Restate the resumed attempt's own time fence on its launch prompt.

    The prompt a resumed attempt launches with — the same-session advice, or a
    fresh-start prompt — was composed for the attempt that already ended, so
    its fence names that attempt's clock. The resumed attempt is given its own
    launch instant, the deadline the recorded budget puts it under, and the
    hard stop the configured grace multiple sets from that same instant, so a
    resumed attempt states the continuation it is actually allowed rather than
    inheriting the first attempt's.
    """
    node = record.get("node")
    budget = ""
    if isinstance(node, Mapping):
        budget = str(node.get("time_budget") or "")
    if not budget:
        return prompt
    statement = time_fence_statement(
        time_budget=budget,
        launch_instant=attempt_started_at,
        grace_multiple=resolved_grace_multiple(config),
    )
    fence = f"FENCE — TIME (resumed attempt)\n  {statement}\n"
    if not prompt.strip():
        return fence
    return f"{prompt.rstrip()}\n\n{fence}"


def _lane_change_launch_failure(
    before: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    pid: int | None,
    log_path: Path | str | None,
) -> Mapping[str, Any] | None:
    """Whether this lane change's spawn started no worker, and why if it said so.

    A spawn that returns a pid is an accepted launch, not a started worker: the
    launch path records a failure on the run when the spawned process ended
    without reaching a model, and it returns the pid regardless. The receipt
    that writer adds is read first, because it names the cause; reading the
    run's launch failures before and after the spawn isolates the one this move
    caused from any an earlier attempt left.

    That receipt cannot be the only witness. The writer leaves the pointer
    untouched when it finds it already in the launch-failed phase, and that is
    exactly the state a lane change that failed once leaves behind, so a second
    attempt records nothing while still starting nothing. The launch path's own
    no-worker fact is therefore read as well: a spawn whose process is gone
    with its stream never begun reached no model. A launch that did reach one
    leaves either a live process or a stream with a byte in it, so this asks
    the same question the launch path asks rather than a second notion of a
    started worker.

    A run sitting in the launch-failed phase is a legitimate source for a move
    that does start a worker, so the phase alone is never the answer: only a
    spawn that left nothing running refuses the move.
    """
    recorded_before = before.get("launch_failures") or ()
    recorded_after = current.get("launch_failures") or ()
    if len(recorded_after) > len(recorded_before):
        newest = recorded_after[-1]
        return newest if isinstance(newest, Mapping) else {}
    if (
        str(current.get("phase") or "") == LAUNCH_FAILED_PHASE
        and str(before.get("phase") or "") != LAUNCH_FAILED_PHASE
    ):
        return {}
    if pid is not None and process_alive(pid) is False:
        stream = Path(str(log_path)) if log_path else None
        if not _stream_began(stream):
            return {}
    return None


def _refused_lane_change_result(
    record: Mapping[str, Any],
    destination: str,
    *,
    failure: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The result of a lane change whose launch started no worker.

    The pointer is left exactly as it was, so the four fields that name what
    the run is executing move nowhere: the backend, attempt, agent and dialect
    reported here are the source attempt's, not the destination's. The reason
    names why no worker started, taken from the launch-failure receipt the
    spawn recorded when it left any, so a reader meets the cause rather than a
    bare failure.
    """
    source = str(record.get("backend") or "")
    detail = str(
        (failure or {}).get("detail")
        or (failure or {}).get("kind")
        or (failure or {}).get("scheduler_reason")
        or ""
    ).strip()
    cause = f": {detail}" if detail else ""
    return {
        "ok": False,
        "run_id": str(record.get("run_id") or ""),
        "backend": source,
        "attempt": int(record.get("attempt") or 1),
        "agent": record.get("agent"),
        "dialect": record.get("dialect"),
        "reason": (
            f"the lane change to backend {destination!r} was accepted but started "
            f"no worker{cause}; the run stays on backend {source!r} at attempt "
            f"{int(record.get('attempt') or 0) or 1}, and no lane-change record "
            "was written"
        ),
    }


def change_lane(
    run_id: str,
    backend_name: str,
    reason: str,
    *,
    config: Mapping[str, Any],
    advice: str = "",
    estimated_hours: float | None = None,
    launch: bool = True,
    launcher=None,
) -> dict[str, Any]:
    """Relaunch one live run elsewhere without replacing its identity.

    A blocked resumption and a working-run redispatch deliberately meet here.
    The destination is fully resolved and budget-checked before the current
    process is stopped. The existing run id, node and worktree stay in place;
    only the execution attempt changes.

    ``estimated_hours`` replaces the estimate the run carried into this attempt
    and is recorded on the run, so an orchestrator can correct an estimate the
    original estimate cannot express without editing the source plan.
    """
    destination = str(backend_name).strip()
    explanation = str(reason).strip()
    if not destination:
        raise CrewError("changing a run's backend requires a destination backend")
    if not explanation:
        raise CrewError("changing a run's backend requires a reason")

    record = read_pointer(run_id)
    source = str(record.get("backend") or "")
    if destination == source:
        raise CrewError(
            f"run {run_id!r} already uses backend {destination!r}; resume it without "
            "a backend override"
        )
    if str(record.get("phase") or "") == "queued":
        # A queued request has never launched, so it names no prompt and no
        # worktree for this path to rebuild. Its move is the admission pass's
        # own recomposition, given the new backend: the recorded node and the
        # request's recorded dispatch options — its waivers among them — are
        # carried into the launch rather than a second prompt composed for an
        # attempt that has not started.
        from reckon.crew.queue_admission import move_queued_run

        return move_queued_run(
            run_id,
            destination,
            reason=explanation,
            config=config,
            launch=launch,
            launcher=launcher,
        )
    from reckon.serve import discovery_without_git_dates

    repository = Path(str(record.get("repo") or ".")).resolve()
    node = _recorded_task_node(record)
    if estimated_hours is not None:
        node.estimated_hours = float(estimated_hours)
    # This re-plan reads the project to place the run, exactly as a dispatch
    # preview does, so it answers from the working tree rather than waiting on
    # a history query: the document stamps it reads are display values.
    with discovery_without_git_dates():
        resolution = plan_dispatch(
            node=node,
            config=config,
            locked_decisions=node.requires_decisions,
            run_id=run_id,
            project=str(record.get("project") or ""),
            repo=repository,
            base=str(record.get("base_sha") or record.get("base") or "HEAD"),
            execution_override=bool(
                (record.get("execution_fit") or {}).get("override")
                if isinstance(record.get("execution_fit"), Mapping)
                else False
            ),
            backend_override=destination,
            session=str(record.get("session") or ""),
            # A lane change names its destination backend, so the picker has
            # nothing to select and asking it would only be refused.
            route="deterministic",
        )
    if not resolution.validation.ok:
        raise CrewError(
            f"run {run_id!r} cannot move to backend {destination!r} — "
            + "; ".join(
                f"{finding['property']}: {finding['detail']}"
                for finding in resolution.validation.findings
            )
        )
    lane_gate = resolution.lane_gate
    if lane_gate.get("state") in _LANE_GATE_WAITING_STATES:
        raise LanePaused(lane_gate)
    competence = resolution.competence or _competence_verdict(
        resolution=resolution,
        project=str(record.get("project") or ""),
        repo=repository,
    )
    if not competence["allowed"]:
        raise CompetenceLimit(competence)
    backend = resolution.backend_settings
    verdict = _budget_verdict(
        project=str(record.get("project") or ""),
        root=resolve_dispatch_ledger_root(
            resolution.authority
            or resolve_dispatch_authority(str(record.get("project") or ""), repository)
        ),
        config=config,
        backend_name=resolution.backend,
        backend=backend,
        purpose="dispatch",
        session=str(record.get("session") or "") or None,
        readings=_pace_readings(record),
    )
    if verdict["held"]:
        raise _actionable_budget_hold(verdict, config=config)

    source_launch = str(record.get("launch") or "")
    target_launch = resolution.launch
    source_harness = source_launch
    if source_launch == "cli":
        source_harness = str(record.get("dialect") or "")
        if not source_harness:
            source_harness = _backends.dialect_for(
                _backend_settings(record, config)
            ).name
    target_harness = target_launch
    if target_launch == "cli":
        target_harness = _backends.dialect_for(backend).name
    session = _current_harness_session(record, config=config)
    session_id = str(session.get("session_id") or "")
    continued = bool(
        session["resolved"]
        and source_launch == target_launch == "cli"
        and source_harness == target_harness
    )
    prompt = _lane_prompt(record, advice, explanation, continued=continued)
    attempt = int(record.get("attempt") or 1) + 1
    directory = run_dir(run_id)
    manifest_path = _recorded_manifest_path(record, run_id)
    prompt_path = directory / f"lane-change-{attempt}-prompt.txt"
    log_path = directory / f"lane-change-{attempt}.jsonl"
    stderr_path = directory / f"lane-change-{attempt}.stderr.log"
    final_path = directory / f"lane-change-{attempt}-final.txt"
    lane_change = {
        "from_backend": source,
        "to_backend": resolution.backend,
        "reason": explanation,
        "changed_at": _utc_now(),
        "from_harness": source_harness,
        "to_harness": target_harness,
        "session": "continued" if continued else "fresh",
        "session_id": session_id or None,
        "session_source": session.get("source"),
        "detail": (
            f"continued session {session_id!r} on harness {target_harness!r}"
            if continued
            else (
                "starting fresh because the session cannot follow the move from "
                f"harness {source_harness!r} to {target_harness!r}"
            )
        ),
    }
    # The prompt this attempt launches with was composed for the attempt that
    # already ended — the bare advice for a continued session, or the original
    # prompt with its original fence for a fresh one — so restating the fence
    # for the attempt now starting is what stops the worker reading the first
    # attempt's deadline. It is restated here, before the plan is composed,
    # because the composition appends what the launch adds to the prompt: a
    # lane that names its figures appends them to the text the plan carries,
    # and a fence restated at the file write instead would be appended to a
    # prompt the file already holds without — the worker would read the
    # figures, and no fence, or the fence and a second copy of the figures.
    prompt = _restate_time_fence(
        prompt,
        record,
        attempt_started_at=lane_change["changed_at"],
        config=config,
    )
    # An in-harness attempt is delegated, so its directive is the only place the
    # attempt identity can be carried: the harness exports this environment to
    # the task it spawns. Composed here so the preview and the persisted record
    # name the same environment the launch path attaches.
    directive_environment = _worker_runtime_environment(
        None,
        run_id=run_id,
        manifest_path=manifest_path,
        attempt_started_at=lane_change["changed_at"],
        coordinator_session=coordinator_session(record),
        claude_headers=False,
    )
    target_plan: _backends.LaunchPlan | None = None
    if target_launch == "cli":
        preflight_launch_command(resolution.backend, backend, fence=FENCE_WORKERS)
        target_plan = resolve_launch_executable(
            _backends.launch_plan(
                backend_name=resolution.backend,
                backend=backend,
                prompt=prompt,
                worktree=str(record.get("worktree") or "."),
                manifest_path=manifest_path,
                writable_directories=_fence_write_roots(
                    backend=backend,
                    repository=str(record.get("repo") or "."),
                    run_directory=directory,
                    manifest_path=manifest_path,
                    worktree=record.get("worktree"),
                    declared_write_paths=(record.get("node") or {}).get("write_paths")
                    or (),
                ),
                final_message_path=str(final_path),
                resume_session=session_id if continued else None,
                images=(record.get("node") or {}).get("images") or (),
                fence=FENCE_WORKERS,
                fence_config=config,
                worker_mcp_set=str((record.get("node") or {}).get("mcp_set") or ""),
                # The moved attempt runs the same node, so it keeps the role
                # the run was dispatched for across the lane change.
                behaviour_role=_pointer_role(record) or IMPLEMENT_ROLE,
                unmergeable_patterns=_resume_unmergeable_patterns(record),
                masked_paths=_shadow_masks_for_record(record),
            )
        )
        target_plan = _worker_runtime_plan(
            target_plan,
            run_id=run_id,
            manifest_path=manifest_path,
            attempt_started_at=lane_change["changed_at"],
            coordinator_session=coordinator_session(record),
        )
    preview: dict[str, Any] = {
        "run_id": run_id,
        "node": record.get("node"),
        "worktree": record.get("worktree"),
        "backend": resolution.backend,
        "launch": target_launch,
        "lane_change": lane_change,
    }
    if target_plan is not None:
        preview.update(target_plan.as_dict())
    else:
        preview["directive"] = {
            "attach_with": f"reckon crew attach --run {run_id} --task <task-id>",
            "environment": directive_environment,
            "prompt_path": str(prompt_path),
            "worktree": str(record.get("worktree") or ""),
        }
    # The launch path's refusals are read once, ahead of the preview return, so
    # a --print-only lane change names the refusal a real call would raise. The
    # resume sweep orders its own gates the same way — both ahead of its dry-run
    # branch — because a prediction that reads differently from the thing it
    # predicts is not a prediction. The stop a launch performs is a side effect
    # and stays below, where a preview cannot reach it.
    if (
        source_launch == "in-harness"
        and record.get("task")
        and str(record.get("phase") or "") not in _TERMINAL_RUN_PHASES
    ):
        raise CrewError(
            f"run {run_id!r} is attached to live harness task {record['task']!r}; "
            "cancel it in that harness before changing backend"
        )
    source_process_alive = (
        source_launch == "cli" and record_process_alive(record, process_alive) is True
    )
    if source_launch == "cli" and not source_process_alive:
        # "Not known to be alive" is not an observed end. A worker whose pointer
        # recorded no process, or whose pid this host cannot answer for, may
        # still be writing, so a fresh worker started over it is the collision
        # the stop below prevents — the same rule the resume door applies. The
        # reading is the sweep's own helper rather than a second composition of
        # it, so what counts as an observed end cannot drift between the two
        # doors, and the refusal names the reading it holds.
        from reckon.crew.resumption import _observed_end_refusal

        refusal = _observed_end_refusal(record)
        if refusal is not None:
            raise refusal

    if not launch:
        return preview

    if source_process_alive:
        _signal_process_group(
            int(record["pid"]),
            record.get("pid_start_time"),
            run_dir=directory,
            reason="lane-change",
        )

    directory.mkdir(parents=True, exist_ok=True)
    # The worker reads this file as its prompt, so it is written from the text
    # the plan carries once the plan is composed — the restated fence above,
    # plus whatever the composition added to it, which for a lane that names
    # its figures is the listing of that run's figures. An in-harness attempt
    # composes no plan and writes the prompt it holds uncomposed, as before.
    prompt_path.write_text(
        (target_plan.stdin_text or target_plan.prompt)
        if target_plan is not None
        else prompt,
        encoding="utf-8",
    )
    # The move relaunches a worker over the same manifest path, so a done word
    # the previous attempt left would be read as this attempt's delivery on the
    # worker's first edit. Clear it before the new worker spawns.
    from reckon.crew.resumption import _reset_delivered_manifest_status

    _reset_delivered_manifest_status(run_id, record)

    spawned_pid: int | None = None
    if target_plan is not None:
        spawn = launcher or _spawn
        spawned_pid = spawn(
            target_plan,
            log_path=log_path,
            stderr_path=stderr_path,
            prompt_path=prompt_path,
        )
        # A spawn that returned a pid is a supervisor that exists, not a worker
        # that started: the launch path records a launch failure on the run
        # when the process it started ended without reaching a model, and
        # returns the pid regardless. The pointer move is committed only when
        # the spawn left no such receipt, so a lane change that ran nowhere
        # leaves the run on the backend and attempt it is actually executing.
        failure = _lane_change_launch_failure(
            record,
            read_pointer(run_id),
            pid=spawned_pid,
            log_path=log_path,
        )
        if failure is not None:
            return _refused_lane_change_result(
                record, resolution.backend, failure=failure
            )

    def move(current: dict[str, Any]) -> dict[str, Any]:
        if str(current.get("worktree") or "") != str(record.get("worktree") or ""):
            raise CrewError(f"run {run_id!r} changed worktree during its lane change")
        if isinstance(current.get("node"), dict):
            current["node"]["estimated_hours"] = node.estimated_hours
        history = [dict(item) for item in current.get("lane_changes") or ()]
        history.append(lane_change)
        lineage = {
            "kind": "lane-change",
            "attempt": attempt,
            "root_run_id": run_id,
            "lanes": history,
        }
        current.update(
            {
                "backend": resolution.backend,
                "route": getattr(resolution, "route", current.get("route")),
                "route_override": getattr(
                    resolution, "route_override", current.get("route_override")
                ),
                "launch": target_launch,
                "sandbox": backend.get("sandbox"),
                "sandbox_write_roots": (
                    None
                    if resolution.sandbox_write_roots is None
                    else [str(path) for path in resolution.sandbox_write_roots]
                ),
                "session_reuse_capable": bool(backend.get("session_reuse")),
                "session_resumed": _launched_prior_session(target_plan) is not None,
                "agent": _stamp_agent_display(
                    _agent_configuration(resolution.backend, target_launch, backend),
                    backend,
                ),
                "attempt": attempt,
                "attempt_kind": "lane-change",
                "attempt_started_at": lane_change["changed_at"],
                "estimated_hours": node.estimated_hours,
                "phase": "working" if target_plan is not None else "starting",
                "session_id": session_id if continued else None,
                "session_harness": target_harness if continued else None,
                "session_model": backend.get("model") if continued else None,
                "pid": spawned_pid,
                "pid_start_time": (
                    _process_start_time(spawned_pid)
                    if spawned_pid is not None
                    else None
                ),
                "task": None,
                "prompt_path": str(prompt_path),
                "log_path": str(log_path),
                "stderr_path": str(stderr_path),
                "final_message_path": str(final_path),
                "manifest_baseline_mtime_ns": _manifest_mtime_ns(
                    current.get("manifest_path") or ""
                ),
                "budget": _backends.unknown_budget("no events yet on the new lane"),
                "lane_change": lane_change,
                "lane_changes": history,
                "lineage": lineage,
            }
        )
        _carry_fence_unprotected(current, target_plan, config)
        # The fence flag follows the attempt the lane change just launched. A
        # CLI run moved to an in-harness backend composes no fence at all, so
        # the flag must fall false rather than carry the prior attempt's true
        # beside the absent removed-defaults list.
        current["fenced"] = _plan_composed_the_fence(target_plan)
        if target_plan is not None:
            current.update(
                {
                    "argv": list(target_plan.argv),
                    "command": str(target_plan.argv[0]),
                    "dialect": target_plan.dialect,
                    # The move's own resolution, so a resume of the moved run
                    # searches the destination lane's declared directories
                    # rather than the ones its previous attempt used.
                    "backend_search_path": list(target_plan.backend_search_path),
                }
            )
            current.pop("directive", None)
        else:
            current.update(
                {
                    "argv": None,
                    "command": None,
                    "dialect": None,
                    # No plan was composed, so nothing was searched through a
                    # declared path; a later move back to a cli lane resolves
                    # the destination's declaration from the config.
                    "backend_search_path": None,
                    "directive": {
                        "attach_with": (
                            f"reckon crew attach --run {run_id} --task <task-id>"
                        ),
                        "fences": {
                            "delivery": str(current.get("manifest_path") or ""),
                            "evidence": node.done_when,
                            "scope": list(node.write_paths),
                            "time": node.time_budget,
                        },
                        "environment": directive_environment,
                        "prompt_path": str(prompt_path),
                        "sandbox": {
                            "tier": backend.get("sandbox"),
                            "write_roots": current["sandbox_write_roots"],
                        },
                        "worktree": str(current.get("worktree") or ""),
                    },
                }
            )
        return current

    return _mutate_pointer(run_id, move)


def terminate(
    run_id: str, *, reason: str = "", session: str | None = None
) -> dict[str, Any]:
    """End a run's whole process tree, and record what was ended.

    A process that ignores SIGTERM is still the run's process, and a discard
    refuses while a recorded pid is alive, so the graceful signal is followed by
    a bounded escalation to SIGKILL and a second bounded wait. The escalation
    re-walks the run's own tree rather than signalling the survivors by pid: the
    walk is what bounds the reach to the run, so a pid from a stale survivor
    list can never be signalled after the kernel has reused it.

    The recorded pid names the supervisor for a supervised launch, and a
    supervisor that has already exited leaves its worker running — reparented
    to init, outside any process group this command can signal. So the signal
    reaches the run's own processes rather than one pid: the worker under the
    supervisor by descent, and any process whose environment names the run, so
    a worker the kernel moved is ended too. A process that merely holds the
    run's worktree as its working directory carries no ownership mark and is
    reported but never signalled.
    """

    def stop(record: dict[str, Any]) -> dict[str, Any]:
        from reckon.crew.recovery_liveness import (
            _record_is_known_foreign,
            launcher_host_is_gone,
        )
        from reckon.crew.process_signal import cancel_placed_step

        foreign = _record_is_known_foreign(record)
        if foreign and not launcher_host_is_gone(record):
            raise CrewError(
                f"run {run_id!r} launched on {record.get('launcher_host')}: "
                "scheduler has not established its worker is gone; stop it there"
            )
        run_directory = run_dir(run_id)
        recorded_pid = record.get("pid")
        project = str(record.get("project") or "") or None
        start_time = record.get("pid_start_time")
        # The tree is read before anything is signalled. A worker that keeps
        # working up to the signal, or that clears its own tree while dying,
        # is preserved only by a read that precedes it, and the saved diff is
        # the only account of whose work the next attempt inherits.
        record["stopped_attempt_work"] = _preserve_stopped_worktree(
            run_directory, record
        )
        # Resolve the run's whole tree before signalling, so the set this
        # command ends is the set it reports. A process the kernel reparented
        # away from its supervisor is reached by the run's environment mark
        # rather than by descent, which is why the resolution is the run's own
        # rather than the recorded pid's.
        # Foreign pids can collide with unrelated local processes. The
        # scheduler settles the remote end without probing or signalling them.
        step_stop: dict[str, Any] | None = None
        if foreign:
            target_pids = []
            ended = []
            alive_after = []
            killed = []
        else:
            target_pids = _run_process_pids(
                int(recorded_pid) if recorded_pid else None,
                run_id=run_id,
                run_dir=run_directory,
                expected_start_time=start_time,
            )
            # A recorded pid that still names a process goes through the
            # identity-checked signal: it refuses a pid the kernel has since
            # recycled rather than signalling an unrelated process. A recorded
            # start tick alone is not a reason to take that path — it is evidence
            # about a process the table no longer holds, where there is no identity
            # left to protect. A supervisor that has already exited leaves exactly
            # that record, so taking the identity-checked path on the tick alone
            # would refuse, or fail a group lookup for a pid with no process, and
            # never reap the worker it left reparented to init — which the run's
            # environment mark reaches.
            if recorded_pid and process_alive(int(recorded_pid)) is True:
                ended = _signal_process_group(
                    int(recorded_pid),
                    record.get("pid_start_time"),
                    run_dir=run_directory,
                    reason="run-stop",
                    project=project,
                )
            else:
                ended = signal_worker(
                    0,
                    signal.SIGTERM,
                    reason="run-stop",
                    run_dir=run_directory,
                    project=project,
                    run_id=run_id,
                    reach_run=True,
                )
                if not ended and not recorded_pid:
                    raise CrewError(f"run {run_id!r} has no process to stop")
            # A placed worker's own worker runs on the node the allocation is
            # held on, so no signal sent here reaches it and the step client
            # waits for that step rather than ending with the signal. The step
            # is ended where the scheduler holds it, before the wait below, so
            # a client that was waiting on the step exits within the same
            # bound rather than outliving the stop.
            step_stop = cancel_placed_step(run_directory)
            alive_after = _await_run_processes_gone(
                int(recorded_pid) if recorded_pid else None,
                run_id=run_id,
                run_dir=run_directory,
                expected_start_time=start_time,
            )
            killed: list[int] = []
            if alive_after:
                killed = _escalate_run_stop(
                    recorded_pid,
                    start_time,
                    run_id=run_id,
                    run_directory=run_directory,
                    project=project,
                )
                alive_after = _await_run_processes_gone(
                    int(recorded_pid) if recorded_pid else None,
                    run_id=run_id,
                    run_dir=run_directory,
                    expected_start_time=start_time,
                )
        worktree = str(record.get("worktree") or "")
        holders = _processes_holding(Path(worktree)) if worktree else []
        record["target_pids"] = target_pids
        record["ended_pids"] = ended
        record["killed_pids"] = killed
        record["alive_after"] = alive_after
        record["held_by"] = holders
        # A step that was still listed after the bound is not a detail: it is
        # work of this run that is still running where this host cannot see it,
        # so the run records why it cannot be resumed rather than only what the
        # stop did to the local tree.
        step_unsettled = (
            step_stop is not None and step_stop.get("surviving") is not False
        )
        if step_stop is not None:
            record["step_stop"] = step_stop
        if step_unsettled:
            record["stop_reason"] = (
                f"step {step_stop['step']} outlived the stop; "
                f"end it with `{step_stop['command']}` before resuming"
                if step_stop.get("surviving") is True
                else (
                    f"step {step_stop['step']} could not be observed after the "
                    f"stop; end it with `{step_stop['command']}` before resuming"
                )
            )
        if alive_after:
            record["detail"] = (
                f"run {run_id}: SIGTERM sent to {len(ended)} of "
                f"{len(target_pids)} process(es) {target_pids}; SIGKILL sent to "
                f"{len(killed)} after the {_STOP_SETTLE_SECONDS:g}s grace; "
                f"{len(alive_after)} still alive afterwards: {alive_after}"
            )
        elif killed:
            record["detail"] = (
                f"run {run_id} ended: SIGTERM sent to {len(ended)} of "
                f"{len(target_pids)} process(es) {target_pids}; SIGKILL sent to "
                f"{len(killed)} that ignored the {_STOP_SETTLE_SECONDS:g}s grace "
                f"({killed})"
            )
        else:
            record["detail"] = (
                f"run {run_id} ended: SIGTERM sent to {len(ended)} process(es) "
                f"{target_pids}"
            )
        if holders:
            record["detail"] += (
                f"; {len(holders)} process(es) hold the worktree with no "
                "ownership mark and were left alive"
            )
        if step_stop is not None:
            record["detail"] += f"; {step_stop['detail']}"
        record["phase"] = "stopped"
        record["stopped_at"] = _utc_now()
        # A stop owns the wait when its supervisor was ended before it could
        # file an exit. The receipt is written only after the whole tree is
        # gone; a surviving worker must keep every resume door closed, and so
        # must an unsettled step — a receipt says an end was observed, which a
        # step still running elsewhere contradicts.
        record["stop_exit_recorded"] = (
            _record_stopped_attempt_exit(run_id, record)
            if not alive_after and not step_unsettled
            else False
        )
        if not alive_after and not step_unsettled and not record["stop_exit_recorded"]:
            record["detail"] += "; the stopped attempt's exit could not be recorded"
        # The result a caller prints and the record it reads back both carry
        # what happened to the tree, so neither has to be opened to know
        # whether the stopped attempt's work was kept.
        record["detail"] += f"; {record['stopped_attempt_work']['detail']}"
        return record

    result = _mutate_pointer(run_id, stop)
    # A started section stays out of the automatic fill until a coordinator
    # dispatches it again, exactly as a dropped request does. The stop already
    # happened, so a record that cannot be written is reported beside the
    # outcome rather than raised: the run must not read as unstopped.
    from reckon.crew import removals

    try:
        removal = removals.record_for_request(
            result, kind=removals.KIND_STOP, reason=reason, session=session
        )
    except Exception as error:  # noqa: BLE001 - the stop stands either way
        removal = None
        result["removal_error"] = str(error)
    if removal is not None:
        result["removal"] = removal
    return result


def _record_stopped_attempt_exit(run_id: str, record: Mapping[str, Any]) -> bool:
    """Keep the attempt's own end, or file the end observed by crew stop."""
    from reckon.crew.dispatch_launch import (
        EXIT_RECORD_NAME,
        _supervisor_exit_record,
        _supervisor_write,
    )
    from reckon.crew.process_signal import _recorded_worker_pid
    from reckon.crew.recovery_liveness import (
        _current_attempt_number,
        _record_is_known_foreign,
        _run_exit_record,
        launcher_host_is_gone,
    )

    if _record_is_known_foreign(record) and not launcher_host_is_gone(record):
        return False
    directory = run_dir(run_id)
    attempt = _current_attempt_number(record) or 1
    name = f"attempt-{attempt}-{EXIT_RECORD_NAME}"
    # The supervisor may have completed its wait before the stop finished.
    # Its immutable receipt stays at its own attempt number, rather than
    # allocating a second attempt for a second observation of the same end.
    receipt = _run_exit_record(record, name, require_run_id=True)
    if receipt is None and (directory / name).exists():
        return False
    if receipt is None:
        canonical = _run_exit_record(record, require_run_id=True)
        if canonical is not None and canonical.get("attempt") == attempt:
            receipt = canonical
    if receipt is None:
        receipt = _supervisor_exit_record(
            run_id=run_id,
            attempt=attempt,
            worker_pid=_recorded_worker_pid(directory),
            launched_at=str(record.get("attempt_started_at") or ""),
            status=None,
            run_directory=directory,
            ended_pids=list(record.get("ended_pids") or []),
        ) | {
            "recorded_by": "crew-stop",
            "reason": "run-stop",
            "detail": f"crew stop observed the process tree gone; {record['detail']}",
        }
    receipt = receipt | {
        "stop": {"reason": "run-stop", "stopped_at": record["stopped_at"]}
    }
    if "launcher_host_observation" in record:
        receipt["launcher_host_observation"] = record["launcher_host_observation"]
    if not (directory / name).exists() and not _supervisor_write(
        directory / name, receipt
    ):
        return False
    return _supervisor_write(directory / EXIT_RECORD_NAME, receipt)


# How long ``crew stop`` waits for the run's processes to leave the table before
# it reports the survivors. Bounded so the command never hangs on a worker that
# ignores SIGTERM.
_STOP_SETTLE_SECONDS = 2.0
_STOP_SETTLE_POLL_SECONDS = 0.02

# The attempt's uncommitted work is written under this name in its run
# directory, numbered by the attempt that held it so a later stop of a later
# attempt cannot overwrite what an earlier one left behind.
_STOPPED_ATTEMPT_DIFF_NAME = "stopped-attempt-{number}.diff"

# The stop reads the tree to keep the work in it, so it waits longer than a
# handoff reading: shared storage that stalls for more than the default ten
# seconds is exactly when an uncommitted diff is worth saving, and a read that
# gave up there would report the tree unreadable and keep nothing.
_STOP_WORKTREE_GIT_TIMEOUT_SECONDS = 60.0


def _stopped_attempt_diff_path(run_directory: Path, attempt: int) -> Path:
    """The first free ``stopped-attempt-<n>.diff`` at or above ``attempt``."""
    number = max(1, attempt)
    while (run_directory / _STOPPED_ATTEMPT_DIFF_NAME.format(number=number)).exists():
        number += 1
    return run_directory / _STOPPED_ATTEMPT_DIFF_NAME.format(number=number)


def _preserve_stopped_worktree(
    run_directory: Path, record: Mapping[str, Any]
) -> dict[str, Any]:
    """Write a stopped attempt's uncommitted work into its run directory.

    The tracked changes are kept verbatim from ``git diff HEAD``, read with the
    same flags the worktree release uses to save residue so the section above
    the untracked names is the patch a reader can apply on its own. The names of
    untracked files follow it as comment lines, because their content is not in
    the diff and a reader needs to know the tree held more than the patch
    carries.

    Three outcomes are reported rather than raised, because the stop proceeds
    whatever the tree does: the work was saved and where, the tree was clean so
    nothing was written, or the tree could not be read and is named with the
    reason. A run whose record names no worktree has none to preserve.

    The release's own residue capture (:func:`reckon.crew.routing.
    _save_and_release_worktree`) is not the owner this can call: it saves and
    then clears the tree, and it refuses a live worktree outright, which is
    exactly what a run being stopped still is. A stop must leave the tree for
    the next attempt, so only the read half is shared here.
    """
    worktree = str(record.get("worktree") or "")
    if not worktree:
        return {
            "state": "no-worktree",
            "worktree": None,
            "path": None,
            "detail": "the run records no worktree, so no uncommitted work was saved",
        }
    tree = Path(worktree)
    try:
        attempt = int(record.get("attempt") or 1)
    except (TypeError, ValueError):
        attempt = 1
    diff_result, diff_error = _worktree_git_read(
        tree,
        "diff",
        "HEAD",
        "--binary",
        "--no-ext-diff",
        "--no-renames",
        "--",
        timeout=_STOP_WORKTREE_GIT_TIMEOUT_SECONDS,
    )
    listed, listed_error = _worktree_git_read(
        tree,
        "ls-files",
        "--others",
        "--exclude-standard",
        timeout=_STOP_WORKTREE_GIT_TIMEOUT_SECONDS,
    )
    if diff_error or listed_error or diff_result is None or listed is None:
        reason = diff_error or listed_error or "git returned no reading"
        return {
            "state": "unreadable",
            "worktree": worktree,
            "path": None,
            "detail": (
                f"the worktree {worktree!r} could not be read ({reason}), so its "
                "uncommitted work was not saved; the stop proceeded"
            ),
        }
    tracked = diff_result.stdout
    untracked = [line for line in listed.stdout.splitlines() if line.strip()]
    if not tracked.strip() and not untracked:
        return {
            "state": "clean",
            "worktree": worktree,
            "path": None,
            "detail": (
                f"the worktree {worktree!r} held no uncommitted changes, so no "
                "diff was written"
            ),
        }
    path = _stopped_attempt_diff_path(run_directory, attempt)
    body = tracked if tracked.strip() else ""
    if body and not body.endswith("\n"):
        body += "\n"
    if untracked:
        body += (
            f"\n# stopped attempt {attempt}: untracked files, whose content is "
            "not in the diff above\n"
        )
        body += "".join(f"#   {name}\n" for name in untracked)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    except OSError as exc:
        return {
            "state": "unreadable",
            "worktree": worktree,
            "path": None,
            "detail": (
                f"the worktree {worktree!r} could not be saved to a diff "
                f"({exc}), so its uncommitted work was not kept; the stop "
                "proceeded"
            ),
        }
    return {
        "state": "saved",
        "worktree": worktree,
        "path": str(path),
        "detail": (
            f"the worktree {worktree!r} held uncommitted work, saved to "
            f"{str(path)!r} before the stop signalled"
            + (
                f" with {len(untracked)} untracked file name(s) beside it"
                if untracked
                else ""
            )
        ),
    }


def _await_run_processes_gone(
    pid: int | None,
    *,
    run_id: str,
    run_dir: Any,
    expected_start_time: Any = None,
) -> list[int]:
    """Poll until the run's processes are gone, and name any that remain.

    A signal is a request, not a fact: a process ends when the kernel schedules
    its handler. The wait is bounded, and its result is the survivors a reader
    must see rather than an assumed success.
    """
    import time as _time

    deadline = _time.monotonic() + _STOP_SETTLE_SECONDS
    while True:
        remaining = [
            candidate
            for candidate in _run_process_pids(
                pid,
                run_id=run_id,
                run_dir=run_dir,
                expected_start_time=expected_start_time,
            )
            if process_alive(candidate) is True
        ]
        if not remaining or _time.monotonic() >= deadline:
            return remaining
        _time.sleep(_STOP_SETTLE_POLL_SECONDS)


def _escalate_run_stop(
    recorded_pid: Any,
    expected_start_time: Any,
    *,
    run_id: str,
    run_directory: Any,
    project: str | None,
) -> list[int]:
    """SIGKILL whatever of the run survived the graceful signal.

    The escalation walks the run's own tree again rather than signalling a
    survivor list by pid. The walk is what bounds the reach to the run, so a pid
    carried in a stale list can never be signalled after the kernel has reused
    it for unrelated work. The recorded pid goes through the identity-checked
    path only while it still names its own process, which is the guard the
    graceful signal already uses.
    """
    if recorded_pid and process_alive(int(recorded_pid)) is True:
        return _signal_process_group(
            int(recorded_pid),
            expected_start_time,
            reason="run-stop-escalation",
            run_dir=run_directory,
            project=project,
            sig=signal.SIGKILL,
        )
    delivered = signal_worker(
        0,
        signal.SIGKILL,
        reason="run-stop-escalation",
        run_dir=run_directory,
        project=project,
        run_id=run_id,
        reach_run=True,
    )
    return list(delivered) if isinstance(delivered, list) else []


def record_resumption(
    run_id: str,
    *,
    pid: int,
    attempt: int | None = None,
    turn: int,
    log_path: str | Path,
    stderr_path: str | Path,
    attempt_started_at: str = "",
    manifest_baseline_mtime_ns: int | None = None,
) -> dict[str, Any]:
    """Record a launched resumption without overwriting newer observations."""

    def resume(record: dict[str, Any]) -> dict[str, Any]:
        from reckon.crew.resumption import RESUME_LAUNCH_IN_FLIGHT, resolve_session

        prior_session_resumed = record.get("session_resumed")
        if prior_session_resumed is None:
            prior_session_resumed = resolve_session(run_id, record=record)["resolved"]
        current_attempt = bool(
            attempt_started_at or manifest_baseline_mtime_ns is not None
        )
        # The attempt is recorded now, so the launch is no longer in flight.
        record.pop(RESUME_LAUNCH_IN_FLIGHT, None)
        record.update(
            {
                "pid": pid,
                "pid_start_time": _process_start_time(pid),
                "phase": "working",
                "attempt": (
                    int(attempt)
                    if attempt is not None
                    else int(record.get("attempt") or 1) + 1
                ),
                "attempt_kind": "resume",
                # This attempt's worker was issued its pid by the machine
                # running this write, so the pointer names that machine from
                # here on. A resume re-issues the pid, and a pid is meaningful
                # only on the host that issued it: carrying the dispatch host
                # forward leaves no host able to prove the worker dead, and
                # every later resume is then refused as liveness unknown.
                "launcher_host": socket.gethostname(),
                # A harness change may require a fresh session even though
                # this attempt was requested through the resume command.
                "session_resumed": bool(prior_session_resumed),
                "attempt_started_at": attempt_started_at or _utc_now(),
                "manifest_baseline_mtime_ns": (
                    _manifest_mtime_ns(record.get("manifest_path") or "")
                    if manifest_baseline_mtime_ns is None
                    else manifest_baseline_mtime_ns
                ),
                "resumed_turn": turn,
                "log_path": (
                    str(log_path) if current_attempt else record.get("log_path")
                ),
                "stderr_path": str(stderr_path),
                # A new attempt has made no observations, so it must not inherit
                # the previous attempt's folded budget observation: a refusal
                # folded from the superseded stream would otherwise short-circuit
                # the refusal classifier before it reads the live resume stream.
                # The honest unknown-headroom state keeps the reader on the
                # stream that is actually running.
                "budget": _backends.unknown_budget(
                    "no events yet on the resumed attempt"
                ),
            }
        )
        return record

    return _mutate_pointer(run_id, resume)


from .dispatch_admission import (  # noqa: E402
    LanePaused,
    _LANE_GATE_WAITING_STATES,
    _actionable_budget_hold,
    _dispatch_lane_gate,
    _fence_write_roots,
)

from .dispatch_launch import (  # noqa: E402
    LAUNCH_FAILED_PHASE,
    WORKER_RECORD_NAME,
    LaunchResolutionError,
    _empty_stream_launch_failure,
    _launched_prior_session,
    _plan_composed_the_fence,
    _spawn,
    _stream_began,
    _worker_runtime_environment,
    _worker_runtime_plan,
    coordinator_session,
    harness_command_index,
    preflight_launch_command,
    resolve_backend_placement,
    resolve_launch_executable,
)

from .dispatch_peer import (  # noqa: E402
    _stamp_agent_display,
)

from .dispatch_plan import (  # noqa: E402
    _carry_declared_gate_documents,
    plan_dispatch,
)

from .dispatch_sections import (  # noqa: E402
    project_mount_repository,
    resolve_project_repository,
)


def _resume_unmergeable_patterns(record: Mapping[str, Any]) -> tuple[str, ...]:
    """The patterns a resumed worker's fence seals when it declares no writes.

    A resumed attempt runs where its dispatch ran, so it is fenced the same way:
    a node that declared write paths seals none of them, and a node that
    declared none seals the paths git cannot merge inside its own worktree.
    """
    if (record.get("node") or {}).get("write_paths"):
        return ()
    return unmergeable_patterns(
        str(record.get("project") or "") or None,
        Path(str(record.get("repo") or ".")),
    )
