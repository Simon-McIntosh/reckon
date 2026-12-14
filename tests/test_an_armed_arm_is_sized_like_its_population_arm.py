"""A landing's armed arm is read across the workers its population arm uses.

A landing measures two arms over the same delivered change: its armed command's
own pair, and the importer population's. The population arm has always been
submitted at a worker count; the armed pair, when the project has no recorded
measurement to price its files from, fell back to one file at a time under the
configured flat timeout. On 14 December that pair was cancelled at 58% of a
population that cost well past the timeout serially, while the population arm
over the same files finished.

These cases drive the landing measurement with no stored rate, so neither arm
can be priced from history, and record every arm the scheduler is handed. The
population arm is sized regardless — that is its minimum — so the head case is
the projection that the armed pair is sized the same way: the same worker
count, the same bound and the same partition.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from reckon.crew import landing_measure

#: Files the armed command names, and so what its own pair reads.
POPULATION_COUNT = 60

#: What one of those files costs on its own, in seconds. The armed population's
#: serial cost then sits well past the flat timeout, which is the population the
#: incident describes.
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


def _armed_names() -> list[str]:
    return [f"tests/test_armed_{n:04d}.py" for n in range(POPULATION_COUNT)]


def _importer_names() -> list[str]:
    return [f"tests/test_importer_{n:03d}.py" for n in range(3)]


def _repository(tmp_path: Path) -> tuple[Path, str, str]:
    """A repository whose base and head both carry the armed population."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "worker")
    _write(repo / "src" / "module.py", "VALUE = 1\n")
    for name in [*_armed_names(), *_importer_names()]:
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


def _seconds(stamp: str) -> float:
    hours, minutes, seconds = (float(part) for part in stamp.split(":"))
    return hours * 3600 + minutes * 60 + seconds


class _SchedulerRecorder:
    """A runner standing in for the scheduler, recording every submission."""

    def __init__(self) -> None:
        self.submissions: list[dict] = []
        self._job = 5000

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
                "workers": _worker_count(script),
            }
        )
        arm_log.write_text("1 passed in 0.01s\nEXIT=0\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, f"{job}\n", "")

    def arm(self, prefix: str) -> dict:
        return next(
            record for record in self.submissions if record["name"].startswith(prefix)
        )


def _worker_count(script: str) -> int | None:
    """The test-runner worker count a submitted arm's script names, or None.

    The arm's script also carries the scratch-cleanup function, whose
    ``head -n 4`` is not a worker count, so the runner's own option is matched
    against a ``head -n`` it cannot be.
    """
    found = re.findall(r"(?<!head )-n (\d+)(?=\s|$)", script)
    return int(found[-1]) if found else None


def _measure(
    tmp_path: Path,
) -> tuple[landing_measure.Measurement, _SchedulerRecorder]:
    repo, base_sha, head_sha = _repository(tmp_path)
    base_tree = _base_tree(repo, base_sha, tmp_path / "base-tree")
    recorder = _SchedulerRecorder()
    armed = " ".join(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            *_armed_names(),
        ]
    )
    measured = landing_measure.measure_run(
        command=armed,
        tree=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        base_tree=base_tree,
        logs_dir=tmp_path / "logs",
        test_files=[_armed_names()[0]],
        population_files=_importer_names(),
        run=recorder,
        timeout=FLAT_TIMEOUT_SECONDS,
        changed=[],
        config={},
        declared_partition=MEASURE_PARTITION,
        declared_long_partition=LONG_PARTITION,
        stored=[],
    )
    return measured, recorder


def test_the_armed_arm_is_read_across_the_workers_its_population_arm_uses(
    tmp_path: Path,
) -> None:
    """Both arms over one delivered change are submitted the same way.

    The armed population costs well past the flat timeout serially, and with no
    recorded rate neither arm can be priced from history. The population arm is
    submitted at its minimum worker count regardless; the armed pair must be
    too, with the same bound and on the same partition, rather than one file at
    a time under the flat timeout.
    """
    assert POPULATION_COUNT * SERIAL_SECONDS_PER_FILE > FLAT_TIMEOUT_SECONDS * 2

    measured, recorder = _measure(tmp_path)
    assert measured.unreadable == "", measured.unreadable

    armed = recorder.arm("suite-head")
    population = recorder.arm("population-head")

    assert armed["workers"] == landing_measure.POPULATION_WORKERS, armed
    assert armed["workers"] > 1, armed
    assert armed["workers"] == population["workers"], (armed, population)
    assert armed["bound_seconds"] == population["bound_seconds"], (armed, population)
    assert armed["partition"] == population["partition"], (armed, population)
