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


def _command() -> str:
    return (
        f"{sys.executable} -m pytest -p no:cacheprovider -q "
        "tests/test_first.py tests/test_second.py tests/test_added.py"
    )


def _measure(tmp_path: Path, declared: list[str]) -> dict:
    repo, base, base_sha, head_sha = _repository(tmp_path)
    _base_tree(repo, base_sha, base)
    return landing_measure.armed_observations(
        command=_command(),
        tree=repo,
        base_tree=base,
        base_sha=base_sha,
        head_sha=head_sha,
        logs_dir=tmp_path / "logs",
        test_files=declared,
        timeout=180,
        config={},
    )


def _landing_pass(tmp_path: Path, declared: list[str]) -> landing_measure.Measurement:
    """The landing pass's own measurement of the pair, over the same trees."""
    repo, base, base_sha, head_sha = _repository(tmp_path)
    _base_tree(repo, base_sha, base)
    return landing_measure.measure_run(
        command=_command(),
        tree=repo,
        base_sha=base_sha,
        head_sha=head_sha,
        base_tree=base,
        logs_dir=tmp_path / "logs",
        test_files=declared,
        timeout=180,
        changed=[],
        config={},
    )


def _named(observation: dict) -> list[str]:
    """The test files one arm's recorded command names."""
    command = observation["command"]
    words = command if isinstance(command, list) else shlex.split(command)
    return [word for word in words if word.startswith("tests/")]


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


def test_the_landing_pass_splits_the_whole_armed_population(
    tmp_path: Path,
) -> None:
    """The landing pass's own measurement leaves the new file out of its base.

    The refusals this section records came from the landing pass running the
    armed command itself, so the same split has to hold there: its base arm
    reaches a pytest summary over the files the base carries, and its head arm
    runs all three. A file the base arm did not run is named on the pair's own
    record.
    """
    measured = _landing_pass(tmp_path, ["tests/test_first.py"])

    assert measured.unreadable == ""
    base = measured.suite["base"]
    head = measured.suite["head"]
    assert base["file_count"] == 2, base
    assert base["failure_ids"] == [], base
    assert head["file_count"] == 3, head
    assert head["failure_ids"] == [], head
    assert measured.suite["left_out"] == {"tests/test_added.py": ["base"]}
    assert _named(base) == ["tests/test_first.py", "tests/test_second.py"], base
    assert _named(head) == [
        "tests/test_first.py",
        "tests/test_second.py",
        "tests/test_added.py",
    ], head
    base_log = Path(base["log_path"]).read_text(encoding="utf-8")
    assert "2 passed" in base_log, base_log
    head_log = Path(head["log_path"]).read_text(encoding="utf-8")
    assert "3 passed" in head_log, head_log


class _RecordingRunner:
    """A runner that answers like pytest and records every command it runs."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, argv, *, cwd, **_kwargs):
        self.calls.append((list(argv), str(cwd)))
        return subprocess.CompletedProcess(argv, 0, "1 passed in 0.01s\n", "")


def _trees(tmp_path: Path) -> tuple[Path, Path]:
    base = tmp_path / "base"
    head = tmp_path / "head"
    for tree in (base, head):
        _write(tree / "tests" / "test_first.py", "def test_first():\n    assert True\n")
    return base, head


def test_an_arm_that_may_run_none_of_its_files_is_not_started_with_no_target(
    tmp_path: Path,
) -> None:
    """A base arm whose every named file is absent is an empty arm, not the suite.

    The command names one file the head adds. The base arm would otherwise be
    started with no test target at all, which runs the whole suite and measures
    something other than this delivery.
    """
    base, head = _trees(tmp_path)
    _write(head / "tests" / "test_added.py", "def test_added():\n    assert True\n")
    runner = _RecordingRunner()

    measured = landing_measure.armed_observations(
        command=f"{sys.executable} -m pytest -q tests/test_added.py",
        tree=head,
        base_tree=base,
        base_sha="base",
        head_sha="head",
        logs_dir=tmp_path / "logs",
        test_files=["tests/test_added.py"],
        run=runner,
        timeout=180,
        config={},
    )

    assert "unreadable" not in measured, measured
    assert measured["baseline_suite"] == "none", measured["baseline_suite"]
    assert _named(measured["after_suite"]) == ["tests/test_added.py"]
    assert len(runner.calls) == 1, runner.calls
    assert "tests/test_added.py" in runner.calls[0][0], runner.calls


def test_a_head_arm_whose_every_named_file_is_gone_is_an_empty_arm(
    tmp_path: Path,
) -> None:
    """A file the head drops runs in neither arm, and neither arm runs bare.

    The command names one file the head deletes. With it gone the head arm has
    no target, and starting it would run the whole suite instead of recording
    that the pair measured nothing here.
    """
    base, head = _trees(tmp_path)
    _write(base / "tests" / "test_gone.py", "def test_gone():\n    assert True\n")
    runner = _RecordingRunner()

    measured = landing_measure.armed_observations(
        command=f"{sys.executable} -m pytest -q tests/test_gone.py",
        tree=head,
        base_tree=base,
        base_sha="base",
        head_sha="head",
        logs_dir=tmp_path / "logs",
        test_files=["tests/test_gone.py"],
        run=runner,
        timeout=180,
        config={},
    )

    assert "unreadable" not in measured, measured
    assert measured["baseline_suite"] == "none", measured["baseline_suite"]
    assert _named(measured["after_suite"]) == []
    assert measured["after_suite"].get("left_out") == ["tests/test_gone.py"]
    assert runner.calls == [], runner.calls


def test_the_landing_pass_does_not_start_a_base_arm_with_no_target(
    tmp_path: Path,
) -> None:
    """The landing pass's base arm, with no file its tree holds, is left empty.

    Starting it would run the whole suite in the base tree, which measures
    something other than this delivery.
    """
    runner = _RecordingRunner()
    base, head = _trees(tmp_path)
    _write(head / "tests" / "test_added.py", "def test_added():\n    assert True\n")

    measured = landing_measure.measure_run(
        command=f"{sys.executable} -m pytest -q tests/test_added.py",
        tree=head,
        base_sha="base",
        head_sha="head",
        base_tree=base,
        logs_dir=tmp_path / "logs",
        test_files=["tests/test_added.py"],
        run=runner,
        timeout=180,
        changed=[],
        config={},
    )

    assert measured.unreadable == ""
    assert measured.suite["base"]["file_count"] == 0, measured.suite["base"]
    assert measured.suite["left_out"] == {"tests/test_added.py": ["base"]}
    bare = [
        call
        for call in runner.calls
        if not any(word.startswith("tests/") for word in call[0])
    ]
    assert bare == [], bare
    assert len(runner.calls) == 1, runner.calls
    assert "tests/test_added.py" in runner.calls[0][0], runner.calls


def test_the_landing_pass_does_not_start_a_head_arm_with_no_target(
    tmp_path: Path,
) -> None:
    """A file the head drops leaves the landing pass no target in either arm."""
    runner = _RecordingRunner()
    base, head = _trees(tmp_path)
    _write(base / "tests" / "test_gone.py", "def test_gone():\n    assert True\n")

    measured = landing_measure.measure_run(
        command=f"{sys.executable} -m pytest -q tests/test_gone.py",
        tree=head,
        base_sha="base",
        head_sha="head",
        base_tree=base,
        logs_dir=tmp_path / "logs",
        test_files=["tests/test_gone.py"],
        run=runner,
        timeout=180,
        changed=[],
        config={},
    )

    assert measured.unreadable == ""
    assert measured.suite["base"]["file_count"] == 0, measured.suite["base"]
    assert measured.suite["head"]["file_count"] == 0, measured.suite["head"]
    assert measured.suite["left_out"] == {"tests/test_gone.py": ["head"]}
    assert runner.calls == [], runner.calls
