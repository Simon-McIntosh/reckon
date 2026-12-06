"""A large importer population is measured as several parallel scheduler jobs.

One population has always been one job. A population imported by most of the
suite does not finish inside one job's bound, so the arm timed out and a
delivery with no added failures never landed. A population past one job's file
count, or projected past one job's wall clock, is now divided into contiguous
shares, each submitted as its own bounded job, and the arm's failure ids are the
union of the shares'.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon import flight
from reckon.crew import landing_measure

NODE_TEST = "tests/test_subject.py"
IMPORTERS = [f"tests/test_importer_{n}.py" for n in range(5)]
COMMAND = f"PYTHONPATH=. .venv/bin/python -m pytest -q {NODE_TEST}"
FAILING_IMPORTER = IMPORTERS[3]
FAILING_ID = f"{FAILING_IMPORTER}::test_importer"


def _git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
    ).strip()


def _commit(repo, paths):
    _git(repo, "add", *paths)
    _git(
        repo,
        "commit",
        "-qm",
        "test: prepare a measured input\n\nRecord the fixture input.",
    )
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "subject.py").write_text("VALUE = 'base'\n")
    (repo / "tests").mkdir()
    (repo / NODE_TEST).write_text("import subject\n\ndef test_node():\n    pass\n")
    for name in IMPORTERS:
        (repo / name).write_text("import subject\n\ndef test_importer():\n    pass\n")
    base = _commit(repo, ["subject.py", NODE_TEST, *IMPORTERS])
    (repo / "subject.py").write_text("VALUE = 'head'\n")
    head = _commit(repo, ["subject.py"])
    return repo, base, head


def _measure(
    delivery,
    monkeypatch,
    tmp_path,
    *,
    landing=None,
    fail_file="",
    timeout_log="",
    stored=(),
):
    repo, base, head = delivery
    config = {"landing": {"measure_partition": "all_debug", **(landing or {})}}
    monkeypatch.setattr(
        flight, "resolve", lambda *a, **k: SimpleNamespace(config=config)
    )
    submissions: list[tuple[str, tuple[str, ...], bool]] = []

    def runner(argv, **options):
        if Path(argv[0]).name != "sbatch":
            return subprocess.CompletedProcess(argv, 0, "1 passed\n", "")
        script = argv[argv.index("--wrap") + 1]
        tokens = shlex.split(script)
        log = Path(tokens[-2])
        is_head = f"archive {base}" not in script
        named = tuple(name for name in IMPORTERS if name in script)
        submissions.append((log.name, named, is_head))
        if timeout_log and log.name.endswith(timeout_log):
            raise subprocess.TimeoutExpired(argv, options.get("timeout") or 600)
        failed = bool(fail_file) and is_head and fail_file in script
        status = 1 if failed else 0
        output = f"FAILED {FAILING_ID}\n1 failed\n" if failed else "1 passed\n"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(output + f"EXIT={status}\n")
        return subprocess.CompletedProcess(argv, status, output, "")

    with landing_measure.base_checkout(repo, base) as base_tree:
        result = landing_measure.measure_run(
            command=COMMAND,
            tree=repo,
            base_sha=base,
            head_sha=head,
            base_tree=base_tree,
            logs_dir=tmp_path / "run/landing-measure",
            test_files=[NODE_TEST],
            project="fixture",
            changed=["subject.py"],
            population_files=IMPORTERS,
            stored=stored,
            run=runner,
            timeout=600,
        )
    population = [entry for entry in submissions if entry[0].startswith("population-")]
    return result, population


def _arm_jobs(population, *, head: bool):
    return [
        files
        for name, files, is_head in population
        if is_head is head
        and name.startswith("population-head" if head else "population-base")
    ]


def test_a_large_population_is_split_into_partitioning_jobs(
    delivery, monkeypatch, tmp_path
):
    result, population = _measure(
        delivery,
        monkeypatch,
        tmp_path,
        landing={"population_job_files": 2},
        fail_file=FAILING_IMPORTER,
    )
    base_jobs = _arm_jobs(population, head=False)
    head_jobs = _arm_jobs(population, head=True)
    assert len(base_jobs) > 1
    assert len(head_jobs) == len(base_jobs)
    for jobs in (base_jobs, head_jobs):
        flattened = [name for job in jobs for name in job]
        assert sorted(flattened) == sorted(IMPORTERS)  # a partition, not a repeat
    # An added failure in one share is an added failure of the whole population.
    assert result.unreadable == ""
    assert FAILING_ID in result.population["head"]["failure_ids"]
    assert result.population["base"]["failure_ids"] == []
    assert FAILING_ID in result.real


def test_a_slow_population_is_split_even_below_the_file_count(
    delivery, monkeypatch, tmp_path
):
    # One measured file took 100 s, so five files project to 500 s, past the
    # 10 s a job may carry, though the population is small.
    stored = [
        {
            "suite": {},
            "population": {
                "base": {"elapsed_seconds": 100.0, "file_count": 1},
                "head": {},
            },
        }
    ]
    result, population = _measure(
        delivery,
        monkeypatch,
        tmp_path,
        landing={"population_job_files": 100, "population_job_seconds": 10},
        stored=stored,
    )
    assert len(_arm_jobs(population, head=False)) > 1
    assert len(_arm_jobs(population, head=True)) == len(
        _arm_jobs(population, head=False)
    )
    assert result.unreadable == ""


def test_a_share_that_times_out_makes_the_arm_unreadable(
    delivery, monkeypatch, tmp_path
):
    result, population = _measure(
        delivery,
        monkeypatch,
        tmp_path,
        landing={"population_job_files": 2},
        timeout_log="population-head.0.log",
    )
    assert _arm_jobs(population, head=True)
    assert result.unreadable != ""
    assert "exceeded" in result.unreadable
    assert result.real == ()


def test_a_small_population_is_one_job(delivery, monkeypatch, tmp_path):
    result, population = _measure(
        delivery,
        monkeypatch,
        tmp_path,
        landing={"population_job_files": 100, "population_job_seconds": 3600},
    )
    assert len(_arm_jobs(population, head=False)) == 1
    assert len(_arm_jobs(population, head=True)) == 1
    assert result.unreadable == ""


def test_both_arms_are_split_over_the_same_file_sets(delivery, monkeypatch, tmp_path):
    _, population = _measure(
        delivery,
        monkeypatch,
        tmp_path,
        landing={"population_job_files": 2},
    )
    base_jobs = _arm_jobs(population, head=False)
    head_jobs = _arm_jobs(population, head=True)
    assert len(base_jobs) > 1
    # Splitting only the head arm would give it a job whose file set the base
    # arm never read, so the added-failure comparison would be over a different
    # population. Both arms partition the same files the same way. The shares
    # are submitted together, so the order they reach the scheduler is not part
    # of the contract; the set of file sets is.
    assert sorted(sorted(job) for job in base_jobs) == sorted(
        sorted(job) for job in head_jobs
    )
    assert sorted(name for job in base_jobs for name in job) == sorted(IMPORTERS)


def test_a_retried_measure_does_not_collide_with_its_earlier_share_logs(
    delivery, monkeypatch, tmp_path
):
    # A landing that is refused and requested again measures into the same run
    # directory, where the first attempt's share logs still stand. The retry
    # names fresh logs rather than failing to launch on the old ones.
    first, _ = _measure(
        delivery, monkeypatch, tmp_path, landing={"population_job_files": 2}
    )
    assert first.unreadable == ""
    logs = tmp_path / "run/landing-measure"
    assert (logs / "population-base.0.log").exists()
    again, population = _measure(
        delivery, monkeypatch, tmp_path, landing={"population_job_files": 2}
    )
    assert again.unreadable == ""
    assert len(_arm_jobs(population, head=False)) > 1
    assert (
        logs / "population-base.0.log"
    ).read_text()  # the first attempt's log is kept
