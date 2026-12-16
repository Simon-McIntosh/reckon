"""Measure a delivered run's suite before the landing pass lands it.

The landing pass lands a delivered implementation run only when the run's own
suite shows no regression the base revision did not already show. Three
readings decide it:

* the run's armed command, run at the base revision and at the delivered head;
* the importer population — the test files importing each module the run
  changed — run at both revisions in parallel;
* every test id that fails at the head and not at the base, re-run alone three
  times at each revision, so a flake is told apart from a regression.

An id is a regression when it fails at the head more often than at the base.

The armed command is written the way a shell reads it: leading ``NAME=value``
tokens set the environment every arm runs under, and ``{node_test_files}``
stands for the node's own fenced test files. Both are resolved before any arm
starts. The base tree is given the ``.venv`` link a provisioned worktree
carries, so a command naming the project's interpreter by a relative path can
start there, and the node's test files the base revision lacks are copied in
from the head so the base arm measures the test the node added.

Every subprocess the measurement starts — the suite arms, the isolated re-runs
and the base checkout's git worktree calls — carries a wall-clock bound. A run
that exceeds it is unmeasurable rather than failing, so the landing is refused
and nothing is read from a partial log.

An arm's bound is not a fixed figure: it is sized from what the arms have taken
before. Every arm records its elapsed seconds and the number of files it read,
so the stored measurements give a project's seconds per file, and an arm whose
population is bigger than the bound anticipated — or whose host is slower than
it was — gets a bound that follows its own history. A project with no history
falls back to the configured floor.
"""

from __future__ import annotations

import ast
import contextlib
import getpass
import hashlib
import inspect
import io
import json
import math
import os
import re
import shlex
import shutil
import socket
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import wraps
from pathlib import Path
from typing import Any

from reckon import ledger
from reckon.clones import changed_paths
from reckon.crew.dispatch_launch import worker_scratch_root
from reckon.crew.node import CrewError, duration_refusal, parse_duration
from reckon.crew.review import failure_ids_covered

#: How many times an added id is re-run alone at each revision.
REPEATS = 3

#: Parallelism for the importer population.
POPULATION_WORKERS = 8

#: How many population files one scheduler job may read before the population
#: is divided across several jobs. A population at or below this size runs as
#: one job, exactly as it always has. The figure is a flight setting under
#: ``landing.population_job_files``.
DEFAULT_POPULATION_JOB_FILES = 400

#: The longest wall clock one population job is estimated to carry, in seconds.
#: A population whose measured rate projects past this is divided even when its
#: file count alone fits one job, because a population that is small but slow
#: does not finish inside one job's bound. Read from
#: ``landing.population_job_seconds``.
DEFAULT_POPULATION_JOB_SECONDS = 1800.0

#: Wall-clock bound for one measurement subprocess, in seconds. A flight config
#: may retune it under ``landing.measure_timeout_seconds``; this is the floor a
#: project with no measurement history is bounded by, and it is deliberately
#: modest so an unreadable arm releases the landing worker promptly.
DEFAULT_MEASURE_TIMEOUT_SECONDS = 600.0

# mktemp creates a private directory beneath this node-local root.
NODE_LOCAL_TEMP_ROOT = "/tmp"  # noqa: S108

#: The shell function a gate or landing job runs from its EXIT trap to release
#: the scratch tree it built. It reports one line naming how many paths it
#: removed, and names the paths it could not remove, so a job log carries the
#: account without growing by one line per removed file. A tree of 1,000
#: entries adds a single line where the per-path listing added 1,000.
SCRATCH_CLEANUP_FUNCTION = """clear_scratch() {
    if [ -z "${scratch:-}" ] || [ ! -e "$scratch" ]; then return 0; fi
    total=$(find "$scratch" -mindepth 1 2>/dev/null | wc -l | tr -d ' ')
    errors=$(rm -rf "$scratch" 2>&1) || true
    if [ -z "$errors" ]; then
        printf 'scratch cleanup: removed %s paths\\n' "$total"
        return 0
    fi
    failed=$(printf '%s\\n' "$errors" | wc -l | tr -d ' ')
    printf '%s\\n' "$errors" | head -n 4
    printf 'scratch cleanup: removed %s of %s paths, %s could not be removed\\n' \\
        "$((total - failed))" "$total" "$failed"
}"""

#: How many times a population's own measured seconds per file an arm's bound
#: is. A bound of one multiple would time out an arm that simply repeated its
#: last reading, so the multiple leaves room for a busier host while still
#: bounding the arm.
BOUND_MULTIPLE = 2.0

#: A line a failing test runner reports its failing id on.
_FAILED_ID = re.compile(r"^(?:FAILED|ERROR)[ \t]+(\S+)", re.MULTILINE)

#: The receipt a partitioned arm's own EXIT trap prints. The scheduler writes
#: lines of its own after it — an ``srun: error: … Exited with exit code N``
#: line, for one — so the receipt is read on its own line and not as the log's
#: last one. The last match wins: a line the suite itself printed earlier is
#: superseded by the trap's own, which is written after everything the arm ran.
_EXIT_RECEIPT = re.compile(r"^EXIT=(\d+)[ \t]*$", re.MULTILINE)

#: The sentence a partitioned arm prints when a test file its tree lacked could
#: not be carried from the revision asked for it, with both facts in the line.
_TREE_BUILD_REFUSAL = re.compile(
    r"^cannot build the measurement tree: .*$", re.MULTILINE
)

#: The line the scheduler writes when it stops a job at its own time limit. A
#: job cancelled that way never reaches the EXIT trap its script set, so its
#: log carries no receipt and the scheduler's line is the only account of why
#: the arm has no result.
_TIME_LIMIT_CANCEL = re.compile(
    r"^(?:slurmstepd: error|srun: error):.*(?:DUE TO TIME LIMIT|Time limit exceeded)",
    re.IGNORECASE | re.MULTILINE,
)

#: The job id a scheduler line names, for a cancellation whose submission's
#: printed id cannot be read. A step cancelled by the time limit is named by
#: ``STEP <job>.<step>``, and the STEP id's integer part is the job.
_SCHEDULER_JOB = re.compile(r"\b(?:JOB|STEP) (\d+)\b")

#: The words a node's own storage writes when it cannot supply the space a
#: suite needs. They say nothing on their own about where the line came from: a
#: test is free to assert on a message mentioning "no space left on device",
#: and that failure is the code's, not the node's.
_STORAGE_ERROR = re.compile(
    r"no space left on device"
    r"|disk quota exceeded"
    r"|\bENOSPC\b"
    r"|could not create numbered dir with prefix .* after \d+ tries",
    re.IGNORECASE,
)

#: The sources a storage phrase is believed from: pytest's own setup-error
#: summary line (which a test's ``FAILED`` message never is), and the arm's own
#: tree set-up, whose tools print their failure as ``tar: …`` or ``fatal: …``.
#: A phrase anywhere else — in a traceback, in an assertion, in a test's name —
#: is the suite's own report on the code and is read as a failure.
_STORAGE_SOURCE = re.compile(
    r"^(?:"
    r"ERROR\s+\S"
    r"|fatal:"
    r"|(?:tar|git|gzip|unzip|zstd|xz|mktemp|mkdir|cp|install)[!:]"
    r")"
)

#: The header a partitioned arm prints before it builds its tree: the revision
#: it is measuring, the node it was placed on and the tree it will unpack there.
#: The node is what a sweep after the arm needs, because the lander cannot see a
#: compute node's process table from where it runs, and the tree is the path a
#: delayed sweep must find. Printed before extraction so a job that dies while
#: unpacking still names both.
_ARM_HEADER = re.compile(
    r"^# revision: (?P<revision>\S+)\n"
    r"# host: (?P<host>\S+)\n"
    r"# tree: (?P<tree>\S+)[ \t]*$",
    re.MULTILINE,
)

#: The command header is printed only once the tree exists and the test command
#: is about to run, so its absence beside a receipt is what separates a job that
#: failed in its own setup from a suite that ran and exited non-zero.
_ARM_COMMAND_HEADER = re.compile(r"^# command: ", re.MULTILINE)
_ARM_HEADER_LINE = re.compile(r"^# (?:revision|host|tree|command):")

#: The token an armed command carries in place of the node's own test files.
_SCOPED_PLACEHOLDER = "{node_test_files}"

#: Refusals a delivery reproduces at any head, armed command and primary: only a
#: change to the delivery's own scope can make them readable, so the landing
#: pass holds the measurement rather than run it again. The hold reads these
#: constants, so the text it matches cannot drift from the text raised.
REASON_ARMED_NO_SUITE_COMMAND = "the run armed no suite command"
REASON_NO_NODE_TEST_FILES = (
    "the armed command measures the node's own test files, and the node names none"
)
REASON_NO_BASE_REVISION = "the run records no base revision to compare against"
#: A command that never started in the landing tree: the scheduler refused its
#: script, the shell could not find a file it names, or the test runner rejected
#: the command. Nothing ran, so the same tree and command repeat it until one
#: of them moves.
REASON_GATE_COULD_NOT_START = "the gate command could not start in the landing tree"
REPRODUCIBLE_REFUSAL_REASONS = (
    REASON_ARMED_NO_SUITE_COMMAND,
    REASON_NO_NODE_TEST_FILES,
    REASON_NO_BASE_REVISION,
    REASON_GATE_COULD_NOT_START,
)

#: The tree a project keeps its documentation and its plan records in. A
#: delivery confined to it changes what a reader sees and what a plan says, not
#: the product a suite pair runs.
DOCUMENTATION_TREE = "docs"

#: The suffixes a prose file at the repository root may carry. A README or a
#: changelog beside the tree is the same kind of thing as a document under
#: ``docs/``: prose no runner imports and no test loads as data. Only these
#: suffixes are recognised, so a root file this code cannot place outside the
#: product — a data fixture, a script, a lock file — stays a measured input.
ROOT_DOCUMENTATION_SUFFIXES = (".md", ".rst")


def _is_documentation_path(name: str) -> bool:
    """Whether one repository path is documentation no suite pair measures.

    A path under the documentation tree is documentation unless it is a Python
    file, which a runner can import. A prose file at the repository root is
    documentation for the same reason. Every other path is a measured input:
    the classifier places a path outside the product only on a positive answer.
    """
    if name.split("/", 1)[0] == DOCUMENTATION_TREE:
        return not name.endswith(".py")
    return "/" not in name and name.lower().endswith(ROOT_DOCUMENTATION_SUFFIXES)


#: The sentence a delivery that changes no measured input states in its record,
#: so a reader sees why no baseline and after pair was taken rather than an
#: absent measurement.
NO_MEASURED_INPUT_REASON = (
    "the delivered change touches none of the measured inputs — the product's "
    "source, its tests and its dependency pins — so no suite pair was taken"
)


def changes_no_measured_input(
    paths: Iterable[str], tree: Path | str | None = None
) -> bool:
    """Whether a delivery is confined to documentation, which no pair measures.

    The pair runs the tests, exercised by the product's source, against the
    environment its dependency pins build. Only a path this function can place
    outside all three is left out of the pair, so the rule fails toward
    measuring: a document under ``docs/`` or a prose file at the repository root
    is documentation, while a file anywhere else — a source module, a test, a
    pin, or a path this code cannot classify — is a measured input and the
    delivery is measured as before. A Python file under ``docs/`` is source a
    runner can import, so it is measured too. A delivery that changed nothing is
    not this case: the unchanged-run rule decides it.

    Given the delivered ``tree``, a Python file under ``docs/`` that no test in
    it imports or names, such as a figure's drawing script, is documentation
    too: no suite pair can measure it, so measuring it would only refuse the
    delivery for want of a test to run.
    """
    seen = False
    for path in paths:
        name = str(path).strip()
        while name.startswith("./"):
            name = name[2:]
        if not name:
            continue
        seen = True
        if _is_documentation_path(name):
            continue
        if (
            tree is not None
            and name.split("/", 1)[0] == DOCUMENTATION_TREE
            and not importer_population([name], Path(tree))
            and not _tests_name_path(name, Path(tree))
        ):
            continue
        return False
    return seen


def _tests_name_path(name: str, tree: Path) -> bool:
    """Whether any test in ``tree`` names ``name``, as a test running it by path would.

    A test can exercise a script without importing it, by running it or loading
    it from its path, and such a test names the file. An unreadable test tree
    counts as naming it, so the file stays measured.
    """
    tests_root = tree / "tests"
    if not tests_root.is_dir():
        return False
    needles = (name, Path(name).name)
    try:
        for path in tests_root.rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if any(needle in text for needle in needles):
                return True
    except OSError:
        return True
    return False


#: A leading ``NAME=value`` token, which is the arm's environment rather than
#: the program it starts.
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: The statuses a test runner exits when it collected no test at all: pytest
#: exits 4 when a named path does not exist and 5 when it collected nothing.
_NO_TESTS_COLLECTED_STATUSES = frozenset({4, 5})

#: Pytest's own statement that no test ran. A usage error also exits 4 but
#: states a usage line instead, so it is a command that could not be read
#: rather than a tree that holds none of the tests the command names.
_NO_TESTS_RAN = re.compile(r"(?mi)^(?:no tests ran\b|collected 0 items\b)")
_USAGE_ERROR = re.compile(r"(?mi)^ERROR: usage:")

#: The phrases a launcher or scheduler writes when it never started the command
#: it was given, so nothing ran and the exit status is the launcher's rather
#: than a verdict on the tree. Anchored to the writer's own line start: a test
#: is free to assert on these words inside a FAILED line or a traceback, and
#: that failure is the delivery's.
_COULD_NOT_START = (
    # sbatch refusing a script it cannot open: "sbatch: error: Unable to open
    # file gate_arm.sh", and its fatal form.
    re.compile(r"^sbatch: (?:error|fatal): Unable to open \S+"),
    # A scheduler flag or partition it cannot resolve is a submission failure,
    # not a command that could not start, and keeps its own reading.
    re.compile(
        r"^sbatch: (?:error|fatal): (?:.*: )?"
        r"(?:No such file or directory|command not found)\b"
    ),
    # The shell reporting a program or script it could not find:
    # "bash: missing.sh: No such file or directory", "sh: 1: gate.sh: not found"
    # and the "bash: line 1: ...: command not found" form.
    re.compile(
        r"^[^\s:]+: (?:line \d+: )?(?:\d+: )?[^\s:][^:\n]*: (?:No such file or directory|command not found|not found)\b"
    ),
    # An interpreter naming a script it cannot open.
    re.compile(r"^[^\s:]+: can't open file [^:]+: \[Errno 2\]"),
    # pytest could not read the command it was handed, and pytest could not
    # find a path the command names in this tree.
    re.compile(r"^ERROR: usage:"),
    re.compile(r"^ERROR: file or directory not found:"),
)

#: The prefixes the landing's own refusal carries for a measurement that
#: started (``unreadable``) and one that never started (``unmeasured``). The
#: distinction is what tells a coordinator to look at the command rather than
#: at the delivery, so it is stated in the guard text a reader opens.
UNREADABLE_GUARD_PREFIX = "landing measure unreadable: "
UNMEASURED_GUARD_PREFIX = "landing measure unmeasured: "

#: The phrase the merged-head gate's refusal carries when its command never
#: started, so the obligation can name the command instead of the worker.
MERGED_GATE_COULD_NOT_START = "merged-head gate could not start"


def collects_no_tests(output: str, exit_status: int | None) -> bool:
    """Whether one arm ran and collected no test at all.

    A landing arm's own tree may hold none of the tests its armed command
    names: the command is the run's, resolved in the run's worktree, and the
    landing re-runs it in the landing's tree, which need not carry those files.
    Pytest then collects nothing and exits 4 (a named path is absent) or 5 (it
    ran none), printing a summary that says so. That arm measured nothing
    rather than failing to be read, and the landing proceeds on the run's own
    recorded pair.

    A usage error is the same exit status and says nothing about the tree, so
    it is not read as an empty collection: the command itself could not be
    read, and the arm is refused as before.
    """
    if exit_status not in _NO_TESTS_COLLECTED_STATUSES:
        return False
    text = output or ""
    if _USAGE_ERROR.search(text):
        return False
    return bool(_NO_TESTS_RAN.search(text))


def could_not_start_line(
    output: str, exit_status: int | None, failure_ids: Sequence[str] = ()
) -> str:
    """The line a launcher wrote when it never started the command, or "".

    A command re-run in the landing tree may not start at all: the scheduler
    refuses a script the tree does not hold, a launcher reports a file the tree
    lacks, or pytest rejects the command's own arguments. Nothing ran, so the
    exit status says nothing about the code, and the arm must be read as
    unmeasured rather than failed — a reader sent to repair the delivery would
    be repairing the wrong thing.

    An arm that named failing test ids ran, whatever else it printed, so it is
    never unmeasured. The test runner's own collection errors name no id and
    are excluded by the patterns: those are a tree that could not load the
    code, which is the delivery's to answer.
    """
    if failure_ids or exit_status in (None, 0):
        return ""
    for line in (output or "").splitlines():
        stripped = line.strip()
        if any(pattern.match(stripped) for pattern in _COULD_NOT_START):
            return stripped
    return ""


def unmeasured_guard(guard: str) -> bool:
    """Whether a landing guard states a gate whose command never started."""
    text = str(guard or "")
    return UNMEASURED_GUARD_PREFIX in text or (
        MERGED_GATE_COULD_NOT_START in text.casefold()
    )


def unmeasured_reason(name: str, line: str) -> str:
    """The refusal an arm states when its command never started."""
    return f"could not start ({name} arm): {line}"


_RUN = subprocess.run
_SCHEDULER_RUN = subprocess.run

# The limit covers whole measurements, including their isolated re-runs.
MEASUREMENT_WIDTH_ENV = "RECKON_LANDING_MEASUREMENT_WIDTH"
DEFAULT_MEASUREMENT_WIDTH = 2
_ACTIVE_JOB_STATES = frozenset(
    {"PENDING", "RUNNING", "CONFIGURING", "COMPLETING", "SUSPENDED", "REQUEUED"}
)


#: The phrase every receipt refusal carries. The job that just ended writes its
#: receipt after the scheduler reports it completed, so a reader that arrives
#: between the two finds the job terminal and its receipt unfinished; callers
#: that tell that wait from a job whose evidence is permanently absent key on
#: this phrase rather than on a copy of it.
RECEIPT_UNREADABLE = "receipt unreadable"

#: The phrase a refusal carries when the scheduler ended the measurement job
#: before it could write its result. The job took its whole reading with it, so
#: nothing about the delivery was read and a later pass may measure it again;
#: callers that tell that from a refusal stating a finding key on this phrase
#: rather than on a copy of it.
JOB_ENDED = "the scheduler ended it before it wrote a result"

#: The receipt refusals that state a finding rather than a race. A result file
#: that exists and names another delivery, or a log that ended without its
#: success receipt or holds no measurement, is not going to become readable on
#: a second look; only the read that could not open or parse the receipt is
#: waiting for the writer.
RECEIPT_FINDINGS = (
    "the job has no terminal EXIT=0 receipt",
    "the job result is not a measurement record",
    "the job result names a different delivery",
    "the job result names a different primary",
)


class MeasurementJobError(ValueError):
    """A terminal scheduler job cannot supply evidence for its landing."""


def measurement_width(config: Mapping[str, Any] | None = None) -> int:
    """The number of scheduler measurements the lander may have in flight.

    The width follows the fleet's own promotion concurrency unless the flight
    config names one: a lander holding sixteen promotions would otherwise park
    fifteen of them behind two measurement slots. ``landing.measurement_width``
    sets the count directly, and an absent key falls back to the promotion
    width — including the lander's own default when no layer declares it. The
    environment variable overrides both for one process.
    """
    override = os.environ.get(MEASUREMENT_WIDTH_ENV)
    if override is not None:
        try:
            return max(1, int(override))
        except ValueError:
            return DEFAULT_MEASUREMENT_WIDTH
    if config is None:
        config = _resolved_flight_config()
    declared = _declared_measurement_width(config)
    if declared is not None:
        return declared
    from reckon.crew.resumption import SERVICE_PROMOTION_WIDTH, _promotion_settings

    return _promotion_settings(config, default_width=SERVICE_PROMOTION_WIDTH)[0]


def _resolved_flight_config() -> Mapping[str, Any]:
    """The fleet's resolved flight config, or ``{}`` when it cannot be read."""
    from reckon import flight

    try:
        return flight.resolve().config
    except (OSError, ValueError, flight.FlightConfigError):
        return {}


def _declared_measurement_width(config: Mapping[str, Any]) -> int | None:
    """The width ``landing.measurement_width`` declares, or ``None``."""
    landing = config.get("landing")
    if not isinstance(landing, Mapping):
        return None
    value = landing.get("measurement_width")
    if value is None:
        return None
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return None


_MEASUREMENT_AVAILABLE = threading.Condition()


@contextlib.contextmanager
def _promotion_measurement_slot():
    """Park remote measurements outside preparation capacity, at bounded width."""
    from reckon.crew.promotion_requests import (
        PREPARATION_DONE,
        PROMOTION_STAGE,
        claim_promotion_lease,
        release_promotion_lease,
    )

    handoff = PREPARATION_DONE.get()
    if handoff is None:
        yield
        return
    handoff()
    mark = PROMOTION_STAGE.get()
    if mark is not None:
        mark("measurement-wait")
    width = measurement_width()
    with _MEASUREMENT_AVAILABLE:
        while True:
            lease = next(
                (
                    claimed
                    for number in range(width)
                    if (
                        claimed := claim_promotion_lease(
                            f"promotion-measurement-slot-{number}"
                        )
                    )
                    is not None
                ),
                None,
            )
            if lease is not None:
                break
            _MEASUREMENT_AVAILABLE.wait(2.0)
    from reckon.crew.promotion import _PromotionLeaseRenewer

    renewer = _PromotionLeaseRenewer(lease)
    renewer.start()
    if mark is not None:
        mark("measurement")
    try:
        yield
    finally:
        renewer.stop()
        with _MEASUREMENT_AVAILABLE:
            release_promotion_lease(lease)
            _MEASUREMENT_AVAILABLE.notify_all()
        if mark is not None:
            mark("post-measurement")


def _handoff_measurement(function):
    @wraps(function)
    def measured(*args, **kwargs):
        with _promotion_measurement_slot():
            return function(*args, **kwargs)

    return measured


def landing_command(pointer: Mapping[str, Any]) -> str:
    """The command a landing measures a run with.

    A run's own gate declaration names the command its arms ran when that
    differs from the project's arming, and promotion acceptance already judges
    the arms against it. The landing measures with the same command, so a run
    whose declared gate acceptance would accept is not measured, and refused,
    under the project's template instead.
    """
    from reckon.crew.promotion_records import gate_declaration

    declared = str(gate_declaration(pointer).get("command") or "").strip()
    return declared or str(pointer.get("suite_command") or "").strip()


def submit_measurement(
    request_path: Path, *, config: Mapping[str, Any], bound: float
) -> dict[str, Any]:
    """Submit a whole measurement and return its durable scheduler identity."""
    import sys

    request = json.loads(request_path.read_text(encoding="utf-8"))
    from reckon.crew.promotion_gate import _unused_log_path

    log = _unused_log_path(request_path.parent / "job.log")
    source = Path(__file__).resolve().parents[2]
    landing = config.get("landing") or {}
    selected = partition_for_bound(
        str(landing.get("measure_partition") or "all_debug"),
        str(landing.get("measure_long_partition") or "rigel"),
        bound,
        config,
    )
    # The job that drives the measurement is itself a landing tree on the node
    # it lands on, so it first sweeps the trees an earlier job there left.
    limit = partition_max_seconds(selected, config)
    sweep = f"{arm_sweep_command(limit, source)} || true" if limit else ""
    invocation = shlex.join(
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; import sys; "
                "from reckon.crew.queue_landing import run_measurement_request; "
                "run_measurement_request(Path(sys.argv[1]))"
            ),
            str(request_path),
        ]
    )
    script = f"""set -euo pipefail
scratch=
{SCRATCH_CLEANUP_FUNCTION}
trap 'status=$?; clear_scratch; printf "EXIT=%s\\n" "$status"' EXIT
export TMPDIR={NODE_LOCAL_TEMP_ROOT}
scratch=$(mktemp -d "$TMPDIR/$USER-landing-job-XXXXXX")
trap 'exit 143' TERM INT
export TMPDIR="$scratch" RECKON_WORKER_SCRATCH_ROOT="$scratch"
export PYTHONPATH={shlex.quote(str(source))}
{sweep}
{invocation}
"""
    selected, argv, environment = partition_submission(
        script=script,
        partition=str(landing.get("measure_partition") or "all_debug"),
        long_partition=str(landing.get("measure_long_partition") or "rigel"),
        bound_seconds=bound,
        chdir=Path(request["pointer"]["repo"]),
        log_path=log,
        config=config,
    )
    argv.remove("--wait")
    finished = _SCHEDULER_RUN(
        argv, capture_output=True, text=True, check=False, timeout=30, env=environment
    )
    match = re.fullmatch(r"(\d+)(?:;[^\n]+)?\n?", finished.stdout or "")
    if finished.returncode or not match:
        raise ValueError(
            f"measurement submission failed; log {log}: "
            f"{finished.stderr or finished.stdout or finished.returncode}"
        )
    return {
        "job_id": match.group(1),
        "log_path": str(log),
        "request_path": str(request_path),
        "result_path": str(request_path.parent / "result.json"),
        "partition": selected,
        "bound_seconds": bound,
        "submitted_at": time.time(),
        "status": "pending",
        "head": request["head"],
        "primary": request["primary"],
        "command": landing_command(request["pointer"]),
    }


def measurement_job_state(job: Mapping[str, Any]) -> str:
    """Read one scheduler observation; an absent accounting row is unknown.

    The queue forgets a job some minutes after it ends and then refuses a
    query naming it, so a refused queue read says only that the job is no
    longer queued. The accounting record is asked next, and it is the one
    whose failure leaves the state unknown.
    """
    job_id = str(job["job_id"])
    for argv in (
        ["squeue", "-h", "-j", job_id, "-o", "%T"],
        ["sacct", "-n", "-X", "-j", job_id, "--format=State", "--parsable2"],
    ):
        finished = _SCHEDULER_RUN(
            argv, capture_output=True, text=True, check=False, timeout=10
        )
        if finished.returncode and argv[0] == "squeue":
            continue
        if finished.returncode:
            raise ValueError(
                f"job {job_id}, log {job['log_path']}: scheduler query failed: "
                f"{finished.stderr or finished.stdout}"
            )
        states = (finished.stdout or "").strip().splitlines()
        if states:
            return states[0].strip().split("|")[0].split()[0].rstrip("+")
    return "UNKNOWN"


def active_measurement_jobs(pointers: Iterable[Mapping[str, Any]]) -> set[str]:
    """Count scheduler work even when its delivery currently waits on review."""
    active = set()
    for pointer in pointers:
        job = pointer.get("landing_measurement_job")
        if not isinstance(job, Mapping) or job.get("status") != "pending":
            continue
        try:
            state = measurement_job_state(job)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            state = "UNKNOWN"
        if state in _ACTIVE_JOB_STATES or state == "UNKNOWN":
            active.add(str(pointer["run_id"]))
    return active


def read_measurement_job(job: Mapping[str, Any]) -> Measurement | None:
    """A terminal job needs both a successful receipt and a matching result."""
    job_id, log_path = str(job["job_id"]), str(job["log_path"])
    state = measurement_job_state(job)
    if state in _ACTIVE_JOB_STATES or state == "UNKNOWN":
        return None
    if state != "COMPLETED":
        raise MeasurementJobError(
            f"measurement job {job_id} ended {state}; {JOB_ENDED}; log {log_path}"
        )
    try:
        output = Path(log_path).read_text(encoding="utf-8")
        record = json.loads(Path(str(job["result_path"])).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise MeasurementJobError(
            f"measurement job {job_id} {RECEIPT_UNREADABLE}; log {log_path}: {exc}"
        ) from exc
    error = ""
    if not re.search(r"^EXIT=0\n?\Z", output, re.MULTILINE):
        error = "the job has no terminal EXIT=0 receipt"
    elif not isinstance(record, Mapping):
        error = "the job result is not a measurement record"
    if error:
        raise MeasurementJobError(
            f"measurement job {job_id} {RECEIPT_UNREADABLE}; log {log_path}: {error}"
        )
    measured = Measurement.from_dict(record)
    if measured.head != job["head"] or measured.command != job["command"]:
        error = "the job result names a different delivery"
    elif measured.population.get("main_sha") != job["primary"]:
        error = "the job result names a different primary"
    recorded = str(record.get("unreadable") or "").strip()
    if error and recorded:
        # A result that is itself a refusal carries no delivery identity to
        # match, so the mismatch only follows from it; its own reason is the
        # cause a coordinator acts on and is named beside the mismatch.
        error = f"{error}; the result itself records: {recorded}"
    if error:
        raise MeasurementJobError(
            f"measurement job {job_id} {RECEIPT_UNREADABLE}; log {log_path}: {error}"
        )
    return measured


@dataclass(frozen=True)
class Arm:
    """One command run at one revision, with what it reported."""

    command: tuple[str, ...]
    exit_status: int | None
    failure_ids: tuple[str, ...]
    log_path: str = ""
    timed_out: bool = False
    #: Why a submitted arm's log could not be read, when the reason is known:
    #: a log with no receipt, or one whose receipt disagrees with the status
    #: the scheduler returned. Empty when the arm simply has no status.
    unreadable_reason: str = ""
    #: Whether the arm's submission exited before the scheduler accepted a job,
    #: so the arm never ran at all. ``unreadable_reason`` then names the
    #: submission command, its status and its own output, which is what the
    #: landing's refusal quotes rather than reporting a silent absence.
    submission_failed: bool = False
    #: Whether the arm's job started but failed in its own setup — unpacking
    #: the revision, carrying a test file — so its command never ran. The
    #: reason names the node and the setup's own error text, which is what a
    #: reader needs instead of a bare "did not run".
    setup_failed: bool = False
    #: Wall-clock seconds the arm took, and how many files its population
    #: read. The pair is what a later arm's bound is sized from, so an arm
    #: that took 900 s is not judged again under a bound that ignores it.
    elapsed_seconds: float = 0.0
    file_count: int = 0
    #: How many test-runner workers this arm was submitted with. It is what
    #: makes the recorded rate a serial reading: an arm that read its files at
    #: eight workers says its population costs eight times its wall clock when
    #: run one file at a time, which is the figure the next bound is sized from.
    workers: int = 1
    #: The wall clock this arm was projected to take, from its population and
    #: the recorded rate at the worker count it ran with. Empty for a
    #: projection no reading stood behind. It is what the percentage a
    #: timed-out arm reports is measured against.
    estimated_seconds: float = 0.0
    #: The scheduler job a partitioned arm ran as and the time limit its
    #: submission carried. Both are empty for an arm that ran in place.
    job_id: str = ""
    time_limit: str = ""
    #: The node the arm ran on. Read from a partitioned log's own header, and
    #: the measuring host's name for an arm that ran in place.
    node: str = ""
    #: The storage error an arm's node raised, when its log carries one. Such
    #: an arm never measured the code: the errors its runner reported are the
    #: node's, so they are not read as test failures and the arm is unrunnable.
    storage_failure: str = ""
    #: Whether the arm ran and collected no test at all, because its own tree
    #: holds none of the tests the command names. Such an arm has nothing to
    #: measure rather than a result that could not be read.
    collected_nothing: bool = False
    #: The line the launcher or scheduler wrote when the command never started.
    #: Non-empty means the arm measured nothing at all: the exit status is the
    #: launcher's, not a verdict on the tree, so a reader must not take it for
    #: a failed gate or a collection error.
    unmeasured_reason: str = ""
    #: Whether this reading was read from a complete log an earlier attempt
    #: left under ``EXIT=`` naming the same revision and command, rather than
    #: run again. The landing record names each arm by this flag, so a reader
    #: can tell a reclaimed measure from a fresh one.
    reused: bool = False

    @property
    def readable(self) -> bool:
        """Whether the arm ran far enough to say which ids failed.

        Pytest exits 1 when tests fail and 2 when collection itself errored;
        both name what failed (``FAILED`` or ``ERROR`` lines). An exit of 2
        with named ids is the expected base reading of a node whose new test
        imports a symbol the node adds: the test cannot be collected before
        the change exists, so the base reports it failing. Exit 2 with no id
        named, or any other status, says nothing about which ids failed.
        """
        return self.exit_status == 0 or (
            self.exit_status in (1, 2) and bool(self.failure_ids)
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "exit_status": self.exit_status,
            "failure_ids": list(self.failure_ids),
            "log_path": self.log_path,
            "timed_out": self.timed_out,
            "unreadable_reason": self.unreadable_reason,
            "submission_failed": self.submission_failed,
            "setup_failed": self.setup_failed,
            "elapsed_seconds": self.elapsed_seconds,
            "file_count": self.file_count,
            "workers": self.workers,
            "estimated_seconds": self.estimated_seconds,
            "job_id": self.job_id,
            "time_limit": self.time_limit,
            "node": self.node,
            "storage_failure": self.storage_failure,
            "collected_nothing": self.collected_nothing,
            "unmeasured_reason": self.unmeasured_reason,
            "reused": self.reused,
        }


@dataclass(frozen=True)
class Measurement:
    """What the three readings found for one delivered run."""

    command: str
    suite: dict[str, Any]
    population: dict[str, Any]
    isolated: dict[str, dict[str, list[bool]]] = field(default_factory=dict)
    #: The run's scope as its delivered diff implies it: the test files the
    #: suite runs, the importers the population measures and the production
    #: neighbourhood a review reads. Empty when the run declared its own and
    #: kept them.
    scope: dict[str, Any] = field(default_factory=dict)
    real: tuple[str, ...] = ()
    #: Failures the merged head shows that the primary-branch head shows as
    #: well, each mapped to the primary revision that carries it. They are the
    #: branch's own and are not charged to the delivery.
    inherited_failure_ids: dict[str, str] = field(default_factory=dict)
    #: Each candidate failure's narrow re-run at the delivery's own base, so a
    #: test already failing there is not read as one the delivery added.
    delivery_base_isolated: dict[str, list[bool]] = field(default_factory=dict)
    unreadable: str = ""
    #: Why nothing about the delivery was measured, when the arm never reached
    #: the code: a lock pins a dependency the offline build could not reach.
    #: Non-empty means no verdict was taken, so it is neither a pass nor a
    #: failure the delivery added.
    unmeasured: str = ""
    head: str = ""
    #: The project the measurement belongs to. A bound is sized from one
    #: project's own history, so a stored measurement says which project's
    #: seconds per file it contributes to.
    project: str = ""
    execution: str = "in-place"
    #: The node an arm could not run on because its storage was exhausted.
    #: Empty when every arm ran. A non-empty value is the node a re-measurement
    #: excludes, so the delivery is not charged for one node's disk.
    storage_node: str = ""
    #: What the re-measurement recorded when it had to avoid a node: the node
    #: it excluded and the refusal the first attempt raised. Empty when no arm
    #: met a storage failure.
    storage_retry: dict[str, Any] = field(default_factory=dict)
    #: The reason no suite pair was taken, when the delivery changed none of the
    #: measured inputs. Empty for a delivery that was measured.
    no_measured_input_changed: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "head": self.head,
            "project": self.project,
            "execution": self.execution,
            "storage_node": self.storage_node,
            "storage_retry": dict(self.storage_retry),
            "suite": self.suite,
            "population": self.population,
            "scope": self.scope,
            "isolated": self.isolated,
            "no_measured_input_changed": self.no_measured_input_changed,
            "real": list(self.real),
            "delivery_base_isolated": {
                test_id: list(values)
                for test_id, values in self.delivery_base_isolated.items()
            },
            "inherited_failure_ids": dict(self.inherited_failure_ids),
            "flakes": [
                test_id
                for test_id in self.isolated
                if test_id not in self.real
                and not self.unreadable
                and not any(self.delivery_base_isolated.get(test_id) or ())
            ],
            "unreadable": self.unreadable,
            "unmeasured": self.unmeasured,
        }

    @classmethod
    def from_dict(cls, record: Mapping[str, Any]) -> Measurement:
        """Rebuild a stored measurement, so a pass can reuse one it recorded.

        A record that is missing a field is rebuilt with the empty value that
        field has for an unfinished measurement, never guessed: a stored record
        whose shape is unrecognisable yields an unreadable measurement rather
        than a clean one.
        """
        isolated = record.get("isolated")
        suite = record.get("suite")
        population = record.get("population")
        if not isinstance(isolated, Mapping) or not isinstance(suite, Mapping):
            return cls(
                command=str(record.get("command") or ""),
                suite={},
                population={},
                head=str(record.get("head") or ""),
                unreadable="the stored measurement is unreadable",
            )
        return cls(
            command=str(record.get("command") or ""),
            suite=dict(suite),
            population=dict(population) if isinstance(population, Mapping) else {},
            isolated={
                str(test_id): {
                    arm: [bool(value) for value in values]
                    for arm, values in arms.items()
                }
                for test_id, arms in isolated.items()
                if isinstance(arms, Mapping)
            },
            real=tuple(str(test_id) for test_id in record.get("real") or ()),
            delivery_base_isolated={
                str(test_id): [bool(value) for value in values]
                for test_id, values in (
                    record.get("delivery_base_isolated") or {}
                ).items()
                if isinstance(values, list)
            }
            if isinstance(record.get("delivery_base_isolated"), Mapping)
            else {},
            inherited_failure_ids={
                str(test_id): str(revision)
                for test_id, revision in (
                    record.get("inherited_failure_ids") or {}
                ).items()
                if str(test_id).strip()
            }
            if isinstance(record.get("inherited_failure_ids"), Mapping)
            else {},
            scope=dict(record.get("scope") or {}),
            unreadable=str(record.get("unreadable") or ""),
            unmeasured=str(record.get("unmeasured") or ""),
            head=str(record.get("head") or ""),
            project=str(record.get("project") or ""),
            execution=str(record.get("execution") or "in-place"),
            storage_node=str(record.get("storage_node") or ""),
            storage_retry=dict(record.get("storage_retry") or {}),
            no_measured_input_changed=str(
                record.get("no_measured_input_changed") or ""
            ),
        )


def failing_ids(output: str) -> tuple[str, ...]:
    """The test ids one run reported as failing, in first-seen order."""
    seen: dict[str, None] = {}
    for match in _FAILED_ID.finditer(output or ""):
        seen.setdefault(match.group(1), None)
    return tuple(seen)


def storage_failure(output: str) -> str:
    """The first line of *output* reporting a storage error, or "".

    A runner whose temporary directory could not be created, or whose node ran
    out of space, reports its ``ERROR`` lines against every test file it found.
    Reading those as failures charges the delivery for the node's disk, so the
    line that names the storage error is extracted first and the arm is read as
    one that could not run.

    The phrase alone is not enough: a suite is free to assert on a message that
    mentions running out of space, and that failure is the delivery's. Only a
    line the test harness or the arm's own tree set-up wrote — pytest's
    ``ERROR`` summary, or a tool's ``tar:``/``fatal:`` line — is read as the
    node's storage; a phrase inside a test's ``FAILED`` line or traceback stays
    the test's failure.
    """
    for line in (output or "").splitlines():
        if _STORAGE_SOURCE.match(line) and _STORAGE_ERROR.search(line):
            return line.strip()
    return ""


def arm_node(output: str) -> str:
    """The node an arm's log says it ran on, or this host when it names none.

    The header the submitted script prints is the one reader of an arm's node,
    so the attribution and the sweep that finds the arm's leftover tree cannot
    disagree about which node ran it.
    """
    return _arm_host(output) or socket.gethostname()


def _is_real(base_failures: int, head_failures: int) -> bool:
    """Whether an added id is a regression rather than a flake.

    A flake fails at both revisions and no more often at one than the other; a
    regression fails at the delivered head more often than at the base.
    """
    return head_failures > base_failures


def _module_name(path: str) -> str:
    """The dotted module a changed ``.py`` path names, or "" when it names none."""
    if not path.endswith(".py"):
        return ""
    bare = path[: -len(".py")].replace("/", ".")
    return bare.removesuffix(".__init__")


#: Each test file's answer to "does it import one of these modules", kept
#: against the file's path, inode, size and modification time and the module
#: set asked about. A process that asks again of an unchanged file reads the
#: answer instead of parsing the file.
_IMPORTER_VERDICTS: dict[tuple[Any, ...], bool] = {}

#: The number of kept answers past which the store is emptied and rebuilt, so a
#: long-lived process asking of many trees and module sets stays bounded.
IMPORTER_VERDICT_LIMIT = 200_000


def importer_population(changed: Iterable[str], tree: Path) -> tuple[str, ...]:
    """The test files importing each module the change touched.

    Only modules are considered: a test file the change touched is already
    covered by the suite pair, and importing itself would be meaningless. The
    population is returned sorted and repository-relative so two measurements
    of one tree name the same files in the same order.
    """
    from reckon.served_code import _edges

    modules = {
        name
        for name in (_module_name(str(path)) for path in changed)
        if name and not name.startswith("tests.")
    }
    if not modules:
        return ()
    tests_root = tree / "tests"
    if not tests_root.is_dir():
        return ()
    population: list[str] = []
    known = frozenset(modules)
    if len(_IMPORTER_VERDICTS) > IMPORTER_VERDICT_LIMIT:
        _IMPORTER_VERDICTS.clear()
    for path in sorted(tests_root.rglob("test_*.py")):
        relative = path.relative_to(tree).as_posix()
        # A file's verdict is kept against its identity and content stamp and
        # the modules asked about, so the station's review reflex, which asks
        # the same question of the same unchanged files on every pass, pays a
        # stat per file rather than a parse. An edit changes the stamp, so the
        # answer is never older than the file.
        try:
            info = path.stat()
        except OSError:
            population.append(relative)
            continue
        stamp = (
            str(path),
            relative,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            known,
        )
        verdict = _IMPORTER_VERDICTS.get(stamp)
        if verdict is not None:
            if verdict:
                population.append(relative)
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            parsed = ast.parse(text, filename=relative)
        except (OSError, SyntaxError):
            # Let pytest report an unreadable caller instead of treating it as
            # proof that the file imports none of the changed modules.
            population.append(relative)
            continue
        imports = _edges(parsed, _module_name(relative), False, known)
        # A qualified name in a string can name an indirect import. Retain
        # those callers alongside the syntax tree's resolved import edges.
        verdict = bool(imports) or any(module in text for module in modules)
        _IMPORTER_VERDICTS[stamp] = verdict
        if verdict:
            population.append(relative)
    return tuple(population)


def _target_name(token: str) -> str:
    """A command token with the path spelling that names the same file removed."""
    name = str(token).strip()
    while name.startswith("./"):
        name = name[2:]
    return name.rstrip("/")


def _qualified_file(token: str) -> str:
    """The file a test-id-qualified token names, or ``""`` for any other word.

    pytest accepts ``tests/test_a.py::test_one`` as a target, and the token is
    not the file it names: the ``.py`` a collectible path ends in is followed
    by the id. Presence is asked of the file, so the qualifier is stripped here
    and only here, while the token keeps its id wherever an arm runs it.
    """
    name = _target_name(token)
    file_part, separator, test_id = name.partition("::")
    if not separator or not test_id.strip():
        return ""
    return file_part


def _distinct_files(paths: Iterable[str], exclude: Iterable[str] = ()) -> list[str]:
    """The files one command names, each counted once.

    A node's armed test is also an importer when it imports the module the node
    changed, and a delivery scope may name one file twice. A command that names
    it twice runs it a second time under the same bound, so every file is named
    once however many routes put it in the population. ``exclude`` names the
    files the command already carries, which need not be named again.
    """
    taken = {_target_name(token) for token in exclude}
    seen: dict[str, None] = {}
    for path in paths:
        name = _target_name(str(path))
        if name and name not in taken:
            seen.setdefault(name, None)
    return list(seen)


#: A path-shaped token a done-when's prose names, ending in ``.py``. A test
#: id's ``::name`` suffix is outside the match, so ``tests/test_x.py::test_y``
#: is read as the file pytest wants.
_NAMED_TEST_PATH = re.compile(r"[A-Za-z0-9_./@+-]+\.py")


def named_test_files(done_when: str, tree: Path | str = "") -> list[str]:
    """The test files a done-when names that pytest collects and the tree holds.

    A run that writes no test file still states in its done-when which test it
    was written to satisfy, so the prose is a source of measurement rather than
    only a contract. Only a path pytest collects and the measured tree carries
    is named: a fixture under ``tests/`` is not handed to the runner, and a test
    the change deletes is not named in an arm that cannot open it.
    """
    from reckon.crew.node import is_collectible_test_path

    root = Path(tree) if str(tree or "").strip() else None
    found: dict[str, None] = {}
    for match in _NAMED_TEST_PATH.finditer(done_when or ""):
        path = _target_name(match.group(0))
        if not is_collectible_test_path(path):
            continue
        if root is not None and not (root / path).is_file():
            continue
        found.setdefault(path, None)
    return sorted(found)


def importing_test_files(changed: Iterable[str], tree: Path | str = "") -> list[str]:
    """The test files importing a module the change touched.

    Kept only where the tree holds them, so a file the population read from
    another revision is not named in an arm that cannot open it.
    """
    root = Path(tree) if str(tree or "").strip() else None
    return [
        path
        for path in importer_population(changed, root or Path("."))
        if root is None or (root / path).is_file()
    ]


def resolve_landing_tests(
    test_files: Iterable[str] = (),
    *,
    done_when: str = "",
    changed: Iterable[str] = (),
    tree: Path | str = "",
) -> tuple[list[str], str]:
    """The tests a landing measures for a run, and the refusal when none exist.

    Four sources are tried in order, and the first that yields a test wins: the
    run's own fenced test files, the test files its diff changed, the test files
    its done-when names, and the test files importing the modules it changed. A
    run that writes no test file is why the last two exist: each such run made a
    scoped command measure nothing and was refused as unreadable although its
    own done-when named the test it was written to satisfy.

    The returned refusal names both prose sources it tried, so a reader knows
    the run could not be measured rather than that it was measured as clean.
    """
    node_tests = _distinct_files(test_files)
    if node_tests:
        return node_tests, ""
    named = named_test_files(done_when, tree)
    if named:
        return named, ""
    importing = importing_test_files(changed, tree)
    if importing:
        return importing, ""
    return [], (
        f"{REASON_NO_NODE_TEST_FILES}: its done-when names no test file this "
        "tree holds, and no test file imports a module the change touched"
    )


def armed_argv(
    command: str, test_files: Iterable[str] = ()
) -> tuple[dict[str, str], list[str]]:
    """Split an armed command into its environment and the program to run.

    The armed command is written the way a shell reads it, and two of its
    parts are not argv at all. Leading ``NAME=value`` tokens set the
    environment of the program instead of being the program, so running them
    as argv fails on the assignment itself. ``{node_test_files}`` stands for
    the node's own fenced test files, which the measurement is handed rather
    than left for the runner to interpret.

    Both are resolved here, once, so the suite pair, the importer population
    and the isolated re-runs all start the same program with the same
    environment.
    """
    tokens = shlex.split(command or "")
    environment: dict[str, str] = {}
    while tokens and _ASSIGNMENT.match(tokens[0]):
        name, _, value = tokens.pop(0).partition("=")
        environment[name] = value
    files = [str(path).strip() for path in test_files if str(path).strip()]
    argv: list[str] = []
    for token in tokens:
        if token == _SCOPED_PLACEHOLDER:
            argv.extend(files)
        else:
            argv.append(token)
    return environment, argv


def runner_argv(command: Sequence[str], test_files: Iterable[str] = ()) -> list[str]:
    """The armed command with the node's own test files removed.

    The armed command is what the run's promotion runs, so a single id is
    re-run through the same interpreter, environment, wrappers, plugins and
    options. Which tokens are its test targets is not guessed from their
    shape: they are exactly the node's test files the command was resolved
    from, so every other token — a ``timeout`` or ``env`` prefix, an option
    and its value — is kept and only the files are dropped.
    """
    targets = {_target_name(path) for path in test_files if str(path).strip()}
    return [token for token in command if _target_name(token) not in targets]


def isolated_command(
    command: Sequence[str], test_id: str, test_files: Iterable[str] = ()
) -> list[str]:
    """The armed command narrowed to exactly one test id."""
    return [*runner_argv(command, test_files), test_id]


def _carry_missing_tests(
    base_tree: Path, tree: Path, test_files: Iterable[str]
) -> None:
    """Copy the node's test files the base tree does not carry from the head.

    A test the node added does not exist at the base revision, so the base arm
    would stop on a missing file having measured nothing at all. The head's
    copy is what the base arm reads, which is what makes that file's failures
    countable as pre-existing rather than as an unreadable arm.

    A path that is already present is left untouched: at the base revision it
    is the revision's own file, and that is the file the base arm should read.
    """
    for relative in test_files:
        source = Path(tree) / relative
        target = Path(base_tree) / relative
        if not source.is_file() or target.exists():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except OSError:
            # An unreadable copy leaves the arm to report the missing file,
            # which is a reading of the run rather than of the measurement.
            continue


def _tree_holds(tree: Path, relative: str) -> bool:
    """Whether one arm's own checkout holds the file this path names.

    A tree that is not there is not evidence of absence: dropping every file it
    would have run would turn a base or head checkout that failed to build into
    a clean empty measurement. The arm runs and reports its own failure.
    """
    root = Path(tree)
    try:
        if not root.is_dir():
            return True
        return (root / relative).is_file()
    except OSError:
        return True


def revision_holds(repo: Path, revision: str, relative: str) -> bool:
    """Whether a revision's own tree holds the file this path names.

    A partitioned arm builds its tree on the node that runs it and has no local
    checkout to read presence from, and a path that is not there locally is not
    evidence the revision lacks it. The revision is asked directly, so a file
    the base revision does not hold is left out of the base arm exactly as a
    local base tree would have left it out.

    A revision that cannot be read is not evidence of absence either: the file
    is kept and the arm reports its own failure, rather than the measurement
    reading as a clean empty scope.
    """
    timeout = DEFAULT_MEASURE_TIMEOUT_SECONDS
    resolved = _git(
        Path(repo),
        "rev-parse",
        "--verify",
        "--quiet",
        f"{revision}^{{commit}}",
        timeout=timeout,
    )
    if resolved.returncode:
        return True
    held = _git(Path(repo), "cat-file", "-e", f"{revision}:{relative}", timeout=timeout)
    return held.returncode == 0


def command_test_files(command: str, test_files: Iterable[str] = ()) -> list[str]:
    """The test files an armed command names, declared or not.

    The run declares the files its node wrote, while the command usually names
    a wider population: the tests that import the modules the change touched,
    and any sibling file the node measured with. Only the declared files were
    split by revision, so every other file the command named went into both
    arms — and a base arm that named a file its revision does not carry stopped
    on pytest's unmatched path with exit 4, which the landing read as missing
    suite evidence.

    The command is expanded the way an arm runs it, with its environment
    assignments removed and ``{node_test_files}`` resolved, and the words that
    name test files are read by the one classification every reader of a suite
    command shares.

    A target qualified by a test id, such as ``tests/test_a.py::test_one``, is
    a test file too: the shared classification reads the whole token and the
    ``.py`` a collectible path ends in is followed by the id, so it is judged
    here by the file it names. Left unrecognised it stayed a plain word in
    both arms, and a base arm naming a file its revision lacks still stopped
    pytest with exit 4.
    """
    from reckon.crew.node import is_collectible_test_path
    from reckon.crew.promotion_records import _partition_command_words

    _environment, argv = armed_argv(command, test_files)
    _others, named = _partition_command_words(argv)
    found = list(named)
    for token in argv:
        if token.startswith("-"):
            continue
        file_part = _qualified_file(token)
        if file_part and is_collectible_test_path(file_part) and token not in found:
            found.append(token)
    return found


def arm_test_files(
    test_files: Iterable[str],
    *,
    base_tree: Path,
    tree: Path,
    base_revision: str = "",
    head_revision: str = "",
    repo: Path | None = None,
) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """The test files each landing arm runs, and every file left out.

    A landing arm runs only those of the node's files the tree it measures
    holds. A file the base tree does not carry is new to the delivery, so it
    runs at the head that adds it and is left out of the base; a file the head
    tree does not carry was deleted, so it runs in neither arm even though the
    base still holds it. Naming a file a tree does not carry stops the whole
    arm on pytest's unmatched-pathspec error, which reads as an unreadable
    measurement rather than as the file's absence.

    A partitioned arm has no local tree, so its presence is judged against the
    revision it builds. Naming ``base_revision`` and ``head_revision`` with the
    ``repo`` they resolve in reads each arm's own revision instead of a tree
    that is not there, which would otherwise keep every file.

    Every file left out is returned with the arms it was left out of, so a
    reader sees what the pair did not measure.

    A target qualified by a test id is judged by the file it names, exactly as
    a bare file is: the id lives in the revision that carries the file, so the
    file's presence is the question and the whole target is what the arm runs
    or leaves out.
    """
    by_revision = bool(base_revision and head_revision and repo is not None)
    base: list[str] = []
    head: list[str] = []
    left_out: dict[str, list[str]] = {}
    for relative in test_files:
        located = _qualified_file(relative) or relative
        if by_revision:
            in_base = revision_holds(repo, base_revision, located)
            in_head = revision_holds(repo, head_revision, located)
        else:
            in_base = _tree_holds(base_tree, located)
            in_head = _tree_holds(tree, located)
        if in_head:
            head.append(relative)
        if in_base and in_head:
            base.append(relative)
        omitted = [
            arm for arm, held in (("base", in_base), ("head", in_head)) if not held
        ]
        if omitted:
            left_out[relative] = omitted
    return base, head, left_out


def _scoped_arm_argv(
    command: str, run_files: Sequence[str], all_files: Sequence[str]
) -> list[str]:
    """One arm's command, resolved to the test files its own tree holds.

    A scoped command takes the arm's own files in the placeholder's place. A
    declaration naming its test files literally keeps only those this arm's
    tree holds, so an arm never hands the runner a path it cannot open.
    """
    _environment, argv = armed_argv(command, run_files)
    if _SCOPED_PLACEHOLDER in (command or ""):
        return argv
    omitted = [name for name in all_files if name not in set(run_files)]
    return runner_argv(argv, omitted)


def _names_test(run_files: Iterable[str], test_id: str) -> bool:
    """Whether one arm's file list covers the file a test id belongs to."""
    return _target_name(test_id.partition("::")[0]) in set(run_files)


def _command_text(environment: Mapping[str, str], argv: Sequence[str]) -> str:
    """One arm's command as the shell text the arm ran and its log names."""
    assignments = [f"{name}={value}" for name, value in environment.items()]
    return shlex.join([*assignments, *argv])


def _empty_arm(command: Sequence[str]) -> Arm:
    """An arm whose own tree holds none of the files it would have run.

    A scoped command whose placeholder resolves to nothing would start the
    whole suite, so the arm is not run at all. It records no failure because no
    test could fail, which is the same reading an empty file list states.
    """
    return Arm(tuple(command), 0, (), "")


def _unsubmitted_arm(command: Sequence[str]) -> Arm:
    """An arm an already-decided attempt did not submit.

    Its :attr:`Arm.unreadable_reason` says so, so a reader of the stored
    measurement can tell it from an arm that was submitted and could not be
    read: this one was never asked to run, and its absence is the attempt's own
    outcome rather than a second failure.
    """
    return Arm(
        tuple(command),
        None,
        (),
        "",
        unreadable_reason="not submitted: an earlier arm decided the attempt",
    )


def _normalise_distribution(name: str) -> str:
    """A distribution name in the form package metadata matches on.

    ``foo_bar`` and ``foo-Bar`` name one distribution, so every name is folded
    the way installed metadata is, and a comparison between what a revision
    declares and what an environment holds does not depend on spelling.
    """
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _requirement_name(requirement: str) -> str:
    """The distribution name at the head of a PEP 508 requirement string."""
    match = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
    return _normalise_distribution(match.group(1)) if match else ""


def _pyproject_toml(text: str) -> Mapping[str, Any]:
    """One ``pyproject.toml`` parsed, or an empty mapping when unreadable."""
    try:
        parsed = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, AttributeError, TypeError):
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _declared_in_pyproject(text: str) -> frozenset[str]:
    """The distributions one ``.pyproject.toml`` declares for itself."""
    data = _pyproject_toml(text)
    names: set[str] = set()

    def add(requirement: object) -> None:
        if isinstance(requirement, str):
            name = _requirement_name(requirement)
            if name:
                names.add(name)

    project = data.get("project")
    if isinstance(project, Mapping):
        add(project.get("name"))
        for requirement in project.get("dependencies") or ():
            add(requirement)
        optional = project.get("optional-dependencies")
        if isinstance(optional, Mapping):
            for group in optional.values():
                for requirement in group or ():
                    add(requirement)
    groups = data.get("dependency-groups")
    if isinstance(groups, Mapping):
        for group in groups.values():
            if isinstance(group, list):
                for requirement in group:
                    add(requirement)
    tool = data.get("tool")
    sources = tool.get("uv", {}).get("sources", {}) if isinstance(tool, Mapping) else {}
    if isinstance(sources, Mapping):
        for name in sources:
            add(str(name))
    return frozenset(names)


def _workspace_members(text: str) -> tuple[str, ...]:
    """The workspace member paths one ``.pyproject.toml`` declares."""
    data = _pyproject_toml(text)
    tool = data.get("tool")
    workspace = (
        tool.get("uv", {}).get("workspace", {}) if isinstance(tool, Mapping) else {}
    )
    members = workspace.get("members") if isinstance(workspace, Mapping) else None
    if not isinstance(members, list):
        return ()
    return tuple(
        str(member).strip().strip("/") for member in members if isinstance(member, str)
    )


def relative_path_sources(tree: Path | str) -> tuple[str, ...]:
    """The relative path sources one tree's ``pyproject.toml`` declares.

    A project that keeps sibling checkouts declares them as local path sources
    in ``[tool.uv.sources]``, written relative to its own root — ``../nova``.
    Those paths resolve against the project the manifest belongs to, so a copy
    of the tree anywhere else finds nothing there unless the arm recreates
    them. Absolute paths, git and URL sources, and workspace sources declare no
    path this resolution owns, so they are not returned.
    """
    root = Path(tree)
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return ()
    return _relative_path_sources_in_text(text)


def _relative_path_sources_in_text(text: str) -> tuple[str, ...]:
    """The relative path sources one ``pyproject.toml`` body declares."""
    data = _pyproject_toml(text)
    tool = data.get("tool")
    sources = tool.get("uv", {}).get("sources", {}) if isinstance(tool, Mapping) else {}
    if not isinstance(sources, Mapping):
        return ()
    relative: list[str] = []

    def add(value: object) -> None:
        entries = value if isinstance(value, list) else [value]
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            path = entry.get("path")
            if not isinstance(path, str):
                continue
            candidate = path.strip()
            if not candidate or candidate.startswith(("/", "~")):
                continue
            if "://" in candidate:
                continue
            if candidate not in relative:
                relative.append(candidate)

    for value in sources.values():
        add(value)
    return tuple(relative)


def outside_path_sources(text: str) -> tuple[str, ...]:
    """The relative ``tool.uv.sources`` paths a manifest resolves outside its tree.

    A source such as ``imas-ink = { path = "../imas-ink" }`` names a sibling
    checkout. A measured tree is built away from the checkout's siblings, so a
    sync there cannot resolve it and fails before the arm's command runs.
    """
    return tuple(
        path
        for path in _relative_path_sources_in_text(text)
        if os.path.normpath(path).split(os.sep)[0] == ".."
    )


def _unreachable_path_sources(
    tree: Path | str, main_checkout: Path | str | None = None
) -> tuple[str, ...]:
    """The outside path sources ``tree``'s manifest names that it cannot reach.

    A source is reachable when the project it names exists where the tree
    resolves it, or — when the checkout the tree is measured against is known —
    where that checkout resolves it, because the arm links it before syncing.
    """
    root = Path(tree)
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return ()
    main = Path(main_checkout) if main_checkout is not None else None
    return tuple(
        path
        for path in outside_path_sources(text)
        if not (root / path).exists() and (main is None or not (main / path).exists())
    )


def declared_dependencies(tree: Path | str) -> frozenset[str]:
    """The distributions a tree's own packaging declares for itself.

    A workspace member's package is not named by the root manifest, so every
    member the manifest lists is read for its own project name. A tree with no
    manifest, or one that cannot be read, declares nothing: an unreadable
    declaration is not evidence that a synced environment is needed.
    """
    root = Path(tree)
    try:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    names = set(_declared_in_pyproject(text))
    for member in _workspace_members(text):
        pattern = root / member / "pyproject.toml"
        manifests = (
            sorted(root.glob(f"{member}/pyproject.toml"))
            if any(character in member for character in "*?[")
            else [pattern]
        )
        for manifest in manifests:
            try:
                member_text = manifest.read_text(encoding="utf-8")
            except OSError:
                continue
            names |= _declared_in_pyproject(member_text)
    return frozenset(names)


def _revision_declared_dependencies(
    repo: Path, revision: str, *, timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS
) -> frozenset[str]:
    """The distributions a revision declares, read from git rather than a tree.

    A partitioned arm has no local checkout at its own revision, so its
    declaration is read from the object store. A revision with no manifest
    declares nothing.
    """
    shown = _git(repo, "show", f"{revision}:pyproject.toml", timeout=timeout)
    if shown.returncode:
        return frozenset()
    text = shown.stdout
    names = set(_declared_in_pyproject(text))
    for member in _workspace_members(text):
        listed = _git(
            repo,
            "ls-tree",
            "-r",
            "--name-only",
            revision,
            "--",
            f"{member}/pyproject.toml",
            timeout=timeout,
        )
        if listed.returncode:
            continue
        for relative in listed.stdout.split():
            member_shown = _git(repo, "show", f"{revision}:{relative}", timeout=timeout)
            if not member_shown.returncode:
                names |= _declared_in_pyproject(member_shown.stdout)
    return frozenset(names)


def _revision_relative_path_sources(
    repo: Path, revision: str, *, timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS
) -> tuple[str, ...]:
    """The relative path sources a revision declares, read from the object store.

    A partitioned arm has no local checkout at its revision, so its declaration
    is read from git rather than from a tree. A revision with no manifest
    declares nothing.
    """
    shown = _git(repo, "show", f"{revision}:pyproject.toml", timeout=timeout)
    if shown.returncode:
        return ()
    return _relative_path_sources_in_text(shown.stdout)


def _source_link_step(relative: str, main_checkout: Path, quote) -> str:
    """The shell step that links one relative path source into an arm's tree.

    The arm's tree is built fresh under the job's scratch, so a source written
    relative to the project root — ``../nova`` — resolves to a path beside that
    scratch that holds nothing. The step refuses first, naming the source and
    the absolute path the main checkout resolves it to, and only then links the
    revision's tree to that project.
    """
    expected = (main_checkout / relative).resolve()
    steps: list[str] = []
    parent = os.path.dirname(relative)
    if parent not in ("", "."):
        steps.append(f'mkdir -p "$scratch/tree"/{quote(parent)}')
    message = (
        f"the relative path source {relative!r} declared by this revision "
        f"resolves to {expected}, and no project exists at that path"
    )
    steps.append(
        f"[ -d {quote(str(expected))} ] || "
        f"{{ printf '%s\\n' {quote(message)} >&2; exit 1; }}"
    )
    destination = f'"$scratch/tree"/{quote(relative)}'
    steps.append(f"ln -sfn {quote(str(expected))} {destination}")
    return "\n".join(steps) + "\n"


def _site_packages(environment: Path) -> Iterator[Path]:
    """The site-packages directories an environment holds."""
    for pattern in ("lib/python*/site-packages", "lib64/python*/site-packages"):
        yield from environment.glob(pattern)
    direct = environment / "Lib" / "site-packages"
    if direct.is_dir():
        yield direct


def environment_distributions(environment: Path) -> frozenset[str]:
    """The distributions an installed environment holds, by normalised name.

    The installed metadata is the environment's own account of what it can
    import: a package with no ``dist-info`` or ``egg-info`` beside it is not
    installed, whatever a manifest declares.
    """
    if not environment.exists():
        return frozenset()
    names: set[str] = set()
    for site in _site_packages(environment):
        try:
            entries = list(site.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.endswith(".dist-info"):
                stem = entry.name[: -len(".dist-info")]
                names.add(_normalise_distribution(stem.rsplit("-", 1)[0]))
            elif entry.name.endswith(".egg-info"):
                stem = entry.name[: -len(".egg-info")]
                names.add(_normalise_distribution(stem.split("-")[0]))
    return frozenset(names)


def environment_covers(environment: Path, declared: Iterable[str]) -> bool:
    """Whether an environment holds every distribution a set of names declares."""
    required = {_normalise_distribution(name) for name in declared if str(name).strip()}
    if not required:
        return True
    return required <= environment_distributions(environment)


def needs_synced_environment(
    tree: Path | str,
    environment: Path,
    *,
    main_checkout: Path | str | None = None,
) -> bool:
    """Whether ``tree``'s revision declares a dependency ``environment`` lacks.

    A sync is needed only where it can succeed: a manifest naming a path source
    that the tree cannot reach from where the arm runs cannot be synced there,
    so the tree keeps the primary environment, which the checkout that has that
    sibling built. ``main_checkout`` names that checkout: a sibling present
    beside it is reachable, because the arm links it before syncing.
    """
    declared = declared_dependencies(tree)
    if not declared or environment_covers(environment, declared):
        return False
    return not _unreachable_path_sources(tree, main_checkout)


def resolve_relative_path_sources(
    tree: Path | str, main_checkout: Path | str
) -> tuple[Path, ...]:
    """Make ``tree``'s relative path sources resolve where ``main_checkout``'s do.

    A manifest declaring ``nova = { path = "../nova" }`` resolves that path
    against the manifest's own root, so a tree copied away from its checkout
    finds nothing there unless the arm recreates the locations. Each relative
    source is linked where ``tree`` will look for it, to the project the main
    checkout resolves it to. A source whose project is not beside the main
    checkout cannot be resolved, and is refused here naming the source and the
    absolute path that was looked for, rather than left for uv to report as a
    bare distribution URL.

    Returns the links this call created, so a caller that does not own the tree
    can release them when its measurement ends. A location the tree already
    holds is left as it is: a workspace member's own copy belongs to the
    revision being measured.
    """
    root = Path(tree)
    main = Path(main_checkout)
    created: list[Path] = []
    for relative in relative_path_sources(root):
        expected = (main / relative).resolve()
        if not expected.exists():
            raise BaseCheckoutError(
                f"the relative path source {relative!r} declared by {root} "
                f"resolves to {expected} from the main checkout {main}, and no "
                "project exists at that path"
            )
        link = root / relative
        if link.exists() or link.is_symlink():
            continue
        try:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(expected)
        except OSError as exc:
            raise BaseCheckoutError(
                f"the relative path source {relative!r} declared by {root} "
                f"resolves to {expected} from the revision's checkout, and cannot "
                f"be linked at {link}: {type(exc).__name__}: {exc}"
            ) from exc
        created.append(link)
    return tuple(created)


@dataclass(frozen=True)
class GitPin:
    """One dependency a project's lock pins to a git revision.

    ``address`` is the git URL the lock records, ``pin`` names the tag, branch
    or revision it asks for, and ``revision`` is the commit the lock resolved.
    """

    name: str
    address: str
    pin: str
    revision: str


def _git_pin_url_parts(address: str) -> tuple[str, str, str]:
    """The URL, pin phrase and resolved revision of a lock's git source.

    A uv lock writes a git source as ``<url>?tag=<tag>#<commit>``, with the
    query naming one of ``tag``, ``branch`` or ``rev`` and the fragment the
    commit the lock resolved. A source with neither names no pin of its own.
    """
    url, _, fragment = address.partition("#")
    url, _, query = url.partition("?")
    pin = ""
    for key in ("tag", "branch", "rev"):
        prefix = f"{key}="
        if query.startswith(prefix):
            value = query[len(prefix) :]
            pin = f"revision `{value}`" if key == "rev" else f"{key} `{value}`"
            break
    return url, pin, fragment


def git_pins(tree: Path | str) -> tuple[GitPin, ...]:
    """The dependencies a tree's lock pins to a git revision, in lock order.

    A tree with no lock, an unreadable lock or a lock naming no git source
    pins nothing, so a project without a git pin builds as it always has.
    """
    lock = Path(tree) / "uv.lock"
    try:
        text = lock.read_text(encoding="utf-8")
    except OSError:
        return ()
    try:
        locked = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return ()
    pins = []
    for package in locked.get("package") or ():
        if not isinstance(package, Mapping):
            continue
        source = package.get("source")
        if not isinstance(source, Mapping) or not isinstance(source.get("git"), str):
            continue
        url, pin, revision = _git_pin_url_parts(source["git"])
        pins.append(
            GitPin(
                name=str(package.get("name") or "").strip(),
                address=url,
                pin=pin or f"revision `{revision}`",
                revision=revision,
            )
        )
    return tuple(pin for pin in pins if pin.name)


#: The sentences uv prints when an offline resolution could not reach what it
#: needed. Each is uv's own wording for work it could not do without the
#: network, so a build that fails for any other reason — a defective build
#: hook, a missing compiler — does not read as one. ``network was disabled``
#: is also the hint uv prints for an uncached registry wheel, so it marks an
#: offline failure without saying which kind; the sentences below decide that.
_UNREACHABLE_GIT_SOURCE = re.compile(
    r"Git operation failed|failed to fetch commit|network was disabled|"
    r"failed to clone|failed to update git|failed to check out"
)

#: The package uv names when an offline resolution cannot find it in the cache:
#: ``Because <name> was not found in the cache``. This is how a registry wheel
#: reports the same condition as a git revision the cache lacks.
_CACHE_MISS_DEPENDENCY = re.compile(
    r"Because\s+`?(?P<name>[A-Za-z0-9._-]+)\s+was not found in the cache"
)

#: The dependency and source a failed offline build names, as uv prints them:
#: ``Failed to download and build `name @ git+<url>@<rev>` ``. uv wraps that
#: sentence inside its own box, so the name and the source can land on
#: different lines of the log.
_FAILED_GIT_DEPENDENCY = re.compile(
    r"Failed to download and build\s+`?(?P<name>[A-Za-z0-9._-]+) @"
    r"(?P<gap>(?:\s|│|·)+)git\+(?P<source>[^`\s│]+)"
)


def _split_git_source(source: str) -> tuple[str, str]:
    """A printed git source's URL and the commit it names, when it names one."""
    url, _, tail = source.rpartition("@")
    if url and re.fullmatch(r"[0-9a-f]{7,40}", tail):
        return url, tail
    return source, ""


def _pin_matches(pin: GitPin, name: str, address: str, revision: str) -> bool:
    """Whether a build's own sentence names this lock pin."""
    if name and _requirement_name(name) == _requirement_name(pin.name):
        return True
    if address and pin.address and address.startswith(pin.address):
        return True
    return bool(revision and pin.revision and revision == pin.revision)


def unavailable_offline_dependency(detail: str, tree: Path | str) -> str:
    """Why an offline build could not fetch a dependency, or ``""``.

    The reason names the dependency the build itself named, so a reader knows
    what the cache lacks. A lock's git pin is reported as a pin only when the
    build's own sentence is that pin's fetch: an uncached registry wheel fails
    with the same offline hint, and reporting the lock's pin for it sends the
    coordinator to the wrong cache entry. A build failure that names no
    dependency at all is the arm's own error and is raised as one.
    """
    text = detail or ""
    if not _UNREACHABLE_GIT_SOURCE.search(text):
        return ""
    pins = git_pins(tree)
    named: list[GitPin] = []
    for match in _FAILED_GIT_DEPENDENCY.finditer(text):
        address, revision = _split_git_source(match.group("source"))
        for pin in pins:
            if (
                _pin_matches(
                    pin,
                    _requirement_name(match.group("name")),
                    address,
                    revision,
                )
                and pin not in named
            ):
                named.append(pin)
    if named:
        named_text = ", ".join(f"`{pin.name}` at {pin.pin}" for pin in named)
        return (
            f"the pinned dependency {named_text} is not available offline, so the "
            "arm built no environment; sync the repository once with network "
            "access to cache that revision"
        )
    fetch = _FAILED_GIT_DEPENDENCY.search(text)
    if fetch:
        # A git source the build named that the lock does not record as a pin:
        # still that dependency's fetch, so it is named from the build's own
        # sentence rather than from the lock.
        address, revision = _split_git_source(fetch.group("source"))
        at = f" at revision `{revision}`" if revision else f" from {address}"
        return (
            f"the git dependency `{fetch.group('name')}`{at} is not available "
            "offline, so the arm built no environment; sync the repository once "
            "with network access to cache that revision"
        )
    missing = _CACHE_MISS_DEPENDENCY.search(text)
    if missing:
        name = missing.group("name")
        version = re.search(rf"\b{re.escape(name)}==(?P<version>[^\s,]+)", text)
        asked = f"`{name}=={version.group('version')}`" if version else f"`{name}`"
        return (
            f"the dependency {asked} is not in the local cache, so the arm built "
            "no environment; sync the repository once with network access to "
            "cache it"
        )
    return ""


def install_arm_project_metadata(tree, environment) -> None:
    """Expose a tree's declared entry points without invoking its build backend.

    Dependency sync deliberately skips the root project: archived revisions
    need not carry version-control metadata or an offline build backend. The
    disposable environment still needs the project's discovery metadata. A
    dynamic version is represented by an explicit local placeholder; this is
    discovery metadata, not a built distribution or a release version.

    Imports are local so the partitioned arm can execute this same function
    in its own interpreter without importing the coordinator's installation.
    """
    import configparser
    import re
    import tomllib
    from pathlib import Path

    root = Path(tree).resolve()
    manifest = root / "pyproject.toml"
    if not manifest.is_file():
        return
    project = tomllib.loads(manifest.read_text(encoding="utf-8")).get("project", {})
    if not project.get("name"):
        return
    name = re.sub(r"[-_.]+", "_", project["name"])
    version = project.get("version") or "0+arm"
    groups = dict(project.get("entry-points", {}))
    for key, group in (("scripts", "console_scripts"), ("gui-scripts", "gui_scripts")):
        if project.get(key):
            groups[group] = project[key]
    entries = configparser.ConfigParser(interpolation=None)
    entries.optionxform = str
    entries.read_dict(groups)
    sites = {
        *Path(environment).glob("lib/python*/site-packages"),
        *Path(environment).glob("lib64/python*/site-packages"),
    }
    windows_site = Path(environment) / "Lib" / "site-packages"
    if windows_site.is_dir():
        sites.add(windows_site)
    for site in sites:
        metadata = site / f"{name}-{version}.dist-info"
        metadata.mkdir(exist_ok=True)
        (metadata / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {project['name']}\nVersion: {version}\n",
            encoding="utf-8",
        )
        with (metadata / "entry_points.txt").open("w", encoding="utf-8") as stream:
            entries.write(stream)
        (site / f"{name}.pth").write_text(f"{root / 'src'}\n{root}\n", encoding="utf-8")


def sync_environment(
    tree: Path | str,
    *,
    main_checkout: Path | str | None = None,
    runner=None,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
) -> Path:
    """Build an environment inside ``tree`` holding its own declared dependencies.

    The environment is written inside the arm's tree, so releasing the tree
    releases it: nothing the landing leaves behind carries a second copy of the
    project's dependencies. ``--frozen`` is used when the revision committed its
    lock, so the environment installs exactly the pins the revision declares and
    the tree is never rewritten during a measurement.

    ``main_checkout`` names the checkout whose sibling projects the tree's
    relative path sources refer to; when it is given, those sources are linked
    before uv resolves them.
    """
    root = Path(tree)
    if main_checkout is not None:
        resolve_relative_path_sources(root, main_checkout)
    target = root / ".venv"
    # Sync dependencies without a build backend; discovery metadata for the
    # root project is installed directly into this disposable environment.
    command = ["uv", "sync", "--project", str(root), "--no-install-project", "--quiet"]
    if (root / "uv.lock").is_file() or (root / "uv.lock").is_symlink():
        command.append("--frozen")
    environment = {
        **os.environ,
        "UV_PROJECT_ENVIRONMENT": str(target),
        # An arm's build reads only what the cache already holds. A build that
        # reached the network would land whatever the registry served at that
        # minute, so two arms of one measurement could install different code.
        "UV_OFFLINE": "1",
    }
    finished = (runner or _RUN)(
        command,
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env=environment,
    )
    if finished.returncode:
        detail = f"{finished.stdout or ''}{finished.stderr or ''}".strip()
        pin = unavailable_offline_dependency(detail, root)
        if pin:
            raise OfflineDependencyUnavailableError(pin)
        raise BaseCheckoutError(
            f"could not build the environment {root} declares: {detail}"
        )
    install_arm_project_metadata(root, target)
    return target


def _link_environment(
    repo: Path,
    tree: Path,
    *,
    runner=None,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
) -> None:
    """Give a base tree the environment its revision's dependencies need.

    An armed command that names the project's interpreter by a relative path —
    ``.venv/bin/python`` — starts it in the base tree only when a ``.venv`` is
    there. When the repository's own environment already holds every dependency
    the tree's revision declares, the tree gets a link to it and the fleet's one
    environment is shared as before. When the revision declares a dependency
    that environment does not hold — a workspace package the run added — the
    tree gets an environment synced to its own manifest instead, built inside
    the tree so releasing the tree releases it.

    A repository with no environment and nothing declared is left alone: the
    arms then fail with the command's own error, which the measurement records
    as unreadable.
    """
    from reckon.crew.fleet_supervisor import resolved_environment

    environment = resolved_environment(repo)
    link = tree / ".venv"
    if link.exists() or link.is_symlink():
        return
    # No primary environment means no environment this tree could share, and
    # nothing to compare its declaration against: the arm keeps the behaviour
    # it had, failing with the command's own error rather than syncing a copy
    # the repository never asked for.
    if not environment.exists():
        return
    if not needs_synced_environment(tree, environment, main_checkout=repo):
        with contextlib.suppress(OSError):
            link.symlink_to(environment)
        return
    sync_environment(tree, main_checkout=repo, runner=runner, timeout=timeout)


@dataclass
class _ArmEnvironment:
    """The environment an in-place measured tree runs its arms in."""

    built: bool = False
    path: Path | None = None
    replaced_link: Path | None = None
    linked: tuple[Path, ...] = ()

    def overrides(self) -> dict[str, str]:
        """The variables an arm inherits so it resolves this environment."""
        if not self.built or self.path is None:
            return {}
        return {
            "VIRTUAL_ENV": str(self.path),
            "UV_PROJECT_ENVIRONMENT": str(self.path),
        }

    def release(self) -> None:
        """Remove the environment and source links this measurement created."""
        for link in self.linked:
            with contextlib.suppress(OSError):
                if link.is_symlink():
                    link.unlink()
        if not self.built or self.path is None:
            return
        shutil_rmtree(self.path)
        if self.replaced_link is not None:
            with contextlib.suppress(OSError):
                self.path.symlink_to(self.replaced_link)


def prepare_measured_tree(
    repo: Path,
    tree: Path,
    *,
    runner=None,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
) -> _ArmEnvironment:
    """Give an in-place arm's measured tree the environment its revision needs.

    The tree is left as it was unless its revision declares something the
    primary environment does not hold: a link to the primary environment is
    correct then, and nothing is built. Otherwise the tree gets an environment
    synced to its own manifest for as long as the measurement runs, and the
    caller releases it afterwards.
    """
    from reckon.crew.fleet_supervisor import resolved_environment

    environment = resolved_environment(repo)
    if not environment.exists():
        return _ArmEnvironment()
    if not needs_synced_environment(tree, environment, main_checkout=repo):
        return _ArmEnvironment()
    link = tree / ".venv"
    if link.exists() or link.is_symlink():
        if not link.is_symlink():
            # A real environment the landing did not build belongs to whoever
            # made it, and is not this measurement's to replace.
            return _ArmEnvironment()
        link.unlink()
    # The tree may sit anywhere — a run's worktree, not beside its checkout —
    # so its relative path sources are linked before uv resolves them, and the
    # links are released with the environment that needed them.
    linked = resolve_relative_path_sources(tree, repo)
    built = sync_environment(tree, runner=runner, timeout=timeout)
    return _ArmEnvironment(
        built=True,
        path=built,
        replaced_link=environment,
        linked=linked,
    )


def arm_excluded_paths(config: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The paths a partitioned arm's tree omits, as its project declares them.

    A project names the directories its tests never read — figures, media,
    large fixtures — at ``landing.arm_excluded_paths``. An arm's job otherwise
    unpacks the whole revision into the compute node's local disk, which is
    what filled a node's ``/tmp`` and ended one base arm mid-extraction. A
    configuration that declares nothing leaves the arm unpacking the whole
    revision, which is what every project did before the key existed.
    """
    landing = (config or {}).get("landing")
    if not isinstance(landing, Mapping):
        return ()
    declared = landing.get("arm_excluded_paths")
    if not isinstance(declared, (list, tuple)):
        return ()
    paths: list[str] = []
    for entry in declared:
        if not isinstance(entry, str):
            continue
        path = entry.strip().strip("/").removeprefix("./")
        if path:
            paths.append(path)
    return tuple(dict.fromkeys(paths))


def _archive_step(git: str, revision: str, excluded: Iterable[str]) -> str:
    """The shell step that unpacks one revision into the arm's local tree.

    An exclusion travels as a git pathspec so the archive never writes the
    path in the first place, rather than extracting it and deleting it after:
    what fills a node's disk is the write itself. With nothing excluded the
    step is the one every partitioned arm has always run.
    """
    quote = shlex.quote
    paths = tuple(excluded)
    if not paths:
        return f'{git} archive {quote(revision)} | tar -x -C "$scratch/tree"'
    spec = " ".join(quote(f":(exclude){path}") for path in paths)
    return f'{git} archive {quote(revision)} -- . {spec} | tar -x -C "$scratch/tree"'


def measure_timeout(config: Mapping[str, Any] | None) -> float:
    """The wall-clock bound for one measurement subprocess, in seconds.

    Read from ``landing.measure_timeout_seconds`` in resolved flight config, so
    a host can bound a slow project's suite without a code change. A config
    that declares no such key, or a value that is not a positive number, falls
    back to the shipped default rather than removing the bound.
    """
    landing = (config or {}).get("landing")
    value = (
        landing.get("measure_timeout_seconds", DEFAULT_MEASURE_TIMEOUT_SECONDS)
        if isinstance(landing, Mapping)
        else DEFAULT_MEASURE_TIMEOUT_SECONDS
    )
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return DEFAULT_MEASURE_TIMEOUT_SECONDS
    return float(value)


#: The longest wall clock each partition admits, in seconds, with ``None``
#: meaning the partition admits any length. A partition declared in neither this
#: table nor ``landing.partition_max_seconds`` is unbounded, because an unread
#: ceiling cannot justify refusing a declaration. A partition named neither
#: here nor in the config whose name ends in ``_debug`` takes
#: ``DEBUG_PARTITION_MAX_SECONDS``: every debug partition on the cluster caps
#: a job at one hour, and a longer request there is never started — it pends
#: with ``PartitionTimeLimit`` while the landing waits on it.
DEFAULT_PARTITION_MAX_SECONDS: dict[str, float | None] = {
    "all_debug": 3600.0,
    "rigel": None,
}
DEBUG_PARTITION_SUFFIX = "_debug"
DEBUG_PARTITION_MAX_SECONDS = 3600.0

_UNBOUNDED_SPELLINGS = frozenset({"unlimited", "unbounded", "none", "infinite"})

_UNSET = object()


def partition_max_seconds(
    partition: str,
    config: Mapping[str, Any] | None = None,
) -> float | None:
    """The longest wall clock one partition admits, in seconds.

    Read from the config key ``landing.partition_max_seconds``, a mapping of
    partition name to a number of seconds or an unbounded spelling. A partition
    the config does not name is read from the shipped table, then from the debug
    partitions' one-hour rule, and one none of them names is unbounded: an
    unknown ceiling admits, it never refuses. A ceiling
    the config does name but whose value cannot be read is refused, because a
    typo there must not quietly remove the limit the declaration is checked
    against. The duration is read by the one crew parser every other reader
    uses, so its refusal is the same message given everywhere.
    """
    landing = (config or {}).get("landing")
    declared = (
        landing.get("partition_max_seconds") if isinstance(landing, Mapping) else None
    )
    if isinstance(declared, Mapping) and partition in declared:
        raw = declared[partition]
        if raw is None or (
            isinstance(raw, str) and raw.strip().lower() in _UNBOUNDED_SPELLINGS
        ):
            return None
        try:
            return float(parse_duration(raw))
        except CrewError:
            accepted = ", ".join(sorted(_UNBOUNDED_SPELLINGS))
            raise ValueError(
                f"landing.partition_max_seconds[{partition!r}] is {raw!r}; "
                + duration_refusal(raw)
                + f"; or unbounded as one of {accepted}"
            ) from None
    if partition in DEFAULT_PARTITION_MAX_SECONDS:
        return DEFAULT_PARTITION_MAX_SECONDS[partition]
    if partition.endswith(DEBUG_PARTITION_SUFFIX):
        return DEBUG_PARTITION_MAX_SECONDS
    return None


def admitting_partition(
    bound_seconds: float,
    partition: str,
    long_partition: str,
    config: Mapping[str, Any] | None = None,
) -> str | None:
    """The partition a bound is submitted on, or ``None`` when none admits it.

    A bound longer than the short partition's maximum moves to the long one; a
    bound longer than both is one no configured partition admits, so the caller
    refuses rather than submitting a job the scheduler would end mid-run.
    """
    candidates = (partition, long_partition or "rigel")
    for name in candidates:
        if not name:
            continue
        maximum = partition_max_seconds(name, config)
        if maximum is None or bound_seconds <= maximum:
            return name
    return None


def _arm_records(record: Mapping[str, Any]) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Every arm one stored measurement carries, with the section it sits in."""
    for section in ("suite", "population"):
        container = record.get(section)
        if not isinstance(container, Mapping):
            continue
        for name in ("base", "head"):
            arm = container.get(name)
            if isinstance(arm, Mapping):
                yield section, arm


def _recorded_workers(section: str, arm: Mapping[str, Any]) -> int:
    """The worker count one stored arm ran at.

    A record written before the count was kept names none. Such a suite arm ran
    the armed command as it was written, one file at a time, while a population
    arm has always been submitted at ``POPULATION_WORKERS``. Reading the
    history that way keeps an old population arm's serial cost from being
    understated by its own parallelism, which would size every later bound
    below what the population actually costs.
    """
    value = arm.get("workers")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return POPULATION_WORKERS if section == "population" else 1


def seconds_per_file(record: Mapping[str, Any]) -> list[float]:
    """Each arm of one stored measurement as its serial seconds per file.

    An arm that recorded no elapsed time or no file count says nothing about a
    rate and is left out, so a record written before the pair was kept never
    contributes a division by zero or a fabricated zero rate.

    The rate is the cost of one file read on its own, not the wall clock one
    file cost while several ran at once: an arm that read 420 files in 4,020 s
    at eight workers contributes 76.6 s per file, not 9.6. Every bound is sized
    from that figure and then divided by the workers the next arm runs with, so
    the two terms cannot compound an arm's own parallelism twice.
    """
    rates: list[float] = []
    for section, arm in _arm_records(record):
        elapsed = arm.get("elapsed_seconds")
        count = arm.get("file_count")
        if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)):
            continue
        if isinstance(count, bool) or not isinstance(count, (int, float)) or count <= 0:
            continue
        if elapsed <= 0:
            continue
        workers = _recorded_workers(section, arm)
        rates.append(float(elapsed) * float(workers) / float(count))
    return rates


def median_seconds_per_file(records: Iterable[Mapping[str, Any]]) -> float | None:
    """A project's median seconds per file across its stored measurements.

    The median rather than the mean, because one arm that happened to run while
    the host was saturated is exactly the reading that must not set every later
    bound. ``None`` when no stored measurement carries a rate at all, which is
    what a project with no history has.
    """
    rates: list[float] = []
    for record in records:
        if isinstance(record, Mapping):
            rates.extend(seconds_per_file(record))
    if not rates:
        return None
    return statistics.median(rates)


def sized_rate(
    project_rate: float | None, previous: Mapping[str, Any] | None
) -> float | None:
    """The seconds per file a run's next arms are bounded by.

    The project's median is the reading for an ordinary population, and on its
    own it never moves for an outlier: a run whose change is imported by most of
    the suite timed out at the floor, and its retry was given the same floor,
    because its one slow reading sat among dozens of small ones. So the run's
    own last population arms set the least rate its next bounds use. A timed-out
    arm records the seconds it was given, so each repeat at least doubles the
    bound until the population fits. Suite arms are left out: they name one or
    two files, and their start-up cost read per file would size a population
    many times over.
    """
    own: list[float] = []
    if isinstance(previous, Mapping):
        population = previous.get("population")
        if isinstance(population, Mapping):
            own = seconds_per_file({"population": population})
    candidates = [rate for rate in (project_rate, *own) if rate]
    return max(candidates) if candidates else None


def arm_bound(
    floor: float,
    file_count: int,
    seconds_per_file: float | None,
    multiple: float = BOUND_MULTIPLE,
) -> float:
    """The wall-clock bound one arm runs under, in seconds.

    The larger of the configured floor and ``multiple`` times the arm's file
    count times the project's median seconds per file, so an arm whose
    population last took 900 s is given a bound above 900 s rather than a fixed
    figure that ignores its own history. An arm with no history — or one that
    names no files — is bounded by the floor, which is the only reading such an
    arm leaves.
    """
    if seconds_per_file is None or seconds_per_file <= 0 or file_count <= 0:
        return float(floor)
    return max(float(floor), float(multiple) * float(file_count) * seconds_per_file)


#: The most test-runner workers one arm is given. A population too big to read
#: serially inside the floor is divided across this many, and a population that
#: does not fit even then gets a bound sized from what it left, which may take
#: it to the partition that admits a longer job.
ARM_WORKER_CAP = POPULATION_WORKERS


def arm_size(
    floor: float,
    file_count: int,
    seconds_per_file: float | None,
    *,
    minimum_workers: int = 1,
    worker_cap: int = ARM_WORKER_CAP,
) -> tuple[int, float]:
    """The worker count and bound one arm is submitted with.

    An arm's bound covers what its population costs *at the way it runs*, not
    what it would cost serially. A population whose serial cost is more than
    the floor is read across enough workers that its projected wall clock fits
    the floor, and its bound is sized from that projection. A floor of 1,800 s
    over a population that costs 4,300 s serially is read at three workers,
    projects 1,433 s and is bounded at twice that, rather than being submitted
    one file at a time under the flat timeout and killed two thirds of the way
    through.

    A population that does not fit even at ``worker_cap`` workers gets a bound
    above the floor, sized from its projection. That bound is what sends the
    arm to the partition that admits a longer job, so the arm is ended by the
    scheduler only if the reading it was sized from was itself too
    optimistic — and the refusal then names the bound and how much of the
    population ran.

    ``minimum_workers`` is the count an arm runs at regardless: the importer
    population has always been read in parallel, so its bound is never sized
    below the parallelism it already runs with. An arm with no recorded rate,
    or one that names no files, keeps the floor and its minimum.
    """
    minimum = max(1, int(minimum_workers))
    if seconds_per_file is None or seconds_per_file <= 0 or file_count <= 0:
        return minimum, float(floor)
    serial = float(file_count) * float(seconds_per_file)
    fitting = math.ceil(serial / floor) if floor > 0 else 1
    workers = max(minimum, min(max(1, int(worker_cap)), fitting))
    return workers, arm_bound(floor, file_count, seconds_per_file / workers)


def _estimated_seconds(
    file_count: int, seconds_per_file: float | None, workers: int
) -> float:
    """The wall clock one arm is projected to take, or ``0.0`` with no rate."""
    if seconds_per_file is None or seconds_per_file <= 0 or file_count <= 0:
        return 0.0
    return float(file_count) * float(seconds_per_file) / max(1, int(workers))


#: The option spellings a test runner is told its worker count by.
_WORKER_OPTIONS = ("-n", "--numprocesses")


def _names_workers(argv: Sequence[str]) -> bool:
    """Whether a command already sets its own worker count.

    A command that does is left as the run wrote it: appending a second count
    would silently override the choice its author measured with. The separated,
    joined and ``--numprocesses`` spellings are all recognised, and the value
    itself need not be a number — ``-n auto`` is the author's choice too.
    """
    for token in argv:
        if token in _WORKER_OPTIONS:
            return True
        if token.startswith("--numprocesses="):
            return True
        if token.startswith("-n") and token[2:].isdigit():
            return True
    return False


def arm_command(argv: Sequence[str], workers: int, file_count: int) -> list[str]:
    """One arm's command, given the workers its population is read across.

    A population that fits its bound serially, an arm naming a single file and
    a command that already names its own worker count are run exactly as they
    were written. Only a population that would outrun the floor gains a worker
    count, and it is the same option the importer population's arms already
    carry, so an arm over the armed command and an arm over the importers are
    read the same way.
    """
    command = list(argv)
    if workers <= 1 or file_count <= 1:
        return command
    if _names_workers(command):
        return command
    return [*command, "-n", str(workers)]


def population_job_files(config: Mapping[str, Any] | None) -> int:
    """How many population files one scheduler job may read."""
    landing = (config or {}).get("landing") or {}
    raw = landing.get("population_job_files", DEFAULT_POPULATION_JOB_FILES)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return DEFAULT_POPULATION_JOB_FILES
    return int(raw)


def population_concurrent_shares(config: Mapping[str, Any] | None) -> int:
    """How many population shares are submitted to the scheduler at once.

    One at a time by default. Submitted together, four eight-worker shares were
    placed on one node and each ran about ten times slower than alone, so every
    share overran its job bound; one at a time each finished inside it. A
    project whose partition spreads jobs across nodes can raise it with
    ``landing.population_concurrent_shares``.
    """
    landing = (config or {}).get("landing") or {}
    raw = landing.get("population_concurrent_shares", 1)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return 1
    return int(raw)


def population_job_seconds(config: Mapping[str, Any] | None) -> float:
    """The longest wall clock one population job is estimated to carry."""
    landing = (config or {}).get("landing") or {}
    raw = landing.get("population_job_seconds", DEFAULT_POPULATION_JOB_SECONDS)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return DEFAULT_POPULATION_JOB_SECONDS
    if not math.isfinite(raw) or raw <= 0:
        return DEFAULT_POPULATION_JOB_SECONDS
    return float(raw)


def population_shares(
    files: Iterable[str],
    *,
    job_files: int,
    job_seconds: float,
    seconds_per_file: float | None,
) -> list[list[str]]:
    """Divide one population into the file sets its jobs each read.

    A population within one job's file count and projected wall clock is one
    share, so an ordinary population runs exactly as it did before. A larger
    population is divided into as many contiguous shares as either limit needs,
    and the shares partition the population: every file is in exactly one.

    The contiguous division is deterministic, so the base and head arms of one
    population are divided the same way and their added-failure comparison is
    unchanged. A projection is used only when the project has a measured rate;
    without one the file count is the sole limit.
    """
    names = list(files)
    count = len(names)
    if count == 0:
        return [[]]
    jobs = max(1, math.ceil(count / job_files))
    if seconds_per_file and seconds_per_file > 0 and job_seconds > 0:
        projected = count * float(seconds_per_file)
        jobs = max(jobs, math.ceil(projected / job_seconds))
    jobs = min(jobs, count)
    size = math.ceil(count / jobs)
    return [names[start : start + size] for start in range(0, count, size)]


#: The directory a src-layout project keeps its importable package under,
#: relative to the checkout root.
PACKAGE_SOURCE_DIRS = ("src",)

#: Resolves each named top-level package to the file it would be imported
#: from, without executing the package. A gate that names the main checkout's
#: file rather than the tree's is measuring another revision's code.
_PACKAGE_ORIGINS = """
import importlib.util, json, sys
names = json.loads(sys.argv[1])
origins = {}
for name in names:
    try:
        spec = importlib.util.find_spec(name)
    except Exception as error:
        origins[name] = "error: %s: %s" % (type(error).__name__, error)
    else:
        origins[name] = "" if spec is None else (spec.origin or "")
print(json.dumps(origins))
"""


def tree_package_root(tree: Path | str) -> Path:
    """The directory a tree's own package is imported from."""
    root = Path(tree)
    for name in PACKAGE_SOURCE_DIRS:
        candidate = root / name
        if candidate.is_dir():
            return candidate
    return root


def tree_import_path(tree: Path | str, inherited: str = "") -> str:
    """``tree``'s package root first on the import path, then what was inherited.

    A shared environment holding an editable install of a project's main
    checkout puts that checkout on the import path through site-packages. An
    arm running in another tree then imports the main checkout's package, and
    the gate measures a revision the delivery did not produce: a test of a
    module the node added cannot even be collected, and a passing gate can pass
    on the main branch's code. Preceding the shared entries with the tree's own
    package root resolves the package from the tree under measurement.
    """
    root = Path(tree)
    package_root = tree_package_root(root)
    parts = [str(package_root)]
    if package_root != root:
        parts.append(str(root))
    for entry in (inherited or "").split(os.pathsep):
        if entry and entry not in parts:
            parts.append(entry)
    return os.pathsep.join(parts)


def arm_import_environment(
    tree: Path | str, declared: Mapping[str, str] | None
) -> dict[str, str]:
    """The environment an arm runs under, with its own tree first on the path."""
    environment = {**os.environ, **(declared or {})}
    environment["PYTHONPATH"] = tree_import_path(
        tree, environment.get("PYTHONPATH", "")
    )
    return environment


def main_checkout_packages(repo: Path | str) -> tuple[str, ...]:
    """The top-level packages the project's main checkout provides."""
    root = Path(repo)
    roots = [root / name for name in PACKAGE_SOURCE_DIRS if (root / name).is_dir()]
    if not roots:
        roots = [root]
    names: set[str] = set()
    for import_root in roots:
        try:
            children = list(import_root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or not child.name.isidentifier():
                continue
            if child.name.startswith("_") or not (child / "__init__.py").is_file():
                continue
            names.add(child.name)
    return tuple(sorted(names))


#: A program name that starts a Python interpreter.
_INTERPRETER_NAME = re.compile(r"(?:pythonw?|pypy)(?:\d+(?:\.\d+)*)?[dt]?")


def arm_import_interpreter(
    argv: Sequence[str],
    tree: Path | str,
    declared: Mapping[str, str] | None = None,
) -> str:
    """The interpreter an arm's own command starts, when it names one.

    The package a landing arm imports is resolved against the interpreter it
    runs, and the shared environment's editable install lives in that
    interpreter's site-packages. The command's own tokens are read first, then
    the environment the arm is given, then the tree's link to the shared
    environment, so the reading is the arm's rather than the lander's.
    """
    for token in list(argv)[:4]:
        name = Path(token).name
        if name in {"env", "timeout", "uv", "run"}:
            continue
        if _INTERPRETER_NAME.fullmatch(name):
            candidate = Path(token)
            if "/" not in token:
                return token
            return str(candidate if candidate.is_absolute() else Path(tree) / token)
        break
    settings = declared or {}
    candidates = []
    project_environment = settings.get("UV_PROJECT_ENVIRONMENT") or settings.get(
        "VIRTUAL_ENV"
    )
    if project_environment:
        candidates.append(Path(project_environment) / "bin" / "python")
    candidates.append(Path(tree) / ".venv" / "bin" / "python")
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return sys.executable


def foreign_import_refusal(
    tree: Path | str,
    repo: Path | str | None,
    declared: Mapping[str, str] | None = None,
    argv: Sequence[str] = (),
) -> str:
    """The refusal stated when a gate would import another checkout's package.

    Returns ``""`` when every package the main checkout provides resolves
    ``inside`` the tree, and a reason naming both paths when one resolves to
    the main checkout instead. The reading is taken with the same import path
    the arm runs under, by resolving each name without executing it, so a gate
    is refused before its tests run rather than passing on the main branch's
    code. An interpreter that cannot be started, or a name that cannot be
    resolved at all, states nothing about the tree: the arm runs and reports.
    """
    if repo is None:
        return ""
    root = Path(tree)
    repository = Path(repo)
    try:
        if root.resolve() == repository.resolve():
            return ""
    except OSError:
        return ""
    if not root.is_dir():
        return ""
    names = main_checkout_packages(repository)
    if not names:
        return ""
    environment = arm_import_environment(root, declared)
    interpreter = arm_import_interpreter(argv, root, environment)
    try:
        finished = subprocess.run(
            [interpreter, "-c", _PACKAGE_ORIGINS, json.dumps(list(names))],
            cwd=str(root),
            env=environment,
            capture_output=True,
            text=True,
            timeout=60.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if finished.returncode:
        return ""
    try:
        origins = json.loads(finished.stdout or "{}")
    except ValueError:
        return ""
    package_root = tree_package_root(root)
    for name in names:
        origin = str(origins.get(name) or "")
        if not origin or origin.startswith("error:"):
            continue
        path = Path(origin)
        try:
            inside = path.resolve().is_relative_to(root.resolve())
        except OSError:
            inside = False
        if not inside:
            return (
                f"the gate would import the package {name!r} from {path}, "
                "which is outside the tree being landed; the tree's package "
                f"root is {package_root}"
            )
    return ""


#: The command header an arm's log carries: the exact command the arm ran,
#: after the environment its own submission set.
_ARM_COMMAND_LINE = re.compile(r"^# command: (?P<command>.*)$", re.MULTILINE)


def _arm_receipt(output: str) -> int | None:
    """The status an arm's own trap reported, or ``None`` for an interrupted arm.

    The trap writes the receipt last, but the arm's own delayed sweep is
    scheduled after it and its bookkeeping line is appended after that. So the
    log's last ``EXIT=`` line is the receipt, and a log that carries none was
    interrupted before it reached one.
    """
    matches = list(_EXIT_RECEIPT.finditer(output or ""))
    return None if not matches else int(matches[-1].group(1))


def _arm_command_tokens(line: str) -> list[str]:
    """The program tokens an arm's command header names, without its environment.

    A submitted arm prints ``env NAME=value ... <command>``, because its
    submission sets the armed command's environment; the tokens after the
    assignments are the program the arm ran, and they are what a later attempt
    compares its own command against.
    """
    try:
        tokens = shlex.split(line)
    except ValueError:
        return []
    if tokens and tokens[0] == "env":
        tokens = tokens[1:]
        while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
            tokens = tokens[1:]
    return tokens


class _ReusableArms:
    """The complete arm logs an earlier attempt left for a reclaimed measure.

    The admission service reclaims a landing request whose attempt the restart
    left dead and measures it again. An arm that already finished answers a
    question the new attempt would otherwise spend a scheduler job asking
    again, and a delivery waits a whole second measurement for nothing. The log
    decides it: complete when it carries the ``EXIT=`` receipt the arm's own
    trap prints, and this measure's when its header names the same revision and
    command. A log that is missing, incomplete, or names another revision or
    command is left for the arm to run again.

    The index is built once, when the attempt begins, so a log this attempt
    writes is never read back over an arm it has not yet run. Each candidate is
    consumed when it is used, because the same revision and command recur across
    an arm's repeats and each repeat needs its own reading.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._found = self._index()

    def _index(self) -> dict[tuple[str, tuple[str, ...]], list[tuple[Path, str, int]]]:
        found: dict[tuple[str, tuple[str, ...]], list[tuple[Path, str, int]]] = {}
        if not self.root.is_dir():
            return found
        for path in sorted(self.root.rglob("*.log")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            identity = _reusable_arm_identity(text)
            if identity is None:
                continue
            revision, tokens, status = identity
            found.setdefault((revision, tuple(tokens)), []).append((path, text, status))
        return found

    def find(
        self, revision: str, command: Sequence[str], file_count: int
    ) -> Arm | None:
        """One complete earlier reading of this arm, or ``None`` to run it."""
        candidates = self._found.get((revision, tuple(command)))
        if not candidates:
            return None
        path, text, status = candidates.pop(0)
        ids = failing_ids(text)
        return Arm(
            tuple(command),
            status,
            ids,
            str(path),
            file_count=file_count,
            node=arm_node(text),
            collected_nothing=collects_no_tests(text, status),
            # A reclaimed log that shows the launcher never running the command
            # reads the same way a fresh attempt does: nothing was measured, so
            # the command, not the tree, is what a coordinator is sent to.
            unmeasured_reason=could_not_start_line(text, status, ids),
            reused=True,
        )


def _reusable_arm_identity(
    text: str,
) -> tuple[str, list[str], int] | None:
    """The revision, command and status a complete arm log names, or ``None``.

    A log is complete when it carries the arm's ``EXIT=`` receipt. Its
    revision and command headers are what a later attempt matches on. A log
    whose arm met a node's storage failure is not reused: the answer belongs to
    that node, and measuring again may place the arm somewhere it can run.
    """
    status = _arm_receipt(text)
    if status is None:
        return None
    header = _ARM_HEADER.search(text)
    command = _ARM_COMMAND_LINE.search(text)
    if header is None or command is None:
        return None
    tokens = _arm_command_tokens(command.group("command"))
    if not tokens or storage_failure(text):
        return None
    return header.group("revision"), tokens, status


def _arm(
    command: Sequence[str],
    tree: Path,
    log_path: Path,
    run,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
    environment: Mapping[str, str] | None = None,
    file_count: int = 0,
    revision: str = "",
    reuse: _ReusableArms | None = None,
    workers: int = 1,
    estimated_seconds: float = 0.0,
) -> Arm:
    """Run one command at one tree and record its failure reported ids.

    ``environment`` is the armed command's own leading assignments, layered
    over the measurement's environment; a caller that names none inherits the
    parent's. ``file_count`` is how many files this arm's population reads,
    which with the elapsed time is what a later arm's bound is sized from.

    The command is bounded: a run that exceeds ``timeout`` is recorded as
    unreadable and no failure id is taken from whatever it had printed, because
    a partial log does not say whether the id after it would have failed. A
    timed-out arm still records the seconds it was given, which is the reading
    that widens the next bound.

    ``workers`` and ``estimated_seconds`` are the worker count the arm ran
    with and the wall clock its population was projected to take at that
    count. They are recorded so a later bound is sized from the arm's serial
    cost rather than from its parallelism, and so a timed-out arm's refusal can
    say what share of its population it reached.

    A reclaimed measure passes ``reuse``, the complete logs an earlier attempt
    left. When one names this arm's revision and command it is read back here
    and the command is not run. An in-place arm writes the same revision and
    command header a submitted arm's own script prints, so its log is read back
    by the same rule.
    """
    argv = list(command)
    if reuse is not None:
        earlier = reuse.find(revision, argv, file_count)
        if earlier is not None:
            return earlier
    log_path.parent.mkdir(parents=True, exist_ok=True)
    partitioned = getattr(run, "partitioned", False)
    if partitioned:
        # A partitioned arm builds its own tree on the node that runs it, so
        # its import path is set from the tree it builds there.
        extra = {
            "arm_log_path": str(log_path),
            "arm_environment": environment or {},
        }
    else:
        # The arm runs at this tree, so this tree's package must be the one it
        # imports: the shared environment may carry an editable install of the
        # main checkout; that path is inherited beneath the tree's own root.
        extra = {"env": arm_import_environment(tree, environment)}
    handle = (
        contextlib.nullcontext(None)
        if partitioned
        else log_path.open("x", encoding="utf-8")
    )
    with handle as stream:
        if stream is not None:
            # The same header a submitted arm's script prints, written before
            # the command runs so an interrupted in-place arm is attributable
            # to its revision and command after the interruption.
            stream.write(
                f"# revision: {revision}\n"
                f"# host: {socket.gethostname()}\n"
                f"# tree: {tree}\n"
                f"# environment: {'synced' if (tree / '.venv').is_dir() and not (tree / '.venv').is_symlink() else 'primary'}\n"
                f"# command: {shlex.join(argv)}\n"
            )
            stream.flush()
        started = time.monotonic()
        try:
            finished = run(
                argv,
                cwd=str(tree),
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
                **extra,
            )
        except subprocess.TimeoutExpired as expired:
            elapsed = time.monotonic() - started
            partial = f"{expired.stdout or ''}{expired.stderr or ''}"
            if stream is not None:
                stream.write(f"timed out after {timeout}s\n{partial}")
            return Arm(
                tuple(argv),
                None,
                (),
                str(log_path),
                timed_out=True,
                elapsed_seconds=elapsed,
                file_count=file_count,
                workers=workers,
                estimated_seconds=estimated_seconds,
            )
        except OSError as exc:
            elapsed = time.monotonic() - started
            if stream is not None:
                stream.write(f"{type(exc).__name__}: {exc}\n")
            return Arm(
                tuple(argv),
                None,
                (),
                str(log_path),
                unreadable_reason=f"{type(exc).__name__}: {exc}",
                elapsed_seconds=elapsed,
                file_count=file_count,
            )
        elapsed = time.monotonic() - started
        output = f"{finished.stdout or ''}{finished.stderr or ''}"
        if stream is not None:
            stream.write(output)
            if output and not output.endswith("\n"):
                stream.write("\n")
            stream.write(f"EXIT={finished.returncode}\n")
        # A node that could not create its temporary directory, or ran out of
        # space, makes the runner report every file as a setup error. Those
        # errors are the node's, not the code's, so the arm records them as its
        # own failure and reports no test ids: a reader sees an arm that could
        # not run, naming the node, rather than a suite that failed.
        failed_storage = storage_failure(output)
        named_ids = () if failed_storage else failing_ids(output)
        return Arm(
            tuple(argv),
            int(finished.returncode),
            named_ids,
            str(log_path),
            unreadable_reason=str(getattr(finished, "unreadable_reason", "") or ""),
            submission_failed=bool(getattr(finished, "submission_failed", False)),
            setup_failed=bool(getattr(finished, "setup_failed", False)),
            elapsed_seconds=elapsed,
            file_count=file_count,
            workers=workers,
            estimated_seconds=estimated_seconds,
            # A partitioned arm's log carries the node it ran on; an in-place
            # arm ran here, which is the node a storage failure is charged to.
            node=arm_node(output),
            storage_failure=failed_storage,
            # A partitioned runner that read the scheduler's own cancel line
            # reports the timeout here; an arm that simply exceeded the
            # client-side ceiling is reported by the branch above.
            timed_out=bool(getattr(finished, "timed_out", False)),
            job_id=str(getattr(finished, "job_id", "") or ""),
            time_limit=str(getattr(finished, "time_limit", "") or ""),
            collected_nothing=collects_no_tests(output, int(finished.returncode)),
            unmeasured_reason=could_not_start_line(
                output, int(finished.returncode), named_ids
            ),
        )


def _combine_share_arms(arms: Sequence[Arm], command: Sequence[str]) -> Arm:
    """One population arm from the jobs a split population ran as.

    An arm's failure ids are the union of its shares', so an arm's added
    failures are the same whether its population ran as one job or several. A
    share that timed out makes the whole arm timed out rather than clean,
    because a partial log does not say which ids would have failed next, so no
    id is taken from any share. The first share that could not be read as a
    result makes the whole arm unreadable and supplies its own account.
    """
    elapsed = sum(arm.elapsed_seconds for arm in arms)
    file_count = sum(arm.file_count for arm in arms)
    jobs = ",".join(arm.job_id for arm in arms if arm.job_id)
    limit = next((arm.time_limit for arm in arms if arm.time_limit), "")
    workers = max((arm.workers for arm in arms), default=1)
    estimated = sum(arm.estimated_seconds for arm in arms)

    def combined(**fields: Any) -> Arm:
        return Arm(
            tuple(command),
            fields.pop("exit_status", None),
            fields.pop("failure_ids", ()),
            "; ".join(arm.log_path for arm in arms if arm.log_path),
            elapsed_seconds=elapsed,
            file_count=file_count,
            job_id=jobs,
            time_limit=limit,
            workers=workers,
            estimated_seconds=estimated,
            **fields,
        )

    for arm in arms:
        if arm.timed_out:
            return combined(timed_out=True, node=arm.node)
    for arm in arms:
        if arm.storage_failure:
            return combined(storage_failure=arm.storage_failure, node=arm.node)
    for arm in arms:
        if arm.unmeasured_reason:
            # One share that never started means the whole arm measured
            # nothing: the remaining shares' failure ids are the other shares',
            # and no comparison can be taken against an arm that did not run.
            return combined(
                unmeasured_reason=arm.unmeasured_reason,
                unreadable_reason=arm.unreadable_reason,
                node=arm.node,
            )
    for arm in arms:
        if not arm.readable and not arm.collected_nothing:
            return combined(
                unreadable_reason=arm.unreadable_reason,
                submission_failed=arm.submission_failed,
                setup_failed=arm.setup_failed,
                node=arm.node,
            )
    failures = tuple(
        dict.fromkeys(test_id for arm in arms for test_id in arm.failure_ids)
    )
    return combined(
        exit_status=1 if failures else 0,
        failure_ids=failures,
        collected_nothing=bool(arms) and all(arm.collected_nothing for arm in arms),
        node=next((arm.node for arm in arms if arm.node), ""),
        reused=bool(arms) and all(arm.reused for arm in arms),
    )


def _population_arm(
    armed_argv: Sequence[str],
    files: Sequence[str],
    *,
    tree: Path,
    log_path: Path,
    runner,
    variables: Mapping[str, str],
    floor: float,
    config: Mapping[str, Any] | None,
    rate: float | None,
    partition: str,
    revision: str = "",
    reuse: _ReusableArms | None = None,
    note: Callable[[int, int, float], None] | None = None,
) -> Arm:
    """Run one population arm, split across jobs when it does.

    A population within one job's file count and projected wall clock runs as
    one job, exactly as before. A larger one is divided into contiguous shares
    that partition it; each share is submitted as its own bounded job and the
    arm's failure ids are their union. An in-place measure has no scheduler to
    run the shares in parallel, so it keeps one command.

    Each share's bound is sized from its own population at the workers it is
    submitted with, so a share that is small but slow is not read under the
    bound a fast one left.
    """
    names = list(files)

    def sized(count: int) -> tuple[int, float]:
        return arm_size(floor, count, rate, minimum_workers=POPULATION_WORKERS)

    shares = (
        population_shares(
            names,
            job_files=population_job_files(config),
            job_seconds=population_job_seconds(config),
            seconds_per_file=rate,
        )
        if partition
        else [names]
    )
    if len(shares) == 1:
        share_workers, share_bound = sized(len(names))
        command = [*armed_argv, *names, "-n", str(share_workers)]
        if note is not None:
            note(len(names), share_workers, share_bound)
        return _arm(
            command,
            tree,
            log_path,
            runner,
            share_bound,
            variables,
            file_count=len(names),
            revision=revision,
            reuse=reuse,
            workers=share_workers,
            estimated_seconds=_estimated_seconds(len(names), rate, share_workers),
        )

    def run_share(index: int, share: Sequence[str]) -> Arm:
        share_workers, share_bound = sized(len(share))
        command = [*armed_argv, *share, "-n", str(share_workers)]
        if note is not None:
            note(len(share), share_workers, share_bound)
        # A retried landing measures into the same run directory, where an
        # earlier attempt's share logs still stand; each share takes a fresh
        # name the way the whole-arm log does.
        from reckon.crew.promotion_gate import _unused_log_path

        share_log = _unused_log_path(
            log_path.with_name(f"{log_path.stem}.{index}{log_path.suffix}")
        )
        return _arm(
            command,
            tree,
            share_log,
            runner,
            share_bound,
            variables,
            file_count=len(share),
            revision=revision,
            reuse=reuse,
            workers=share_workers,
            estimated_seconds=_estimated_seconds(len(share), rate, share_workers),
        )

    # Each share is its own scheduler job and the submit blocks until that job
    # ends. How many run at once is a flight setting: together on one node they
    # slowed each other past their job bound, so the default is one at a time,
    # which an attempt owned across a service reload can now wait out.
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    workers = min(len(shares), population_concurrent_shares(config))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(copy_context().run, run_share, index, share)
            for index, share in enumerate(shares)
        ]
        arms = [future.result() for future in futures]
    whole = [*armed_argv, *names, "-n", str(POPULATION_WORKERS)]
    return _combine_share_arms(arms, whole)


def partition_for_bound(
    partition: str,
    long_partition: str,
    bound_seconds: float,
    config: Mapping[str, Any] | None = None,
) -> str:
    """The partition a measure runs on, given its bound.

    The first of the measure partition and the long partition whose declared
    maximum admits the bound, so the partition a declaration is checked against
    and the partition its arm is submitted to are one decision. The shipped
    table encodes the hour rule: a bound past an hour takes the long partition,
    because the short partitions end a job that outlives them rather than
    letting it finish. A bound no configured partition admits still goes to the
    long one, so the scheduler's own refusal is the visible outcome rather than
    a silent swap to a partition the measure did not name.
    """
    return (
        admitting_partition(bound_seconds, partition, long_partition, config)
        or long_partition
        or "rigel"
    )


def time_limit_text(bound_seconds: float) -> str:
    """A scheduler time limit as the ``HH:MM:SS`` a submission carries."""
    seconds = max(1, math.ceil(bound_seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def gate_profiles(config: Mapping[str, Any] | None) -> Mapping[str, Mapping[str, Any]]:
    """The named gate profiles a project's flight layer declares.

    A profile lives under ``landing.gate_profiles`` in the resolved config, keyed
    by the name a caller writes on ``--partition``. An absent or malformed
    section declares none, which is the shape every project had before the
    section existed: a bare partition name keeps submitting exactly as before.
    """
    landing = (config or {}).get("landing")
    if not isinstance(landing, Mapping):
        return {}
    profiles = landing.get("gate_profiles")
    if not isinstance(profiles, Mapping):
        return {}
    return {
        str(name): profile
        for name, profile in profiles.items()
        if isinstance(profile, Mapping)
    }


def gate_profile(
    config: Mapping[str, Any] | None, name: str
) -> Mapping[str, Any] | None:
    """The gate profile ``name`` selects, or ``None`` when no profile carries it."""
    return gate_profiles(config).get(str(name))


def gate_profile_time_seconds(profile: Mapping[str, Any]) -> float | None:
    """A profile's default time limit in seconds, or None when it declares none.

    The time is read by the one crew duration parser. A profile whose time is
    absent, zero or unreadable declares no default, so the caller's own bound
    stands.
    """
    raw = profile.get("time")
    if raw is None or isinstance(raw, bool) or not str(raw).strip():
        return None
    try:
        seconds = float(parse_duration(raw))
    except CrewError:
        return None
    return seconds if seconds > 0 else None


def gate_bound_seconds(
    config: Mapping[str, Any] | None, partition: str, bound_seconds: float
) -> float:
    """The bound a submission to ``partition`` actually executes under.

    A profile's default time is the shortest bound its job may carry, so it
    raises a caller's shorter bound and never shortens a longer one. A caller
    that waits on the submission needs this figure rather than the one it
    passed in: waiting for the shorter bound would kill a job the scheduler
    was still running and read the kill as the gate's own timeout.
    """
    profile = gate_profile(config, partition)
    if profile is not None:
        profile_time = gate_profile_time_seconds(profile)
        if profile_time is not None:
            return max(float(bound_seconds), profile_time)
    return float(bound_seconds)


def _gate_profile_resource_options(profile: Mapping[str, Any]) -> list[str]:
    """The scheduler resource options a profile's submission carries.

    These are exactly the resources a profile can demand beyond its partition:
    a reservation, a gres request, a CPU count and a reservation of memory.
    ``memory`` is always present on a loaded profile, so the job always states
    the memory it requests rather than falling back to the shipped default. A
    profile that names no CPU count keeps the shipped population's, so a
    profile that omits it does not silently run its arms one CPU at a time.
    """
    options: list[str] = []
    reservation = str(profile.get("reservation") or "").strip()
    if reservation:
        options.append(f"--reservation={reservation}")
    gres = str(profile.get("gres") or "").strip()
    if gres:
        options.append(f"--gres={gres}")
    cpus = profile.get("cpus")
    if cpus:
        options.append(f"--cpus-per-task={int(cpus)}")
    else:
        options.append(f"--cpus-per-task={POPULATION_WORKERS}")
    memory = profile.get("memory")
    if memory is not None and str(memory).strip():
        options.append(f"--mem={str(memory).strip()}")
    return options


#: The largest arm script passed to its job as an argument. The kernel refuses
#: a single argument over 128 KiB, and the script also rides inside the
#: submission's own wrapped command, so the bound sits well below that.
INLINE_SCRIPT_LIMIT_BYTES = 64 * 1024


def partition_submission(
    *,
    script: str,
    partition: str,
    long_partition: str,
    bound_seconds: float,
    chdir: Path,
    log_path: Path,
    config: Mapping[str, Any] | None = None,
    exclude_nodes: Iterable[str] = (),
) -> tuple[str, list[str], dict[str, str]]:
    """The one batch submission form every partitioned measure uses.

    The argv and the environment are built here and nowhere else, so a caller
    submitting to a measure partition cannot drift from the form the landing
    measure uses. ``sbatch --wait`` submits a job of its own and blocks until
    that job ends; the job runs the script as an ``srun`` step inside itself,
    because a bare ``srun`` from the fleet node stays inside the fleet
    allocation whatever partition it names. The job's ``--time`` is the
    caller's bound rendered as ``HH:MM:SS``, so the scheduler ends an overrun
    rather than leaving it to a client-side timeout, and the caller's
    scheduler variables are removed so the job is not attached to whatever
    allocation the submission came from.

    ``partition`` may name a gate profile the project's flight layer declares.
    A profile fixes the partition, reservation, gres, memory, CPU count and a
    default time, and every one of them is passed to the submission; its
    default time raises the bound but never shortens a caller's longer one.
    A name no profile carries is submitted exactly as a bare partition always
    was.

    The selected partition is returned beside them, because a caller that
    reports where its measure ran needs the partition the bound chose rather
    than the one that was declared for short bounds.
    """
    log_path = Path(log_path).absolute()
    excluded = sorted(
        {str(node).strip() for node in exclude_nodes if str(node).strip()}
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # Reserve both outputs before submission; the task appends only to this run's files.
    with log_path.open("x", encoding="utf-8"):
        pass
    with Path(f"{log_path}.scheduler").open("x", encoding="utf-8"):
        pass
    # An arm's script names every test file of its population, and a large
    # population's script passed the kernel's limit on one argument, so the
    # submission failed before it started ("Argument list too long"). Such a
    # script is handed to the job as a file beside its log, on shared storage
    # the job's node reads; a script that fits in an argument is passed as one.
    script_path: Path | None = None
    if len(script.encode("utf-8")) > INLINE_SCRIPT_LIMIT_BYTES:
        script_path = Path(f"{log_path}.sh")
        with script_path.open("x", encoding="utf-8") as handle:
            handle.write(script)
    profile = gate_profile(config, partition)
    if profile is not None:
        selected = str(profile["partition"])
        bound_seconds = gate_bound_seconds(config, partition, bound_seconds)
        resource_options = _gate_profile_resource_options(profile)
    else:
        selected = partition_for_bound(partition, long_partition, bound_seconds, config)
        resource_options = [
            f"--cpus-per-task={POPULATION_WORKERS}",
            "--mem=32G",
        ]
    bound = time_limit_text(bound_seconds)
    step_argv = ["srun", f"--partition={selected}", f"--time={bound}", "--ntasks=1"]
    step_argv.extend(resource_options)
    step_argv.extend(
        ["bash", str(script_path)]
        if script_path is not None
        else ["bash", "-c", script]
    )
    step = shlex.join(step_argv) + " >> " + shlex.quote(str(log_path)) + " 2>&1"
    argv = [
        "sbatch",
        "--wait",
        "--parsable",
        "--open-mode=append",
        f"--partition={selected}",
        f"--time={bound}",
        "--nodes=1",
        "--ntasks=1",
        *([f"--exclude={','.join(excluded)}"] if excluded else []),
        *resource_options,
        f"--output={log_path}.scheduler",
        f"--error={log_path}.scheduler",
        f"--chdir={chdir}",
        "--wrap",
        step,
    ]
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("SLURM_", "SBATCH_"))
    }
    environment["RECKON_ALLOW_NESTED_LAUNCH"] = "1"
    environment["TMPDIR"] = NODE_LOCAL_TEMP_ROOT
    return selected, argv, environment


def _delivered_head(tree: Path) -> str:
    """The revision a delivered worktree is at, when it can be read.

    The head of the tree a run delivered is the revision that holds the test
    files the run added, so it is what a measurement tree that lacks one of
    them carries it from. An unreadable head leaves the caller to fall back to
    the revision it already has, and the arm then refuses naming what it could
    not find.

    The read is the repository's shared commit resolver's, so a bound or a
    revision validation fixed there reaches this caller too rather than
    leaving a second reader to disagree with it.
    """
    from reckon.crew.recovery import _resolve_commit

    return _resolve_commit(tree, "HEAD")


def _carry_line(git: str, relative: str, revision: str) -> str:
    """One shell step carrying a test file the measurement tree lacks.

    The archive is named so a failure says which path was asked for and which
    revision it was asked of, rather than letting ``git archive`` and ``tar``
    each print a fragment of the same failure into the arm's log. A path the
    revision does not hold cannot be carried, so the tree cannot be built and
    the arm stops with that sentence instead of running a suite over a tree
    that is missing a file the node declared.
    """
    quote = shlex.quote
    return (
        f'if [ ! -e "$scratch/tree"/{quote(relative)} ]; then '
        f"{{ {git} archive {quote(revision)} -- {quote(relative)} | "
        'tar -x -C "$scratch/tree"; } || { '
        'printf "cannot build the measurement tree: %s is not present at '
        f'revision %s\\n" {quote(relative)} {quote(revision)} >&2; '
        "exit 4; }; fi"
    )


def _arm_host(arm_log: str) -> str:
    """The node the arm's own header names, or ``""`` when it printed none."""
    match = _ARM_HEADER.search(arm_log or "")
    return match.group("host") if match else ""


def _submit_delayed_sweep(
    host: str,
    *,
    limit_seconds: float,
    partition: str,
    source: Path,
    log_path: Path,
    runner,
    env: Mapping[str, str],
) -> str:
    """Send a sweep to an arm's node, to run once a leftover tree is old.

    A sweep submitted now would find the tree younger than the partition's
    limit and keep it, so the job is scheduled to begin when the limit has
    passed: at that moment a tree no live job holds is by definition one the
    scheduler ended. This is what reaches a node the lander places no further
    arm on, which is the case the arm's own startup sweep cannot cover.

    The sweep is bookkeeping, never evidence, so a refusal to submit is
    recorded on the arm's log and never raises.
    """
    minutes = max(1, math.ceil(limit_seconds / 60))
    sweep_log = log_path.parent / f"{log_path.stem}-arm-sweep.log"
    # The arm prints its host as hostname(1) gives it, with the domain; the
    # scheduler knows its nodes by the short name and refuses the qualified one
    # as an invalid node name.
    node = host.split(".", 1)[0]
    argv = [
        "sbatch",
        "--parsable",
        f"--partition={partition}",
        f"--nodelist={node}",
        "--time=00:15:00",
        f"--begin=now+{minutes}",
        "--nodes=1",
        "--ntasks=1",
        "--job-name=landing-arm-sweep",
        f"--output={sweep_log}",
        f"--error={sweep_log}",
        "--wrap",
        arm_sweep_command(limit_seconds, source),
    ]
    try:
        finished = runner(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=dict(env),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        with log_path.open("a") as stream:
            stream.write(f"arm sweep on {host} not submitted: {exc}\n")
        return ""
    if finished.returncode:
        with log_path.open("a") as stream:
            stream.write(
                f"arm sweep on {host} not submitted: "
                f"{(finished.stderr or finished.stdout or '').strip()}\n"
            )
        return ""
    job_id = (finished.stdout or "").strip().splitlines()
    named = job_id[0].split(";")[0] if job_id else ""
    with log_path.open("a") as stream:
        stream.write(f"arm sweep on {host} scheduled as job {named}\n")
    return named


def _partition_runner(
    runner,
    *,
    repo: Path,
    base_tree: Path,
    base_sha: str,
    head_sha: str,
    partition: str,
    long_partition: str,
    test_files: Iterable[str],
    config: Mapping[str, Any] | None = None,
    exclude_nodes: Iterable[str] = (),
    delivery_base_sha: str = "",
    delivery_base_tree: Path | None = None,
):
    """Submit each arm as an independent job with its own revision checkout.

    ``exclude_nodes`` names nodes the scheduler must not place the job on. A
    re-measurement whose first attempt met a node's exhausted storage excludes
    that node, so the arm is measured somewhere it can run.
    """
    common = _git(
        repo,
        "rev-parse",
        "--path-format=absolute",
        "--git-common-dir",
        timeout=DEFAULT_MEASURE_TIMEOUT_SECONDS,
    )
    if common.returncode:
        raise BaseCheckoutError("the shared git directory could not be read")
    git_dir = Path(common.stdout.strip())
    shared_repo = git_dir.parent
    from reckon.crew.fleet_supervisor import resolved_environment

    environment = resolved_environment(repo)
    carried = tuple(test_files)
    excluded = arm_excluded_paths(config)
    source = Path(__file__).resolve().parents[2]
    declared_at: dict[str, frozenset[str]] = {}
    locked_at: dict[str, bool] = {}

    def _declared(revision: str) -> frozenset[str]:
        if revision not in declared_at:
            declared_at[revision] = _revision_declared_dependencies(
                shared_repo, revision
            )
        return declared_at[revision]

    def _locked(revision: str) -> bool:
        if revision not in locked_at:
            held = _git(
                shared_repo,
                "cat-file",
                "-e",
                f"{revision}:uv.lock",
                timeout=DEFAULT_MEASURE_TIMEOUT_SECONDS,
            )
            locked_at[revision] = held.returncode == 0
        return locked_at[revision]

    def _environment_step(revision: str, quote) -> str:
        """The step that gives the arm's tree the environment its revision needs.

        A revision whose declarations the primary environment holds links the
        shared environment, exactly as every arm did before. A revision that
        declares a dependency the primary lacks — a workspace package the run
        added — gets an environment synced to its own lock inside the arm's
        node-local tree, which the arm's own EXIT trap removes with the tree.
        A revision naming a path source outside its tree is synced only when
        that project exists beside the checkout the arm is measured against,
        and links it first; a source that resolves nowhere keeps the primary
        environment, and the log header names it.
        """
        declared = _declared(revision)
        if not declared or environment_covers(environment, declared):
            return (
                "printf '# environment: primary\\n'\n"
                f'ln -s {quote(str(environment))} "$scratch/tree/.venv"\n'
            )
        shown = _git(
            shared_repo,
            "show",
            f"{revision}:pyproject.toml",
            timeout=DEFAULT_MEASURE_TIMEOUT_SECONDS,
        )
        text = "" if shown.returncode else shown.stdout
        unreachable = tuple(
            path
            for path in outside_path_sources(text)
            if not (shared_repo / path).exists()
        )
        if unreachable:
            named = ", ".join(unreachable)
            header = (
                "# environment: primary (a sync cannot resolve the path source "
                f"{named} outside the tree)"
            )
            return (
                f"printf '%s\\n' {quote(header)}\n"
                f'ln -s {quote(str(environment))} "$scratch/tree/.venv"\n'
            )
        frozen = " --frozen" if _locked(revision) else ""
        sources = "".join(
            _source_link_step(relative, shared_repo, quote)
            for relative in _revision_relative_path_sources(shared_repo, revision)
        )
        metadata = inspect.getsource(install_arm_project_metadata)
        metadata += (
            "\nimport sys\ninstall_arm_project_metadata(sys.argv[1], sys.argv[2])\n"
        )
        return (
            "printf '# environment: synced\\n'\n"
            f"{sources}"
            'UV_OFFLINE=1 UV_PROJECT_ENVIRONMENT="$scratch/tree/.venv" '
            f'uv sync --project "$scratch/tree" --no-install-project{frozen} --quiet\n'
            f'"$scratch/tree/.venv/bin/python" -c {quote(metadata)} '
            '"$scratch/tree" "$scratch/tree/.venv"\n'
        )

    revisions = {base_tree: base_sha}
    if delivery_base_tree is not None and delivery_base_sha:
        revisions[delivery_base_tree] = delivery_base_sha

    def run(command, **options):
        cwd = Path(options["cwd"])
        revision = revisions.get(cwd, head_sha)
        timeout = options["timeout"]
        # A gate profile's default time is the shortest bound its job may carry.
        # The submission's own ``--time`` is raised the same way below, so the
        # client wait and the scheduler limit the arm runs under agree.
        profile = gate_profile(config, partition)
        if profile is not None:
            profile_time = gate_profile_time_seconds(profile)
            if profile_time is not None:
                timeout = max(float(timeout), profile_time)
        log = Path(options.pop("arm_log_path")).absolute()
        scratch_id = hashlib.sha256(str(log).encode()).hexdigest()[:12]
        quote = shlex.quote
        git = shlex.join(["git", "--git-dir", str(git_dir)])
        carry = "\n".join(_carry_line(git, relative, head_sha) for relative in carried)
        assignments = dict(options.pop("arm_environment") or {})
        # The arm's own tree must be first on the import path, so a declared
        # PYTHONPATH is carried into the export below rather than left as an
        # assignment that would replace it.
        declared_import_path = assignments.pop("PYTHONPATH", "")
        invocation = shlex.join(
            ["env", *[f"{k}={v}" for k, v in assignments.items()], *command]
        )
        import_path = 'export PYTHONPATH="$scratch/tree/src:$scratch/tree"'
        if declared_import_path:
            import_path += f":{shlex.quote(declared_import_path)}"
        import_path += "${PYTHONPATH:+:$PYTHONPATH}"
        archive = _archive_step(git, revision, excluded)
        # The limit is the one this arm's own bound selects, so a tree older
        # than it cannot belong to a live job on the node.
        selected_partition = partition_for_bound(
            partition, long_partition, timeout, config
        )
        selected_limit = partition_max_seconds(selected_partition, config)
        sweep = (
            f"{arm_sweep_command(selected_limit, source)} || true"
            if selected_limit
            else ""
        )
        script = f"""set -euo pipefail
scratch=
{SCRATCH_CLEANUP_FUNCTION}
trap 'status=$?; clear_scratch; printf "EXIT=%s\n" "$status"' EXIT
export TMPDIR={NODE_LOCAL_TEMP_ROOT}
{sweep}
scratch=$(mktemp -d "{NODE_LOCAL_TEMP_ROOT}/$USER-landing-{scratch_id}-XXXXXX")
# A scheduler that ends the job by signal still releases the tree: the TERM
# handler exits, which is what runs the EXIT trap above.
trap 'exit 143' TERM INT
export TMPDIR="$scratch"
mkdir "$scratch/tree"
# The header is written before the tree is built so a setup failure is still
# reported with the node it happened on; the command header is written after,
# so its absence is what tells a setup failure from a suite that ran and exited
# non-zero.
printf '# revision: %s\n# host: %s\n# tree: %s\n' {quote(revision)} "$(hostname)" "$scratch/tree"
{archive}
git init -q "$scratch/tree"
printf '%s\n' {quote(str(git_dir / "objects"))} > "$scratch/tree/.git/objects/info/alternates"
git -C "$scratch/tree" update-ref HEAD {quote(revision)}
git -C "$scratch/tree" read-tree {quote(revision)}
{carry}
{_environment_step(revision, quote)}
cd "$scratch/tree"
{import_path}
printf '# command: %s\n' {quote(invocation)}
set +e
{invocation}
status=$?
exit "$status"
"""
        arm_selected, argv, env = partition_submission(
            script=script,
            partition=partition,
            long_partition=long_partition,
            bound_seconds=timeout,
            chdir=shared_repo,
            log_path=log,
            config=config,
            exclude_nodes=exclude_nodes,
        )
        try:
            finished = runner(
                argv,
                cwd=str(shared_repo),
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout + 120,
                env=env,
            )
        except subprocess.TimeoutExpired as expired:
            # sbatch --wait prints the id before waiting; cancel only that job.
            output = expired.stdout or ""
            if isinstance(output, bytes):
                output = output.decode(errors="replace")
            match = re.match(r"^(\d+)(?:;[^\n]+)?(?:\n|$)", output)
            if match:
                with log.open("a") as stream:
                    stream.write(f"cancelling owned measurement job {match.group(1)}\n")
                cancelled = runner(
                    ["scancel", match.group(1)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                    env=env,
                )
                with log.open("a") as stream:
                    stream.write(
                        f"cancelled job {match.group(1)}: {cancelled.returncode}\n"
                    )
                    stream.write(f"{cancelled.stdout or ''}{cancelled.stderr or ''}")
            raise
        output = log.read_text() if log.exists() else ""
        limit = time_limit_text(timeout)
        job_id = ""
        printed = re.match(
            r"^(\d+)(?:;[^\n]*)?(?:\n|$)", (finished.stdout or "").strip()
        )
        if printed:
            job_id = printed.group(1)
        # The scheduler's own cancel line is the account of an arm stopped at
        # the job's time limit: the trap that could have printed a receipt was
        # killed with everything else, so the log has no receipt and nothing
        # the arm printed is complete. The job's limit is the bound the
        # submission carried, and the refusal names both.
        timed_out = bool(_TIME_LIMIT_CANCEL.search(output))
        if timed_out:
            named = _SCHEDULER_JOB.search(output)
            if named:
                job_id = job_id or named.group(1)
        # Only the arm receipt can report a test exit. A failed submission or a
        # job killed before its receipt is unreadable even if stdout looks green.
        # The scheduler appends lines of its own to the job's log after the
        # arm's trap has printed the receipt, so the receipt is read on its own
        # line rather than as the log's last one; the last such line is the
        # trap's, since the trap prints after everything the arm itself ran.
        receipts = _EXIT_RECEIPT.findall(output)
        reason = ""
        refusal = _TREE_BUILD_REFUSAL.search(output)
        # A job that ran but whose tree was never built reaches the trap with a
        # non-zero receipt and no command header. The setup's own stderr is the
        # only account of what stopped it, and the node it happened on is what
        # lets a reader ask about that node rather than the one they are on.
        setup_failed = (
            not timed_out
            and bool(receipts)
            and int(receipts[-1]) != 0
            and bool(_ARM_HEADER.search(output))
            and not _ARM_COMMAND_HEADER.search(output)
        )
        setup_detail = ""
        setup_node = ""
        if setup_failed:
            named = _ARM_HEADER.search(output)
            setup_node = named.group("host") if named else "unknown"
            detail = [
                line.strip()
                for line in output.splitlines()
                if line.strip()
                and not _ARM_HEADER_LINE.match(line)
                and not _EXIT_RECEIPT.match(line)
            ]
            setup_detail = " | ".join(detail)[:500]
        # An arm whose submission never started a job leaves its log empty: the
        # job writes the log, so anything in it is evidence a job ran, whether
        # or not its trap printed a receipt. Without that evidence, and with no
        # job id printed before the wait, the submission is what failed, and
        # what refused it is the only thing worth recording.
        submission_failed = (
            not timed_out
            and bool(finished.returncode)
            and not job_id
            and not output.strip()
        )
        # An arm whose trap never ran may have left its tree on the node. The
        # sweep that removes it has to run on that node, and the lander cannot
        # read it from here, so one is sent to the node the arm named, to begin
        # once the partition's limit has passed.
        if selected_limit and not submission_failed and (timed_out or not receipts):
            arm_host = _arm_host(output)
            if arm_host:
                _submit_delayed_sweep(
                    arm_host,
                    limit_seconds=selected_limit,
                    partition=arm_selected,
                    source=source,
                    log_path=log,
                    runner=runner,
                    env=env,
                )
        status = (
            int(receipts[-1])
            if receipts and not timed_out and not submission_failed
            else 3
        )
        if timed_out:
            reason = (
                f"the scheduler cancelled job {job_id or 'unknown'} at its "
                f"{limit} time limit"
            )
        elif submission_failed:
            spoken = f"{finished.stdout or ''}{finished.stderr or ''}".strip()
            reason = (
                "its submission never started a scheduler job: "
                f"{shlex.join(str(token) for token in argv)} exited "
                f"{finished.returncode} with {spoken or 'no output'}"
            )
        elif refusal:
            # The arm's own sentence names the path and the revision, so it is
            # the reason a reader is given rather than a log excerpt.
            reason = refusal.group(0).strip()
        elif setup_failed:
            detail_text = setup_detail or "its log names no error sentence"
            reason = (
                f"failed in its setup on node {setup_node} before its test "
                f"command ran: {detail_text}"
            )
        elif not receipts:
            reason = "carries no exit receipt"
        elif status != finished.returncode:
            reason = (
                f"reported exit {status} in its receipt while the job returned "
                f"{finished.returncode}"
            )
            status = 3
        returned = subprocess.CompletedProcess(
            command,
            status,
            output or f"{finished.stdout or ''}{finished.stderr or ''}",
            "",
        )
        returned.unreadable_reason = reason
        returned.submission_failed = submission_failed
        returned.setup_failed = setup_failed
        returned.job_id = job_id
        returned.timed_out = timed_out
        returned.time_limit = limit
        return returned

    return run


def _arm_unmeasured_pin(arm: Arm, tree: Path | str) -> str:
    """Why an arm's setup could not fetch a dependency offline, or ``""``.

    A partitioned arm builds its own environment on the node that runs it, so
    the uv failure is in the arm's log rather than in a raised exception. It is
    read from there, and an arm that failed for any other reason returns ``""``
    so its refusal stands as it did.
    """
    if not arm.setup_failed and not arm.unreadable_reason:
        return ""
    text = ""
    if arm.log_path:
        with contextlib.suppress(OSError):
            text = Path(arm.log_path).read_text(encoding="utf-8", errors="replace")
    return unavailable_offline_dependency(text or arm.unreadable_reason, tree)


def reached_share(arm: Arm) -> str:
    """How much of its population a timed-out arm reached, for its refusal.

    An arm is stopped by its bound, so the seconds it ran say what share of
    the wall clock its population was projected to take it got through, and
    that share is the share of the population it read. A refusal that names
    only the bound leaves a reader unable to tell a population that nearly
    finished from one that barely started, which are different problems: the
    first wants a slightly longer bound, the second a larger reading of the
    rate. An arm with no projection says nothing rather than inventing a
    figure.
    """
    if arm.estimated_seconds <= 0 or arm.file_count <= 0:
        return ""
    share = min(1.0, max(0.0, arm.elapsed_seconds / arm.estimated_seconds))
    return f", having run {share * 100:.0f}% of its {arm.file_count}-file population"


def arm_refusal(
    name: str,
    arm: Arm,
    bound_seconds: float,
    *,
    detail: bool = False,
    empty_tree_is_nothing: bool = False,
) -> tuple[str, str]:
    """The refusal this arm states, or ``("", "")`` when it may be read.

    An arm is read here, immediately after it is produced, so a measurement
    attempt that is already lost can stop before it submits the next arm: a
    later arm would hold a scheduler node only to answer a question no reader
    will ask. The second value is the node a storage refusal charges, which the
    caller excludes when it measures the delivery again.

    ``detail`` reports the arm's own recorded reason for an arm that produced no
    reading, instead of the bare absence reported without one. The landing's
    armed pair has no other account of why it could not be read, so it asks for
    the detail; the measurement's arms carry their reasons into the refusal
    through the branches above and keep the terse form.

    ``empty_tree_is_nothing`` reads an arm that collected no test because its
    tree holds none the command names as having nothing to measure, rather than
    as an arm that could not be read. It belongs to the population measurement,
    which has the run's own recorded pair to fall back on. The landing's armed
    pair does not: it runs to replace a pair that is missing or names another
    command, so an arm collecting nothing there leaves the landing with no pair
    at all and keeps its refusal.
    """
    if arm.storage_failure:
        # The node could not supply the storage the suite needs, so the errors
        # it reported name every file and say nothing about the code. Charge the
        # node, not the delivery.
        return (
            (
                f"the {name} arm could not run on {arm.node or 'its node'}: "
                f"{arm.storage_failure}"
            ),
            arm.node,
        )
    if arm.readable:
        return "", ""
    if arm.collected_nothing and empty_tree_is_nothing:
        # The arm ran and its tree holds none of the tests the command names,
        # so it has nothing to measure. That is not an arm that could not be
        # read: the landing proceeds on the run's own recorded pair, clean or
        # waived, and the importer population still decides the landing.
        return "", ""
    if arm.unmeasured_reason:
        # The command never started, so the arm measured nothing. Quoting the
        # launcher's own line is the whole reading: an exit status here is the
        # launcher's, not a verdict on the tree, and a reader must not be sent
        # to repair a delivery whose command could not run.
        return unmeasured_reason(name, arm.unmeasured_reason), ""
    if arm.timed_out:
        # The job and its limit are named inside the guard so a reader learns
        # which submitted arm the scheduler stopped; the guard still ends on its
        # bound, which is what the landing retries on.
        scheduler = ""
        if arm.job_id or arm.time_limit:
            job = f"job {arm.job_id}" if arm.job_id else "its job"
            limit = f"limit {arm.time_limit}" if arm.time_limit else "limit"
            scheduler = f" (scheduler {job}, {limit})"
        stopped = f"the {name} arm{scheduler} exceeded its {bound_seconds:g}s bound"
        return f"{stopped}{reached_share(arm)}", ""
    if arm.setup_failed:
        # The job ran and failed before its test command: the setup's own error
        # text and the node it happened on are the reading, not the bare absence
        # "did not run" reports.
        return f"the {name} arm {arm.unreadable_reason}", ""
    if arm.submission_failed:
        # The arm never reached the scheduler, so the reason is the submission's
        # own, not a bare absence.
        return (
            f"the {name} arm never reached the scheduler: {arm.unreadable_reason}",
            "",
        )
    if arm.unreadable_reason and arm.exit_status is None:
        # A runner that could not be launched at all leaves no status and no
        # log, so its launch failure is the only fact to report.
        return (
            f"the {name} arm could not be launched: {arm.unreadable_reason}",
            "",
        )
    if detail and arm.unreadable_reason:
        return f"the {name} arm {arm.unreadable_reason}", ""
    if arm.exit_status is not None:
        # The arm ran and returned a status, so it is not absent: the refusal
        # names how it ended rather than saying it did not run.
        return (
            (
                f"the {name} arm ran and exited {arm.exit_status} "
                "without a readable result"
            ),
            "",
        )
    return f"the {name} arm did not run", ""


def measure_run(**kwargs) -> Measurement:
    """Run one delivered run's measurement and release what it built.

    The measurement may build an environment inside the tree it measures, so
    the environment is released on every exit path, including an exception: a
    synced environment left behind would replace the shared link a worktree
    carries and leave that tree resolving its own stale copy of the code.
    """
    with contextlib.ExitStack() as stack:
        return _measure_run(stack, **kwargs)


def _measure_run(
    stack: contextlib.ExitStack,
    *,
    command: str,
    tree: Path,
    base_sha: str,
    head_sha: str,
    base_tree: Path,
    logs_dir: Path,
    delivery_base_sha: str = "",
    test_files: Iterable[str] = (),
    run=None,
    repeats: int = REPEATS,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
    stored: Iterable[Mapping[str, Any]] = (),
    project: str = "",
    changed: Iterable[str] | None = None,
    config: Mapping[str, Any] | None = None,
    population_files: Iterable[str] | None = None,
    repo: Path | None = None,
    declared_duration: float | None = None,
    declared_partition: str = "",
    declared_long_partition: str = "",
    done_when: str = "",
    exclude_nodes: Iterable[str] = (),
    previous: Mapping[str, Any] | None = None,
    attempt_note: Callable[[int, int, float], None] | None = None,
) -> Measurement:
    """Run the three readings for one delivered run and return the verdict.

    ``test_files`` are the node's own test files, the ones the armed command
    was resolved from; they are what a caller's single-id re-run replaces.
    ``timeout`` is the floor every arm's bound is at least, and ``stored`` is
    the project's stored measurements, whose arms size each bound above that
    floor from how long this project's populations actually take. ``run`` is
    the command runner, ``subprocess.run``-shaped, so a caller can drive the
    measurement without executing a real suite. ``changed`` optionally names
    the run's own changed modules independently of the compared revisions;
    the landing caller compares current primary with a merge candidate while
    selecting importers of the delivered change. ``population_files`` names an
    importer population a caller already read from a tree it has since
    released, so a measurement whose arms run elsewhere need not hold a tree on
    this node to read what files they run. ``declared_duration`` is the
    duration a run's own gate declared, and it raises the floor every arm runs
    above for that run alone: a gate that legitimately takes 54 minutes lands
    under a bound that admits it, while every other run in the project keeps
    the project's floor. ``declared_partition`` and ``declared_long_partition``
    let a run whose arms are only comparable on one partition measure there.
    ``exclude_nodes`` names nodes the submitted arms must avoid: a measurement
    whose arm met a node's exhausted storage is taken again with that node
    excluded, once, and the retry is recorded on the result. ``previous`` is
    this run's own last measurement, whose population arms set the least rate
    its next bounds are sized from (see ``sized_rate``). ``attempt_note`` is
    called with each population arm's file count, worker count and bound before
    that arm runs, so a caller whose whole measurement is ended by the
    scheduler still knows what the arm was asked for and how long it had.
    """
    runner = run or _RUN
    if config is None:
        from reckon import flight

        config = flight.resolve(project or None, checkout_path=str(tree)).config
    landing = config.get("landing") or {}
    partition = str(declared_partition or landing.get("measure_partition") or "")
    long_partition = str(
        declared_long_partition or landing.get("measure_long_partition") or "rigel"
    )
    execution = "slurm" if partition else "in-place"
    # A project that declares its measurement limit owns the floor every arm
    # runs above: a caller that omits the figure, or passes a smaller one, must
    # not submit an arm under a ceiling the project has said is too short for
    # its own populations. A run's declared gate duration raises that floor for
    # this run: the gate has measured how long it takes, and an arm bounded
    # below it is ended mid-run by the scheduler rather than read.
    timeout = max(
        float(timeout),
        measure_timeout(config),
        float(declared_duration or 0.0),
    )
    node_tests = _distinct_files(
        str(path).strip() for path in test_files if str(path).strip()
    )
    rate = sized_rate(median_seconds_per_file(stored), previous)

    def sized(file_count: int) -> tuple[int, float]:
        """The worker count and bound one arm over this population is given.

        A population of several files is read at least as wide as the importer
        population, so a project with no recorded measurement to price its
        files from reads a large armed population across workers under the
        floor rather than one file at a time, and a pair priced from history is
        sized from the same projection the population arm uses.

        A single file is not a population to spread: a worker count buys it no
        wall clock, and its bound stays sized from its own cost instead of
        being pinned to the floor. The isolated re-run of one added failure is
        exactly that case, and a failure that legitimately takes longer than
        the floor would otherwise be ended mid-run and its landing refused.
        """
        minimum = POPULATION_WORKERS if file_count > 1 else 1
        return arm_size(timeout, file_count, rate, minimum_workers=minimum)

    environment, argv = armed_argv(command, node_tests)
    if not argv:
        return Measurement(
            command=command,
            suite={},
            population={},
            unreadable=REASON_ARMED_NO_SUITE_COMMAND,
            head=head_sha,
            project=project,
        )
    if _SCOPED_PLACEHOLDER in (command or "") and not node_tests:
        # A run that writes no test file still names one in its done-when, or
        # changed a module some test imports. Both are read before the landing
        # is refused for having nothing to measure.
        node_tests, refusal = resolve_landing_tests(
            node_tests,
            done_when=done_when,
            changed=(
                changed_paths(tree, base_sha, head_sha) if changed is None else changed
            ),
            tree=tree,
        )
        if refusal:
            return Measurement(
                command=command,
                suite={},
                population={},
                unreadable=refusal,
                head=head_sha,
                project=project,
            )
        environment, argv = armed_argv(command, node_tests)
    files = (
        tuple(str(name) for name in population_files)
        if population_files is not None
        else importer_population(
            changed_paths(tree, base_sha, head_sha) if changed is None else changed,
            tree,
        )
    )
    # A failure is charged to the delivery only when it passes at the
    # delivery's own base as well as at the primary-branch head, so the
    # delivery's base is a revision that matters whenever it differs from the
    # primary the merge is built on.
    delivery_base_runs = (
        bool(delivery_base_sha.strip()) and delivery_base_sha != base_sha
    )
    delivery_base_tree = (
        Path(logs_dir) / "delivery-base-arm"
        if delivery_base_runs and partition
        else None
    )
    if partition:
        runner = _partition_runner(
            runner,
            repo=repo or tree,
            base_tree=base_tree,
            base_sha=base_sha,
            head_sha=head_sha,
            partition=partition,
            long_partition=long_partition,
            delivery_base_sha=delivery_base_sha if delivery_base_runs else "",
            delivery_base_tree=delivery_base_tree,
            # A partitioned arm builds its own tree from its own revision, so
            # it already holds every file that revision carries. Carrying the
            # head's copies into the base arm is what made a base arm run a
            # file its own revision does not have.
            test_files=[],
            config=config,
            exclude_nodes=exclude_nodes,
        )
        runner.partitioned = True
    scoped = _SCOPED_PLACEHOLDER in (command or "")
    # What the arms run is what the command names, not only what the run
    # declared: a command carrying a wider population left every undeclared
    # file in both arms, so a base arm named one its revision does not carry.
    armed_population = _distinct_files(
        [*node_tests, *command_test_files(command, node_tests)]
    )
    base_tests, head_tests, left_out = arm_test_files(
        armed_population,
        base_tree=base_tree,
        tree=tree,
        base_revision=base_sha if partition else "",
        head_revision=head_sha if partition else "",
        repo=(repo or tree) if partition else None,
    )
    base_argv = _scoped_arm_argv(command, base_tests, armed_population)
    head_argv = _scoped_arm_argv(command, head_tests, armed_population)
    # An arm whose named files are all left out would start the whole suite
    # with no target. Only a command naming no file at all keeps its argv.
    base_runs = bool(base_tests) or not (scoped or armed_population)
    head_runs = bool(head_tests) or not (scoped or armed_population)
    from reckon.crew.promotion_gate import _unused_log_path

    logs = Path(logs_dir)
    # A reclaimed measure runs in the same logs directory as the attempt it
    # replaces, so the complete arms already standing there are read back
    # instead of submitted again.
    reusable = _ReusableArms(logs)
    base_suite_workers, base_suite_bound = sized(len(base_tests))
    head_suite_workers, head_suite_bound = sized(len(head_tests))
    # A population too big to read serially inside the floor is read across
    # enough workers that its projected cost fits, exactly as the importer
    # population's arms have always been run in parallel. A command that names
    # its own worker count is left as the run wrote it.
    base_suite_argv = arm_command(base_argv, base_suite_workers, len(base_tests))
    head_suite_argv = arm_command(head_argv, head_suite_workers, len(head_tests))
    # An in-place arm runs in the tree it is given, so that tree must hold an
    # environment with its revision's own dependencies. A partitioned arm
    # builds its tree and its environment inside its own job instead.
    try:
        measured_environment = (
            _ArmEnvironment()
            if partition
            else prepare_measured_tree(
                repo or tree, tree, runner=runner, timeout=timeout
            )
        )
    except OfflineDependencyUnavailableError as exc:
        # The arm never reached the code, so nothing about the delivery was
        # measured. Naming the dependency and its pin is the whole record.
        return Measurement(
            command=command,
            suite={},
            population={},
            unmeasured=str(exc),
            head=head_sha,
            project=project,
            execution=execution,
        )
    stack.callback(measured_environment.release)
    variables = {**environment, **measured_environment.overrides()}

    # The head arm must import the tree it runs in. A shared environment
    # holding an editable install of the main checkout would otherwise serve
    # that checkout's package, so the gate would measure another revision's
    # code — passing on the main branch while the delivery fails, or the
    # reverse. An in-place arm runs at this tree; a partitioned arm builds its
    # own tree from its own revision, and sets its import path there.
    if not partition:
        foreign = foreign_import_refusal(tree, repo, variables, head_argv)
        if foreign:
            return Measurement(
                command=command,
                suite={},
                population={},
                unreadable=foreign,
                head=head_sha,
                project=project,
            )

    # Take and read each arm in turn. The first arm that is unreadable for a
    # reason other than a node's storage ends the attempt: the delivery can no
    # longer be read from it, so no later arm is submitted.
    unreadable = ""
    storage_node = ""
    suite_base = (
        _arm(
            base_suite_argv,
            base_tree,
            _unused_log_path(logs / "suite-base.log"),
            runner,
            base_suite_bound,
            variables,
            file_count=len(base_tests),
            revision=base_sha,
            reuse=reusable,
            workers=base_suite_workers,
            estimated_seconds=_estimated_seconds(
                len(base_tests), rate, base_suite_workers
            ),
        )
        if base_runs
        else _empty_arm(base_suite_argv)
    )
    unreadable, deciding_node = arm_refusal(
        "base", suite_base, base_suite_bound, empty_tree_is_nothing=True
    )
    storage_node = storage_node or deciding_node
    if unreadable:
        suite_head = _unsubmitted_arm(head_argv)
        pin = _arm_unmeasured_pin(suite_base, base_tree)
        if pin:
            return Measurement(
                command=command,
                suite={"base": suite_base.as_dict(), "head": suite_head.as_dict()},
                population={},
                unmeasured=pin,
                head=head_sha,
                project=project,
                execution=execution,
            )
    else:
        suite_head = (
            _arm(
                head_suite_argv,
                tree,
                _unused_log_path(logs / "suite-head.log"),
                runner,
                head_suite_bound,
                variables,
                file_count=len(head_tests),
                revision=head_sha,
                reuse=reusable,
                workers=head_suite_workers,
                estimated_seconds=_estimated_seconds(
                    len(head_tests), rate, head_suite_workers
                ),
            )
            if head_runs
            else _empty_arm(head_suite_argv)
        )
        unreadable, deciding_node = arm_refusal(
            "head", suite_head, head_suite_bound, empty_tree_is_nothing=True
        )
        storage_node = storage_node or deciding_node
        if unreadable:
            pin = _arm_unmeasured_pin(suite_head, tree)
            if pin:
                return Measurement(
                    command=command,
                    suite={
                        "base": suite_base.as_dict(),
                        "head": suite_head.as_dict() if suite_head else {},
                    },
                    population={},
                    unmeasured=pin,
                    head=head_sha,
                    project=project,
                    execution=execution,
                )
    # The population runs the armed command extended with the importers, so an
    # importer the armed command already names is not named again: a file run
    # twice reads the same tests twice under one bound. Each arm's own tree
    # decides which importers it runs, exactly as for the node's own files.
    pop_base_tests, pop_head_tests, _population_left_out = arm_test_files(
        files,
        base_tree=base_tree,
        tree=tree,
        base_revision=base_sha if partition else "",
        head_revision=head_sha if partition else "",
        repo=(repo or tree) if partition else None,
    )
    pop_base_files = _distinct_files(pop_base_tests, exclude=base_argv)
    pop_head_files = _distinct_files(pop_head_tests, exclude=head_argv)
    population_base_command = [
        *base_argv,
        *pop_base_files,
        "-n",
        str(POPULATION_WORKERS),
    ]
    population_head_command = [
        *head_argv,
        *pop_head_files,
        "-n",
        str(POPULATION_WORKERS),
    ]
    population_base_bound = arm_size(
        timeout, len(pop_base_tests), rate, minimum_workers=POPULATION_WORKERS
    )[1]
    population_head_bound = arm_size(
        timeout, len(pop_head_tests), rate, minimum_workers=POPULATION_WORKERS
    )[1]
    population_base_runs = bool(pop_base_files or base_tests or not scoped)
    population_head_runs = bool(pop_head_files or head_tests or not scoped)
    if files:
        if unreadable:
            population_base = _unsubmitted_arm(population_base_command)
            population_head = _unsubmitted_arm(population_head_command)
        else:
            population_base = (
                _population_arm(
                    base_argv,
                    pop_base_files,
                    tree=base_tree,
                    log_path=_unused_log_path(logs / "population-base.log"),
                    runner=runner,
                    variables=variables,
                    floor=timeout,
                    config=config,
                    rate=rate,
                    partition=partition,
                    revision=base_sha,
                    reuse=reusable,
                    note=attempt_note,
                )
                if population_base_runs
                else _empty_arm(population_base_command)
            )
            unreadable, deciding_node = arm_refusal(
                "population base",
                population_base,
                population_base_bound,
                empty_tree_is_nothing=True,
            )
            storage_node = storage_node or deciding_node
            if unreadable:
                population_head = _unsubmitted_arm(population_head_command)
            else:
                population_head = (
                    _population_arm(
                        head_argv,
                        pop_head_files,
                        tree=tree,
                        log_path=_unused_log_path(logs / "population-head.log"),
                        runner=runner,
                        variables=variables,
                        floor=timeout,
                        config=config,
                        rate=rate,
                        partition=partition,
                        revision=head_sha,
                        reuse=reusable,
                        note=attempt_note,
                    )
                    if population_head_runs
                    else _empty_arm(population_head_command)
                )
                unreadable, deciding_node = arm_refusal(
                    "population head",
                    population_head,
                    population_head_bound,
                    empty_tree_is_nothing=True,
                )
                storage_node = storage_node or deciding_node
    else:
        population_base = Arm(tuple(population_base_command), None, (), "")
        population_head = Arm(tuple(population_head_command), None, (), "")
    # Every file one arm ran, so an added failure from either the suite or the
    # importer population is re-run where it was seen and only a file the arm
    # never named is left without a reading.
    base_run_files = [*base_tests, *pop_base_files]
    head_run_files = [*head_tests, *pop_head_files]
    suite = {
        "command": command,
        "base": suite_base.as_dict(),
        "head": suite_head.as_dict(),
        "left_out": left_out,
    }
    population = {
        "files": list(files),
        "base": population_base.as_dict(),
        "head": population_head.as_dict(),
    }
    added_base = {*suite_base.failure_ids, *population_base.failure_ids}
    added_head = [*suite_head.failure_ids, *population_head.failure_ids]
    uncovered = failure_ids_covered(added_base, added_head)
    added = list(
        dict.fromkeys(test_id for test_id in added_head if test_id in uncovered)
    )
    # A head failure the base arm already shows is one the primary-branch head
    # carries: the branch's own, reported with the revision that carries it
    # rather than charged to the delivery.
    inherited = ledger.inherited_failure_ids(
        {"failure_ids": added_base}, added_head, base_sha
    )
    isolated: dict[str, dict[str, list[bool]]] = {}
    delivery_base_isolated: dict[str, list[bool]] = {}
    delivery_base_argv: list[str] = []
    delivery_run_files: list[str] = []
    if delivery_base_runs and not unreadable and added:
        # The delivery's own base is read only for the ids that would otherwise
        # be charged: a full base arm there would re-run a suite the primary
        # arm already ran. Only a narrow re-run is needed to tell a failure the
        # delivery introduced from one its own base already carried.
        if delivery_base_tree is None:
            delivery_base_tree = stack.enter_context(
                base_checkout(repo or tree, delivery_base_sha, timeout)
            )
        delivery_tests, _unused_head, _unused_left = arm_test_files(
            node_tests,
            base_tree=delivery_base_tree,
            tree=tree,
            base_revision=delivery_base_sha if partition else "",
            head_revision=head_sha if partition else "",
            repo=(repo or tree) if partition else None,
        )
        delivery_population, _unused_pop_head, _unused_pop_left = arm_test_files(
            files,
            base_tree=delivery_base_tree,
            tree=tree,
            base_revision=delivery_base_sha if partition else "",
            head_revision=head_sha if partition else "",
            repo=(repo or tree) if partition else None,
        )
        delivery_run_files = _distinct_files(delivery_tests, delivery_population)
        delivery_base_argv = _scoped_arm_argv(command, delivery_tests, node_tests)

    def narrowed(test_id: str, arm_tree: Path, arm: str, n: int) -> tuple[bool, str]:
        if arm == "base":
            run_files, arm_argv = base_run_files, base_argv
        elif arm == "delivery":
            run_files, arm_argv = delivery_run_files, delivery_base_argv
        else:
            run_files, arm_argv = head_run_files, head_argv
        if not _names_test(run_files, test_id):
            # This arm's tree does not carry the id's file, so it never ran the
            # test: no reading of it exists here, rather than a failed one.
            return False, ""
        return _fails(
            isolated_command(arm_argv, test_id, run_files),
            test_id,
            arm_tree,
            _unused_log_path(logs / "isolated" / f"{_slug(test_id)}-{arm}-{n}.log"),
            runner,
            sized(1)[1],
            variables,
            file_count=1,
            revision=base_sha if arm == "base" else head_sha,
            reuse=reusable,
        )

    for test_id in () if unreadable else added:
        results = {"base": [], "head": []}
        for arm, arm_tree in (("base", base_tree), ("head", tree)):
            for n in range(1, repeats + 1):
                failed, problem = narrowed(test_id, arm_tree, arm, n)
                if problem and not unreadable:
                    unreadable = problem
                results[arm].append(failed)
        isolated[test_id] = results
        if delivery_base_runs and delivery_base_tree is not None and not unreadable:
            delivery_results = []
            for n in range(1, repeats + 1):
                failed, problem = narrowed(test_id, delivery_base_tree, "delivery", n)
                if problem and not unreadable:
                    unreadable = problem
                delivery_results.append(failed)
            delivery_base_isolated[test_id] = delivery_results

    def _charges_head(test_id: str, results: Mapping[str, list[bool]]) -> bool:
        """Whether this id fails more often at the head than at every base.

        The delivery's own base is compared the same way the primary-branch
        head is: an id that already fails there is not a failure the delivery
        added, so it is not charged.
        """
        head_failures = sum(results["head"])
        if not _is_real(sum(results["base"]), head_failures):
            return False
        delivery = delivery_base_isolated.get(test_id)
        if delivery is None:
            return True
        return _is_real(sum(delivery), head_failures)

    real = tuple(
        test_id
        for test_id, results in isolated.items()
        if _charges_head(test_id, results)
    )
    measured = Measurement(
        command=command,
        suite=suite,
        population=population,
        isolated=isolated,
        execution=execution,
        real=real,
        inherited_failure_ids=inherited,
        delivery_base_isolated=delivery_base_isolated,
        unreadable=unreadable,
        head=head_sha,
        project=project,
        storage_node=storage_node,
    )
    # A storage failure on a partitioned measure is the node's, not the
    # delivery's, so the arm is taken again with that node excluded. A measure
    # that runs in place has no other node to offer, so excluding this host
    # would only repeat the same failure; it is left to the landing pass, which
    # re-measures the delivery later on whatever node it runs on then.
    excluded = {str(node).strip() for node in exclude_nodes if str(node).strip()}
    if storage_node and partition and storage_node not in excluded:
        retried = measure_run(
            command=command,
            tree=tree,
            base_sha=base_sha,
            head_sha=head_sha,
            base_tree=base_tree,
            logs_dir=logs_dir,
            delivery_base_sha=delivery_base_sha,
            test_files=test_files,
            run=run,
            repeats=repeats,
            timeout=timeout,
            stored=stored,
            project=project,
            changed=changed,
            config=config,
            population_files=population_files,
            repo=repo,
            declared_duration=declared_duration,
            declared_partition=declared_partition,
            declared_long_partition=declared_long_partition,
            done_when=done_when,
            exclude_nodes=(*excluded, storage_node),
            previous=previous,
        )
        earlier = dict(retried.storage_retry)
        return replace(
            retried,
            storage_retry={
                **earlier,
                "excluded_nodes": [
                    *earlier.get("excluded_nodes", []),
                    storage_node,
                ],
                "storage_node": storage_node,
                "refusal": measured.unreadable,
            },
        )
    return measured


def arm_observation(
    command: str,
    revision: str,
    arm: Arm,
    *,
    measured_by: str = "landing",
    left_out: Iterable[str] = (),
) -> dict[str, Any]:
    """One arm as the suite-observation record a run's manifest carries.

    The shape is the one promotion already reads for ``baseline_suite`` and
    ``after_suite``, so an arm the landing measured is judged by the same code
    and the same refusal as an arm the run recorded. ``left_out`` names the
    files this arm's tree does not hold, so a reader sees what the arm did not
    run rather than inferring it from a shorter command.
    """
    observation = {
        "revision": revision,
        "command": command,
        "exit_status": arm.exit_status,
        "completed": arm.exit_status in (0, 1),
        "failure_count": len(arm.failure_ids),
        "failure_ids": list(arm.failure_ids),
        "log_path": arm.log_path,
        "measured_by": measured_by,
    }
    if arm.collected_nothing:
        # The arm ran but its tree held none of the tests its command names,
        # so its zero is "nothing to measure" rather than a clean suite. A
        # reader is told which, so an empty collection is never taken for a
        # clean run of a suite that was present.
        observation["collected_nothing"] = True
    if arm.node:
        observation["node"] = arm.node
    named = list(left_out)
    if named:
        observation["left_out"] = named
    return observation


@_handoff_measurement
def armed_observations(
    *,
    command: str,
    tree: Path,
    base_tree: Path,
    base_sha: str,
    head_sha: str,
    logs_dir: Path,
    test_files: Iterable[str] = (),
    run=None,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
    project: str = "",
    config: Mapping[str, Any] | None = None,
    partition: str = "",
    long_partition: str = "",
    declared_duration: float | None = None,
    done_when: str = "",
    exclude_nodes: Iterable[str] = (),
    repo: Path | str | None = None,
) -> dict[str, Any]:
    """Run the armed command at both revisions and return each as an observation.

    A run whose recorded arms are missing, were recorded at another revision, or
    name another command has not produced the evidence its own landing needs, so
    the landing takes the reading itself: the armed command is what promotion
    runs, and the arms it produces here are that evidence, taken at the base and
    the head the landing needs rather than at whatever the run happened to
    record. Each arm carries ``measured_by: landing`` so a later reader can tell
    it from one the run recorded.

    A configured measurement partition submits each arm as its own job, the same
    way :func:`measure_run` does, so a mismatch costs a queue wait rather than a
    suite run on the node the landing is executing on. The return value carries
    ``unreadable`` instead of a pair when the command cannot be measured at all.
    """
    runner = run or _RUN
    node_tests = [str(path).strip() for path in test_files if str(path).strip()]
    environment, argv = armed_argv(command, node_tests)
    if not argv:
        return {"unreadable": REASON_ARMED_NO_SUITE_COMMAND}
    if _SCOPED_PLACEHOLDER in (command or "") and not node_tests:
        # The run wrote no test file of its own. Its done-when still names the
        # test it was written to satisfy, and failing that, the tests importing
        # the modules it changed are the tests it could have reached.
        node_tests, refusal = resolve_landing_tests(
            node_tests,
            done_when=done_when,
            changed=changed_paths(tree, base_sha, head_sha),
            tree=tree,
        )
        if refusal:
            return {"unreadable": refusal}
        environment, argv = armed_argv(command, node_tests)
    if config is None:
        from reckon import flight

        config = flight.resolve(project or None, checkout_path=str(tree)).config
    landing = config.get("landing") or {}
    # A run whose gate declared its partition measures there, ahead of the
    # project's own measure partition: the arms were only comparable on the
    # partition the declaration names, so a measurement anywhere else would
    # re-ask a question the declaration already answers.
    partition = str(partition or landing.get("measure_partition") or "")
    long_partition = str(
        long_partition or landing.get("measure_long_partition") or "rigel"
    )
    timeout = max(
        float(timeout),
        measure_timeout(config),
        float(declared_duration or 0.0),
    )
    if partition:
        runner = _partition_runner(
            runner,
            repo=tree,
            base_tree=base_tree,
            base_sha=base_sha,
            head_sha=head_sha,
            partition=partition,
            long_partition=long_partition,
            # A partitioned arm builds its own tree from its own revision, so
            # it already holds every file that revision carries. Carrying the
            # head's copies into the base arm is what made a base arm run a
            # file its own revision does not have.
            test_files=[],
            config=config,
            exclude_nodes=exclude_nodes,
        )
        runner.partitioned = True
    if not partition:
        # The after arm runs in this tree, so the tree's package must be the
        # one it imports rather than the main checkout's editable install.
        foreign = foreign_import_refusal(tree, repo, environment, argv)
        if foreign:
            return {"unreadable": foreign}
    scoped = _SCOPED_PLACEHOLDER in (command or "")
    # The command, not the declared list, says what the arms actually run. A
    # run declares the files its node wrote while its command names a wider
    # population, so judging only the declared ones left the rest in every arm
    # — including a base arm naming a file its revision does not carry.
    population = _distinct_files(
        [*node_tests, *command_test_files(command, node_tests)]
    )
    base_tests, head_tests, left_out = arm_test_files(
        population,
        base_tree=base_tree,
        tree=tree,
        base_revision=base_sha if partition else "",
        head_revision=head_sha if partition else "",
        repo=tree if partition else None,
    )
    base_argv = _scoped_arm_argv(command, base_tests, population)
    head_argv = _scoped_arm_argv(command, head_tests, population)
    # A command that names files none of which an arm may run would otherwise
    # start the whole suite with no target, which measures something other than
    # this delivery. Only a command naming no file at all keeps its own argv.
    base_runs = bool(base_tests) or not (scoped or population)
    head_runs = bool(head_tests) or not (scoped or population)
    from reckon.crew.promotion_gate import _unused_log_path

    logs = Path(logs_dir)
    base_arm = (
        _arm(
            base_argv,
            base_tree,
            _unused_log_path(logs / "armed-baseline.log"),
            runner,
            timeout,
            environment,
            file_count=len(base_tests),
            revision=base_sha,
        )
        if base_runs
        else _empty_arm(base_argv)
    )
    # Read each arm as soon as it is produced, so a baseline that already ended
    # the attempt does not hold a scheduler node for an after arm nobody will
    # read.
    unreadable, _storage_node = arm_refusal(
        "measured baseline", base_arm, timeout, detail=True
    )
    if unreadable:
        head_arm = _unsubmitted_arm(head_argv)
    else:
        head_arm = (
            _arm(
                head_argv,
                tree,
                _unused_log_path(logs / "armed-after.log"),
                runner,
                timeout,
                environment,
                file_count=len(head_tests),
                revision=head_sha,
            )
            if head_runs
            else _empty_arm(head_argv)
        )
        unreadable, _storage_node = arm_refusal(
            "measured after", head_arm, timeout, detail=True
        )
    if unreadable:
        return {"unreadable": unreadable}

    def left_out_of(arm_name: str) -> list[str]:
        return [name for name, arms in left_out.items() if arm_name in arms]

    # An empty base arm is the complete measurement of a scope whose tests the
    # change creates, and promotion reads it as the explicit ``none`` it
    # already accepts rather than as an arm with no log to prove it ran.
    baseline: Any = (
        arm_observation(
            _command_text(environment, base_argv),
            base_sha,
            base_arm,
            left_out=left_out_of("base"),
        )
        if base_runs
        else "none"
    )
    return {
        "baseline_suite": baseline,
        "after_suite": arm_observation(
            _command_text(environment, head_argv),
            head_sha,
            head_arm,
            left_out=left_out_of("head"),
        ),
    }


def control_mutation_observation(
    *,
    command: str,
    tree: Path,
    base_tree: Path,
    base_sha: str,
    logs_dir: Path,
    test_files: Iterable[str] = (),
    run=None,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
    project: str = "",
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a node's own tests over the tree its repair is absent from.

    A node declares the mutation its check must fail against, and running that
    check over the unfixed base is the mutation performed: the node's tests are
    carried into a checkout of the run's base revision and run there, so a case
    that measures a restored guard fails exactly where the guard is missing.
    The failing ids are the control's own, judged by the same reader promotion
    uses for a log the run recorded.

    The tree the control runs over is the base revision, but a test file the
    node adds does not exist there. That file is carried from the run's own
    head, read from the delivered tree, which is the revision that holds it, so
    a control measure of an added test is a tree that can be built rather than
    an archive request for a path its revision does not carry.

    The run is submitted to the configured measurement partition the way an
    armed arm is, so taking the reading costs a queue wait rather than a suite
    run on the landing host. The return value carries ``unreadable`` when the
    command cannot be measured at all.
    """
    runner = run or _RUN
    node_tests = [str(path).strip() for path in test_files if str(path).strip()]
    environment, argv = armed_argv(command, node_tests)
    if not argv:
        return {"unreadable": REASON_ARMED_NO_SUITE_COMMAND}
    if _SCOPED_PLACEHOLDER in (command or "") and not node_tests:
        return {"unreadable": REASON_NO_NODE_TEST_FILES}
    if config is None:
        from reckon import flight

        config = flight.resolve(project or None, checkout_path=str(tree)).config
    landing = config.get("landing") or {}
    partition = str(landing.get("measure_partition") or "")
    if partition:
        runner = _partition_runner(
            runner,
            repo=tree,
            base_tree=base_tree,
            base_sha=base_sha,
            head_sha=_delivered_head(tree) or base_sha,
            partition=partition,
            long_partition=str(landing.get("measure_long_partition") or "rigel"),
            test_files=node_tests,
            config=config,
        )
        runner.partitioned = True
    _carry_missing_tests(base_tree, tree, node_tests)
    from reckon.crew.promotion_gate import _unused_log_path

    arm = _arm(
        argv,
        base_tree,
        _unused_log_path(Path(logs_dir) / "control-mutation.log"),
        runner,
        timeout,
        environment,
        file_count=len(node_tests),
        revision=base_sha,
    )
    if not arm.readable:
        return {
            "unreadable": (
                f"the control mutation exceeded its {timeout:g}s bound"
                if arm.timed_out
                else f"the control mutation {arm.unreadable_reason}"
                if arm.unreadable_reason
                else "the control mutation did not run"
            )
        }
    return {"control_suite": arm_observation(command, base_sha, arm)}


def _fails(
    command: Sequence[str],
    test_id: str,
    tree: Path,
    log_path: Path,
    runner,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
    environment: Mapping[str, str] | None = None,
    file_count: int = 1,
    revision: str = "",
    reuse: _ReusableArms | None = None,
) -> tuple[bool, str]:
    """Whether one isolated run reported *this* id as failing.

    Only the narrowed id counts: a failure the run reports for anything else
    is the pre-existing population the base arm already carries, and counting
    it here would make a regression read as failing equally at both revisions.

    The second value is the reason the arm could not be read, or "". An arm
    that did not run, or that exited non-zero without reporting any failure id
    — a usage error, a broken option — is not a passing run. Counting it as
    either passes or failures would silently answer the comparison, so the
    caller refuses the landing instead.
    """
    arm = _arm(
        command,
        tree,
        log_path,
        runner,
        timeout,
        environment,
        file_count=file_count,
        revision=revision,
        reuse=reuse,
    )
    if not arm.readable:
        if arm.timed_out:
            return True, (
                f"the isolated arm for {test_id} exceeded its {timeout:g}s bound"
            )
        return True, f"the isolated arm for {test_id} did not run"
    if test_id in arm.failure_ids:
        return True, ""
    if arm.exit_status and not arm.failure_ids:
        return True, (
            f"the isolated arm for {test_id} exited {arm.exit_status} "
            "without reporting a failure id"
        )
    return False, ""


def _slug(test_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", test_id)


class BaseCheckoutError(ValueError):
    """The base checkout could not be built, so there is nothing to measure."""


class OfflineDependencyUnavailableError(BaseCheckoutError):
    """An offline build could not fetch a dependency from the host's cache.

    The tree is sound and the delivery is not what stopped the arm: the cache
    lacks a package or a git revision the lock names. It is recorded as
    unmeasured, naming the dependency the build reported and its pin when the
    build reported one, rather than as a failed gate.
    """


def delivered_paths(
    repo: Path, base: str, head: str, *, primary: str = ""
) -> list[str]:
    """Use the merge reader's strict diff and preserve its path boundaries.

    A run that merged the primary branch into its worktree carries the primary
    commits it took in, and a diff from the revision it was dispatched at
    charges every one of them to the run: a delivery that changed four paths
    read as two hundred, and its importer population grew to the whole suite.
    Given the primary revision, the diff starts at the head's common ancestor
    with it whenever the run's own base lies behind that ancestor, so what is
    measured is what the run itself changed, merge resolutions included.
    """
    from reckon.crew import merge

    start = base
    if primary:
        common = merge._merge_base(repo, primary, head)
        if common != base and merge._is_ancestor(repo, base, common):
            start = common
    try:
        return [path for _status, path in merge._changed_paths(repo, start, head)]
    except (OSError, merge.MergeError) as exc:
        raise BaseCheckoutError(
            f"the delivered changes could not be read: {exc}"
        ) from exc


@contextlib.contextmanager
def candidate_checkout(
    repo: Path, primary: str, head: str, timeout: float, *, tests_only: bool = False
) -> Iterator[tuple[str, Path]]:
    """Build the same merge as landing, and measure it without moving a branch."""
    from reckon.crew import merge

    try:
        candidate = merge.build_merge_commit(
            repo,
            primary,
            head,
            "merge: integrate the measured delivery",
            "Combine the reviewed delivery with the pinned primary revision "
            "for population measurement and landing.",
        )
    except (OSError, merge.MergeError) as exc:
        raise BaseCheckoutError(
            f"the merge candidate could not be built: {exc}"
        ) from exc
    with base_checkout(repo, candidate, timeout, tests_only=tests_only) as tree:
        yield candidate, tree


def _git(repo: Path, *arguments: str, timeout: float):
    """Run one bounded git command against ``repo``."""
    return _RUN(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def measures_on_partition(config: Mapping[str, Any] | None) -> bool:
    """Whether the project's landing measure submits its arms to a partition."""
    landing = (config or {}).get("landing") or {}
    return bool(str(landing.get("measure_partition") or "").strip())


#: The prefix every tree and reference directory a landing measure builds under
#: the node-local scratch root is named with.
BASE_TREE_PREFIX = "landing-base-"


def _sweep_unheld_trees(
    directory: Path,
    prefix: str,
    *,
    label: str,
    limit_seconds: float | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Remove the trees under ``directory`` named with ``prefix`` that nothing holds.

    This is the one loop both sweeps run, so the rule that decides a removal
    exists once: a tree a live process holds is kept, and a tree is only
    considered removable once it carries the caller's prefix. A caller that
    names a ``limit_seconds`` also requires the tree's last activity to be
    older than it; every tree this sweep family deletes is read from the
    process table the orphan sweep reads, so a concurrent job's tree is never
    touched.

    Each removal is printed to stderr with the caller's label, the tree's path,
    its bytes and, when the caller bounded it, its age, so a job log carries the
    account even when the return value is discarded.
    """
    from reckon.crew.dispatch import tree_size_bytes
    from reckon.crew.gc import _scratch_process_holders

    try:
        candidates = sorted(
            child
            for child in directory.iterdir()
            if child.is_dir()
            and not child.is_symlink()
            and child.name.startswith(prefix)
        )
    except OSError:
        return []
    if not candidates:
        return []

    holders = _scratch_process_holders(directory)
    stamp = time.time() if now is None else float(now)
    removed: list[dict[str, Any]] = []
    for child in candidates:
        if holders.get(child.name):
            continue
        age: int | None = None
        if limit_seconds is not None:
            try:
                seconds = stamp - child.stat().st_mtime
            except OSError:
                continue
            if seconds < limit_seconds:
                continue
            age = int(seconds)
        try:
            size = tree_size_bytes(child)
        except OSError:
            size = 0
        shutil_rmtree(child)
        if child.exists():
            continue
        removed.append({"path": str(child), "bytes": size, "age_seconds": age})
        aged = "" if age is None else f", {age}s old"
        print(
            f"{label}: removed {child} ({size} bytes{aged})",
            file=sys.stderr,
            flush=True,
        )
    return removed


def sweep_abandoned_base_trees(root: Path | None = None) -> list[dict[str, Any]]:
    """Remove a measure's trees that no live process holds, and report each one.

    A landing measure releases its own tree on every exit its process reaches.
    A tree whose process was killed — by a signal, or by the scheduler — never
    reaches that release, and the shared orphan sweep will not touch it until
    two hours of ctime grace have passed. This closes that gap: the next landing
    pass removes such a tree at once, because the fact that decides it is that
    the process which built the tree is gone, not how old the tree is.

    Only the trees this measure family builds are considered, and a tree a live
    process still holds is kept — a concurrent measure's tree is read from the
    process table the same way the orphan sweep reads it, so it is never
    removed. Every removal is printed to stderr with the tree's path and bytes
    so a reader can account for the space the pass reclaimed.
    """
    scratch_root = worker_scratch_root() if root is None else Path(root)
    if not scratch_root.is_dir():
        return []
    return [
        {"path": record["path"], "bytes": record["bytes"]}
        for record in _sweep_unheld_trees(
            scratch_root, BASE_TREE_PREFIX, label="landing-base sweep"
        )
    ]


#: The infix every landing tree carries under the node's own tmp. A partitioned
#: arm unpacks ``/tmp/<user>-landing-<id>-XXXXXX`` and the job wrapper that
#: drives a whole measurement opens ``/tmp/<user>-landing-job-XXXXXX``; both
#: belong to the landing and both are named with this token.
ARM_TREE_INFIX = "-landing-"

#: The environment variable that overrides the directory a partition's arms
#: unpack under. It defaults to the node's own tmp, pinned rather than taken
#: from ``TMPDIR`` for the same reason the worker scratch root is: a shared
#: ``TMPDIR`` would put a measurement tree on GPFS.
ARM_TREE_ROOT_ENV = "RECKON_ARM_TREE_ROOT"


def arm_tree_prefix(user: str | None = None) -> str:
    """The name prefix every landing tree carries on the node that built it.

    The arm's script names its tree with ``$USER``, so the environment's own
    ``USER`` is read first; a process whose environment omits it falls back to
    the account's login name.
    """
    name = user or os.environ.get("USER") or getpass.getuser()
    return f"{name}{ARM_TREE_INFIX}"


def arm_tree_root() -> Path:
    """The node-local directory a partitioned arm unpacks its tree under."""
    override = os.environ.get(ARM_TREE_ROOT_ENV)
    return Path(override) if override else Path(NODE_LOCAL_TEMP_ROOT)


def local_node_name() -> str:
    """The node a sweep is reporting its removals against."""
    return os.uname().nodename.split(".", 1)[0]


def sweep_stale_arm_trees(
    root: Path | str | None = None,
    *,
    limit_seconds: float,
    node: str = "",
    now: float | None = None,
    user: str | None = None,
) -> list[dict[str, Any]]:
    """Remove a landing arm's trees that outlived the job that built them.

    A partitioned arm releases its tree on every exit its own script reaches.
    A job the scheduler ends at its time limit, or kills outright, never runs
    that release, so the tree it unpacked sits under the node's own tmp with
    nothing to remove it later. This is the sweep that closes that gap.

    The rule is the partition's own time limit, because the lander cannot read
    a compute node's process table from where it runs: a tree whose last
    activity is older than the longest a job there may run cannot belong to a
    live job, because the scheduler would already have ended one holding it.
    A tree a live process still holds is kept as well, read from the process
    table when the sweep runs on the tree's own node, so a concurrent arm's
    tree is never touched even when it has been in place a long time.

    Only this account's trees are considered. Each removal is returned as a
    record carrying the node, the tree's path and the bytes it held, so a
    caller can account for the space the sweep reclaimed; the same fields are
    printed so a job log carries them even when the caller discards the return.
    """
    if limit_seconds <= 0:
        return []
    directory = Path(root) if root is not None else arm_tree_root()
    if not directory.is_dir():
        return []
    node_name = node or local_node_name()
    return [
        {
            "node": node_name,
            "path": record["path"],
            "bytes": record["bytes"],
            "age_seconds": record["age_seconds"],
        }
        for record in _sweep_unheld_trees(
            directory,
            arm_tree_prefix(user),
            label=f"landing-arm sweep on {node_name}",
            limit_seconds=limit_seconds,
            now=now,
        )
    ]


def sweep_arm_trees_entry(limit: str, node: str) -> None:
    """The sweep entry point a landing job runs on its own node.

    The job also settles the run scratch copies its node holds. A worker's
    scratch lives on the node its step ran on, and the passes that settle it run
    where a worker launches or a step starts; a debug node that afterwards only
    runs landings was never settled, so ended runs' copies filled it until every
    landing placed there failed for want of disk. A landing job runs on exactly
    those nodes, so it settles them, and prints what it removed.
    """
    sweep_stale_arm_trees(limit_seconds=float(limit), node=node)
    settle_node_scratch(node)


def settle_node_scratch(node: str) -> dict[str, Any]:
    """Settle this node's run scratch copies, printing every removal.

    The roots are named rather than read from the environment: a landing job
    points its own temporary root at a private directory, and the settling pass
    removes nothing unless the scratch root and the state home it reads are
    resolved the same way. The host-wide scratch root and the crew home's run
    records are the pair every worker's scratch was written against. A failure
    is printed rather than raised, because the measurement the job exists for
    must still run.
    """
    from reckon.crew.dispatch_launch import worker_scratch_root_default
    from reckon.crew.gc import settle_run_scratch
    from reckon.crew.runs import runs_dir

    try:
        report = settle_run_scratch(
            apply=True,
            root=worker_scratch_root_default(),
            runs_root=runs_dir(),
        )
    except Exception as error:  # noqa: BLE001 - the measurement must still run
        print(f"scratch settle on {node} failed: {type(error).__name__}: {error}")
        return {"removed": [], "error": str(error)}
    for path in report.get("removed") or ():
        print(f"scratch settle on {node} removed {path}")
    withheld = report.get("withheld")
    if withheld:
        print(f"scratch settle on {node} withheld: {withheld}")
    print(
        f"scratch settle on {node}: removed {len(report.get('removed') or ())}, "
        f"freed {int(report.get('bytes_freed') or 0)} bytes"
    )
    return report


def arm_sweep_command(limit_seconds: float, source: str | Path) -> str:
    """The shell command a job runs to sweep stale trees on its own node."""
    call = (
        "import sys; "
        "from reckon.crew.landing_measure import sweep_arm_trees_entry as sweep; "
        "sweep(sys.argv[1], sys.argv[2])"
    )
    return " ".join(
        [
            "PYTHONPATH=" + shlex.quote(str(source)),
            shlex.quote(sys.executable),
            "-c",
            shlex.quote(call),
            shlex.quote(f"{float(limit_seconds):g}"),
            '"$(hostname)"',
        ]
    )


@contextlib.contextmanager
def base_tree_for_measure(
    repo: Path,
    base_sha: str,
    timeout: float,
    *,
    partitioned: bool,
    name: Path | None = None,
) -> Iterator[Path]:
    """The base tree a measurement's base arms run against.

    An arm submitted to a partition builds its own tree from the revision on
    the node that runs it, and the runner tells the base arm apart from the
    head arm by the directory it is given. So a partitioned measurement creates
    nothing on the fleet node: the directory it is handed is a name, never
    read, never created and never removed, which is what keeps a landing's arms
    from holding node-local disk while they wait for a job elsewhere. An
    in-place measurement runs in the tree, so it still gets the real checkout.
    """
    if not partitioned:
        with base_checkout(repo, base_sha, timeout) as tree:
            yield tree
        return
    # A partitioned measure builds nothing here, but a tree an earlier landing
    # whose process was killed left under the scratch root is reclaimed on this
    # pass: the fact that decides it is that its process is gone, not its age.
    root = worker_scratch_root()
    if root.is_dir():
        with contextlib.suppress(OSError):
            sweep_abandoned_base_trees(root)
    if name is not None:
        yield Path(name)
        return
    yield Path(tempfile.gettempdir()) / f"landing-base-ref-{base_sha}"


@contextlib.contextmanager
def base_checkout(
    repo: Path,
    base_sha: str,
    timeout: float = DEFAULT_MEASURE_TIMEOUT_SECONDS,
    *,
    tests_only: bool = False,
) -> Iterator[Path]:
    """A detached scratch tree at ``base_sha``, released when the block ends.

    The tree is built under ``worker_scratch_root()`` — the node-local root the
    fleet already owns, so a shared-storage ``TMPDIR`` cannot move the checkout
    onto GPFS — and it is released on every exit path, including a checkout that
    times out or fails before it is yielded. Every git call is bounded by the
    same ``timeout`` as the measurements.

    The release is the whole one every removal site makes: the tree is moved
    aside before git is told to forget it, so no deadline can leave a registered
    tree holding a fraction of its files. The scratch directory the tree was
    built in is the trash the move lands in, because it is on the tree's own
    filesystem — a node-local scratch tree cannot be renamed onto shared
    storage — and it is deleted whole afterwards.

    A release that fails leaves the repository's registration behind, so the
    registration is pruned before the block returns; a stale entry would
    otherwise make a later ``worktree add`` of the same path fail.

    A scratch root that cannot be created — full, or unwritable — raises
    ``BaseCheckoutError`` like any other checkout that cannot be built, so the
    caller refuses one run's landing rather than letting the error escape the
    admission pass.
    """
    from reckon.crew.routing import _release_worktree_whole

    try:
        root = worker_scratch_root()
        root.mkdir(parents=True, exist_ok=True)
        sweep_abandoned_base_trees(root)
        scratch = Path(tempfile.mkdtemp(prefix="landing-base-", dir=root))
    except OSError as exc:
        # A full or unwritable scratch root is a checkout that cannot be built,
        # not a reason to stop the pass: the caller refuses this run's landing.
        raise BaseCheckoutError(
            f"could not create a scratch tree for {base_sha}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    # An open descriptor protects a measurement even while its parent waits
    # outside the checkout: the scratch sweep sees this holder through /proc.
    with (scratch / ".measurement-owner").open("w"):
        target = scratch / "tree"
        try:
            added = _git(
                repo,
                "worktree",
                "add",
                "--detach",
                *(("--no-checkout",) if tests_only else ()),
                str(target),
                base_sha,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as expired:
            shutil_rmtree(scratch)
            raise BaseCheckoutError(
                f"could not check out {base_sha} for the base arm: "
                f"git worktree add exceeded its {timeout:g}s bound"
            ) from expired
        except OSError as exc:
            shutil_rmtree(scratch)
            raise BaseCheckoutError(
                f"could not check out {base_sha} for the base arm: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if added.returncode:
            shutil_rmtree(scratch)
            raise BaseCheckoutError(
                f"could not check out {base_sha} for the base arm: "
                f"{(added.stderr or added.stdout or '').strip()}"
            )
        if tests_only:
            try:
                _populate_tests_and_top_level(repo, target, base_sha, timeout)
            except BaseCheckoutError:
                with contextlib.suppress(Exception):
                    _release_worktree_whole(
                        repo, target, run_id="landing-base", trash_root=scratch
                    )
                shutil_rmtree(scratch)
                raise
        _link_environment(repo, target)
        try:
            yield target
        finally:
            released = False
            with contextlib.suppress(Exception):
                released = bool(
                    _release_worktree_whole(
                        repo, target, run_id="landing-base", trash_root=scratch
                    ).get("released")
                )
            shutil_rmtree(scratch)
            if not released:
                # The tree is gone from disk but the repository still registers it.
                # Prune drops that stale entry, and ``--expire now`` is what makes
                # it act immediately rather than after the default grace period.
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    _git(repo, "worktree", "prune", "--expire", "now", timeout=timeout)


def _populate_tests_and_top_level(
    repo: Path, target: Path, revision: str, timeout: float
) -> None:
    """Write a revision's ``tests`` directory and top-level files into ``target``.

    A partitioned measurement reads only these from its local tree: the test
    files it selects and scans for imports, and the project files at the top.
    The arms build their own full trees on the nodes that run them, so the rest
    of a checkout would be gigabytes on the fleet node that nothing reads.
    """
    listed = _git(repo, "ls-tree", revision, timeout=timeout)
    if listed.returncode:
        raise BaseCheckoutError(
            f"could not list {revision}: {(listed.stderr or '').strip()}"
        )
    names = []
    for line in listed.stdout.splitlines():
        meta, _, name = line.partition("\t")
        kind = meta.split()[1] if len(meta.split()) > 1 else ""
        if kind == "blob" or (kind == "tree" and name == "tests"):
            names.append(name)
    if not names:
        return
    archived = _RUN(
        ["git", "-C", str(repo), "archive", revision, "--", *names],
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if archived.returncode:
        raise BaseCheckoutError(
            f"could not read the tests of {revision}: "
            f"{bytes(archived.stderr or b'').decode(errors='replace').strip()}"
        )
    with tarfile.open(fileobj=io.BytesIO(archived.stdout), mode="r:") as archive:
        archive.extractall(target, filter="data")


def shutil_rmtree(path: Path) -> None:
    """Remove a scratch tree, ignoring a removal that already happened."""
    shutil.rmtree(path, ignore_errors=True)
