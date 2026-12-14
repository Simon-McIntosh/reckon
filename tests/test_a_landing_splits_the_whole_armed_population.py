"""A landing splits every test file its armed command names, not only the declared ones.

A run's manifest declares the test files its node wrote, but its armed command
usually names a wider population: the modules a change touched, and the tests
that import them. Only the declared files were split by revision, so a file the
command named literally and the dispatch base did not carry went into the base
arm anyway and stopped pytest on the unmatched path with exit 4. The landing
read that as an unreadable arm and refused the run as missing suite evidence.

These cases build a temporary repository whose head adds one test file, then
measure the pair the way a landing does and read what each arm ran.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from reckon.crew import landing_measure

#: The module the change touches. Every test file imports it, so the module is
#: what makes the three files one population rather than three unrelated gates.
MODULE = "src/module.py"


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


def _repository(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """A repository whose head carries one test file the base does not."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "worker")
    _write(repo / MODULE, "VALUE = 1\n")
    _write(
        repo / "tests" / "test_first.py",
        "from module import VALUE\n\n\ndef test_first():\n    assert VALUE\n",
    )
    _write(
        repo / "tests" / "test_second.py",
        "from module import VALUE\n\n\ndef test_second():\n    assert VALUE\n",
    )
    _write(repo / "conftest.py", "import sys\n\nsys.path.insert(0, 'src')\n")
    _git(repo, "add", MODULE, "tests", "conftest.py")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    _write(repo / MODULE, "VALUE = 2\n")
    _write(
        repo / "tests" / "test_added.py",
        "from module import VALUE\n\n\ndef test_added():\n    assert VALUE == 2\n",
    )
    _git(repo, "add", MODULE, "tests/test_added.py")
    _git(repo, "commit", "-q", "-m", "head")
    head_sha = _git(repo, "rev-parse", "HEAD")
    return repo, tmp_path / "base-tree", base_sha, head_sha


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


@pytest.fixture(autouse=True)
def _no_outfitting_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child pytest that inherits an outfitting option runs another suite."""
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)


def _measure(tmp_path: Path, declared: list[str]) -> dict:
    repo, base, base_sha, head_sha = _repository(tmp_path)
    _base_tree(repo, base_sha, base)
    command = (
        f"{sys.executable} -m pytest -p no:cacheprovider -q "
        "tests/test_first.py tests/test_second.py tests/test_added.py"
    )
    return landing_measure.armed_observations(
        command=command,
        tree=repo,
        base_tree=base,
        base_sha=base_sha,
        head_sha=head_sha,
        logs_dir=tmp_path / "logs",
        test_files=declared,
        timeout=180,
        config={},
    )


def _named(observation: dict) -> list[str]:
    """The test files one arm's recorded command names."""
    return [
        word
        for word in shlex.split(observation["command"])
        if word.startswith("tests/")
    ]


def test_the_base_arm_leaves_out_a_file_the_command_names_and_its_revision_lacks(
    tmp_path: Path,
) -> None:
    measured = _measure(tmp_path, ["tests/test_first.py"])

    assert "unreadable" not in measured, measured
    baseline = measured["baseline_suite"]
    after = measured["after_suite"]
    assert isinstance(baseline, dict), baseline
    assert baseline["exit_status"] in (0, 1), baseline
    assert baseline["completed"] is True, baseline
    assert _named(baseline) == ["tests/test_first.py", "tests/test_second.py"], baseline
    assert _named(after) == [
        "tests/test_first.py",
        "tests/test_second.py",
        "tests/test_added.py",
    ], after
    assert baseline.get("left_out") == ["tests/test_added.py"], baseline
    assert not after.get("left_out"), after
    base_log = Path(baseline["log_path"]).read_text(encoding="utf-8")
    assert "2 passed" in base_log, base_log
    after_log = Path(after["log_path"]).read_text(encoding="utf-8")
    assert "3 passed" in after_log, after_log


def test_the_pair_is_judged_by_its_failure_ids(tmp_path: Path) -> None:
    """The new file's test fails only at the base, so it is an added failure.

    The arms are compared by the ids they fail. A file the base arm leaves out
    cannot contribute an id to it, which is what keeps a head-only test from
    reading as a pre-existing failure.
    """
    measured = _measure(tmp_path, ["tests/test_first.py"])

    assert "unreadable" not in measured, measured
    assert measured["baseline_suite"].get("left_out") == ["tests/test_added.py"]
    assert measured["baseline_suite"]["failure_ids"] == []
    assert measured["after_suite"]["failure_ids"] == []
