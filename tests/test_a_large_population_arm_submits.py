"""An arm whose population is large still submits.

An arm's script names every test file of its population. It was handed to the
scheduler inside one argument, and a single argument has a kernel limit of
128 KiB, so the landing of a run that touched widely imported modules refused
before its arm started: "Argument list too long: 'sbatch'". The script now
travels as a file beside the arm's log, and every argument stays small.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from reckon.crew import landing_measure

SINGLE_ARGUMENT_LIMIT = 128 * 1024


def test_a_script_past_the_argument_limit_submits_small_arguments(
    tmp_path: Path,
) -> None:
    files = " ".join(f"tests/test_population_member_{n:05d}.py" for n in range(8000))
    script = f"pytest -q {files}\necho EXIT=$?\n"
    assert len(script) > SINGLE_ARGUMENT_LIMIT
    log = tmp_path / "population-base.log"

    _, argv, _ = landing_measure.partition_submission(
        script=script,
        partition="all_debug",
        long_partition="rigel",
        bound_seconds=60,
        chdir=tmp_path,
        log_path=log,
    )

    assert max(len(argument.encode()) for argument in argv) < SINGLE_ARGUMENT_LIMIT
    assert Path(f"{log}.sh").read_text(encoding="utf-8") == script


def test_a_large_script_file_is_what_the_step_runs(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    shim = tmp_path / "bin"
    shim.mkdir()
    srun = shim / "srun"
    srun.write_text('#!/bin/sh\nwhile [ "$1" != bash ]; do shift; done\nexec "$@"\n')
    srun.chmod(0o700)
    _, argv, environment = landing_measure.partition_submission(
        script="printf 'from-the-file\\nEXIT=3\\n'; exit 3\n# " + "x" * 140_000 + "\n",
        partition="all_debug",
        long_partition="rigel",
        bound_seconds=10,
        chdir=tmp_path,
        log_path=log,
    )
    environment["PATH"] = f"{shim}:{environment['PATH']}"
    finished = subprocess.run(
        ["bash", "-c", argv[-1]], env=environment, capture_output=True, check=False
    )
    assert finished.returncode == 3
    assert log.read_text() == "from-the-file\nEXIT=3\n"
    assert Path(f"{log}.sh").is_file()


def test_a_small_script_is_still_passed_as_an_argument(tmp_path: Path) -> None:
    log = tmp_path / "small.log"
    _, argv, _ = landing_measure.partition_submission(
        script="echo small",
        partition="all_debug",
        long_partition="rigel",
        bound_seconds=10,
        chdir=tmp_path,
        log_path=log,
    )
    assert "echo small" in argv[-1]
    assert not Path(f"{log}.sh").exists()
