"""A node's full disk does not hold a delivery.

The measurement of a delivered run runs its arms on compute nodes. When one of
those nodes has no space left, its arm reports the node's own failure -- a tree
that could not be unpacked, or a run whose pytest temporary directory could not
be created -- and those errors say nothing about the delivered code. The
landing pass takes the measurement again with that node excluded and lands on
the second attempt's reading when it adds no failure. The delivery is not
settled unlanded, and no failure id is charged to it from the full node's arm.

All cases drive the real landing pass (``queue_landing.land_once``) over a
delivered run. The scheduler is replaced by one that writes the arm log a
submitted job would write, so the pass's own measurement, refusal, retry and
verdict are exercised rather than a stand-in for them.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon.crew import landing_measure, queue_landing, review_dispositions, runs

RUN = "r-full-disk-delivery"
PROJECT = "full-disk-fixture"
COMMAND = "python -m pytest -p no:cacheprovider -q {node_test_files}"
TEST_FILE = "tests/test_sample.py"
FULL_NODE = "98dci4-clu-3142"
HEALTHY_NODE = "98dci4-clu-3000"
FAILURE = "tests/test_sample.py::test_value"


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    completed = subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", message],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return _git(repo, "rev-parse", "HEAD")


def _header(revision: str, node: str) -> str:
    return f"# revision: {revision}\n# host: {node}\n# tree: /tmp/scratch/tree\n"


def _tree_build_log(revision: str) -> str:
    return (
        _header(revision, FULL_NODE)
        + "tar: tests/test_sample.py: Cannot open: No space left on device\n"
        + "EXIT=2\n"
    )


def _temp_dir_log(revision: str) -> str:
    return (
        _header(revision, FULL_NODE)
        + "# command: python -m pytest -q tests/test_sample.py\n"
        + "".join(
            f"ERROR tests/test_placeholder_{number:02d}.py - "
            "OSError: could not create numbered dir with prefix worker-home "
            f"in /tmp/pytest-of-worker/pytest-{number} after 10 tries\n"
            for number in range(18)
        )
        + "EXIT=2\n"
    )


def _pass_log(revision: str) -> str:
    return (
        _header(revision, HEALTHY_NODE)
        + "# command: python -m pytest -q tests/test_sample.py\n"
        + "1 passed\n"
        + "EXIT=0\n"
    )


def _fail_log(revision: str) -> str:
    return (
        _header(revision, HEALTHY_NODE)
        + "# command: python -m pytest -q tests/test_sample.py\n"
        + f"FAILED {FAILURE} - assert 1 == 1 == 2\n"
        + "1 failed\n"
        + "EXIT=1\n"
    )


def _wrap_of(argv: list[str]) -> str:
    return argv[argv.index("--wrap") + 1]


def _log_path_of(wrap: str) -> Path:
    tail = wrap.rsplit(">> ", 1)[1].rsplit(" 2>&1", 1)[0]
    return Path(tail.strip().strip("'\"")).resolve()


def _scheduler(
    *,
    tree_build_first: bool = True,
    retried_adds_failure: bool = False,
    head_sha: str = "",
    primary_sha: str = "",
):
    """A scheduler whose first attempt lands on a node with a full disk.

    The first submission names no exclusion, so its job lands on the full
    host and its log carries that host's own error. Every later submission
    names the full host as excluded and writes the log a healthy node would,
    unless the retry is made to add a failure, in which case its head arm
    fails.
    """
    submissions: list[list[str]] = []
    real_run = subprocess.run

    def scheduler(argv, **options):
        if argv[0] != "sbatch":
            return real_run(argv, **options)
        submissions.append(list(argv))
        wrap = _wrap_of(argv)
        log = _log_path_of(wrap)
        log.parent.mkdir(parents=True, exist_ok=True)
        excluded = [
            token.split("=", 1)[1] for token in argv if token.startswith("--exclude=")
        ]
        if FULL_NODE not in "".join(excluded):
            log.write_text(
                _tree_build_log(head_sha)
                if tree_build_first
                else _temp_dir_log(head_sha),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 2, "4242\n", "")
        fails = retried_adds_failure and primary_sha not in wrap
        log.write_text(
            _fail_log(head_sha) if fails else _pass_log(head_sha), encoding="utf-8"
        )
        return subprocess.CompletedProcess(argv, 1 if fails else 0, "4242\n", "")

    scheduler.submissions = submissions
    return scheduler


def _seed_repository(tmp_path: Path) -> dict:
    """A delivered head, and a primary branch that has moved past its base."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "subject.py").write_text("VALUE = 'base'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_sample.py").write_text(
        "def test_value():\n    pass\n", encoding="utf-8"
    )
    base = _commit(repo, "test: seed the fixture")
    worker = tmp_path / "worker"
    _git(repo, "worktree", "add", "--detach", "-q", str(worker), base)
    (worker / "subject.py").write_text("VALUE = 'delivered'\n", encoding="utf-8")
    (worker / "tests" / "test_sample.py").write_text(
        "import subject\n\n\ndef test_value():\n"
        "    assert subject.VALUE == 'delivered'\n",
        encoding="utf-8",
    )
    head = _commit(worker, "feat: deliver the change")
    (repo / "README").write_text("primary moved on\n", encoding="utf-8")
    primary = _commit(repo, "chore: advance primary")
    return {
        "repo": repo,
        "worker": worker,
        "base": base,
        "head": head,
        "primary": primary,
    }


@pytest.fixture
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A delivered implementation run, measured through the real landing pass."""
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    seeded = _seed_repository(tmp_path)
    pointer = {
        "run_id": RUN,
        "project": PROJECT,
        "role": "implement",
        "session": "owner",
        "repo": str(seeded["repo"]),
        "worktree": str(seeded["worker"]),
        "base_sha": seeded["base"],
        "suite_command": COMMAND,
        "gate_declaration": {"partition": "all_debug"},
        "node": {
            "id": "implementation",
            "role": "implement",
            "write_paths": ["subject.py", TEST_FILE],
        },
    }
    runs._write_json(runs.pointer_path(RUN), pointer)
    monkeypatch.setattr(runs, "list_live", lambda: [runs.read_pointer(RUN)])
    monkeypatch.setattr(
        queue_landing.recovery,
        "classify_pointer",
        lambda _pointer: {
            "manifest_status": "complete",
            "manifest_commits": [seeded["head"]],
        },
    )
    monkeypatch.setattr(queue_landing, "_owed_review_tiers", lambda _pointer: ["code"])
    monkeypatch.setattr(
        queue_landing,
        "_review_for_tier",
        lambda *_arguments: ({"head": seeded["head"]}, ""),
    )
    monkeypatch.setattr(queue_landing, "_review_tier_is_complete", lambda *_a: True)
    monkeypatch.setattr(
        review_dispositions, "record_landed_deferrals", lambda *_a, **_k: None
    )
    monkeypatch.setattr(queue_landing, "_landing_beat", lambda *_a: "")
    monkeypatch.setattr(queue_landing, "_measure_timeout", lambda _pointer: 30.0)
    monkeypatch.setattr(queue_landing, "_measure_config", lambda _pointer: {})
    seeded["landed"] = []
    monkeypatch.setattr(
        queue_landing,
        "_land",
        lambda run_id: (seeded["landed"].append(run_id) is None, ""),
    )
    return SimpleNamespace(**seeded, tmp_path=tmp_path)


def _install(delivery: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, **options):
    scheduler = _scheduler(
        head_sha=delivery.head, primary_sha=delivery.primary, **options
    )
    monkeypatch.setattr(landing_measure, "_RUN", scheduler)
    return scheduler


def _record() -> dict:
    path = runs.run_dir(RUN) / "landing-measure" / "measurement.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _log_paths(record: dict) -> list[Path]:
    """Every arm log the recorded measurement cites."""
    paths = []
    for pair in (record.get("suite") or {}, record.get("population") or {}):
        for name in ("base", "head"):
            arm = pair.get(name)
            if isinstance(arm, dict) and arm.get("log_path"):
                paths.append(Path(arm["log_path"]))
    return paths


def test_a_full_disk_is_not_read_as_the_deliverys_failure(
    delivery: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass measures again excluding the full; lands on that."""
    scheduler = _install(delivery, monkeypatch, tree_build_first=True)

    result = queue_landing.land_once()

    assert result["landed"] == [RUN], result
    assert delivery.landed == [RUN], delivery.landed
    record = _record()
    retry = record["storage_retry"]
    assert retry["storage_node"] == FULL_NODE, retry
    assert retry["excluded_nodes"] == [FULL_NODE], retry
    assert FULL_NODE in retry["refusal"], retry
    assert record["real"] == [], record
    assert record["suite"]["head"]["failure_ids"] == [], record["suite"]["head"]
    assert record["suite"]["head"]["storage_failure"] == "", record["suite"]["head"]
    assert record["unreadable"] == "", record
    assert scheduler.submissions, "the measurement never submitted an arm"
    retried = [
        argv
        for argv in scheduler.submissions
        if any(token == f"--exclude={FULL_NODE}" for token in argv)
    ]
    assert retried, "the landing did not measure again with the node excluded"
    assert _log_path_of(_wrap_of(retried[0])) in _log_paths(record)


def test_the_same_full_disk_met_by_pytest_setup_still_lands(
    delivery: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _install(delivery, monkeypatch, tree_build_first=False)

    result = queue_landing.land_once()

    assert result["landed"] == [RUN], result
    record = _record()
    assert record["storage_retry"]["storage_node"] == FULL_NODE, record
    assert record["real"] == [], record
    # The 18 setup errors the full node reported were not read as failures.
    assert record["suite"]["base"]["failure_ids"] == [], record["suite"]["base"]
    assert record["suite"]["head"]["failure_ids"] == [], record["suite"]["head"]
    retried = [
        argv
        for argv in scheduler.submissions
        if any(token == f"--exclude={FULL_NODE}" for token in argv)
    ]
    assert retried, "the landing did not measure again with the node excluded"


def test_a_retried_measurement_that_adds_a_failure_is_refused_naming_it(
    delivery: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(delivery, monkeypatch, retried_adds_failure=True)
    result = queue_landing.land_once()
    assert result["landed"] == [], result
    guard = result["obligations"][0]["guard"]
    assert FAILURE in guard, guard
    assert "added suite regression" in guard, guard
    assert "could not run on" not in guard, guard
    assert "No space left" not in guard, guard
