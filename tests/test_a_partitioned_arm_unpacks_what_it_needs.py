"""A partitioned arm unpacks only what its tests need, and a setup failure is named.

Each partitioned landing arm unpacks its revision into the fixture below, the
way its job unpacks into a compute node's local disk. The whole revision
includes the figures a project only ever renders, and writing them is what
filled a node and ended one base arm mid-extraction with "No space left on
device". Such an arm reaches the job's exit trap without ever printing its
command header, and reading its absence gave the same bare "the base arm did
not run" for a full disk as for a job that never started.

A project that declares the paths its tests never read gets a tree without
them. An arm that failed while building its tree is recorded with the setup's
own error text and the node it has been asked about.

The scheduler is stubbed below the submission reader, so every tree asserted
here is built from the script the measurement actually submits.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from reckon import flight
from reckon.crew import landing_measure

COMMAND = "python -m pytest -q tests"
SUBJECT = "tests/test_subject.py"
FIGURE = "docs/figures/figure.png"

JOB = "1319168"
NODE = "98dci4-clu-3142"
GREEN = "1 passed in 0.10s\nEXIT=0\n"


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *arguments], text=True
    ).strip()


@pytest.fixture(name="project")
def project_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repository whose revision carries a figure and a passing test."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "subject.py").write_text("VALUE = 'base'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / SUBJECT).write_text(
        "def test_subject():\n    assert True\n", encoding="utf-8"
    )
    (repo / "docs" / "figures").mkdir(parents=True)
    (repo / FIGURE).write_text("figure\n", encoding="utf-8")
    _git(repo, "add", "subject.py", SUBJECT, FIGURE)
    _git(repo, "commit", "-qm", "test: prepare base\n\nRecord fixture inputs.")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "subject.py").write_text("VALUE = 'head'\n", encoding="utf-8")
    _git(repo, "add", "subject.py")
    _git(repo, "commit", "-qm", "test: prepare head\n\nRecord delivered input.")
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    return repo, base, head


def _scheduler(
    monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, int, str, str]]
):
    """Answer each submission from ``(log, status, stdout, stderr)``."""
    state: dict[str, Any] = {"logs": [], "scripts": [], "answers": list(answers)}
    real = landing_measure.partition_submission
    real_run = subprocess.run

    def submission(**options):
        selected, argv, env = real(**options)
        state["logs"].append(Path(options["log_path"]))
        state["scripts"].append(options["script"])
        return selected, argv, env

    def run(argv, **options):
        if not argv or argv[0] != "sbatch":
            return real_run(argv, **options)
        text, status, stdout, stderr = state["answers"].pop(0)
        log = state["logs"].pop(0)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(argv, status, stdout, stderr)

    monkeypatch.setattr(landing_measure, "partition_submission", submission)
    monkeypatch.setattr(landing_measure, "_RUN", run)
    return state


def _measure(project, tmp_path: Path, config: dict):
    repo, base, head = project
    return landing_measure.measure_run(
        command=COMMAND,
        tree=repo,
        base_sha=base,
        head_sha=head,
        base_tree=repo,
        logs_dir=tmp_path / "run" / "landing-measure",
        test_files=(SUBJECT,),
        project="fixture",
        changed=[],
        population_files=(),
        config=config,
    )


def _archive_line(script: str) -> str:
    for line in script.splitlines():
        if " archive " in line:
            return line
    raise AssertionError(f"the submitted script carries no archive step:\n{script}")


def _unpack(line: str, scratch: Path) -> Path:
    tree = scratch / "tree"
    tree.mkdir(parents=True)
    completed = subprocess.run(
        ["bash", "-c", line],
        env={"scratch": str(scratch), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return tree


def test_a_declared_path_is_left_out_and_the_tests_still_run(
    project, tmp_path, monkeypatch
):
    """A tree without the declared figures still carries the tests and runs them."""
    flight.validate_layer(
        {"landing": {"arm_excluded_paths": ["docs/figures"]}}, "project/flight.yaml"
    )
    with pytest.raises(flight.FlightConfigError):
        flight.validate_layer(
            {"landing": {"arm_excluded_paths": ["/etc"]}},
            "project/flight.yaml",
        )

    scheduled = _scheduler(
        monkeypatch,
        [(GREEN, 0, JOB + "\n", ""), (GREEN, 0, JOB + "\n", "")],
    )
    config = {
        "landing": {
            "measure_partition": "all_debug",
            "arm_excluded_paths": ["docs/figures"],
        }
    }
    _measure(project, tmp_path, config)

    line = _archive_line(scheduled["scripts"][0])
    assert ":(exclude)docs/figures" in line, line

    tree = _unpack(line, tmp_path / "unpacked")
    assert not (tree / "docs" / "figures").exists()
    assert (tree / SUBJECT).exists()

    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests"],
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_a_setup_failure_is_recorded_with_its_error_and_node(
    project, tmp_path, monkeypatch
):
    """An arm that fails before its test command quotes the ENOSPC and the node.

    A full disk is the node's storage, so the measure is taken again with that
    node excluded, and the setup refusal it replaced is kept on the retry. The
    first attempt reads the base arm before it submits the head, so the storage
    refusal ends it after one arm and the retry takes the pair.
    """
    setup_log = (
        "# revision: " + "b" * 40 + "\n"
        f"# host: {NODE}\n"
        "# tree: /tmp/arm/tree\n"
        f"tar: {FIGURE}: Cannot write: No space left on device\n"
        "EXIT=2\n"
    )
    scheduled = _scheduler(
        monkeypatch,
        [
            (setup_log, 0, JOB + "\n", ""),
            (GREEN, 0, JOB + "\n", ""),
            (GREEN, 0, JOB + "\n", ""),
        ],
    )

    measured = _measure(
        project,
        tmp_path,
        {"landing": {"measure_partition": "all_debug"}},
    )

    retry = measured.storage_retry
    refusal = retry["refusal"]
    assert "the base arm" in refusal
    assert f"could not run on {NODE}" in refusal, refusal
    assert "No space left on device" in refusal
    assert "did not run" not in refusal
    assert retry["excluded_nodes"] == [NODE]
    assert scheduled["answers"] == [], "the retry took both arms again"
    assert not measured.unreadable, measured.unreadable


def test_a_project_that_declares_nothing_unpacks_the_whole_revision(
    project, tmp_path, monkeypatch
):
    """With no declaration the archive step is the one every arm has always run."""
    scheduled = _scheduler(
        monkeypatch,
        [(GREEN, 0, JOB + "\n", ""), (GREEN, 0, JOB + "\n", "")],
    )
    _measure(project, tmp_path, {"landing": {"measure_partition": "all_debug"}})

    line = _archive_line(scheduled["scripts"][0])
    assert ":(exclude)" not in line, line
    assert line.endswith('| tar -x -C "$scratch/tree"'), line

    tree = _unpack(line, tmp_path / "unpacked")
    assert (tree / FIGURE).exists()
    assert (tree / "tests" / "test_subject.py").exists()


BOUNDED = {
    "landing": {
        "measure_partition": "all_debug",
        "partition_max_seconds": {"all_debug": "1h", "rigel": "1h"},
    }
}


def test_the_arm_script_sweeps_its_node_before_it_unpacks(
    project, tmp_path, monkeypatch
):
    """A job removes the tree an earlier job left on its node before it builds its own."""
    scheduled = _scheduler(
        monkeypatch,
        [(GREEN, 0, JOB + "\n", ""), (GREEN, 0, JOB + "\n", "")],
    )
    _measure(project, tmp_path, BOUNDED)

    script = scheduled["scripts"][0]
    sweep = script.find("sweep_arm_trees_entry")
    unpack = script.find('mkdir "$scratch/tree"')
    assert sweep != -1, script
    assert -1 < sweep < unpack, script


def test_the_measurement_job_sweeps_its_node_before_it_runs(
    project, tmp_path, monkeypatch
):
    """The script that drives a whole measurement sweeps before it reads the request."""
    repo, base, head = project
    request_path = tmp_path / "request" / "request.json"
    request_path.parent.mkdir()
    request_path.write_text(
        json.dumps(
            {
                "pointer": {"repo": str(repo), "suite_command": COMMAND},
                "head": head,
                "primary": base,
            }
        ),
        encoding="utf-8",
    )
    captured: dict[str, Any] = {}

    def run(argv, **options):
        captured["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, JOB + "\n", "")

    monkeypatch.setattr(landing_measure, "_SCHEDULER_RUN", run)

    submitted = landing_measure.submit_measurement(
        request_path, config=BOUNDED, bound=600
    )

    assert submitted["job_id"] == JOB
    argv = captured["argv"]
    wrap = argv[argv.index("--wrap") + 1]
    sweep = wrap.find("sweep_arm_trees_entry")
    assert sweep != -1, wrap
    assert -1 < sweep < wrap.find("run_measurement_request"), wrap


def test_a_delayed_sweep_is_sent_to_the_arms_node(tmp_path):
    """An arm that left a tree and named its node gets a sweep there once the limit passes."""
    seen: dict[str, Any] = {}

    def runner(argv, **options):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, JOB + "\n", "")

    log_path = tmp_path / "landing-measure" / "base.log"
    log_path.parent.mkdir(parents=True)
    named = landing_measure._submit_delayed_sweep(
        NODE,
        limit_seconds=3600.0,
        partition="all_debug",
        source=Path("/home/example/reckon"),
        log_path=log_path,
        runner=runner,
        env={},
    )

    assert named == JOB
    argv = seen["argv"]
    assert f"--nodelist={NODE}" in argv
    assert "--begin=now+60" in argv
    assert argv[argv.index("--wrap") + 1] == landing_measure.arm_sweep_command(
        3600.0, Path("/home/example/reckon")
    )
    assert f"arm sweep on {NODE} scheduled as job {JOB}" in log_path.read_text(
        encoding="utf-8"
    )


def test_both_sweeps_run_the_one_removal_loop(tmp_path, monkeypatch):
    """The abandoned-tree sweep and the stale-arm sweep differ only in what they are given."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    node_root = tmp_path / "node"
    node_root.mkdir()
    calls: list[tuple[Path, str, dict[str, Any]]] = []

    def shared(directory, prefix, **options):
        calls.append((Path(directory), prefix, options))
        return []

    monkeypatch.setattr(landing_measure, "_sweep_unheld_trees", shared)

    landing_measure.sweep_abandoned_base_trees(scratch)
    landing_measure.sweep_stale_arm_trees(
        node_root, limit_seconds=60.0, node=NODE, now=1.0
    )

    assert [call[1] for call in calls] == [
        landing_measure.BASE_TREE_PREFIX,
        landing_measure.arm_tree_prefix(),
    ]
    assert calls[0][2].get("limit_seconds") is None
    assert calls[1][2]["limit_seconds"] == 60.0
    assert not hasattr(landing_measure, "sweep_this_node_arm_trees")
