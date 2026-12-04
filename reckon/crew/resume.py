"""A coordinator can hold a delivered run, and a resume never vanishes.

An automatic lander promotes a delivered run the moment its evidence reads
clean, and a promotion deletes the run's live pointer. A coordinator who
intends to steer that delivery has nothing to tell the lander with: by the time
it resumes the run to carry a correction, the run has been merged and there is
no pointer left to resume, so the resume prints nothing and raises nothing and
the correction is lost.

Two facts fix that, and both live on the run record rather than in a
coordinator's head.

*A hold* names who deferred the landing, why, and when. While it is unreleased
the landing pass skips the run and the review-acceptance sweep refuses to
promote it, so the delivery waits for the coordinator instead of the
coordinator racing the lander. Releasing the hold records the reason the
deferral ended beside the reason it began, so the run's own record explains the
delay it carried.

*A resume holds before it runs.* A resume of a delivered run records the hold
first, so a landing pass that runs between the hold and the launch finds the
run held rather than free to promote. A resume of a run a promotion already
owns is refused, naming the promotion and the revision it asserted, rather than
ending silently as a launch of nothing.
"""

from __future__ import annotations

import functools
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click

from reckon.crew import runs
from reckon.crew.node import SCOPE_RELEASE_FIELD, CrewError

#: The pointer field carrying a coordinator's hold over a delivered run.
HOLD_FIELD = "delivery_hold"

#: The run directory's own copy of the hold, so the fact outlives the pointer.
HOLD_RECORD_NAME = "hold.json"

#: Who a hold is taken by when the caller names nobody.
DEFAULT_HOLDER = "coordinator"

#: The hold field naming the coordinator session that placed it.
HOLD_SESSION_FIELD = "session"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def calling_session() -> str:
    """The coordinator session a command is run for, read from its environment.

    A hold has to name the session that placed it so the duty it raises is
    charged there rather than to whoever dispatched the run. The session is the
    one the caller runs under, which the launch environment already records, so
    a verb reads it the same way every other session-scoped verb does.
    """
    return str(
        os.environ.get("RECKON_SESSION_ID")
        or os.environ.get("RECKON_CREW_SESSION")
        or ""
    ).strip()


def delivery_hold(pointer: Mapping[str, Any]) -> dict[str, Any] | None:
    """The hold a run still carries, or ``None`` when it is free to land.

    A released hold stays on the record — the release carries its own reason
    and the delay it ended — so the field's presence alone is not a hold. Only
    an entry with no release stamp is one.
    """
    hold = pointer.get(HOLD_FIELD)
    if not isinstance(hold, Mapping):
        return None
    if str(hold.get("released_at") or "").strip():
        return None
    return dict(hold)


def hold_session(pointer: Mapping[str, Any]) -> str:
    """The session a live hold is charged to, or "" when it names none.

    A hold recorded before holds carried a session id names nobody, and its
    duty stays with the session that dispatched the run as it always did.
    """
    hold = delivery_hold(pointer)
    if hold is None:
        return ""
    return str(hold.get(HOLD_SESSION_FIELD) or "").strip()


def covers_delivery(hold: Mapping[str, Any], revision: str) -> bool:
    """Whether a hold defers this delivery.

    A hold taken by a resume names the revision that was delivered when the
    resume was issued, because that is the delivery the lander must not take
    out from under it. When the resumed attempt delivers again it delivers a
    new head, and there is nothing left to defer: the hold stops covering the
    run and the lander judges the repair. A hold its coordinator took by hand
    names no revision and covers every delivery until it is released, because a
    coordinator who asked for the run to wait did not ask for one revision to
    wait.

    The two spellings are compared as revisions rather than as strings, because
    a delivery is named by whichever spelling its caller happened to hold: a
    manifest may write its commit abbreviated, and reading that as a different
    commit would end the hold and land the run it was taken to defer.
    """
    from reckon.crew import recovery

    named = str(hold.get("head") or "").strip()
    if not named:
        return True
    return recovery.same_revision(named, str(revision or "").strip())


def hold_reason(pointer: Mapping[str, Any], revision: str | None = None) -> str:
    """The reason a held run names for ``revision``, or "" when it covers none.

    ``revision`` omitted asks whether the run carries any hold at all, which is
    the question a resume and a release ask. A revision asks the narrower
    question a landing pass asks: is this delivery the one the hold was taken
    against.
    """
    hold = delivery_hold(pointer)
    if hold is None:
        return ""
    if revision is not None and not covers_delivery(hold, revision):
        return ""
    return f"held by {hold.get('by') or DEFAULT_HOLDER}: {hold.get('reason') or ''}"


def station_hold_reason(pointer: Mapping[str, Any]) -> str:
    """Why a station pass must leave this run as it is, or "" when it may act.

    A coordinator's hold names no head and covers every delivery, so a station
    pass that resumes, repairs or reviews the run takes it out from under the
    coordinator's hand: a held delivery gained a resume and a review nobody
    asked for, and the hold lived only in the pointer a later promotion
    removed. A resume's own hold names the head it was issued against, and
    stops covering the run once that head has been superseded by a new
    delivery — the same ``covers_delivery`` reading the lander and the
    acceptance sweep make, asked here so a station door asks the lander's own
    question rather than a second one.

    The head is resolved only for a hold that names one, because this predicate
    is read over the whole live fleet on every station pass, and resolving a
    head costs a git subprocess.
    """
    hold = delivery_hold(pointer)
    if hold is None:
        return ""
    if not str(hold.get("head") or "").strip():
        return f"held by {hold.get('by') or DEFAULT_HOLDER}: {hold.get('reason') or ''}"
    from reckon.crew.recovery_review_dispatch import _run_head_for_review

    return hold_reason(pointer, _run_head_for_review(pointer))


def record_hold_in_run_dir(run_id: str, hold: Mapping[str, Any]) -> None:
    """Write the hold, and any release it carries, into the run's directory.

    The live pointer is deleted by a promotion, so a hold that lives only
    there leaves no record that the run ever waited: the recorded delay had to
    be reconstructed from a coordinator's session. The run directory survives
    the pointer, so the hold is copied there when it is taken and rewritten
    when it is released, carrying the release's own reason beside the reason
    the deferral began.
    """
    directory = Path(runs.run_dir(run_id))
    directory.mkdir(parents=True, exist_ok=True)
    runs._write_json(
        directory / HOLD_RECORD_NAME, {"run_id": run_id, HOLD_FIELD: dict(hold)}
    )


def hold_delivery(
    run_id: str,
    reason: str,
    *,
    by: str = DEFAULT_HOLDER,
    session: str = "",
    head: str = "",
) -> dict[str, Any]:
    """Record a coordinator's hold over a delivered run.

    A hold names its reason, because a deferral nobody can read is
    indistinguishable from a lander that forgot the run. It also names the
    session that placed it, because the duty the hold raises is charged there:
    the session that dispatched the run may not release another coordinator's
    hold, so telling that session to release it left the holder shown nothing.
    Holding an already held run keeps the first hold: the reason it began is the
    fact a later reader needs, and a second reason would replace it with the
    second caller's wording.
    """
    reason = str(reason or "").strip()
    if not reason:
        raise CrewError(
            f"a hold on run {run_id!r} needs the reason it was taken: a "
            "deferral whose reason nobody recorded cannot be reviewed, "
            "released or explained"
        )

    def mutation(record: dict[str, Any]) -> dict[str, Any]:
        if delivery_hold(record) is not None:
            return record
        record[HOLD_FIELD] = {
            "reason": reason,
            "by": str(by or DEFAULT_HOLDER),
            "at": _now(),
            **(
                {HOLD_SESSION_FIELD: str(session).strip()}
                if str(session or "").strip()
                else {}
            ),
            **({"head": str(head).strip()} if str(head).strip() else {}),
        }
        return record

    record = runs._mutate_pointer(run_id, mutation)
    hold = delivery_hold(record) or {}
    record_hold_in_run_dir(run_id, hold)
    return {"run_id": run_id, "held": True, HOLD_FIELD: hold}


def release_hold(
    run_id: str,
    reason: str,
    *,
    by: str = DEFAULT_HOLDER,
    expected: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Release a hold, recording why the deferral ended.

    Releasing a run that carries no hold is a refusal rather than a no-op: a
    coordinator that releases the wrong run should be told its hold never
    existed, not answered as though it had.
    """
    reason = str(reason or "").strip()
    if not reason:
        raise CrewError(
            f"a release of the hold on run {run_id!r} needs the reason it "
            "ended, so the delay the run carried is explained where it began"
        )

    def mutation(record: dict[str, Any]) -> dict[str, Any]:
        if expected is not None and record != dict(expected):
            raise CrewError(f"run {run_id!r} changed before its hold could be released")
        hold = delivery_hold(record)
        if hold is None:
            raise CrewError(f"run {run_id!r} carries no hold to release")
        hold["released_at"] = _now()
        hold["release_reason"] = reason
        hold["released_by"] = str(by or DEFAULT_HOLDER)
        record[HOLD_FIELD] = hold
        return record

    record = runs._mutate_pointer(run_id, mutation)
    released = record.get(HOLD_FIELD) or {}
    record_hold_in_run_dir(run_id, released)
    return {
        "run_id": run_id,
        "held": False,
        HOLD_FIELD: released,
    }


def promotion_of(run_id: str, project: str | None = None) -> dict[str, Any] | None:
    """The ledger row of a run a promotion already owns, or ``None``.

    Promotion deletes the live pointer and writes a committed row beside the
    project's ledger, so that row is the only place a promoted run's identity
    survives. A caller holding no project name resolves it from the mounts, the
    same way every other single-run verb does.
    """
    from reckon.crew import pending_landing

    name = project or runs._promoted_record_project(run_id, None)
    if not name:
        return None
    row = pending_landing._promoted_row(str(name), run_id)
    return dict(row) if row is not None else None


def promotion_in_flight(run_id: str) -> bool:
    """Whether a promotion of this run is running right now."""
    from reckon.crew import pending_landing

    return pending_landing._promotion_lease_held(run_id)


def _promoted_refusal(run_id: str, row: Mapping[str, Any]) -> CrewError:
    revision = str(row.get("promoted_revision") or "").strip()
    commits = [str(sha).strip() for sha in (row.get("commits") or ())]
    if not revision:
        revision = next((sha for sha in reversed(commits) if sha), "")
    by = str(row.get("promoted_by") or "").strip()
    detail = f" at {revision}" if revision else " with no revision recorded"
    if by:
        detail += f" (promoted by {by})"
    return CrewError(
        f"run {run_id!r} has already been promoted{detail}, so there is no live "
        "pointer to resume and no live pointer to reopen: the delivery is in the "
        "ledger now. The resume wrote nothing and launched nothing."
    )


def _delivered(record: Mapping[str, Any]) -> bool:
    """Whether a run has delivered and is therefore the lander's to take."""
    if str(record.get("phase") or "") == "complete":
        return True
    from reckon.crew import recovery

    try:
        classified = recovery.classify_pointer(record)
    except (OSError, ValueError):
        return False
    return str(classified.get("manifest_status") or "") == "complete"


def prepare_resume(
    run_id: str,
    record: Mapping[str, Any] | None = None,
    *,
    by: str = DEFAULT_HOLDER,
    session: str = "",
) -> dict[str, Any]:
    """Take the hold a resume of a delivered run owes, or refuse the resume.

    Three outcomes, each recorded rather than assumed:

    * a run a promotion already owns is refused, naming its revision, so the
      coordinator learns its repair has nowhere to go instead of watching a
      resume end in silence;
    * a delivered run with no hold is held first, so a landing pass running
      between this call and the launch finds it held;
    * anything else is left alone — a run still working needs no hold, and a
      run already held keeps the reason its coordinator gave.

    The promotion's lease is read before the pointer is, because a promotion
    claims the lease before it does any work and removes the pointer only at the
    very end. Reading the pointer first would find it present through almost the
    whole promotion window, take a hold and launch a worker beside the promotion
    — the race this guard exists to close.
    """
    if promotion_in_flight(run_id):
        raise CrewError(
            f"run {run_id!r} is being promoted right now: a promotion of it "
            "holds its lease until that promotion returns, so a resume would "
            "launch a worker beside a promotion that is already rewriting and "
            "about to remove the run's pointer. Read the run's ledger row for "
            "the promotion's outcome, then resume if none was written."
        )
    if record is None:
        try:
            record = runs.read_pointer(run_id)
        except CrewError:
            record = None
    if record is None:
        row = promotion_of(run_id)
        if row is not None:
            raise _promoted_refusal(run_id, row)
        return {"run_id": run_id, "held": False, "reason": ""}
    if delivery_hold(record) is not None:
        return {
            "run_id": run_id,
            "held": True,
            "reason": str(delivery_hold(record).get("reason") or ""),
            "already_held": True,
        }
    if not _delivered(record):
        return {"run_id": run_id, "held": False, "reason": ""}
    from reckon.crew import recovery

    head, _tree = recovery._review_head_and_tree(record)
    held = hold_delivery(
        run_id,
        "a coordinator is resuming this delivered run to steer its result: "
        "the landing waits until that resume's attempt is judged",
        by=by,
        session=session,
        head=head,
    )
    return {"run_id": run_id, "held": True, **held, "already_held": False}


SCOPE_RELEASE_RECORD_NAME = "scope-release.json"


def _released_head(record: Mapping[str, Any]) -> tuple[str, str, list[str]]:
    """The revision a released run keeps, its worktree, and its commits past base.

    The head is the worktree's own HEAD rather than anything the manifest
    claims, because the release exists so a fresh node can merge exactly what
    the stopped worker left. A worktree that cannot be read names no head: the
    release still frees the paths, but its record says the head was not
    measured rather than naming one nobody read.
    """
    from reckon.crew.node import _git_answer

    worktree = str(record.get("worktree") or "").strip()
    if not worktree or not Path(worktree).expanduser().is_dir():
        return "", worktree, []
    tree = Path(worktree).expanduser()
    head = _git_answer(tree, "rev-parse", "HEAD") or ""
    commits: list[str] = []
    base = str(record.get("base_sha") or "").strip()
    if head and base:
        answer = _git_answer(tree, "rev-list", "--reverse", f"{base}..HEAD")
        commits = [line.strip() for line in (answer or "").splitlines() if line.strip()]
    return head, worktree, commits


def record_scope_release_in_run_dir(run_id: str, release: Mapping[str, Any]) -> None:
    """Write the scope release into the run's directory as a durable record.

    The live pointer is what every claim read consults, and the run directory
    outlives it, so the release is copied there: a reader asking what a run was
    given up at finds the kept head after nothing live remains.
    """
    directory = Path(runs.run_dir(run_id))
    directory.mkdir(parents=True, exist_ok=True)
    runs._write_json(
        directory / SCOPE_RELEASE_RECORD_NAME,
        {"run_id": run_id, "scope_release": dict(release)},
    )


def release_scope(
    run_id: str, reason: str, *, by: str = DEFAULT_HOLDER
) -> dict[str, Any]:
    """Release a stopped run's claim on its paths, keeping its worktree.

    A stopped run whose worktree holds commits keeps its paths claimed until it
    is promoted or recovered, and a run that can be neither blocks its own
    section: a fresh node for it is refused on the scope conflict, so the
    section waits behind work nobody can move. Releasing the claim lets a fresh
    node write those paths while the stopped run's worktree and every commit in
    it stay where they are, and the record names the head to merge.

    Two runs are refused, because releasing either would move work a live
    process or a working promotion route still owns:

    * a run whose worker still runs;
    * a run whose promotion dry run would pass — promotion is the route for it,
      and the refusal names the invocation rather than leaving the caller to
      find it.
    """
    reason = str(reason or "").strip()
    if not reason:
        raise CrewError(
            f"releasing the scope of run {run_id!r} needs the reason it was "
            "given up: a release whose reason nobody recorded cannot be told "
            "from a crashed run's paths"
        )
    from reckon.crew.node import _claim_process_alive

    if promotion_in_flight(run_id):
        raise CrewError(
            f"run {run_id!r} is being promoted right now: its promotion holds "
            "the lease and is about to remove the pointer, so releasing the "
            "claim would race work that is already moving. Read its ledger row "
            "for the promotion's outcome."
        )
    record = runs.read_pointer(run_id)
    alive = _claim_process_alive(record)
    pid = record.get("pid")
    if alive is None:
        raise CrewError(
            f"run {run_id!r} records no worker process yet, so it has not "
            "stopped: a release is for a run whose worker has ended and whose "
            "claim still fences its paths."
        )
    if alive:
        raise CrewError(
            f"run {run_id!r} is still running as pid {pid}, so its worktree is "
            "in use: stop it before releasing its scope, or let it deliver."
        )

    from reckon.crew import promotion

    report = promotion.complete_dry_run(
        run_id, gate=str(record.get("gate") or "not-run")
    )
    if report.get("would_promote"):
        invocation = str(report.get("invocation") or "").strip()
        route = f" ({invocation})" if invocation else ""
        raise CrewError(
            f"run {run_id!r} can still be promoted{route}, so promotion is the "
            "route for its work: releasing its scope would leave a promotable "
            "run's commits for a fresh node to merge when the lander can take "
            "them now. Promote it instead of releasing."
        )

    head, worktree, commits = _released_head(record)

    def mutation(current: dict[str, Any]) -> dict[str, Any]:
        current[SCOPE_RELEASE_FIELD] = {
            "reason": reason,
            "by": str(by or DEFAULT_HOLDER),
            "at": _now(),
            "attempt": int(record.get("attempt") or 1),
            "kept_head": head,
            "worktree": worktree,
            "commits": commits,
        }
        return current

    updated = runs._mutate_pointer(run_id, mutation)
    release = dict(updated.get(SCOPE_RELEASE_FIELD) or {})
    record_scope_release_in_run_dir(run_id, release)
    return {
        "run_id": run_id,
        "scope_released": True,
        "kept_head": head,
        "worktree": worktree,
        "commits": commits,
        "promotion_refusals": list(report.get("refusals") or ()),
        SCOPE_RELEASE_FIELD: release,
    }


def guard_resume_command(command: click.Command) -> click.Command:
    """Make the single-run resume hold first, and refuse a promoted run.

    The resume door composes its own arguments and its own launch path, and the
    guard belongs to the hold's owner rather than beside that composition, so
    the command's callback is wrapped here rather than edited where it is
    defined. Flags that write nothing — a ``--ready`` sweep, a ``--dry-run`` or
    a ``--print-only`` preview — are left unguarded: a preview that held a run
    would defer a landing to preview something nobody ran.
    """
    original = command.callback
    if original is None or getattr(original, "_delivery_hold_guard", False):
        return command

    @functools.wraps(original)
    def callback(*args: Any, **kwargs: Any) -> Any:
        run_id = str(kwargs.get("run_id") or "")
        if run_id and not (
            kwargs.get("ready") or kwargs.get("dry_run") or kwargs.get("print_only")
        ):
            try:
                prepare_resume(run_id, session=calling_session())
            except CrewError as exc:
                raise click.ClickException(str(exc)) from exc
        return original(*args, **kwargs)

    callback._delivery_hold_guard = True
    command.callback = callback
    return command


def _emit(payload: Mapping[str, Any], pretty: bool) -> None:
    click.echo(
        json.dumps(payload, indent=2 if pretty else None, sort_keys=True)
        if pretty
        else json.dumps(payload, sort_keys=True)
    )


def register_hold_commands(group: click.Group) -> None:
    """Attach the two hold verbs to ``group``, once per process.

    The group is passed in rather than imported: this module sits deep in the
    ``reckon.crew`` graph that the group's module imports, so importing the
    group back from here closes a cycle and makes the verb module depend on
    every module in between, which only shows when it is the one imported
    first.
    """
    if "hold" in group.commands:
        return

    @group.command(name="hold")
    @click.option("--run", "run_id", required=True, help="The delivered run to hold.")
    @click.option(
        "--project", default=None, help="Project owning the run; cross-checks the run."
    )
    @click.option(
        "--reason", required=True, help="Why the landing is deferred; recorded."
    )
    @click.option("--by", default=DEFAULT_HOLDER, help="Who took the hold.")
    @click.option(
        "--session",
        "session",
        default=None,
        help="Coordinator session the hold is charged to when it is taken "
        "(default: this command's own session).",
    )
    @click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
    def crew_hold(
        run_id: str,
        project: str | None,
        reason: str,
        by: str,
        session: str | None,
        pretty: bool,
    ) -> None:
        """Hold a delivered run from automatic promotion and landing.

        The landing pass and the review-acceptance sweep both read the hold, so
        a held run waits for its coordinator however clean its evidence reads.
        The hold is charged to the session that placed it, so that session owes
        the duty the hold raises.
        """
        from reckon.crew_dispatch_commands import _accept_a_matching_project

        _accept_a_matching_project(run_id, project)
        try:
            result = hold_delivery(
                run_id,
                reason,
                by=by,
                session=session if session is not None else calling_session(),
            )
        except CrewError as exc:
            raise click.ClickException(str(exc)) from exc
        _emit(result, pretty)

    @group.command(name="release")
    @click.option("--run", "run_id", required=True, help="The held run to release.")
    @click.option(
        "--project", default=None, help="Project owning the run; cross-checks the run."
    )
    @click.option("--reason", required=True, help="Why the deferral ended; recorded.")
    @click.option(
        "--scope",
        is_flag=True,
        help="Release a stopped run's claim on its paths, keeping its worktree.",
    )
    @click.option("--by", default=DEFAULT_HOLDER, help="Who released the hold.")
    @click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
    def crew_release(
        run_id: str,
        project: str | None,
        reason: str,
        scope: bool,
        by: str,
        pretty: bool,
    ) -> None:
        """Release a hold, or a stopped run's scope claim.

        A hold release returns the run to the lander. A scope release is for a
        run that can be neither resumed nor promoted: it frees the paths its
        worktree still claims, so a fresh node can be dispatched, while the
        worktree and every commit in it stay where they are and the record
        names the head to merge.
        """
        from reckon.crew_dispatch_commands import _accept_a_matching_project

        _accept_a_matching_project(run_id, project)
        try:
            result = (
                release_scope(run_id, reason, by=by)
                if scope
                else release_hold(run_id, reason, by=by)
            )
        except CrewError as exc:
            raise click.ClickException(str(exc)) from exc
        _emit(result, pretty)
