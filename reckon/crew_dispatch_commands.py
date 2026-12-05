import contextlib
import functools
import json
import sys
import traceback
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import click

from reckon._store import write_json_atomically
from reckon.cli_entry import main
from reckon.crew.resume import register_hold_commands
from reckon.crew.tombstones import tombstone_command

# Verbs whose stdout is one JSON document on every exit path, success and
# refusal alike: a caller decodes the whole stream, so an exit that writes
# nothing leaves it with nothing.
_ONE_DOCUMENT_VERBS = frozenset({"dispatch", "review", "complete"})


def _emit_failure_document(exc: BaseException) -> int:
    """Answer a failure with one JSON document, and return its exit code.

    The document is the caller's channel; the human sentence goes to stderr, so
    a person at a terminal still reads the refusal while a caller piping the
    verb reads one decodable object. A refusal click raised itself keeps its own
    exit code, so the branchable codes the group documents still hold.
    """
    from reckon.crew.node import CrewError

    if isinstance(exc, click.ClickException):
        detail = exc.format_message()
        code = exc.exit_code
        kind = "usage-error" if isinstance(exc, click.UsageError) else "refused"
        exc.show(file=click.get_text_stream("stderr"))
    elif isinstance(exc, CrewError):
        detail = str(exc)
        code = 1
        kind = "refused"
        click.echo(f"Error: {detail}", err=True)
    else:
        detail = f"{type(exc).__name__}: {exc}"
        code = 1
        kind = "error"
        traceback.print_exception(exc, file=sys.stderr)
    _emit({"ok": False, "error": kind, "detail": detail}, False)
    return code


class _CrewGroup(click.Group):
    """Resolve a retired verb name to the tombstone that names its successor.

    A tombstone is deliberately absent from :attr:`commands` — a retired name
    must not appear in ``crew --help`` nor in a census that reads the live
    command tree, which is what keeps the fold invisible until it is reached
    for. It is matched only when a caller types it, through the same resolution
    path a registered subcommand uses.
    """

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        command = super().get_command(ctx, cmd_name)
        if command is not None:
            return command
        return tombstone_command(cmd_name)

    def invoke(self, ctx: click.Context):
        """Answer a JSON verb's failure with the one document its caller reads.

        A verb whose stdout is decoded as a document cannot leave that stream
        empty: a parsing refusal and a raised error both take the exit before
        the verb's own emission, so the caller is left with nothing to read.
        The failure is therefore answered here, where it covers a refusal
        raised while the arguments are parsed as well as one raised from the
        verb's own body. A verb outside the JSON family keeps click's handling
        of a refusal, and an :class:`click.exceptions.Exit` a command raised
        after its own emission is passed through untouched.
        """
        from reckon.crew.obligations import note_nudge_command

        note_nudge_command([*ctx._protected_args, *ctx.args])
        try:
            return super().invoke(ctx)
        except click.exceptions.Exit:
            raise
        except Exception as exc:  # the caller's document outranks the traceback
            if str(ctx.invoked_subcommand) not in _ONE_DOCUMENT_VERBS:
                raise
            raise click.exceptions.Exit(_emit_failure_document(exc)) from exc


@main.group(name="crew", cls=_CrewGroup)
def crew():
    """Dispatch and observe workers through one backend-agnostic call.

    These are agent-callable primitives rather than a human interface: output is
    JSON on stdout, each call is atomic, nothing is interactive, and exit codes
    are branchable — 0 succeeded, 1 the configuration or request is wrong, 2 the
    node is not dispatchable and names which property it failed, 3 the wave is
    held on budget and names the backend, the utilisation and when it resets, 4
    the named plan section is unavailable at the worktree base ref, 5 the
    selected worker configuration has a typed competence refusal, 6 terminal
    pointers need reconciliation, 7 a live run holds a conflicting write scope,
    8 no live project watcher is waiting for the dispatched work, 9 a member is
    already in flight so the dispatch was refused, 10 the name is retired and
    the output names its successor.
    """


def _accept_a_matching_project(run_id: Any, project: Any) -> str | None:
    """Refuse a --project that disagrees with the run it is given beside.

    One identity grammar for every single-run verb: --run names the run and
    --project is an optional cross-check, so a caller carrying both from a loop
    is not silently answered about a run belonging to a different project. The
    run's own project is read from its live pointer, or from the ledger record
    of a run already promoted. The run's project is returned so a verb that
    needs it can fall back to it when --project is omitted. An unknown run is
    left to the verb's own refusal, which names the run rather than inventing a
    disagreement from a run nothing could resolve.
    """
    wanted = str(project).strip() if project else ""
    if not run_id:
        return wanted or None
    from reckon.crew import runs as runs_module
    from reckon.crew.node import CrewError

    resolved = ""
    try:
        record = runs_module.read_pointer(str(run_id))
        resolved = str(record.get("project") or "").strip()
    except (OSError, ValueError, CrewError):
        resolved = ""
    if not resolved:
        try:
            resolved = str(
                runs_module._promoted_record_project(str(run_id), None) or ""
            ).strip()
        except (OSError, ValueError, CrewError):
            resolved = ""
    if resolved and wanted and resolved != wanted:
        raise click.ClickException(
            f"--project {wanted!r} disagrees with run {run_id!r}, which belongs "
            f"to project {resolved!r}; name the run's own project or drop --project"
        )
    return resolved or wanted or None


def _a_named_review_run_exists(run_id: str) -> bool:
    """Whether one composed review's run is on disk with its pointer.

    A review run is answered to a coordinator as the run to complete, so the
    answer may name it only where both halves of the launch exist: the live
    pointer every reader lists the run by, and the run directory holding its
    prompt, log and manifest.
    """
    from reckon.crew import runs
    from reckon.crew.node import CrewError

    try:
        runs.read_pointer(run_id)
    except (CrewError, OSError):
        return False
    return runs.run_dir(run_id).is_dir()


def _a_reviewed_composition_exists(project: str, plan_slug: str, run_id: str) -> bool:
    """Whether one plan review's composed report directory is on disk.

    The reviewed id an answer carries is the composition's own directory rather
    than a crew run, so it is resolved through the plan-review report root the
    reviewer's fence and the store both read.
    """
    from reckon.crew import plan_review

    return plan_review.review_report_directory(project, plan_slug, run_id).is_dir()


def _answer_a_review_only_names_a_run_it_wrote(
    answer: Mapping[str, Any], *, project: str, plan_slug: str
) -> dict[str, Any]:
    """Refuse an answer that names a run nothing on disk carries.

    ``crew review`` answers a composed plan review with the run a caller may
    complete, and a coordinator reads that id as a review that exists. A
    composition can answer with an id whose launch wrote nothing — the worktree
    could not be created, another sweep is composing the plan, the dispatch
    returned without publishing a pointer — and the answer then names a review
    that will never arrive while nothing on disk shows the difference, so a
    reader holding only the answer cannot tell a created review from a lost one.

    So the ids are resolved before they are reported: the run to complete must
    have both its live pointer and its run directory, and the reviewed id must
    name a composition whose report directory exists. An answer that fails the
    check is replaced by the refusal it actually is, naming what was missing,
    and it names no id a caller could chase.
    """
    if answer.get("dry_run"):
        return dict(answer)
    named_run = str(answer.get("run_id") or "").strip()
    if named_run and not _a_named_review_run_exists(named_run):
        detail = (
            f"the review reported run {named_run!r}, but no live pointer and run "
            "directory exist for it, so the review was not created"
        )
        reason = str(answer.get("reason") or "").strip()
        if reason:
            detail += f": {reason}"
        return {"ok": False, "refused": True, "reason": detail, "detail": detail}
    reviewed = str(answer.get("reviewed_run_id") or "").strip()
    if reviewed and not _a_reviewed_composition_exists(project, plan_slug, reviewed):
        detail = (
            f"the review reported composition {reviewed!r}, but its report "
            "directory does not exist, so the review was not created"
        )
        return {"ok": False, "refused": True, "reason": detail, "detail": detail}
    return dict(answer)


def _one_run_to_complete(result: Mapping[str, Any]) -> dict[str, Any]:
    """Answer a composed review with one run id to complete, and one provenance id.

    A composed plan review answers with the run it is reviewing and the review
    run it launched. Only the review run carries a live pointer to complete, so
    it is returned as the answer's ``run_id``, and the run being reviewed is
    named ``reviewed_run_id`` for provenance rather than left as a second id a
    caller might complete by mistake. The stored review records keep their own
    ``review_run_id`` field; this changes only the composing command's answer.
    """
    review_run_id = str(result.get("review_run_id") or "").strip()
    reviewed_run_id = str(result.get("run_id") or "").strip()
    if not review_run_id or review_run_id == reviewed_run_id:
        return dict(result)
    answer = dict(result)
    answer["run_id"] = review_run_id
    answer["reviewed_run_id"] = reviewed_run_id
    answer.pop("review_run_id", None)
    return answer


def _covering_review_identity(record: Mapping[str, Any]) -> str:
    """Key one stored review so two reads of it count once, and two do not.

    The candidates come from different readers — the newest stored review and
    the newest design review — so the same file is returned twice as two
    mappings. ``plan_review._plan_review_identity`` keys a review by the run
    that produced it and is empty for a record naming none, so a record with no
    review run falls back to the fields that name its content. Two reads of one
    file then share a key, while two genuinely different reviews differ in at
    least one of them.
    """
    from reckon.crew import plan_review

    named = plan_review._plan_review_identity(record)
    if named:
        return named
    return "|".join(
        str(record.get(field) or "")
        for field in (
            "plan_slug",
            "plan_version",
            "rubric",
            "reviewed_blob_sha",
            "plan_fingerprint",
        )
    )


@crew.command(name="gate")
@click.option("--pause", default=None, metavar="REASON")
@click.option("--open", "open_gate", is_flag=True)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_gate(pause, open_gate, pretty):
    """Pause or open shared crew gate state across every backend."""
    from reckon.crew.dispatch import _dispatch_fleet_gate, fleet_gate_path

    if (pause is None and not open_gate) or (pause is not None and open_gate):
        raise click.ClickException("name exactly one of --pause REASON or --open")
    if pause is not None and not pause.strip():
        raise click.ClickException("--pause requires a reason")
    before = _dispatch_fleet_gate()
    if before["state"] == "unreadable":
        raise click.ClickException(before["detail"])
    path = fleet_gate_path()
    document = {"paused": not open_gate, "reason": pause.strip() if pause else None}
    write_json_atomically(path, document)
    after = _dispatch_fleet_gate()
    if after["state"] == "unreadable":
        raise click.ClickException(after["detail"])
    _emit_crew_result(
        {
            "gate_path": str(path),
            "before": {"paused": before["paused"], "reason": before["reason"]},
            "after": {"paused": after["paused"], "reason": after["reason"]},
        },
        pretty,
    )


def _crew_modules():
    """Import the crew and flight helpers on demand."""
    from reckon import crew as crew_module
    from reckon import flight as flight_module

    return crew_module, flight_module


class _OneDocumentStdout:
    """stdout during a JSON command: the payload stream, or the notice channel.

    A caller decodes a command's stdout, so anything written there that is not
    the command's own document breaks the read — a second document or a bare
    sentence both make ``json.loads`` raise, and the caller is left with
    nothing. This stream forwards every ordinary write to stderr and keeps the
    real stdout aside for the one document the command emits through
    :func:`_emit`, so a notice printed anywhere beneath — a helper's warning, a
    library's status line, code this module does not own — cannot corrupt it.
    """

    def __init__(self, payload_stream: Any) -> None:
        self.payload_stream = payload_stream

    def write(self, text: str) -> int:
        return sys.stderr.write(text)

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def flush(self) -> None:
        sys.stderr.flush()

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        # A writer that reaches for the descriptor still lands on the notice
        # channel rather than on the stream the caller is parsing.
        return sys.stderr.fileno()


@contextlib.contextmanager
def _single_document_stdout() -> Iterator[None]:
    """Hold stdout for one JSON document while a command runs.

    Everything the command calls runs with stdout pointing at the notice
    channel, so notices reach stderr wherever they are printed; the emission
    helper writes to the stream held aside here.
    """
    channel = _OneDocumentStdout(sys.stdout)
    with contextlib.redirect_stdout(channel):
        yield


def _holds_stdout_for_one_document(callback):
    """Run a JSON command under :func:`_single_document_stdout`.

    Applied to the callback itself rather than to a block of its body, so the
    guarantee holds for every outcome and for code the command calls that this
    module cannot edit.
    """

    @functools.wraps(callback)
    def run(*args, **kwargs):
        with _single_document_stdout():
            return callback(*args, **kwargs)

    return run


def _emit(payload, pretty: bool) -> None:
    """Print one JSON document, sorted so two runs diff only on real change."""
    stream = getattr(sys.stdout, "payload_stream", sys.stdout)
    click.echo(
        json.dumps(payload, indent=2 if pretty else None, sort_keys=True),
        file=stream,
    )


def _crew_result_ok(result: Mapping[str, Any], *, observation: bool = False) -> bool:
    """Refusals and missing measures fail; deliberate skips remain successful."""
    if "ok" in result:
        return result["ok"]
    if not result:
        return False
    if observation:
        return True
    if any(
        result.get(key)
        for key in (
            "error",
            "refusal",
            "refused",
            "unusable",
            "finding",
            "timed_out",
            "over_budget",
            "reviews_refused",
        )
    ):
        return False
    if "exit_status" in result and result["exit_status"] != 0:
        return False
    if any(result.get(key) is False for key in ("ran", "measured", "completed")):
        return False
    if result.get("held") and "held_backends" in result:
        return False
    if result.get("action") in {"hold", "refuse", "unmeasured"}:
        return False
    validation = result.get("validation")
    if isinstance(validation, Mapping) and validation.get("ok") is False:
        return False
    reviews = result.get("reviews")
    return not (
        isinstance(reviews, Mapping)
        and (reviews.get("error") or reviews.get("refused"))
    )


def _emit_crew_result(
    result: Mapping[str, Any],
    pretty: bool,
    *,
    failure_exit: int = 1,
    observation: bool = False,
) -> None:
    """Publish one crew verdict and give a negative verdict a matching exit."""
    payload = dict(result)
    payload["ok"] = _crew_result_ok(payload, observation=observation)
    _emit(payload, pretty)
    if not payload["ok"]:
        raise click.exceptions.Exit(failure_exit)


def _emit_dry_run_request_error(
    pretty: bool, detail: str, resolution: dict | None = None
) -> None:
    """Answer a request error on the dry run's JSON channel.

    A request error is the same fact whether it came from a leaf key the
    flight schema refuses or from a keyed-map name no layer defines, so both
    answer in the same decodable document rather than one in plain text on
    stderr. A caller holding the --set resolution passes it, so a request
    error also tells an override that resolved from one that never applied.
    """
    _emit(
        _with_resolved_overrides(
            {"ok": False, "dry_run": True, "error": "request-error", "detail": detail},
            resolution or {},
        ),
        pretty,
    )


def _validation_detail(validation) -> str:
    """Render a node validation's findings as the detail of a refusal.

    Every refusal answers with error and detail, so the contract-validation
    refusal must name what failed in a sentence rather than only under the
    structured ``validation`` key — a caller that keys on ``error`` and stops
    there would otherwise read a failed contract as success.
    """
    findings = [
        f"{finding.get('property')}: {finding.get('detail')}"
        for finding in validation.findings
    ]
    return "; ".join(findings) or "the node failed contract validation"


def _lane_paused_detail(gate) -> str:
    """Render the sentence a lane-paused result carries as its detail.

    The defect or the gate's own reason, and a placeholder only when neither is
    present: a paused gate with no reason is valid, and the result still has to
    say what held the dispatch rather than carry an empty detail.
    """
    detail = str(gate.get("detail") or "").strip()
    if detail:
        return detail
    reason = str(gate.get("reason") or "").strip()
    if reason:
        return reason
    return f"the lane gate is {gate.get('state')!r}"


def _emit_held_result(
    queued,
    *,
    reason,
    lane_gate,
    noun: str,
    pretty: bool,
    report_run_id=None,
) -> int:
    """Report a held dispatch or a held review, and the status it exits on.

    A lane hold has one shape whichever command read it. The lane has either
    stored the request as a queued run the queue service will launch, or
    answered with the run of the same node that is already being admitted or
    working. Both are acceptances, not refusals: the result carries ``ok``, the
    queued run's id, its phase and its position on the channel every other
    result uses, and it exits 0 so a caller keeps working rather than stopping
    on a lane that is doing its job. The phase distinguishes a fresh queueing
    from an already-live run, so a reader never takes the latter for the former.

    A hold with nothing queued is the lane's own gate saying paused, or unable
    to be answered. Nothing was created and the node is still ready, so it
    carries ``lane-paused`` and exits on the conventional temporary-failure code
    a caller retries after, with the gate the decision was read from riding the
    result.

    ``noun`` names what the hold is about in the sentence a run already in
    another phase carries — a node for a dispatch, a subject for a review.
    ``report_run_id`` is supplied only where the hold was read by a command that
    composed a report of its own, so an ordinary dispatch carries no such key.
    """
    if queued:
        phase = str(queued.get("phase") or "queued")
        run_id = str(queued.get("run_id") or "")
        # A request this call stored is an acceptance whether it waits on an
        # upstream section or sits in the admission order, so it reports itself
        # as queued; only a run that existed before the call is answered back.
        created = bool(queued.get("created"))
        queued_now = created or bool(queued.get("queued", phase == "queued"))
        backend = str(queued.get("backend") or "")
        lane_label = f"backend {backend!r}" if backend else "the local lane"
        if phase == "queued":
            position = queued.get("position")
            detail = f"{lane_label} queued run {run_id} at position {position}"
        elif created:
            detail = f"{lane_label} created run {run_id}, which is {phase}"
        else:
            detail = f"run {run_id} is already {phase} for this {noun}"
        detail = queued.get("detail") or detail
        result = {
            "ok": True,
            "queued": queued_now,
            "phase": phase,
            "detail": detail,
            "run_id": run_id,
            "position": queued.get("position"),
            "reason": reason,
            "lane_gate": lane_gate,
        }
        for key in ("plan_reviews", "waits", "backend"):
            if key in queued:
                result[key] = queued[key]
        if report_run_id is not None:
            result["report_run_id"] = report_run_id
        _emit(result, pretty)
        return 0
    gate = lane_gate or {}
    _emit(
        {
            "ok": False,
            "error": "lane-paused",
            "detail": _lane_paused_detail(gate) if gate else str(reason or ""),
            "reason": reason if reason is not None else gate.get("reason"),
            "lane_gate": lane_gate,
        },
        pretty,
    )
    return 75


def _resolved_flight(flight_module, project, checkout_path, overrides):
    """Resolve flight config for a dispatch, prompt overrides winning."""
    try:
        return flight_module.resolve(
            project,
            overrides=flight_module.parse_overrides(overrides) if overrides else None,
            checkout_path=checkout_path,
        ).config
    except flight_module.FlightConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def _dispatch_resolved_flight(flight_module, project, checkout_path, overrides):
    """Resolve dispatch flight data with its operator-facing recovery command."""
    from reckon.crew.refusals import format_refusal

    try:
        return _resolved_flight(flight_module, project, checkout_path, overrides)
    except click.ClickException as exc:
        raise click.ClickException(format_refusal("D06", str(exc))) from exc


def _flight_default_backend_override(flight_module, config, overrides):
    """Return the resolved default only when the prompt layer supplied it."""
    if not overrides:
        return None
    prompt_layer = flight_module.parse_overrides(overrides)
    if "default_backend" not in prompt_layer:
        return None
    return str(config.get("default_backend") or "").strip() or None


def _with_resolved_overrides(payload: dict, override_resolution: dict) -> dict:
    """Attach each --set path's resolution to a dry-run document.

    Every dry-run document emitted after the resolution carries it, refusal
    documents included, so a caller reading one can tell an override that
    resolved from one that never applied.
    """
    if override_resolution:
        payload["overrides"] = override_resolution
    return payload


def _config_value_at(config, path: str):
    """Return the value a dotted flight-config path holds; None when unset."""
    node = config
    for segment in (part for part in path.split(".") if part):
        if not isinstance(node, Mapping) or segment not in node:
            return None
        node = node[segment]
    return node


def _layer_flight_config(flight_module, project, checkout_path):
    """Resolve the file layers alone, without this dispatch's prompt layer."""
    from reckon.crew.refusals import format_refusal

    try:
        return flight_module.resolve(project, checkout_path=checkout_path).config
    except flight_module.FlightConfigError as exc:
        raise click.ClickException(format_refusal("D06", str(exc))) from exc


def _require_configured_override_paths(flight_module, overrides, base) -> None:
    """Refuse any --set path naming a backend or role no layer defines.

    The preview and the launch apply this one check, so a name no config
    layer defines cannot be refused by one path and merged into a section
    nothing routes to by the other.
    """
    for pair in overrides:
        _require_configured_override_path(
            flight_module, pair.partition("=")[0].strip(), base
        )


def _require_configured_override_path(flight_module, path: str, base) -> None:
    """Refuse a --set path naming a backend or role no layer defines.

    An override under a keyed map the configuration does not carry — a
    misspelled backend or role name — merges into a section nothing routes to,
    so a dry run that echoed it would confirm an override that can change
    nothing. The refusal names the path and the defined names, matching the
    resolution already applied to ``default_backend`` and ``local_backend``.
    """
    from reckon.crew.refusals import format_refusal

    segments = [part for part in path.split(".") if part]
    for index in range(len(segments) - 1):
        if segments[index] not in flight_module._KEYED_MAPS:
            continue
        container = base.get(segments[index])
        name = segments[index + 1]
        if isinstance(container, Mapping) and name in container:
            continue
        defined = (
            ", ".join(sorted(str(entry) for entry in container))
            if isinstance(container, Mapping)
            else "none"
        )
        raise click.ClickException(
            format_refusal(
                "D06",
                f"--set path {path!r} names {name!r} under "
                f"{segments[index]!r}, which no config layer defines "
                f"(defined {segments[index]}: {defined}); override a path the "
                "configuration knows",
            )
        )


def _dispatch_override_resolution(
    flight_module, overrides, resolved, base, *, local: bool
) -> dict:
    """Report how each --set override resolved against the config layers.

    A dry run exists to confirm an override before a real dispatch spends a
    run, so every --set path is echoed with the value the resolved flight
    configuration holds there — null included, so an override to null is
    distinct from one that never applied — beside the value the layers
    beneath it held without it.
    """
    from reckon.crew.refusals import format_refusal

    if not overrides:
        return {}
    if local:
        try:
            base = flight_module.select_local_backend(base)
        except flight_module.FlightConfigError as exc:
            raise click.ClickException(format_refusal("D06", str(exc))) from exc
    resolution: dict[str, dict[str, Any]] = {}
    for pair in overrides:
        path = pair.partition("=")[0].strip()
        resolution[path] = {
            "before": _config_value_at(base, path),
            "resolved": _config_value_at(resolved, path),
        }
    return resolution


def _picker_routed_backend(config, selection):
    """The backend a picker selection sends the dispatch to, or ``""``.

    Mirrors the routing ``plan_dispatch`` applies to the same selection: a
    ``route`` action names its own backend, while a ``fallback``, a ``refuse``
    and a ``route`` carrying no backend all continue to the configured default.
    A ``hold`` resolves no backend — it is a budget decision, not a lane — so it
    is left to the picker's own hold path rather than resolving one here.
    """
    action = str(selection.get("action") or "")
    if action == "route":
        return str(selection.get("backend") or "") or str(
            config.get("default_backend") or ""
        )
    if action in {"fallback", "refuse"}:
        return str(config.get("default_backend") or "")
    return ""


def _model_availability_refusal(
    crew_module, flight_module, config, node, *, picker_selection=None
):
    """Return a typed refusal when the dispatch's backend does not serve its model.

    On the picker route the backend the dispatch will use is the one the picker
    resolved to, not the role's configured lane, so a selection is read here and
    the same availability probe the deterministic route runs is applied to that
    backend. A selection that resolves no concrete backend (a hold or a refusal)
    is left to the picker's own refusal path, so this returns no refusal for it.
    """
    if picker_selection is not None:
        backend_name = _picker_routed_backend(config, picker_selection)
        if not backend_name:
            return None
        from reckon.crew.routing import resolve_role_override

        try:
            backend_name, backend = resolve_role_override(
                config, node.role, node.spec_level, backend_name
            )
        except crew_module.CrewError:
            # A backend the picker named but no layer defines is not this
            # check's to refuse: routing resolves it moments later and reports
            # it with the routing context a caller needs.
            return None
    else:
        backend_name, backend = crew_module.resolve_role(
            config, node.role, node.spec_level
        )
    entry = flight_module.probe_availability({"backends": {backend_name: backend}})[
        backend_name
    ]
    if entry.get("model_served") is not False:
        return None
    return {
        "allowed": False,
        "backend": backend_name,
        "model": str(backend.get("model") or ""),
        "reason": entry["detail"],
        "refusal": "model-unavailable",
    }


def _refuse_a_combined_lane_model_backend(backend: str) -> None:
    """Refuse a ``--backend`` spelling that names a lane and model pair.

    A caller names a lane, or names a model (which carries its lane with it),
    never a ``<lane>-<model>`` name: lane and model are two dimensions, and a
    combined name is neither. The refusal names the lane the spelling resolves
    to and the ``--model`` key that replaces it, so a caller reaching for the
    retired form is told the two-dimension one. A lane's own name and a name no
    catalogue entry declares are both left to the routing that resolves them.
    """
    from reckon import ledger

    name = str(backend or "").strip()
    if not name:
        return
    try:
        lane, key = ledger.resolve_name(name)
    except ValueError:
        return
    if lane is None or name == lane:
        return
    raise click.UsageError(
        f"--backend {name!r} names a lane and model pair, not a lane; "
        f"--model {key!r} (lane {lane!r}) names the same model"
    )


def _model_narrowed_backend(config, model, backend, *, local):
    """Resolve ``--model`` to the backend whose expanded entry serves that model.

    The pair comes from the flight's own name resolver over the model catalogue
    (``ledger.backend_serving_model``), so a model key, a model id and an alias
    all reach the same ``(lane, model_key)`` — exactly as a picker route narrows
    its chosen model. A model named without its version reaches the newest
    version the catalogue implements, so a release promoted in the catalogue is
    what a versionless name names. A ``--backend`` already named constrains the
    match to its lane, so a model two lanes declare stays resolvable when the
    lane is given and is refused by name when it is not. ``--local`` constrains
    to the local lane the same way. The backend that served the pair is returned, so
    ``--backend claude...`` naming the pair routes exactly as the legacy
    ``<lane>-<key>`` backend would. Returns ``(backend_name, lane, model_key)``.
    """
    from reckon import ledger

    lane_filter = None
    if backend:
        lane_filter = ledger.resolve_name(backend)[0]
    elif local:
        local_backend = str(config.get("local_backend") or "").strip()
        if local_backend:
            lane_filter = ledger.resolve_name(local_backend)[0]
    try:
        return ledger.backend_serving_model(config, lane=lane_filter, model=model)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc


def _repo_root(repo) -> Path:
    """Resolve the repository root a dispatch cuts its worktree from."""
    import subprocess

    if repo:
        return Path(repo).resolve()
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise click.ClickException(
            "not inside a git repository; pass --repo with the repository root"
        )
    return Path(result.stdout.strip()).resolve()


def _repository_owning_projects(repo) -> tuple[str, ...]:
    """The mounted projects whose registered repository the named path belongs to.

    A dispatch cuts its worktree from the project's mount, so a ``--repo`` that
    names a repository registered to another project cannot be honoured. Which
    project owns a repository is read from the same mounted-project map every
    other scope resolution consults, and the git common directory collapses a
    linked worktree onto the same project as its main checkout.
    """
    from reckon.crew.routing import repository_projects

    return repository_projects(repo)


def _refuse_a_foreign_repository(crew_module, project, repo, pretty) -> None:
    """Refuse a ``--repo`` belonging to another project, naming both.

    The repository resolution raises when the named repository is not the
    project's mount, but on the picker route it is reached before any handler
    and the error surfaces as a traceback rather than a refusal. Resolving here
    turns that into the same one-line dispatch refusal every other invalid
    argument produces, and names the project the repository belongs to beside
    the project the dispatch named so the caller can correct one of them.
    """
    if repo is None:
        return
    from reckon.crew.dispatch import resolve_project_repository

    try:
        resolve_project_repository(project, repo)
    except crew_module.CrewError as exc:
        named = Path(repo).expanduser().resolve()
        try:
            owners = _repository_owning_projects(named)
        except crew_module.CrewError:
            owners = ()
        belongs_to = (
            "project " + ", ".join(repr(owner) for owner in owners)
            if owners
            else f"a repository not registered to project {project!r}"
        )
        detail = (
            f"--repo {named} belongs to {belongs_to}, not the project this "
            f"dispatch named ({project!r})"
        )
        _emit({"ok": False, "error": "dispatch-refused", "detail": detail}, pretty)
        click.echo(f"Error: {detail}", err=True)
        raise click.exceptions.Exit(1) from exc


def _resolved_gc_repo(
    crew_module, flight_module, repo, project, confirm_cross_repo
) -> Path:
    """Resolve the repository a gc pass scans.

    With no ``--project`` the enclosing repository is the only sensible
    default, so this defers to ``_repo_root`` unchanged. With a ``--project``,
    the checkout registered in mounts is the answer gc must give even when the
    caller's current directory belongs to a different repository entirely —
    the measured defect: three different projects returned byte-identical
    counts scanned from the reckon checkout, and one project's reclaimable
    worktrees were reported as zero. An explicit
    ``--repo`` that disagrees with that registration is refused naming both
    paths, unless the caller states the cross-pairing deliberately with
    ``--confirm-cross-repo``.
    """
    registered_checkout: Path | None = None
    if project:
        try:
            mounts = flight_module.mounted_project_docs()
        except flight_module.FlightConfigError as exc:
            raise crew_module.CrewError(str(exc)) from exc
        docs = mounts.get(project)
        if docs is not None:
            registered_checkout = docs.parent.resolve()

    if repo is not None:
        resolved_repo = Path(repo).resolve()
        if (
            registered_checkout is not None
            and resolved_repo != registered_checkout
            and not confirm_cross_repo
        ):
            raise crew_module.CrewError(
                f"--repo {resolved_repo} disagrees with the checkout registered "
                f"for project {project!r} ({registered_checkout}); pass "
                "--confirm-cross-repo to scan --repo deliberately"
            )
        return resolved_repo

    if registered_checkout is not None:
        return registered_checkout

    return _repo_root(None)


def _peer_scopes(values) -> dict:
    """Parse repeated ``name=path[,path]`` peer scope declarations."""
    peers: dict[str, list[str]] = {}
    for value in values:
        name, sep, paths = value.partition("=")
        if not sep or not name.strip():
            raise click.ClickException(
                f"--peer {value!r} must be written as name=path[,path]"
            )
        peers[name.strip()] = [
            part.strip() for part in paths.split(",") if part.strip()
        ]
    return peers


def _parse_ready_node(statement: str) -> dict[str, Any]:
    """Read one ``--ready NAME=GROUP:SCORE`` node statement.

    The score is the node's open-endedness, which is what the bar judges, and
    the group names the wallet it will spend. The name is split on the first
    ``=`` and the score on the last ``:`` so a node name carrying either
    character still reads. A statement missing any of the three parts, or
    carrying a score that is not a number, is refused here rather than passed
    on: a node silently dropped from the admitted set is the failure the
    pre-flight exists to prevent.
    """
    name, separator, rest = statement.partition("=")
    group, score_separator, score = rest.rpartition(":")
    if not (separator and score_separator) or not (name.strip() and group.strip()):
        raise ValueError(f"a ready node must read NAME=GROUP:SCORE, not {statement!r}")
    try:
        value = float(score)
    except ValueError:
        raise ValueError(
            f"ready node {name.strip()!r} needs a numeric score, not {score!r}"
        ) from None
    return {"name": name.strip(), "group": group.strip(), "score": value}


#: The node fields a dispatch hands the picker that a pick probe may also name.
#: A probe that leaves one out weighs a different node than a dispatch would, so
#: the pick's answer names every one it omitted rather than silently reporting
#: the thinner node as the dispatch's own.
_PROBE_INPUT_FIELDS = ("write_paths", "negative_control", "estimated_hours", "section")


def _omitted_probe_inputs(*, supplied: Mapping[str, bool]) -> list[str]:
    """Return the probe input fields the caller did not supply, in a fixed order."""
    return [name for name in _PROBE_INPUT_FIELDS if not supplied.get(name)]


@crew.command(name="pick")
@click.option(
    "--project", default=None, help="Project whose flight and ledger are read."
)
@click.option("--role", default=None)
@click.option(
    "--spec-level", type=click.Choice(["exact", "guided", "open"]), default=None
)
@click.option("--goal", default=None)
@click.option("--done-when", default=None)
@click.option("--section", default="", help="Plan section the node implements.")
@click.option(
    "--write-path",
    "write_paths",
    multiple=True,
    help="Exclusive write path; repeat for each.",
)
@click.option(
    "--regenerate-path",
    "regenerate_paths",
    multiple=True,
    help=(
        "A write path whose contents are regenerated wholesale rather than "
        "read; claimed like any write path, but charged one fixed reference "
        "cost rather than its file size. Repeat for each."
    ),
)
@click.option(
    "--anchor-path",
    "anchor_paths",
    multiple=True,
    metavar="PATH",
    help=(
        "A repository path the brief names as an anchor whose contents are not "
        "loaded, so it enters the context estimate at nothing rather than at a "
        "reference cost. Repeat for each."
    ),
)
@click.option(
    "--negative-control",
    "negative_control",
    default="",
    help=(
        "The mutation this node's checks must fail against, declared when a "
        "write path is a test file or, for a node with no write paths, when "
        "its done-when names one; `none: <reason>` for a check that admits no "
        "applicable mutation."
    ),
)
@click.option(
    "--estimated-hours",
    type=click.FloatRange(min=0.0, min_open=True),
    default=None,
    help=(
        "Neutral worker-hours for this node; otherwise the plan estimate is "
        "labelled as fallback."
    ),
)
@click.option("--comment", default="", help="Orchestrator context, passed verbatim.")
@click.option("--estimated-context", type=click.IntRange(min=0), default=0)
@click.option(
    "--capability", default="{}", help="Capability requirements as a JSON object."
)
@click.option("--session", default="")
@click.option("--replay", "replay_count", type=click.IntRange(min=1), default=None)
@click.option(
    "--outcomes", is_flag=True, help="Summarise recorded picker decisions and outcomes."
)
@click.option("--since", default=None, help="Inclusive ISO completion-time boundary.")
@click.option(
    "--all-projects", is_flag=True, help="Read every mounted project's ledger."
)
@click.option("--checkout-path", type=click.Path(path_type=Path), default=None)
@click.option("--pretty", is_flag=True)
def crew_pick(
    project,
    role,
    spec_level,
    goal,
    done_when,
    section,
    write_paths,
    regenerate_paths,
    anchor_paths,
    negative_control,
    estimated_hours,
    comment,
    estimated_context,
    capability,
    session,
    replay_count,
    outcomes,
    since,
    all_projects,
    checkout_path,
    pretty,
):
    """Read one node's live routing state to select a backend; dispatch no worker."""
    from reckon.crew.node import TaskNode
    from reckon.crew.picker import PickRequest, pick
    from reckon.crew.picker.replay import replay

    if outcomes:
        from reckon.crew.picker.outcomes import read_outcomes

        if replay_count:
            raise click.ClickException("--outcomes and --replay cannot be combined")
        if all_projects and project:
            raise click.ClickException(
                "--project and --all-projects cannot be combined"
            )
        try:
            payload = read_outcomes(
                project=None if all_projects else project, since=since
            )
        except (ValueError, OSError) as exc:
            raise click.ClickException(str(exc)) from exc
        _emit_crew_result(payload, pretty)
        return
    if since or all_projects:
        raise click.ClickException("--since and --all-projects require --outcomes")

    if not project:
        from bs4 import BeautifulSoup

        index = (checkout_path or Path.cwd()) / "docs" / "index.html"
        metadata = BeautifulSoup(index.read_text(), "html.parser").find(
            "meta", attrs={"name": "docs-project"}
        )
        if metadata is None or not metadata.get("content"):
            raise click.ClickException(
                "pass --project: docs/index.html declares no docs-project"
            )
        project = str(metadata["content"])
    _, flight_module = _crew_modules()
    config = _dispatch_resolved_flight(flight_module, project, checkout_path, ())
    repo = (checkout_path or Path.cwd()).resolve()
    try:
        if replay_count:
            payload = replay(project, replay_count, config, repo=repo)
        else:
            if any(value is None for value in (role, spec_level, goal, done_when)):
                raise click.ClickException(
                    "pick requires --role, --spec-level, --goal and --done-when"
                )
            requirements = json.loads(capability)
            if not isinstance(requirements, dict):
                raise click.ClickException("--capability must be a JSON object")
            node = TaskNode(
                id="pick",
                plan="",
                role=role,
                spec_level=spec_level,
                goal=goal,
                done_when=done_when,
                section=section,
                negative_control=negative_control or "",
                write_paths=list(write_paths),
                regenerate_paths=list(regenerate_paths),
                anchor_paths=list(anchor_paths),
                estimated_hours=estimated_hours,
            )
            payload = pick(
                PickRequest(
                    project, node, requirements, estimated_context, comment, session
                ),
                config,
                repo=repo,
            ).as_dict()
            # A hold can come from what the probe lacked rather than from the
            # lane: a pick handed no write path weighs a node with no test to
            # fail its control, so the answer names every field a dispatch would
            # have supplied and this probe did not.
            payload["omitted_inputs"] = _omitted_probe_inputs(
                supplied={
                    "write_paths": bool(write_paths),
                    "negative_control": bool(negative_control),
                    "estimated_hours": estimated_hours is not None,
                    "section": bool(section),
                },
            )
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(payload, pretty)


# The budget hold report is composed here; `crew budget --check` prints it and
# turns the returned code into the command's own exit status.
def _budget_check_report(
    project, roles, backends, models, purpose, checkout_path, overrides, ready
):
    """Report whether backend budget state allows a wave to open, without spending it.

    Reads the budget signal that earlier runs already recorded, so the check
    costs no worker budget; a backend whose config sets ``budget_check`` also has
    its own account surface read, which runs no model either. The returned exit
    code is 3 when any backend is held, naming its utilisation and reset time; a
    backend reporting no headroom is never held, because absence of a signal is
    not exhaustion.

    The pace beside the hold is read per backend, from whichever source speaks
    for that backend: a fresh reading in the published headroom document when the
    document carries one, else the recorded evidence -- each declared group's
    members' run receipts or a window a run's stream reported. One backend
    falling back never drags its sibling down, and the report names the source
    that spoke for each. Neither is invented: a group no reading reached reports
    unknown for both clocks.
    """
    from reckon import budget as budget_module
    from reckon import ledger as ledger_module

    crew_module, flight_module = _crew_modules()
    config = _dispatch_resolved_flight(flight_module, project, checkout_path, overrides)
    checked_backends = list(backends)
    # A named model checks the backend that serves it, the same unit the
    # budget report is keyed by.
    checked_backends.extend(
        _model_narrowed_backend(config, model, "", local=False)[0] for model in models
    )
    try:
        ready_nodes = [_parse_ready_node(statement) for statement in ready]
        windows = budget_module.recorded_windows(project, config, root=checkout_path)
        report = budget_module.preflight(
            project,
            config,
            backends=checked_backends or None,
            roles=list(roles) or None,
            root=checkout_path,
            purpose=purpose,
            windows=windows,
            document_path=budget_module.published_document_path(),
            ready=ready_nodes,
        )
        report["hold_history"] = budget_module.record_checks(
            project,
            report["backends"],
            root=checkout_path,
            resumption_fired=purpose == "resume",
        )
    except (crew_module.CrewError, ledger_module.LedgerError, ValueError) as exc:
        from reckon.crew.refusals import format_refusal

        raise click.ClickException(format_refusal("D01", str(exc))) from exc
    return report, (3 if report["held"] else 0)


def _queue_dispatch_batch(
    batch_path,
    *,
    session: str,
    repo,
    checkout_path,
    overrides,
    launch_kind: str,
    pretty: bool,
    project: str = "",
    plan: str = "",
    over_fence_reason: str = "",
    comment: str = "",
    local: bool = False,
    backend: str = "",
    dry_run: bool = False,
) -> None:
    """Queue a batch file's entries or a plan's declared sections, naming each.

    A command-level option given beside ``--batch`` applies to every entry that
    does not set it, and ``dry_run`` judges every entry without storing any of
    them.
    """
    from reckon import ledger
    from reckon.crew.dispatch_batch import queue_batch, queue_plan, read_batch_entries
    from reckon.crew.node import CrewError

    try:
        entries = read_batch_entries(batch_path) if batch_path else []
    except (CrewError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    _crew_module, flight_module = _crew_modules()
    from reckon.crew.dispatch_sections import project_mount_repository

    root = (
        Path(repo).expanduser().resolve()
        if repo
        else project_mount_repository(project)
        if project
        else Path.cwd().resolve()
    )
    root = root or Path.cwd().resolve()
    configs: dict[str, dict] = {}

    def config_for(project_name: str) -> dict:
        if project_name not in configs:
            try:
                configs[project_name] = _dispatch_resolved_flight(
                    flight_module, project_name, checkout_path, overrides
                )
            except click.ClickException as exc:
                raise CrewError(str(exc)) from exc
        return configs[project_name]

    # Every entry reads the same project's ledger, and queuing writes no ledger
    # row, so the index decoded for the first entry answers the rest. Without
    # the region the index is rebuilt and decoded once per entry, which is the
    # dominant cost of a batch on a large history.
    with ledger.index_reuse():
        queue = queue_plan if plan else queue_batch
        arguments = (project, plan) if plan else (entries,)
        # A call naming a plan's whole width records that width on every request
        # it stores, and one naming a batch file records the batch. A whole-plan
        # call is that width by construction, so only the batch names it here.
        width_options = {} if plan else {"dispatch_width": "batch"}
        result = queue(
            *arguments,
            session=str(session or ""),
            config_for=config_for,
            repo_root=root,
            launch_kind=launch_kind,
            over_fence_reason=over_fence_reason,
            comment=comment,
            local=local,
            backend_name=backend,
            dry_run=dry_run,
            **width_options,
        )
    _emit_crew_result(result, pretty)


@crew.command(name="dispatch")
@click.option(
    "--batch",
    "batch_path",
    default=None,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help=(
        "Queue every entry of a JSON batch file in one call: each entry names "
        "its project, plan, section, node id and goal, and any other dispatch "
        "field it wants, including an over_fence_reason, a comment, local and "
        "a queue priority. Fields an entry omits are taken from its section, "
        "and an option given beside --batch applies to every entry that does "
        "not set it. Each entry is stored on its own, so a refused entry does "
        "not stop the rest. A coordinator writes the work it chose as one "
        "batch rather than one call per section."
    ),
)
@click.option("--project", required=False, help="Project owning the plan.")
@click.option("--plan", "plan_slug", default="", help="Plan slug the node serves.")
@click.option(
    "--plan-link",
    default="",
    metavar="SLUG",
    help=(
        "Name the plan whose product a brief implement- or test-role run "
        "changes. Required for such a dispatch unless --unplanned-reason is "
        "given, and recorded on the run so landing needs no flag of its own."
    ),
)
@click.option(
    "--unplanned-reason",
    default="",
    metavar="TEXT",
    help=(
        "State why a brief implement- or test-role run changes no plan. "
        "Required for such a dispatch unless --plan-link is given, and recorded "
        "on the run so landing needs no flag of its own."
    ),
)
@click.option(
    "--brief",
    "brief_path",
    default="",
    help=(
        "Path to a stored brief. Alone, it is the node's authority in place of "
        "a committed plan section. Beside --plan and --section it is the "
        "coordinator's instructions for that section, carried verbatim while "
        "the plan stays the authority and every plan gate still runs."
    ),
)
@click.option("--section", default="", help="Plan section the node implements.")
@click.option(
    "--after",
    "after_requests",
    multiple=True,
    metavar="REQUEST-ID",
    help="Wait for a queued request to land; repeat for each request.",
)
@click.option(
    "--waits-only-after",
    is_flag=True,
    help=(
        "Wait on the --after requests alone. The section's declared waits, "
        "the plan's depends_on and the section's gates are not inherited, so "
        "a node filed under a section is not parked behind the section's own "
        "upstream. Refused without at least one --after."
    ),
)
@click.option("--role", default="implement", show_default=True, help="Routing role.")
@click.option(
    "--backend",
    default="",
    help="Backend name resolved through flight config.",
)
@click.option(
    "--model",
    "model_name",
    default="",
    help=(
        "Model key, model id or alias within a lane; resolved through the "
        "catalogue and narrowed to --backend's lane when one is named. A "
        "model named without its version resolves to the latest version the "
        "lane implements."
    ),
)
@click.option(
    "--route",
    type=click.Choice(["picker", "deterministic"]),
    default=None,
    help="Override routing.picker with picker or deterministic routing.",
)
@click.option(
    "--comment",
    default="",
    help=(
        "Context passed verbatim to the picker. Beside --batch it applies to "
        "every entry that sets no comment of its own."
    ),
)
@click.option(
    "--due", default="", help="UTC ISO instant or duration until due, such as 4h."
)
@click.option("--urgency", default="", help="Reason this dispatch is time-sensitive.")
@click.option(
    "--priority",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    help=(
        "Points this request spends from the session's priority budget while "
        "it waits. Higher launches first, below a delivered review and any "
        "request past the ageing bound. Refused when the session's unlaunched "
        "points would exceed queue.priority_budget."
    ),
)
@click.option(
    "--assess",
    "assessments",
    multiple=True,
    metavar="KEY=VALUE",
    help=(
        "The coordinator's own reading of the node's difficulty, in a "
        "capability requirement key (reasoning, verification, risk, context, "
        "tool_autonomy) and one of that key's accepted values; repeat for each. "
        "Rendered beside the section's declared capability, which stands."
    ),
)
@click.option(
    "--spec-level",
    type=click.Choice(["exact", "guided", "open"]),
    default=None,
    help="Declared specification ownership level; omitted means undeclared.",
)
@click.option(
    "--negative-control",
    "negative_control",
    default="",
    help=(
        "The mutation this node's checks must fail against, declared when a "
        "write path is a test file or, for a node with no write paths, when "
        "its done-when names one; `none: <reason>` for a check that admits no "
        "applicable mutation."
    ),
)
@click.option("--node", "node_id", default="", help="Stable node id.")
@click.option("--goal", default="", help="The one deliverable this node produces.")
@click.option("--done-when", default="", help="The measure that emits evidence.")
@click.option(
    "--write-path",
    "write_paths",
    multiple=True,
    help="Exclusive write path; repeat for each.",
)
@click.option(
    "--input",
    "inputs",
    multiple=True,
    metavar="PATH",
    help=(
        "A path the node reads to do its work, resolved against the dispatched "
        "repository; a dispatch naming an input the repository does not hold is "
        "refused with the path. Repeat for each."
    ),
)
@click.option(
    "--compares-with",
    "compares_with",
    default="",
    help=(
        "The measurement or reference the node's result is checked against, "
        "declared when its write paths match a model path the project declares; "
        "`none-exists: <search>` when no measurement exists."
    ),
)
@click.option(
    "--regenerate-path",
    "regenerate_paths",
    multiple=True,
    help=(
        "A write path whose contents are regenerated wholesale rather than "
        "read; claimed like any write path, but charged one fixed reference "
        "cost rather than its file size. Repeat for each."
    ),
)
@click.option(
    "--anchor-path",
    "anchor_paths",
    multiple=True,
    metavar="PATH",
    help=(
        "A repository path the brief names as an anchor whose contents are not "
        "loaded, so it enters the context estimate at nothing rather than at a "
        "reference cost. Recorded on the run so a reader sees the worker was "
        "briefed about a file it was not given. Refused when the same path is a "
        "write path. Repeat for each."
    ),
)
@click.option(
    "--image",
    "image_paths",
    multiple=True,
    metavar="PATH",
    help=(
        "Figure handed to the worker's harness on the command line; repeat for "
        "each. A lane whose dialect carries no image flag refuses the run by name."
    ),
)
@click.option(
    "--mcp-set",
    "mcp_set",
    default="",
    metavar="NAME",
    help=(
        "The MCP set this node's worker connects to, named by the plan section "
        "or the brief. The flight declares each set under `mcp_sets` as a list "
        "of servers; a name the flight does not declare refuses the dispatch. "
        "Omitted, the node gets the flight's `worker_mcp_servers` list, or no "
        "server at all."
    ),
)
@click.option(
    "--peer",
    "peers",
    multiple=True,
    metavar="NAME=PATHS",
    help="Concurrent node and its paths, for the shared-file check.",
)
@click.option(
    "--requires-decision",
    "required_decisions",
    multiple=True,
    help="Decision key this node needs locked first.",
)
@click.option(
    "--locked-decision",
    "locked_decisions",
    multiple=True,
    help="Decision key already locked in the plan.",
)
@click.option("--time-budget", default="", help="Wall-clock allowance, e.g. 25m.")
@click.option(
    "--over-fence",
    "over_fence_reason",
    default="",
    metavar="REASON",
    help=(
        "Why this node's time budget needs more wall clock than the resolved "
        "fence allows, e.g. a measured gate the fence predates. Recorded on "
        "the node and its run record beside the over-fence note. Beside "
        "--batch it applies to every entry that sets no reason of its own."
    ),
)
@click.option(
    "--estimated-hours",
    type=click.FloatRange(min=0.0, min_open=True),
    default=None,
    help="Neutral worker-hours for this node; otherwise the plan estimate is labelled as fallback.",
)
@click.option("--manifest", default="", help="Manifest path the worker must write.")
@click.option(
    "--member",
    default="",
    help="Roster member to run this node, reusing its long-lived session.",
)
@click.option("--session", required=True, help="Opaque session id grouping worktrees.")
@click.option(
    "--wave",
    default="",
    help="Open wave id override; otherwise joins this session's open wave.",
)
@click.option("--base", default="HEAD", show_default=True, help="Worktree base ref.")
@click.option(
    "--repo",
    default=None,
    type=click.Path(path_type=Path),
    help="Repository root (default: the project's registered mount).",
)
@click.option(
    "--checkout-path",
    default=None,
    type=click.Path(path_type=Path),
    help="Repo root to read the project flight layer from.",
)
@click.option(
    "--set",
    "overrides",
    multiple=True,
    metavar="KEY=VALUE",
    help=(
        "Override one flight key after file layers. For routed effort, "
        "roles.<role>.by_spec_level.<level>.effort overlays "
        "backends.<name>.effort. A path naming a backend or role no config "
        "layer defines is refused."
    ),
)
@click.option(
    "--allow-execution-mismatch",
    is_flag=True,
    help=(
        "Dispatch despite an execution measure routed to a role declaring it "
        "cannot execute; the exception is recorded on the run."
    ),
)
@click.option(
    "--allow-orchestrator-lane",
    "orchestrator_lane_reason",
    default=None,
    metavar="REASON",
    help=(
        "Deliberately dispatch to a lane serving orchestrators and record REASON "
        "on the run and ledger row. Background work there spends orchestrator "
        "capacity; saturation stops every session."
    ),
)
@click.option(
    "--allow-unreconciled-runs",
    is_flag=True,
    help=(
        "Dispatch despite terminal run pointers older than the configured grace; "
        "the waived backlog is recorded on the new run."
    ),
)
@click.option(
    "--no-watch",
    is_flag=True,
    help=(
        "Dispatch without a live project watcher and record the explicit waiver "
        "on the run."
    ),
)
@click.option(
    "--allow-unreviewed-plan",
    is_flag=True,
    help=(
        "Dispatch a build against a plan carrying no answered review; the waived "
        "plan is recorded on the new run."
    ),
)
@click.option(
    "--local",
    is_flag=True,
    help=(
        "Route through the backend named by the resolved local_backend key. "
        "Beside --batch it applies to every entry that does not choose its lane."
    ),
)
@click.option(
    "--repairs",
    "repairs",
    default="",
    help=(
        "Run id this dispatch repairs; must be a promoted run in the project's "
        "ledger. Its plan movement carries forward, so promotion needs no "
        "--no-impl-change."
    ),
)
@click.option(
    "--accept-directory-claim",
    "accept_directory_claim",
    is_flag=True,
    help=(
        "Proceed when a declared write path is a directory overlapping a live "
        "run's claim, recording the exception instead of refusing."
    ),
)
@click.option(
    "--no-fence",
    "no_fence_reason",
    default="",
    help=(
        "Launch the worker without the filesystem fence and record REASON on "
        "the run and its ledger row. This is the only way through when bwrap "
        "is absent or a user namespace cannot be created."
    ),
)
@click.option(
    "--pair-backend",
    "pair_backend",
    default="",
    help=(
        "--pair-backend spawns a paired dispatch: the node is dispatched twice "
        "from one base, a primary arm routed as any dispatch is and a shadow arm "
        "on BACKEND, with each arm fenced from the other's records and worktree."
    ),
)
@click.option(
    "--measure-only",
    "measure_only",
    default="",
    metavar="REASON",
    help=(
        "Dispatch this node as a measurement run: it builds and gates exactly "
        "as an implement run does and is then never reviewed, merged or "
        "landed, so an already-landed section can be replayed for comparison. "
        "REASON says why the replay is worth the work and is recorded on the "
        "run. A section declared done is dispatchable only with this flag."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Validate and resolve only: no worktree, no process, no record. Beside "
        "--batch it judges every entry and prints one row for each, writing no "
        "pointer and no run directory. A green preview is a true statement "
        "standing in for the one the caller is asking, so ask of any check "
        "added here: what would make this field wrong while it still printed "
        "the same value?"
    ),
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
@_holds_stdout_for_one_document
def crew_dispatch(
    batch_path,
    project,
    plan_slug,
    plan_link,
    unplanned_reason,
    brief_path,
    section,
    after_requests,
    waits_only_after,
    role,
    backend,
    model_name,
    route,
    comment,
    due,
    urgency,
    priority,
    assessments,
    spec_level,
    negative_control,
    node_id,
    goal,
    done_when,
    write_paths,
    inputs,
    compares_with,
    regenerate_paths,
    anchor_paths,
    image_paths,
    mcp_set,
    peers,
    required_decisions,
    locked_decisions,
    time_budget,
    over_fence_reason,
    estimated_hours,
    manifest,
    member,
    session,
    wave,
    base,
    repo,
    checkout_path,
    overrides,
    allow_execution_mismatch,
    orchestrator_lane_reason,
    allow_unreconciled_runs,
    no_watch,
    allow_unreviewed_plan,
    local,
    repairs,
    accept_directory_claim,
    no_fence_reason,
    pair_backend,
    measure_only,
    dry_run,
    pretty,
):
    """Launch a node whose contract, routing, budget, watcher, and scope allow it.

    Do not dispatch background work to an orchestrator lane: it runs the
    orchestrators; background work there costs orchestrator capacity, and
    saturating it stops every session rather than one node.

    One instruction covers every backend. Which harness runs, at what model,
    effort and sandbox tier, is resolved from flight config — so this command
    names none of them, and the caller branches only on the returned
    ``launch`` kind.
    """
    crew_module, flight_module = _crew_modules()
    if waits_only_after and not after_requests:
        # Refused before anything is read or written, so the flag can never
        # make a request wait on nothing by accident: a request waiting only
        # on refs it does not name waits on nothing at all.
        raise click.UsageError(
            "--waits-only-after needs at least one --after request; without "
            "one the request waits on nothing"
        )
    if batch_path:
        # A command-level option beside --batch applies to every entry that
        # does not set it, and --dry-run validates every entry without storing
        # any of them.
        _queue_dispatch_batch(
            batch_path,
            session=session,
            repo=repo,
            checkout_path=checkout_path,
            overrides=overrides,
            launch_kind="cli",
            pretty=pretty,
            over_fence_reason=over_fence_reason,
            comment=comment,
            local=local,
            backend=backend,
            dry_run=dry_run,
        )
        return
    if not project:
        raise click.UsageError(
            "--project is required unless --batch names the work to queue"
        )
    # A plan without a section on a request that names no node queues every
    # section of it. A request that names a node is that one node, so it keeps
    # its own path: reading it as the whole plan would discard the node it
    # names, and a dry run of it would be refused as if the node were absent.
    if plan_slug and not section and not brief_path and not node_id:
        # The whole-plan form takes the same command-level options as a batch
        # file, and a dry run judges every section without storing any of them.
        _queue_dispatch_batch(
            None,
            project=project,
            plan=plan_slug,
            session=session,
            repo=repo,
            checkout_path=checkout_path,
            overrides=overrides,
            launch_kind="cli",
            pretty=pretty,
            over_fence_reason=over_fence_reason,
            comment=comment,
            local=local,
            backend=backend,
            dry_run=dry_run,
        )
        return
    if not node_id:
        raise click.UsageError("--node is required unless --batch names the work")
    from reckon.crew.dispatch import (
        LaneHeld,
        LanePaused,
        QueueFull,
        TmpHeadroomError,
        resolve_dispatch_route,
    )
    from reckon.crew.node import PlanReviewMissingError, brief_plan_owner_finding

    base_config = None
    try:
        from reckon.crew.dispatch_picker import (
            parse_dispatch_due,
            parse_orchestrator_assessments,
        )

        try:
            orchestrator_assessment = parse_orchestrator_assessments(assessments)
            due = parse_dispatch_due(due)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if overrides:
            base_config = _layer_flight_config(flight_module, project, checkout_path)
            _require_configured_override_paths(flight_module, overrides, base_config)
        config = _dispatch_resolved_flight(
            flight_module, project, checkout_path, overrides
        )
        # A combined lane-and-model name is refused before any route is chosen,
        # so a caller reaching for the retired ``<lane>-<model>`` spelling is
        # told the lane and the --model key that replace it rather than having a
        # lane of that name invented for the run.
        _refuse_a_combined_lane_model_backend(backend)
        if model_name:
            # A model named on the command line narrows to the backend that
            # serves it, exactly as naming that backend would; the refusal for
            # an ambiguous or unknown name rides the same channel every other
            # request error does.
            backend, model_lane, model_key = _model_narrowed_backend(
                config, model_name, backend, local=local
            )
            config = flight_module.select_lane_model(
                config, backend, model_lane, model_key
            )
    except click.ClickException as exc:
        if not dry_run:
            raise
        # A resolution the prompt layer cannot join — a leaf key the schema
        # refuses as well as a name no layer defines — is a request error, and
        # a dry run answers every request error on its JSON channel so a
        # caller that decodes stdout reads the refusal rather than nothing.
        _emit_dry_run_request_error(pretty, str(exc))
        raise click.exceptions.Exit(1) from exc
    flight_backend_override = _flight_default_backend_override(
        flight_module, config, overrides
    )
    # A lane named on the command line is itself a routing instruction: the
    # dispatch must run on that backend, so the picker has nothing to select.
    # When no --route was given the lane implies deterministic routing and the
    # named lane stands; only an explicit --route picker is a contradiction.
    named_lane = bool(backend or local or flight_backend_override)
    if route is None and named_lane:
        route = "deterministic"
    effective_route = resolve_dispatch_route(config, route)
    if effective_route == "picker" and (backend or local or model_name):
        raise click.UsageError(
            "picker routing cannot be combined with --backend or --local, and "
            "a --model names the lane the same way; use --route deterministic "
            "to override routing.picker"
        )
    if local:
        try:
            config = flight_module.select_local_backend(config)
        except flight_module.FlightConfigError as exc:
            from reckon.crew.refusals import format_refusal

            detail = format_refusal("D03", str(exc))
            if dry_run:
                # The local selection is what failed, so the echo reports what
                # the layers and the prompt alone resolved: a caller can still
                # tell a --set override that resolved from one that never
                # applied on this refusal.
                _emit_dry_run_request_error(
                    pretty,
                    detail,
                    _dispatch_override_resolution(
                        flight_module, overrides, config, base_config, local=False
                    ),
                )
            else:
                _emit(
                    {"ok": False, "error": "request-error", "detail": detail},
                    pretty,
                )
            raise click.exceptions.Exit(1) from exc

    node = crew_module.TaskNode(
        id=node_id,
        goal=goal,
        plan=plan_slug,
        section=section,
        after=list(after_requests),
        waits_only_after=waits_only_after,
        brief=str(brief_path) if brief_path else "",
        role=role,
        spec_level=spec_level or "",
        negative_control=negative_control or "",
        mcp_set=mcp_set or "",
        done_when=done_when,
        write_paths=list(write_paths),
        inputs=list(inputs),
        compares_with=compares_with or "",
        regenerate_paths=list(regenerate_paths),
        anchor_paths=list(anchor_paths),
        time_budget=time_budget,
        over_fence_reason=over_fence_reason,
        estimated_hours=estimated_hours,
        manifest_path=manifest,
        requires_decisions=list(required_decisions),
        peer_scopes=_peer_scopes(peers),
        images=list(image_paths),
    )

    override_resolution: dict = {}
    if dry_run:
        try:
            override_resolution = _dispatch_override_resolution(
                flight_module, overrides, config, base_config, local=local
            )
        except click.ClickException as exc:
            # A --set path the configuration does not know is a request error
            # on the same channel every other dry-run refusal answers on, so a
            # caller keying on ``error`` reads a refusal rather than a preview.
            _emit_dry_run_request_error(pretty, str(exc))
            raise click.exceptions.Exit(1) from exc

    from reckon.crew.dispatch import _dispatch_fleet_gate

    fleet_gate = _dispatch_fleet_gate()
    if fleet_gate["state"] in {"paused", "unreadable"}:
        held = {
            "ok": False,
            "error": "lane-paused",
            "detail": _lane_paused_detail(fleet_gate),
            "reason": fleet_gate.get("reason"),
            "lane_gate": fleet_gate,
        }
        if dry_run:
            held = _with_resolved_overrides(
                {**held, "dry_run": True}, override_resolution
            )
        _emit(held, pretty)
        raise click.exceptions.Exit(75)

    # The picker's own filter reads only cached observations, so a model the
    # account does not serve stays eligible for it when no probe has been
    # recorded. Ask the picker once here, then apply the same deterministic
    # availability probe to whichever backend it resolves — a routed backend, a
    # fallback to the default, or the default the refusal falls through to — so
    # the picker route can never send a dispatch to a backend the deterministic
    # route would have refused.
    # Resolve the named repository once, before any route or worktree exists,
    # so a --repo belonging to another project is refused naming both projects
    # on every route rather than raising as a traceback on the picker route.
    _refuse_a_foreign_repository(crew_module, project, repo, pretty)

    # A lane named with no model lets Jev choose the model inside it. The lane's
    # own models are offered, the one the pick names is applied to the
    # configuration here — where the availability probe and the resolution both
    # read it — and the ask is carried onto the run as its picker selection. A
    # --model, a --local, a paired arm, and a lane declaring no choice ask
    # nothing and resolve exactly as before.
    named_lane_selection: dict[str, Any] | None = None
    if backend and not local and not model_name and not pair_backend:
        from reckon.crew.dispatch import resolve_project_repository
        from reckon.crew.dispatch_picker import (
            build_picker_inputs,
            lane_model_selection,
            lane_names_a_choice,
            resolve_picker_authority,
        )

        if lane_names_a_choice(config, backend):
            lane_repo = resolve_project_repository(project, repo)
            (
                lane_records,
                lane_verdicts,
                lane_budget,
                lane_input_errors,
            ) = build_picker_inputs(project, config, lane_repo, session=session)
            lane_authority, lane_authority_error = resolve_picker_authority(
                project, lane_repo
            )
            config, named_lane_selection = lane_model_selection(
                node=node,
                config=config,
                backend=backend,
                project=project,
                repo=lane_repo,
                session=session,
                comment=comment,
                records=lane_records,
                verdict_inputs=lane_verdicts,
                budget_snapshot=lane_budget,
                input_errors=lane_input_errors,
                authority=lane_authority,
                authority_error=lane_authority_error,
                orchestrator_assessment=orchestrator_assessment,
                due=due,
                urgency=urgency,
            )

    picker_selection = None
    if effective_route == "picker":
        from reckon.crew.dispatch import (
            build_picker_inputs,
            dispatch_picker_selection,
            resolve_project_repository,
        )
        from reckon.crew.dispatch_picker import resolve_picker_authority

        # The ledger rows, the verdict inputs and the budget snapshot are read
        # here, outside the picker's own latency bound, so the picker thread
        # spends its time picking rather than re-reading what the caller needs.
        # A failed build is recorded and handed on rather than raised, so the
        # picker falls back with the failure named instead of the dispatch
        # aborting before it is consulted.
        picker_repo = resolve_project_repository(project, repo)
        (
            picker_records,
            picker_verdict_inputs,
            picker_budget,
            picker_input_errors,
        ) = build_picker_inputs(project, config, picker_repo, session=session)
        # The dry-run preview holds no dispatcher-resolved authority, so it
        # resolves the same one and passes it, reporting a resolution failure
        # on the pick rather than leaving the granted fragment silently charged.
        picker_authority, picker_authority_error = resolve_picker_authority(
            project, picker_repo
        )
        picker_selection = dispatch_picker_selection(
            node=node,
            config=config,
            project=project,
            repo=picker_repo,
            session=session,
            comment=comment,
            records=picker_records,
            verdict_inputs=picker_verdict_inputs,
            budget_snapshot=picker_budget,
            input_errors=picker_input_errors,
            authority=picker_authority,
            authority_error=picker_authority_error,
            orchestrator_assessment=orchestrator_assessment,
            due=due,
            urgency=urgency,
        )

    if named_lane_selection is not None:
        # The in-lane ask reaches the run exactly where a picker route's answer
        # does, so the record's picker selection carries the lane's choice.
        picker_selection = named_lane_selection

    availability_refusal = _model_availability_refusal(
        crew_module,
        flight_module,
        config,
        node,
        picker_selection=picker_selection if effective_route == "picker" else None,
    )
    if availability_refusal is not None:
        from reckon.crew.refusals import format_refusal

        refusal = {
            "ok": False,
            "error": "competence-refusal",
            "detail": format_refusal("D04", str(availability_refusal["reason"])),
            "competence": availability_refusal,
        }
        if picker_selection is not None:
            # The picker answer that led to the refusal rides on the payload,
            # so a caller reads which backend the picker resolved and why.
            refusal["picker_selection"] = picker_selection
        if dry_run:
            # A dry-run refusal document, so it carries the same dry_run
            # marker and --set echo every other refusal the preview emits
            # does, and a caller can tell an override that resolved from one
            # that never applied on this refusal too.
            refusal["dry_run"] = True
            refusal = _with_resolved_overrides(refusal, override_resolution)
        _emit(refusal, pretty)
        raise click.exceptions.Exit(5)

    brief_owner_finding = brief_plan_owner_finding(
        node, plan_link=plan_link, unplanned_reason=unplanned_reason
    )
    if brief_owner_finding is not None:
        # Asked here, above the pair split, so a paired dispatch, the live call
        # and the preview all reach the same refusal before any of them
        # resolves a request. The two flags are the landing discharge's own, so
        # a coordinator answering this refusal at dispatch is answering the one
        # it would otherwise meet after the work is done.
        validation = crew_module.NodeValidation(
            ok=False, findings=[brief_owner_finding]
        )
        detail = _validation_detail(validation)
        refusal = {
            "ok": False,
            "error": "contract-validation" if dry_run else "not-dispatchable",
            "detail": detail,
            **validation.as_dict(),
        }
        if dry_run:
            refusal["dry_run"] = True
            refusal = _with_resolved_overrides(refusal, override_resolution)
        _emit(refusal, pretty)
        if not dry_run:
            click.echo(f"Error: {detail}", err=True)
        raise click.exceptions.Exit(2)

    if pair_backend:
        # A paired dispatch is one request resolving into two arms, so it never
        # reaches the single-node dry-run or launch below: the pair reports both
        # arms' resolutions itself, and its arms are launched together from the
        # base so neither can land before the other has started.
        from reckon.crew.dispatch import dispatch_pair

        pair_options = {
            **json.loads(json.dumps(click.get_current_context().params, default=str)),
            "orchestrator_assessment": dict(orchestrator_assessment),
            "due": due,
            "urgency": urgency or None,
        }
        pair_kwargs = {
            "node": node,
            "project": project,
            "repo": repo,
            "config": config,
            "session": session,
            "pair_backend": pair_backend,
            "base": base,
            "locked_decisions": locked_decisions,
            "peer_scopes": node.peer_scopes,
            "member": member,
            "execution_override": allow_execution_mismatch,
            "orchestrator_lane_reason": orchestrator_lane_reason,
            "unreviewed_plan_override": allow_unreviewed_plan,
            "unreconciled_override": allow_unreconciled_runs,
            "wave": wave,
            "watch_required": True,
            "watch_override": no_watch,
            "local": local,
            "backend_override": backend,
            "default_backend_override": flight_backend_override,
            "repairs": repairs,
            "accept_directory_claim": accept_directory_claim,
            "no_fence_reason": no_fence_reason,
            "route": route,
            "comment": comment,
            "picker_selection": picker_selection,
            "dispatch_options": pair_options,
        }
        if dry_run:
            try:
                payload = dispatch_pair(dry_run=True, **pair_kwargs)
            except crew_module.CrewError as exc:
                _emit_dry_run_request_error(pretty, str(exc), override_resolution)
                raise click.exceptions.Exit(1) from exc
            _emit_crew_result(
                _with_resolved_overrides(
                    {"dry_run": True, **payload}, override_resolution
                ),
                pretty,
            )
            raise click.exceptions.Exit(0)
        try:
            pair_record = dispatch_pair(dry_run=False, **pair_kwargs)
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
        except crew_module.CrewError as exc:
            _emit(
                {"ok": False, "error": "dispatch-refused", "detail": str(exc)}, pretty
            )
            click.echo(f"Error: {exc}", err=True)
            raise click.exceptions.Exit(1) from exc
        _emit_crew_result(pair_record, pretty)
        raise click.exceptions.Exit(0)

    held_picker_selection: dict[str, Any] | None = None
    if dry_run:
        # A hold that offered the local lane is continued there by the launch,
        # so the preview continues it too: without this step the preview answers
        # a budget hold for a node the launch dispatches.
        from reckon.crew.dispatch_plan import continue_hold_on_its_offered_local_lane

        picker_selection, held_picker_selection = (
            continue_hold_on_its_offered_local_lane(
                picker_selection=picker_selection,
                config=config,
                route=route,
                due=due,
                urgency=urgency,
            )
        )
        if held_picker_selection is not None:
            local = True
        try:
            # The launch resolves the project's registered mount before it hands
            # the repository to plan_dispatch, and the preview must reach the
            # same verdict. Passing the caller's ``None`` through skipped the
            # write-path authority block, whose fence is guarded by a repository
            # being present, so the preview answered ok for a path the launch
            # refuses. Resolve it here, on the same rule the launch uses.
            from reckon.crew.dispatch import resolve_project_repository

            repo = resolve_project_repository(project, repo)
            # The launch refuses a dispatch of an already-declared-done
            # section without the measurement flag before it claims anything,
            # and the preview asks the same question of the same helper: a
            # green preview standing in for a refused dispatch is the one
            # answer a caller never expects from --dry-run.
            from reckon.crew.dispatching.preparation import (
                _measurement_flag_refusal as measurement_flag_refusal,
            )

            measurement_refusal = measurement_flag_refusal(
                project,
                str(node.plan or ""),
                str(node.section or ""),
                repo=repo,
                measure_only=str(measure_only or "").strip(),
            )
            if measurement_refusal:
                _emit(
                    _with_resolved_overrides(
                        {
                            "ok": False,
                            "dry_run": True,
                            "error": "measurement-flag-required",
                            "detail": measurement_refusal,
                        },
                        override_resolution,
                    ),
                    pretty,
                )
                raise click.exceptions.Exit(2)
            resolution = crew_module.plan_dispatch(
                node=node,
                config=config,
                locked_decisions=locked_decisions,
                peer_scopes=node.peer_scopes,
                project=project,
                repo=repo,
                base=base,
                execution_override=allow_execution_mismatch,
                orchestrator_lane_reason=orchestrator_lane_reason,
                report_live_conflicts=True,
                local=local,
                backend_override=backend,
                default_backend_override=flight_backend_override,
                member=member,
                allow_unreviewed_plan=allow_unreviewed_plan,
                queue_review_owed=True,
                session=session,
                watch_required=True,
                watch_override=no_watch,
                repairs=repairs,
                accept_directory_claim=accept_directory_claim,
                route=route,
                picker_selection=picker_selection,
            )
        except LanePaused as exc:
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "dry_run": True,
                        "error": "lane-paused",
                        "detail": _lane_paused_detail(exc.gate),
                        "reason": exc.gate.get("reason"),
                        "lane_gate": exc.gate,
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(75) from exc
        except crew_module.BudgetHold as exc:
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "dry_run": True,
                        "error": "budget-hold",
                        "detail": str(exc),
                        "hold": exc.verdict,
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(3) from exc
        except crew_module.PlanVisibilityError as exc:
            _emit(
                _with_resolved_overrides(
                    {"ok": False, "error": "plan-unavailable", "detail": str(exc)},
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(4) from exc
        except PlanReviewMissingError as exc:
            # The plan is readable but unreviewed: one refusal class, one error
            # key, on both the validating and the launching path, so an operator
            # diagnosing with --dry-run is pointed at the composed review rather
            # than at mounts.
            _emit(
                _with_resolved_overrides(
                    {"ok": False, "error": "plan-review-missing", "detail": str(exc)},
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(4) from exc
        except crew_module.CompetenceLimit as exc:
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "error": "competence-refusal",
                        "detail": str(exc),
                        "competence": exc.verdict,
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(5) from exc
        except crew_module.WatcherRequired as exc:
            # The same refusal class, error key and exit code the launching path
            # carries, so a validating caller reaches the admission judgement a
            # real dispatch reaches rather than a generic dispatch refusal.
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "dry_run": True,
                        "error": "watcher-required",
                        "detail": str(exc),
                        "watch": exc.watch,
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(8) from exc
        except TmpHeadroomError as exc:
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "dry_run": True,
                        "error": "tmp-headroom-refusal",
                        "detail": str(exc),
                        "free_bytes": exc.free_bytes,
                        "floor_bytes": exc.floor_bytes,
                        "reclaimable_by_owner": exc.owners,
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(75) from exc
        except crew_module.CrewError as exc:
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "dry_run": True,
                        "error": "dispatch-refused",
                        "detail": str(exc),
                    },
                    override_resolution,
                ),
                pretty,
            )
            click.echo(f"Error: {exc}", err=True)
            raise click.exceptions.Exit(1) from exc
        if resolution.competence and not resolution.competence["allowed"]:
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "dry_run": True,
                        "error": "competence-refusal",
                        "detail": str(
                            resolution.competence.get("reason")
                            or "the node exceeds the competence horizon"
                        ),
                        "competence": resolution.competence,
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(5)
        if not resolution.validation.ok:
            # A refused contract still answers on the channel every other
            # refusal uses: a caller keying on ``error`` otherwise reads a
            # failed validation as a dispatch that would proceed, which is the
            # reading the skill's "every refusal carries error and detail"
            # promise exists to prevent. The findings stay under ``validation``
            # for a caller that wants them structured.
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "dry_run": True,
                        "error": "contract-validation",
                        "detail": _validation_detail(resolution.validation),
                        **resolution.as_dict(),
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(2)
        if resolution.plan_review_hold is not None:
            from reckon.crew.queue_admission import PLAN_REVIEW_HELD_REASON

            _emit_crew_result(
                _with_resolved_overrides(
                    {
                        **resolution.as_dict(),
                        "dry_run": True,
                        "would_queue": True,
                        "phase": "held",
                        "reason": PLAN_REVIEW_HELD_REASON,
                        "detail": resolution.plan_review_hold,
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(0)
        admission = resolution.admission or {}
        if admission.get("state") == "refused":
            _emit(
                _with_resolved_overrides(
                    {
                        "dry_run": True,
                        **resolution.as_dict(),
                        "ok": False,
                        "error": "scope-conflict",
                        "detail": admission["detail"],
                        "run_id": None,
                        "conflicting_run_id": admission["conflicting_run_id"],
                        "conflicting_node_id": admission["conflicting_node_id"],
                        "candidate_path": admission["candidate_path"],
                        "claimed_path": admission["claimed_path"],
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(7)
        lane_gate = resolution.lane_gate or {}
        if lane_gate.get("state") in {"paused", "unreadable"}:
            # The dry run is the same decision as the launch, so a gate that
            # would hold the launch holds the preview: the caller reaches the
            # temporary failure a real dispatch would exit on rather than a
            # validation that reads as a go-ahead.
            _emit(
                _with_resolved_overrides(
                    {
                        "ok": False,
                        "dry_run": True,
                        "error": "lane-paused",
                        "detail": _lane_paused_detail(lane_gate),
                        "reason": lane_gate.get("reason"),
                        "lane_gate": lane_gate,
                    },
                    override_resolution,
                ),
                pretty,
            )
            raise click.exceptions.Exit(75)
        payload = {"dry_run": True, **resolution.as_dict()}
        if held_picker_selection is not None:
            # The preview reports the picker's own answer beside the lane the
            # request was continued on, exactly as the run record keeps it, so
            # the two read as one decision rather than as a hold that vanished.
            from reckon.crew.dispatch import _overridden_hold_route_mode

            payload["picker_selection"] = held_picker_selection
            payload["route_mode"] = _overridden_hold_route_mode()
        _emit_crew_result(
            _with_resolved_overrides(payload, override_resolution), pretty
        )
        raise click.exceptions.Exit(0)

    try:
        record = crew_module.dispatch(
            node=node,
            project=project,
            repo=repo,
            config=config,
            session=session,
            wave=wave,
            base=base,
            locked_decisions=locked_decisions,
            peer_scopes=node.peer_scopes,
            member=member,
            execution_override=allow_execution_mismatch,
            orchestrator_lane_reason=orchestrator_lane_reason,
            unreconciled_override=allow_unreconciled_runs,
            unreviewed_plan_override=allow_unreviewed_plan,
            watch_required=True,
            watch_override=no_watch,
            local=local,
            backend_override=backend,
            default_backend_override=flight_backend_override,
            repairs=repairs,
            accept_directory_claim=accept_directory_claim,
            no_fence_reason=no_fence_reason,
            route=route,
            comment=comment,
            picker_selection=picker_selection,
            dispatch_options={
                **json.loads(
                    json.dumps(click.get_current_context().params, default=str)
                ),
                "orchestrator_assessment": dict(orchestrator_assessment),
                "due": due,
                "urgency": urgency or None,
            },
        )
    except crew_module.PlanVisibilityError as exc:
        _emit(
            {"ok": False, "error": "plan-unavailable", "detail": str(exc)},
            pretty,
        )
        raise click.exceptions.Exit(4) from exc
    except PlanReviewMissingError as exc:
        # The plan is readable but unreviewed: a refusal the caller resolves by
        # dispatching the composed review, so it carries its own error key on
        # this path exactly as it does on the dry run, and rides the
        # plan-unavailable exit code rather than the generic dispatch refusal.
        _emit(
            {"ok": False, "error": "plan-review-missing", "detail": str(exc)},
            pretty,
        )
        raise click.exceptions.Exit(4) from exc
    except crew_module.BudgetHold as exc:
        # Held, not failed: nothing was created and the node is still ready, so
        # this exits on its own code rather than as an error the caller would
        # otherwise answer by reshaping work that is fine.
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
    except QueueFull as exc:
        # A refusal, not a hold: the session is already holding its share of
        # queued runs and nothing was written, so it exits on the temporary-
        # failure code and the payload names the session's count and its cap.
        _emit(
            {
                "ok": False,
                "error": "queue-full",
                "detail": str(exc),
                "queued": exc.held,
                "cap": exc.cap,
                "session": exc.session,
            },
            pretty,
        )
        raise click.exceptions.Exit(75) from exc
    except LaneHeld as exc:
        # The lane's router grants the session no slot. The lane's own gate is
        # the hold's reason when it queued nothing; otherwise the queued record
        # carries the reason beside the lane that stored it.
        held = getattr(exc, "queued", None)
        raise click.exceptions.Exit(
            _emit_held_result(
                held,
                reason=held.get("reason") if held else exc.gate.get("reason"),
                lane_gate=exc.gate,
                noun="node",
                pretty=pretty,
            )
        ) from exc
    except LanePaused as exc:
        # A hold that carried no queued record at all: the gate itself is the
        # whole answer.
        raise click.exceptions.Exit(
            _emit_held_result(
                None,
                reason=exc.gate.get("reason"),
                lane_gate=exc.gate,
                noun="node",
                pretty=pretty,
            )
        ) from exc
    except crew_module.CompetenceLimit as exc:
        _emit(
            {
                "ok": False,
                "error": "competence-refusal",
                "detail": str(exc),
                "competence": exc.verdict,
            },
            pretty,
        )
        raise click.exceptions.Exit(5) from exc
    except crew_module.UnreconciledRuns as exc:
        _emit(
            {
                "ok": False,
                "error": "unreconciled-runs",
                "detail": str(exc),
                "runs": exc.runs,
                "peer_runs": getattr(exc, "peer_runs", []),
            },
            pretty,
        )
        raise click.exceptions.Exit(6) from exc
    except crew_module.ScopeConflict as exc:
        # The refused call's own run id is not on the refusal: it is minted
        # inside the dispatch and released with the claim, so reporting it here
        # would name a run that does not exist. The live run holding the path is
        # the claim's own, and is named as such.
        _emit(
            {
                "ok": False,
                "error": "scope-conflict",
                "detail": str(exc),
                "run_id": None,
                "node": node_id,
                "conflicting_run_id": exc.run_id,
                "conflicting_node_id": exc.node_id,
                "candidate_path": exc.candidate_path,
                "claimed_path": exc.claimed_path,
            },
            pretty,
        )
        raise click.exceptions.Exit(7) from exc
    except crew_module.WatcherRequired as exc:
        _emit(
            {
                "ok": False,
                "error": "watcher-required",
                "detail": str(exc),
                "watch": exc.watch,
            },
            pretty,
        )
        raise click.exceptions.Exit(8) from exc
    except crew_module.MemberInFlight as exc:
        _emit(
            {
                "ok": False,
                "error": "member-in-flight",
                "detail": str(exc),
                "member": exc.member,
                "run_id": exc.run_id,
            },
            pretty,
        )
        raise click.exceptions.Exit(9) from exc
    except TmpHeadroomError as exc:
        _emit(
            {
                "ok": False,
                "error": "tmp-headroom-refusal",
                "detail": str(exc),
                "free_bytes": exc.free_bytes,
                "floor_bytes": exc.floor_bytes,
                "reclaimable_by_owner": exc.owners,
            },
            pretty,
        )
        raise click.exceptions.Exit(75) from exc
    except crew_module.CrewError as exc:
        if str(exc).startswith("node is not dispatchable"):
            _emit(
                {"ok": False, "error": "not-dispatchable", "detail": str(exc)}, pretty
            )
            raise click.exceptions.Exit(2) from exc
        # The caller reads stdout, so a refusal that writes only to stderr is
        # indistinguishable from a dispatch that produced nothing — and one
        # chained behind another in the same shell has the successor's status
        # to hide behind. Every refusal answers on the documented channel;
        # stderr keeps the sentence for whoever is reading a terminal.
        _emit({"ok": False, "error": "dispatch-refused", "detail": str(exc)}, pretty)
        click.echo(f"Error: {exc}", err=True)
        raise click.exceptions.Exit(1) from exc
    _emit_crew_result(record, pretty)


@crew.command(name="shadow")
@click.option("--run", "run_id", required=True, help="Committed primary run id.")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option(
    "--session", required=True, help="Dispatching session that owns this shadow."
)
@click.option(
    "--wave",
    default="",
    help="Open wave id override; otherwise joins this session's open wave.",
)
@click.option(
    "--backend",
    required=True,
    help="Candidate backend name resolved through flight config.",
)
@click.option(
    "--model",
    "model_name",
    default="",
    help=(
        "Model key, model id or alias within --backend's lane; resolved through "
        "the catalogue and narrowed to the backend that serves it."
    ),
)
@click.option(
    "--set",
    "overrides",
    multiple=True,
    metavar="KEY=VALUE",
    help="Flight override for this shadow; always wins over config layers.",
)
@click.option(
    "--member",
    default="",
    help="Roster member to run the shadow, reusing its model-matched session.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Validate and resolve only: no worktree, process or live pointer.",
)
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_shadow(
    run_id,
    session,
    wave,
    backend,
    model_name,
    overrides,
    member,
    dry_run,
    pretty,
    project=None,
):
    """Re-run a committed run at its original base as isolated evidence."""
    from reckon.crew.dispatch import shadow, shadow_source

    _accept_a_matching_project(run_id, project)
    crew_module, flight_module = _crew_modules()
    repo = _repo_root(None)
    try:
        source = shadow_source(run_id, repo=repo)
        node = source["node"]
        if model_name:
            # The model narrows to the backend serving it exactly as naming
            # that backend would, so the shadow runs the same configuration.
            base_config = _dispatch_resolved_flight(
                flight_module, source["project"], repo, overrides
            )
            backend = _model_narrowed_backend(
                base_config, model_name, backend, local=False
            )[0]
        routed_overrides = [*overrides, f"roles.{node.role}.backend={backend}"]
        if node.spec_level:
            routed_overrides.append(
                f"roles.{node.role}.by_spec_level.{node.spec_level}.backend={backend}"
            )
        config = _dispatch_resolved_flight(
            flight_module,
            source["project"],
            repo,
            routed_overrides,
        )
        configuration_fields = {
            "launch",
            "model",
            "effort",
            "sandbox",
            "time_budget",
        }
        applicable_prefixes = {
            f"backends.{backend}",
            f"roles.{node.role}",
        }
        if node.spec_level:
            applicable_prefixes.add(
                f"roles.{node.role}.by_spec_level.{node.spec_level}"
            )
        configuration_overrides = set()
        for pair in overrides:
            key, separator, _value = pair.partition("=")
            prefix, _dot, field = key.rpartition(".")
            if (
                separator
                and prefix in applicable_prefixes
                and field in configuration_fields
            ):
                configuration_overrides.add(field)
        record = shadow(
            run_id,
            candidate_backend=backend,
            config=config,
            repo=repo,
            session=session,
            wave=wave,
            member=member,
            configuration_overrides=configuration_overrides,
            dry_run=dry_run,
        )
    except crew_module.PlanVisibilityError as exc:
        _emit(
            {"ok": False, "error": "plan-unavailable", "detail": str(exc)},
            pretty,
        )
        raise click.exceptions.Exit(4) from exc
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
    except crew_module.CompetenceLimit as exc:
        _emit(
            {
                "ok": False,
                "error": "competence-refusal",
                "detail": str(exc),
                "competence": exc.verdict,
            },
            pretty,
        )
        raise click.exceptions.Exit(5) from exc
    except crew_module.UnreconciledRuns as exc:
        _emit(
            {
                "ok": False,
                "error": "unreconciled-runs",
                "detail": str(exc),
                "runs": exc.runs,
                "peer_runs": getattr(exc, "peer_runs", []),
            },
            pretty,
        )
        raise click.exceptions.Exit(6) from exc
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(record, pretty)


def _review_options(callback):
    """Attach the review verb's options, shared by the verb and its alias."""
    for decorator in (
        click.option("--project", required=True),
        click.option("--plan", "plan_slug", default=""),
        click.option(
            "--section",
            "review_sections",
            multiple=True,
            help=(
                "Plan section this review is scoped to (sN); repeatable. The "
                "review still reads the whole plan, traces the code of these "
                "sections only, and carries every earlier finding on them."
            ),
        ),
        click.option("--around", "around_plan", default=""),
        click.option("--path", "paths", multiple=True),
        click.option("--sprint", "sprint_id", default=""),
        click.option("--portfolio", "portfolio", is_flag=True),
        click.option("--session", default=""),
        click.option(
            "--priority",
            type=click.IntRange(min=0),
            default=0,
            show_default=True,
            help=(
                "Points this review spends from the session's priority budget "
                "to sort ahead of unraised work while it waits, below a "
                "delivered review and any request past the priority-0 ageing "
                "bound."
            ),
        ),
        click.option(
            "--rubric",
            type=click.Choice(["design", "content", "currency"]),
            default="design",
        ),
        click.option("--local", is_flag=True),
        click.option("--dry-run", is_flag=True),
        click.option("--pretty", is_flag=True),
        click.option("--answer", default=""),
        click.option(
            "--review-run",
            "review_run",
            default="",
            help=(
                "Review run whose finding --answer answers, when a plan carries "
                "more than one covering review."
            ),
        ),
        click.option("--acted", is_flag=True),
        click.option(
            "--note",
            default="",
            help=(
                "What an --acted fix changed, in one or two sentences; required "
                "with --acted."
            ),
        ),
        click.option(
            "--declined", default=None, help="Decline a finding with this reason."
        ),
        click.option(
            "--accept-edits",
            "accept_edits",
            default="",
            help=(
                "Record that the plan's edits since its newest review answer that "
                "review's findings, with this reason; the units those edits "
                "changed stay covered until a later edit changes them."
            ),
        ),
    ):
        callback = decorator(callback)
    return callback


@crew.command(name="review")
@_review_options
@_holds_stdout_for_one_document
def crew_review(
    project,
    plan_slug,
    around_plan,
    paths,
    sprint_id,
    portfolio,
    session,
    rubric,
    local,
    dry_run,
    pretty,
    answer,
    acted,
    declined,
    priority=0,
    review_run="",
    note="",
    accept_edits="",
    review_sections=(),
):
    """Review one plan's content, a code neighbourhood or a portfolio, or answer a finding.

    A plan subject reviews the plan's current content under the content or
    design rubric. A code subject — a plan named by ``--around`` or the paths
    named by ``--path`` — reviews that neighbourhood of production modules and
    the modules one import away. A portfolio subject — ``--portfolio`` for the
    project's non-shipped plans, ``--sprint <id>`` for one sprint's, or
    ``--plan <slug> --rubric currency`` for a single plan — composes one
    disposition per plan in scope. An answer is written to the newest stored
    review that raised the finding, acted on or declined with a reason. An
    accepted edit is recorded on the newest stored review, which covers the
    units the plan's edits changed until a later edit changes them again.
    ``--section`` scopes a plan review to the sections named.
    """
    _run_review(
        project,
        plan_slug,
        around_plan,
        paths,
        session,
        rubric,
        local,
        dry_run=dry_run,
        pretty=pretty,
        answer=answer,
        acted=acted,
        declined=declined,
        review_run=review_run,
        sprint_id=sprint_id,
        portfolio=portfolio,
        note=note,
        accept_edits=accept_edits,
        review_sections=review_sections,
        priority=priority,
    )


def _run_review(
    project,
    plan_slug,
    around_plan,
    paths,
    session,
    rubric,
    local,
    *,
    dry_run,
    pretty,
    answer,
    acted,
    declined,
    review_run="",
    sprint_id="",
    portfolio=False,
    note="",
    accept_edits="",
    review_sections=(),
    priority=0,
):
    """Compose and dispatch one review, or answer a plan finding.

    The body of the ``review`` verb: it resolves the subject, refuses a
    contradictory command and composes the brief one way.
    """
    from reckon.crew import plan_review, recovery
    from reckon.crew.dispatch import TmpHeadroomError
    from reckon.crew.node import CrewError

    # A command names exactly one subject: a plan (under the content or design
    # rubric), a code neighbourhood, or a portfolio. Each subject resolves,
    # composes and stores differently, so a command naming two would silently
    # drop one of them and report a review of something nobody asked for.
    code_subject = bool(around_plan or paths)
    plan_is_portfolio = (
        bool(plan_slug) and rubric == plan_review.PORTFOLIO_REVIEW_RUBRIC
    )
    portfolio_subject = bool(portfolio or sprint_id or plan_is_portfolio)
    named = []
    if plan_slug:
        named.append("plan")
    if code_subject:
        named.append("code")
    if portfolio:
        named.append("portfolio")
    if sprint_id:
        named.append("sprint")
    detail = ""
    accept_reason = str(accept_edits or "").strip()
    sections = tuple(
        str(item).strip() for item in (review_sections or ()) if str(item).strip()
    )
    if sections and (answer or accept_reason or code_subject or portfolio_subject):
        detail = (
            "--section scopes a plan content or design review, not an answer, an "
            "accepted edit, a code subject or a portfolio"
        )
    elif sections and not plan_slug:
        detail = "--section requires --plan PLAN"
    elif review_run and not answer:
        detail = "--review-run applies only to --answer FINDING_ID"
    elif accept_reason and answer:
        detail = (
            "--accept-edits records an answer to a whole review, not to one "
            "finding; give one or the other"
        )
    elif accept_reason and (acted or declined is not None):
        detail = "--accept-edits carries its reason as its own argument"
    elif accept_reason and not plan_slug:
        detail = "--accept-edits requires --plan PLAN"
    elif accept_reason and (code_subject or portfolio_subject):
        detail = (
            "--accept-edits applies to a plan's content review, not a code or "
            "portfolio subject"
        )
    elif accept_reason and local:
        # --local selects a launch lane, and recording an acceptance launches
        # nothing; accepting the flag would report a routing decision no run makes.
        detail = (
            "--local names a launch lane, and --accept-edits launches nothing; "
            "drop --local to record the acceptance"
        )
    elif len(named) > 1:
        detail = (
            "name one subject: --plan, --around/--path, --portfolio and --sprint "
            f"are alternatives, but {', '.join(named)} were given"
        )
    elif answer:
        if acted == (declined is not None):
            detail = "--answer requires exactly one of --acted or --declined REASON"
        elif (
            acted
            and str(plan_review._ANSWER_OVERRIDE.get() or "")
            != plan_review.CARRIED_ACTION
            and not str(note or "").strip()
        ):
            # An acted answer is the record of a change, and "acted" alone says
            # nothing about what changed: the next reviewer has to re-derive the
            # fix from the diff and cannot tell a defect it introduced from one
            # the first round missed. A decline already carries its reason.
            detail = (
                '--acted requires --note "<what changed>", one or two sentences '
                "saying what the fix changed"
            )
        elif str(note or "").strip() and not acted:
            detail = "--note applies only to --acted"
        elif dry_run or local:
            detail = "--dry-run and --local apply only to review dispatch"
        elif code_subject or portfolio_subject:
            detail = (
                "--answer applies to a plan review, not a code or portfolio subject"
            )
        elif not plan_slug:
            detail = "--answer requires --plan PLAN"
    elif acted or declined is not None:
        detail = "--acted and --declined require --answer FINDING_ID"
    elif str(note or "").strip():
        # A note is part of an answer. Composing a review with one would discard
        # it, and the command would report a review of a finding nobody answered.
        detail = "--note requires --answer FINDING_ID"
    elif not plan_slug and not code_subject and not portfolio_subject:
        detail = (
            "name a subject: --plan PLAN, --around PLAN, --path PATH or --portfolio"
        )
    elif not session:
        detail = "review dispatch requires --session"
    if detail:
        _emit({"error": "crew_error", "detail": detail}, pretty)
        raise click.exceptions.Exit(1)
    try:
        if accept_reason:
            from reckon._store import _resolve_html_file

            plan_path = _resolve_html_file(project, plan_slug, artifact_type="plan")
            if plan_path is None:
                _emit(
                    {
                        "error": "crew_error",
                        "detail": f"no plan document for {project}:{plan_slug}",
                    },
                    pretty,
                )
                raise click.exceptions.Exit(1)
            # Storing a delivery is a write, so a dry run reads the store as it
            # stands and reports what it finds there rather than storing first.
            if not dry_run:
                plan_review.store_delivered_reviews(project, plan_slug)
            # The acceptance lands on the newest stored review, which is the one
            # the coordinator has been answering. An incomplete record covers
            # nothing, so it is not a review an acceptance can attach to.
            records = [
                stored
                for stored in plan_review.list_plan_reviews(project, plan_slug)
                if not plan_review._review_is_incomplete(stored)
            ]
            newest = plan_review._newest_by_plan_commit(records, project)
            if newest is None:
                _emit(
                    {
                        "error": "crew_error",
                        "detail": f"no stored review for {project}:{plan_slug}",
                    },
                    pretty,
                )
                raise click.exceptions.Exit(1)
            if dry_run:
                try:
                    units = plan_review.acceptable_edit_units(newest, plan=plan_path)
                except ValueError as exc:
                    _emit({"error": "crew_error", "detail": str(exc)}, pretty)
                    raise click.exceptions.Exit(1) from exc
                _emit(
                    {
                        "dry_run": True,
                        "would_accept": {
                            "by": session,
                            "reason": accept_reason,
                            "units": units,
                        },
                        "unanswered": plan_review.unanswered_findings(newest),
                    },
                    pretty,
                )
                return
            path = plan_review.accept_edits(
                newest,
                plan=plan_path,
                reason=accept_reason,
                by=session,
            )
            updated = json.loads(path.read_text(encoding="utf-8"))
            accepted = updated.get(plan_review.ACCEPTED_EDITS_KEY) or []
            _emit(
                {
                    "record": updated,
                    "accepted_edits": accepted[-1] if accepted else None,
                    "unanswered": plan_review.unanswered_findings(updated),
                },
                pretty,
            )
            return
        if answer:
            from reckon._store import _resolve_html_file

            # A review exists only as a delivered sidecar until something stores
            # it, and the answer verb is often the first reader to touch the
            # plan after its review lands, so it stores the delivery here rather
            # than failing as though no review existed.
            plan_review.store_delivered_reviews(project, plan_slug)
            plan_path = _resolve_html_file(project, plan_slug, artifact_type="plan")
            record = plan_review.read_plan_review(
                project, plan_slug, plan=plan_path if plan_path is not None else ""
            )
            design = plan_review.newest_design_review(project, plan_slug)
            # A review marked incomplete covers nothing, so read_plan_review
            # skips every one of them and a plan whose only review is a partial
            # design review has no covering record. Its findings are still owed,
            # so an answer the design review raised is recorded on that review
            # rather than reported as a review nobody made.
            if (
                record is None
                and design is not None
                and answer in plan_review.finding_ids(design)
            ):
                record = design
            # A caller names a review because it raised this finding and the
            # newest review did not, so a named review is looked for across
            # every stored review of the plan before the absence of a covering
            # review is reported: a plan whose newest review no longer covers it
            # still answers the stored review the caller named.
            wanted_review = str(review_run).strip() if review_run else ""
            if wanted_review:
                for stored in plan_review.list_plan_reviews(project, plan_slug):
                    if answer not in plan_review.finding_ids(stored):
                        continue
                    if plan_review._record_run_id(stored) != wanted_review:
                        continue
                    record = stored
                    break
            if record is None:
                from reckon.mcp import _stale_plan_review

                stale = _stale_plan_review(project, plan_slug)
                detail = (
                    stale[1] if stale else f"no stored review for {project}:{plan_slug}"
                )
                _emit({"error": "crew_error", "detail": detail}, pretty)
                raise click.exceptions.Exit(1)
            # A finding of the plan's one design review stays owed after a later
            # content review becomes the newest record, so it is answered on the
            # design review that raised it.
            if (
                answer not in plan_review.finding_ids(record)
                and design is not None
                and answer in plan_review.finding_ids(design)
            ):
                record = design
            # Every stored review of the plan that raises this finding is a
            # covering review — content and design alike, whichever round
            # delivered it. The plan's newest design review is appended beside
            # them, and the loop below keeps only a candidate that raises the
            # id, so that append can only re-state a review the store already
            # listed. Finding ids are reused between rounds, so the review a
            # caller means is the newest one that raised the id, never
            # whichever review a coverage read happened to hand back first.
            covering = []
            seen_identities = set()
            stored_raisers = [
                stored
                for stored in plan_review.list_plan_reviews(project, plan_slug)
                if answer in plan_review.finding_ids(stored)
            ]
            if design is not None:
                stored_raisers.append(design)
            for candidate in stored_raisers:
                if candidate is None or answer not in plan_review.finding_ids(
                    candidate
                ):
                    continue
                identity = _covering_review_identity(candidate)
                if identity in seen_identities:
                    continue
                seen_identities.add(identity)
                covering.append(candidate)
            if wanted_review:
                # A named review need not be the newest covering one: the
                # caller says which review raised the finding, so every stored
                # review that raises it is a candidate for the name.
                matched = [
                    candidate
                    for candidate in covering
                    if plan_review._record_run_id(candidate) == wanted_review
                ]
                if not matched:
                    named_ids = ", ".join(
                        repr(plan_review._record_run_id(candidate) or "unattributed")
                        for candidate in covering
                    )
                    detail = (
                        f"--review-run {review_run!r} does not raise finding "
                        f"{answer!r} for {project}:{plan_slug}"
                    )
                    if named_ids:
                        detail += f"; the covering reviews are {named_ids}"
                    _emit({"error": "crew_error", "detail": detail}, pretty)
                    raise click.exceptions.Exit(1)
                record = matched[0]
            elif covering:
                # With no review named the answer belongs to the newest review
                # that raised the finding, which is the one a reader sees. A
                # pair the store cannot order names no newest, so the answer is
                # refused rather than guessed onto one of them.
                newest = plan_review.newest_covering_review(covering, project)
                if newest is None:
                    named_ids = ", ".join(
                        repr(plan_review._record_run_id(candidate) or "unattributed")
                        for candidate in covering
                    )
                    detail = (
                        f"finding {answer!r} is carried by {len(covering)} covering "
                        "reviews whose order cannot be read; name --review-run to "
                        f"choose which one answers it: {named_ids}"
                    )
                    _emit({"error": "crew_error", "detail": detail}, pretty)
                    raise click.exceptions.Exit(1)
                record = newest
            path = plan_review.record_response(
                record,
                answer,
                action="acted" if acted else "declined",
                reason=declined,
                by=session,
                note=note,
            )
            updated = json.loads(path.read_text(encoding="utf-8"))
            _emit(
                {
                    "record": updated,
                    "unanswered": plan_review.unanswered_findings(updated),
                },
                pretty,
            )
            return
        if code_subject:
            subject = plan_review.code_review_subject(
                project, session, around=around_plan, paths=paths, local=local
            )
            from reckon.crew.dispatch import LaneHeld, LanePaused

            try:
                result = plan_review.dispatch_code_review(
                    subject, dry_run=dry_run, priority=priority
                )
            except (LaneHeld, LanePaused) as exc:
                # A hold reaches this branch as a raised exception rather than a
                # returned report, because the code-review dispatch has no
                # lane-paused result of its own. Both the router hold and the
                # gate hold its parent class carries are caught, and both before
                # the generic handler, which would otherwise report a paused gate
                # as crew_error: a hold is the lane doing its job, not a failure
                # of this command. The hold is reported exactly as the plan-review
                # branch reports one, so the two subjects answer a queued
                # composition alike and a gate that queued nothing alike.
                held = getattr(exc, "queued", None)
                gate = getattr(exc, "gate", None) or {}
                raise click.exceptions.Exit(
                    _emit_held_result(
                        held,
                        reason=held.get("reason") if held else gate.get("reason"),
                        lane_gate=gate,
                        noun="subject",
                        pretty=pretty,
                        report_run_id=plan_review.code_review_report_directory(
                            subject
                        ).name,
                    )
                ) from exc
            _emit(result, pretty)
            if result.get("refused") or result.get("error"):
                raise click.exceptions.Exit(1)
            return
        if portfolio_subject:
            if portfolio:
                scope = plan_review.PORTFOLIO_SCOPE_PROJECT
            elif sprint_id:
                scope = plan_review.PORTFOLIO_SCOPE_SPRINT
            else:
                scope = plan_review.PORTFOLIO_SCOPE_PLAN
            subject = plan_review.portfolio_review_subject(
                project,
                session,
                scope=scope,
                sprint=sprint_id,
                plan=plan_slug,
                local=local,
            )
            result = plan_review.dispatch_portfolio_review(
                subject, dry_run=dry_run, priority=priority
            )
            _emit(result, pretty)
            if result.get("refused") or result.get("error"):
                raise click.exceptions.Exit(1)
            return
        subject = recovery.plan_review_subject(
            project, plan_slug, session, rubric=rubric, local=local
        )
        # The composed brief and the sidecar are written inside this block, so
        # the scope the command named narrows both: a reviewer reads the sections
        # it was asked about, and the record it delivers covers exactly those.
        if priority > 0:
            # The review's points ride the subject onto the composed request,
            # the same field a dispatch carries, so a review the lane holds is
            # ordered by the priority. The budget is charged when the request is
            # stored, against the session's other unlaunched work.
            subject = {**subject, "priority": int(priority)}
        with plan_review.reviewing_sections(sections):
            result = recovery.dispatch_review_for_run(subject, dry_run=dry_run)
            if dry_run:
                # The plan brief is composed rather than given and a preview
                # writes nothing, so the composed text is read back here for the
                # caller that compares one preview against another.
                result = {
                    **result,
                    "brief_text": recovery._review_dispatch_fields(
                        subject, write=False
                    )["brief_text"],
                }
        if result.get("queued") or result.get("error") == "lane-paused":
            # A held composition is an acceptance, not a refusal: it is reported
            # on the same channel a held dispatch uses, so a caller reads a
            # queued review the way it reads a queued dispatch rather than
            # respecting a paused gate that queued nothing. The composed report
            # directory's id rides under its own key so a reader can still find
            # the brief the queued run will read.
            raise click.exceptions.Exit(
                _emit_held_result(
                    result.get("queued"),
                    reason=(result.get("queued") or {}).get("reason")
                    or result.get("reason"),
                    lane_gate=result.get("lane_gate"),
                    noun="subject",
                    pretty=pretty,
                    report_run_id=result.get("run_id"),
                )
            )
        answer = _answer_a_review_only_names_a_run_it_wrote(
            _one_run_to_complete(result), project=project, plan_slug=plan_slug
        )
        _emit(answer, pretty)
        if answer.get("refused") or answer.get("awaiting_lane") or answer.get("error"):
            raise click.exceptions.Exit(1)
    except TmpHeadroomError as exc:
        # A review is a dispatch, so it meets the same scratch floor. The
        # refusal answers on the verb's JSON channel with the owner breakdown a
        # bare crew_error document would drop, and with the exit code the
        # dispatch doors use for this refusal.
        _emit({"ok": False, **exc.as_refusal()}, pretty)
        raise click.exceptions.Exit(75) from exc
    except (ValueError, OSError, CrewError) as exc:
        _emit({"error": "crew_error", "detail": str(exc)}, pretty)
        raise click.exceptions.Exit(1) from exc


@crew.command(name="attach")
@click.option("--run", "run_id", required=True, help="Run id returned by dispatch.")
@click.option(
    "--project", default=None, help="Project owning the run; cross-checks the run."
)
@click.option("--task", required=True, help="The harness's own task identifier.")
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_attach(run_id, task, pretty, project=None):
    """Bind a prepared in-harness run to the task executing it."""
    _accept_a_matching_project(run_id, project)
    crew_module, _ = _crew_modules()
    try:
        record = crew_module.attach(run_id, task)
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result(record, pretty)


def _resolved_session(run_id, record=None) -> dict[str, Any]:
    """The session answer every surface reports, in one shape.

    Three keys rather than one, because a bare id cannot say whether an absence
    means nobody has looked yet: the id, the source that supplied it, and the
    resolution naming every source consulted. Each surface reports the same
    three, so two of them asked about the same run cannot disagree.
    """
    from reckon.crew.resumption import resolve_session

    answer = resolve_session(run_id, record=record)
    return {
        "session_id": answer["session_id"],
        "session_source": answer["source"],
        "session_resolution": answer,
    }


@crew.command(name="observe")
@click.option("--run", "run_id", required=True, help="Run id to read from disk.")
@click.option("--project", default=None, help="Project whose flight layer applies.")
@click.option("--pretty", is_flag=True, help="Indent the JSON for reading.")
def crew_observe(run_id, project, pretty):
    """Refresh a live run record from its stream, manifest, and process state.

    Reports the phase, the resolved session id and whatever budget signal the
    backend emitted — which may legitimately read ``unknown``. Absence of a
    signal is never reported as exhaustion, and absence of a session is
    reported as a stated absence naming what was consulted rather than as a
    bare null a reader has to interpret.
    """
    _accept_a_matching_project(run_id, project)
    crew_module, flight_module = _crew_modules()
    config = None
    if project:
        config = _resolved_flight(flight_module, project, None, ())
    # Resolved before the fold, not after: this reports where the id was found,
    # and folding it into the pointer first would make every observation
    # answer "pointer" and hide which source actually held it.
    resolved = _resolved_session(run_id)
    try:
        record = crew_module.observe(run_id, config=config)
    except crew_module.CrewError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit_crew_result({**record, **resolved}, pretty, observation=True)


# The hold verbs are declared beside the hold they take, in
# ``reckon.crew.resume``, and attached here because this module owns the group
# they belong to. A verb module may import the group; the group must not be
# reached from a verb module, or the group's own import of the crew graph
# closes a cycle.
register_hold_commands(crew)
