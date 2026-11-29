"""A node whose storage failed is charged, not the delivery it was measuring.

When a measure's node has no space left, pytest's temporary-directory factory
fails before collecting a test and reports an ``ERROR`` line against every
file it found. Those lines are the node's storage, not regressions in the
delivery, so an arm whose log carries such an error is recorded as one that
could not run, naming the node, and its errors are not counted as failures.
The landing takes the arm again with that node excluded and lands on the
measurement the second attempt makes.

The first two cases drive the real measure: a submitted job runs locally
through an ``srun`` shim, and the submission whose node was full writes the
storage failures into the arm's own log. The retry, carrying
``--exclude=<that node>``, runs the same job for real and passes.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
from pathlib import Path

from reckon.crew import landing_measure

COMMAND = f"{sys.executable} -m pytest -p no:cacheprovider -q {{node_test_files}}"
TEST_FILE = "tests/test_sample.py"
BASE = "b" * 40
HEAD = "a" * 40
FULL_NODE = "98dci4-clu-3142"
HEALTHY_NODE = "98dci4-clu-3000"

#: The node's own words when its temporary directory cannot be created; pytest
#: names every test file it found, one error line each, which is what a naive
#: reader counts as that many test failures.
STORAGE_LOG = (
    f"# revision: {HEAD}\n"
    f"# host: {FULL_NODE}\n"
    "# tree: /tmp/scratch/tree\n"
    "# command: python -m pytest -q tests/test_sample_00.py tests/test_sample_01.py\n"
    + "".join(
        f"ERROR tests/test_sample_{number:02d}.py - OSError: could not create "
        f"numbered dir with prefix reckon-home in /tmp/pytest-of-worker/"
        f"pytest-{number} after 10 tries\n"
        for number in range(18)
    )
    + "EXIT=2\n"
)


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _repository(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "worker@example.invalid")
    (repo / "sample.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_sample.py").write_text(
        "from sample import value\n\n\ndef test_value():\n    assert value() == 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", "sample.py", TEST_FILE)
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha, base_sha


def _scheduler(tmp_path: Path, *, full_node: str = FULL_NODE):
    """Run each submission's script here, except one placed on a full node.

    A submission that names no exclude is the first attempt: its job landed on
    the node whose ``/tmp`` was full, so the arm's log carries the storage
    errors the real node would have written and the job returns their status.
    A submission that excludes that node runs for real through an ``srun``
    shim, so the retry is measured rather than mimed.
    """
    shim = tmp_path / "bin"
    shim.mkdir()
    srun = shim / "srun"
    srun.write_text(
        '#!/bin/sh\nwhile [ "$1" != bash ]; do shift; done\nexec "$@"\n',
        encoding="utf-8",
    )
    srun.chmod(0o700)
    submissions: list[list[str]] = []

    def scheduler(argv, **options):
        submissions.append(list(argv))
        excluded = [
            token.split("=", 1)[1] for token in argv if token.startswith("--exclude=")
        ]
        wrap = argv[argv.index("--wrap") + 1]
        if full_node in "".join(excluded):
            environment = dict(os.environ)
            environment["PATH"] = f"{shim}:{environment['PATH']}"
            finished = subprocess.run(
                ["bash", "-c", wrap],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
            return subprocess.CompletedProcess(
                argv, finished.returncode, finished.stdout, finished.stderr
            )
        match = re.search(r">> (\S+) 2>&1$", wrap)
        assert match, wrap
        with Path(match.group(1)).open("a", encoding="utf-8") as stream:
            stream.write(STORAGE_LOG)
        return subprocess.CompletedProcess(argv, 2, "4242\n", "")

    scheduler.submissions = submissions
    return scheduler


def _measure(
    tmp_path: Path,
    repo: Path,
    base_sha: str,
    *,
    run,
    test_files: list[str] | None = None,
) -> landing_measure.Measurement:
    return landing_measure.measure_run(
        command=COMMAND,
        tree=repo,
        base_sha=base_sha,
        head_sha=base_sha,
        base_tree=tmp_path / "base",
        logs_dir=tmp_path / "logs",
        test_files=test_files or [TEST_FILE],
        run=run,
        timeout=180,
        project="sample",
        changed=[],
        config={"landing": {"measure_partition": "all_debug"}},
    )


def test_a_storage_error_is_recorded_as_unrunnable_naming_the_node(
    tmp_path: Path,
) -> None:
    """The node's 18 setup errors are not counted as 18 test failures."""
    repo, base_sha, _head = _repository(tmp_path)
    scheduler = _scheduler(tmp_path)

    measured = _measure(tmp_path, repo, base_sha, run=scheduler)

    # The first attempt could not run on the node that was full. The 18 ERROR
    # lines it reported are the node's, so the record names the node and no
    # test id is read from them; the delivery is not settled as failed.
    assert measured.storage_retry["storage_node"] == FULL_NODE, measured.storage_retry
    assert measured.storage_retry["excluded_nodes"] == [FULL_NODE]
    assert FULL_NODE in measured.storage_retry["refusal"], measured.storage_retry
    assert (
        "could not create numbered dir with prefix" in measured.storage_retry["refusal"]
    )
    assert measured.real == (), measured.as_dict()

    # The retry ran on another node and measured the delivery clean.
    assert measured.unreadable == "", measured.as_dict()
    assert measured.suite["head"]["storage_failure"] == "", measured.suite["head"]
    assert measured.suite["head"]["failure_ids"] == [], measured.suite["head"]
    assert measured.suite["head"]["exit_status"] == 0, measured.suite["head"]

    retried = [
        argv
        for argv in scheduler.submissions
        if any(token == f"--exclude={FULL_NODE}" for token in argv)
    ]
    assert retried, "the landing did not measure again with the node excluded"
    first = [
        argv
        for argv in scheduler.submissions
        if not any(token.startswith("--exclude=") for token in argv)
    ]
    assert first, "no first attempt was submitted"
    storage_logs = [
        log
        for log in (tmp_path / "logs").glob("suite-*.log*")
        if "could not create numbered dir with prefix"
        in log.read_text(encoding="utf-8")
    ]
    assert storage_logs, "the storage errors were never written to an arm log"


def test_the_storage_errors_are_not_counted_where_no_retry_is_possible(
    tmp_path: Path,
) -> None:
    """An in-place arm names the node and reports no failure id, not 18."""
    repo, base_sha, _head = _repository(tmp_path)

    def full_disk(argv, **options):
        return subprocess.CompletedProcess(argv, 2, STORAGE_LOG, "")

    measured = landing_measure.measure_run(
        command=COMMAND,
        tree=repo,
        base_sha=base_sha,
        head_sha=base_sha,
        base_tree=tmp_path / "base",
        logs_dir=tmp_path / "logs",
        test_files=[TEST_FILE],
        run=full_disk,
        timeout=180,
        project="sample",
        changed=[],
        config={},
    )

    assert measured.real == (), measured.as_dict()
    assert "could not create numbered dir with prefix" in measured.unreadable
    assert "98dci4-clu-3142" in measured.unreadable
    assert measured.suite["head"]["failure_ids"] == [], measured.suite["head"]


def test_an_ordinary_test_failure_is_read_as_today(tmp_path: Path) -> None:
    """A genuine failure is still a failure id, with no storage reading."""
    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    log = tmp_path / "arm.log"

    def failing(argv, **options):
        return subprocess.CompletedProcess(
            argv,
            1,
            "FAILED tests/test_sample.py::test_value - assert 1 == 2\n1 failed\n",
            "",
        )

    arm = landing_measure._arm(
        [sys.executable, "-m", "pytest", TEST_FILE], tree, log, failing
    )

    assert arm.failure_ids == ("tests/test_sample.py::test_value",)
    assert arm.storage_failure == ""
    assert arm.readable is True


def test_the_retry_submission_excludes_the_node_it_could_not_run_on(
    tmp_path: Path,
) -> None:
    """The exclusion reaches the scheduler rather than staying in the record."""
    _selected, argv, _environment = landing_measure.partition_submission(
        script="true",
        partition="all_debug",
        long_partition="rigel",
        bound_seconds=60,
        chdir=tmp_path,
        log_path=tmp_path / "arm.log",
        config={"landing": {"measure_partition": "all_debug"}},
        exclude_nodes=[FULL_NODE],
    )
    assert f"--exclude={FULL_NODE}" in argv, argv


def test_an_arm_is_attributed_to_the_node_its_own_header_names() -> None:
    """The attribution reads the header the arm's script prints first."""
    header = (
        f"# revision: {HEAD}\n"
        f"# host: {FULL_NODE}\n"
        "# tree: /tmp/scratch/tree\n"
        "# command: python -m pytest -q tests/test_sample.py\n"
        "ERROR tests/test_sample.py - OSError: no space left on device\n"
    )
    assert landing_measure.arm_node(header) == FULL_NODE


def test_a_log_without_an_arm_header_names_the_host_it_was_measured_on() -> None:
    """A suite line that merely looks like a header does not name the node."""
    body = (
        f"# host: {FULL_NODE}\n"
        "ERROR tests/test_sample.py - OSError: no space left on device\n"
    )
    assert landing_measure.arm_node(body) == socket.gethostname()
