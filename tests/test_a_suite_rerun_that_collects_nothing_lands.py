"""A landing re-run that collects no test is nothing to measure, not a refusal.

``crew complete --land`` re-runs the project's armed suite command in the
landing's own tree before it merges. The command is the run's, resolved in the
run's worktree, and the landing's tree need not carry the test files it names:
a delivered change that adds no test leaves the tree with no ``tests/``. The
landing then collects nothing and exits 4, and the measurement used to stop the
attempt and refuse the landing with "the base arm did not run", although the
arm ran.

An arm that collects no test because its tree holds none of the tests the
command names measured nothing. The landing proceeds on the run's own recorded
pair, clean or waived, and the importer population still decides it. An arm
that collects tests and fails, or that cannot start, is refused as before, and
a refusal names how the arm ended, with its exit status where the arm has one.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon.cli import main as cli_main
from reckon.crew import landing_measure, queue_landing
from reckon.crew import review as review_module
from reckon.crew.runs import _write_json, pointer_path, run_dir
from tests.helpers.review import with_positive_control

PROJECT = "rerun-collects-nothing-fixture"
PLAN = "rerun-collects-nothing-target"

#: The command the project armed and the landing re-runs. It names a directory
#: the landing's tree does not hold, so the re-run collects no test.
ARMED_COMMAND = "pytest -q tests/"

#: Why a run's suite delta stands waived.
WAIVER_REASON = (
    "both arms abort inside the backend compilation, at base and head alike, so "
    "neither reaches a pytest summary and neither counts a failure"
)


@pytest.fixture(autouse=True)
def _no_outfitting_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child pytest that inherits an outfitting option runs another suite."""
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)


def _revisions(repository: Path) -> tuple[str, str]:
    def _rev(name: str) -> str:
        return subprocess.run(
            ["git", "rev-parse", name],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    return _rev("HEAD~1"), _rev("HEAD")


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> Path:
    """A repository holding a base commit and the head the run delivers."""
    assert isolated_reckon_home.is_dir()
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)],
        check=True,
        capture_output=True,
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(seed, *arguments)
    (seed / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", "seed.txt")
    _git(seed, "commit", "-q", "-m", "seed repository")
    (seed / "reckon").mkdir()
    (seed / "reckon" / "example.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(seed, "add", "reckon/example.py")
    _git(seed, "commit", "-q", "-m", "the run's change")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "origin", "main")
    root = tmp_path / "repo"
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(root)],
        check=True,
        capture_output=True,
    )
    _git(root, "config", "user.email", "worker@example.invalid")
    _git(root, "config", "user.name", "Worker")
    (root / "docs" / "state" / PROJECT).mkdir(parents=True, exist_ok=True)
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _suite_observation(command: str, revision: str) -> dict[str, object]:
    return {
        "revision": revision,
        "command": command,
        "exit_status": 0,
        "log_path": f"/durable/{revision}.log",
        "completed": True,
        "failure_count": 0,
        "failure_ids": [],
    }


def _write_run(
    repository: Path,
    tmp_path: Path,
    run_id: str,
    *,
    suite_command: str,
) -> tuple[str, str]:
    """A live run whose manifest names a matched, clean arm pair."""
    base_sha, head_sha = _revisions(repository)
    manifest = tmp_path / f"{run_id}.md"
    manifest.write_text(
        "\n".join(
            [
                "node: node-a",
                "status: complete",
                "commits: " + head_sha,
                "tests: done",
                "baseline_suite: "
                + json.dumps(_suite_observation(suite_command, base_sha)),
                "after_suite: "
                + json.dumps(_suite_observation(suite_command, head_sha)),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # The landing merges into the mount's repository, so the run's worktree is
    # a checkout of its own rather than the branch the promotion writes to.
    worktree = tmp_path / "worktree"
    _git(repository, "worktree", "add", "--detach", str(worktree), head_sha)
    _write_json(
        pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(worktree),
            "launch": "in-harness",
            "role": "implement",
            "member": "worker-a",
            "backend": "native",
            "created_at": "2026-11-18T00:00:00Z",
            "manifest_path": str(manifest),
            "suite_command": suite_command,
            "base_sha": base_sha,
            "commits": [head_sha],
            "node": {
                "id": "node-a",
                "plan": PLAN,
                "section": "section-one",
                "time_budget": "20m",
                "write_paths": [],
            },
        },
    )
    return base_sha, head_sha


def _record(run_id: str, base_sha: str, head_sha: str) -> dict:
    emitted = with_positive_control(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    record = review_module.parse_review(emitted)
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": run_id,
            "review_run_id": f"r-20261118T000000000000-review-of-{run_id}",
            "reviewed_base_sha": base_sha,
            "reviewed_head_sha": head_sha,
            "added_failure_count": 0,
            "added_failure_ids": [],
            "findings": [],
            "status": "parsed",
        }
    )
    return record


def _complete(run_id: str, repository: Path, *extra: str, land: bool = False):
    head_sha = _revisions(repository)[1]
    return CliRunner().invoke(
        cli_main,
        [
            "crew",
            "complete",
            "--wait",
            "--run",
            run_id,
            "--gate",
            "passed",
            "--checkout-path",
            str(repository),
            "--gate-command",
            ARMED_COMMAND,
            "--gate-exit-status",
            "0",
            "--gate-log-path",
            "/durable/gate.log",
            "--commit",
            head_sha,
            *(["--land", "--wait"] if land else []),
            *extra,
        ],
    )


def _landed_row(repository: Path, run_id: str) -> dict:
    path = repository / "docs" / "state" / PROJECT / "runs" / f"{run_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _landing_measurement(run_id: str) -> dict:
    path = run_dir(run_id) / "landing-measure" / "measurement.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_clean_recorded_pair_lands_when_the_rerun_collects_nothing(
    repository: Path, tmp_path: Path
) -> None:
    """The landing's own re-run measured nothing; the run's pair still stands."""
    run_id = "r-20261118T001000000000-node-a"
    base_sha, head_sha = _write_run(
        repository, tmp_path, run_id, suite_command=ARMED_COMMAND
    )
    review_module.store_review(_record(run_id, base_sha, head_sha))

    landed = _complete(run_id, repository, land=True)
    assert landed.exit_code == 0, landed.output

    assert _landed_row(repository, run_id)["suite_delta"]["status"] == "clean"
    measured = _landing_measurement(run_id)
    assert measured["unreadable"] == "", measured
    assert measured["suite"]["base"]["collected_nothing"] is True, measured
    assert measured["real"] == [], measured


def test_a_waived_pair_lands_and_the_record_names_the_waiver(
    repository: Path, tmp_path: Path
) -> None:
    """A waived run lands on its recorded pair however the re-run ends."""
    run_id = "r-20261118T001100000000-node-a"
    base_sha, head_sha = _write_run(
        repository, tmp_path, run_id, suite_command=ARMED_COMMAND
    )
    # The promotion records the waiver on the run even though it cannot land
    # yet: no review of the head is stored.
    first = _complete(run_id, repository, "--waive-suite-delta", WAIVER_REASON)
    assert first.exit_code == 1, first.output
    review_module.store_review(_record(run_id, base_sha, head_sha))

    landed = _complete(
        run_id, repository, "--waive-suite-delta", WAIVER_REASON, land=True
    )
    assert landed.exit_code == 0, landed.output

    row = _landed_row(repository, run_id)
    assert row["suite_delta"]["waiver_reason"] == WAIVER_REASON, row["suite_delta"]
    assert _landing_measurement(run_id)["unreadable"] == ""


def _trees(tmp_path: Path) -> tuple[Path, Path]:
    base = tmp_path / "base"
    head = tmp_path / "head"
    for tree in (base, head):
        (tree / "tests").mkdir(parents=True)
        (tree / "tests" / "test_ok.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )
    return base, head


def _measure(
    tmp_path: Path,
    command: str,
    base: Path,
    head: Path,
    *,
    node_tests: list[str] | None = None,
    changed: list[str] | None = None,
    run=None,
) -> landing_measure.Measurement:
    return landing_measure.measure_run(
        command=command,
        tree=head,
        base_sha="b" * 40,
        head_sha="a" * 40,
        base_tree=base,
        logs_dir=tmp_path / "logs",
        test_files=node_tests or [],
        changed=changed if changed is not None else [],
        run=run,
        timeout=180,
        config={},
    )


def test_a_rerun_that_collects_a_failing_test_refuses_naming_it(
    tmp_path: Path,
) -> None:
    """An arm that collects tests and fails is still refused, naming the id."""
    base, head = _trees(tmp_path)
    (head / "tests" / "test_new.py").write_text(
        "def test_new():\n    assert False\n", encoding="utf-8"
    )

    measured = _measure(
        tmp_path,
        f"{sys.executable} -m pytest -p no:cacheprovider -q tests/",
        base,
        head,
        node_tests=["tests/test_new.py"],
    )

    assert measured.unreadable == "", measured.unreadable
    assert "tests/test_new.py::test_new" in measured.real, measured.real
    refusal = queue_landing._measure_guard(measured)
    assert "tests/test_new.py::test_new" in refusal, refusal


def test_a_rerun_that_reports_a_usage_error_is_unmeasured(tmp_path: Path) -> None:
    """A usage line means pytest never read the command, so nothing ran."""
    base, head = _trees(tmp_path)

    measured = _measure(
        tmp_path,
        f"{sys.executable} -m pytest -q --unknown-flag",
        base,
        head,
    )

    assert measured.unreadable.startswith("could not start (base arm):"), (
        measured.unreadable
    )
    assert "ERROR: usage:" in measured.unreadable, measured.unreadable
    assert "exited 4" not in measured.unreadable


def test_a_rerun_that_never_starts_refuses_naming_its_recorded_reason(
    tmp_path: Path,
) -> None:
    """An arm whose runner cannot be launched recorded no exit status to name."""
    base, head = _trees(tmp_path)

    def cannot_launch(argv, **options):
        raise OSError("the measurement program could not be launched")

    measured = _measure(
        tmp_path,
        f"{sys.executable} -m pytest -q tests/",
        base,
        head,
        run=cannot_launch,
    )

    assert measured.unreadable == (
        "the base arm could not be launched: OSError: "
        "the measurement program could not be launched"
    ), measured.unreadable
    assert "exited" not in measured.unreadable


def test_a_population_failure_still_refuses_the_landing_naming_it(
    tmp_path: Path,
) -> None:
    """The importer population is measured and a failure it adds refuses."""
    base, head = _trees(tmp_path)
    # The population is found by the module name in the file, so the comment
    # names it without importing a package the fixture trees do not carry.
    passing = (
        "# exercises reckon.example\n\n\ndef test_uses_example():\n    assert True\n"
    )
    failing = (
        "# exercises reckon.example\n\n\ndef test_uses_example():\n    assert False\n"
    )
    for tree, body in ((base, passing), (head, failing)):
        (tree / "tests" / "test_importer.py").write_text(body, encoding="utf-8")

    measured = _measure(
        tmp_path,
        f"{sys.executable} -m pytest -p no:cacheprovider -q tests/test_ok.py",
        base,
        head,
        changed=["reckon/example.py"],
    )

    assert measured.unreadable == "", measured.unreadable
    assert "tests/test_importer.py::test_uses_example" in measured.real, measured.real
    refusal = queue_landing._measure_guard(measured)
    assert "tests/test_importer.py::test_uses_example" in refusal, refusal
