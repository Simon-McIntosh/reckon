"""Measure an accepted delivery at the merge it will publish.

A plan can reserve landing for its coordinator through its locked ``landing``
decision with choice ``manual`` or ``coordinator``. This uses the decision store
so prose describing a manual-landing test cannot itself disable automation.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from reckon.crew import landing_measure, merge, runs
from reckon.crew.node import CrewError

#: The merged-gate verdicts a landing accepts: a gate that passed at the merged
#: head, and one that could not run there because the run declared it for an
#: environment this repository does not hold. The excuse is a verdict rather
#: than an absent one, so a single field carries it and every landing path reads
#: that field the same way instead of one accepting an empty result and another
#: demanding a pass.
ACCEPTED_GATE_VERDICTS: tuple[str, ...] = ("passed", "excused")


def gate_report_refusal(report: Mapping[str, Any]) -> str:
    """Why a merged-gate report does not permit landing, or "" when it does."""
    verdict = str(report.get("integrated_verdict") or "").strip().lower()
    if verdict in ACCEPTED_GATE_VERDICTS:
        return ""
    return str(
        report.get("reason")
        or report.get("finding")
        or "the integrated gate did not pass at the merged head"
    )


def excuse_gate_report(
    pointer: Mapping[str, Any], report: Mapping[str, Any]
) -> dict[str, Any]:
    """Record a gate measured elsewhere under the excused verdict, or return it.

    A gate the base revision does not hold cannot measure anything the merge
    could break, so its absence is not a merge finding (see
    :func:`_declared_elsewhere`). Every landing path reaches that gate through a
    different runner, so the excuse is applied here to whichever report they
    hold and recorded as the one verdict both read. A report that is already
    accepted, or one cut short by its bound, is returned unchanged: an excuse
    names an environment, never a measurement that ran out of time.
    """
    verdict = str(report.get("integrated_verdict") or "").strip().lower()
    if verdict in ACCEPTED_GATE_VERDICTS or report.get("timed_out"):
        return dict(report)
    reason = _declared_elsewhere(
        pointer,
        str(report.get("integrated_revision") or ""),
        str(report.get("gate_command") or ""),
    )
    if not reason:
        return dict(report)
    return {
        **report,
        "integrated_verdict": "excused",
        "measured_elsewhere": reason,
        "reason": reason,
        "ok": True,
    }


def manual_landing_reason(pointer: Mapping[str, Any]) -> str:
    """Read the explicit reservation of the landing decision."""
    from reckon import _store

    node = pointer.get("node") or {}
    plan = str(node.get("plan") or "")
    if not plan:
        return ""
    state, _ = _store.read_plan(str(pointer["project"]), plan, pointer.get("repo"))
    decision = (state.get("decisions") or {}).get("landing") or {}
    if str(decision.get("choice") or "").lower() in {"manual", "coordinator"}:
        return "the plan reserves landing for its coordinator: " + str(
            decision.get("rationale") or "the coordinator lands this run by hand"
        )
    return ""


def prepare_landing(
    pointer: Mapping[str, Any],
    head: str,
    gate_check: Mapping[str, Any],
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Check every owed review and the merged gate before promotion writes."""
    from reckon.crew import queue_landing

    project, run_id = str(pointer["project"]), str(pointer["run_id"])
    tree = Path(str(pointer.get("worktree") or pointer["repo"]))
    for tier in queue_landing._owed_review_tiers(pointer):
        review, stale = queue_landing._review_for_tier(
            project, run_id, head, tree, tier
        )
        if stale or not queue_landing._review_tier_is_complete(tier, review):
            if tier == queue_landing.FIGURE_REVIEW_TIER:
                # The figure guard names the record, the head it covers and the
                # measure that failed: a run with no figure review, one whose
                # review judged an earlier head, and one whose review missed a
                # figure rubric field must not read as one refusal.
                raise CrewError(
                    queue_landing.figure_review_refusal(
                        project, run_id, head, tree=tree
                    )
                )
            raise CrewError(f"the stored {tier} review does not accept this head")
    repo = Path(str(pointer["repo"]))
    primary = merge._rev_parse(repo, "HEAD")
    candidate = merge.build_merge_commit(
        repo,
        primary,
        head,
        "merge: integrate the reviewed delivery",
        "Combine the accepted delivery with the pinned primary for gate verification.",
    )
    return replay_candidate(pointer, candidate, gate_check, config=config)


def replay_candidate(
    pointer: Mapping[str, Any],
    candidate: str,
    gate_check: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the recorded gate in the partition's own checkout of this candidate."""
    from reckon import flight
    from reckon.crew.promotion_gate import (
        _merged_gate_finding,
        _rewrite_worktree_roots,
        _unused_log_path,
        recorded_gate_trees,
    )

    repo = Path(str(pointer["repo"]))
    project, run_id = str(pointer["project"]), str(pointer["run_id"])
    if config is None:
        config = flight.resolve(project, checkout_path=str(repo)).config
    landing = config.get("landing") or {}
    timeout = landing_measure.measure_timeout(config)
    partition = str(landing.get("measure_partition") or "all_debug")
    long_partition = str(landing.get("measure_long_partition") or "rigel")
    command, roots = _rewrite_worktree_roots(
        str(gate_check.get("command") or ""),
        roots=(
            *(str(pointer.get(key) or "") for key in ("worktree", "repo")),
            *recorded_gate_trees(gate_check),
        ),
        checkout=Path("."),
    )
    if not command.strip():
        raise CrewError("the run records no gate command to measure at the merge")
    from reckon.crew.manifest_faults import (
        detached_submission,
        detached_submission_reason,
        gate_command_sentence,
    )

    recorded_command = str(gate_check.get("command") or command)
    sentence = gate_command_sentence(command)
    submission = detached_submission(command)
    if sentence is not None or submission:
        # Neither a description nor a batch submission measures the merged
        # head: a sentence reports a result rather than naming a program, so a
        # shell would start its first word as one, and an ``sbatch`` submission
        # exits once the job is queued. Nothing is run in either case.
        if sentence is not None:
            why = (
                f"the run records no runnable gate: the tests: line {sentence!r} "
                "is a sentence rather than a command. It reports the check's "
                "result instead of naming the program and arguments that "
                "produced it, so nothing was started here; running the "
                "description would report a failure the merged revision did not "
                "cause"
            )
        else:
            why = detached_submission_reason(recorded_command, submission)
        report = {
            "base_verdict": "passed",
            "integrated_revision": candidate,
            "integrated_verdict": "unmeasured",
            "exit_status": None,
            "failure_ids": [],
            "gate_command": recorded_command,
            "replayed_command": "",
            "worktree_roots_rewritten": list(roots),
            "measure_partition": None,
            "log_path": None,
            "ran": False,
            "timed_out": False,
            "ok": False,
            "reason": f"{landing_measure.MERGED_GATE_COULD_NOT_START}: {why}",
            "finding": {
                "base_verdict": "passed",
                "integrated_verdict": "unmeasured",
                "integrated_revision": candidate,
                "reason": sentence or submission,
                "message": (
                    "nothing was measured at the merged revision "
                    f"{candidate[:12]}: {why}. This is not a finding about the "
                    "merge"
                ),
                "gate_not_started": True,
            },
        }
        if submission:
            report["detached_submission"] = submission
        directory = runs.run_dir(run_id) / "review-landing"
        runs._write_json(directory / "gate-report.json", report)
        return report
    # A shell preserves the recorded command's operators and assignments. The
    # partition runner extracts the pinned revision on its own node, so a
    # node-local checkout is never passed to a different allocation as chdir.
    runner = landing_measure._partition_runner(
        landing_measure._RUN,
        repo=repo,
        base_tree=repo,
        base_sha=candidate,
        head_sha=candidate,
        partition=partition,
        long_partition=long_partition,
        test_files=(),
        config=config,
    )
    runner.partitioned = True
    directory = runs.run_dir(run_id) / "review-landing"
    log = _unused_log_path(directory / f"gate-{candidate}.log")
    arm = landing_measure._arm(
        ["sh", "-c", command],
        repo,
        log,
        runner,
        timeout,
    )
    unmeasured = arm.unmeasured_reason
    verdict = (
        "unmeasured"
        if unmeasured
        else "passed"
        if arm.readable and arm.exit_status == 0
        else "failed"
        if arm.readable
        else "not-run"
    )
    measured_elsewhere = (
        ""
        if verdict == "passed" or arm.timed_out
        else _declared_elsewhere(pointer, candidate, command)
    )
    if measured_elsewhere:
        # The verdict every landing path reads. A gate that cannot run here
        # because the repository never held what it measures is excused, not
        # passed: the record keeps that distinction while both readers accept
        # it and can name the excuse.
        verdict = "excused"
    recorded_command = str(gate_check.get("command") or command)
    reason = (
        f"{landing_measure.MERGED_GATE_COULD_NOT_START}: "
        f"the gate command {shlex.quote(recorded_command)} could not run in the "
        f"landing tree: {unmeasured}"
        if unmeasured
        else "merged-head gate failed: " + ", ".join(arm.failure_ids)
        if arm.failure_ids
        else arm.unreadable_reason
        or (
            "the merged-head gate did not pass"
            if verdict not in ACCEPTED_GATE_VERDICTS
            else ""
        )
    )
    report = {
        "base_verdict": "passed",
        "integrated_revision": candidate,
        "integrated_verdict": verdict,
        "exit_status": arm.exit_status,
        "failure_ids": list(arm.failure_ids),
        "gate_command": str(gate_check["command"]),
        "replayed_command": shlex.join(arm.command),
        "worktree_roots_rewritten": list(roots),
        "measure_partition": landing_measure.partition_for_bound(
            partition, long_partition, timeout
        ),
        "log_path": str(log),
        "ran": arm.exit_status is not None,
        "timed_out": arm.timed_out,
        "ok": verdict in ACCEPTED_GATE_VERDICTS,
        "reason": measured_elsewhere or reason,
        "finding": None
        if measured_elsewhere
        else _unmeasured_finding(candidate, recorded_command, unmeasured)
        if unmeasured
        else _merged_gate_finding(
            "passed",
            verdict,
            integrated_revision=candidate,
            exit_status=arm.exit_status,
            reason=reason or None,
            failure_ids=arm.failure_ids,
            timed_out=arm.timed_out,
            replay_elapsed_seconds=arm.elapsed_seconds,
        ),
    }
    if measured_elsewhere:
        report["measured_elsewhere"] = measured_elsewhere
    runs._write_json(directory / "gate-report.json", report)
    return report


def _unmeasured_finding(
    candidate: str, command: str, line: str
) -> dict[str, Any]:
    """The finding for a merged-head gate whose command never started.

    Nothing was measured at the merged head, so the finding must not send a
    reader to look for code the merge changed: the disposition is a command
    nothing in the landing tree can start.
    """
    return {
        "base_verdict": "passed",
        "integrated_verdict": "unmeasured",
        "integrated_revision": candidate,
        "reason": line,
        "message": (
            "the gate could not be started at the merged revision "
            f"{candidate[:12]}: the command {command!r} printed {line!r}, so the "
            "launcher never ran it and nothing was measured at the merged head. "
            "This is not a finding about the merge. Make the gate command "
            "runnable from the repository, for example by declaring one with "
            "`reckon crew declare-gate`, rather than looking for a code change "
            "the merge did not make"
        ),
        "gate_not_started": True,
    }


def _gate_paths(command: str) -> list[str]:
    """The repository paths a gate command names.

    A gate may run anywhere in a tree named by its command, so the paths it
    hands to its runner are the words carrying a separator or a source suffix.
    Options and the program itself carry neither, and a leading environment
    assignment is skipped so its ``=`` never reads as one.
    """
    from reckon.crew.promotion_records import _command_words

    paths: list[str] = []
    for word in _command_words(command):
        if not word or word.startswith("-"):
            continue
        name, separator, _ = word.partition("=")
        if separator and name.isidentifier():
            continue
        path = word.partition("::")[0].rstrip("/")
        if not path or ("/" not in path and not path.endswith(".py")):
            continue
        paths.append(path)
    return list(dict.fromkeys(paths))


def _declared_elsewhere(
    pointer: Mapping[str, Any], candidate: str, command: str
) -> str:
    """Why a gate that cannot run here is not a merge finding, or "".

    A node fenced to another environment declares a reason with its gate, so
    the run itself states that the command measures a tree the landing does not
    hold. When the paths that command names are held by neither the merged tree
    nor the run's own base, the merged-head re-run collects nothing because the
    repository never held what the gate measures — not because the merge
    removed it. Refusing there would refuse exactly the delivery whose evidence
    had to be gathered elsewhere, and the re-run's absence of a verdict is not
    evidence that the merge broke anything.

    A gate the base tree does hold is refused as before: there the merged tree
    can run it, and its failure is the divergence this re-run exists to find.
    """
    from reckon.crew.promotion_records import _paths_present_in_tree

    declaration = pointer.get("gate_declaration")
    declared = isinstance(declaration, Mapping) and bool(
        str(declaration.get("reason") or "").strip()
    )
    base = str(pointer.get("base_sha") or "").strip()
    paths = _gate_paths(command)
    if not declared or not base or not paths:
        return ""
    repo = Path(str(pointer.get("repo") or ""))
    if not repo.is_dir():
        return ""
    at_merge = _paths_present_in_tree(repo, candidate, paths)
    at_base = _paths_present_in_tree(repo, base, paths)
    if at_merge is None or at_base is None or at_merge or at_base:
        return ""
    return (
        "the gate names "
        + ", ".join(paths)
        + ", which this repository holds at neither the run's base revision "
        "nor the merged revision, and the run declared the gate for an "
        "environment this landing does not have: the merged tree cannot run it, "
        "so nothing it would prove is missing. The landing rests on the evidence "
        "the run's own environment produced"
    )


def record_refusal(
    pointer: Mapping[str, Any], head: str, reason: str, *, command: str = ""
) -> None:
    """Publish one refusal through the landing obligation's existing writer.

    The gate command the refusal judged is kept on the record, so an obligation
    over a command that could not start names the command to declare rather
    than a worker to repair.
    """
    from reckon.crew import queue_landing

    run_id = str(pointer["run_id"])
    remedy = shlex.join(
        ["reckon", "crew", "complete", "--run", run_id, "--gate", "passed", "--land"]
    )
    queue_landing._record_attempt(
        run_id,
        head=head,
        guard=reason,
        status="refused",
        remedy=remedy,
        previous=pointer.get("admission_landing"),
        command=command,
    )


#: Distinguishes "the caller read no row" from "the caller passed None".
_UNREAD_LEDGER_ROW = object()


def finish_landing(
    pointer: Mapping[str, Any],
    run_id: str,
    row: Mapping[str, Any] | object | None = _UNREAD_LEDGER_ROW,
    primary: str = "",
) -> str:
    """Commit and publish the section declaration after the measured merge.

    Nothing is written until the run's head is on the primary branch and its
    ledger row is written: a landing that published on a refused merge would
    close a section on work the branch does not carry, and release a pointer
    whose run keeps no record. ``row`` is the promotion row the caller already
    read; the default reads it here, and None states that there is none.
    """
    from reckon.crew import pending_landing

    guard = pending_landing.landed_record_refusal(
        pointer,
        run_id,
        row=(pending_landing._UNREAD_ROW if row is _UNREAD_LEDGER_ROW else row),
        primary=primary,
    )
    if guard:
        return guard

    from reckon import _store, evidence
    from reckon.crew import queue_landing
    from reckon.crew.promotion_scope import _commit_landing_writes

    refusal = queue_landing._landing_beat(pointer, run_id)
    if refusal:
        return refusal
    node = pointer.get("node") or {}
    plan, section = str(node.get("plan") or ""), str(node.get("section") or "")
    if not plan or not section:
        return ""
    project, repo = str(pointer["project"]), Path(str(pointer["repo"]))
    plan_path = _store._resolve_html_file(project, plan, repo)
    docs_dir = _store._docs_dir_for_project(project, repo)
    if plan_path is None or docs_dir is None:
        return "the landing declaration's plan path could not be resolved"
    _commit_landing_writes(
        run_id=run_id,
        verdict="passed",
        checkout=repo,
        paths=[plan_path, evidence._evidence_record_path(docs_dir, plan)],
        subject="docs: record the measured delivery's landing",
        body="Record the section declaration after its reviewed head reaches the primary branch.",
    )
    merge._push_and_confirm(
        repo, "origin", merge._rev_parse(repo, "HEAD"), merge._current_branch(repo)
    )
    return ""
