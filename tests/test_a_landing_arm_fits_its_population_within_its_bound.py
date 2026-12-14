"""A landing's own arm is bounded by what its population costs at the way it runs.

An armed command over a large population was submitted serially under the
configured flat measurement timeout, whatever its population's measured cost.
A 400-file arm that cost an hour and a quarter serially was ended by a half-hour
timeout two thirds of the way through, and the landing read the partial log as
missing suite evidence.

These cases drive the landing measurement over a population whose recorded
per-file rate puts its serial cost well past the flat timeout, with the
scheduler replaced by a recorder. The recorded figure is a serial cost — the
seconds one file takes on its own — so an arm read across workers is projected
from it without counting its parallelism twice.

The same recorder answers the dispatch base's shape: the flat timeout passed to
every arm regardless of its population, one file at a time. That is the
negative control, and the invariants asserted at the head fail under it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest import mock

from reckon.crew import landing_measure

#: Files the armed command names, and so what its own arm reads. Their serial
#: cost at the recorded rate is far past the flat timeout below.
POPULATION_COUNT = 200
SERIAL_SECONDS_PER_FILE = 80.0
FLAT_TIMEOUT_SECONDS = 1800.0
MEASURE_PARTITION = "all_debug"
LONG_PARTITION = "rigel"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _population_names() -> list[str]:
    return [f"tests/test_population_{n:04d}.py" for n in range(POPULATION_COUNT)]


def _repository(tmp_path: Path) -> tuple[Path, str, str]:
    """A repository whose base and head both carry the armed population."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "worker")
    _write(repo / "src" / "module.py", "VALUE = 1\n")
    for name in _population_names():
        _write(
            repo / name,
            "from module import VALUE\n\n\ndef test_member():\n    assert VALUE\n",
        )
    _git(repo, "add", "src", "tests")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    _write(repo / "src" / "module.py", "VALUE = 2\n")
    _git(repo, "add", "src/module.py")
    _git(repo, "commit", "-q", "-m", "head")
    return repo, base_sha, _git(repo, "rev-parse", "HEAD")


def _base_tree(repo: Path, base_sha: str, destination: Path) -> Path:
    destination.mkdir()
    archive = subprocess.run(
        ["git", "archive", base_sha],
        cwd=repo,
        check=True,
        capture_output=True,
    ).stdout
    subprocess.run(
        ["tar", "-x", "-C", str(destination)],
        input=archive,
        check=True,
    )
    return destination


class _SchedulerRecorder:
    """A runner standing in for the scheduler, recording every submission.

    ``sbatch`` names where the job writes its log, so the recorder writes that
    log itself: a job that ran and passed. Everything a submission decides —
    the command, its worker count, its partition and its bound — is read off
    the argv the measure built.
    """

    def __init__(self) -> None:
        self.submissions: list[dict] = []
        self._job = 4000

    def __call__(self, argv, **_kwargs):
        argv = [str(token) for token in argv]
        self._job += 1
        job = str(self._job)

        def option(name: str) -> str:
            return next(
                argument.split("=", 1)[1]
                for argument in argv
                if argument.startswith(f"{name}=")
            )

        log = option("--output")
        arm_log = Path(log[: -len(".scheduler")])
        script = argv[-1]
        self.submissions.append(
            {
                "name": arm_log.name,
                "partition": option("--partition"),
                "bound_seconds": _seconds(option("--time")),
                "script": script,
            }
        )
        arm_log.write_text("1 passed in 0.01s\nEXIT=0\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, f"{job}\n", "")

    def suite_arms(self) -> list[dict]:
        return [
            record for record in self.submissions if record["name"].startswith("suite-")
        ]


def _seconds(stamp: str) -> float:
    hours, minutes, seconds = (float(part) for part in stamp.split(":"))
    return hours * 3600 + minutes * 60 + seconds


def _stored_population() -> dict:
    """A measurement whose arm read the population serially at the recorded rate."""
    return {
        "suite": {
            "head": {
                "elapsed_seconds": POPULATION_COUNT * SERIAL_SECONDS_PER_FILE,
                "file_count": POPULATION_COUNT,
                "workers": 1,
                "completed": True,
            }
        }
    }


def _measure(tmp_path: Path) -> tuple[landing_measure.Measurement, _SchedulerRecorder]:
    repo, base_sha, head_sha = _repository(tmp_path)
    base_tree = _base_tree(repo, base_sha, tmp_path / "base-tree")
    recorder = _SchedulerRecorder()
    command = " ".join(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            *_population_names(),
        ]
    )
    measured = landing_measure.measure_run(
        command=command,
        tree=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        base_tree=base_tree,
        logs_dir=tmp_path / "logs",
        test_files=[_population_names()[0]],
        population_files=[],
        run=recorder,
        timeout=FLAT_TIMEOUT_SECONDS,
        changed=[],
        config={},
        declared_partition=MEASURE_PARTITION,
        declared_long_partition=LONG_PARTITION,
        stored=[_stored_population()],
    )
    return measured, recorder


def test_the_head_arm_fits_its_population_and_takes_the_long_partition(
    tmp_path: Path,
) -> None:
    measured, recorder = _measure(tmp_path)

    assert measured.unreadable == "", measured.unreadable
    head = next(
        record
        for record in recorder.suite_arms()
        if record["name"].startswith("suite-head")
    )
    workers = landing_measure.arm_size(
        FLAT_TIMEOUT_SECONDS,
        POPULATION_COUNT,
        SERIAL_SECONDS_PER_FILE,
    )[0]
    estimated = POPULATION_COUNT * SERIAL_SECONDS_PER_FILE / workers

    assert workers > 1, workers
    assert f" -n {workers}" in head["script"] or f"'-n {workers}'" in head["script"]
    # The estimated cost at the submitted worker count fits the bound it is
    # submitted with, and that bound is past the measure partition's hour, so
    # the arm is submitted where a job of that length is admitted.
    assert estimated <= head["bound_seconds"], (estimated, head["bound_seconds"])
    assert head["bound_seconds"] > landing_measure.partition_max_seconds(
        MEASURE_PARTITION
    )
    assert head["partition"] == LONG_PARTITION, head


def test_the_population_outruns_the_flat_timeout_when_run_serially(
    tmp_path: Path,
) -> None:
    """The population's serial cost is what makes the flat shape unable to hold it.

    This is the negative control stated in the node's done-when: passing the
    configured flat timeout to every arm, regardless of its population, submits
    it one file at a time under that timeout. The recorded serial cost is eight
    and a half times the timeout, so the only way the arm fits is the worker
    count and bound the head sizes for itself. The assertions above fail under
    the flat shape, which is what makes them a test of this change.
    """
    serial = POPULATION_COUNT * SERIAL_SECONDS_PER_FILE
    assert serial > FLAT_TIMEOUT_SECONDS * 8

    # ``arm_size`` with no recorded rate is the flat shape: one worker, the
    # configured floor as its bound.
    flat_workers, flat_bound = landing_measure.arm_size(
        FLAT_TIMEOUT_SECONDS, POPULATION_COUNT, None
    )
    assert (flat_workers, flat_bound) == (1, FLAT_TIMEOUT_SECONDS)
    assert serial / flat_workers > flat_bound
    assert (
        landing_measure.partition_for_bound(
            MEASURE_PARTITION, LONG_PARTITION, flat_bound
        )
        == MEASURE_PARTITION
    )


def test_an_arm_that_outruns_its_bound_names_the_bound_and_what_it_ran(
    tmp_path: Path,
) -> None:
    """An arm ended by its bound says which bound and how far its population got.

    A rate that read too low still leaves an arm that overruns. The refusal
    names the bound it was stopped at and the share of its population it read,
    so a reader can tell a population that nearly finished from one that barely
    started; neither is reported as missing suite evidence.
    """
    bound = 4000.0
    estimated = 2000.0
    clock = iter([1000.0, 1000.0 + 0.42 * estimated])
    monotonic = mock.Mock(side_effect=clock)

    def runner(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, bound)

    tree = tmp_path / "tree"
    tree.mkdir()
    # The sampler is restored as soon as the arm is taken, so no fixture that
    # reads the clock afterwards sees a fake one.
    with mock.patch.object(landing_measure.time, "monotonic", monotonic):
        arm = landing_measure._arm(
            ["python", "-m", "pytest", "-n", "8"],
            tree,
            tmp_path / "arm.log",
            runner,
            bound,
            file_count=POPULATION_COUNT,
            workers=8,
            estimated_seconds=estimated,
        )

    assert arm.timed_out is True
    message, _node = landing_measure.arm_refusal("head", arm, bound)
    assert "4000s bound" in message, message
    assert f"42% of its {POPULATION_COUNT}-file population" in message, message
