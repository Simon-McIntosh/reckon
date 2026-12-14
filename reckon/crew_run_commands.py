import inspect
import json
import os
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import click

from reckon.crew.gate_watch import SUITE_RUN, VERIFY_GATE
from reckon.crew.harness_sessions import live_sessions as _harness_live_sessions
from reckon.crew.promotion_records import SUITE_DELTA_WAIVER_RULE
from reckon.crew.tombstones import tombstone_command
from reckon.crew_dispatch_commands import (
    _accept_a_matching_project,
    _budget_check_report,
    _crew_modules,
    _emit_held_result,
    _holds_stdout_for_one_document,
    _lane_paused_detail,
    _resolved_flight,
    _resolved_gc_repo,
    _run_review,
    crew,
    crew_review,
)
from reckon.crew_dispatch_commands import (
    _emit as _publish,
)
from reckon.crew_dispatch_commands import (
    _emit_crew_result as _publish_crew_result,
)

_COMPLETION_REPLIES = ContextVar("completion_replies", default=None)


def _emit(payload, pretty: bool) -> None:
    from reckon.crew.promotion_requests import COMMAND_REPLY

    reply = COMMAND_REPLY.get()
    if reply is None:
        reply = _COMPLETION_REPLIES.get()
    if reply is not None:
        reply.append(dict(payload))
        return
    _publish(payload, pretty)


def _emit_crew_result(result, pretty: bool, **kwargs) -> None:
    from reckon.crew.promotion_requests import COMMAND_REPLY
    from reckon.crew_dispatch_commands import _crew_result_ok

    if COMMAND_REPLY.get() is None and _COMPLETION_REPLIES.get() is None:
        _publish_crew_result(result, pretty, **kwargs)
        return
    payload = dict(result)
    payload["ok"] = _crew_result_ok(
        payload, observation=kwargs.get("observation", False)
    )
    _emit_completion_reply(payload, pretty)
    if not payload["ok"]:
        raise click.exceptions.Exit(kwargs.get("failure_exit", 1))


def _emit_completion_reply(payload, pretty: bool) -> None:
    """Capture a member's reply before a tool adapter replaces the public sink."""
    from reckon.crew.promotion_requests import COMMAND_REPLY

    reply = _COMPLETION_REPLIES.get()
    if reply is not None and COMMAND_REPLY.get() is None:
        reply.append(dict(payload))
    else:
        _emit(payload, pretty)


# A worker records a gate's status the way it read it off the job, as a number
# followed by where it came from — "0 (job 1335599, all_debug)". The job is one
# execution, so the number is the status and the rest is provenance; refusing
# the whole value leaves the gate unrecorded and a later reader concludes the
# run has no passing gate at all. An integer is read from the opening of the
# value, an integer passes through untouched, and a value that opens with
# anything else is refused naming the field and the text, because a status
# nobody can read is worse recorded as zero.
_LEADING_INTEGER = re.compile(r"\s*([+-]?\d+)")


def gate_exit_status_integer(value: Any) -> int | None:
    """The integer at the opening of a recorded gate exit status, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if value is None:
        return None
    match = _LEADING_INTEGER.match(str(value))
    return int(match.group(1)) if match else None


class GateExitStatusType(click.ParamType):
    """A ``--gate-exit-status`` value: its leading integer, denying anything else.

    Reading only the opening keeps one incident from recurring at every caller:
    the promotion, the dry run and the landing all take the status through this
    one option, so a stored value carrying its provenance reads as the number in
    each of them rather than as a usage error in the first.
    """

    name = "gate_exit_status"

    def convert(
        self, value: Any, param: click.Parameter | None, ctx: click.Context | None
    ):
        if value is None or value == "":
            return None
        status = gate_exit_status_integer(value)
        if status is None:
            self.fail(
                f"gate_exit_status must open with an integer; found {str(value)!r}",
                param,
                ctx,
            )
        return status


# Preserve the CLI re-export while the retired name resolves through the
# crew group's tombstone lookup.
crew_unwatch = tombstone_command("unwatch")


crew_resume_ready = tombstone_command("resume-ready")


@crew.command(name="census")
@click.option(
    "--apply",
    is_flag=True,
    help="Stop exactly the listed ownerless pids, printing each result.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_census(apply, pretty) -> None:
    """List local processes whose recorded owner is dead, and duplicate followers.

    Ownership comes from follower registrations, producer leases, live run
    pointers or explicit environment stamps. Unrecorded and
    live-owned processes are spared. The first report names the signal targets
    and the spared processes before --apply prints one result per target. A
    stopped process that was still holding a run completes that run with an
    infrastructure failure classification, so the sweep records what ended the
    run and never discards it.
    """
    from reckon.crew.census import apply_census, census

    report = census()
    _emit(report, pretty)
    if apply:
        results = apply_census(report, emit=lambda result: _emit(result, pretty))
        if any(result["action"] == "refused" for result in results):
            raise click.exceptions.Exit(1)


def _answer_carried_finding(pretty, **params):
    """Answer a plan-review finding as carried, on the review verb's behalf.

    A carried answer records the finding against the unit its anchor names and
    opens no review: the finding is answered for the dispatch gate, and a later
    dispatch of that section appends its text to the node's done-when. The
    answer surface is the review verb's own flags, so the caller names
    ``--answer FINDING --carried`` exactly as it names ``--acted`` or
    ``--declined``; the subject and lane flags a review dispatch takes do not
    apply to an answer and are refused rather than silently dropped.
    """
    from reckon.crew import plan_review

    def refuse(detail: str) -> None:
        _emit({"error": "crew_error", "detail": detail}, pretty)
        raise click.exceptions.Exit(1)

    if params.get("acted") or params.get("declined") is not None:
        refuse(
            "--carried answers a finding alone: name it without --acted or "
            "--declined, which are the other two answers"
        )
    if params.get("dry_run") or params.get("local"):
        refuse("--dry-run and --local apply only to review dispatch")
    if (
        params.get("around_plan")
        or params.get("paths")
        or params.get("portfolio")
        or params.get("sprint_id")
    ):
        refuse("--answer applies to a plan review, not a code or portfolio subject")
    plan_slug = str(params.get("plan_slug") or "").strip()
    if not plan_slug:
        refuse("--answer requires --plan PLAN")
    answer = str(params.get("answer") or "").strip()
    if not answer:
        refuse("--carried requires --answer FINDING_ID")
    session = str(params.get("session") or "").strip()
    project = str(params.get("project") or "").strip()
    # The answer's covering-review resolution, its two-review ambiguity refusal
    # and the record it writes belong to the review verb, so a carried answer
    # runs through that branch with its action named rather than resolving the
    # covering review a second time here.
    with plan_review.answering_as(plan_review.CARRIED_ACTION):
        _run_review(
            project,
            plan_slug,
            "",
            (),
            session,
            "design",
            False,
            dry_run=False,
            pretty=pretty,
            answer=answer,
            acted=True,
            declined=None,
            review_run=str(params.get("review_run") or ""),
        )


def _compose_burst_refusal(params: Mapping[str, Any]) -> str | None:
    """The cap's refusal for a whole-plan composition, or None.

    A review of the whole plan is a review of every unit the plan carries, so
    it is composed only while each of them still has one left in its edit
    burst. Every other subject — an answer, a code neighbourhood, a portfolio,
    a sprint — is left to the verb, which refuses or composes it as before; a
    dry run is left alone too, because it dispatches nothing and is how a
    caller inspects a refusal before hitting it.
    """
    from reckon.crew import plan_review

    plan_slug = str(params.get("plan_slug") or "").strip()
    if not plan_slug or str(params.get("answer") or "").strip():
        return None
    if params.get("dry_run"):
        return None
    if any(
        (
            params.get("around_plan"),
            params.get("paths"),
            params.get("portfolio"),
            params.get("sprint_id"),
        )
    ):
        return None
    if str(params.get("rubric") or "") == plan_review.PORTFOLIO_REVIEW_RUBRIC:
        return None
    project = str(params.get("project") or "").strip()
    return plan_review.compose_burst_refusal(project, plan_slug)


def _session_delivery_refusal(params: Mapping[str, Any]) -> str | None:
    """The delivery refusal a review dispatch would meet, answered before it writes.

    A review composes its brief and its report directory before the dispatch
    that carries it away, and the dispatch is the first place a session's
    delivery is judged. A session that would hear nothing is therefore refused
    over a directory already composed, which is how a refused review left one
    behind. Every condition is answered here, from the same source the dispatch
    reads, so the refusal arrives before anything is written.

    An answer or an accepted edit stores a record and launches nothing, and a
    preview writes nothing at all, so neither is judged: the refusal is about a
    composition that would be written. So is a command carrying an answer's own
    flags without an answer to attach them to — the verb refuses that command
    by naming the flag, and a delivery refusal here would replace that answer.
    """
    from reckon.crew import plan_review

    if params.get("dry_run"):
        return None
    if str(params.get("answer") or "").strip():
        return None
    if str(params.get("accept_edits") or "").strip():
        return None
    if params.get("acted") or params.get("declined") is not None:
        return None
    if any(str(params.get(key) or "").strip() for key in ("note", "review_run")):
        return None
    project = str(params.get("project") or "").strip()
    if not project:
        return None
    return plan_review.session_delivery_refusal(
        project, str(params.get("session") or "").strip()
    )


def _install_carried_answer() -> None:
    """Add the ``--carried`` answer flag to the review verb.

    The three answers a plan-review finding accepts are one surface: acted on,
    declined with a reason, or carried to the section that builds it. The verb
    itself is defined beside the dispatch verbs; the carried branch is answered
    here, so the option is attached to the existing command object rather than
    a second ``review`` command being registered, and every other invocation
    reaches the verb's own callback unchanged.
    """
    params = getattr(crew_review, "params", None)
    if not isinstance(params, list):
        return
    if any("--carried" in getattr(param, "opts", ()) for param in params):
        return
    params.append(
        click.Option(
            ["--carried"],
            is_flag=True,
            help="Carry the finding to the section it is about, for its next node.",
        )
    )
    original = crew_review.callback

    def callback(carried=False, **kwargs):
        if carried:
            params = dict(kwargs)
            pretty = kwargs.get("pretty", False)
            params.pop("pretty", None)
            return _answer_carried_finding(pretty, **params)
        refusal = _compose_burst_refusal(kwargs)
        if refusal:
            _emit(
                {"error": "crew_error", "detail": refusal}, kwargs.get("pretty", False)
            )
            raise click.exceptions.Exit(1)
        refusal = _session_delivery_refusal(kwargs)
        if refusal:
            _emit(
                {"error": "crew_error", "detail": refusal}, kwargs.get("pretty", False)
            )
            raise click.exceptions.Exit(1)
        return original(**kwargs)

    crew_review.callback = callback


def _compose_run_review(pretty, run, **params):
    """Compose the code review of one named delivered run at its head.

    The subject is a run, so the plan, code and portfolio flags the review verb
    also accepts are refused rather than dropped: a command naming two subjects
    would compose a review of something nobody asked for. The composed dispatch
    is the reflex's own, so a review composed here is the one that stands for
    the run's head and the reflex composes no second one for it.
    """
    from reckon.crew import review as review_module
    from reckon.crew.node import CrewError

    def refuse(detail: str) -> None:
        _emit({"error": "crew_error", "detail": detail}, pretty)
        raise click.exceptions.Exit(1)

    if (
        params.get("plan_slug")
        or params.get("around_plan")
        or params.get("paths")
        or params.get("portfolio")
        or params.get("sprint_id")
    ):
        refuse(
            "--run names one delivered run; drop --plan, --around, --path, "
            "--portfolio and --sprint, which name other subjects"
        )
    if (
        params.get("answer")
        or params.get("acted")
        or params.get("declined") is not None
        or str(params.get("note") or "").strip()
        or str(params.get("accept_edits") or "").strip()
        or params.get("review_sections")
    ):
        refuse(
            "the answer and section flags answer a plan finding; --run "
            "composes a review of the run's delivered head"
        )
    try:
        report = review_module.compose_run_review(
            run,
            dry_run=bool(params.get("dry_run")),
            prefer_local=bool(params.get("local")),
        )
    except CrewError as exc:
        refuse(str(exc))
        return
    queued = report.get("queued")
    if queued:
        # A queued request is an acceptance, not a refusal: the lane stored the
        # review and its pointer launches it later, so the answer names the
        # queued run on the channel a held dispatch uses. Emitting the raw
        # report would carry ``error: lane-paused`` and exit non-zero, which
        # reads to a coordinator as a dispatch that wrote nothing while the
        # queued pointer stands.
        raise click.exceptions.Exit(
            _emit_held_result(
                queued,
                reason=(queued or {}).get("reason") or report.get("reason"),
                lane_gate=report.get("lane_gate"),
                noun="run",
                pretty=pretty,
                report_run_id=str(report.get("run_id") or ""),
            )
        )
    _emit(report, pretty)
    if report.get("refused") or report.get("error"):
        raise click.exceptions.Exit(1)


def _install_run_review_subject() -> None:
    """Add the ``--run`` subject to the review verb.

    A coordinator needs to compose the code review of one delivered run when
    the reflex will not, and the review verb only names a plan, a path or a
    portfolio. The option is attached to the existing command object rather
    than a second ``review`` command being registered, and every other
    invocation reaches the verb's own callback unchanged.
    """
    params = getattr(crew_review, "params", None)
    if not isinstance(params, list):
        return
    if any("--run" in getattr(param, "opts", ()) for param in params):
        return
    params.append(
        click.Option(
            ["--run"],
            default="",
            help="Compose the code review of this delivered run at its head.",
        )
    )
    original = crew_review.callback

    def callback(run="", **kwargs):
        if run:
            pretty = kwargs.get("pretty", False)
            params = dict(kwargs)
            params.pop("pretty", None)
            return _compose_run_review(pretty, run, **params)
        return original(**kwargs)

    crew_review.callback = callback


_install_carried_answer()
_install_run_review_subject()


def _merge_land_refusal(
    exc: Exception, *, resume: str | None = None
) -> tuple[dict[str, Any], int]:
    """Map an exception raised by the merge step to a land refusal and its exit.

    Both commands that land a head report a merge failure through this one
    mapping, so a failure is refused the same way wherever it surfaces. A
    ``merge.MergeError`` is the merge module's own typed refusal and keeps its
    message verbatim; any other exception escaped the merge step untyped, so
    the refusal names the exception's type beside its message. ``resume`` is
    the command that lands the head again, and is absent where the caller is
    already that command. Both are exit 1: a refused landing, not a landed one.
    """
    from reckon.crew import merge as merge_module

    if isinstance(exc, merge_module.MergeError):
        error = str(exc)
    else:
        error = f"{type(exc).__name__}: {exc}"
    entry: dict[str, Any] = {"ok": False, "error": error}
    if resume:
        entry["resume"] = resume
    return entry, 1


@crew.command(name="merge")
@click.option(
    "--project",
    required=True,
    help="Project whose branch the head lands on.",
)
@click.option("--head", required=True, help="Reviewed commit to land as a merge.")
@click.option(
    "--run",
    "run_id",
    default="",
    help="Run whose head is being merged; inferred from live runs when omitted.",
)
@click.option(
    "--gate", default="passed", help="Promotion verdict to check before merging."
)
@click.option(
    "--failure-classification", default="", help="Classification when --gate failed."
)
@click.option(
    "--commit",
    "commits",
    multiple=True,
    help="Commit the promotion would cite; repeat as needed.",
)
@click.option("--gate-command", default="", help="Promotion gate command.")
@click.option(
    "--gate-exit-status",
    type=GateExitStatusType(),
    default=None,
    help="Promotion gate exit status; a leading integer is read, the rest is note.",
)
@click.option("--gate-log-path", default="", help="Promotion gate log path.")
@click.option("--gate-log-digest", default="", help="Promotion gate log digest.")
@click.option("--waive-suite-delta", default="", metavar="REASON")
@click.option("--waive-boundary-refusal", default="", metavar="REASON")
@click.option("--waive-resume-path", default="", metavar="REASON")
@click.option("--waive-unreviewed-promotion", default="", metavar="REASON")
@click.option("--waive-negative-control", default=None, metavar="REASON")
@click.option("--no-impl-change", default="", metavar="REASON")
@click.option("--waive-live-run", default="", metavar="REASON")
@click.option("--waive-domain-check", default="", metavar="REASON")
@click.option("--accept-path", "accepted_paths", type=(str, str), multiple=True)
@click.option("--no-commit", default="", metavar="REASON")
@click.option("--plan-link", default="", metavar="SLUG")
@click.option("--unplanned-reason", default="", metavar="TEXT")
@click.option("--message", default="", help="Merge commit subject.")
@click.option(
    "--body",
    default="",
    help="Merge commit body; a subject-only message is refused.",
)
@click.option(
    "--candidate",
    default=None,
    help="A merge commit already built, landed unchanged if its parents match.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_merge(
    project,
    head,
    run_id,
    gate,
    failure_classification,
    commits,
    gate_command,
    gate_exit_status,
    gate_log_path,
    gate_log_digest,
    waive_suite_delta,
    waive_boundary_refusal,
    waive_resume_path,
    waive_unreviewed_promotion,
    waive_negative_control,
    no_impl_change,
    waive_live_run,
    waive_domain_check,
    accepted_paths,
    no_commit,
    plan_link,
    unplanned_reason,
    message,
    body,
    candidate,
    pretty,
):
    """Land a reviewed head on the primary branch without touching the shared index.

    The merge is built from objects — ``merge-tree`` computes the tree,
    ``commit-tree`` the commit — so nothing is staged and the checkout is
    touched only by the closing fast-forward. A conflicting head is refused
    with nothing written, and a held ``index.lock`` is retried rather than
    leaving the staged tree a hand repair.

    A push that fails after the fast-forward has landed reports the landed
    commit and exits with a status distinct from a refusal: the merge is in
    place, only the push is outstanding, and a rerun for the same head pushes
    rather than building a second merge.
    """
    from reckon.crew import merge

    _accept_a_matching_project(run_id, project)
    try:
        repository = merge.project_repository(project)
    except merge.MergeError as exc:
        raise click.ClickException(str(exc)) from exc
    # A run promoted with an owed merge has no live pointer for the promotion
    # checks below to read, and the landing pass still owes it a merge. The
    # command finishes the same record the pass does, so a coordinator who will
    # not wait for the pass has the reckoning rather than plain git.
    if run_id:
        from reckon.crew import pending_landing

        finished = pending_landing.finish_a_pending_landing(
            run_id, head=head, repository=repository
        )
        if finished is not None:
            _emit_crew_result(finished, pretty)
            if not finished.get("ok"):
                raise click.exceptions.Exit(1)
            return
    try:
        promotion_options = {
            "run_id": run_id,
            "gate": gate,
            "failure_classification": failure_classification,
            "commits": commits,
            "gate_check": {
                "command": gate_command,
                "exit_status": gate_exit_status,
                "log_path": gate_log_path,
                "log_digest": gate_log_digest,
            },
            "suite_delta_waiver": waive_suite_delta,
            "boundary_waiver": waive_boundary_refusal,
            "resume_waiver": waive_resume_path,
            "review_waiver": waive_unreviewed_promotion,
            "negative_control_waiver": waive_negative_control,
            "no_impl_change": no_impl_change,
            "live_run_waiver": waive_live_run,
            "domain_waiver": waive_domain_check,
            "accepted_paths": dict(accepted_paths),
            "no_commit": no_commit,
            "plan_link": plan_link,
            "unplanned_reason": unplanned_reason,
        }

        def verify_promotion(checkout, _base, merged_head, _commit, _objects=None):
            merge.require_promotable_head(
                project, checkout, merged_head, **promotion_options
            )

        # A retry of a landed head still pushes, so check it before that path.
        if merge._is_ancestor(repository, merge._rev_parse(repository, head), "HEAD"):
            verify_promotion(repository, "", head, "")
        report = merge.land_merge(
            repository,
            head=head,
            message=message,
            body=body,
            candidate=candidate or None,
            verify=verify_promotion,
        )
    except merge.MergePushOutstandingError as exc:
        _emit(exc.report, pretty)
        raise click.exceptions.Exit(merge.PUSH_OUTSTANDING_EXIT) from exc
    except Exception as exc:
        entry, _ = _merge_land_refusal(exc)
        raise click.ClickException(entry["error"]) from exc
    _emit_crew_result(report, pretty)


@crew.command(name="placement")
@click.option(
    "--ensure",
    is_flag=True,
    help=(
        "Hold this host's placement reservation and return, instead of "
        "reporting one. Idempotent: a reservation already held and still in "
        "the system is reported and nothing is submitted."
    ),
)
@click.option(
    "--replace",
    "replace_job",
    default=None,
    help=(
        "Point this host's reservation at an already-running job, replacing "
        "whatever record is held. Refuses a job that is pending, that belongs "
        "to another user, or that the scheduler does not know."
    ),
)
@click.option(
    "--session",
    default=None,
    help="Session asking for the reservation; recorded with it when first held.",
)
@click.option(
    "--project",
    default=None,
    help="Project whose reservation to report or hold; omitted reads the "
    "pre-project host-global record, which belongs to no project.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_placement(ensure, replace_job, session, project, pretty):
    """Report or hold the one reservation a project places its workers into.

    One reservation held once per project, published into the crew state that
    project's sessions read, is what keeps concurrency a matter of sizing an
    allocation rather than of submitting more of them. Workers then run inside
    it as steps, so the cluster queue sees one entry and never sees a step.

    It is keyed by project because a reservation admits one project's workers
    and its roster bounds them. Keying it by host made a per-project decision
    carry a fleet-wide ceiling, counting every project's workers against one
    allocation that only one of them held.

    ``--replace`` moves the record to an already-running job of your own, which
    is what moves the fleet to a new allocation before the old one drains; the
    ensure path only replaces a record whose own job has left the queue.
    """
    from reckon.crew import runs as runs_module
    from reckon.crew.node import CrewError

    if ensure and replace_job is not None:
        raise click.ClickException(
            "--ensure holds a reservation and --replace moves an existing one; "
            "name only one."
        )
    if replace_job is not None:
        from reckon.crew import placement as placement_module

        try:
            result = placement_module.replace_reservation(
                job_id=replace_job, session=session, project=project
            )
        except CrewError as exc:
            raise click.ClickException(str(exc)) from exc
        _emit_crew_result(result, pretty)
        return
    if ensure:
        try:
            result = runs_module.ensure_placement_reservation(
                session=session, project=project
            )
        except CrewError as exc:
            raise click.ClickException(str(exc)) from exc
        _emit_crew_result(result, pretty)
        return
    from reckon.crew import placement as placement_module

    record = placement_module.read_reservation(project)
    _emit_crew_result(
        {
            "project": project,
            "job_id": (record or {}).get("job_id"),
            "held": bool(record),
            "record": record,
            "ensure_line": runs_module.placement_ensure_line(),
        },
        pretty,
    )


@crew.command(name="directory")
@click.option("--project", default=None, help="Return coordinators for one project.")
@click.option("--run", "run_id", default=None, help="Resolve one live run's owner.")
@click.option("--node", "node_id", default=None, help="Resolve one live node's owner.")
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_directory(project, run_id, node_id, pretty):
    """List live coordinator ownership across repositories, not individual run state."""
    _accept_a_matching_project(run_id, project)
    from reckon.crew.directory import DirectoryError, directory

    try:
        result = directory(project, run_id=run_id, node_id=node_id, ready_idle=True)
    except DirectoryError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


@crew.group(name="decision")
def crew_decision():
    """Record a question for the lead; read with crew view decisions."""


@crew_decision.command(name="record")
@click.option(
    "--record",
    "record_file",
    required=True,
    type=click.File("r"),
    help=(
        "JSON record: question, context, options (value/label), recommended, "
        "project, session, plan, section, held_requests, held_sections. "
        "Use - for stdin."
    ),
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_decision_record(record_file, pretty):
    """Persist an open decision with its owner and the work it holds."""
    import json

    from reckon.crew.lead_decisions import record_decision

    try:
        record = json.load(record_file)
        _emit({"ok": True, "decision": record_decision(record)}, pretty)
    except (OSError, ValueError, TypeError) as exc:
        _emit({"ok": False, "error": "decision_error", "detail": str(exc)}, pretty)
        raise click.exceptions.Exit(1) from exc


@crew_decision.command(name="present")
@click.option(
    "--session",
    required=True,
    help="The one session presenting the choices to the lead.",
)
@click.option("--project", default=None, help="Present one project's decisions.")
@click.option(
    "--ready",
    "ready_only",
    is_flag=True,
    help="Offer and claim only decisions that hold work, not plan-block ones.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_decision_present(session, project, ready_only, pretty):
    """Hold every open decision for one session and return them as choices.

    Largest held work first, each with its repository, session, plan and
    section, its context, its options recommendation-first and what the answer
    releases. A decision another session is already presenting is reported with
    the session holding it, and a project whose documents cannot be read is
    named apart rather than dropping the rest of the fleet.
    """
    from reckon.crew.lead_presentation import present

    try:
        _emit(
            present(session=session, project=project, ready_only=ready_only),
            pretty,
        )
    except (OSError, ValueError, TypeError) as exc:
        _emit({"ok": False, "error": "presentation_error", "detail": str(exc)}, pretty)
        raise click.exceptions.Exit(1) from exc


@crew_decision.command(name="choose")
@click.option("--id", "decision_id", required=True, help="The decision answered.")
@click.option("--option", "option", required=True, help="The chosen option value.")
@click.option(
    "--session",
    required=True,
    help="The presenting session; only it may answer what it presents.",
)
@click.option("--note", default="", help="The lead's note, when there is one.")
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_decision_choose(decision_id, option, session, note, pretty):
    """Record the lead's answer to one presented decision."""
    from reckon.crew.lead_presentation import choose

    try:
        _emit(
            choose(session=session, decision_id=decision_id, option=option, note=note),
            pretty,
        )
    except (OSError, ValueError, TypeError) as exc:
        _emit({"ok": False, "error": "decision_error", "detail": str(exc)}, pretty)
        raise click.exceptions.Exit(1) from exc


@crew_decision.command(name="release")
@click.option(
    "--session", required=True, help="The presenting session giving its claim up."
)
@click.option(
    "--id",
    "decision_id",
    default=None,
    help="One decision's claim; every claim the session holds when omitted.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_decision_release(session, decision_id, pretty):
    """Give up presentation claims so another session can present them."""
    from reckon.crew.lead_presentation import release

    try:
        _emit(release(session=session, decision_id=decision_id), pretty)
    except (OSError, ValueError, TypeError) as exc:
        _emit({"ok": False, "error": "presentation_error", "detail": str(exc)}, pretty)
        raise click.exceptions.Exit(1) from exc


@crew_decision.command(name="answer")
@click.option("--id", "record_id", required=True, help="The decision to answer.")
@click.option(
    "--answers",
    "answers_file",
    required=True,
    help=(
        'JSON object keyed by run id: {"run": {"action": "adopt", '
        '"session": "live-session"}} or '
        '{"run": {"action": "retire"}}. Pass an inline object, a readable '
        "file holding one, or - for standard input."
    ),
)
@click.option("--by", "answered_by", default="", help="Who answered the decision.")
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_decision_answer(record_id, answers_file, answered_by, pretty):
    """Answer a raised decision per record: adopt into a live session or retire."""
    from reckon.crew.lost_session_work import answer_decision, read_answers

    try:
        answers = read_answers(answers_file, stream=click.get_text_stream("stdin"))
        _emit(
            answer_decision(record_id, answers, answered_by=answered_by),
            pretty,
        )
    except (OSError, ValueError, TypeError) as exc:
        _emit({"ok": False, "error": "decision_error", "detail": str(exc)}, pretty)
        raise click.exceptions.Exit(1) from exc


@crew.command(name="view")
@click.argument("name", required=False, default="summary")
@click.option("--project", default=None, help="Project whose read view to serve.")
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root the view resolves in (default: the registered checkout).",
)
@click.option(
    "--plan", default=None, help="Plan a plan-review or records view narrows to."
)
@click.option("--path", default=None, help="Path prefix the findings view narrows to.")
@click.option("--since", default=None, help="Window start, ISO-8601.")
@click.option("--until", default=None, help="Window close, ISO-8601 (default: now).")
@click.option("--limit", type=int, default=None, help="Records per page.")
@click.option("--cursor", default=None, help="Resume a paged view at a cursor.")
@click.option(
    "--session", default=None, help="Coordinator session the view is read for."
)
@click.option(
    "--phase", default=None, help="Live view: keep only pointers in this phase."
)
@click.option(
    "--mine",
    is_flag=True,
    help="Live view: keep only the rows --session owns.",
)
@click.option("--run", "run_id", default=None, help="One run the view selects.")
@click.option("--node", default=None, help="One node the view selects.")
@click.option("--section", default=None, help="One section the view selects.")
@click.option("--member", default=None, help="One roster member the view selects.")
@click.option("--classification", default=None, help="One classification to keep.")
@click.option(
    "--resumable/--no-resumable",
    default=None,
    help="Keep only runs that are, or are not, resumable.",
)
@click.option("--newest-per-node", is_flag=True, help="Keep the newest row per node.")
@click.option(
    "--source", default="all", show_default=True, help="Where rows are read from."
)
@click.option(
    "--scope",
    default="project",
    show_default=True,
    help="Project or workstation scope for the runs view.",
)
@click.option(
    "--fields",
    "fields",
    multiple=True,
    help="An optional block to include; repeatable and comma-separated.",
)
@click.option(
    "--candidates",
    default=None,
    help="A JSON array of candidate nodes for the scopes view.",
)
@click.option(
    "--refresh", is_flag=True, help="Recheck the public model list for the models view."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_view(
    name,
    project,
    checkout_path,
    plan,
    path,
    since,
    until,
    limit,
    cursor,
    session,
    phase,
    mine,
    run_id,
    node,
    section,
    member,
    classification,
    resumable,
    newest_per_node,
    source,
    scope,
    fields,
    candidates,
    refresh,
    pretty,
):
    """Serve one crew read view, the same document the crew MCP tool returns.

    This is the transport for hooks and scripts, and the arrow every retired
    read verb names. It calls the one function the crew tool also calls, so the
    two surfaces cannot disagree about a view. NAME is a view name; `summary`
    is served when none is given. `decisions` reads open questions for the lead
    across every mounted project, ordered by held work, without needing
    --project; name one to narrow the read.
    """
    _accept_a_matching_project(run_id, project)
    import json as _json

    from reckon.mcp_views import serve_crew_view

    requested = [
        part
        for value in fields
        for part in (chunk.strip() for chunk in value.split(","))
        if part
    ]
    parsed_candidates = None
    if candidates is not None:
        try:
            parsed_candidates = _json.loads(candidates)
        except ValueError as exc:
            raise click.ClickException(
                f"--candidates is not valid JSON: {exc}"
            ) from exc
        if not isinstance(parsed_candidates, list):
            raise click.ClickException("--candidates must be a JSON array")
    payload = serve_crew_view(
        name,
        refresh=refresh,
        project=project,
        checkout_path=str(checkout_path) if checkout_path is not None else None,
        plan=plan,
        path=path,
        since=since,
        until=until,
        limit=limit,
        cursor=cursor,
        candidates=parsed_candidates,
        session=session,
        run_id=run_id,
        node=node,
        section=section,
        member=member,
        classification=classification,
        resumable=resumable,
        newest_per_node=newest_per_node,
        source=source,
        scope=scope,
        fields=requested or None,
        phase=phase,
        mine=mine,
    )
    _emit(payload, pretty)
    if payload.get("ok") is False:
        raise click.exceptions.Exit(1)


_PATH_KINDS = ("config-home", "reports", "runs", "live", "reviews")


@crew.command(name="path")
@click.option(
    "--kind",
    "kind",
    required=True,
    type=click.Choice(_PATH_KINDS),
    help="Storage kind whose absolute path to print.",
)
@click.option(
    "--project",
    default=None,
    help="Project to resolve under a project-keyed kind.",
)
@click.option(
    "--run",
    "run_id",
    default=None,
    help="Run to resolve under a run-keyed kind.",
)
def crew_path(kind, project, run_id):
    """Print where reckon keeps one kind of file, as a plain path.

    Consumers outside this repository need the location, not a JSON envelope
    they unwrap before use, so this writes the resolved absolute path and a
    newline on it. Every value comes from the resolver the crew store already
    uses for that kind, so when a directory moves, this verb follows. A
    selector the kind does not accept is refused rather than ignored: a
    silently dropped `--run` answers a different question than the one asked.
    """
    # The run's own project, resolved from the run and refused when a --project
    # disagrees with it; a kind keyed by run can then fall back to it when
    # --project is omitted rather than demanding a project the run already
    # names.
    resolved_project = _accept_a_matching_project(run_id, project)
    from reckon._store import _config_home
    from reckon.crew.review import review_path, review_store_root
    from reckon.crew.runs import live_dir, pointer_path, reports_dir, run_dir, runs_dir

    if kind == "config-home":
        if project is not None or run_id is not None:
            raise click.ClickException(
                "--kind config-home takes no selector, it is the home every "
                "other kind resolves under."
            )
        path = _config_home()
    elif kind == "reports":
        if run_id is not None:
            raise click.ClickException(
                "--kind reports takes --project only, reports are keyed by "
                "project rather than by run."
            )
        path = reports_dir() / project if project is not None else reports_dir()
    elif kind in ("runs", "live"):
        if run_id is None:
            if project is not None:
                raise click.ClickException(
                    f"--kind {kind} takes --run only, the form of the path is "
                    "decided by the run it names."
                )
            path = runs_dir() if kind == "runs" else live_dir()
        else:
            path = run_dir(run_id) if kind == "runs" else pointer_path(run_id)
    else:  # kind == "reviews"; click.Choice admits nothing else
        store_project = project or resolved_project
        if store_project is None:
            raise click.ClickException(
                "--kind reviews requires --project or a --run whose project "
                "resolves, the review store is keyed by project first."
            )
        path = (
            review_store_root() / store_project
            if run_id is None
            else review_path(store_project, run_id)
        )
    click.echo(str(path))


def _no_named_review_record_refusal(
    project: str,
    reviewed_run_id: str,
    named_review: str,
    rubric: str | None,
) -> str:
    """Why a named review run's record was not selected, and how to reach it.

    A review run's record is stored under one rubric family, and the selection
    is text by default, so a figure review named with ``--review`` alone
    resolves to nothing. The refusal then has two cases that read the same to a
    reader who cannot see the store: the review run produced no record at all,
    or it produced one this selection never looked in. Naming the family and
    the flag value that selects it is the difference between an operator
    guessing and an operator answering the finding.

    A family a disposition does not select is named as such rather than handed
    over as a flag, because a command carrying a rubric the verb refuses is a
    worse answer than none.
    """
    from reckon.crew import review as review_module
    from reckon.crew import review_records as review_records_module

    selected = f"--rubric {rubric}" if rubric else "the text review (no --rubric)"
    families = [
        family
        for family in review_records_module.review_run_record_rubrics(
            project, reviewed_run_id, named_review
        )
        if family != (rubric or "")
    ]
    if families:
        family = families[0]
        if not family:
            held = (
                "its record is the text review, which this verb selects by "
                "omitting --rubric"
            )
        elif family == review_module.FIGURE_REVIEW_RUBRIC:
            held = (
                f"its record is the {family} review, which this verb selects "
                f"with --rubric {family}"
            )
        else:
            held = (
                f"its record is held under the {family!r} rubric, which a "
                "disposition does not select"
            )
        return (
            f"run {reviewed_run_id!r} carries no record from review run "
            f"{named_review!r} in project {project!r} under {selected}; "
            f"{held}"
        )
    return (
        f"run {reviewed_run_id!r} carries no record from review run "
        f"{named_review!r} in project {project!r}; --review names the "
        "review run whose record the disposition answers"
    )


def _unpromoted_named_review_refusal(
    reviewed_run_id: str,
    review_run_id: str,
    record_path: Path,
) -> str:
    """Why a named review run's record is not in the store yet, and how to land it.

    A run review writes its record into the directory of the run it reviews,
    and a promotion files that copy into the project's review store, which is
    the store a disposition reads. Between those two moments the record exists
    and no store reader can see it, so a refusal that says only that no record
    was found sends the reader looking for a lookup defect in a store that is
    behaving correctly. Naming the review run as not yet promoted, the copy
    that holds the record, and the command that promotes it is the one answer
    that ends the search.
    """
    from reckon.crew import recovery_classification as recovery_classification_module
    from reckon.crew import runs as runs_module
    from reckon.crew.node import CrewError

    try:
        pointer = runs_module.read_pointer(review_run_id)
    except CrewError:
        pointer = {}
    command = recovery_classification_module._promotion_command(
        review_run_id,
        pointer,
        list(pointer.get("manifest_commits") or ()),
    )
    return (
        f"run {reviewed_run_id!r} carries a record from review run "
        f"{review_run_id!r} that is not yet promoted: it is filed at "
        f"{record_path}, and the project's review store holds no copy because "
        f"no promotion has landed it. Promote that review run first: {command}"
    )


def _reviewed_head_from_run_records(project: str, reviewed_run_id: str) -> str:
    """The revision a run with no live pointer was reviewed at, from its records.

    A promoted run has no live pointer, so the run's own committed records
    answer which revision its stored review is about: the revision its ledger
    row records as the tip its promotion landed, or the head its stored review
    carries. Both are the run's own account of itself, and a row that names no
    revision falls through to the head the review recorded.

    The caller's working directory is not a third source. An absent tree reads
    as the empty string, which is ``.``, so a head resolved from it belongs to
    whatever repository the operator happened to stand in, and the review
    selected against that revision is another run's — which is why this
    resolves both records here rather than passing the absence on.

    A run whose records name no revision, and a ledger that cannot be read, are
    refused by name: a revision nobody recorded cannot be answered, and writing
    a disposition against a guessed one reports a finding retired on a diff
    that was never read.
    """
    from reckon import ledger as ledger_module
    from reckon._store import CorruptEnvelopeError
    from reckon.crew import review as review_module

    try:
        ledger_data, _version = ledger_module.load(project)
    except (
        OSError,
        ValueError,
        ledger_module.LedgerError,
        CorruptEnvelopeError,
    ) as exc:
        raise ValueError(
            f"cannot read the ledger for project {project!r}, which records "
            f"the revision run {reviewed_run_id!r} landed at: {exc}"
        ) from exc
    for row in ledger_data.get("runs") or []:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("run_id") or "") != reviewed_run_id:
            continue
        promoted = str(row.get("promoted_revision") or "").strip()
        if promoted:
            return promoted
        break
    try:
        _path, record = review_module.stored_record(project, reviewed_run_id)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"cannot read the stored review for run {reviewed_run_id!r}: {exc}"
        ) from exc
    if isinstance(record, Mapping):
        _carried, _base, carries_head, head = review_module.carried_revision_pair(
            record
        )
        if carries_head and head:
            return head
    raise ValueError(
        f"run {reviewed_run_id!r} has no live pointer, and neither its ledger "
        f"row in project {project!r} nor its stored review names a revision; "
        "refusing to take one from the working directory, which would answer a "
        "review belonging to whatever repository the caller stands in"
    )


@crew.command(name="dispose")
@click.option(
    "--project",
    default=None,
    help="Project whose review store holds the run's record. Optional: the "
    "run's own project is resolved from the run, and a --project that "
    "disagrees with it is refused.",
)
@click.option(
    "--run",
    "reviewed_run_id",
    required=True,
    help="Run the review is about, not the run that reviewed it.",
)
@click.option(
    "--dimension",
    required=False,
    default=None,
    help="Review dimension carrying the sub-floor finding.",
)
@click.option(
    "--finding",
    "finding_index",
    required=False,
    default=None,
    type=int,
    help="Index of a finding in the run's newest review record, as the "
    "findings rows print it.",
)
@click.option(
    "--rubric",
    "review_rubric",
    default=None,
    help="Review rubric the finding belongs to. Omit to answer the run's text "
    "review, which is the behaviour of every earlier call; name figure to "
    "answer a finding on the run's figure review.",
)
@click.option(
    "--review",
    "review_run",
    default=None,
    help="Review run whose record the disposition answers. Omit to answer the "
    "run's newest delivered review; a call naming none is refused when the "
    "record it selected is an older round.",
)
@click.option(
    "--kind",
    required=True,
    help="Disposition kind: folded with --node, or exempted with --reason.",
)
@click.option(
    "--node",
    "node_id",
    default=None,
    help="Node id the finding was folded into, for --kind folded.",
)
@click.option(
    "--reason",
    default=None,
    help="Why the finding is not being acted on, for --kind exempted.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_dispose(
    project,
    reviewed_run_id,
    dimension,
    finding_index,
    kind,
    node_id,
    reason,
    pretty,
    review_rubric=None,
    review_run=None,
):
    """Record the disposition one sub-floor review dimension or review finding carries.

    A finding is a sub-floor review dimension, or an entry in the run's newest
    review record: a dimension below the floor flight configuration declares for
    it, or a finding the review rows print by index. Whichever the caller names is an
    obligation row until an entry in the closed set answers it: a fold naming
    the dispatched node the finding went into, or an exemption naming why it is
    not being acted on. This is that entry's writer, so a coordinator retires
    the row through a command rather than editing the review store by hand or
    promoting the close over it. ``--dimension`` and ``--finding`` name the two
    spaces and are mutually exclusive; exactly one is required.

    Every refusal is the store's own, and nothing is written on one: an unknown
    dimension, an index naming no finding, a kind outside the closed set, a fold
    naming no node, an exemption carrying no reason, and either kind supplied
    with the other's field all exit non-zero with the reason stated. The record
    rewritten is the one the dimension duty reader selects, and a finding
    disposition is written under its own key beside the dimension map, so the
    same reading and the same file carry both. A run with no live pointer, the
    review is answered from its own records rather than from the directory the
    operator stands in; see :func:`_reviewed_head_from_run_records`.

    A run may be reviewed under more than one rubric, and a figure review is
    stored beside the run's text review rather than in place of it.
    ``--rubric figure`` answers a finding on the run's figure review: the
    record read, rewritten and read back for the receipt is the figure record,
    and a run carrying no figure review is refused naming that absence.
    Omitted, the verb answers the run's text review exactly as before. The
    parameter is last and defaults, so a caller reaching the callback without
    naming a rubric answers the text review rather than failing on an argument
    it never had to know about.

    A run reviewed again after a repair carries one record per round, and the
    selection by the run's head — or its fallback to a review of an ancestor
    head — can reach an earlier round than the one the caller means.
    ``--review`` names the review run whose record the disposition answers, and
    the write is keyed on that record in either tree. Without it, a call whose
    selected record is not the run's newest delivered review is refused, naming
    that review run and the two ways to answer it: name it with ``--review``,
    or promote it first. Every receipt names the review run and the reviewed
    head of the record it wrote, beside its path, because the path alone does
    not say which round it holds.
    """
    from reckon.crew import merge as merge_module
    from reckon.crew import obligations as obligations_module
    from reckon.crew import recovery, review_dispositions, runs
    from reckon.crew import review as review_module
    from reckon.crew import review_records as review_records_module

    # The run's own project is the store the disposition is written to, so
    # --project is optional and a disagreeing one is refused rather than
    # redirecting the write to a store the run does not belong to.
    project = _accept_a_matching_project(reviewed_run_id, project)
    if not project:
        raise click.ClickException(
            f"cannot resolve a project for run {reviewed_run_id!r}; name its "
            "project with --project"
        )
    named_dimension = str(dimension or "").strip() if dimension is not None else ""
    if bool(named_dimension) == (finding_index is not None):
        raise click.ClickException(
            "name exactly one of --dimension and --finding: a disposition "
            "answers one review finding, whether a sub-floor dimension or an "
            "index must be named to answer it"
        )
    rubric = str(review_rubric or "").strip().lower() or None
    if rubric is not None and rubric != review_module.FIGURE_REVIEW_RUBRIC:
        raise click.ClickException(
            f"unknown review rubric {review_rubric!r}; the one rubric a "
            f"disposition may name is {review_module.FIGURE_REVIEW_RUBRIC!r}, "
            "and omitting --rubric answers the run's text review"
        )
    if rubric and named_dimension:
        raise click.ClickException(
            "a figure review scores no dimensions, so --dimension names one it "
            "does not carry; name one of its findings with --finding, or omit "
            "--rubric to answer a dimension of the run's text review"
        )

    # A code review scores no dimensions, so its only disposition space is its
    # findings: a dimension named against one is refused by name rather than
    # resolved to a dimension no code review carries.
    tree: Path | None = None
    code_key = review_dispositions.code_review_identity(reviewed_run_id)
    if code_key and named_dimension:
        raise click.ClickException(
            f"run {reviewed_run_id!r} is a code review, and a code review "
            "scores no dimensions; name one of its findings with --finding, "
            "which is the only space a code review's entries live in"
        )

    named_review = str(review_run or "").strip() if review_run is not None else ""
    named_path: Path | None = None
    if named_review and code_key:
        raise click.ClickException(
            f"run {reviewed_run_id!r} is a code review, and a code review's "
            "record is keyed by the neighbourhood it read rather than by a "
            "review run; --review names no record of it"
        )
    if named_review:
        # The review run named is resolved to the one record it produced,
        # crossing the committed tree and the staging store, so the write is
        # keyed on the review the caller means rather than on the head the
        # run's work happens to be at.
        named_path, named_record = review_records_module.record_for_review_run_anywhere(
            project, reviewed_run_id, named_review, rubric=rubric
        )
        if named_record is None:
            # The store holds nothing under the rubric asked for, but a review
            # writes its record into the reviewed run's own directory before a
            # promotion files it. A record waiting there is a different answer
            # from one that was never written, and it names the command that
            # files it. A record the store already holds under another rubric
            # is neither: its run-local copy stays behind after promotion, so
            # the store is read first and the refusal names the family to
            # select rather than a promotion that has already happened.
            held_elsewhere = [
                family
                for family in review_records_module.review_run_record_rubrics(
                    project, reviewed_run_id, named_review
                )
                if family != (rubric or "")
            ]
            filed = (
                None
                if held_elsewhere
                else review_records_module.filed_unpromoted_review_record(
                    reviewed_run_id, named_review
                )
            )
            if filed is not None:
                raise click.ClickException(
                    _unpromoted_named_review_refusal(
                        reviewed_run_id, named_review, filed[0]
                    )
                )
            raise click.ClickException(
                _no_named_review_record_refusal(
                    project, reviewed_run_id, named_review, rubric
                )
            )
        stored = named_record
        described = ""
        _base_carried, _base, carries_named_head, named_head = (
            review_module.carried_revision_pair(named_record)
        )
        head = named_head if carries_named_head and named_head else ""
    elif rubric:
        # A figure review is stored beside the run's text review under the
        # rubric's own name, and the by-head readers below select text records
        # only, so the figure record is read through the store's rubric-keyed
        # selection: it is the file the writer rewrites and the receipt reads.
        _figure_path, figure_record = review_module.stored_record(
            project, reviewed_run_id, rubric=rubric
        )
        if figure_record is None:
            raise click.ClickException(
                f"run {reviewed_run_id!r} carries no figure review record in "
                f"project {project!r} to record a disposition against"
            )
        stored = figure_record
    elif code_key:
        # A code review is keyed by the neighbourhood it read rather than by a
        # revision, so its record is resolved through the store's own path
        # builder and read directly; no head or run pointer is consulted.
        _record_path, stored = review_dispositions.code_review_record_for_run(
            project, reviewed_run_id
        )
        described = ""
        head = str((stored or {}).get("reviewed_revision") or "")
    else:
        try:
            pointer = runs.read_pointer(reviewed_run_id)
        except runs.CrewError:
            pointer = None
        if pointer is None:
            # A promoted run has no live pointer, and an empty mapping here is a
            # tree of ``.``: the head would be resolved from the caller's own
            # repository and the review selected against a revision belonging to
            # something else.
            tree = None
            try:
                head = _reviewed_head_from_run_records(project, reviewed_run_id)
            except ValueError as exc:
                raise click.ClickException(str(exc)) from exc
        else:
            # The revision the run's work is at, named by the refusal below when
            # the store's record describes another; the record itself is
            # selected through the reading both readers share.
            head, tree = recovery._review_head_and_tree(pointer)
        try:
            if pointer is None:
                stored, described = recovery.select_review_for_head(
                    project, reviewed_run_id, head, tree=tree
                )
            else:
                stored, described = obligations_module.stored_review_for_run(
                    project, reviewed_run_id, pointer
                )
        except (OSError, ValueError) as exc:
            raise click.ClickException(
                f"cannot read the stored review for run {reviewed_run_id!r}: {exc}"
            ) from exc
    if stored is None and described:
        # A repair moves the run's head past the revision its review read. The
        # by-head selection then finds no record describing the new head, but a
        # review of an ancestor is still the run's own evidence about the work
        # under review, so a disposition against it stands: the finding it
        # raises is the work the repair was asked to answer. Accept that record
        # and write the disposition onto it rather than refusing outright.
        repository = tree
        if repository is None:
            try:
                repository = merge_module.project_repository(project)
            except merge_module.MergeError:
                repository = None
        _descent_path, descent_record, _descent_head = (
            review_records_module.stored_review_descending_from(
                project,
                reviewed_run_id,
                head,
                repository=repository,
                rubric=rubric,
            )
        )
        if descent_record is not None:
            stored = descent_record
            described = ""
    if not named_review and not code_key and stored is not None:
        # A run re-reviewed after a repair carries more than one round, and the
        # by-head selection or its descent fallback can land on an earlier one:
        # the descent searches only the committed tree, so a newer round still
        # awaiting promotion is invisible to it. Writing a disposition onto the
        # older record retires a finding by index against a review the caller
        # was not reading, so a call that names no review is refused rather
        # than allowed to answer the wrong round.
        newest = review_records_module.newest_delivered_review(
            project, reviewed_run_id, rubric=rubric
        )
        newest_id = str((newest or {}).get("review_run_id") or "").strip()
        selected_id = str(stored.get("review_run_id") or "").strip()
        if newest_id and newest_id != selected_id:
            raise click.ClickException(
                f"the record selected for run {reviewed_run_id!r} is review "
                f"{selected_id or 'an unidentified review'}, while the run's "
                f"newest delivered review is {newest_id}; a disposition "
                "recorded without --review would answer the older one. Name "
                f"the newer review with --review {newest_id}, or promote it "
                f"first with: crew complete --run {newest_id}"
            )
    if stored is None:
        if described:
            raise click.ClickException(
                f"the stored review for run {reviewed_run_id!r} describes "
                f"{described}, while the run's work is at {head}; a disposition "
                "recorded now would answer a review its own head does not name"
            )
        raise click.ClickException(
            f"no stored review for run {reviewed_run_id!r} in project "
            f"{project!r} to record a disposition against"
        )
    # The head the selected record carries, not the one resolved from the tree:
    # a record that names no revision was selected by the reader's fallback, and
    # naming a revision for it would leave the writer nothing to read back.
    _, _, carries_head, stored_head = review_module.carried_revision_pair(stored)
    reviewed_head_sha = stored_head if carries_head and stored_head else None
    if named_path is not None:
        # The writers select the record they rewrite by the head they are given,
        # so a named review is proved to be the record that head resolves to
        # before anything is written: a sibling review of another review run at
        # the same head would otherwise receive a disposition meant for this one.
        resolved_path, resolved_record = review_module.stored_record(
            project,
            reviewed_run_id,
            reviewed_head_sha=reviewed_head_sha,
            rubric=rubric,
        )
        if (
            resolved_record is None
            or Path(resolved_path).resolve() != Path(named_path).resolve()
        ):
            raise click.ClickException(
                f"review run {named_review!r} cannot be selected on its own: the "
                f"record at head {reviewed_head_sha or 'it names no head'} "
                f"resolves to {str(resolved_path) if resolved_path else 'no file'}"
                f", not to {named_path}; refusing to write a disposition onto a "
                "record other than the review run named"
            )
    try:
        if finding_index is None:
            path = review_dispositions.record_dimension_disposition(
                project,
                reviewed_run_id,
                named_dimension,
                kind=kind,
                node=node_id,
                reason=reason,
                reviewed_head_sha=reviewed_head_sha,
            )
        else:
            path = review_dispositions.record_finding_disposition(
                project,
                reviewed_run_id,
                finding_index,
                kind=kind,
                node=node_id,
                reason=reason,
                reviewed_head_sha=reviewed_head_sha,
                rubric=rubric,
            )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    record = review_dispositions.stored_record_for_disposition(
        project,
        reviewed_run_id,
        reviewed_head_sha=reviewed_head_sha,
        rubric=rubric,
    )
    if finding_index is None:
        dispositions = (record or {}).get(
            review_module.DIMENSION_DISPOSITIONS_KEY
        ) or {}
        entry = dispositions.get(named_dimension.lower())
    else:
        # The disposition is rendered through the findings reader's own predicate,
        # so the receipt reports what a later read of the record reports.
        from reckon.crew.findings import finding_disposition

        entry = finding_disposition(record or {}, finding_index)
    _emit_crew_result(
        {
            "project": project,
            "run_id": reviewed_run_id,
            "dimension": named_dimension or None,
            # The index is named ``finding_index``, not ``finding``: a bare
            # ``finding`` key is in the crew verdict's refusal vocabulary, where
            # a truthy value marks a report carrying a problem, so a receipt
            # naming the index that way would exit non-zero on a success.
            "finding_index": finding_index,
            # The review the disposition was written onto, named by the run that
            # produced it and by the head it read. The path alone does not say
            # which round it holds, so a caller reading only the path cannot
            # tell the record it meant from an older one.
            "review_run_id": str((record or {}).get("review_run_id") or "").strip()
            or None,
            "reviewed_head": reviewed_head_sha,
            "path": str(path),
            "disposition": entry,
        },
        pretty,
    )


def crew_check_manifest(run_id, pretty):
    """Judge a delivered manifest against its own node while its writer can fix it.

    The promotion contract reads the same manifest hours after the worker's
    process has ended, when the only party who can satisfy a finding is a
    coordinator editing an artifact it did not author. This reads the run's
    live pointer, rebuilds the node it records and reports the audit findings,
    so the refusal reaches whoever still holds the pen.

    The scope test resolves declared write paths against the run's own worktree
    and repository, read from the live pointer, because a declaration naming a
    location absolutely only maps to the repository-relative path a manifest
    records when it is resolved against the tree that run worked in. Resolving
    against the caller's working directory instead would judge the same
    manifest differently depending on where the check was invoked from, which
    is the drift between this check and promotion that the shared mapping
    exists to remove.
    """
    from reckon.crew.dispatch import _recorded_task_node
    from reckon.crew.runs import read_pointer

    crew_module, _ = _crew_modules()
    try:
        record = read_pointer(run_id)
        node = _recorded_task_node(record)
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    manifest_path = str(node.manifest_path or "")
    text = ""
    if not manifest_path:
        findings = [f"run {run_id} records no manifest path to check"]
    else:
        try:
            text = Path(manifest_path).read_text(encoding="utf-8")
        except OSError as exc:
            findings = [f"manifest {manifest_path!r} could not be read: {exc}"]
        else:
            worktree = Path(record["worktree"]) if record.get("worktree") else None
            repository = Path(record["repo"]) if record.get("repo") else worktree
            findings = list(
                crew_module.audit_manifest(
                    text,
                    node,
                    worktree=worktree,
                    repository=repository,
                    project=str(record.get("project") or ""),
                )["findings"]
            )
            # A message a coordinator wrote is only delivered if the run's own
            # inbox says so, and the worker's report is what reconciles the two:
            # a receipt with no quoted message is a model that ignored its
            # inbox, and no receipt with no statement is a channel nobody can
            # tell from silence. Read here, where the writer can still fix it.
            from reckon.hooks import worker_inbox

            delivered_finding = worker_inbox.manifest_message_finding(
                text, Path(manifest_path).expanduser().parent
            )
            if delivered_finding:
                findings.append(delivered_finding)
    _emit(
        {
            "ok": not findings,
            "run_id": run_id,
            "node": node.id,
            "manifest_path": manifest_path,
            "findings": findings,
        },
        pretty,
    )
    if findings:
        raise click.exceptions.Exit(1)


def crew_check_review(record_path, pretty, expected_run_id=""):
    """Check whether a delivered run review can be filed, without writing it."""
    import json

    from reckon.crew import review as review_module

    try:
        body = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        findings = [f"record could not be read as JSON: {exc}"]
    else:
        findings = (
            review_module.review_record_refusals(body)
            if isinstance(body, dict)
            else ["record is not an object"]
        )
        # The record's own id is checkable only when the writing run is named,
        # which the ``--run`` form does and the ``--record`` form does not: a
        # record that dropped a suffix from its own run id names a review that
        # never ran, and nothing in the record alone says so.
        if expected_run_id and isinstance(body, dict):
            named = str(body.get("review_run_id") or "").strip()
            if named != expected_run_id:
                findings.append(
                    f"review_run_id {named or '(missing)'!r} is not this run's own "
                    f"id {expected_run_id!r}"
                )
    _emit(
        {"ok": not findings, "record": str(record_path), "findings": findings}, pretty
    )
    if findings:
        raise click.exceptions.Exit(1)


def crew_repair_review(
    reviewed_run_id, record_path, change, reason, pretty, project=None
):
    """Repair a review's status, subject identity or control check, preserving it."""
    from reckon.crew import review as review_module
    from reckon.crew.node import CrewError

    try:
        result = review_module.repair_run_review(
            reviewed_run_id,
            record_path,
            change,
            reason,
            project=project,
            session=_gate_session(),
        )
    except (OSError, ValueError, TypeError, CrewError) as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


@crew.command(name="check")
@click.option(
    "--manifest", "manifest", is_flag=True, help="Check a run's delivered manifest."
)
@click.option(
    "--review", "review", is_flag=True, help="Check a delivered or stored run review."
)
@click.option("--run", "run_id", help="Run whose manifest or stored review to check.")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option(
    "--record",
    "record_path",
    type=click.Path(path_type=Path),
    help="Delivered review record to check.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_check(manifest, review, run_id, record_path, pretty, project=None):
    """Judge a delivered manifest or run review against its filing contract."""
    _accept_a_matching_project(run_id, project)
    if manifest == review:
        raise click.UsageError("choose exactly one of --manifest or --review")
    if manifest:
        if not run_id or record_path:
            raise click.UsageError(
                "--manifest needs --run and does not accept --record"
            )
        return crew_check_manifest(run_id, pretty)
    if bool(run_id) == bool(record_path):
        raise click.UsageError("--review needs exactly one of --run or --record")
    expected_run_id = ""
    if run_id:
        from reckon.crew import review as review_module
        from reckon.crew import runs as runs_module
        from reckon.crew.node import CrewError
        from reckon.crew.recovery_review_delivery import (
            _declared_head_keyed_record,
            _is_review_run,
        )

        try:
            pointer = runs_module.read_pointer(run_id)
            project = str(pointer["project"])
        except (KeyError, OSError, ValueError, CrewError) as exc:
            raise click.ClickException(
                f"run {run_id} could not be resolved: {exc}"
            ) from exc
        # Only a review run's record owes that run's own id; a check run
        # against the reviewed run judges the record delivered to it, not the
        # reviewer's identity.
        expected_run_id = run_id if _is_review_run(pointer) else ""
        record_path, _ = review_module.stored_record(project, run_id)
        if record_path is None:
            # A review run's record is filed under the run it reviewed, at the
            # head-keyed path its own dispatch declared, so the store answers
            # for the reviewed run and not for the writer. Read the declared
            # path, which is where ``crew complete`` reads this run's verdict
            # from, so the check judges the record that run actually wrote.
            declared = _declared_head_keyed_record(pointer, project)
            if declared is not None and declared[0].is_file():
                record_path = declared[0]
        if record_path is None:
            raise click.ClickException(f"run {run_id} has no stored review")
    return crew_check_review(record_path, pretty, expected_run_id=expected_run_id)


@crew.command(name="repair")
@click.option(
    "--status",
    type=click.Choice(["complete", "blocked", "failed"]),
    help="Replace the run's manifest status word.",
)
@click.option(
    "--review",
    "repair_review",
    is_flag=True,
    help="Repair a review's status or missing subject.",
)
@click.option(
    "--arm",
    type=click.Choice(["baseline_suite", "after_suite"]),
    default=None,
    help="Re-point a suite arm's revision.",
)
@click.option(
    "--revision",
    default=None,
    help="The commit object id the re-pointed arm's command ran against.",
)
@click.option(
    "--command",
    "arm_command",
    default="",
    help="The command the re-pointed arm ran, when it differs from the recorded one.",
)
@click.option(
    "--log-path",
    "arm_log_path",
    default="",
    help="The log the re-pointed arm wrote, when the recorded one is wrong; a run keeps the files it was armed with otherwise.",
)
@click.option(
    "--run", "run_id", required=True, help="Run whose manifest or review is repaired."
)
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option(
    "--record",
    "record_path",
    type=click.Path(path_type=Path),
    help="Delivered review record to repair.",
)
@click.option("--set", "change", help="Review field and value to repair.")
@click.option("--reason", required=True, help="Why the recorded repair is justified.")
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_repair(
    status,
    repair_review,
    arm,
    revision,
    arm_command,
    arm_log_path,
    run_id,
    record_path,
    change,
    reason,
    pretty,
    project=None,
):
    """Repair a manifest's status word, a suite arm's revision, or a review's fields."""
    resolved_project = _accept_a_matching_project(run_id, project)
    if sum((bool(status), repair_review, bool(arm))) != 1:
        raise click.UsageError("choose exactly one of --status, --review or --arm")
    if status:
        if record_path or change:
            raise click.UsageError("--status does not accept --record or --set")
        return crew_repair_status(run_id, status, reason, pretty)
    if arm:
        if record_path or change:
            raise click.UsageError("--arm does not accept --record or --set")
        if not revision:
            raise click.UsageError("--arm needs --revision")
        return crew_repair_arm(
            run_id, arm, revision, reason, arm_command, arm_log_path, pretty
        )
    if not record_path or not change:
        raise click.UsageError("--review needs --record and --set")
    return crew_repair_review(
        run_id, record_path, change, reason, pretty, project=resolved_project
    )


@crew.command(name="supersede-review")
@click.option(
    "--project", required=True, help="Project whose committed ledger holds the row."
)
@click.option(
    "--run", "run_id", required=True, help="Run whose review row is corrected."
)
@click.option("--reason", required=True, help="Why the row's review is superseded.")
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_supersede_review(project, run_id, reason, pretty):
    """Append a correction that supersedes a misattributed row's review; every reader then reads the row as unreviewed."""
    _accept_a_matching_project(run_id, project)
    from reckon.crew.node import CrewError

    try:
        result = supersede_run_review(project, run_id, reason)
    except (OSError, ValueError, TypeError, CrewError) as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


def _dispatched_head_for_row(row: Mapping[str, Any]) -> str:
    """The head a committed row was dispatched to read, or "" when it names none.

    The strongest source is a declared ``.at-<head>`` write path, read through
    the delivery code's own predicate so a path a reviewer was granted names the
    head without the name being parsed a second time. Falling back, the head
    suffix the review node id mints names the same revision when the dispatch
    composed a head-keyed id; a hand dispatch under a coordinator's own id
    carries neither source and is left unresolved rather than guessed.
    """
    from reckon.crew.recovery_review_dispatch import _review_record_subject
    from reckon.crew.recovery_vocabulary import REVIEW_NODE_PREFIX
    from reckon.crew.repair import round_node_head_suffix

    definition = row.get("node_definition")
    write_paths = (
        definition.get("write_paths") if isinstance(definition, Mapping) else None
    )
    for declared in write_paths or []:
        _run_id, head = _review_record_subject(Path(str(declared)))
        if head:
            return head
    return round_node_head_suffix(str(row.get("node") or ""), REVIEW_NODE_PREFIX)


def supersede_run_review(project: str, run_id: str, reason: str) -> dict[str, Any]:
    """Append one review correction to a run's committed row, correcting it.

    A committed row records what a promotion believed when it landed, and that
    belief is evidence in its own right, so a row whose review fields describe
    another round is never rewritten in place. The correction is appended
    beside the recorded fields instead: it names the head the row was
    dispatched to read, the head it recorded, the reason and the field it
    supersedes. Every reader of a row's review reads the correction through the
    ledger's own accessor, so a corrected row reads as a run with no review.

    Three row shapes are refused and left untouched, so a second run of the
    verb cannot append a second correction to one row. A row whose recorded
    head is the same revision as its dispatched head was not misattributed and
    has nothing to correct. A row naming no dispatched head from any source
    cannot be compared, so its attribution is unknown rather than wrong. A row
    that already carries a correction has been corrected once.
    """
    import json

    from reckon import ledger
    from reckon.crew.promotion_scope import _commit_landing_writes
    from reckon.crew.recovery_review_subject import same_revision
    from reckon.crew.review import carried_revision_pair

    explanation = str(reason or "").strip()
    if not explanation:
        raise ValueError("a review correction requires a non-empty --reason")

    source = ledger.run_path(project, run_id, None)
    resolved_source = source.resolve()
    row: Mapping[str, Any] | None = None
    if resolved_source.is_file():
        loaded = json.loads(resolved_source.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            row = loaded
    aggregate, version = ledger.load_aggregate(project)
    rows = aggregate["runs"]
    index = next(
        (
            position
            for position, item in enumerate(rows)
            if isinstance(item, Mapping) and str(item.get("run_id") or "") == run_id
        ),
        None,
    )
    if row is None:
        if index is None:
            raise ValueError(
                f"run {run_id!r} names no committed row for {project!r}: neither "
                f"{source} nor the project's ledger holds it"
            )
        row = dict(rows[index])

    if row.get("review_correction"):
        raise ValueError(f"run {run_id!r} already carries a review correction")

    dispatched = _dispatched_head_for_row(row)
    if not dispatched:
        raise ValueError(
            f"run {run_id!r} names no dispatched head to compare against, so its "
            "attribution cannot be judged"
        )
    review = row.get("review")
    if not isinstance(review, Mapping):
        raise TypeError(f"run {run_id!r} carries no review to supersede")
    _base_carried, _base, _head_carried, recorded_head = carried_revision_pair(review)
    recorded = str(recorded_head or "").strip()
    if not recorded:
        raise ValueError(f"run {run_id!r} records no reviewed head to supersede")
    if same_revision(recorded, dispatched):
        raise ValueError(
            f"run {run_id!r} records the head it was dispatched to read "
            f"({recorded}); its review is correctly attributed and is left as it is"
        )

    correction = {
        "time": datetime.now(UTC).isoformat(),
        "reason": explanation,
        "dispatched_head": dispatched,
        "recorded_head": recorded,
        "superseded_field": "review",
    }
    corrected = dict(row)
    corrected["review_correction"] = correction

    if index is not None:
        rows[index] = corrected
        ledger.write(project, aggregate, version)
    else:
        ledger.write_run_file(project, corrected, mode=None)

    resolved_aggregate = ledger.ledger_path(project).resolve()
    checkout = resolved_aggregate.parents[2]
    paths = [ledger.ledger_path(project)]
    if resolved_source.is_file():
        paths.append(source)
    landing = _commit_landing_writes(
        run_id=run_id,
        verdict="superseded",
        checkout=checkout,
        paths=paths,
        subject=f"supersede-review({run_id}): append a review correction",
        body=(
            "Append one review correction to a misattributed run's committed "
            "ledger row, so every reader of its review reads the row as "
            "unreviewed without rewriting the fields the promotion recorded."
        ),
    )
    return {
        "project": project,
        "run_id": run_id,
        "correction": correction,
        "landing": landing,
    }


# The one refusing status a review's own fold answers. A run that ended
# normally left scope work outstanding for the review that read it, so a review
# that folded a finding back into that same node is a scope decision the
# boundary can be moved for. A run reporting failed states no such decision, so
# the fold does not reach it.
WIDEN_FOLDED_MANIFEST_STATUS = "complete"


WIDEN_RULE = (
    "a stopped run is widened by its coordinator, or a live run by its own "
    "worker granting itself a path no live run claims, because any other "
    "widening would move the boundary a live worker is writing against"
)


def _manifest_reported_status(record: Mapping[str, Any]) -> str:
    """The status a run's own manifest reports, or "" when none can be read.

    A run launched through a backend folds its phase from its stream's terminal
    event, so a worker that writes ``status: blocked`` and ends its turn folds
    to ``complete`` and the one place the block is stated -- the delivery the
    worker wrote -- is never consulted. This reads that file, because it is the
    authority whose mirror the folded phase is. A manifest that is absent,
    unreadable, older than the attempt that is reading it, or still carrying the
    dispatch contract's unsubstituted status choice reports no status rather
    than a wrong one, and eligibility then rests on the phase alone.
    """
    from reckon.crew.reports import (
        ManifestParseError,
        manifest_status_is_template,
        parse_manifest,
    )

    path = str(record.get("manifest_path") or "").strip()
    if not path:
        return ""
    crew_module, _ = _crew_modules()
    if not crew_module._manifest_freshness(record)[1]:
        # A resumed attempt points at the same delivery path, so a terminal
        # status left there by the attempt before it is not this attempt's
        # verdict. Only a manifest written after the attempt began is read.
        return ""
    try:
        delivered = parse_manifest(Path(path).read_text(encoding="utf-8"))
    except (OSError, ManifestParseError):
        return ""
    status = str(delivered.get("status") or "").strip().lower()
    return "" if manifest_status_is_template(status) else status


def _widen_folded_disposition(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The folded dimension authorising this run's fence, or ``None``.

    A review that scored a dimension below its floor records what answered it in
    the run's own review record, and one of the closed kinds names the node the
    finding was folded into. When the node it names is the run's own node, the
    finding is the run's to repair, and the repair resume is the only moment the
    boundary can be moved for it: after the resume the run reads working and a
    widening refuses a live worker. So this read is what makes that grant
    reachable, and it is scoped as narrowly as the finding is -- a fold naming
    any other node is a finding some other run carries, and answers nothing here.

    The record read is the one the disposition writers rewrite, so a code review
    and a run review are both reached, and it is selected by the run's own id
    rather than by a head: the finding is about the run, not about one revision
    of it. A run with no stored record, a store that cannot be read, and a
    record carrying no dispositions all answer ``None``, which is the absence of
    a fold rather than an unreadable one, because the refusal a fold answers is
    stated elsewhere and a raise here would replace it.

    The returned row carries the dimension, the folded node and the recorded
    kind, so a caller records the grant against the finding that needed it.
    """
    project = str(record.get("project") or "").strip()
    run_id = str(record.get("run_id") or "").strip()
    node = record.get("node")
    node_id = str(node.get("id") or "").strip() if isinstance(node, Mapping) else ""
    if not project or not run_id or not node_id:
        return None
    from reckon.crew.review import DIMENSION_DISPOSITIONS_KEY
    from reckon.crew.review_dispositions import stored_record_for_disposition

    try:
        stored = stored_record_for_disposition(project, run_id)
    except (OSError, ValueError):
        return None
    if not isinstance(stored, Mapping):
        return None
    dispositions = stored.get(DIMENSION_DISPOSITIONS_KEY)
    if not isinstance(dispositions, Mapping):
        return None
    for dimension in sorted(dispositions):
        entry = dispositions.get(dimension)
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("kind") or "").strip() != "folded":
            continue
        if str(entry.get("node") or "").strip() != node_id:
            continue
        return {
            "dimension": str(dimension),
            "node": node_id,
            "kind": "folded",
        }
    return None


@crew.command(name="widen")
@click.option("--run", "run_id", required=True, help="Run whose fence to widen.")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option(
    "--write-path",
    "write_paths",
    multiple=True,
    required=True,
    help="Path to add to the run's declared write scope. Repeat for each path.",
)
@click.option(
    "--reason",
    "reason",
    default="",
    help=("Why the path is added. Recorded with a self-grant, and required for one."),
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_widen(run_id, write_paths, pretty, project=None, reason=""):
    """Add a path to a stopped run, or to the run's own worker.

    Claim mutation checks the worker and peer claims under the pointer lock.
    The run's phase and manifest status describe its work, not whether its
    process can still write against the boundary being moved.

    ``RECKON_RUN_ID`` names the run whose worker this process is, so a worker's
    ``--run`` must name it: the live-worker exception is the worker moving its
    own boundary, never another run's. A self-widen states its reason, which is
    recorded with the grant.
    """
    _accept_a_matching_project(run_id, project)
    crew_module, _ = _crew_modules()
    own_run = str(os.environ.get("RECKON_RUN_ID") or "").strip()
    if own_run and own_run != run_id:
        raise click.ClickException(
            f"run {own_run!r} is this worker's own run; a worker widens only its "
            f"own scope, never run {run_id!r}"
        )
    self_widen = bool(own_run) and own_run == run_id
    if self_widen and not str(reason).strip():
        raise click.ClickException(
            "a self-widen requires --reason, which is recorded with the grant"
        )
    from reckon.crew.claims import (
        ClaimAmendmentRefusedError,
        widen_claim,
        widen_takes_effect,
    )
    from reckon.crew.dispatch_claims import declared_write_grants

    try:
        updated, added = widen_claim(
            run_id, write_paths, reason=reason, self_widen=self_widen
        )
    except ClaimAmendmentRefusedError as exc:
        raise click.ClickException(
            f"{exc}; use `crew resume` once its turn has ended"
        ) from exc
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(
        {
            "run_id": run_id,
            "phase": str(updated.get("phase") or ""),
            "manifest_status": _manifest_reported_status(updated),
            "node": str((updated.get("node") or {}).get("id") or ""),
            "session_id": str(updated.get("session_id") or ""),
            "folded_disposition": _widen_folded_disposition(updated),
            "self_widen": self_widen,
            "added": added,
            "takes_effect": widen_takes_effect(updated),
            "write_paths": [
                str(path)
                for path in (updated.get("node") or {}).get("write_paths") or ()
            ],
            "grants": declared_write_grants(updated),
        },
        pretty,
    )


@crew.command(name="drain")
@click.option("--project", required=True, help="Project whose live pointers to drain.")
@click.option(
    "--session",
    default=None,
    help=(
        "Count only this session's outstanding runs while reporting peer-session "
        "rows separately. Omit for the project-wide count."
    ),
)
@click.option(
    "--leave",
    "leaves",
    multiple=True,
    metavar="RUN=DISPOSITION",
    help=(
        "Record why a live run remains: handed-off or still-working. "
        "Repeat for each deliberate remainder."
    ),
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_drain(project, session, leaves, pretty):
    """Report the session-closure count and dispositions for live run pointers."""
    crew_module, _ = _crew_modules()
    requested = []
    for leave in leaves:
        run_id, separator, disposition = leave.partition("=")
        if not separator or not run_id.strip() or not disposition.strip():
            raise click.ClickException(f"--leave {leave!r} must be RUN=DISPOSITION")
        if disposition.strip() not in crew_module.RUN_DRAIN_DISPOSITIONS:
            allowed = ", ".join(crew_module.RUN_DRAIN_DISPOSITIONS)
            raise click.ClickException(
                f"run disposition {disposition.strip()!r} is not one of {allowed}"
            )
        requested.append((run_id.strip(), disposition.strip()))

    try:
        recorded = [
            crew_module.record_run_disposition(
                run_id,
                disposition,
                project=project,
                session=session,
            )
            for run_id, disposition in requested
        ]
        result = crew_module.drain(project, session=session)
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(
        {
            **result,
            "recorded": [
                {
                    "run_id": row.get("run_id"),
                    "disposition": row.get("closure_disposition"),
                }
                for row in recorded
            ],
        },
        pretty,
    )


@crew.command(name="promotions")
@click.option(
    "--window",
    "window_seconds",
    type=float,
    default=3600.0,
    help="Seconds back over which finished promotions are counted.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_promotions(window_seconds, pretty):
    """Report the promotion queue: waiting, oldest wait, and drain rate.

    A coordinator reads this to answer whether the queue is draining and, when
    it is not, which request has been waiting longest.
    """
    from reckon.crew.promotion_requests import promotion_queue_report

    _emit_crew_result(promotion_queue_report(window_seconds=window_seconds), pretty)


@crew.command(name="ack")
@click.option(
    "--run",
    "run_id",
    default=None,
    help="Run whose obligations are deliberately deferred; live or promoted.",
)
@click.option(
    "--notice", "notice_id", default=None, help="Model notice to acknowledge."
)
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option(
    "--reason",
    required=True,
    help="Why the deferral is deliberate, for example awaiting a peer's release.",
)
@click.option(
    "--until",
    default=None,
    help="ISO-8601 instant the deferral expires; the obligation returns after it.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
@click.option(
    "--until-condition",
    default=None,
    help='End early on a named JSON condition: {"condition":"review stored","files":["/path"]} '
    'or {"condition":"review accepted","probe":["program","argument"],"terminal":["accepted"]}.',
)
def crew_ack(
    run_id, notice_id, reason, until, pretty, project=None, until_condition=None
):
    """Defer one run's obligations until an instant, recording why.

    A live run's deferral is written beside its pointer; one for a run already
    promoted is written under the crew home and swept once its instant passes.
    """
    resolved_project = _accept_a_matching_project(run_id, project)
    if bool(run_id) == bool(notice_id):
        raise click.ClickException("exactly one of --run and --notice is required")
    if notice_id:
        if until_condition is not None:
            raise click.ClickException("--notice takes no --until-condition")
        if until:
            raise click.ClickException("--notice takes no --until")
        from reckon.crew.model_catalogue import acknowledge_notice

        try:
            updated = acknowledge_notice(notice_id, reason)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        _emit_crew_result(
            {"notice_id": notice_id, "acknowledgement": updated["acknowledgement"]},
            pretty,
        )
        return
    if not until:
        raise click.ClickException("--run requires --until")
    crew_module, _ = _crew_modules()
    from reckon.crew import runs as runs_module

    try:
        updated = runs_module.record_run_acknowledgement(
            run_id,
            reason,
            until,
            project=resolved_project,
            until_condition=until_condition,
        )
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(
        {
            "run_id": run_id,
            "acknowledgement": updated.get("acknowledgement"),
        },
        pretty,
    )


@crew.group(name="suite")
def crew_suite():
    """The project's declared suite: run it once, or waive its hold."""
    return


def _suite_project_root(project: str, checkout_path: Path | None) -> Path:
    """Return the checkout root a project's suite runs and is recorded in.

    A project's registered mount decides it, never the caller's enclosing
    checkout, so a run started from elsewhere still lands its record where the
    promotion that reads it will look. A project with no mount needs an explicit
    ``--checkout-path``, because a suite run filed under the wrong root would be
    invisible to the very promotion it is meant to answer.
    """
    from reckon.crew.dispatch import project_mount_repository

    if checkout_path is not None:
        return checkout_path.expanduser().resolve()
    mount = project_mount_repository(project)
    if mount is None:
        raise click.ClickException(
            f"project {project!r} has no registered mount; pass --checkout-path "
            "naming the repository its suite runs in"
        )
    return mount


@crew_suite.command(name="run")
@click.option("--project", required=True, help="Project whose declared suite to run.")
@click.option(
    "--run",
    "run_id",
    default=None,
    help="Live run whose base and head arms to measure.",
)
@click.option("--partition", default=None, help="Compute partition for the run's arms.")
@click.option(
    "--timeout-seconds",
    type=click.FloatRange(min=0, min_open=True),
    default=600,
    help="Bound for each run arm.",
)
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root whose suite is run (default: the registered mount).",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_suite_run(project, run_id, partition, timeout_seconds, checkout_path, pretty):
    """Run the project's declared suite, or one live run's base and head arms.

    With --run, resolve the run's armed command separately at its base and
    committed HEAD, submit each arm to --partition, and return baseline_suite
    and after_suite fields ready for the worker's manifest. Every arm creates
    its own log beside the recorded manifest and keeps its revision, command
    and exit receipt there.

    Each runs under its own declared budget and is recorded as its own row, so a
    slow or browser-driven population keeps its time and its failure ids
    separable from the standing suite's: a population's failing run does not
    read as the standing suite's latest run and does not hold a promotion the
    standing suite would allow. One row per declared population plus the
    standing suite's own row is written and reported.
    """
    from reckon.crew import standing_suite

    if run_id:
        _accept_a_matching_project(run_id, project)
        root = _suite_project_root(project, checkout_path)
        try:
            pointer = standing_suite.worker_context(run_id, project, root)
            result = standing_suite.run_node_arms(
                pointer=pointer,
                repository=root,
                run_id=run_id,
                partition=partition
                or standing_suite.node_gate_partition(
                    (pointer.get("node") or {}).get("done_when", "")
                ),
                timeout_seconds=timeout_seconds,
            )
        except (standing_suite.StandingSuiteError, OSError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        _emit_crew_result(result, pretty)
        return
    if partition:
        raise click.UsageError("--partition requires --run")

    _, flight_module = _crew_modules()
    root = _suite_project_root(project, checkout_path)
    try:
        config = flight_module.resolve(project, checkout_path=root).config
    except flight_module.FlightConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    declaration = flight_module.review_suite(config)
    if declaration is None:
        raise click.ClickException(
            f"project {project!r} declares no review.suite command, so there is "
            "nothing to run"
        )
    runs_dir = standing_suite.suite_runs_dir(root, project)
    standing_log = runs_dir / f"suite-{time.time_ns()}.log"
    gate = _gate_opened(
        project,
        verb=SUITE_RUN,
        checkout=root,
        command=_declared_command(declaration),
    )
    record = standing_suite.run(root, declaration, standing_log)
    standing_suite.record(root, project, record)
    populations = []
    for name, population in standing_suite.population_declarations(config):
        population_log = runs_dir / f"population-{name}-{time.time_ns()}.log"
        population_record = standing_suite.run(
            root, population, population_log, population=name
        )
        path = standing_suite.record(root, project, population_record)
        populations.append(
            {"population": name, "path": str(path), "record": population_record}
        )
    _gate_closed(gate, exit_status=_gate_exit_status(record))
    # The standing suite's own fields ride at the top level, so the command's
    # exit verdict answers the standing suite alone: a named population's
    # failure is recorded on its own row and does not fail this command.
    _emit_crew_result(
        {"project": project, **record, "populations": populations}, pretty
    )


@crew_suite.command(name="waive")
@click.option("--project", required=True, help="Project whose hold is waived.")
@click.option("--reason", required=True, help="Why the hold is lifted.")
@click.option("--who", default="lead", show_default=True, help="Who waived it.")
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root whose state is written (default: the registered mount).",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_suite_waive(project, reason, who, checkout_path, pretty):
    """Record a waiver that lifts the standing-suite hold."""
    from reckon.crew import standing_suite

    if not reason.strip():
        raise click.ClickException("--reason must not be empty")
    root = _suite_project_root(project, checkout_path)
    path = standing_suite.record_waiver(root, project, who=who, why=reason)
    _emit_crew_result({"project": project, "waiver": str(path)}, pretty)


@crew.command(name="persist")
@click.argument("figure", type=click.Path(path_type=Path, exists=True))
@click.option(
    "--data",
    "data_files",
    multiple=True,
    type=click.Path(path_type=Path, exists=True),
    help="A data file behind the figure; repeat for several.",
)
@click.option("--project", required=True, help="Project the item belongs to.")
@click.option("--plan", default=None, help="Plan the item is attributed to.")
@click.option("--section", default=None, help="Plan section the item belongs to.")
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_persist(figure, data_files, project, plan, section, pretty):
    """Persist one report item outside the crew home, figure only by default.

    The figure, and any ``--data`` file named beside it, is copied into the
    project's declared persist root, each copy is checked against its source,
    and one record per copy is appended to the project's persisted-items
    resource. A project with no persist root declared is refused and names the
    setting.
    """
    from reckon.crew import persist as persist_module

    try:
        records = persist_module.persist_item(
            figure,
            data_files,
            project=project,
            plan=plan,
            section=section,
        )
    except persist_module.PersistError as exc:
        _emit_crew_result(
            {"ok": False, "error": "persist_refused", "detail": str(exc)}, pretty
        )
        return
    _emit_crew_result(
        {"ok": True, "project": project, "records": records},
        pretty,
    )


@crew.command(name="retention-sweep")
@click.option(
    "--project",
    default=None,
    help="Confine the pass to one mounted project; every mount by default.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    default=None,
    help="Remove at most this many run directories in one pass.",
)
@click.option(
    "--apply",
    is_flag=True,
    help="Perform the removals; omission reports the exact dry run.",
)
@click.option(
    "--install-timer",
    "install_timer",
    is_flag=True,
    help="Write the hourly user service and timer, and start the timer.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_retention_sweep(project, limit, apply, install_timer, pretty):
    """Retire run directories past their retention window across every mounted project.

    The pass runs the run-directory retention alone, judging each directory
    against the ledger of the project that dispatched it, and removes at most
    one pass's worth so it stays short on shared storage. ``--install-timer``
    writes the hourly user units the sweep runs from.
    """
    from reckon.crew import gc as gc_module

    if install_timer:
        from reckon import service

        try:
            result = gc_module.install_retention_timer()
        except service.ServiceError as exc:
            raise click.ClickException(
                f"could not install the retention timer: {exc}"
            ) from exc
        _emit(
            {
                "changed": result["changed"],
                "service": str(result["service"]),
                "timer": str(result["timer"]),
            },
            pretty,
        )
        return
    settings = {} if limit is None else {"limit": limit}
    report = gc_module.retention_sweep(project=project, apply=apply, **settings)
    _emit_crew_result(report, pretty)


def _staging_root_overrides(values: Sequence[str]) -> dict[str, str] | None:
    """Parse ``PROJECT=PATH`` staging-root options into a mapping.

    One malformed value refuses the whole pass rather than being dropped: a
    measurement that silently judged a project against its unset config would
    report moved folders as outside the permitted roots and read as a finding
    about the store rather than about the command line.
    """
    roots: dict[str, str] = {}
    for value in values:
        project, separator, path = value.partition("=")
        if not separator or not project.strip() or not path.strip():
            raise click.ClickException(
                f"--staging-root takes PROJECT=PATH, not {value!r}"
            )
        roots[project.strip()] = path.strip()
    return roots or None


@crew.command(name="gc")
@click.option(
    "--repo",
    default=None,
    type=click.Path(path_type=Path),
    help="Repository whose managed worktrees are inspected.",
)
@click.option(
    "--project",
    default=None,
    help="Project ledger used for transient run cleanup; all local ledgers by default.",
)
@click.option(
    "--integrated-into",
    default="HEAD",
    show_default=True,
    help="Revision that must contain a worktree commit before removal.",
)
@click.option(
    "--retention-days",
    type=click.IntRange(min=0),
    default=30,
    show_default=True,
    help="Keep promoted run directories for at least this many days.",
)
@click.option(
    "--apply",
    is_flag=True,
    help="Perform eligible removals; omission reports the exact dry run.",
)
@click.option(
    "--confirm-cross-repo",
    is_flag=True,
    help=(
        "Allow --repo to disagree with --project's registered checkout, "
        "stating the cross-pairing deliberately."
    ),
)
@click.option(
    "--scratch",
    is_flag=True,
    help=(
        "Survey the node-local scratch directories runs own, and the stray "
        "trees no run can be attributed to. A directory is removed only when "
        "its run has no live pointer and a terminal record; never by age."
    ),
)
@click.option(
    "--run",
    "run_id",
    default=None,
    help=(
        "Confine the sweep to this run's own worktree, pointer and run "
        "directory, so clearing one held tree cannot reach a peer's."
    ),
)
@click.option(
    "--pin-unique-commits",
    is_flag=True,
    help=(
        "Release a dirty worktree whose commits have no patch-equivalent on "
        "--integrated-into by first pinning those commits to an archive ref "
        "under refs/reckon/archive/; needs --apply to act."
    ),
)
@click.option(
    "--maintain",
    is_flag=True,
    help=(
        "Pack the repository's object store instead of surveying worktrees: "
        "loose and small packs are repacked, unreachable objects are kept in a "
        "cruft pack, a stale gc.log is cleared, and the counts before and after "
        "are recorded. This is the pass the schedule runs."
    ),
)
@click.option(
    "--staging-root",
    "staging_roots",
    multiple=True,
    metavar="PROJECT=PATH",
    help=(
        "Judge this project's moved items against PATH instead of the root its "
        "flight config declares. Repeat once per project; it is for a one-off "
        "measurement of a store whose project declarations follow."
    ),
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_gc(
    repo,
    project,
    integrated_into,
    retention_days,
    apply,
    confirm_cross_repo,
    scratch,
    run_id,
    pin_unique_commits,
    maintain,
    staging_roots,
    pretty,
):
    """Report workspaces whose integrated state makes them disposable; remove on request."""
    _accept_a_matching_project(run_id, project)
    crew_module, flight_module = _crew_modules()
    if scratch and run_id:
        raise click.ClickException(
            "--run names one run's worktree, which the scratch survey does "
            "not cover; drop either --run or --scratch"
        )
    if maintain and (scratch or run_id):
        raise click.ClickException(
            "--maintain packs the repository's object store; it takes neither "
            "--scratch nor --run, which survey and clear worktrees"
        )
    try:
        repo_root = _resolved_gc_repo(
            crew_module, flight_module, repo, project, confirm_cross_repo
        )
        if maintain:
            from reckon.crew import repository_maintenance

            report = repository_maintenance.maintenance_pass(repo_root)
        elif scratch:
            from reckon.crew.routing import garbage_collect_scratch

            report = garbage_collect_scratch(
                repo=repo_root, project=project, apply=apply
            )
        else:
            report = crew_module.garbage_collect(
                repo=repo_root,
                project=project,
                integrated_into=integrated_into,
                retention_days=retention_days,
                apply=apply,
                pin_unique_commits=pin_unique_commits,
                run_id=run_id,
                staging_roots=_staging_root_overrides(staging_roots),
            )
    except crew_module.CrewError as exc:
        partial = getattr(exc, "partial", None)
        if partial is None:
            raise click.ClickException(str(exc)) from exc
        # A sweep that stops mid-pass has already removed and refused trees: a
        # gc that has deleted something must say so before it exits nonzero.
        _emit({"ok": False, "error": str(exc), **partial}, pretty)
        raise click.exceptions.Exit(1) from exc
    _emit_crew_result(report, pretty)


def _refuse_a_budget_above_the_resume_fence(
    time_budget: str, *, over_fence: str, config: Mapping[str, Any] | None
) -> None:
    """Refuse a resumed allowance above the fence unless a reason is recorded.

    The fence bounds a run's own clock, so a resume that states a longer one is
    the door through it rather than a bypass around it: the caller states why
    with ``--over-fence``, and that reason is recorded on the run beside the
    allowance. Without one the refusal stands and names the option, exactly as
    a dispatch above the fence is refused.
    """
    from reckon.crew.node import CrewError, parse_duration
    from reckon.crew.routing import resolved_time_ceiling

    try:
        seconds = parse_duration(time_budget)
        ceiling = resolved_time_ceiling(config or {})
        ceiling_seconds = parse_duration(ceiling) if ceiling else None
    except CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    if ceiling_seconds is not None and seconds > ceiling_seconds and not over_fence:
        raise click.ClickException(
            f"budget {time_budget} exceeds the resolved fence {ceiling}; "
            "split the work, or pass --over-fence REASON to resume above it"
        )


def _record_resumed_time_budget(
    run_id: str, *, time_budget: str, over_fence: str
) -> None:
    """Store a resume's allowance on the run, with the reason it was raised.

    The pointer's node is what the resumed attempt's fence is composed from, so
    the new allowance is written there rather than carried only by the launch.
    Each change is kept on the run so a later reader can see the clock the
    attempt before it was judged against.
    """
    from reckon.crew import runs as runs_module

    def apply(record: dict[str, Any]) -> dict[str, Any]:
        node = dict(record.get("node") or {})
        if not node:
            raise runs_module.CrewError(
                f"run {run_id!r} records no node, so no allowance can be changed"
            )
        previous = str(node.get("time_budget") or "")
        if previous == time_budget:
            return record
        node["time_budget"] = time_budget
        change: dict[str, Any] = {
            "from": previous,
            "to": time_budget,
            "at": datetime.now(UTC).isoformat(),
        }
        if over_fence:
            change["reason"] = over_fence
        record["node"] = node
        record["budget_changes"] = [
            *(dict(item) for item in record.get("budget_changes") or ()),
            change,
        ]
        return record

    runs_module._mutate_pointer(run_id, apply)


@crew.command(name="resume")
@click.option("--run", "run_id", help="Run id to answer or reopen.")
@click.option("--project", help="Project whose ready runs to sweep.")
@click.option("--advice", default="", help="The orchestrator's answer.")
@click.option(
    "--ready", is_flag=True, help="Resume every newly ready run in a project."
)
@click.option(
    "--reopen",
    is_flag=True,
    help="Reopen a halted or completed run before resuming it.",
)
@click.option(
    "--write-path",
    "write_paths",
    multiple=True,
    help="Path to add to a reopened run's write scope. Repeat as needed.",
)
@click.option(
    "--backend",
    default="",
    help="Move the blocked run to this backend while retaining its identity.",
)
@click.option("--model", default="", help="Model served by the destination backend.")
@click.option(
    "--reason",
    default="",
    help="Why a backend move is required; recorded in the run's lane history.",
)
@click.option(
    "--estimated-hours",
    type=click.FloatRange(min=0.0, min_open=True),
    default=None,
    help="Neutral worker-hours for a backend move.",
)
@click.option(
    "--time-budget",
    "time_budget",
    default="",
    help="Wall-clock allowance for the resumed attempt, e.g. 45m.",
)
@click.option(
    "--over-fence",
    "over_fence",
    default="",
    help="Why the resumed allowance exceeds the fence; without it it is refused.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report a ready-run sweep without resuming anything.",
)
@click.option(
    "--print-only",
    is_flag=True,
    help="Show the resume invocation without running it.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_resume(
    run_id,
    project,
    advice,
    ready,
    reopen,
    write_paths,
    backend,
    model,
    reason,
    estimated_hours,
    time_budget,
    over_fence,
    dry_run,
    print_only,
    pretty,
):
    """Resume one stopped run, every ready run, or a run on another backend.

    The ready sweep answers provider holds and declared external waits.
    Reopening optionally grants paths and repairs a stopped delivery before its session
    continues; a backend move may choose the lane's declared model. A resume
    may state a new allowance with ``--time-budget``, recorded on the run so
    the attempt it launches is judged against that clock rather than the one
    the run was dispatched under; an allowance above the fence needs
    ``--over-fence`` and the reason it carries.
    """
    _accept_a_matching_project(run_id, project)
    if ready:
        if not project or run_id or reopen or backend or model or write_paths or advice:
            raise click.UsageError("--ready needs --project and no single-run options")
        from reckon.crew.node import CrewError
        from reckon.crew.resumption import sweep

        try:
            report = sweep(project, dry_run=dry_run)
        except CrewError as exc:
            raise click.ClickException(str(exc)) from exc
        _emit_crew_result(report, pretty)
        return
    if dry_run:
        raise click.UsageError("--dry-run requires --ready")
    if not run_id:
        raise click.UsageError("--run is required unless --ready is set")
    if model and not backend:
        raise click.UsageError("--model requires --backend")
    if reason and not (backend or reopen):
        raise click.UsageError("--reason requires --backend or --reopen")
    if write_paths and not reopen:
        raise click.UsageError("--write-path requires --reopen")
    if over_fence and not time_budget:
        raise click.UsageError("--over-fence requires --time-budget")
    if time_budget and (ready or dry_run):
        raise click.UsageError("--time-budget applies to one resume, not a sweep")
    if time_budget and print_only:
        # The new allowance is recorded on the run, and a preview writes
        # nothing, so a preview would show a fence the launch would not use.
        raise click.UsageError(
            "--time-budget is recorded on the run; it cannot be previewed with "
            "--print-only"
        )
    if reopen and (backend or print_only):
        raise click.UsageError("--reopen cannot combine with --backend or --print-only")
    if reopen and advice:
        # The reopen starts nothing, so there is no turn for advice to enter.
        # Accepting it would look like it had been delivered.
        raise click.UsageError(
            "--advice starts a resume; --reopen prepares a halted or completed run. "
            "Reopen first, then resume with the advice in a separate call"
        )
    if not advice and not reopen:
        if backend:
            advice = "continue"
        else:
            raise click.UsageError("--advice is required for a single-run resume")
    crew_module, flight_module = _crew_modules()
    from reckon.crew import runs as runs_module
    from reckon.crew.dispatch import LanePaused
    from reckon.crew.dispatch_launch import TmpHeadroomError

    try:
        record = crew_module.read_pointer(run_id)
        if reopen:
            from reckon.crew.resumption import reopen_run

            # Reopening prepares the stopped delivery and any scope grant;
            # the caller's next resume supplies the instructions to execute.
            _emit_crew_result(
                reopen_run(run_id, list(write_paths), reason=reason), pretty
            )
            return
        project = str(record.get("project") or "")
        config = (
            _resolved_flight(
                flight_module,
                project,
                record.get("repo"),
                runs_module.recorded_dispatch_overrides(record),
            )
            if project
            else None
        )
        if time_budget:
            _refuse_a_budget_above_the_resume_fence(
                time_budget, over_fence=over_fence, config=config
            )
            _record_resumed_time_budget(
                run_id, time_budget=time_budget, over_fence=over_fence
            )
            # The resumed attempt composes its fence from the budget stored on
            # the run, so the pointer is re-read here: the record held above
            # predates the new allowance and would launch the old clock.
            record = crew_module.read_pointer(run_id)
        if backend:
            from reckon import ledger
            from reckon.crew.dispatch import change_lane

            destination = backend
            if model:
                entry = (config or {}).get("backends", {}).get(backend, {})
                lane = str(entry.get("lane") or backend)
                try:
                    destination, lane_name, model_key = ledger.backend_serving_model(
                        config or {}, lane=lane, model=model
                    )
                except ValueError as exc:
                    raise click.ClickException(str(exc)) from exc
                if lane_name and model_key:
                    config = flight_module.select_lane_model(
                        config, destination, lane_name, model_key
                    )

            moved = change_lane(
                run_id,
                destination,
                reason or "backend move requested",
                config=config or {},
                advice=advice,
                estimated_hours=estimated_hours,
                launch=not print_only,
            )
            _emit_crew_result(moved, pretty)
            return
        if print_only:
            plan = crew_module.resume_plan(run_id, advice, config=config)
            _emit_crew_result({"run_id": run_id, **plan.as_dict()}, pretty)
            return
        # One launch path serves this door and the sweep's, so the done-status
        # reset, the in-flight marker and the attempt record are not
        # re-composed here where CLI copy could drift from the launcher that
        # writes the attempt. The spawn is the package attribute this door has
        # always launched through, handed in so an override installed on it
        # still reaches the launch.
        from reckon.crew.resumption import _resume

        result = _resume(
            run_id,
            record,
            config=config,
            advice=advice,
            launcher=crew_module._spawn,
            coordinator=True,
        )
    except LanePaused as exc:
        _emit(
            {
                "ok": False,
                "error": "lane-paused",
                "detail": _lane_paused_detail(exc.gate),
                "reason": exc.gate.get("reason"),
                "lane_gate": exc.gate,
            },
            pretty,
        )
        raise click.exceptions.Exit(75) from exc
    except crew_module.BudgetHold as exc:
        _emit(
            {
                "ok": False,
                "error": "budget-hold",
                "detail": str(exc),
                "hold": exc.verdict,
            },
            pretty,
        )
        raise click.exceptions.Exit(3) from exc
    except TmpHeadroomError as exc:
        # A resume writes to the node-local scratch a dispatch does, so it meets
        # the same floor and answers on the same JSON channel, naming the free
        # bytes, the floor and the reclaimable bytes by owner.
        _emit({"ok": False, "run_id": run_id, **exc.as_refusal()}, pretty)
        raise click.exceptions.Exit(75) from exc
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    plan = result["plan"]
    payload = {"run_id": run_id, **plan.as_dict()}
    payload.update(
        {
            "pid": result["pid"],
            "log_path": result["log_path"],
            "resumed_turn": result["turn"],
            "advice": advice,
            # The resumed worker's rows reach a pane only while its session's
            # host holds a follower, and a resume sends no dispatch request, so
            # the answer to the re-arm says whether that pane is following.
            "follower_rearmed": bool(result.get("follower_rearmed")),
            "follower_note": str(result.get("follower_note") or ""),
        }
    )
    _emit_crew_result(payload, pretty)


crew_redispatch = tombstone_command("redispatch")


_CODEX_CONFIG_FLAGS = ("-c", "--config")


def _run_recorded_argv(record: Mapping[str, Any]) -> Any:
    """The launch argv the run directory records for the attempt running now.

    A launch writes its argv to the run directory, not to the live pointer: the
    pointer is rewritten on every state change and carries no argv field at all,
    so a read from there answers ``None`` for every real run. The record a run's
    own directory holds for the attempt running now answers: the canonical
    ``worker.json``, keyed by the attempt number it names, is that attempt, and
    the ``attempt-<n>-worker.json`` receipts beside it describe attempts since
    retired. A resume retires the canonical record into a receipt before its
    replacement writes a new one, so the pointer's attempt number names the
    record even when only the receipt is on disk yet. A run directory holding no
    readable record answers ``None``: nothing is known about the launch, which
    the caller reports as an unreachable run rather than as a reachable one.
    """
    from reckon.crew.resumption import (
        WORKER_RECORD_NAME,
        _attempt_worker_records,
        _read_record,
    )
    from reckon.crew.runs import run_dir

    attempts = _attempt_worker_records(record)
    # A record naming no attempt belongs to the run's first attempt, which is how
    # every other reader of those records takes one.
    number = record.get("attempt")
    if not isinstance(number, int):
        number = 1
    payload = attempts.get(number)
    if payload is None and attempts:
        payload = attempts[max(attempts)]
    if payload is None:
        # The canonical record names no attempt number, so the mapping above
        # cannot key it; it is still the record of the attempt running now.
        payload = _read_record(
            run_dir(str(record.get("run_id") or "")) / WORKER_RECORD_NAME
        )
    return None if payload is None else payload.get("argv")


def _codex_config_overrides(argv: Any) -> list[str]:
    """The ``-c`` values carried by a recorded launch argv, in order."""
    words = [str(word) for word in (argv or ())]
    return [
        words[index + 1]
        for index, word in enumerate(words[:-1])
        if word in _CODEX_CONFIG_FLAGS
    ]


def _codex_inbox_override_gap(argv: Any) -> str | None:
    """Name the inbox override a recorded codex argv lacks, or None if it has both.

    A codex run receives the inbox hook as ``-c hooks.PostToolUse=...`` and the
    trust record for exactly that hook as ``-c hooks.state={...trusted_hash...}``,
    both composed onto its launch argv. Delivery needs both, and the argv the
    run directory recorded is the only evidence of what a live run was launched
    with: a run launched before the overrides existed carries neither, whatever
    the flight layer composes for a run dispatched today.
    """
    from reckon.hooks.install import WORKER_INBOX_SCRIPT_NAME

    overrides = _codex_config_overrides(argv)
    # The override names an interpreter and a script path from the checkout that
    # composed it, so an equality test against this checkout's own composition
    # would refuse every run launched from anywhere else. The script is the part
    # that reads the inbox, and its name is checkout-independent.
    has_hook = any(
        override.lstrip().startswith("hooks.PostToolUse")
        and WORKER_INBOX_SCRIPT_NAME in override
        for override in overrides
    )
    has_trust = any(
        override.lstrip().startswith("hooks.state") and "trusted_hash" in override
        for override in overrides
    )
    if has_hook and has_trust:
        return None
    if has_hook:
        return "no trust override"
    if has_trust:
        return "no inbox hook override"
    return "neither the inbox hook override nor its trust override"


def _inbox_settings_file(dialect_name: str) -> str | None:
    """The settings file a dialect's harness reads, or None when it reads none.

    Read from the dialect table rather than listed here, because the launch
    composes the inbox route from the same field: a wrapper that speaks another
    harness's interface inherits it, so a check that enumerated names itself
    would refuse a run whose launch did seed a hook the harness reads.
    """
    from reckon._backends import _DIALECTS

    dialect = _DIALECTS.get(dialect_name)
    return getattr(dialect, "settings_file", None)


@crew.command(name="tell")
@click.option(
    "--run",
    "run_id",
    required=True,
    help="Live run that receives the message.",
)
@click.argument("message")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_tell(run_id, message, project, pretty):
    """Write one message into a live run's inbox, delivered at its next tool call.

    The write is a queue, not a delivery: the run's inbox hook hands the message
    to the model after its next tool call and records a receipt, and only that
    receipt proves it arrived. So this reports ``queued_for_next_tool_call`` and
    never a delivery.

    A run that has ended is refused, naming the channel that reaches a stopped
    worker. A live run is refused too when nothing it was launched with would
    read the inbox, rather than reported queued: a message written where nothing
    reads it is exactly the false clearance this channel exists to remove.

    Reachability is decided by the route the run's harness interface reads, and
    each route's test is the artifact that route leaves behind. A harness whose
    interface reads a settings group is reached through the inbox hook in its
    own run home's settings file, and nothing re-seeds the home of a run already
    launched. A codex-dialect run is reached through the hook and trust
    overrides composed onto its launch argv, so the argv its run directory
    recorded for the attempt running now is the test: the live pointer carries
    no argv field at all, and a run launched before those overrides existed
    carries none of them whatever the flight layer composes now. A harness
    declaring neither route reads its inbox only on a later resume, so a live
    run on it is refused, naming the inbox that nothing would read.
    """
    import json as _json

    from reckon._worker_fence import harness_home
    from reckon.crew import recovery_liveness
    from reckon.crew.runs import read_pointer
    from reckon.crew.worker_behaviour import (
        INBOX_ARGV_OVERRIDE,
        INBOX_RUN_HOME_HOOK,
        inbox_trigger_for,
    )
    from reckon.hooks import install, worker_inbox

    if not message.strip():
        raise click.UsageError("the message is empty; nothing would be delivered")
    _accept_a_matching_project(run_id, project)
    crew_module, _ = _crew_modules()
    try:
        record = read_pointer(run_id)
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    alive, _ = recovery_liveness.local_liveness(record)
    if alive is False:
        raise click.ClickException(
            f"run {run_id} has ended, so nothing is running to read an inbox. "
            "Continue the same session on the channel that reaches a stopped "
            "worker:\n"
            f"  reckon crew resume --run {run_id} --advice "
            f"{_json.dumps(message)}"
        )
    dialect = str(record.get("dialect") or "")
    manifest_path = str(record.get("manifest_path") or "")
    if not manifest_path:
        raise click.ClickException(
            f"run {run_id} records no manifest path, so it names no run "
            "directory to write an inbox into"
        )
    run_directory = Path(manifest_path).expanduser().parent
    inbox = run_directory / worker_inbox.INBOX_DIRNAME
    # The route is the harness interface's, read from the same statement the
    # launch seeds from, so a run whose home was seeded is never refused for
    # the name its dialect happens to carry.
    trigger = inbox_trigger_for(dialect, _inbox_settings_file(dialect))
    if trigger == INBOX_ARGV_OVERRIDE:
        gap = _codex_inbox_override_gap(_run_recorded_argv(record))
        if gap is not None:
            raise click.ClickException(
                f"run {run_id} is live but the launch argv its run directory "
                f"records carries {gap}, so nothing would read a message "
                f"written to its inbox ({inbox}). Such a run was launched "
                "before the overrides existed, and a live run's argv is never "
                "recomposed; queue the message for a run dispatched from now "
                "on, or steer this one on its next turn"
            )
    elif trigger == INBOX_RUN_HOME_HOOK:
        if record.get("fenced") is not True:
            raise click.ClickException(
                f"run {run_id} is not fenced (its record says fenced: "
                f"{record.get('fenced')!r}), so it runs from the operator's own "
                "harness home, which carries no inbox hook for this run: its "
                f"inbox ({inbox}) would be written where nothing delivers it"
            )
        home = harness_home(dialect, run_directory)
        settings_name = _inbox_settings_file(dialect) or "settings.json"
        settings = None if home is None else home / settings_name
        if settings is None or not install.settings_carry_worker_inbox(settings):
            where = "no run home" if home is None else f"the run home {home}"
            raise click.ClickException(
                f"run {run_id} is live but {where} carries no PostToolUse entry "
                f"for reckon's inbox hook ({install.WORKER_INBOX_SCRIPT_NAME}), "
                f"so nothing would read its inbox ({inbox}). Such a run was "
                "launched before the hook was seeded, and a live run's home is "
                "never re-seeded; queue the message for a run dispatched from "
                "now on, or steer this one on its next turn"
            )
    else:
        raise click.ClickException(
            f"run {run_id} is a {dialect or 'unknown'}-dialect run whose "
            "harness reads no inbox hook while it is live, so its inbox "
            f"({inbox}) would be written where nothing reads it; the message "
            "reaches such a run only on its next resume. Steer it another way, "
            "or queue the message for a run that carries a hook"
        )
    written = worker_inbox.write_message(message, run_directory)
    _emit(
        {
            "ok": True,
            "run_id": run_id,
            "status": "queued_for_next_tool_call",
            "message_file": str(written),
            "inbox": str(written.parent),
            "receipts": str(written.parent / worker_inbox.RECEIPTS_NAME),
            "delivery_proof": (
                "the run's inbox hook appends a receipt after the tool call that "
                "delivered this message; nothing else proves delivery"
            ),
        },
        pretty,
    )


@crew.command(name="stop")
@click.option("--run", "run_id", required=True, help="Run id to stop.")
@click.option("--reason", default="", help="Why the run is being stopped.")
@click.option("--session", default=None, help="Session making the removal.")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_stop(run_id, pretty, project=None, reason="", session=None):
    """Stop one running spawned worker and record its stopped state."""
    _accept_a_matching_project(run_id, project)
    crew_module, _ = _crew_modules()
    try:
        record = crew_module.terminate(run_id, reason=reason, session=session)
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(record, pretty)


@crew.command(name="discard")
@click.option("--run", "run_id", required=True, help="Run id to discard.")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_discard(run_id, pretty, project=None):
    """Remove one non-running live pointer without recording promoted evidence."""
    _accept_a_matching_project(run_id, project)
    crew_module, _ = _crew_modules()
    try:
        result = crew_module.discard(run_id)
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


@crew.group(name="queue")
def crew_queue():
    """A request's own state while it waits to launch.

    A queued or awaiting-upstream request is not yet a run: its steering text,
    its measure, its scope, its budget and its route are still the
    coordinator's, and dropping it costs a queue entry rather than a worker.
    A removal is released by its project, plan and section after the request
    itself has gone.
    """


@crew_queue.command(name="edit")
@click.option("--run", "run_id", required=True, help="Queued request to change.")
@click.option(
    "--brief",
    "brief_path",
    default="",
    help="File whose bytes replace the request's steering text.",
)
@click.option(
    "--done-when",
    default=None,
    help="Replacement measure the launched worker is held to.",
)
@click.option(
    "--write-path",
    "write_paths",
    multiple=True,
    help="Replacement exclusive write path; repeat for each.",
)
@click.option("--time-budget", default=None, help="Replacement wall-clock allowance.")
@click.option("--backend", default="", help="Lane the request launches on.")
@click.option(
    "--model",
    default="",
    help="Model key, model id or alias within the lane named beside it.",
)
@click.option(
    "--project", default=None, help="Project owning the request; cross-checks it."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_queue_edit(
    run_id,
    brief_path,
    done_when,
    write_paths,
    time_budget,
    backend,
    model,
    project,
    pretty,
):
    """Replace a waiting request's steering text, measure, scope, budget or route."""
    _accept_a_matching_project(run_id, project)
    from reckon.crew import queue_edit as queue_edit_module
    from reckon.crew.node import CrewError

    try:
        result = queue_edit_module.edit(
            run_id,
            steering_path_source=brief_path,
            done_when=done_when,
            write_paths=list(write_paths) if write_paths else None,
            time_budget=time_budget,
            backend=backend,
            model=model,
            project=project,
        )
    except (CrewError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    except click.ClickException:
        raise
    _emit_crew_result(result, pretty)


@crew_queue.command(name="reprioritise")
@click.option(
    "--run",
    "run_id",
    required=True,
    help="Queued request or delivered run to re-rank.",
)
@click.option(
    "--priority",
    type=int,
    required=True,
    help="Explicit priority override; higher sorts ahead of the roadmap key.",
)
@click.option("--reason", default="", help="Why the request or run is being re-ranked.")
@click.option(
    "--project", default=None, help="Project owning the request; cross-checks it."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_queue_reprioritise(run_id, priority, reason, project, pretty):
    """Store an explicit priority override on a waiting request or delivered run."""
    _accept_a_matching_project(run_id, project)
    from reckon.crew import queue_edit as queue_edit_module
    from reckon.crew.node import CrewError

    try:
        result = queue_edit_module.reprioritise(
            run_id, priority, reason=reason, project=project
        )
    except CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


@crew_queue.command(name="drop")
@click.option("--run", "run_id", required=True, help="Queued request to withdraw.")
@click.option("--reason", default="", help="Why the request is being withdrawn.")
@click.option("--session", default=None, help="Session making the removal.")
@click.option(
    "--project", default=None, help="Project owning the request; cross-checks it."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_queue_drop(run_id, reason, project, pretty, session=None):
    """Remove a queued or awaiting-upstream request before it launches."""
    _accept_a_matching_project(run_id, project)
    from reckon.crew import queue_edit as queue_edit_module
    from reckon.crew.node import CrewError

    try:
        result = queue_edit_module.drop(
            run_id, reason=reason, project=project, session=session
        )
    except CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


def _queue_hold_change(
    verb, run_id, plan, session, reason, project, pretty, awaiting="", decision=""
):
    from reckon.crew import queue_edit
    from reckon.crew.node import CrewError

    if run_id:
        _accept_a_matching_project(run_id, project)
    arguments = {
        "plan": plan,
        "session": session,
        "reason": reason,
        "project": project,
    }
    if verb == "hold":
        arguments.update(awaiting=awaiting, decision=decision)
    try:
        result = getattr(queue_edit, verb)(run_id, **arguments)
    except CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


@crew_queue.command(name="hold")
@click.option("--run", "run_id", default=None, help="One waiting request to hold.")
@click.option("--plan", default=None, help="Hold every waiting request of this plan.")
@click.option("--session", default=None, help="Hold this session's waiting requests.")
@click.option("--reason", default="", help="Why these requests are paused.")
@click.option(
    "--awaiting",
    default=None,
    type=click.Choice(["lead"]),
    help=(
        "What the hold waits on. Naming the lead requires --decision: the lead's "
        "answer is what releases the request, so its question has to be recorded."
    ),
)
@click.option(
    "--decision",
    "decision_id",
    default="",
    help="Recorded decision a lead hold cites, from `crew decision record`.",
)
@click.option(
    "--project", default=None, help="Project owning the request; cross-checks it."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_queue_hold(
    run_id, plan, session, reason, project, pretty, awaiting, decision_id
):
    """Pause one waiting request, a plan's requests or a session's requests."""
    _queue_hold_change(
        "hold",
        run_id,
        plan,
        session,
        reason,
        project,
        pretty,
        awaiting=awaiting or "",
        decision=decision_id,
    )


@crew_queue.command(name="release")
@click.option("--run", "run_id", default=None, help="One held request to release.")
@click.option("--plan", default=None, help="Release this plan's held requests.")
@click.option(
    "--section",
    default=None,
    help="Release this section's removal; requires --project and --plan.",
)
@click.option("--session", default=None, help="Release this session's held requests.")
@click.option("--reason", default="", help="Why these requests resume.")
@click.option(
    "--project", default=None, help="Project owning the request; cross-checks it."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_queue_release(run_id, plan, session, reason, project, pretty, section=None):
    """Restore held requests, or release one removed plan section."""
    if section is not None:
        if not project or not plan or run_id or session:
            raise click.UsageError(
                "releasing a removal requires --project, --plan and --section "
                "without --run or --session"
            )
        from reckon.crew.removals import release

        removed = release(project, plan, section, reason=reason)
        if removed is None:
            raise click.ClickException(f"no removal for {project}:{plan}#{section}")
        _emit_crew_result({"ok": True, "released_removal": removed}, pretty)
        return
    _queue_hold_change("release", run_id, plan, session, reason, project, pretty)


def crew_repair_status(run_id, status, reason, pretty):
    """Replace a manifest's status word, keeping the file as delivered."""
    crew_module, _ = _crew_modules()
    from reckon.crew import runs as runs_module

    try:
        result = runs_module.repair_manifest_status(run_id, status, reason)
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


def crew_repair_arm(run_id, arm, revision, reason, command, log_path, pretty):
    """Re-point a suite arm at a revision, keeping the manifest as delivered."""
    crew_module, _ = _crew_modules()
    from reckon.crew import runs as runs_module

    try:
        result = runs_module.repair_manifest_arm(
            run_id,
            arm,
            revision=revision,
            reason=reason,
            command=command,
            log_path=log_path,
        )
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(result, pretty)


def _ledger_module():
    """Import the ledger helpers on demand."""
    from reckon import ledger as ledger_module

    return ledger_module


def _gate_session() -> str:
    """The calling coordinator's own session, or "" outside a harness.

    The gate row reaches the pane registered under this name, which is the
    session the calling harness reports rather than any name this command is
    handed, so a coordinator that runs a gate sees it without passing an option.
    """
    from reckon.crew.dispatch_accounting import _coordinator_runtime

    return str(_coordinator_runtime()[1] or "")


def _gate_opened(
    project: str,
    *,
    verb: str,
    checkout: str | Path,
    command: str,
    run_id: str = "",
) -> dict[str, Any] | None:
    """Write the start record a gate run draws its first pane row from.

    An unwritable record never costs the gate its run: the verb's work is the
    record it makes on the run, so a failure here is reported on stderr and the
    gate proceeds without a pane row rather than not at all.
    """
    from reckon.crew import gate_watch

    try:
        return gate_watch.start(
            project,
            verb=verb,
            checkout=checkout,
            command=command,
            session=_gate_session(),
            run_id=run_id,
            pid=os.getpid(),
        )
    except Exception as exc:  # noqa: BLE001 - a record is not the gate's work
        click.echo(f"gate-record-start-failure: {project}: {exc}", err=True)
        return None


def _gate_closed(record: Mapping[str, Any] | None, *, exit_status: int | None) -> None:
    """Complete the record a gate run opened, with the status it ended at."""
    if not record:
        return
    from reckon.crew import gate_watch

    try:
        gate_watch.end(str(record.get("id") or ""), exit_status=exit_status)
    except Exception as exc:  # noqa: BLE001 - a record is not the gate's work
        click.echo(f"gate-record-end-failure: {exc}", err=True)


def _declared_command(declaration: Any) -> str:
    """A suite declaration's command as one line.

    A declaration is normally an object carrying the command as a sequence of
    words; a caller that hands over a mapping instead is read the same way, so
    the gate's own row is never the reason a suite refuses to start.
    """
    words = (
        declaration.get("command")
        if isinstance(declaration, Mapping)
        else getattr(declaration, "command", None)
    )
    if isinstance(words, str):
        return words
    return " ".join(str(word) for word in words or ())


def _gate_exit_status(result: Mapping[str, Any] | None) -> int | None:
    """The status the gate's own command ended at, or None when it carries none.

    ``verify-gate`` reports it inside the re-run's report; ``suite run`` carries
    it on the suite row itself. A row records the status the way its job
    printed it, so a value that opens with an integer reads as that integer and
    keeps the provenance after it as a note; a row that records no integer
    reads as no status, so it does not read as a zero.
    """
    if not isinstance(result, Mapping):
        return None
    report = result.get("report")
    value = report.get("exit_status") if isinstance(report, Mapping) else None
    if value is None:
        value = result.get("exit_status")
    return gate_exit_status_integer(value)


def _refuse_a_flag_as_a_reason(
    ctx: click.Context, param: click.Parameter, value: str
) -> str:
    """Refuse a reason-taking flag whose value is the next flag.

    A flag that takes a free-text reason is written ``--no-commit --gate
    passed`` the moment an operator omits the reason, and the parser then hands
    the next flag over as the reason: the promotion proceeds with ``--gate``
    recorded as the justification for a commitless landing, and the gate it
    meant to state is never read. The value is refused rather than parsed
    around, because a reason is prose and prose never opens with two dashes —
    so a value that does is the missing reason, whatever the operator typed it
    for. Refused in the option's own callback, which runs before the parser
    reaches whatever the swallowed flag was followed by, so the operator reads
    the omission rather than a complaint about the trailing word.
    """
    del ctx
    text = str(value or "").strip()
    if text.startswith("--"):
        raise click.BadParameter(
            f"{param.opts[0]} requires a reason, but it was given {text!r} — the "
            f"reason is missing, and {text} was read as its value. Repeat the "
            f"call with {param.opts[0]} '<why>' before {text}"
        )
    return value


def _complete_many(run_ids, parameters):
    """Apply the same confirmation to each run and retain every full outcome."""
    import json

    from reckon.crew import runs
    from reckon.crew.promotion_requests import COMMAND_REPLY

    run_ids = tuple(dict.fromkeys(run_ids))
    if len(run_ids) > 1 and any(
        parameters.get(name)
        for name in (
            "commits",
            "candidate",
            "gate_command",
            "gate_log_path",
            "gate_log_digest",
            "accepted_paths",
        )
    ):
        raise click.UsageError(
            "per-run commits, candidates, gate evidence and accepted paths require "
            "one --run; omit them to use each run's recorded evidence"
        )
    for run_id in run_ids:
        _accept_a_matching_project(run_id, parameters.get("project"))
    reports = []
    for run_id in run_ids:
        captured = []
        token = _COMPLETION_REPLIES.set(captured)
        service_token = (
            COMMAND_REPLY.set(captured) if COMMAND_REPLY.get() is not None else None
        )
        code = 0
        try:
            crew_complete.callback(run_id=run_id, **parameters)
        except click.ClickException as exc:
            code = exc.exit_code
            captured.append({"ok": False, "detail": exc.format_message()})
        except click.exceptions.Exit as exc:
            code = exc.exit_code
        finally:
            if service_token is not None:
                COMMAND_REPLY.reset(service_token)
            _COMPLETION_REPLIES.reset(token)
        result = captured[-1] if captured else {"ok": False, "detail": "no receipt"}
        result = {**result, "run_id": run_id, "ok": not code and result.get("ok", True)}
        if parameters.get("dry_run"):
            reports.append(result)
            continue
        directory = runs.reports_dir()
        if run_id not in {"", ".", ".."} and Path(run_id).name == run_id:
            existing = runs.run_dir(run_id)
            if existing.is_dir():
                directory = existing
        # A refusal must not create a run directory: its existence is evidence
        # the recovery reader uses to distinguish a missing run from a delivery.
        path = directory / f"completion-{time.time_ns()}.json"
        runs._write_json(path, result)
        report = {
            key: result[key]
            for key in (
                "ok",
                "run_id",
                "phase",
                "driven",
                "pointer_removed",
                "ledger_path",
                "merged",
                "worktree_released",
                "review_filed",
                "refused",
            )
            if key in result
        }
        report["record_path"] = str(path)
        # A batch reply carries one row per run and keeps each row short; a
        # single run's reply is one document, and its refusal is carried whole
        # because a refusal cut at a fixed width loses the remedy it names —
        # the flag a caller reads to answer it.
        excerpt = 240 if len(run_ids) > 1 else None
        for key in ("error", "detail", "reason"):
            if result.get(key):
                text = str(result[key])
                report[key] = text if excerpt is None else text[:excerpt]
                break
        else:
            steps = result.get("steps")
            if isinstance(steps, Mapping):
                for stage, entry in steps.items():
                    if isinstance(entry, Mapping) and entry.get("ok") is False:
                        text = f"{stage}: {entry.get('error') or 'refused'}"
                        report["error"] = text if excerpt is None else text[:excerpt]
                        break
        reports.append(report)
    reply = (
        reports[0]
        if len(reports) == 1
        else {
            "ok": all(row["ok"] for row in reports),
            "runs": reports,
        }
    )
    if (
        not parameters.get("dry_run")
        and len(
            json.dumps(
                reply,
                indent=2 if parameters.get("pretty") else None,
            ).encode()
        )
        >= 1900
    ):
        path = (
            Path(reports[0]["record_path"]).parent
            / f"completion-batch-{time.time_ns()}.json"
        )
        runs._write_json(path, reply)
        reply = {
            "ok": all(row["ok"] for row in reports),
            "count": len(reports),
            "failed": sum(not row["ok"] for row in reports),
            "record_path": str(path),
        }
    _emit_crew_result(reply, parameters.get("pretty", False))


def _refuse_a_presentation_that_names_nothing(run_id, gate, commits, no_commit) -> None:
    """Refuse a queued promotion presenting a commit that resolves to nothing.

    A queued promotion answers with its request receipt before any promotion
    runs, so a guard behind the request reports a presentation naming nothing
    on the drain's turn, with the request already recorded. Judging the
    presentation here, on the command that queues it, keeps the refusal on the
    caller's turn. A gate that did not pass and a run that declares no commit
    to register present nothing to resolve, and a run whose tree cannot be read
    is unmeasured rather than refused.
    """
    from reckon.crew import promotion_evidence
    from reckon.crew import runs as runs_module
    from reckon.crew.node import CrewError

    if str(gate).strip().lower() != "passed" or str(no_commit).strip():
        return
    if not [str(sha).strip() for sha in commits if str(sha).strip()]:
        return
    try:
        record = runs_module.read_pointer(run_id)
    except CrewError:
        # A pointer that is gone names no tree to ask. The promotion that
        # reports the vanished run is the caller's next step, not this one.
        return
    promotion_evidence.require_resolvable_presentation(run_id, record, commits)


def _refuse_an_unfileable_review_record(
    run_id: str, *, accepted: "Iterable[str]" = (), pretty: bool = False
) -> None:
    """Refuse a review run whose every delivered record the store would reject.

    A review writes its record into its own run directory rather than into the
    store, so the file a promotion files is the one on a path the run declared.
    Reading it before the promotion is requested is what keeps the refusal on
    the command that would have queued the work: the queued path answers with
    its request receipt immediately, so a guard placed behind it reports a
    review claims files that the reviewer is never told about until a drain
    refuses them. A path this call accepts is read beside the declaration
    because a widen lands it on the pointer only after this point.
    """
    import json

    from reckon.crew import review as review_module
    from reckon.crew import runs as runs_module
    from reckon.crew.node import CrewError

    try:
        pointer = runs_module.read_pointer(run_id)
    except CrewError:
        return
    node = pointer.get("node") or {}
    if str(pointer.get("role") or node.get("role") or "") != "review":
        return
    declared = [*(node.get("write_paths") or ()), *accepted]
    delivered = []
    for name in dict.fromkeys(str(path) for path in declared):
        source = Path(name)
        if (
            source.parent.name != review_module.RUN_REVIEW_RECORD_DIRNAME
            or not source.is_file()
        ):
            continue
        try:
            body = json.loads(source.read_text(encoding="utf-8"))
            reasons = (
                review_module.store_review_refusals(body)
                if isinstance(body, dict)
                else ["record is not an object"]
            )
        except (OSError, ValueError) as exc:
            reasons = [f"unreadable JSON: {exc}"]
        delivered.append({"record": str(source), "reasons": reasons})
    if delivered and all(entry["reasons"] for entry in delivered):
        _emit_completion_reply(
            {"ok": False, "review_filed": False, "refused": delivered}, pretty
        )
        raise click.exceptions.Exit(1)


def _record_suite_delta_waiver(
    run_id: str, pointer: dict[str, Any], reason: str
) -> dict[str, Any]:
    """Keep a stated suite-delta waiver on the run it was given for.

    A review may file a waived failure count only against a run that carries
    this waiver, and the review is judged before the landing that evaluates the
    suite delta. So the waiver is recorded on the run when the promotion is
    asked for, including a request the promotion then refuses: the review of a
    run whose arms cannot be compared is what the landing waits on, and the
    reviewer needs the waiver in hand before the landing that would record it
    can succeed.

    It records the reason and nothing else. The delta itself is still judged at
    the landing by its own owner, so this record opens no path through the
    suite guard: it only lets a review state that there was no pair to count.
    """
    from reckon.crew import runs as runs_module

    recorded = {"reason": str(reason).strip(), "recorded_at": time.time()}
    previous = pointer.get("suite_delta_waiver")
    if isinstance(previous, Mapping) and previous.get("reason") == recorded["reason"]:
        return pointer
    return runs_module._mutate_pointer(
        run_id, lambda record: {**record, "suite_delta_waiver": recorded}
    )


@crew.command(name="complete")
@click.option(
    "--run",
    "run_id",
    required=True,
    multiple=True,
    help="Run id to promote; repeat to confirm several runs with their recorded evidence.",
)
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option(
    "--gate",
    required=True,
    help="Gate verdict: passed, failed or not-run.",
)
@click.option(
    "--failure-classification",
    type=click.Choice(
        [
            "work-rejected",
            "correct-refusal",
            "malformed-node",
            "infrastructure-failure",
            "pre-existing-failure",
            "negative-result",
        ]
    ),
    default=None,
    help="Required for a failing gate; names what the failure measures.",
)
@click.option(
    "--commit",
    "commits",
    multiple=True,
    help="Commit the run landed; repeat for each.",
)
@click.option(
    "--outcome",
    default="",
    help=(
        "One line on what the run produced. Required for a non-passing gate "
        "except on a review run, whose stored review's total score and finding "
        "count supply the summary when this is omitted."
    ),
)
@click.option(
    "--no-commit",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    help="Declare deliberately that a passing node produced no commit, and why. "
    "Recorded on the ledger row, so a commitless promotion is distinguishable "
    "from one that recorded nothing by accident.",
)
@click.option(
    "--tests-added",
    type=int,
    default=None,
    help="Tests this run added, for later calibration.",
)
@click.option(
    "--scope-changed",
    is_flag=True,
    help="The node's scope was widened mid-flight, so it measures neither the "
    "estimate nor the worker and is excluded from calibration.",
)
@click.option(
    "--completed-at",
    default="",
    help="Observed completion stamp, when promotion happens later.",
)
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root whose ledger receives the record (default: the run's own).",
)
@click.option(
    "--gate-command",
    default="",
    help=(
        "The check a passing gate ran, e.g. the test command. The integration "
        "re-run executes it verbatim at the merged head, so it has to be the "
        "command rather than a description of it: angle-bracket placeholders, "
        "an ellipsis standing for a file list, and parenthetical prose "
        "selections are refused at promotion."
    ),
)
@click.option(
    "--gate-exit-status",
    type=GateExitStatusType(),
    default=None,
    help=(
        "The check command's exit status. A leading integer is read and the "
        "prose after it is kept as a note, so a status recorded as "
        "'0 (job 1335599, all_debug)' reads as 0; a value that does not open "
        "with an integer is refused by name."
    ),
)
@click.option(
    "--gate-log-path",
    default="",
    help="Path to the check's captured output.",
)
@click.option(
    "--gate-log-digest",
    default="",
    help="Digest of the check's captured output, when the log itself is not kept.",
)
@click.option(
    "--waive-suite-delta",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help=(
        "Promote despite added suite failures and record the reason and the "
        "delta. The rule: " + SUITE_DELTA_WAIVER_RULE + "."
    ),
)
@click.option(
    "--waive-boundary-refusal",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help=(
        "Promote despite a stray uncommitted edit in another dispatch-visible "
        "tree at a declared path, and record the reason and the waived paths. "
        "Refused if the run has no boundary violation to waive."
    ),
)
@click.option(
    "--waive-resume-path",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help=(
        "Resolve a promotion refused because the run's session is still "
        "recoverable. State why its resume path may be discarded; the reason "
        "is recorded on the promoted ledger row."
    ),
)
@click.option(
    "--waive-unreviewed-promotion",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help=(
        "Promote a passing implement run without its independent review and "
        "record why the review requirement is being waived. Refused when the "
        "run is not awaiting review."
    ),
)
@click.option(
    "--waive-negative-control",
    callback=_refuse_a_flag_as_a_reason,
    default=None,
    metavar="REASON",
    help=(
        "Promote despite a negative-control log not naming its declared mutation "
        "and record the reason, declaration and log path. Refused when the run "
        "has no control-match refusal to waive."
    ),
)
@click.option(
    "--accept-path",
    "accepted_paths",
    type=(str, str),
    multiple=True,
    metavar="PATH REASON",
    help=(
        "Resolve a promotion refused because the run changed an undeclared "
        "companion path. Name its repository path and the reason it belongs "
        "to this run; repeat for each path."
    ),
)
@click.option(
    "--regenerate-path",
    "regenerate_paths",
    multiple=True,
    metavar="PATH",
    help=(
        "Name a changed path the delivery regenerates rather than edits. With "
        "--land, a run whose head the primary branch already carries is settled "
        "as carried even where a merge rewrote that path; repeat for each path. "
        "A path the node declared as regenerated needs no flag here."
    ),
)
@click.option(
    "--no-impl-change",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help=(
        "Promote a passing implement or test run whose plan impl did not move "
        "since dispatch, and record why it did not. Worded as a reason you give, "
        "not a rebuke: some landings legitimately do not move the plan. A "
        "corrective run — one dispatched as a resume or redispatch — is exempt "
        "and needs no flag."
    ),
)
@click.option(
    "--waive-live-run",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help=(
        "Promote a run whose recorded worker process is still alive and whose "
        "manifest status is not terminal, and record why it may land anyway. "
        "Refused when the run has no live, in-progress worker to waive."
    ),
)
@click.option(
    "--waive-domain-check",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help=(
        "Promote despite a declared domain invariant whose check command does "
        "not pass over the paths this run writes, and record which invariants "
        "were waived and why. Refused when no check is failing."
    ),
)
@click.option(
    "--waive-unmerged-promotion",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help=(
        "Promote a delivered run whose cited commits the primary branch does "
        "not carry, and record why the work is being recorded unmerged. "
        "Without it such a completion is refused and names --land, which "
        "merges the reviewed head before it is recorded as landed."
    ),
)
@click.option(
    "--plan-link",
    default="",
    metavar="SLUG",
    help=(
        "Name the plan whose product an unplanned (brief) implement landing "
        "changed. Required for an implement-role brief run unless "
        "--unplanned-reason is given; the value lands on the ledger row as "
        "plan_link."
    ),
)
@click.option(
    "--unplanned-reason",
    default="",
    metavar="TEXT",
    help=(
        "State why an unplanned (brief) implement landing changed no plan. "
        "Required for an implement-role brief run unless --plan-link is given; "
        "the value lands on the ledger row as unplanned_reason."
    ),
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    help=(
        "Evaluate every guard this promotion would apply and report all of "
        "their refusals together with the one invocation that would pass, "
        "writing nothing: no ledger row, no plan comment, no pointer change."
    ),
)
@click.option(
    "--land",
    "land",
    is_flag=True,
    help=(
        "After the promotion, merge the run's reviewed head onto the project's "
        "primary branch, refuse if the merge dropped the change, push it, and "
        "release the worktree. Refused with --dry-run, which writes nothing."
    ),
)
@click.option(
    "--candidate",
    default="",
    metavar="SHA",
    help=(
        "With --land, require this run's measured candidate before promotion, "
        "then measure the candidate including promotion's committed records "
        "before publishing it."
    ),
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
@click.option(
    "--wait",
    is_flag=True,
    default=False,
    help="Carry out promotion in this call and return its completed outcome.",
)
@_holds_stdout_for_one_document
def crew_complete(
    run_id,
    gate,
    failure_classification,
    commits,
    outcome,
    no_commit,
    tests_added,
    scope_changed,
    completed_at,
    checkout_path,
    gate_command,
    gate_exit_status,
    gate_log_path,
    gate_log_digest,
    waive_suite_delta,
    waive_boundary_refusal,
    waive_resume_path,
    waive_unreviewed_promotion,
    waive_negative_control,
    accepted_paths,
    no_impl_change,
    waive_live_run,
    waive_domain_check,
    waive_unmerged_promotion,
    plan_link,
    unplanned_reason,
    dry_run,
    land,
    pretty,
    project=None,
    candidate="",
    wait=True,
    regenerate_paths=(),
):
    """Request promotion and return the run's durable promotion-requested receipt.

    The fleet service checks the recorded gate and review, writes the ledger,
    and retains the outcome on the run. With --land it also merges, verifies,
    pushes and releases the worktree. A refusal or failure becomes an obligation
    for the run's session. Repeating a pending request creates no second job.
    --wait carries out promotion in this call and returns its outcome.
    --dry-run reports the current guards without recording a request. Internal
    callback callers retain synchronous execution unless they request otherwise.
    Repeat --run to confirm several deliveries; each retains its own gate and
    review checks. Replies link the full record and stay below 2 kB.
    """
    from reckon.crew.promotion_requests import COMMAND_REPLY

    public_reply = COMMAND_REPLY.get() is None and _COMPLETION_REPLIES.get() is None
    if land and not dry_run and (isinstance(run_id, (tuple, list)) or public_reply):
        # The guard runs over every named run before the reply path below,
        # which writes one receipt per run: a refusal must leave the crew home
        # untouched rather than file a receipt for a landing the run cannot
        # name a live pointer for. The check inside the body below still runs
        # for the queued replay, where the pointer can go between the two.
        named = run_id if isinstance(run_id, (tuple, list)) else (run_id,)
        for each in named:
            _refuse_a_landing_without_its_pointer(str(each))
    if isinstance(run_id, (tuple, list)) or public_reply:
        if not isinstance(run_id, (tuple, list)):
            run_id = (run_id,)
        if COMMAND_REPLY.get() is not None and len(run_id) == 1:
            # Stored CLI options retain Click's tuple, while the drain reads
            # the full single-run receipt rather than the compact CLI reply.
            run_id = run_id[0]
        else:
            accepted = set(inspect.signature(crew_complete.callback).parameters)
            parameters = {
                name: value
                for name, value in locals().items()
                if name in accepted and name != "run_id"
            }
            _complete_many(run_id, parameters)
            return
    from reckon.crew.promotion_requests import (
        REQUESTED,
        request_promotion,
    )

    if gate not in _ledger_module().GATE_VERDICTS:
        raise click.ClickException(
            f"unknown gate verdict {gate!r}; expected passed, failed or not-run"
        )
    if land and not dry_run:
        _refuse_a_landing_without_its_pointer(run_id)
    # The identity check runs before the request block below: that block writes
    # a promotion request, and a caller whose --project disagrees with the run
    # must be refused without a request left queued for a run it did not name.
    _accept_a_matching_project(run_id, project)
    # Judged here, ahead of the queued request, so a review learns its record
    # is unfileable from the command that would have queued the promotion.
    _refuse_an_unfileable_review_record(
        run_id, accepted=[path for path, _ in accepted_paths], pretty=pretty
    )
    driven = False
    if not wait and not dry_run and COMMAND_REPLY.get() is None:
        from reckon.crew.node import CrewError

        # Judged ahead of the queued request for the same reason the review
        # record above is: this path answers with its request receipt before
        # any promotion runs, so this guard runs on the caller's turn.
        try:
            _refuse_a_presentation_that_names_nothing(run_id, gate, commits, no_commit)
        except CrewError as exc:
            raise click.ClickException(str(exc)) from exc
        # The drain forwards every stored option as a keyword, so the snapshot
        # carries only names this command declares: a name bound here by an
        # import or a local reaches the drain as an unknown keyword and the
        # queued promotion fails to run at all.
        callback = getattr(crew_complete, "callback", crew_complete)
        accepted = set(inspect.signature(callback).parameters)
        parameters = {
            name: value for name, value in locals().items() if name in accepted
        }
        from reckon.crew.node import CrewError

        try:
            result = request_promotion(
                run_id, kind="command", options=parameters, retry=True
            )
        except CrewError as exc:
            raise click.ClickException(str(exc)) from exc
        if not (result.get("duplicate") and result.get("phase") == REQUESTED):
            _emit_crew_result(result, pretty)
            return
        # A repeat finds its own request still queued. Answering that alone
        # leaves the coordinator with a duplicate receipt and no progress, so
        # the repeated command drives the queued promotion here instead: the
        # request it found is the one this call then carries out, and the
        # promotion settles it when it finishes.
        driven = True
    if candidate and not land:
        raise click.UsageError("--candidate requires --land")
    if land and dry_run:
        raise click.ClickException(
            "--land merges and pushes, which --dry-run promises not to do; run "
            "the promotion with --dry-run first, then promote with --land"
        )
    crew_module, _ = _crew_modules()
    ledger_module = _ledger_module()
    from reckon.crew import runs as runs_module

    try:
        pointer = runs_module.read_pointer(run_id)
    except crew_module.CrewError:
        pointer = {}
    if land and not dry_run and pointer:
        # A held delivery is refused here, ahead of the pending-landing record
        # the landing branch writes: a record left behind for a run under a
        # live hold is work a later landing pass would finish, which is exactly
        # the promotion the hold defers.
        from reckon.crew import promotion as promotion_module

        held_reason = promotion_module._held_delivery_refusal(
            pointer, tuple(commits or ())
        )
        if held_reason:
            _emit_crew_result(
                promotion_module._held_delivery_result(
                    run_id,
                    str(pointer.get("project") or project or ""),
                    held_reason,
                ),
                pretty,
            )
            return
    if waive_suite_delta and not dry_run and pointer:
        pointer = _record_suite_delta_waiver(run_id, pointer, waive_suite_delta)
    if accepted_paths and not dry_run:
        from reckon.crew.claims import widen_claim

        if any(not str(reason).strip() for _, reason in accepted_paths):
            raise click.ClickException("--accept-path requires a stated reason")
        original = pointer.get("accepted_scope_before_widening")
        declared = set(
            original
            if original is not None
            else (pointer.get("node") or {}).get("write_paths") or ()
        )
        named = [path for path, _ in accepted_paths]
        if len(set(named)) != len(named) or any(path in declared for path in named):
            raise click.UsageError(
                "--accept-path must name distinct paths outside the run's declared fence"
            )
        try:
            widen_claim(run_id, named, acceptance=True)
            pointer = runs_module.read_pointer(run_id)
        except crew_module.CrewError as exc:
            raise click.ClickException(str(exc)) from exc
    gate_check = {
        "command": gate_command,
        "exit_status": gate_exit_status,
        "log_path": gate_log_path,
        "log_digest": gate_log_digest,
    }
    if dry_run:
        from reckon.crew import promotion as promotion_module

        _emit_crew_result(
            promotion_module.complete_dry_run(
                run_id,
                gate=gate,
                failure_classification=failure_classification or "",
                commits=commits,
                outcome=outcome,
                no_commit=no_commit,
                tests_added=tests_added,
                scope_changed=scope_changed,
                completed_at=completed_at,
                root=checkout_path,
                gate_check=gate_check,
                require_gate_check=True,
                suite_delta_waiver=waive_suite_delta,
                boundary_waiver=waive_boundary_refusal,
                resume_waiver=waive_resume_path,
                review_waiver=waive_unreviewed_promotion,
                negative_control_waiver=waive_negative_control,
                accepted_paths=dict(accepted_paths),
                no_impl_change=no_impl_change,
                live_run_waiver=waive_live_run,
                domain_waiver=waive_domain_check,
                plan_link=plan_link,
                unplanned_reason=unplanned_reason,
            ),
            pretty,
        )
        return
    if pointer.get("pending_landing_repair"):
        if gate != "passed":
            raise click.ClickException("a merge repair requires a passing repair gate")
        if not land:
            raise click.ClickException(
                "this run is already promoted; finish its pending landing with --land"
            )
        from reckon.crew import pending_landing

        finished = pending_landing.finish_pending_landings(only_run=run_id)
        ok = any(row.get("status") == "finished" for row in finished)
        _emit_crew_result(
            {"ok": ok, "run_id": run_id, "pending_landings": finished}, pretty
        )
        if not ok:
            raise click.exceptions.Exit(1)
        return
    unmerged_waived = None
    if not land and gate in {"passed", "not-run"} and pointer:
        unmerged_waived = _refuse_a_plain_complete_off_the_branch(
            run_id,
            pointer,
            project=project,
            commits=commits,
            waiver_reason=waive_unmerged_promotion,
        )
    if candidate:
        from reckon.crew import merge as merge_module
        from reckon.crew import queue_landing

        try:
            queue_landing._verified_measurement(run_id, candidate)
        except (
            OSError,
            ValueError,
            crew_module.CrewError,
            merge_module.MergeError,
        ) as exc:
            raise click.ClickException(str(exc)) from exc
    if land:
        carried = _settle_a_carried_landing(
            run_id,
            pointer,
            commits=commits,
            regenerate_paths=regenerate_paths,
            candidate=candidate,
        )
        if carried is not None:
            _emit_crew_result(carried, pretty)
            return
        _refuse_a_landing_its_population_measure_refuses(
            run_id,
            pointer,
            gate_check=gate_check,
            candidate=candidate,
            pretty=pretty,
        )
        # Written before the promotion pushes anything, so a process killed
        # between the promotion and its merge leaves a record the landing pass
        # finds and finishes, instead of a run that reads as landed. The head
        # the landing cites is read here, from the run's own tree, because the
        # ledger row and the live pointer both move afterwards: a resume or a
        # repair round can take the run to a head no review read, and the pass
        # must finish this landing at the revision this call meant to merge.
        from reckon.crew import pending_landing, promotion_release

        pending_landing.write_pending(
            run_id,
            str(pointer.get("project") or project or ""),
            pointer=pointer,
            head=promotion_release._run_promoted_revision(pointer, list(commits or ())),
        )
    try:
        result = crew_module.complete(
            run_id,
            gate=gate,
            failure_classification=failure_classification or "",
            commits=commits,
            outcome=outcome,
            no_commit=no_commit,
            tests_added=tests_added,
            scope_changed=scope_changed,
            completed_at=completed_at,
            root=checkout_path,
            gate_check=gate_check,
            require_gate_check=True,
            suite_delta_waiver=waive_suite_delta,
            boundary_waiver=waive_boundary_refusal,
            resume_waiver=waive_resume_path,
            review_waiver=waive_unreviewed_promotion,
            negative_control_waiver=waive_negative_control,
            accepted_paths=dict(accepted_paths),
            no_impl_change=no_impl_change,
            live_run_waiver=waive_live_run,
            domain_waiver=waive_domain_check,
            unmerged_waiver=unmerged_waived,
            plan_link=plan_link,
            unplanned_reason=unplanned_reason,
        )
    except ledger_module.SuiteDeltaError as exc:
        _emit_completion_reply(
            {
                "ok": False,
                "error": "suite-delta-refused",
                "detail": str(exc),
                "missing_fields": exc.missing_fields,
                "added_failure_ids": exc.added_failure_ids,
            },
            pretty,
        )
        raise click.exceptions.Exit(1) from exc
    except crew_module.CrewError as exc:
        detail = str(exc)
        if "changed paths outside its declared write scope" in detail:
            detail += (
                ". Retry with --accept-path PATH REASON for each deliberate "
                "companion path"
            )
        raise click.ClickException(detail) from exc
    except ledger_module.LedgerError as exc:
        raise click.ClickException(str(exc)) from exc
    if isinstance(result, dict) and result.get("held"):
        # A live hold refuses the completion before any write, and there is
        # nothing to land: a merger here would carry out the promotion the hold
        # deferred. The refusal is reported as the outcome it is.
        _emit_crew_result(result, pretty)
        return
    if driven and isinstance(result, dict):
        result["driven"] = True
    if land:
        # The lander composes this command without gate flags, so the gate the
        # promotion resolved from the run's own manifest is what a merged head
        # can be measured against. It goes onto the pending record first, so a
        # pass that finishes an interrupted landing checks the same gate, and it
        # is passed to the merge, which re-runs it at the merged head before it
        # lands the reviewed head.
        from reckon.crew import pending_landing

        landing_gate = _gate_the_recorded_run_passed(result, gate, no_impl_change)
        if landing_gate is not None:
            pending_landing.carry_the_recorded_gate(run_id, landing_gate)
        report, exit_code = _land_a_promoted_run(
            result,
            run_id=run_id,
            gate=gate,
            checkout_path=checkout_path,
            pointer=pointer,
            candidate=candidate,
            gate_check=landing_gate,
        )
        _emit_crew_result(report, pretty)
        if exit_code:
            raise click.exceptions.Exit(exit_code)
        return
    _emit_crew_result(result, pretty)


@crew.command(name="declare-gate")
@click.option("--run", "run_id", required=True, help="Run whose gate is declared.")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option(
    "--command",
    default="",
    help="The suite command this run's arms ran with, when it differs from the "
    "project's armed command.",
)
@click.option(
    "--partition",
    default="",
    help="The scheduler partition this run's arms ran on, e.g. betelgeuse.",
)
@click.option(
    "--long-partition",
    default="",
    help="The partition a bound past an hour takes; defaults to the project's.",
)
@click.option(
    "--duration",
    default="",
    metavar="DURATION",
    help="How long this run's gate takes, as a number of seconds or an "
    "HH:MM:SS / 90m spelling. Every landing arm for the run is submitted with "
    "a limit no shorter than this.",
)
@click.option(
    "--reason",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help="Why this run's gate differs from the project's declaration.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_declare_gate(
    run_id: str,
    project: str | None,
    command: str,
    partition: str,
    long_partition: str,
    duration: str,
    reason: str,
    pretty: bool,
) -> None:
    """Declare the command, partition and duration a run's gate arms run with.

    A run whose arms are only comparable on a partition the project's own
    declaration does not name states them here. Promotion compares the run's
    recorded arms against this declaration and, when they cannot be used,
    measures with the declared command on the declared partition rather than
    the project's. The declaration is written on the run's live pointer, so the
    promotion and the landing that follow it read it, and it is retired with
    the run when the run lands.

    A gate that takes longer than the project's measurement floor states its own
    duration. Every landing arm for this run is then submitted with a limit no
    shorter than that figure, on a partition that admits it, while every other
    run in the project keeps the project's bound. A duration no configured
    partition admits is refused here, naming the longest limit available, rather
    than submitted as a job the scheduler would end mid-run.
    """
    from reckon.crew import landing_measure, queue_landing
    from reckon.crew.node import CrewError, parse_duration

    duration_text = str(duration).strip()
    if not str(command).strip() and not str(partition).strip() and not duration_text:
        raise click.UsageError(
            "--declare-gate requires at least one of --command, --partition and "
            "--duration"
        )
    declared_seconds: float | None = None
    if duration_text:
        try:
            declared_seconds = float(parse_duration(duration_text))
        except CrewError as exc:
            raise click.UsageError(str(exc)) from None
    _accept_a_matching_project(run_id, project)
    from reckon.crew import runs as runs_module
    from reckon.crew.promotion_records import (
        GATE_DECLARATION_KEY,
        gate_declaration,
    )
    from reckon.crew.run_paths import _utc_now

    try:
        pointer = runs_module.read_pointer(run_id)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    previous = gate_declaration(pointer)
    declaration = {
        "command": str(command).strip() or previous.get("command", ""),
        "partition": str(partition).strip() or previous.get("partition", ""),
        "long_partition": (
            str(long_partition).strip() or previous.get("long_partition", "")
        ),
        "duration": str(int(declared_seconds)) if declared_seconds else "",
        "reason": str(reason).strip(),
        "declared_at": _utc_now(),
    }
    if declared_seconds:
        config = queue_landing._measure_config(pointer)
        landing = config.get("landing") if isinstance(config, Mapping) else None
        landing = landing if isinstance(landing, Mapping) else {}
        partition_name = (
            declaration["partition"]
            or str(landing.get("measure_partition") or "")
            or "all_debug"
        )
        long_name = (
            declaration["long_partition"]
            or str(landing.get("measure_long_partition") or "")
            or "rigel"
        )
        try:
            admitted_by = landing_measure.admitting_partition(
                declared_seconds, partition_name, long_name, config
            )
            if admitted_by is None:
                candidates = list(dict.fromkeys([partition_name, long_name]))
                limits = [
                    (name, landing_measure.partition_max_seconds(name, config))
                    for name in candidates
                ]
                longest_name, longest_seconds = max(
                    (
                        (name, seconds)
                        for name, seconds in limits
                        if seconds is not None
                    ),
                    key=lambda pair: pair[1],
                )
                available = landing_measure.time_limit_text(longest_seconds)
                raise click.ClickException(
                    "a gate declared at "
                    f"{landing_measure.time_limit_text(declared_seconds)} is "
                    f"longer than any partition admits; the longest limit "
                    f"available is {available} on "
                    f"{longest_name or 'every configured partition'}"
                )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    runs_module._mutate_pointer(
        run_id, lambda record: {**record, GATE_DECLARATION_KEY: declaration}
    )
    _emit(
        {
            "ok": True,
            "run_id": run_id,
            "gate_declaration": declaration,
            "previous": previous,
        },
        pretty,
    )


@crew.command(name="record-merge")
@click.option("--run", "run_id", required=True, help="Run the merge carried.")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option(
    "--merge",
    "merge_sha",
    required=True,
    help="The commit on the primary branch that carries the run's reviewed head.",
)
@click.option(
    "--reason",
    required=True,
    callback=_refuse_a_flag_as_a_reason,
    metavar="REASON",
    help="Why the merge was merged by hand rather than by a landing.",
)
@click.option("--outcome", default="", help="One line on what the run produced.")
@click.option(
    "--no-impl-change",
    callback=_refuse_a_flag_as_a_reason,
    default="",
    metavar="REASON",
    help="State why a passing node moved no plan implementation.",
)
@click.option(
    "--accept-path",
    "accepted_paths",
    type=(str, str),
    default=(),
    multiple=True,
    metavar="PATH REASON",
    help="Ratify one deliberate companion path the run wrote.",
)
@click.option(
    "--gate-command",
    "gate_command",
    default="",
    help=(
        "A gate this recording cites: the command that actually ran and "
        "passed. Its arms are not re-read in this gate's place."
    ),
)
@click.option(
    "--gate-exit-status",
    "gate_exit_status",
    type=GateExitStatusType(),
    default=None,
    help="The cited gate's exit status; a leading integer is read, the rest is note.",
)
@click.option(
    "--gate-log-path",
    "gate_log_path",
    default="",
    help="Where the cited gate's log is kept, for a later reader.",
)
@click.option(
    "--waive-suite-delta",
    "waive_suite_delta",
    default="",
    metavar="REASON",
    help="State why no suite delta is measured for this recording.",
)
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root whose ledger receives the record.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_record_merge(
    run_id: str,
    project: str | None,
    merge_sha: str,
    reason: str,
    outcome: str,
    no_impl_change: str,
    accepted_paths,
    gate_command: str,
    gate_exit_status: int | None,
    gate_log_path: str,
    waive_suite_delta: str,
    checkout_path: Path | None,
    pretty: bool,
) -> None:
    """Record a run through a merge already on the primary branch.

    A reviewed head the lead landed by hand is on the branch before any
    promotion can merge it, and the run it belongs to is left live: its
    pointer, worktree and claims stay held, the section it delivered stays
    blocked, and a pending landing record can resurrect the pointer. This
    records the run exactly as a landing would — the ledger row, the release
    and the waiters the section releases — naming the merge that carried it.
    A gate given on the command line is cited on the row and stands in for the
    run's recorded suite arms; with no gate the arms are judged as any other
    promotion judges them.
    """
    from reckon.crew import merge as merge_module
    from reckon.crew import pending_landing
    from reckon.crew import runs as runs_module
    from reckon.crew.open_run_index import row_for_run

    recorded_project = (
        _accept_a_matching_project(run_id, project) or str(project or "").strip()
    )
    crew_module, _ = _crew_modules()
    from reckon.crew.promotion_records import _read_pointer_or_rebuild

    pointer_exists = runs_module.pointer_path(run_id).exists()

    # A run the ledger already holds has been recorded once. Where its row cites
    # a revision other than the head its merge carried, the citation is
    # corrected rather than the call refused, and the run is resolved from the
    # stored row alone: a misattributed row outlives both the live pointer and
    # the run directory it was written from.
    if recorded_project:
        recorded_row = row_for_run(recorded_project, run_id, checkout_path)
        if recorded_row is not None:
            _emit_crew_result(
                _correct_a_cited_head(
                    recorded_row,
                    project=recorded_project,
                    run_id=run_id,
                    merge_sha=str(merge_sha),
                    reason=str(reason),
                    checkout_path=checkout_path,
                ),
                pretty,
            )
            return
    # A run whose live pointer was removed before any promotion or discard still
    # keeps its run directory, and that directory is enough to record the merge:
    # it names the repository, the worktree, the plan section the prompt
    # dispatched on and the head the manifest delivered.
    try:
        pointer = _read_pointer_or_rebuild(run_id, root=checkout_path)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    repository = str(pointer.get("repo") or "").strip()
    if not repository:
        raise click.ClickException(
            f"run {run_id!r} names no repository to resolve the merge in"
        )
    repo = Path(repository).expanduser()
    landing_project = str(pointer.get("project") or project or "").strip()

    if (
        landing_project
        and row_for_run(landing_project, run_id, checkout_path) is not None
    ):
        raise click.ClickException(
            f"run {run_id!r} is already recorded in the {landing_project!r} ledger; "
            "a run the ledger holds is not recorded again — read its row instead"
        )
    # The head a review read is the promoted revision where the run recorded
    # one; a run promoted only by hand has not recorded it yet, so the tree the run
    # delivers names its own head, which is the revision the merge must carry.
    from reckon.crew.promotion_records import _run_head

    cited_head = _reviewed_head_of(pointer)
    if not cited_head:
        try:
            cited_head = _run_head(pointer)
        except Exception:  # noqa: BLE001 - an unreadable tree has no head either
            cited_head = ""
    try:
        merge_revision = merge_module._rev_parse(repo, str(merge_sha))
        head = merge_module._rev_parse(repo, cited_head)
    except merge_module.MergeError as exc:
        raise click.ClickException(str(exc)) from exc
    if not head:
        raise click.ClickException(
            f"run {run_id!r} records no reviewed head, so no merge can have carried it"
        )
    if not merge_revision:
        raise click.ClickException(f"merge {merge_sha!r} resolves to no commit")
    if not merge_module._is_ancestor(repo, head, merge_revision):
        raise click.ClickException(
            f"merge {merge_revision} does not carry the run's reviewed head "
            f"{head}; record the merge that merged that head"
        )
    if not merge_module._is_ancestor(repo, merge_revision, "HEAD"):
        raise click.ClickException(
            f"merge {merge_revision} is not on the local primary branch; push "
            "or fetch it first"
        )
    # A gate this recording cites is evidence in its own right: the row carries
    # its command, exit status and log, and the run's recorded suite arms are
    # not read in that gate's place. A declared gate carries no log or exit
    # status, so it is never read here. Partial gate evidence is refused by the
    # same precondition every promotion uses, before anything is written.
    gate_check = None
    gate_given = (
        bool(str(gate_command).strip())
        or gate_exit_status is not None
        or bool(str(gate_log_path).strip())
    )
    if gate_given:
        if gate_exit_status != 0:
            raise click.ClickException(
                "the cited gate must have exited zero; a gate that exited "
                f"{gate_exit_status!r} is not evidence a recording can cite"
            )
        gate_check = {
            "command": str(gate_command).strip(),
            "exit_status": gate_exit_status,
            "log_path": str(gate_log_path).strip(),
            "log_digest": "",
        }
    if pointer_exists:
        runs_module._mutate_pointer(
            run_id,
            lambda record: {
                **record,
                "recorded_merge": merge_revision,
                "recorded_merge_reason": str(reason).strip(),
            },
        )
    # The pending record a landing would write is retired before the promotion,
    # so a landing pass cannot resurrect a pointer this recording deletes.
    pending_landing.clear_pending(run_id)
    try:
        result = crew_module.complete(
            run_id,
            gate="passed",
            # The run's own commit is the reviewed head the merge carries. A
            # --no-ff merge commit is never the revision a review read, so
            # citing it would assert a revision no stored review covers; the
            # merge is recorded beside the head as ``recorded_merge``.
            commits=(head,),
            outcome=str(outcome).strip() or f"landed by hand in {merge_revision}",
            root=checkout_path,
            no_impl_change=no_impl_change,
            accepted_paths=dict(accepted_paths),
            recorded_merge=merge_revision,
            gate_check=gate_check,
            require_gate_check=gate_check is not None,
            suite_delta_waiver=str(waive_suite_delta).strip(),
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    pending_landing.clear_pending(run_id)
    _emit_crew_result(
        {"run_id": run_id, "recorded_merge": merge_revision, **result},
        pretty,
    )


def _correct_a_cited_head(
    row: Mapping[str, Any],
    *,
    project: str,
    run_id: str,
    merge_sha: str,
    reason: str,
    checkout_path: Path | None,
) -> dict[str, Any]:
    """Replace a stored row's wrong commit citation with the head its merge carried.

    A landing pass once recorded a delivery the primary branch already carried
    against the branch tip at the time of the pass rather than against the run's
    head, so a row can cite an unrelated promotion. That row is corrected here
    instead of rewritten away: the citation is replaced and the citation it
    superseded is kept beside it, because what a promotion believed when it
    landed is evidence of its own and a later reader has to see what was wrong.

    The head is read from the merge, which carries it as its second parent — a
    ``--no-ff`` merge's first parent is the branch tip it was merged onto. A
    commit with no second parent carries no head, so it refuses rather than
    guessing one. A row already citing that head is left unchanged and writes
    no superseded record, so running the verb twice cannot append a second
    correction.
    """
    from reckon import ledger
    from reckon.crew import merge as merge_module
    from reckon.crew.promotion_scope import _commit_landing_writes
    from reckon.crew.recovery_review_subject import _resolve_commit

    explanation = str(reason or "").strip()
    if not explanation:
        raise click.ClickException(
            "correcting a citation requires a non-empty --reason"
        )
    checkout = ledger.ledger_path(project, checkout_path).resolve().parents[2]
    try:
        merge_revision = merge_module._rev_parse(checkout, str(merge_sha))
    except merge_module.MergeError as exc:
        raise click.ClickException(str(exc)) from exc
    if not merge_module._is_ancestor(checkout, merge_revision, "HEAD"):
        raise click.ClickException(
            f"merge {merge_revision} is not on the local primary branch; push "
            "or fetch it first"
        )
    try:
        head = merge_module._rev_parse(checkout, f"{merge_revision}^2")
    except merge_module.MergeError as exc:
        raise click.ClickException(
            f"merge {merge_revision} carries no second parent, so it names no "
            "reviewed head this row's citation can be corrected to"
        ) from exc
    if not merge_module._is_ancestor(checkout, head, merge_revision):
        raise click.ClickException(
            f"merge {merge_revision} does not carry {head}; record the merge "
            "that merged that head"
        )
    cited = _reviewed_head_of(row)
    cited_commit = _resolve_commit(checkout, cited) if cited else ""
    if cited_commit and cited_commit == head:
        return {
            "ok": True,
            "run_id": run_id,
            "project": project,
            "corrected": False,
            "head": head,
            "recorded_merge": merge_revision,
            "reason": (
                f"run {run_id!r} already cites {head}, the head the merge "
                "carried, so the row is left unchanged"
            ),
        }

    superseded = {
        "time": datetime.now(UTC).isoformat(),
        "reason": explanation,
        "commits": [str(commit) for commit in (row.get("commits") or ())],
        "promoted_revision": str(row.get("promoted_revision") or ""),
        "corrected_head": head,
        "recorded_merge": merge_revision,
    }
    updated = dict(row)
    updated["commits"] = [head]
    updated["promoted_revision"] = head
    updated["recorded_merge"] = merge_revision
    updated["recorded_merge_reason"] = explanation
    updated["citation_superseded"] = superseded
    if not _write_corrected_row(project, updated, checkout_path):
        raise click.ClickException(
            f"run {run_id!r} is in the {project!r} store but neither owns a run "
            "file nor sits in the project's aggregate ledger, so its citation "
            "cannot be corrected in place"
        )
    source = ledger.run_path(project, run_id, checkout_path)
    paths = [ledger.ledger_path(project, checkout_path)]
    if source.is_file():
        paths.append(source)
    landing = _commit_landing_writes(
        run_id=run_id,
        verdict="superseded",
        checkout=checkout,
        paths=paths,
        subject=f"record-merge({run_id}): correct a row's commit citation",
        body=(
            "Replace a committed run row's commit citation with the head the "
            "merge carried, keeping the citation it superseded beside it, so "
            "readers of the run's reviewed head read the revision the review "
            "actually covered."
        ),
    )
    return {
        "ok": True,
        "run_id": run_id,
        "project": project,
        "corrected": True,
        "head": head,
        "recorded_merge": merge_revision,
        "superseded": superseded,
        "landing": landing,
    }


def _write_corrected_row(
    project: str, row: Mapping[str, Any], root: Path | None
) -> bool:
    """Persist a corrected row where it is held, file or aggregate as before.

    A row that owns a file is amended there, through the one encoder every run
    file write goes through; a row the aggregate still carries is patched in
    place and the aggregate rewritten. The two are mutually exclusive: the
    ledger refuses a row held in both places.

    Answers whether the row was written, so a run the store alone holds is
    reported rather than silently unchanged.
    """
    from reckon import ledger

    run_id = str(row.get("run_id") or "")
    source = ledger.run_path(project, run_id, root)
    if source.is_file():
        ledger.write_run_file(project, row, root, mode=None)
        return True
    aggregate, version = ledger.load_aggregate(project, root)
    rows = aggregate["runs"]
    for position, item in enumerate(rows):
        if isinstance(item, Mapping) and str(item.get("run_id") or "") == run_id:
            rows[position] = dict(row)
            ledger.write(project, aggregate, version)
            return True
    return False


def _refuse_a_landing_without_its_pointer(run_id: str) -> None:
    from reckon.crew import pending_landing, runs

    try:
        runs.read_pointer(run_id)
    except runs.CrewError as exc:
        record = pending_landing.pending_dir() / f"{run_id}.json"
        raise click.ClickException(
            f"cannot land {run_id} without a live pointer; "
            f"pending landing record: {record}. {exc}"
        ) from exc


def _refuse_a_plain_complete_off_the_branch(
    run_id: str,
    pointer: Mapping[str, Any],
    *,
    project: str | None,
    commits,
    waiver_reason: str = "",
) -> dict[str, Any] | None:
    """Refuse a plain complete whose cited head is not on the remote branch.

    A plain ``crew complete`` promotes a run as delivered, and the ledger then
    reads work the primary branch does not carry. This is the state the landing
    guard exists to prevent, and without this check a complete still promotes
    and removes the live pointer, which leaves ``crew merge --run`` unable to
    find the run it was asked to land. It applies to a passing gate and to a
    gate that did not run: both record the run's work, and neither may record
    it as delivered while it sits on no branch. A failed gate is exempt, because
    a rejected delivery is work the ledger is meant to record without it
    landing.

    The remote is read through the module that lands there, so the ancestry
    decision is the one the merge makes. A review run is exempt because its
    pointer carries the reviewed node's head by design, checked in the node's
    worktree and never on the branch. A measurement run is also exempt because
    its delivered head is never landed. A checkout that configures no remote
    has no remote branch to be off, so the question does not arise and the
    promotion proceeds.

    ``waiver_reason`` is the caller's own statement of why the work is recorded
    unmerged, and it is returned as the row's ``unmerged_waiver`` when it lets a
    head the branch does not carry through. Nothing is written here: the
    pointer and the ledger are untouched when this refuses, which is what makes
    the refusal recoverable.
    """
    from reckon.crew import merge as merge_module
    from reckon.crew import promotion_release
    from reckon.crew.recovery_classification import _is_measurement_run
    from reckon.crew.recovery_review_delivery import _is_review_run
    from reckon.crew.refusals import format_refusal

    if _is_review_run(pointer) or _is_measurement_run(pointer):
        return None
    head = promotion_release._run_promoted_revision(pointer, list(commits or ()))
    if not head:
        return None
    project_name = str(pointer.get("project") or project or "")
    repository: Path | None
    try:
        repository = merge_module.project_repository(project_name)
    except merge_module.MergeError:
        recorded = str(pointer.get("repo") or "").strip()
        repository = Path(recorded) if recorded else None
    if repository is None or not repository.is_dir():
        return None
    try:
        answer = merge_module.head_on_remote_branch(repository, head)
    except merge_module.MergeError as exc:
        raise click.ClickException(
            format_refusal(
                "D25",
                f"run {run_id}: the reviewed head {head} could not be checked "
                f"against the remote primary branch: {exc}",
            )
        ) from exc
    if answer["cause"] == merge_module.REMOTE_UNCONFIGURED:
        return None
    if answer["cause"] == merge_module.REMOTE_UNREACHABLE:
        raise click.ClickException(
            format_refusal(
                "D25",
                f"run {run_id}: {answer['remote']} could not be read, so it is "
                f"unknown whether the reviewed head {head} is on "
                f"{answer['branch']}: {answer['detail']}",
            )
        )
    if answer["cause"] == merge_module.REMOTE_BRANCH_MISSING:
        raise click.ClickException(
            format_refusal(
                "D25",
                f"run {run_id}: {answer['remote']} carries no {answer['branch']}, "
                f"so the reviewed head {head} is not on it",
            )
        )
    if answer["on_branch"]:
        return None
    reason = str(waiver_reason or "").strip()
    if reason:
        return {
            "reason": reason,
            "head": head,
            "remote": str(answer["remote"]),
            "branch": str(answer["branch"]),
        }
    raise click.ClickException(
        format_refusal(
            "D25",
            f"run {run_id}: the head {head} this completion cites is not on "
            f"{answer['remote']}/{answer['branch']}, so promoting it would "
            "record delivered work the primary branch does not carry. Land it "
            f"with 'crew complete --run {run_id} --land', which merges and "
            "pushes the reviewed head before recording it, or record it "
            "unmerged deliberately with --waive-unmerged-promotion '<why>'",
        )
    )


def _promotion_verdict_refusal(error: BaseException) -> dict[str, Any] | None:
    """The dry-run verdict a refusal carries, when the judgement made one.

    A promotion dry run reports its verdict by exiting non-zero with the
    judgement as JSON on the refusal, so a member that cannot land now is
    distinguishable from the pass's own refusal -- a live worker, a busy store,
    a missing run -- which is raised as plain text. Only the judgement is a
    verdict about the member; the rest is retried on the next pass.
    """
    try:
        detail = json.loads(str(error))
    except ValueError:
        return None
    if isinstance(detail, dict) and detail.get("would_promote") is False:
        return detail
    return None


def _complete_landing_group(request: Mapping[str, Any]) -> dict[str, Any]:
    """Complete every member, then use the ordinary publication callback once.

    The group record precedes promotion. Recovery can therefore finish missing
    promotions before publishing, even if a process ends after a ledger write
    and before the callback records that write on the group.
    """
    from reckon.crew import pending_landing, queue_landing, runs
    from reckon.crew.promotion_requests import _execute_command
    from reckon.node_exclusive_lock import LockHeld, exclusive_lock

    leader = str(request["run_id"])
    path = pending_landing.group_path(leader)
    try:
        lock = exclusive_lock(path.with_suffix(".lock"), blocking=False)
        lock.__enter__()
    except LockHeld as exc:
        raise runs.CrewError("the landing group is already being completed") from exc
    try:
        group = pending_landing._read(path)
        if group is None:
            members = request["options"]["members"]
            group = {
                "run_id": leader,
                "request": dict(request),
                "members": {
                    str(member["pointer"]["run_id"]): dict(member) for member in members
                },
            }
            pending_landing.save_group(group)
        retired = pending_landing.retire_integrated_group_members(group)
        if retired is not None:
            return retired
        pending_landing.refresh_group_repairs(group)
        # Preflight all still-unpromoted members before the first write. This
        # is the same guard as each real completion, never a group exemption.
        # A member that no longer stands at the head the group saved, or that is
        # no longer eligible, is not a reason to refuse the group on every pass:
        # the journal outlives the request that named it, so the refusal would
        # make the member unlandable alone and unregroupable forever. The group
        # is dissolved instead, before anything is promoted, and each member it
        # has not promoted is judged again on its own from its current head.
        promoted: dict[str, Any] = {}
        moved: dict[str, str] = {}
        for run_id, member in group["members"].items():
            project = str(member["pointer"]["project"])
            row = pending_landing._promoted_row(project, run_id)
            if row is not None:
                if _reviewed_head_of(row) != member.get(
                    "promoted_head", member["head"]
                ):
                    raise runs.CrewError(
                        f"group member {run_id} was promoted at a different head"
                    )
                if row.get("gate") != "passed":
                    raise runs.CrewError(
                        f"group member {run_id} has no passing promotion"
                    )
                member["promotion"] = {"project": project, "record": dict(row)}
                promoted[run_id] = member
                continue
            try:
                current, _tree = queue_landing.recovery._review_head_and_tree(
                    member["pointer"]
                )
            except (runs.CrewError, OSError, ValueError) as exc:
                moved[run_id] = f"its head could not be read: {exc}"
                continue
            if current != member["head"]:
                moved[run_id] = (
                    f"it stands at {current or 'no head'}, not the reviewed head "
                    f"the group was saved with"
                )
                continue
            # A dry run that returns a verdict is a judgement the member cannot land
            # now; any other refusal is the pass's own and propagates exactly as
            # before, so a group held by a live worker or a transient condition
            # is retried intact.
            try:
                dry = _execute_command(
                    {
                        **member["options"],
                        "dry_run": True,
                        "land": False,
                        "candidate": "",
                    }
                )
            except runs.CrewError as exc:
                verdict = _promotion_verdict_refusal(exc)
                if verdict is None:
                    raise
                moved[run_id] = "it is no longer eligible to land: " + str(
                    verdict.get("refusals") or verdict.get("error") or verdict
                )
                continue
            if "would_promote" not in dry:
                raise runs.CrewError(
                    f"group member {run_id} dry run returned no promotion verdict: "
                    f"{dry}"
                )
            if dry["would_promote"] is False:
                moved[run_id] = "it is no longer eligible to land: " + str(
                    dry.get("error") or dry.get("reason") or dry
                )
        released_members: list[str] = []
        if moved:
            dissolved, released_members = pending_landing.dissolve_landing_group(
                group, promoted=promoted, moved=moved
            )
            if dissolved is not None:
                return dissolved
        if not group["members"]:
            return {
                "ok": False,
                "dissolved": True,
                "run_id": leader,
                "members": list(released_members),
                "released": list(released_members),
                "error": "the landing group dissolved before its promotion ran",
            }
        publisher = next(iter(group["members"]))
        pending_landing.save_group(group)
        # A finished measurement is reusable only for this complete set and
        # the current product; publication records alone leave it unchanged.
        pointer = group["members"][publisher]["pointer"]
        primary = queue_landing._primary_revision(pointer)
        if not group.get(
            "head"
        ) or not queue_landing._moved_primary_keeps_the_measurement(
            pointer, str(group.get("primary") or ""), primary
        ):
            from reckon.crew import merge

            if not group.get("head") or not merge._is_ancestor(
                Path(str(pointer["repo"])), str(group["head"]), primary
            ):
                queue_landing.measure_landing_group(group)
        group.pop("publishing", None)
        token = pending_landing.LANDING_GROUP.set(group)
        try:
            for member in group["members"].values():
                if member.get("promotion"):
                    continue
                _execute_command({**member["options"], "candidate": ""})
            primary = queue_landing._primary_revision(pointer)
            if not queue_landing._moved_primary_keeps_the_measurement(
                pointer, str(group["primary"]), primary
            ):
                from reckon.crew import merge

                if not merge._is_ancestor(
                    Path(str(pointer["repo"])), str(group["head"]), primary
                ):
                    queue_landing.measure_landing_group(group)
            group["publishing"] = True
            pending_landing.save_group(group)
            first = group["members"][publisher]
            report, code = _land_a_promoted_run(
                first["promotion"],
                run_id=publisher,
                gate="passed",
                checkout_path=None,
                pointer=first["pointer"],
                candidate=str(group["head"]),
            )
            if code:
                raise runs.CrewError(str(report.get("error") or report))
        finally:
            group.pop("publishing", None)
            pending_landing.LANDING_GROUP.reset(token)
        # Every other head is now on primary. Their ordinary callback performs
        # its idempotent push/release path without another merge or gate.
        for run_id, member in group["members"].items():
            if run_id == publisher:
                continue
            # A promoted member's repaired worktree is ahead of its ledger head.
            # Release it against the combined head whose ancestry proved both.
            token = pending_landing.LANDING_GROUP.set({**group, "publishing": True})
            try:
                released, code = _land_a_promoted_run(
                    member["promotion"],
                    run_id=run_id,
                    gate="passed",
                    checkout_path=None,
                    pointer=member["pointer"],
                )
            finally:
                pending_landing.LANDING_GROUP.reset(token)
            if code:
                raise runs.CrewError(str(released.get("error") or released))
        finished = group.get("finished_members") or {}
        outcome = {
            "ok": True,
            "run_id": leader,
            "members": [*finished, *group["members"]],
            "candidate": group["head"],
            "commits": [
                member["head"]
                for member in (*finished.values(), *group["members"].values())
            ],
            "landing": report,
        }
        if released_members:
            outcome["released"] = list(released_members)
        runs._write_json(runs.run_dir(leader) / "landing-group.json", outcome)
        path.unlink()
        return outcome
    finally:
        lock.__exit__(None, None, None)


def _settle_a_carried_landing(
    run_id: str,
    pointer: Mapping[str, Any] | None,
    *,
    commits: Sequence[str] = (),
    regenerate_paths: Sequence[str] = (),
    candidate: str = "",
) -> dict[str, Any] | None:
    """Settle a ``--land`` whose delivery the primary branch already carries.

    A run merged by hand reaches ``--land`` with its head already an ancestor of
    the primary branch. Its change against that branch is then empty, so a
    merge would add nothing and a landing measure would find no test files; the
    delivery is recorded as carried instead, through the same release path an
    automatic landing uses.

    Returns None when the delivery is not proved carried, so the caller takes
    the ordinary promotion-and-merge path. A head the branch carries while an
    ordinary changed path no longer survived is refused here, naming the path,
    rather than merging a change the branch does not hold.
    """
    from reckon.crew import pending_landing, promotion_release, queue_landing
    from reckon.crew.node import CrewError

    if not pointer or candidate or pending_landing.LANDING_GROUP.get() is not None:
        return None
    cited = [str(commit) for commit in commits or () if str(commit).strip()]
    if not cited:
        stored = pointer.get("commits")
        if isinstance(stored, Sequence) and not isinstance(stored, (str, bytes)):
            cited = [str(commit) for commit in stored if str(commit).strip()]
    try:
        head = promotion_release._run_promoted_revision(pointer, cited)
    except (OSError, ValueError, CrewError) as exc:
        raise click.ClickException(str(exc)) from exc
    primary = queue_landing._primary_revision(pointer)
    carried, detail = queue_landing._primary_carries_the_delivery(
        pointer,
        head,
        primary,
        regenerate_paths=tuple(str(path) for path in regenerate_paths or ()),
    )
    if carried == "removed":
        raise click.ClickException(
            "the primary branch carries this run's head but not its change: "
            + detail
        )
    if carried != "carried":
        return None
    try:
        row = queue_landing._ledger_row(pointer, run_id)
    except CrewError:
        row = None
    status, refusal = queue_landing.settle_a_carried_delivery(pointer, row)
    if status != queue_landing.CARRIED_SETTLED:
        raise click.ClickException(
            "the primary branch already carried this run's delivery, but its "
            f"workspace could not be released: {refusal}"
        )
    return {
        "ok": True,
        "run_id": run_id,
        "project": str(pointer.get("project") or ""),
        "merged": False,
        "carried": True,
        "settled": "landed-elsewhere",
        "head": head,
        "steps": {"land": {"ok": True, "carried": True}},
    }


def _refuse_a_landing_its_population_measure_refuses(
    run_id: str,
    pointer: Mapping[str, Any] | None,
    *,
    gate_check: Mapping[str, Any],
    candidate: str = "",
    pretty: bool = False,
) -> None:
    """Refuse a coordinator's landing the importer population adds a failure to.

    A landing the pass makes by itself measures the delivered change against the
    tests that import it, base and head, before publishing anything. A
    coordinator's ``complete --land`` did not: it read the run's own gate
    evidence, which covers the node's tests and nothing that imports what the
    node changed, so a head that reddened an importer test merged with nothing
    reported. The same measurement is taken here, and a failure it adds refuses
    the landing and names the ids.

    A measurement that could not be read refuses the landing too. A run whose
    head or worktree has gone, whose base cannot be built, or whose stored
    record is unreadable has no population reading at all, and accepting it
    would report the absence of a measurement as a clean one.

    A candidate names a member the pass already measured, and a landing group
    measures its members' heads together, so both are left to those measures
    rather than measured a second time. The coordinator's gate evidence is kept
    beside the measurement in the run's own directory, so the two are readable
    together and the population measure sits beside the gate rather than
    replacing it.
    """
    if candidate or not pointer:
        return
    from reckon.crew import pending_landing, queue_landing, runs

    if pending_landing.LANDING_GROUP.get() is not None:
        return
    measured = queue_landing.measure_a_coordinator_landing(run_id, pointer)
    if measured is None:
        return
    directory = runs.run_dir(run_id) / "landing-measure"
    directory.mkdir(parents=True, exist_ok=True)
    runs._write_json(directory / "coordinator-gate.json", dict(gate_check))
    # The guard is the pass's own reading of a measurement: it refuses one that
    # cannot be read as well as one that adds a failure, so a landing whose
    # population could not be measured is never taken for a clean one. Only an
    # empty guard, which means the measurement was readable and added nothing,
    # lets the landing proceed.
    refusal = queue_landing._measure_guard(measured)
    if not refusal:
        return
    _emit_completion_reply(
        {
            "ok": False,
            "run_id": run_id,
            "error": "landing-measure-refused",
            "detail": refusal,
            "added_failure_ids": list(measured.real),
            "unreadable": measured.unreadable,
        },
        pretty,
    )
    raise click.exceptions.Exit(1)


def _LANDING_BEAT_REASON() -> str:
    """The reason string the landing beat composes its own command with."""

    from reckon.crew.queue_landing import LANDING_BEAT_REASON

    return LANDING_BEAT_REASON


def _gate_the_recorded_run_passed(
    promoted: Mapping[str, Any], gate: str, no_impl_change: str
) -> dict[str, Any] | None:
    """The passing gate a lander-composed command leaves for the merged head.

    ``crew complete --land`` accepts the run's verdict and its commits. A
    lander composes that command with no gate flags at all, so the command that
    measured the change is the one the run's own manifest records, which the
    promotion fills its evidence from. That resolved check rides the receipt, so
    a merged-head measurement has a command to run. Only a passing verdict has
    one to re-run, and a non-passing verdict, a check naming no command, or a
    check whose exit status is not zero leaves the merged head unmeasured.

    A coordinator naming the gate itself is not this case: it states what the
    merged head is to be measured with, and its own check is the one to use.
    """
    if str(no_impl_change or "") != _LANDING_BEAT_REASON():
        return None
    if str(gate or "").strip().lower() != "passed":
        return None
    record = promoted.get("record") if isinstance(promoted, Mapping) else None
    check = record.get("gate_check") if isinstance(record, Mapping) else None
    if not isinstance(check, Mapping):
        return None
    if not str(check.get("command") or "").strip():
        return None
    if check.get("exit_status") != 0:
        return None
    return dict(check)


def _land_a_promoted_run(
    promoted: Mapping[str, Any],
    *,
    run_id: str,
    gate: str,
    checkout_path: Path | None,
    pointer: Mapping[str, Any] | None = None,
    candidate: str = "",
    gate_check: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """Merge, verify and push a promoted run's head, then release its worktree.

    Each step reports under ``steps``: the promotion that already happened, the
    merge that carries the reviewed head onto the primary branch, and the
    release that follows it. A refused step stops the call — nothing is pushed
    when the merge dropped the change — and its entry names the command that
    resumes from there rather than restating what the report already shows.
    Promotion is reported first because it is the step whose guards run before
    any code reaches the branch: a run promotion refuses lands nothing. The
    merge is also refused here, before it runs, when the run's worktree still
    exists at a head this merge would leave behind — the release step reads the
    same fact afterwards, which is after the branch has moved.

    The workspace the release reads is carried over from the live pointer
    captured before the promotion deleted it: the committed ledger row states
    the run's outcome and its release, not the path of the tree the release has
    to remove.
    """
    import shlex

    from reckon.crew import merge as merge_module
    from reckon.crew import pending_landing
    from reckon.crew import promotion_release as release_module

    project = str(promoted.get("project") or "")
    record: dict[str, Any] = dict(promoted.get("record") or {})
    for key in ("worktree", "repo", "scratch", "pid", "pid_start_time"):
        if key not in record and key in (pointer or {}):
            record[key] = pointer[key]
    report: dict[str, Any] = {
        "ok": False,
        "merged": False,
        "pending_landing": str(pending_landing._record_path(run_id)),
        "run_id": run_id,
        "project": project,
        "steps": {"promote": {"ok": True}},
        "promotion": promoted,
    }
    group = pending_landing.LANDING_GROUP.get()
    head = (
        str(group["head"])
        if group and group.get("publishing")
        else _reviewed_head_of(record)
    )
    if not head:
        report["steps"]["land"] = {
            "ok": False,
            "error": (
                "the promoted run records no commit to land, so there is no "
                "reviewed head to merge"
            ),
        }
        report["worktree_released"] = bool(
            (promoted.get("release") or {}).get("worktree_released")
        )
        return report, 1
    try:
        repository = merge_module.project_repository(project)
    except merge_module.MergeError as exc:
        report["steps"]["land"] = {"ok": False, "error": str(exc)}
        return report, 1
    message = f"land({run_id}): merge the reviewed head onto the primary branch"
    body = (
        f"Run {run_id} was promoted, so its reviewed head {head} is merged "
        "onto the branch and reaches every reader rather than only the "
        "worktree the change was written in."
    )

    def _merge_command(revision: str) -> str:
        return shlex.join(
            [
                "reckon",
                "crew",
                "merge",
                "--project",
                project,
                "--head",
                revision,
                "--message",
                message,
                "--body",
                body,
            ]
        )

    resume_merge = _merge_command(head)
    # The release step reads this same reachability fact after the merge, and
    # reads it too late: a head behind the run's own work merges, pushes, and
    # only then reports that the worktree it left behind carries commits no
    # reader has. The worktree is still on disk at this point, so the fact is
    # readable before anything is merged or pushed.
    worktree_value = str(record.get("worktree") or "").strip()
    worktree = Path(worktree_value) if worktree_value else None
    worktree_head = ""
    if worktree is not None and worktree.is_dir():
        try:
            worktree_head = merge_module._rev_parse(worktree, "HEAD")
        except merge_module.MergeError:
            worktree_head = ""
    if (
        worktree_head
        and worktree_head != head
        and not merge_module._is_ancestor(repository, worktree_head, head)
    ):
        worktree_merge = _merge_command(worktree_head)
        report["steps"]["land"] = {
            "ok": False,
            "error": (
                f"the run's worktree {worktree} is at {worktree_head}, which is "
                f"neither the reviewed head {head} being merged nor an ancestor "
                f"of it; merge the worktree's head instead with `{worktree_merge}`"
            ),
            "reviewed_head": head,
            "worktree_head": worktree_head,
            "resume": worktree_merge,
        }
        report["worktree_released"] = bool(
            (promoted.get("release") or {}).get("worktree_released")
        )
        return report, 1

    if group and not group.get("publishing"):
        group["members"][run_id]["promotion"] = dict(promoted)
        pending_landing.save_group(group)
        return {"ok": True, "run_id": run_id, "group_pending": group["run_id"]}, 0

    def verify_gate(checkout, _base, _head, revision, objects=None):
        from reckon.crew.review_landing import gate_report_refusal, replay_candidate

        merge_module.import_built_merge(
            checkout, revision, objects, parents=[_base, _head]
        )
        checked = replay_candidate(
            {
                **record,
                **(pointer or {}),
                "repo": str(checkout),
                "project": project,
                "run_id": run_id,
            },
            revision,
            gate_check,
        )
        report["gate_report"] = checked
        refusal = gate_report_refusal(checked)
        if refusal:
            raise merge_module.MergeError(refusal)

    try:
        if candidate and not merge_module._is_ancestor(repository, head, "HEAD"):
            from reckon.crew import queue_landing

            # Promotion writes records onto primary. Measure the resulting
            # candidate, then pass that identity to the merge's parent guard.
            candidate = queue_landing._promoted_candidate(
                {**record, **(pointer or {})},
                run_id,
                head,
                str(worktree or repository),
            )
        elif candidate:
            candidate = ""
        landed = merge_module.land(
            repository,
            head=head,
            message=message,
            body=body,
            **({"candidate": candidate} if candidate else {}),
            **({"verify": verify_gate} if gate_check is not None else {}),
        )
    except merge_module.MergeConflictError as exc:
        from reckon.crew.recovery_repair_dispatch import dispatch_merge_repair

        repair = dispatch_merge_repair(
            {**record, **(pointer or {})},
            head=exc.head,
            primary=exc.base,
            paths=exc.paths,
            promoted=True,
        )
        report["steps"]["land"] = {
            "ok": False,
            "error": str(exc),
            "outcome": "merge-conflict",
            "paths": exc.paths,
            "main_revision": exc.base,
            "repair": repair,
        }
        report["worktree_released"] = False
        return report, 1
    except merge_module.MergePushOutstandingError as exc:
        report["merged"] = True
        report["steps"]["land"] = {
            "ok": True,
            "push_outstanding": True,
            "resume": resume_merge,
            **{key: exc.report[key] for key in ("head", "commit", "base")},
        }
        report["worktree_released"] = False
        report["error"] = str(exc)
        return report, merge_module.PUSH_OUTSTANDING_EXIT
    except Exception as exc:  # noqa: BLE001 - any failure after promotion is a refused land
        entry, code = _merge_land_refusal(exc, resume=resume_merge)
        report["steps"]["land"] = entry
        report["worktree_released"] = bool(
            (promoted.get("release") or {}).get("worktree_released")
        )
        return report, code
    report["steps"]["land"] = {"ok": True, **landed}
    report["merged"] = True
    report["pending_landing"] = ""
    pending_landing.clear_pending(run_id)
    # The section is declared done here rather than at the promotion, because
    # this is the step that puts its code on the primary branch: a promotion
    # reads a head the merge has not carried yet, and a landing whose merge
    # conflicts leaves the declaration as it was. The declaration and the
    # release of the requests waiting on it are consequences of the merge, so a
    # refusal here is reported and leaves the landed merge as it stands.
    from reckon.crew import promotion as promotion_module
    from reckon.crew.review_landing import finish_landing

    declaration_pointer = pending_landing._landing_declaration_pointer(
        {**record, **(pointer or {})}
    )
    refusal = ""
    if declaration_pointer:
        try:
            refusal = finish_landing(declaration_pointer, run_id)
        except Exception as exc:  # noqa: BLE001 - the merge has already landed
            refusal = f"the landing declaration raised: {exc}"
    report["steps"]["close"] = {"ok": not refusal, "refusal": refusal}
    if declaration_pointer and not refusal:
        try:
            report["released"] = (
                promotion_module._release_waiters_of_the_landed_section(
                    declaration_pointer
                )
            )
        except Exception as exc:  # noqa: BLE001 - the merge has already landed
            report["released"] = {"error": f"the waiter release raised: {exc}"}
    # The release judges the worker's head against the commit this landing
    # wrote, in the checkout the merge advanced: a run whose record names a
    # checkout the merge did not move would otherwise have its tree withheld
    # with its head already on the branch.
    release = release_module._release_after_promotion(
        run_id,
        record,
        None,
        gate=str(gate),
        integration_repo=repository,
        integration_commit=str(landed.get("commit") or ""),
    )
    if report.get("gate_report"):
        from reckon import ledger
        from reckon.crew import runs
        from reckon.crew.promotion_gate import _update_run_record
        from reckon.crew.promotion_scope import _commit_landing_writes

        report["gate_report"]["log_path"] = str(
            runs.resolve_run_path(report["gate_report"]["log_path"])
        )
        gate_row = ledger.run_path(project, run_id, checkout_path or repository)
        _update_run_record(
            gate_row, run_id, {"integrated_gate_check": report["gate_report"]}
        )
        _commit_landing_writes(
            run_id=run_id,
            verdict="passed",
            checkout=checkout_path or repository,
            paths=[gate_row],
            subject="test: record the merged delivery gate",
            body="Keep the gate receipt beside the delivery whose integrated revision it measured.",
        )
    # The ledger write and the branch read below belong to the checkout the
    # landing advanced, not to whatever checkout the run recorded: a run whose
    # `repo` names an observer would otherwise stage its release in a tree the
    # ledger file is not in, and read a branch the merge never moved.
    landing_checkout = checkout_path or repository
    # The release records its own outcome as a second ledger commit, so the
    # branch moves again after the push. The remote is left equal to the local
    # branch rather than behind it. A push that fails here is the same shape as
    # a landing whose push failed: the work is committed and only the push is
    # outstanding.
    release, recorded = release_module._record_release_on_ledger(
        project=project,
        root=checkout_path,
        run_id=run_id,
        release=release,
        checkout=landing_checkout,
        after_merge=True,
    )
    if recorded is not None:
        report["promotion"] = {**promoted, "record": recorded}
    report["steps"]["release"] = {
        "ok": bool(release.get("worktree_released")),
        **release,
    }
    branch = str(landed.get("branch") or "")
    remote = str(landed.get("remote") or "origin")
    if branch:
        try:
            head_now = merge_module._rev_parse(landing_checkout, branch)
            pushed_head = str(landed.get("remote_head") or "")
        except merge_module.MergeError as exc:  # pragma: no cover - reported, not fatal
            report["steps"]["release"]["push_error"] = str(exc)
            head_now = pushed_head = ""
    else:
        head_now = pushed_head = ""
    if head_now and head_now != pushed_head:
        try:
            pushed = merge_module._push_and_confirm(
                landing_checkout, remote, head_now, branch
            )
        except merge_module._PushError as exc:
            report["steps"]["release"]["push_error"] = str(exc)
        else:
            report["steps"]["land"]["remote_head"] = pushed
            report["steps"]["release"]["release_commit_pushed"] = head_now
    report["release"] = release
    if not release.get("worktree_released"):
        report["steps"]["release"]["resume"] = shlex.join(
            ["reckon", "crew", "gc", "--project", project, "--apply"]
        )
        report["error"] = (
            "the reviewed head landed and was pushed, but the worktree was "
            "withheld: " + str(release.get("worktree_withheld") or "no reason given")
        )
        return report, 1
    report["ok"] = True
    return report, 0


def _reviewed_head_of(record: Mapping[str, Any]) -> str:
    """Return the commit a promoted run's worktree was reviewed at.

    The promoted revision is the head a review read; where the row recorded no
    revision the run's own commits name it, newest last, so the change that
    reached the branch is the one the ledger already attributes to the run.
    """
    promoted_revision = str(record.get("promoted_revision") or "").strip()
    if promoted_revision:
        return promoted_revision
    commits = [str(sha).strip() for sha in (record.get("commits") or ())]
    return next((sha for sha in reversed(commits) if sha), "")


@crew.command(name="verify-gate")
@click.option("--project", required=True, help="Project owning the run ledger.")
@click.option("--run", "run_id", required=True, help="Run id whose gate is re-run.")
@click.option(
    "--worker",
    is_flag=True,
    help="Measure the live worker's scoped command without a ledger write.",
)
@click.option(
    "--partition", default=None, help="Compute partition for a live worker gate."
)
@click.option(
    "--checkout-path",
    required=True,
    type=click.Path(path_type=Path),
    help="Checked-out repository holding the merged integrated revision.",
)
@click.option(
    "--revision",
    default="HEAD",
    help="Integrated revision to re-run the gate against (default: HEAD).",
)
@click.option(
    "--timeout-seconds",
    "timeout_seconds",
    type=float,
    default=None,
    help=(
        "Bound on the gate re-run before it is reported as timed out. "
        "Omitted, the bound is derived from the duration the run's recorded "
        "gate log carries, with headroom between a 300 s floor and a 1800 s "
        "ceiling; a run whose log records no duration keeps the 300 s default."
    ),
)
@click.option(
    "--command",
    "command",
    default=None,
    help=(
        "Command to run instead of the run's stored gate command, so a "
        "coordinator can measure a wider suite at the merged head."
    ),
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_verify_gate(
    project,
    run_id,
    worker,
    partition,
    checkout_path,
    revision,
    timeout_seconds,
    command,
    pretty,
):
    """Re-run one run's gate at the integrated revision, or its live worker's scoped gate.

    Reads the run's stored gate command and base verdict from its committed
    ledger row, re-runs that command against the tree at --checkout-path — the
    head the coordinator merged — and patches the re-run report back onto the
    run's ledger row, so a gate the integrated revision no longer satisfies is
    recorded against the run rather than only printed. The report is recorded
    whether or not a finding exists.

    --command runs the given command in place of the stored one, so a
    coordinator can measure a whole-repository suite rather than only the
    node's own gate, and can do so on a run that stored no gate command. The
    recorded report names the command that actually ran and whether it came
    from the option or the stored row.

    The re-run's bound is derived from the duration the run's recorded gate
    log carries unless --timeout-seconds names one explicitly; the report
    records which bound applied and its value either way.

    With --worker, measure the live run's committed HEAD on --partition and
    return tests, test_logs and the gate observation for its manifest. The
    run's scoped suite supplies the command unless --command names one. The
    worker bound defaults to 600 seconds, and each call creates its own log
    beside the run's recorded manifest.
    """
    if worker:
        from reckon.crew import promotion_gate, standing_suite

        if revision != "HEAD":
            raise click.UsageError(
                "--worker measures the committed HEAD; omit --revision"
            )
        root = checkout_path.expanduser().resolve()
        try:
            pointer = standing_suite.worker_context(run_id, project, root)
            result = promotion_gate.run_worker_gate(
                project=project,
                run_id=run_id,
                repository=root,
                command=command,
                partition=partition
                or standing_suite.node_gate_partition(
                    (pointer.get("node") or {}).get("done_when", "")
                ),
                timeout_seconds=timeout_seconds if timeout_seconds is not None else 600,
            )
        except (standing_suite.StandingSuiteError, OSError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        _emit_crew_result(result, pretty)
        return
    if partition:
        raise click.UsageError("--partition requires --worker")
    _accept_a_matching_project(run_id, project)
    crew_module, _ = _crew_modules()
    record = _gate_opened(
        project,
        verb=VERIFY_GATE,
        checkout=checkout_path,
        command=command or "",
        run_id=run_id,
    )
    try:
        result = crew_module.record_gate_rerun_at_integrated_revision(
            project=project,
            run_id=run_id,
            repository=checkout_path,
            integrated_revision=revision,
            timeout_seconds=timeout_seconds,
            root=checkout_path,
            command=command,
        )
    except crew_module.CrewError as exc:
        _gate_closed(record, exit_status=None)
        raise click.ClickException(str(exc)) from exc
    except _ledger_module().LedgerError as exc:
        _gate_closed(record, exit_status=None)
        raise click.ClickException(
            f"{exc}; the ledger moved while the re-run was being recorded, so "
            f"run `reckon crew verify-gate --project {project} --run {run_id} "
            f"--checkout-path {checkout_path}` again"
        ) from exc
    _gate_closed(record, exit_status=_gate_exit_status(result))
    _emit_crew_result(result, pretty)


@crew.command(name="recover")
@click.option("--project", default=None, help="Limit to one project's runs.")
@click.option(
    "--dispatch-reviews",
    is_flag=True,
    help="Launch reviews for scoring runs in the named project with live coordinators.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_recover(project, dispatch_reviews, pretty):
    """Classify live pointers; launch reviews only with --dispatch-reviews and --project.

    Reports running, completed-but-unpromoted (with its manifest path) and
    abandoned runs. By default it repairs the record and launches nothing.
    An opted-in review stays awaiting-coordinator when its session is no longer
    live. No worktree is removed or run promoted on this command's initiative.
    """
    crew_module, flight_module = _crew_modules()
    config = None
    if project:
        config = _resolved_flight(flight_module, project, None, ())
    try:
        report = crew_module.recover(
            project=project, config=config, dispatch_reviews=dispatch_reviews
        )
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(report, pretty)


@crew.group(name="member")
def crew_member():
    """The project's committed team roster."""


@crew_member.command(name="add")
@click.option("--project", required=True, help="Project owning the roster.")
@click.option("--member", "member_id", required=True, help="Stable member id.")
@click.option("--harness", required=True, help="Backend this member dispatches to.")
@click.option("--role", default="implement", show_default=True, help="Routing role.")
@click.option(
    "--session",
    default="",
    help="Existing session id; omit so the first run captures one.",
)
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root whose roster is written (default: the registered checkout).",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_member_add(project, member_id, harness, role, session, checkout_path, pretty):
    """Register a missing roster member or update an existing member; launch no work."""
    ledger_module = _ledger_module()
    try:
        entry = ledger_module.register_member(
            project,
            member_id,
            harness=harness,
            role=role,
            session_id=session or None,
            root=checkout_path,
            commit=True,
        )
    except ledger_module.LedgerError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result({"project": project, "member": entry}, pretty)


@crew_member.command(name="list")
@click.option("--project", required=True, help="Project owning the roster.")
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root whose roster is read (default: the registered checkout).",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_member_list(project, checkout_path, pretty):
    """List roster members and reusable sessions, not live run pointers."""
    ledger_module = _ledger_module()
    try:
        roster = ledger_module.members(project, checkout_path)
    except ledger_module.LedgerError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result({"project": project, "members": roster}, pretty)


# Preserve the CLI re-export while the retired names resolve through the crew
# group's tombstone lookup.
crew_list = tombstone_command("list")


crew_ledger = tombstone_command("ledger")


crew_velocity = tombstone_command("velocity")


def _budget_reset_reach() -> dict[str, Any]:
    """Name the sessions a reset announcement reaches, and those it does not.

    The pane that draws a reset row is the one a live follower registration
    feeds, so the liveness verdict is ``follower_registration.list_followers``'s
    own and nothing here decides it again. For every mounted project this reads
    that project's registrations and folds them by session: a session holding
    any live registration is reached, and a session whose registrations are all
    not live is listed separately, because that is the session the announcer
    has to message by hand. A session's own identity is its registration's,
    not this process's, and the read writes nothing.
    """
    from reckon.crew import follower_registration
    from reckon.flight import mounted_project_docs

    reached: set[str] = set()
    unreached: set[str] = set()
    for project in sorted(mounted_project_docs()):
        for row in follower_registration.list_followers(project):
            name = str(row.get("session") or "")
            if not name:
                continue
            if row.get("live"):
                reached.add(name)
                unreached.discard(name)
            elif name not in reached:
                unreached.add(name)
    # A live coordinator that never armed a follower holds no registration, so
    # the fold above cannot see it: it is neither reached nor listed, and the
    # report reads as near-total reach while that session is told nothing. The
    # harness keeps one record per live session, so every live session absent
    # from the reached set is named here as unreached, by the name a peer
    # message addresses.
    names: dict[str, str] = {}
    for session_id, name in _live_harness_sessions():
        names[session_id] = name
        if session_id not in reached:
            unreached.add(session_id)
    reached_sessions = sorted(reached)
    unreached_sessions = sorted(unreached)
    total = len(reached_sessions) + len(unreached_sessions)
    if total:
        detail = (
            f"the announcement reaches {len(reached_sessions)} of {total} "
            f"registered sessions' panes; message the "
            f"{len(unreached_sessions)} listed under 'unreached' directly"
        )
    else:
        detail = (
            "no session holds a follower registration, so no pane will draw the row"
        )
    return {
        "reached": reached_sessions,
        "unreached": unreached_sessions,
        "unreached_names": {
            session: names[session]
            for session in unreached_sessions
            if session in names
        },
        "detail": detail,
    }


def _live_harness_sessions() -> list[tuple[str, str]]:
    """Every live harness session as (session id, name), from its own records."""
    return _harness_live_sessions()


def _budget_reset_payload(
    group,
    mark_available,
    mark_used,
    by,
    reason=None,
    clock=None,
    session=None,
    starts_at=None,
):
    """Set, clear or read whether a budget group's banked reset is available or used.

    A metered subscription can carry one banked reset, which grants one extra
    full window of allowance while it is available. With no action flag the
    current state is printed; ``--available`` flags one (never stacking) and
    ``--used`` records the reset, which clears the flag when the event is global.
    Budget preflight and the picker read the flag from the same durable record,
    so flagging it here changes the pace they report, and the event itself is
    what a pane announces and ``crew budget --list`` shows. ``--used`` also
    reports the announcement's reach, from every mounted project's follower
    registrations, so the recorder learns which sessions it has to tell by hand.
    """
    from reckon.crew import budget_reset as budget_reset_module

    if mark_available and mark_used:
        raise click.ClickException("--available and --used are mutually exclusive")
    if mark_available:
        result = budget_reset_module.mark_available(group, by=by)
    elif mark_used:
        if not (isinstance(reason, str) and reason.strip()):
            raise click.UsageError("--reason is required with --reset --used")
        moment = None
        if starts_at:
            moment = _lift_moment(starts_at, now=datetime.now(UTC))
            if moment is None:
                raise click.ClickException(
                    f"--from {starts_at!r} is neither an ISO-8601 time nor a duration"
                )
        result = budget_reset_module.mark_used(
            group,
            by=by,
            moment=moment,
            reason=reason,
            clock=clock,
            session=session,
        )
        # The announcement's audience is the whole point of recording it: a
        # pane fed by a live registration draws the row, and the sessions left
        # out are the ones the announcer has to reach some other way.
        result["reach"] = _budget_reset_reach()
    else:
        found = budget_reset_module.record(group)
        found = found or {}
        result = {
            "ok": True,
            "group": group,
            "available": bool(found.get("available")),
            "changed": False,
            "set_at": found.get("set_at"),
            "set_by": found.get("set_by"),
            "cleared_at": found.get("cleared_at"),
            "cleared_reason": found.get("cleared_reason"),
            "detail": (
                "a banked reset is available for this group"
                if found.get("available")
                else "no banked reset is available for this group"
            ),
        }
    return result


_LIFT_CLOCKS = ("seven_day", "five_hour")


def _lift_moment(text, *, now):
    """Resolve a lift time expression to an aware instant, or ``None``.

    An ISO-8601 stamp is read directly. Anything else is a duration -- an
    integer with an ``s``/``m``/``h`` unit, as :func:`reckon.crew.node.parse_duration`
    reads -- and is taken as an offset from ``now``, so ``--until 12h`` means
    twelve hours from the grant, and ``--drain-by 6h`` means the same. A text
    that parses as neither yields ``None`` and the caller refuses it.
    """
    from reckon.crew import budget_lift as budget_lift_module
    from reckon.crew.node import CrewError, parse_duration

    stamp = budget_lift_module._parse_stamp(text)
    if stamp is not None:
        return stamp
    try:
        seconds = parse_duration(str(text).strip())
    except CrewError:
        return None
    if seconds is None:
        return None
    return now + timedelta(seconds=int(seconds))


def _lift_ends(*, until, clock, now):
    """Build ``grant``'s ``ends`` block from ``--until``/``--clock``.

    The default ``reset`` anchors the lift to the clock's own reset, which the
    record resolves at expiry so the lift ends when the window does whatever
    that turns out to be. An explicit ISO stamp or duration pins the lift's end
    instead.
    """
    text = str(until or "").strip()
    if not text or text == "reset":
        return {"kind": "reset", "clock": clock}
    moment = _lift_moment(text, now=now)
    if moment is None:
        raise click.ClickException(
            f"--until {text!r} is neither 'reset', an ISO-8601 time nor a duration"
        )
    return {"kind": "at", "at": moment.isoformat()}


def _budget_lift_payload(
    group,
    multiple,
    drain_by,
    uncapped,
    global_scope,
    session,
    starts_at,
    until,
    clock,
    reason,
    clear_flag,
    lift_id,
    credits=None,
    for_projects=(),
):
    """Grant or clear a lift on a budget group's pace.

    A lift raises one declared group's pace ahead of its configured rate, or
    releases it from the pace hold entirely, until its end. It is a grant, not
    a spend, so a run cannot lift its own group's budget; the command is
    refused while ``RECKON_RUN_ID`` is set. The projection is printed against
    the group's own reset and the grant is admitted regardless of it. ``--clear``
    with an optional ``--session`` or ``--id`` revokes a lift in force.
    """
    from reckon.crew import budget_lift as budget_lift_module

    if sum(bool(value) for value in (global_scope, session, for_projects)) > 1:
        raise click.ClickException(
            "--global, --session and --for-project are mutually exclusive"
        )
    if any(not str(project).strip() for project in for_projects):
        raise click.ClickException("--for-project requires a nonempty project name")
    if for_projects and lift_id:
        raise click.ClickException("--for-project and --id are mutually exclusive")
    if len(for_projects) > 1:
        results = [
            _budget_lift_payload(
                group=group,
                multiple=multiple,
                drain_by=drain_by,
                uncapped=uncapped,
                global_scope=False,
                session=None,
                starts_at=starts_at,
                until=until,
                clock=clock,
                reason=reason,
                clear_flag=clear_flag,
                lift_id=None,
                credits=credits,
                for_projects=(project,),
            )
            for project in dict.fromkeys(for_projects)
        ]
        return {
            "ok": True,
            "action": "clear" if clear_flag else "grant",
            "group": group,
            "results": results,
        }
    project = for_projects[0] if for_projects else None

    form_flags = [
        multiple is not None,
        drain_by is not None,
        uncapped,
        credits is not None,
    ]
    try:
        if clear_flag:
            if any(form_flags):
                raise click.ClickException(
                    "--clear takes none of --multiple, --drain-by, --uncapped "
                    "or --credits"
                )
            cleared = budget_lift_module.clear(
                group=group,
                lift_id=lift_id,
                session=session,
                project=project,
                path=None,
            )
            if cleared is None:
                return {
                    "ok": True,
                    "action": "clear",
                    "group": group,
                    "cleared": None,
                    "lift_id": lift_id,
                    "detail": "no in-force lift matched; nothing was revoked",
                }
            return {
                "ok": True,
                "action": "clear",
                "group": group,
                "cleared": cleared,
                "lift_id": cleared.get("id"),
                "detail": f"revoked lift {cleared.get('id')} on {group}",
            }

        if sum(form_flags) != 1:
            raise click.ClickException(
                "name exactly one lift form: --multiple, --drain-by, --uncapped "
                "or --credits"
            )
        if not (isinstance(reason, str) and reason.strip()):
            raise click.ClickException("--reason is required to grant a lift")

        _, flight_module = _crew_modules()
        config = _resolved_flight(flight_module, None, None, ())

        balance_at_grant = None
        if uncapped:
            form = budget_lift_module.UNCAPPED
        elif credits is not None:
            form = budget_lift_module.CREDITS
            balance_at_grant = _group_credit_balance(config, group)
        elif drain_by is not None:
            form = budget_lift_module.DRAIN_BY
        else:
            form = budget_lift_module.MULTIPLE

        now = datetime.now(UTC)
        starts = None
        if starts_at:
            starts = _lift_moment(starts_at, now=now)
            if starts is None:
                raise click.ClickException(
                    f"--from {starts_at!r} is neither an ISO-8601 time nor a duration"
                )

        target = None
        if form == budget_lift_module.DRAIN_BY:
            target = _lift_moment(drain_by, now=now)
            if target is None:
                raise click.ClickException(
                    f"--drain-by {drain_by!r} is neither an ISO-8601 time nor a "
                    "duration"
                )

        ends = _lift_ends(until=until, clock=clock, now=now)
        readings = budget_lift_module.published_readings(config, group=group, now=now)

        lift = budget_lift_module.grant(
            config,
            group=group,
            reason=reason,
            form=form,
            multiple=multiple,
            target=target,
            clock=clock,
            ends=ends,
            scope=(
                f"{budget_lift_module.PROJECT_PREFIX}{project}"
                if project is not None
                else "session"
                if session
                else budget_lift_module.GLOBAL
            ),
            session=session,
            starts_at=starts,
            readings=readings,
            now=now,
            credits=credits,
            balance_at_grant=balance_at_grant,
        )
    except budget_lift_module.LiftRefusedError as exc:
        raise click.ClickException(str(exc)) from exc

    scope = lift.get("scope")
    return {
        "ok": True,
        "action": "grant",
        "group": group,
        "lift_id": lift.get("id"),
        "form": lift.get("form"),
        "multiple": lift.get("pace_multiple"),
        "scope": scope,
        "clock": clock,
        "ends": lift.get("ends"),
        "projected_exhaustion": lift.get("projected_exhaustion"),
        "admitted": True,
        "lift": lift,
        "detail": (
            f"granted lift {lift.get('id')} on {group}: the group's budget "
            "is admitted regardless of when the projection lands"
        ),
    }


def _group_credit_balance(config, group):
    """Read the credit balance a credit lift is measured from, or ``None``.

    The balance comes from the account surface of the group's first member that
    reads one, at the moment of the grant. A grant with no readable balance is
    refused downstream rather than measured from a guess.
    """
    from reckon import budget as budget_module
    from reckon.crew import budget_group as budget_group_module

    backends = (config or {}).get("backends") or {}
    members = budget_group_module.declared_groups(config).get(group) or ()
    for name in members:
        settings = backends.get(name)
        if not isinstance(settings, Mapping) or not settings.get("budget_check"):
            continue
        state = budget_module.state_for(name, settings)
        if state.credit_balance is not None:
            return state.credit_balance
    return None


def _budget_lifts_payload(group):
    """List active and recent budget lifts, newest first, beside the day's resets.

    Ended lifts are kept as history so a multiple can be tuned against what it
    did, so this prints every lift on record. A lift still in force carries a
    null ``cleared_at`` and an ``ends`` block not yet reached. The resets are
    the last day's events — the announced ones and the ones the window readings
    detected — so a lift can be read against the reset it answered.
    """
    from reckon.crew import budget_lift as budget_lift_module
    from reckon.crew import budget_reset as budget_reset_module

    lifts = budget_lift_module.list_lifts(group=group, path=None)
    resets = budget_reset_module.recent_resets(horizon=timedelta(hours=24))
    if group:
        resets = [row for row in resets if row.get("group") == group]
    return {
        "ok": True,
        "group": group,
        "count": len(lifts),
        "lifts": lifts,
        "reset_count": len(resets),
        "resets": resets,
    }


@crew.command(name="budget")
@click.option(
    "--lift",
    "do_lift",
    is_flag=True,
    help="Grant or clear a lift on a budget group's pace.",
)
@click.option(
    "--list",
    "do_list",
    is_flag=True,
    help=(
        "List active and recent budget lifts, newest first, beside the last "
        "day's reset events."
    ),
)
@click.option(
    "--reset",
    "do_reset",
    is_flag=True,
    help=(
        "Flag, record or read whether a group's banked reset is available or was used."
    ),
)
@click.option(
    "--check",
    "do_check",
    is_flag=True,
    help="Report whether backend budget state allows a wave to open.",
)
@click.option(
    "--group",
    default=None,
    help=(
        "Budget group the action applies to. Required with --lift and --reset, "
        "optional with --list."
    ),
)
@click.option(
    "--multiple",
    type=float,
    default=None,
    help=(
        "With --lift, grant a pace multiple above the group's configured rate. "
        "One of --multiple, --drain-by or --uncapped names the lift's form."
    ),
)
@click.option(
    "--drain-by",
    default=None,
    help=(
        "With --lift, hold the pace until the group's window is drained by this "
        "time (an ISO-8601 stamp or a duration) and then resume."
    ),
)
@click.option(
    "--uncapped",
    is_flag=True,
    help="With --lift, release the group to its whole window, no pace cap.",
)
@click.option(
    "--credits",
    type=float,
    default=None,
    help=(
        "With --lift, admit the group past a spent window on purchased credits "
        "until this many credits have been drawn since the grant."
    ),
)
@click.option(
    "--for-project",
    "for_projects",
    multiple=True,
    help="With --lift, grant or clear a project scope; repeat for several projects.",
)
@click.option(
    "--global",
    "global_scope",
    is_flag=True,
    help="With --lift, grant a workstation-wide lift (the default scope).",
)
@click.option(
    "--session",
    default=None,
    help=(
        "With --lift, scope the lift to one session id rather than the "
        "workstation. With --reset --used, scope the reset to one session, "
        "leaving the banked-reset flag alone; omit it for the account's own reset."
    ),
)
@click.option(
    "--from",
    "starts_at",
    default=None,
    help=(
        "With --lift, when the lift begins: an ISO-8601 time or a duration from "
        "now. With --reset --used, when the reset happened, in the same forms; "
        "default: now."
    ),
)
@click.option(
    "--until",
    default="reset",
    show_default=True,
    help=(
        "With --lift, 'reset' (track the clock's own reset), an ISO-8601 time, or "
        "a duration from now, at which the lift ends."
    ),
)
@click.option(
    "--clock",
    type=click.Choice(_LIFT_CLOCKS),
    default="seven_day",
    show_default=True,
    help=(
        "With --lift, which rate-limit window the lift is anchored to. With "
        "--reset --used, which window the reset belongs to."
    ),
)
@click.option(
    "--reason",
    default=None,
    help=(
        "With --lift, why the group's pace is being raised; required for a grant. "
        "With --reset --used, why the reset happened; required."
    ),
)
@click.option(
    "--clear",
    "clear_flag",
    is_flag=True,
    help="With --lift, revoke an in-force lift on the group instead of granting one.",
)
@click.option(
    "--id",
    "lift_id",
    default=None,
    help=(
        "With --lift --clear, revoke this exact lift id rather than the group's "
        "governing lift."
    ),
)
@click.option(
    "--available",
    "mark_available",
    is_flag=True,
    help=(
        "With --reset, flag one banked reset as available. Idempotent: flagging a "
        "group that already carries one changes nothing and says so."
    ),
)
@click.option(
    "--used",
    "mark_used",
    is_flag=True,
    help=(
        "With --reset, record that the reset happened, clearing a banked flag "
        "when the event is global, and report which sessions the announcement "
        "reaches. Requires --reason."
    ),
)
@click.option(
    "--by",
    default=None,
    help="With --reset, who is setting or clearing the flag (default: $USER).",
)
@click.option(
    "--project",
    default=None,
    help="With --check, the project whose run records are read.",
)
@click.option(
    "--role",
    "roles",
    multiple=True,
    help=(
        "With --check, a role taking part in the wave; its backend is checked. "
        "Repeat as needed."
    ),
)
@click.option(
    "--backend",
    "backends",
    multiple=True,
    help="With --check, a backend to check by name, instead of resolving roles.",
)
@click.option(
    "--model",
    "models",
    multiple=True,
    help=(
        "With --check, a model key, model id or alias to check, resolved through "
        "the catalogue and added to the backends checked. Repeat as needed."
    ),
)
@click.option(
    "--purpose",
    type=click.Choice(["dispatch", "resume"]),
    default="dispatch",
    show_default=True,
    help="With --check, a dispatch keeps back the resume reserve; a resume may spend it.",
)
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="With --check, the repo root whose ledger and project flight layer are read.",
)
@click.option(
    "--set",
    "overrides",
    multiple=True,
    metavar="KEY=VALUE",
    help="With --check, a flight override that always wins over config layers.",
)
@click.option(
    "--ready",
    "ready",
    multiple=True,
    metavar="NAME=GROUP:SCORE",
    help=(
        "With --check, a node a wave would open with: its name, its declared "
        "wallet and its open-endedness score. Repeat as needed."
    ),
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_budget(
    do_lift,
    do_list,
    do_reset,
    do_check,
    group,
    multiple,
    drain_by,
    uncapped,
    credits,
    global_scope,
    for_projects,
    session,
    starts_at,
    until,
    clock,
    reason,
    clear_flag,
    lift_id,
    mark_available,
    mark_used,
    by,
    project,
    roles,
    backends,
    models,
    purpose,
    checkout_path,
    overrides,
    ready,
    pretty,
):
    """Report one budget group's pace, its banked reset, its lifts or backend holds.

    Four actions share one verb, each named by its own flag and giving the
    answer the retired verb it replaced gave: ``--lift`` grants or clears a
    pace lift on a group, ``--list`` prints the lifts on record, ``--reset``
    flags, clears or reads a group's banked reset, and ``--check`` reports
    whether backend budget state allows a wave to open without spending any of
    it, exiting 3 when a backend is held. Name exactly one; a retired name
    answers with the flag to use.
    """
    chosen = [
        flag
        for flag, set_flag in (
            ("--lift", do_lift),
            ("--list", do_list),
            ("--reset", do_reset),
            ("--check", do_check),
        )
        if set_flag
    ]
    if len(chosen) != 1:
        raise click.UsageError(
            "name exactly one action: --lift, --list, --reset or --check"
        )

    if for_projects and not do_lift:
        raise click.UsageError("--for-project requires --lift")

    if do_check:
        if project is None:
            raise click.UsageError("--project is required with --check")
        report, code = _budget_check_report(
            project,
            roles,
            backends,
            models,
            purpose,
            checkout_path,
            overrides,
            ready,
        )
        _emit_crew_result(report, pretty, failure_exit=3)
        raise click.exceptions.Exit(code)

    if group is None and not do_list:
        raise click.UsageError("--group is required with --lift and --reset")

    if do_list:
        _emit_crew_result(_budget_lifts_payload(group), pretty)
        return

    if do_reset:
        result = _budget_reset_payload(
            group,
            mark_available,
            mark_used,
            by,
            reason=reason,
            clock=clock,
            session=session,
            starts_at=starts_at,
        )
    else:
        result = _budget_lift_payload(
            group=group,
            multiple=multiple,
            drain_by=drain_by,
            uncapped=uncapped,
            global_scope=global_scope,
            session=session,
            starts_at=starts_at,
            until=until,
            clock=clock,
            reason=reason,
            clear_flag=clear_flag,
            lift_id=lift_id,
            credits=credits,
            for_projects=for_projects,
        )
    _emit_crew_result(result, pretty)


@crew.command(name="split-runs")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what each project would migrate, writing and committing nothing.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_split_runs(dry_run, pretty):
    """Move each mounted project's aggregate run rows into their own files."""
    ledger_module = _ledger_module()
    try:
        report = ledger_module.split_runs(dry_run=dry_run)
    except ledger_module.LedgerError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(report, pretty)


@crew.command(name="repair-completion")
@click.option("--project", required=True, help="Project whose run ledger is checked.")
@click.option(
    "--write",
    "write_changes",
    is_flag=True,
    help="Persist re-derived completion measurements; the default only reports.",
)
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root whose ledger is checked (default: the registered checkout).",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_repair_completion(project, write_changes, checkout_path, pretty):
    """Repair historical completion measurements missing from surviving run streams."""

    ledger_module = _ledger_module()
    try:
        report = ledger_module.repair_completion(
            project,
            root=checkout_path,
            write_changes=write_changes,
        )
    except ledger_module.LedgerError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(report, pretty)


@crew.command(name="admit")
@click.option(
    "--lane",
    default="",
    help="Lane whose queued dispatches are admitted; the default admits every lane.",
)
@click.option(
    "--once",
    is_flag=True,
    help="Run a single admission pass and return instead of looping on a cadence.",
)
@click.option(
    "--run",
    "run_id",
    default="",
    help="Decide and launch only this queued request, without release or landing.",
)
@click.option(
    "--project", default=None, help="Project owning the request; cross-checks it."
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_admit(lane, once, run_id, project, pretty):
    """Launch queued dispatches while the lane grants a slot.

    One pass reads the fleet gate, then the queued run pointers, and launches
    each in fair-share order through the same dispatch path a coordinator uses.
    A held or paused gate launches nothing, and a launch the shared path
    refuses leaves the request queued with the failure recorded.

    The bare form is the loop: it repeats that pass on its cadence until it is
    stopped, printing each pass's verdicts as one JSON line, and it is what the
    fleet runs as its admit service. ``--once`` is the single manual pass: it
    runs one pass and returns instead of looping. One pass is bounded by the
    lane and fleet gate reads it makes, each under a five-second deadline, so a
    caller that needs it to return asks for ``--once`` rather than wrapping the
    loop in a timeout of its own. ``--run`` returns after deciding only the
    named queued request under the admit lock; it runs no release tick or
    landing action and leaves unrelated requests untouched.
    """
    from reckon.crew import queue_admission
    from reckon.crew.node import CrewError

    _accept_a_matching_project(run_id, project)
    try:
        result = (
            queue_admission.admit_once(lane=lane, run_id=run_id)
            if run_id
            else queue_admission.admit_until_stopped(lane=lane, once=once)
        )
    except CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    # A pass that could not launch a queued request, or could not read the
    # fleet gate at all, is a negative verdict. A gate that is paused on
    # purpose admits nothing and remains a successful pass.
    _emit_crew_result(
        {
            **result,
            "ok": not result.get("failed") and result.get("gate") != "unreadable",
        },
        pretty,
    )
