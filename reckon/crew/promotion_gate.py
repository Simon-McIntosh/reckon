from __future__ import annotations

# Imports below the definitions resolve sibling cycles after names are bound.
# ruff: noqa: E402
import contextlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from reckon import (
    ledger,
)
from reckon.crew.node import (
    CrewError,
)
from reckon.crew.routing import (
    _git,
)
from reckon.crew.runs import (
    drain,  # noqa: F401 - importable so a caller can substitute the fleet reading's drain
    read_pointer,
    run_dir,
)

_PRESERVED_GATE_LOG_NAME = "gate.log"


_REPLAY_GATE_LOG_NAME = "verify-gate.log"


_REPLAY_BOUND_DEFAULT_SECONDS = 300.0


_REPLAY_BOUND_HEADROOM = 2.0


_REPLAY_BOUND_CEILING_SECONDS = 1800.0


_GATE_LOG_DURATION = re.compile(r"\bin (\d+(?:\.\d+)?)s\b")


# Room for the scheduler to start the job and reap it, over the job's own bound.
_PARTITION_SUBMISSION_SLACK_SECONDS = 120.0


_PARTITION_RECEIPT = re.compile(r"^EXIT=(-?\d+)\s*$", re.MULTILINE)


# What a job's log states when its submission never reached the command, so a
# missing receipt and a receipt that says so report the same status.
_UNREADABLE_JOB_STATUS = 3


# The status a POSIX shell exits with when it cannot find the program it was
# told to start. It is not a verdict on anything the program would have read.
_SHELL_PROGRAM_NOT_FOUND_STATUS = 127


_NOT_FOUND_LINE = re.compile(
    r"(?:^|\n)[^\n:]*: (?:\d+: |line \d+: )?(\S+): (?:command )?not found"
)


def _not_found_program(output: str) -> str | None:
    """The program a shell's ``not found`` line names, or None.

    Used only when the replay exited 127, so the line it reads is the shell's
    own account of what it could not start rather than a string a test printed.
    """
    match = _NOT_FOUND_LINE.search(output or "")
    return match.group(1) if match else None


def _program_not_found_reason(
    resumed: Mapping[str, Any],
    *,
    tree: Path,
    exit_status: int | None = None,
) -> str:
    """State that the gate never started, naming the program and the tree.

    A shell that cannot start the gate's program exits 127, which a reader takes
    for a gate that ran and failed — measured 2026-11-22, a command naming
    ``.venv/bin/python`` in a merged-head tree that carried none was reported as
    a gate the merge had changed, and the refusal sent the coordinator into the
    merge for a missing file. The seats are named too, because that is where the
    program was looked for and therefore where a reader would put it.
    """
    program = resumed.get("program") or "its program"
    seats = [str(seat) for seat in resumed.get("seats") or ()]
    looked = ", ".join(seats) if seats else str(tree)
    if exit_status == _SHELL_PROGRAM_NOT_FOUND_STATUS:
        outcome = (
            "The shell reported it as not found (exit status 127) before the "
            "gate started"
        )
    else:
        outcome = "The gate never started"
    return (
        f"the gate command names the program {program!r}, which does not exist "
        f"in the tree being measured or where it was looked for ({looked}). "
        f"{outcome}: this is not a verdict on the merge and nothing about the "
        "merged revision has been measured. Run the gate from a tree that can "
        "start its program, or record a command whose program the tree carries"
    )


def run_worker_gate(
    *,
    project: str,
    run_id: str,
    repository: Path,
    command: str | None = None,
    partition: str,
    timeout_seconds: float = 600,
) -> dict[str, Any]:
    """Run a live worker's scoped gate without requiring a promoted ledger row."""
    from reckon.crew import standing_suite
    from reckon.crew.promotion_records import _scoped_suite_command

    pointer = standing_suite.worker_context(run_id, project, repository)
    revision = standing_suite._revision(repository)
    resolved = (
        command
        if command is not None
        else _scoped_suite_command(pointer, revision=revision)
    )
    observation = standing_suite.run_node_command(
        repository=repository,
        run_id=run_id,
        revision=revision,
        command=resolved,
        partition=partition,
        timeout_seconds=timeout_seconds,
        label="scoped-gate",
    )
    return {
        "project": project,
        "run_id": run_id,
        "tests": resolved,
        "test_logs": [observation["log_path"]],
        "gate": observation,
        "ok": observation["completed"] and observation["exit_status"] == 0,
    }


def _replay_landing(repository: Path) -> Mapping[str, Any]:
    """The landing declaration the replayed repository's flight resolves to."""
    from reckon import flight

    return (
        flight.resolve(None, checkout_path=str(repository)).config.get("landing") or {}
    )


def _job_log_receipt(text: str) -> int | None:
    """The status a job's log records, from its last ``EXIT=`` line, or None.

    Only the last record counts: a replayed command that prints an ``EXIT=``
    line of its own is not the job's receipt. A log with no receipt is a job
    that never reached its own status — refused at submission, killed before
    the step ran, or cut off — and has no measurable verdict at all.
    """
    receipts = _PARTITION_RECEIPT.findall(text or "")
    return int(receipts[-1]) if receipts else None


def _unused_log_path(path: Path) -> Path:
    """Choose another name for an internal retry; exclusive open still arbitrates."""
    if path.exists() or path.is_symlink():
        return path.with_name(f"{path.stem}-{time.time_ns()}{path.suffix}")
    return path


def _replay_job_log(replay_log_path: str | Path | None) -> Path:
    """Where a batch job writes its own output, durable when the caller names one.

    Each attempt uses a fresh path. The partition submitter reserves it before
    submission, so a job that never starts cannot inherit an earlier receipt.
    """
    if replay_log_path is not None:
        path = (
            Path(replay_log_path)
            .expanduser()
            .with_name(Path(replay_log_path).name + ".job.log")
        )
    else:
        path = Path(tempfile.mkdtemp(prefix="reckon-gate-replay-")) / "job.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return _unused_log_path(path)


def _partition_replay_script(replayed: str) -> str:
    """The script a batch job runs: the replayed command, with its status kept.

    The terminal ``EXIT=`` record is what a reader of the job's log needs: a log
    that ends without one was cut off before the command returned, which is a
    different fact from a command that failed.
    """
    return f'set +e\n{replayed}\nstatus=$?\nprintf \'EXIT=%s\\n\' "$status"\nexit "$status"\n'


def _replay_log_header(
    *,
    replay_command: str,
    checkout: Path,
    checkout_revision: str,
    integrated_revision: str,
    rewritten_roots: Sequence[str] = (),
    partition: str = "",
) -> list[str]:
    """The header lines a re-run log opens with, in the gate log's own shape.

    The header is what makes the log self-describing for a reader who has only
    the file: which revision was measured, in which tree, and the exact text
    the shell was handed — which differs from the stored command whenever a
    recorded worktree root was rewritten.
    """
    lines = [
        (
            f"# replayed revision: {checkout_revision or 'unknown'} "
            f"(integrated {integrated_revision or 'unknown'})"
        ),
        f"# cwd of the replay: {checkout}",
        f"# partition: {partition or 'in-place'}",
        f"# command: {replay_command}",
    ]
    lines.extend(
        f"# worktree root rewritten: {root} -> {checkout}" for root in rewritten_roots
    )
    return lines


def _write_replay_log(
    log_path: str | Path | None,
    *,
    header: Sequence[str],
    output: str,
    exit_status: int | None,
    cut_short: str | None = None,
    stream: IO[str] | None = None,
) -> Path | None:
    """Write a re-run's captured output under the run directory, or None.

    The text lands in the capture convention the fleet's gate logs use — header
    lines, the command's own output, and a terminal ``EXIT=<n>`` record — so
    the gate-log readers parse a re-run exactly as they parse the log it was
    replayed from. A re-run killed by the bound has no status to record, so no
    ``EXIT=`` line is written and the absence is the fact; the ``cut_short``
    statement says outright that it was stopped, so the log's three bare header
    lines are not left to read as a gate that simply printed nothing.

    Best-effort, like the cited-log preservation beside it: a log that cannot
    be written leaves the verdict untouched and reports no path.
    """
    if log_path is None:
        return None
    path = Path(log_path).expanduser()
    parts = [str(line) for line in header]
    body = str(output or "").rstrip("\n")
    if body.strip():
        parts.append(body)
    if cut_short:
        parts.append(f"# cut short: {cut_short}")
    if exit_status is not None:
        parts.append(f"EXIT={exit_status}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if stream is not None:
            stream.write("\n".join(parts) + "\n")
        else:
            with path.open("x", encoding="utf-8") as created:
                created.write("\n".join(parts) + "\n")
    except OSError:
        return None
    return path


def _preserve_cited_gate_log(
    run_id: str,
    gate_check: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Copy a cited gate log into the run directory so the row cites a durable path.

    ``crew complete --gate-log-path`` records where a log *lies*, and a worker's
    log routinely lies somewhere that will not survive: ``/tmp`` is reaped, and a
    worktree's gitignored output directory goes with the worktree the promotion
    releases. The ledger row then cites a path that resolves to nothing — every
    check a reader runs on the row passes, and the evidence is gone.
    Compensating by hand does not scale: two coordinators independently copied 27
    gate logs into a reports directory before citing them.

    The run directory outlives the worktree and is pruned only by ``crew gc`` on
    a retention window, so a copy placed there is the durable form of the cited
    log. A cited log already inside the run directory is therefore returned
    unchanged — nothing needs copying, and a second copy would only duplicate it.

    A check that cites a digest with no log path has nothing to copy, so it is
    returned as given rather than dropped: the digest is the citation, and only
    the path is ever rewritten here.

    Preservation is best-effort and changes no verdict. Promotion may run from a
    machine the worker's log never reached, so a cited path that does not resolve
    has no text to contradict the verdict and must not turn a promotion into a
    refusal; a copy that cannot be written leaves the citation exactly as given,
    for the same reason. The gate verdict and the exit status are the caller's to
    decide, and this step reads neither.
    """
    if not isinstance(gate_check, Mapping):
        return None
    raw = str(gate_check.get("log_path") or "").strip()
    if not raw:
        return dict(gate_check)
    source = Path(raw).expanduser()
    if not source.is_file():
        return dict(gate_check)
    directory = run_dir(run_id)
    try:
        inside = source.resolve().is_relative_to(directory.resolve())
    except (OSError, RuntimeError, ValueError):
        inside = False
    if inside:
        return dict(gate_check)
    destination = directory / _PRESERVED_GATE_LOG_NAME
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = _unused_log_path(destination)
        with source.open("rb") as incoming, destination.open("xb") as outgoing:
            shutil.copyfileobj(incoming, outgoing)
    except OSError:
        return dict(gate_check)
    return {**dict(gate_check), "log_path": str(destination)}


_GATE_COMMAND_PLACEHOLDER = re.compile(r"<[^\s<>][^<>]*[^\s<>]>")


_GATE_COMMAND_ELLIPSIS = re.compile(r"(?:^|(?<=\s))\.\.\.(?=\s|$)|…")


_GATE_COMMAND_PARENTHETICAL = re.compile(r"(?:^|(?<=\s))\([^()]*\)(?=\s|$)")


_GATE_COMMAND_SHELL_OPERATORS = frozenset("&|;$><=*?!`\"'")


def gate_command_prose(command: str) -> tuple[str, str] | None:
    """The shape in a gate command that a shell cannot execute, or None.

    Returns the offending token class beside the token itself, so a refusal can
    name both. The classes are the three a description is written in: an
    angle-bracket placeholder, an ellipsis standing for the rest of a list, and
    a parenthetical selection written as prose. Anything else is admitted: this
    judges only the shapes that cannot run, never the spelling of a command
    that can, because a false refusal costs a coordinator a promotion.
    """
    text = str(command or "").strip()
    if not text:
        return None
    found = _GATE_COMMAND_PLACEHOLDER.search(text)
    if found is not None:
        return "angle-bracket placeholder", found.group(0)
    found = _GATE_COMMAND_ELLIPSIS.search(text)
    if found is not None:
        return "ellipsis", found.group(0).strip()
    for found in _GATE_COMMAND_PARENTHETICAL.finditer(text):
        group = found.group(0)
        inner = group[1:-1]
        if len(inner.split()) < 2:
            continue
        if any(character in inner for character in _GATE_COMMAND_SHELL_OPERATORS):
            continue
        return "parenthetical prose selection", group
    return None


def _require_runnable_gate_command(
    run_id: str,
    gate_check: Mapping[str, Any] | None,
) -> None:
    """Refuse a promotion that records a gate command nothing can re-execute.

    The command a promotion records is not narrative: the integration re-run
    executes it verbatim through a shell, whatever the verdict on the row, so a
    text that describes the check rather than running it makes the re-run
    report an invented failure. Refused here, before any store is written, so
    the record never holds a command that reads as evidence and executes as
    gibberish. A readable summary of the check belongs in the log header or in
    the outcome line, both of which are free text.
    """
    if not isinstance(gate_check, Mapping):
        return
    command = str(gate_check.get("command") or "").strip()
    from reckon.crew.manifest_faults import gate_command_sentence

    sentence = gate_command_sentence(command)
    if sentence is not None:
        raise CrewError(
            f"run {run_id!r} records no runnable gate: the tests: line "
            f"{sentence!r} is a sentence rather than a command. It reports the "
            "check's result instead of naming the program and arguments that "
            "produced it, so the integration re-run cannot execute it and a "
            "landing would report a failure the merge did not cause. Record the "
            "literal command that ran — the program and its arguments, not a "
            "description of them — and put the readable result in --outcome or "
            "the gate log"
        )
    prose = gate_command_prose(command)
    if prose is None:
        return
    token_class, token = prose
    raise CrewError(
        f"run {run_id!r} records the gate command {command!r}, which carries a "
        f"{token_class} ({token!r}): that describes the check rather than "
        "running it, so the integration re-run would execute the description, "
        "exit non-zero and record a failure the merge did not cause. Record the "
        "command itself — the literal file list, not a description of it — and "
        "put the readable summary in the gate log header or in --outcome"
    )


_SHELL_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


_ENV_PROGRAM_ARGUMENTS = frozenset({"-C", "-u", "-S"})


# Commands a POSIX shell starts itself rather than finding on PATH. They carry
# no file for ``shutil.which`` to find, yet the shell that receives the gate
# command runs them, so they count as startable.
_SHELL_BUILTINS = frozenset(
    {
        ":",
        "[",
        "alias",
        "bg",
        "break",
        "cd",
        "continue",
        "echo",
        "eval",
        "exec",
        "exit",
        "export",
        "false",
        "fg",
        "getopts",
        "hash",
        "jobs",
        "kill",
        "pwd",
        "read",
        "readonly",
        "return",
        "set",
        "shift",
        "test",
        "times",
        "trap",
        "true",
        "type",
        "ulimit",
        "umask",
        "unalias",
        "unset",
        "wait",
    }
)


def _program_token_index(argv: Sequence[str]) -> int | None:
    """The position in ``argv`` of the token a shell would start, or None.

    Leading ``NAME=value`` assignments are skipped, and an ``env`` wrapper is
    unwrapped with its own arguments, so ``env -C <tree> .venv/bin/python …``
    reports the interpreter rather than ``env``. Both the resolver and the
    rewriter read the program from this one walk, so a command cannot be resolved
    as one word and rewritten as another.
    """
    index = 0
    while index < len(argv) and _SHELL_ASSIGNMENT.match(argv[index]):
        index += 1
    if index >= len(argv):
        return None
    if Path(argv[index]).name != "env":
        return index
    index += 1
    while index < len(argv):
        token = argv[index]
        if token in _ENV_PROGRAM_ARGUMENTS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        if _SHELL_ASSIGNMENT.match(token):
            index += 1
            continue
        return index
    return None


def gate_program(command: str) -> str | None:
    """The program a shell command starts, or None when it names none.

    The command is tokenised the way a shell tokenises it, leading ``NAME=value``
    assignments are skipped, and an ``env`` wrapper is unwrapped with its own
    arguments, so a command written as ``env -C <tree> .venv/bin/python ...``
    reports the interpreter rather than ``env``. A command that does not
    tokenise names nothing this can resolve, and None says so.
    """
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    index = _program_token_index(argv)
    return None if index is None else argv[index]


def resolve_gate_program(
    command: str,
    *,
    tree: Path | None = None,
    roots: Sequence[str | Path] = (),
    interpreter: str | None = None,
) -> dict[str, Any]:
    """Resolve the program a gate command starts against the tree it will run in.

    A stored gate command names its interpreter relatively — ``.venv/bin/python``
    — because that is where the worker's own checkout carries it. The merged-head
    replay runs in a tree that may hold no ``.venv`` at all, and a shell asked to
    start a path the tree does not carry exits 127 before the gate measures
    anything. So the program is resolved here first, against the tree being
    measured and then against the runs' recorded roots, and any relative spelling
    that resolves is rewritten to the absolute path it found, leaving every other
    word of the command untouched.

    Two fallbacks keep the environment interpreter reachable when no checkout
    carries a link: the resolved ``.venv`` of any seat (a provisioned worktree's
    link reaches the one real environment), and the interpreter running this
    process, which is the environment the promotion itself runs under. Both apply
    only to a program whose name reads as a Python interpreter, so a relative
    path naming anything else is never silently replaced by something else.

    The result states which program was named, the seats it was looked in, the
    absolute path it resolved to (None when nothing could start it), and where it
    came from, so a caller that cannot start it can name both the program and the
    tree rather than reporting a failure the merged revision did not cause.
    """
    from reckon.crew.fleet_supervisor import resolved_environment

    program = gate_program(command)
    seats: list[str] = [str(tree)] if tree is not None else []
    seats.extend(str(root) for root in roots if str(root).strip())
    resolution: dict[str, Any] = {
        "program": program,
        "seats": seats,
        "resolved": None,
        "source": None,
    }
    if program is None:
        return resolution
    path = Path(program).expanduser()
    if "/" not in program:
        found = shutil.which(program)
        if found is not None:
            resolution.update(resolved=found, source="path")
        elif program in _SHELL_BUILTINS:
            resolution.update(resolved=program, source="shell builtin")
        return resolution
    candidates = [path] if path.is_absolute() else [Path(seat) / path for seat in seats]
    for candidate in candidates:
        if _is_executable_file(candidate):
            resolution.update(resolved=str(candidate), source="tree")
            return resolution
    if path.name.startswith("python"):
        for seat in seats:
            seat_path = Path(seat)
            try:
                relative = path.relative_to(seat_path) if path.is_absolute() else path
            except ValueError:
                continue
            if not relative.parts or relative.parts[0] != ".venv":
                continue
            environment = resolved_environment(seat_path)
            candidate = environment.joinpath(*relative.parts[1:])
            if _is_executable_file(candidate):
                resolution.update(
                    resolved=str(candidate), source=f"environment of {seat}"
                )
                return resolution
        if (
            interpreter
            and Path(interpreter).name.startswith("python")
            and _is_executable_file(Path(interpreter))
        ):
            resolution.update(
                resolved=str(interpreter), source="the measuring interpreter"
            )
    return resolution


def _program_token_span(command: str, index: int) -> tuple[int, int] | None:
    """The character span of ``argv[index]`` in ``command``, or None."""
    import io

    stream = io.StringIO(command)
    lexer = shlex.shlex(stream, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    position = 0
    while True:
        start = stream.tell()
        try:
            token = lexer.get_token()
        except ValueError:
            return None
        if token == lexer.eof:
            return None
        if position == index:
            raw = command[start : stream.tell()]
            return start, start + len(raw.rstrip())
        position += 1


def rewrite_gate_program(command: str, program: str, replacement: str) -> str:
    """Replace the command's program with an absolute one, and nothing else.

    The substituted word is the token the command actually starts — the position
    ``gate_program`` reads it from — so a program name that also appears inside an
    argument, or earlier in the command than the program token, is left alone.
    The replacement is quoted for the shell, and a resolved path equal to the
    recorded spelling is a no-op, so a command that already ran correctly replays
    byte-identically.
    """
    if not program or not replacement or program == replacement:
        return command
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    index = _program_token_index(argv)
    if index is None or argv[index] != program:
        return command
    span = _program_token_span(command, index)
    if span is None:
        return command
    start, end = span
    return command[:start] + shlex.quote(replacement) + command[end:]


def _require_executable_gate_command(
    run_id: str,
    gate_check: Mapping[str, Any] | None,
) -> None:
    """Refuse a recorded gate command whose first token names no executable.

    The recorded command is what the integration re-run executes, so it has to
    name a program that can start. The resolution is ``resolve_gate_program``,
    the one the replay itself uses, over the run's checkout and repository, so
    the tokenisation, PATH lookup, relative-candidate resolution and executable
    test are one implementation rather than two that can drift. A command
    written as prose can satisfy every shape check that refuses placeholders,
    ellipses and prose parentheticals and still name no program at all, so the
    token itself is resolved here and a promotion recording such a command is
    refused before the row is written.

    The guard resolves over fewer seats than the replay: no measuring-interpreter
    fallback. A worker records ``.venv/bin/python`` because its own checkout
    carries it, so a run whose checkout lacks it recorded a program that never
    existed there, and that is refused naming the tree rather than accepted on
    the strength of the interpreter promoting it. The replay's extra fallback
    exists for the opposite case — a merged head whose tree holds no ``.venv``
    although the run's own checkout did.
    """
    if not isinstance(gate_check, Mapping):
        return
    command = str(gate_check.get("command") or "").strip()
    if not command:
        return
    try:
        argv = shlex.split(command)
    except ValueError as unparseable:
        raise CrewError(
            f"run {run_id!r} records the gate command {command!r}, which does "
            f"not parse as a shell command ({unparseable}): the integration "
            "re-run would execute the text a shell cannot tokenise. Found: a "
            "command that does not parse. Record the literal command that ran, "
            "quoting its arguments, and put any readable summary in the gate "
            "log header or in --outcome"
        ) from unparseable
    while argv and _SHELL_ASSIGNMENT.match(argv[0]):
        argv = argv[1:]
    if not argv:
        raise CrewError(
            f"run {run_id!r} records the gate command {command!r}, which names "
            "no program: it carries only shell variable assignments. Found: a "
            "command whose first token names no executable. Record the literal "
            "command that ran, and put any readable summary in the gate log "
            "header or in --outcome"
        )
    program = argv[0]
    # A command is recorded by the worker inside its own checkout, so a
    # relative program such as ``.venv/bin/python`` is relative to that tree.
    # Resolving it against the promoting process's working directory would let
    # the answer depend on who ran the promotion: the same command passes in the
    # caller's shell and is refused in the admission service, which runs from
    # the crew home. The roots are the run's own checkout and repository, and
    # no interpreter fallback applies: the recording tree must carry the program
    # it names.
    resolved = resolve_gate_program(command, roots=_run_checkout_roots(run_id))
    if resolved["resolved"] is not None:
        return
    program = resolved["program"] or program
    candidates = tuple(Path(seat) for seat in resolved["seats"])
    raise CrewError(
        f"run {run_id!r} records the gate command {command!r}, whose program "
        f"{program!r} names no executable{_resolution_seat(program, candidates)}"
        f" — it is neither an existing executable file nor a command found on "
        "PATH, so the integration re-run would fail before running the check. "
        "Found: a first token that names no executable. Record the literal "
        "command that ran — the real program the check was started with — and "
        "put any readable summary in the gate log header or in --outcome"
    )


def _is_executable_file(path: Path) -> bool:
    """Whether ``path`` names a file this process can execute."""
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _run_checkout_roots(run_id: str) -> tuple[Path, ...]:
    """The directories a relative gate program is resolved against, in order.

    A run's checkout comes first, then the repository it belongs to: a worker
    records its command in a worktree that may be removed by the time the
    promotion is drained, and the repository remains the tree the re-run
    measures. A run whose record cannot be read resolves against nothing, which
    refuses the command rather than falling back to whatever directory the
    promoting process happens to occupy.
    """
    try:
        record = read_pointer(run_id)
    except CrewError:
        return ()
    roots: list[Path] = []
    for field in ("worktree", "repo"):
        recorded = str(record.get(field) or "").strip()
        if not recorded:
            continue
        candidate = Path(recorded).expanduser()
        if candidate not in roots:
            roots.append(candidate)
    return tuple(roots)


def _resolution_seat(program: str, candidates: Sequence[Path]) -> str:
    """Where a failed program was looked for, phrased for the refusal."""
    if candidates:
        named = ", ".join(str(candidate) for candidate in candidates)
        return f" under the run's checkout and repository ({named})"
    if "/" in program:
        return (
            " because the run records no checkout or repository to resolve a "
            "relative program against"
        )
    return ""


def _paths_differing_between(
    repository: Path,
    integrated: str,
    checkout: str,
    changed_paths: Sequence[str] | None,
) -> list[str] | None:
    """Return the run's changed paths whose content differs between two revisions.

    ``None`` reports the paths as unknown, from either route: a caller that
    states no paths cannot establish that the commits after the merge leave
    that work untouched, and a comparison that cannot be taken reports the same
    unknown rather than an empty result, because a failed probe establishes
    nothing. An empty list means the comparison ran and every stated path is
    identical between the two revisions, the condition under which a checkout
    past the merge may still be measured.
    """
    if changed_paths is None:
        return None
    paths = [str(path) for path in changed_paths if str(path).strip()]
    if not paths:
        return []
    probe = _git(
        repository,
        "diff",
        "--name-only",
        integrated,
        checkout,
        "--",
        *paths,
        check=False,
    )
    if probe.returncode:
        return None
    return [line.strip() for line in probe.stdout.splitlines() if line.strip()]


def _cited_changed_paths(repository: Path, commits: Any) -> tuple[str, ...] | None:
    """The repository paths a run's own cited commits changed, or None.

    Read from each cited commit's own diff against its first parent, in the
    checkout the re-run will measure, so a merge charges the paths it resolved
    rather than the branch's whole span. A citation that does not resolve
    leaves the paths unknown — the caller then refuses a checkout past the
    integrated revision rather than guessing which paths are safe to ignore.
    """
    revisions = [str(commit) for commit in (commits or ()) if str(commit).strip()]
    if not revisions:
        return None
    paths: list[str] = []
    seen: set[str] = set()
    for revision in revisions:
        probe = _git(
            repository, "diff", "--name-only", f"{revision}^", revision, check=False
        )
        if probe.returncode:
            return None
        for line in probe.stdout.splitlines():
            path = line.strip()
            if path and path not in seen:
                seen.add(path)
                paths.append(path)
    return tuple(paths)


def _merged_gate_finding(
    base_verdict: str,
    integrated_verdict: str,
    *,
    integrated_revision: str,
    exit_status: int | None,
    reason: str | None,
    failure_ids: Sequence[str] = (),
    timed_out: bool = False,
    replay_elapsed_seconds: float | None = None,
    not_started: bool = False,
    missing_program: str | None = None,
    tree: str | None = None,
) -> dict[str, Any] | None:
    """The divergence a merge-time re-run exists to surface, or None.

    A finding exists exactly when a gate that passed at the worker's base is
    not passed by the tree that ships. A base that was not already green is
    never a finding — the merge cannot turn a red gate red — so the check
    cannot manufacture a merge finding where the worker's own gate was
    already failing. Anything other than ``passed`` at the integrated tree
    (failed, or a re-run that could not establish a pass) is surfaced, because
    a base-green gate the merged tree does not re-confirm is the silent gap
    this mechanism exists to close.

    ``failure_ids`` are the failing tests the replay's own log enumerated. They
    are carried beside the verdict when the log named any, so the coordinator
    the finding reaches can act on the divergence without reopening the log;
    an empty sequence writes no key, because a re-run whose output named no
    test id measured no id rather than a zero.

    A re-run stopped by its bound carries ``timed_out`` and the seconds it ran
    before it was stopped, so the finding states the timeout and its duration
    in fields rather than only inside the reason sentence.
    """
    if base_verdict != "passed" or integrated_verdict == "passed":
        return None
    finding: dict[str, Any] = {
        "base_verdict": "passed",
        "integrated_verdict": integrated_verdict,
        "integrated_revision": integrated_revision,
        "exit_status": exit_status,
        "reason": reason,
        "message": (
            f"the gate passed at the worker's base but reports "
            f"{integrated_verdict} on the integrated revision "
            f"{integrated_revision[:12]}: the merge changes what this node's "
            "gate proves, so a base-green run alone is not enough to push. "
            "Re-run the node's gate on the merged tree, land the code the "
            "merged tree requires, or record explicitly why this finding is "
            "accepted"
        ),
    }
    if not_started:
        # Nothing was measured at the merged head, so there is no divergence to
        # attribute to the merge: the finding's prose must not send a
        # coordinator looking for code that changed a gate that never ran.
        program = missing_program or "its program"
        seat = f" in {tree}" if tree else ""
        finding["message"] = (
            f"the gate could not be started at the integrated revision "
            f"{integrated_revision[:12]}: the command names {program!r}, which "
            f"does not exist{seat}, so nothing was measured at the merged head "
            "and this is not a finding about the merge. Re-run the gate from a "
            "tree that can start its program — or record a command naming a "
            "program the tree carries — rather than looking for a code change "
            "the merge did not make"
        )
        finding["gate_not_started"] = True
        if missing_program:
            finding["missing_program"] = missing_program
        if tree:
            finding["tree"] = tree
    if failure_ids:
        finding["failure_ids"] = list(failure_ids)
    if timed_out:
        finding["timed_out"] = True
        if replay_elapsed_seconds is not None:
            finding["replay_elapsed_seconds"] = round(replay_elapsed_seconds, 2)
    return finding


def _recorded_worktree_roots(row: Mapping[str, Any]) -> tuple[str, ...]:
    """The worker worktree roots a promoted row records, in the order written.

    Promotion releases the run's worktree but keeps the audit of what it
    released, so ``release.worktree_audit.worktrees[].path`` is the durable
    record of the directory a stored gate command was authored against. A row
    written before the audit existed carries no path at all, and a top-level
    ``worktree`` is read too so either shape reaches the rewrite.
    """
    roots: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in roots:
            roots.append(text)

    release = row.get("release")
    audit = release.get("worktree_audit") if isinstance(release, Mapping) else None
    if isinstance(audit, Mapping):
        for entry in audit.get("worktrees") or ():
            if isinstance(entry, Mapping):
                add(entry.get("path"))
    add(row.get("worktree"))
    return tuple(roots)


#: The header line a gate log carries naming the tree its command ran in.
_GATE_LOG_TREE = re.compile(r"^# tree: (?P<tree>\S+)[ \t]*$")


def recorded_gate_trees(gate_check: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The trees a stored gate log's header says its command ran in.

    A worker often runs its gate in a scratch tree of its own, extracted from
    the revision, and records the command as written there: ``cd <tree> &&
    pytest ...``. That tree is gone by the time a lander replays the command,
    so the replay changes into a directory that no longer exists and reports
    the gate as not run, which reads as a finding about the merge. The log's
    ``# tree:`` header names that directory, so it is a recorded root exactly
    like the worker's worktree and is rewritten to the checkout being replayed.

    Only the leading block of ``#`` lines is read, so test output further down
    the log can never contribute a root. An absent or unreadable log names no
    tree.
    """
    if not isinstance(gate_check, Mapping):
        return ()
    raw = str(gate_check.get("log_path") or "").strip()
    if not raw:
        return ()
    try:
        with Path(raw).expanduser().open(encoding="utf-8", errors="replace") as stream:
            head = stream.read(16384)
    except OSError:
        return ()
    trees: list[str] = []
    for line in head.splitlines():
        if not line.startswith("#"):
            break
        match = _GATE_LOG_TREE.match(line)
        if match and match.group("tree") not in trees:
            trees.append(match.group("tree"))
    return tuple(trees)


def _rewrite_worktree_roots(
    command: str,
    *,
    roots: Sequence[str | Path],
    checkout: Path,
) -> tuple[str, tuple[str, ...]]:
    """Rewrite recorded worker worktree roots in a command to the checkout.

    A stored gate command routinely pins the worker's own worktree: ``env -C
    <worktree>`` decides where the gate runs, and its test files are named by
    absolute path under that tree. Promotion releases the worktree, so a
    replay of the recorded text either cannot start — ``env`` reports a removed
    directory with status 125, which a reader takes for the gate failing — or,
    while the tree survives, measures a stale copy of the repository instead of
    the tree that ships. Both are the wrong tree, so every recorded root is
    rewritten to the checkout being replayed.

    A match is taken only at a whole path segment: the character after the root
    must end the token or be a separator, so a root that is a string prefix of
    a longer path is left alone. A root that already resolves to the checkout
    is skipped, so a re-run against the tree the gate ran in is byte-identical
    to the recorded text. Returns the command to execute beside the roots the
    rewrite actually replaced.
    """
    rewritten: list[str] = []
    text = str(command or "")
    checkout_text = str(checkout)
    for raw in roots:
        candidate = str(raw or "").strip().rstrip("/")
        if not candidate:
            continue
        try:
            already = Path(candidate).resolve() == checkout
        except (OSError, RuntimeError, ValueError):
            already = False
        if already:
            continue
        pattern = re.compile(re.escape(candidate) + r"(?=$|[/\s'\"])")
        text, replacements = pattern.subn(checkout_text, text)
        if replacements:
            rewritten.append(candidate)
    return text, tuple(rewritten)


def _recorded_gate_seconds(
    run_id: str, gate_check: Mapping[str, Any] | None
) -> float | None:
    """The duration the promoted run's own gate log records, in seconds, or None.

    The log is read from the row's cited path when that resolves, and from the
    copy promotion preserves under the run directory beside it otherwise, so a
    run promoted on a machine that released the worktree still carries a
    duration. A log that is absent, unreadable, or carries no runner duration
    reports None rather than a number, and None keeps the fixed default bound:
    an unmeasured duration is not a zero, and a zero would derive a bound no
    gate could meet.
    """
    candidates: list[Path] = []
    if isinstance(gate_check, Mapping):
        raw = str(gate_check.get("log_path") or "").strip()
        if raw:
            candidates.append(Path(raw).expanduser())
    candidates.append(run_dir(run_id) / _PRESERVED_GATE_LOG_NAME)
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        matches = _GATE_LOG_DURATION.findall(text)
        if matches:
            try:
                return float(matches[-1])
            except ValueError:
                continue
    return None


def _replay_bound(
    timeout_seconds: float | None,
    recorded_gate_seconds: float | None,
) -> tuple[float, str]:
    """The bound a re-run executes under, and which input set it.

    An explicit timeout is taken as given: a caller who names a bound has
    judged the gate for itself. Otherwise a recorded gate duration derives one
    with headroom, held between the historical default and the ceiling, and a
    run whose log records no duration keeps the default. The source is
    returned beside the value so the recorded report can say which of the
    three applied: a bound a reader cannot trace to an input is a number they
    cannot act on when a replay times out.
    """
    if timeout_seconds is not None:
        return float(timeout_seconds), "explicit"
    if recorded_gate_seconds is not None and recorded_gate_seconds > 0:
        derived = recorded_gate_seconds * _REPLAY_BOUND_HEADROOM
        clamped = min(
            max(derived, _REPLAY_BOUND_DEFAULT_SECONDS),
            _REPLAY_BOUND_CEILING_SECONDS,
        )
        return clamped, "derived"
    return _REPLAY_BOUND_DEFAULT_SECONDS, "default"


def _replay_cut_short_reason(
    *,
    bound_seconds: float,
    bound_source: str,
    elapsed_seconds: float,
) -> str:
    """The statement a re-run stopped by its bound leaves behind.

    It names the bound, which input set it, and the seconds the replay ran
    before it was stopped, so the same sentence serves the report's ``reason``,
    the finding, and the log's cut-short line: a reader who has only the log can
    tell a stopped replay from one that ran and printed nothing.
    """
    origin = {
        "explicit": "named by the caller",
        "derived": "derived from the run's recorded gate duration",
        "default": "the default, as no gate duration is recorded",
    }[bound_source]
    return (
        f"the gate did not finish within the {bound_seconds:g}s re-run bound "
        f"({origin}) and was stopped after {elapsed_seconds:.2f}s"
    )


def rerun_gate_at_integrated_revision(
    *,
    repository: Path,
    gate_check: Mapping[str, Any] | None,
    base_verdict: str = "passed",
    integrated_revision: str = "HEAD",
    timeout_seconds: float | None = None,
    command: str | None = None,
    changed_paths: Sequence[str] | None = None,
    worktree_roots: Sequence[str | Path] = (),
    replay_log_path: str | Path | None = None,
    recorded_gate_seconds: float | None = None,
    run: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Reserve a caller's log before running the integrated-revision check."""
    with contextlib.ExitStack() as stack:
        stream = None
        if replay_log_path is not None:
            path = Path(replay_log_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            stream = stack.enter_context(path.open("x", encoding="utf-8"))
        return _rerun_gate_at_integrated_revision(
            repository=repository,
            gate_check=gate_check,
            base_verdict=base_verdict,
            integrated_revision=integrated_revision,
            timeout_seconds=timeout_seconds,
            command=command,
            changed_paths=changed_paths,
            worktree_roots=worktree_roots,
            replay_log_path=replay_log_path,
            recorded_gate_seconds=recorded_gate_seconds,
            run=run,
            replay_log_stream=stream,
        )


def _rerun_gate_at_integrated_revision(
    *,
    repository: Path,
    gate_check: Mapping[str, Any] | None,
    base_verdict: str = "passed",
    integrated_revision: str = "HEAD",
    timeout_seconds: float | None = None,
    command: str | None = None,
    changed_paths: Sequence[str] | None = None,
    worktree_roots: Sequence[str | Path] = (),
    replay_log_path: str | Path | None = None,
    recorded_gate_seconds: float | None = None,
    run: Callable[..., Any] | None = None,
    replay_log_stream: IO[str] | None = None,
) -> dict[str, Any]:
    """Re-run one gate against the tree that ships, and compare its verdict.

    A worker's gate runs against the base revision its worktree branched from,
    so a coordinator may name the merged revision while the checkout has moved
    on past it: bookkeeping commits land on the branch, and refusing every
    checkout that is not exactly the integrated revision sends the coordinator
    to re-check-out a tree the gate does not depend on. The re-run therefore
    also accepts a checkout the integrated revision is an ancestor of, but only
    when none of the run's own changed paths differs between the two — the
    extra commits are then unable to change what the gate measures. A checkout
    whose extra commits touch one of those paths is refused, and a checkout
    whose paths cannot be compared at all is refused too — whether the run
    states no paths or the comparison itself fails — because an unknown scope
    is not an empty one. ``changed_paths_differing`` reports the comparison's
    result: the differing paths, an empty list for a comparison that ran and
    found none, and null for one that was never taken.

    The command is executed only when the repository's tree is acceptable: a
    run against any other tree verifies the wrong tree, so it never executes
    and the reason is stated. The base verdict is taken as given — it is the
    gate the run already recorded, which this check tests rather than
    re-creates.

    A gate that did not run, or did not finish within the bound, is reported
    as ``not-run`` with its reason, never as passed: an unmeasured re-run must
    not read as a verified one.

    ``ok`` is true only when the re-run finished and passed. A re-run that
    exits by timeout, or otherwise ends without a status, reports ``ok: false``
    with a finding naming the timeout and the seconds it ran before it was cut
    short, so the one field a caller reads first cannot call an unmeasured
    re-run a success. Its log carries a ``# cut short:`` line saying the bound
    stopped it rather than ending on header lines a reader takes for a gate
    that printed nothing. A re-run that completes keeps its exit status,
    verdict and finding unchanged, and reports ``ok: false`` when that verdict
    is failed, so the first field a caller reads answers whether the merged
    tree passed rather than only whether the command returned.

    The bound the re-run executes under resolves from three inputs, and the
    report names which applied and its value: an explicit ``timeout_seconds``
    as given (``explicit``); otherwise the duration in
    ``recorded_gate_seconds``, the run's own gate log read by the caller, with
    headroom and held between the historical default and a ceiling
    (``derived``); otherwise the historical default (``default``). A run whose
    gate legitimately took longer than the default is therefore replayed
    under a bound that fits it rather than reported ``not-run`` forever.

    An explicit ``command`` is run in place of the run's stored gate command,
    so a caller can measure a wider suite — a whole-repository one — than the
    node's own gate, and can do so on a run that stored none. The report names
    the command actually executed and whether it came from the option or the
    stored row, so a reader can tell a supplied command from the recorded one.

    A recorded command routinely pins the worker's own worktree — ``env -C
    <worktree>`` decides where the gate runs and its test files are named by
    absolute path under that tree — and promotion releases that worktree, so
    replaying the text verbatim either cannot start (``env`` reports a removed
    directory with status 125, which a reader takes for the gate failing) or
    measures a stale copy of the repository instead of the tree that ships.
    Each root in ``worktree_roots`` is therefore rewritten to the checkout
    being replayed before the command executes, and ``worktree_roots_rewritten``
    names the ones the rewrite replaced.

    The command's program is resolved before delivery to the shell, because a
    worker records its environment interpreter relatively — ``.venv/bin/python``
    — and the merged-head tree may hold no such link. A relative spelling that
    resolves against the checkout, one of the recorded roots, a resolved
    ``.venv`` or the measuring interpreter is rewritten to the absolute path it
    found, and the report names the program, the seats it was looked in and the
    path it resolved to. A command whose program resolves nowhere is reported as
    a gate that did not start, naming the program and the tree it was looked for
    in, and never as a gate the merge changed; an exit status of 127 from the
    shell is read the same way.

    The re-run's own output is kept when ``replay_log_path`` is given: the
    command that ran, the captured stdout and stderr, and the exit status go to
    that path under a header naming the revision, the tree, and the command,
    and ``log_path`` cites the file the text landed in. A replay whose output
    was discarded could only be read as an exit status — measured 2026-09-28, a
    replayed gate recorded exit 1 and neither the failing test ids nor the
    runner's stderr survived anywhere.
    """
    base = str(base_verdict).strip().lower()
    if base not in ledger.GATE_VERDICTS:
        raise CrewError(
            f"base gate verdict {base_verdict!r} is not one of "
            f"{', '.join(ledger.GATE_VERDICTS)}; the base verdict is the gate "
            "the run already recorded, which this re-run is compared against"
        )
    stored_command = str((gate_check or {}).get("command") or "").strip()
    bound_seconds, bound_source = _replay_bound(timeout_seconds, recorded_gate_seconds)
    supplied = str(command or "").strip()
    command = supplied or stored_command
    command_source = "option" if supplied else ("stored" if stored_command else None)
    integrated = _commit_canonical_id(repository, str(integrated_revision))
    checkout = _commit_canonical_id(repository, "HEAD")
    on_integrated = bool(integrated and checkout and integrated == checkout)
    descends = bool(
        not on_integrated
        and integrated
        and checkout
        and _revision_is_ancestor(repository, integrated, checkout)
    )
    differing = (
        _paths_differing_between(repository, integrated, checkout, changed_paths)
        if descends
        else None
    )
    report: dict[str, Any] = {
        "base_verdict": base,
        "integrated_verdict": "not-run",
        "integrated_revision": integrated or str(integrated_revision),
        "checkout_revision": checkout or "",
        "checkout_on_integrated_revision": on_integrated,
        "checkout_descends_from_integrated_revision": descends,
        "changed_paths_differing": list(differing) if differing is not None else None,
        "gate_command": command or None,
        "gate_command_source": command_source,
        "replay_bound_source": bound_source,
        "replay_bound_seconds": bound_seconds,
        "recorded_gate_seconds": recorded_gate_seconds,
        "ran": False,
        "gate_started": False,
        "gate_program": None,
        "gate_program_seats": [],
        "gate_program_source": None,
        "gate_program_rewritten": None,
        "missing_program": None,
        "measure_partition": None,
        "exit_status": None,
        "timed_out": False,
        "replay_elapsed_seconds": None,
        "ok": True,
        "log_path": None,
        "worktree_roots_rewritten": [],
        "reason": None,
        "finding": None,
    }
    replay_text: str | None = None
    #: The launcher's own line when the replayed command never started, so the
    #: finding below states an unmeasured replay rather than a merge divergence.
    unmeasured_line = ""
    prose = gate_command_prose(command)
    from reckon.crew.manifest_faults import (
        detached_submission,
        detached_submission_reason,
        gate_command_sentence,
    )

    sentence = gate_command_sentence(command) if command else None
    submission = detached_submission(command) if command else ""
    if not command:
        reason = "no gate command is stored to re-run"
    elif sentence is not None:
        reason = (
            f"the run records no runnable gate: the tests: line {sentence!r} is "
            "a sentence rather than a command. It reports the check's result "
            "instead of naming the program and arguments that produced it, so "
            "nothing was started here; running the description would report a "
            "failure the merged revision did not cause"
        )
    elif prose is not None:
        token_class, token = prose
        reason = (
            f"the gate command {command!r} carries a {token_class} ({token!r}), "
            "so it describes the check rather than running it. A shell cannot "
            "execute the description, and executing it would report a failure "
            "the integrated revision did not cause"
        )
    elif submission:
        report["detached_submission"] = submission
        reason = detached_submission_reason(command, submission)
    elif integrated is None:
        reason = (
            f"integrated revision {integrated_revision!r} does not resolve to "
            "a commit in the repository"
        )
    elif not checkout:
        reason = "the repository has no resolvable HEAD to run the gate against"
    elif not on_integrated and not descends:
        reason = (
            f"the checkout is at {checkout[:12]}, not the integrated revision "
            f"{integrated[:12]}, and does not descend from it: a gate run here "
            "would verify the wrong tree. Check the integrated revision out, "
            "or name the revision the checkout actually carries"
        )
    elif not on_integrated and differing is None:
        reason = (
            f"the checkout is at {checkout[:12]}, past the integrated revision "
            f"{integrated[:12]}, and the run's changed paths could not be "
            "compared between the two: either the run does not state what it "
            "changed or the comparison could not be taken, and an unknown "
            "comparison is not an empty one, so nothing establishes that the "
            "commits after the merge leave what the gate measures untouched. A "
            "gate run here would verify the wrong tree. Check the integrated "
            "revision out, or state the paths the run changed"
        )
    elif not on_integrated and differing:
        reason = (
            f"the checkout is at {checkout[:12]}, past the integrated revision "
            f"{integrated[:12]}, and the commits between them change "
            + ", ".join(differing[:5])
            + ": a gate run here would verify the wrong tree, because this "
            "run's merge moved past paths the gate measures. Check the "
            "integrated revision out, or re-run the gate on a checkout whose "
            "changed paths are unchanged"
        )
    else:
        reason = None
        checkout_root = Path(repository).expanduser().resolve()
        report["checkout_tree"] = str(checkout_root)
        report["gate_program"] = None
        worktree_roots = (*worktree_roots, *recorded_gate_trees(gate_check))
        replayed, rewritten_roots = _rewrite_worktree_roots(
            command, roots=worktree_roots, checkout=checkout_root
        )
        report["worktree_roots_rewritten"] = list(rewritten_roots)
        resumed = resolve_gate_program(
            replayed,
            tree=checkout_root,
            roots=worktree_roots,
            interpreter=sys.executable,
        )
        report["gate_program"] = resumed["program"]
        report["gate_program_seats"] = list(resumed["seats"])
        report["gate_program_source"] = resumed["source"]
        if resumed["program"] is not None and resumed["resolved"] is None:
            report["missing_program"] = resumed["program"]
            reason = _program_not_found_reason(resumed, tree=checkout_root)
            header = _replay_log_header(
                replay_command=replayed,
                checkout=checkout_root,
                checkout_revision=report["checkout_revision"],
                integrated_revision=report["integrated_revision"],
            )
            written = _write_replay_log(
                replay_log_path,
                stream=replay_log_stream,
                header=header,
                output=f"# not started: {reason}",
                exit_status=None,
            )
            if written is not None:
                report["log_path"] = str(written)
        elif resumed["resolved"]:
            replayed = rewrite_gate_program(
                replayed, resumed["program"], resumed["resolved"]
            )
            report["gate_program_rewritten"] = resumed["resolved"]

        if reason is None:
            landing = _replay_landing(checkout_root)
            declared = str(landing.get("measure_partition") or "").strip()
            selected = ""
            executor = run or subprocess.run
            job_log: Path | None = None
            environment: dict[str, str] | None = None
            if declared:
                from reckon.crew.landing_measure import (
                    gate_bound_seconds,
                    partition_submission,
                )

                job_log = _replay_job_log(replay_log_path)
                # The job's own bound may exceed the one this replay resolved,
                # because a gate profile's default time is the shortest bound
                # its job may carry. Waiting for the shorter figure would kill
                # a job the scheduler was still running and report the kill as
                # the gate's timeout, so the wait follows the job's bound.
                job_bound_seconds = gate_bound_seconds(
                    {"landing": landing}, declared, bound_seconds
                )
                selected, argv, environment = partition_submission(
                    script=_partition_replay_script(replayed),
                    partition=declared,
                    long_partition=str(
                        landing.get("measure_long_partition") or "rigel"
                    ),
                    bound_seconds=job_bound_seconds,
                    chdir=checkout_root,
                    log_path=job_log,
                    config={"landing": landing},
                )
                timeout = job_bound_seconds + _PARTITION_SUBMISSION_SLACK_SECONDS
                report["replay_job_bound_seconds"] = job_bound_seconds
            else:
                argv = ["sh", "-c", replayed]
                timeout = bound_seconds
            report["measure_partition"] = selected or "in-place"
            header = _replay_log_header(
                replay_command=replayed,
                checkout=checkout_root,
                checkout_revision=report["checkout_revision"],
                integrated_revision=report["integrated_revision"],
                rewritten_roots=rewritten_roots,
                partition=selected,
            )
            report["gate_started"] = True
            started = time.monotonic()
            try:
                result = executor(
                    argv,
                    cwd=str(checkout_root if job_log is not None else repository),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    check=False,
                    timeout=timeout,
                    **({"env": environment} if environment is not None else {}),
                )
            except subprocess.TimeoutExpired as expired:
                elapsed = time.monotonic() - started
                report.update(ran=True, timed_out=True, replay_elapsed_seconds=elapsed)
                partial = expired.output if isinstance(expired.output, str) else ""
                if job_log is not None and environment is not None:
                    # sbatch --wait prints the id before waiting; stop that job only.
                    identifier = re.match(r"^(\d+)(?:;[^\n]*)?(?:\n|$)", partial)
                    if identifier:
                        executor(
                            ["scancel", identifier.group(1)],
                            cwd=str(checkout_root),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            text=True,
                            check=False,
                            timeout=30,
                            env=environment,
                        )
                written = _write_replay_log(
                    replay_log_path,
                    stream=replay_log_stream,
                    header=header,
                    output=partial,
                    exit_status=None,
                    cut_short=_replay_cut_short_reason(
                        bound_seconds=report.get(
                            "replay_job_bound_seconds", bound_seconds
                        ),
                        bound_source=bound_source,
                        elapsed_seconds=elapsed,
                    ),
                )
                if written is not None:
                    report["log_path"] = str(written)
                replay_text = partial
            else:
                report["ran"] = True
                if job_log is not None:
                    # The job's own log is the durable copy; the submission's
                    # stdout carries only the job id and whatever the scheduler
                    # printed. Its terminal receipt is the status this replay
                    # reports, because a client-side return code cannot tell a
                    # finished job from one the scheduler stopped, and a job that
                    # never reached its command leaves no receipt at all — that is
                    # an unmeasured replay, not a passing one.
                    replay_text = (
                        job_log.read_text(encoding="utf-8", errors="replace")
                        if job_log.exists()
                        else ""
                    )
                    receipt = _job_log_receipt(replay_text)
                    status = receipt if receipt is not None else _UNREADABLE_JOB_STATUS
                else:
                    replay_text = result.stdout or ""
                    status = result.returncode
                report["exit_status"] = status
                written = _write_replay_log(
                    replay_log_path,
                    stream=replay_log_stream,
                    header=header,
                    output=replay_text,
                    exit_status=status,
                )
                if written is not None:
                    report["log_path"] = str(written)
                    report["integrated_verdict"] = "passed" if status == 0 else "failed"
                elif status == 0:
                    report["integrated_verdict"] = "passed"
                else:
                    # A replay that exited non-zero and wrote no log produced no
                    # evidence a reader can open. That is a failure of the replay
                    # itself, not a verdict on the run's code: recording it as the
                    # run's failure would charge the delivery for a measurement
                    # nobody can read.
                    report["integrated_verdict"] = "not-run"
                    report["replay_failure"] = (
                        f"the replay exited {status} and wrote no log, so its "
                        "output cannot be read as a verdict on the run"
                    )
                from reckon.crew.landing_measure import (
                    MERGED_GATE_COULD_NOT_START,
                    could_not_start_line,
                )

                unstarted = could_not_start_line(
                    replay_text, status, _control_failure_ids(replay_text)
                )
                if unstarted:
                    # The launcher never ran the command, so nothing was
                    # measured here. Reporting a failed gate would charge the
                    # merge for a command this tree cannot start, so the replay
                    # is unmeasured and the command is what a coordinator is
                    # sent to.
                    unmeasured_line = unstarted
                    report["gate_started"] = False
                    report["integrated_verdict"] = "not-run"
                    report["replay_failure"] = (
                        f"{MERGED_GATE_COULD_NOT_START}: "
                        f"the gate command {replayed!r} printed {unstarted!r}, so "
                        "nothing was measured at the merged head. Make the command "
                        "runnable from the repository, for example by declaring "
                        "one with `reckon crew declare-gate`"
                    )
                if status == _SHELL_PROGRAM_NOT_FOUND_STATUS:
                    # 127 is a gate that never started, not a gate that ran and
                    # failed: the shell could not find the program it was told to
                    # start. Charging that to the merge sends a coordinator to
                    # the code for a missing file.
                    missing = _not_found_program(replay_text) or report.get(
                        "gate_program"
                    )
                    report["gate_started"] = False
                    report["missing_program"] = missing
                    report["integrated_verdict"] = "not-run"
                    reason = _program_not_found_reason(
                        {
                            "program": missing,
                            "seats": report.get("gate_program_seats") or [],
                        },
                        tree=checkout_root,
                        exit_status=status,
                    )
                    report["replay_failure"] = reason
    if reason is not None:
        report["reason"] = reason
    elif report.get("replay_failure"):
        report["reason"] = str(report["replay_failure"])
    elif report["timed_out"]:
        report["reason"] = _replay_cut_short_reason(
            bound_seconds=report.get("replay_job_bound_seconds", bound_seconds),
            bound_source=bound_source,
            elapsed_seconds=report["replay_elapsed_seconds"],
        )
    report["finding"] = _merged_gate_finding(
        report["base_verdict"],
        report["integrated_verdict"],
        integrated_revision=report["integrated_revision"],
        exit_status=report["exit_status"],
        reason=report["reason"],
        failure_ids=tuple(sorted(_control_failure_ids(replay_text)))
        if replay_text
        else (),
        timed_out=report["timed_out"],
        replay_elapsed_seconds=report["replay_elapsed_seconds"],
        not_started=report.get("missing_program") is not None,
        missing_program=report.get("missing_program"),
        tree=report.get("checkout_tree"),
    )
    if unmeasured_line:
        report["finding"] = {
            "base_verdict": "passed",
            "integrated_verdict": "not-run",
            "integrated_revision": report["integrated_revision"],
            "exit_status": report["exit_status"],
            "reason": report["reason"],
            "message": (
                "the gate could not be started at the merged revision "
                f"{report['integrated_revision'][:12]}: the command printed "
                f"{unmeasured_line!r}, so nothing was measured at the merged head. "
                "This is not a finding about the merge. Make the gate command "
                "runnable from the repository, for example by declaring one with "
                "`reckon crew declare-gate`"
            ),
            "gate_not_started": True,
        }
    # ``ok`` reads the verdict, not the measurement: only a replay that finished
    # and passed is a success. A replay cut short by the bound, or one that never
    # started, produced no status; one that completed failing carries a red
    # verdict. A caller taking ok at its word on either would conclude the
    # opposite of the fact.
    report["ok"] = report["integrated_verdict"] == "passed"
    return report


# The file name each declared invariant's replay log is written under, in the
# run directory beside the suite replay's own log. Named from the invariant's
# id so a reader told which invariant failed can open exactly its log, and a
# second run of the same check gets its own log.
def _domain_check_log_name(invariant_id: str) -> str:
    safe = "".join(
        character if character.isalnum() or character in "-_" else "-"
        for character in str(invariant_id)
    )
    return f"domain-check-{safe or 'invariant'}.log"


def replay_domain_invariant_checks(
    *,
    invariants: Sequence[Any],
    repository: Path,
    replay_directory: str | Path,
    integrated_revision: str = "HEAD",
    timeout_seconds: float | None = None,
    changed_paths: Sequence[str] | None = None,
    worktree_roots: Sequence[str | Path] = (),
    recorded_gate_seconds: float | None = None,
    run: Callable[..., Any] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Run each declared invariant's check through the promotion replay.

    A repository declares, beside each domain rule, the command whose zero exit
    means the rule holds. The command is run here through the same replay the
    project's suite command goes through — ``sh -c`` in the repository under one
    bound, with the worker's own worktree roots rewritten and the output kept in
    the run directory — so a check that overruns its bound is reported as a
    timeout rather than hanging the promotion, and its log lands beside the
    suite's. No second executor exists to drift from that one.

    Only invariants carrying a check are run: a rule stated without a command is
    a rule the brief and the review carry, and there is nothing to execute.
    Every check runs even after one fails, so an operator fixing a node learns
    every rule it breaks from one call. The rows name the invariant id, so a
    refusal can name the rule rather than the command.
    """
    directory = Path(replay_directory).expanduser()
    rows: list[dict[str, Any]] = []
    for invariant in invariants:
        command = str(getattr(invariant, "check", "") or "").strip()
        if not command:
            continue
        identifier = str(getattr(invariant, "id", "") or "")
        report = rerun_gate_at_integrated_revision(
            repository=repository,
            gate_check={"command": command},
            base_verdict="passed",
            integrated_revision=integrated_revision,
            timeout_seconds=timeout_seconds,
            command=command,
            changed_paths=changed_paths,
            worktree_roots=worktree_roots,
            replay_log_path=_unused_log_path(
                directory / _domain_check_log_name(identifier)
            ),
            recorded_gate_seconds=recorded_gate_seconds,
            run=run,
        )
        finding = report.get("finding")
        rows.append(
            {
                "id": identifier,
                "rule": str(getattr(invariant, "rule", "") or ""),
                "command": command,
                "ok": bool(report.get("ok")),
                "exit_status": report.get("exit_status"),
                "timed_out": bool(report.get("timed_out")),
                "log_path": report.get("log_path"),
                "replay_bound_seconds": report.get("replay_bound_seconds"),
                "detail": str(report.get("reason") or " ")
                if report.get("ok")
                else str(
                    report.get("reason")
                    or (finding.get("detail") if isinstance(finding, Mapping) else "")
                    or "the check did not pass"
                ),
            }
        )
    return tuple(rows)


def domain_check_refusal_text(rows: Sequence[Mapping[str, Any]]) -> str:
    """Name every failing declared check, its rule and the log to open.

    The text is what a promotion refusal carries, so it names the invariant by
    id — the handle the repository's own flight config uses — and points at the
    captured output rather than paraphrasing it.
    """
    failed = [row for row in rows if not row["ok"]]
    lines = [
        f"invariant {row['id']!r}: {row['detail']}"
        + (f"; log: {row['log_path']}" if row.get("log_path") else "")
        for row in failed
    ]
    return "; ".join(lines)


def record_gate_rerun_at_integrated_revision(
    *,
    project: str,
    run_id: str,
    repository: Path,
    integrated_revision: str = "HEAD",
    timeout_seconds: float | None = None,
    root: str | Path | None = None,
    command: str | None = None,
) -> dict[str, Any]:
    """Production caller: re-run a run's gate at the integrated revision and record it.

    A run's gate is measured at the base its worktree branched from, so a
    contract that lands after that base never binds the run; only the merged
    tree can tell whether a base-green gate still holds. This is the surface a
    coordinator reaches after merging: it reads the run's stored gate command
    and base verdict from its committed ledger row, re-runs that command
    against the merged checkout, writes the full re-run report back onto the
    run's ledger row (finding present or absent, so a reader sees the merged
    tree was re-checked either way), keeps the shadow store in agreement, and
    commits the edit in one landing.

    A ``command`` supplied here replaces the stored gate command for the
    re-run, so a coordinator can measure a suite wider than the node's own
    gate — or measure a run that stored no gate command at all — against the
    merged head. The report records which command ran and whether it came from
    the option or the stored row. An omitted ``timeout_seconds`` derives the
    re-run bound from the duration the run's own gate log records, so a gate
    that legitimately ran longer than the fixed default is replayed under a
    bound that fits it; an explicit value is taken as given. Either way the
    report records which bound applied and its value. A stored command that pins the worker's
    released worktree has that root rewritten to the checkout being replayed,
    so a gate that ran correctly in its worker's tree is not recorded as
    failing here because the directory it named is gone. The re-run's captured
    output is written under this run's directory beside the preserved gate log
    and its path is recorded on the report, so a failure carries the text that
    explains it rather than only an exit status. The payload's ``ok`` reports
    whether the re-run finished and passed, so a replay cut short by its bound
    and a gate the merged tree fails both reach a coordinator as failures
    rather than as successes.
    """
    checkout = Path(repository).expanduser().resolve()
    ledger_root = root if root is not None else checkout
    probe = _git(checkout, "rev-parse", "--is-inside-work-tree", check=False)
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        raise CrewError(
            f"run {run_id!r} gate cannot be re-run at the integrated revision: "
            f"{checkout} is not a git worktree, so the recorded report could not "
            "be committed; run `reckon crew verify-gate` against a checkout that "
            "is a git worktree"
        )
    data, version = ledger.load(project, root=ledger_root)
    # The row is looked up across the union — a promoted run's row may sit in
    # its own file — while the write below carries the aggregate's own rows.
    # Writing the union back would copy every per-run row into the tracked
    # aggregate beside the file that already holds it, which the writer refuses.
    aggregate, _aggregate_version = ledger.load_aggregate(project, ledger_root)
    row = next(
        (item for item in data["runs"] if str(item.get("run_id") or "") == run_id),
        None,
    )
    if row is None:
        raise CrewError(
            f"run {run_id!r} has no row in the {project!r} ledger, so its gate "
            "cannot be re-run at the integrated revision; a promoted run's gate "
            "comes from its committed row. Run `reckon crew complete --run "
            f"{run_id}` to promote it first, then rerun this"
        )
    stored_gate_check = row.get("gate_check")
    recorded_gate_seconds = _recorded_gate_seconds(
        run_id,
        stored_gate_check if isinstance(stored_gate_check, Mapping) else None,
    )
    report = rerun_gate_at_integrated_revision(
        repository=checkout,
        gate_check=stored_gate_check
        if isinstance(stored_gate_check, Mapping)
        else None,
        base_verdict=str(row.get("gate") or "passed"),
        integrated_revision=integrated_revision,
        timeout_seconds=timeout_seconds,
        command=command,
        changed_paths=_cited_changed_paths(checkout, row.get("commits")),
        worktree_roots=_recorded_worktree_roots(row),
        replay_log_path=_unused_log_path(run_dir(run_id) / _REPLAY_GATE_LOG_NAME),
        recorded_gate_seconds=recorded_gate_seconds,
    )
    record_path = ledger.run_path(project, run_id, ledger_root)
    if record_path.is_file():
        _update_run_record(record_path, run_id, {"integrated_gate_check": report})
        new_version = None
    else:
        record_path = ledger.ledger_path(project, ledger_root)
        patched = [dict(item) for item in aggregate["runs"]]
        for index, item in enumerate(patched):
            if str(item.get("run_id") or "") == run_id:
                patched[index]["integrated_gate_check"] = report
                break
        new_version = ledger.write(
            project, {**data, "runs": patched}, version, ledger_root
        )
    from reckon import run_store

    store_synopsis = run_store.import_ledger(project, root=ledger_root)
    landing = _commit_landing_writes(
        run_id=run_id,
        verdict=str(report.get("integrated_verdict") or "not-run"),
        checkout=checkout,
        paths=[record_path],
        subject=f"record({run_id}): re-run gate at integrated {integrated_revision}",
        body=(
            "Re-run the run's stored gate command against the merged tree and "
            "record the report on its ledger row, so a gate the integrated "
            "revision no longer satisfies is recorded against the run rather "
            "than only printed."
        ),
    )
    landing_check = _report_landing_check(landing)
    return {
        "run_id": run_id,
        "project": project,
        "ledger_path": str(record_path),
        "ledger_version": new_version,
        "checkout_on_integrated_revision": report.get(
            "checkout_on_integrated_revision"
        ),
        "checkout_revision": report.get("checkout_revision"),
        "report": report,
        # The CLI publishes this payload behind its own success flag, so a
        # replay that measured nothing must carry the failure here or the
        # caller reads ok on a check that never produced a status.
        "ok": report["ok"],
        "finding": report.get("finding"),
        "landing": landing,
        # A reversal another session staged and a post-commit mismatch leave
        # the checkout wrong while the re-run itself succeeded, so the landing
        # check reaches stderr and this receipt rather than only the record.
        "landing_check": landing_check,
        "store_synopsis": store_synopsis,
    }


from reckon.crew.promotion_checks import (
    _control_failure_ids,
)
from reckon.crew.promotion_evidence import (
    _commit_canonical_id,
)
from reckon.crew.promotion_release import (
    _update_run_record,
)
from reckon.crew.promotion_scope import (
    _commit_landing_writes,
    _report_landing_check,
    _revision_is_ancestor,
)
