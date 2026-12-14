"""A test-id-qualified target is split by revision by the file it names.

An armed command may name a test file with a test id, as in
``tests/test_added.py::test_one``. The whole token does not end in ``.py``, so
the classification that reads a suite command did not see a test file in it:
the target stayed a plain word in both arms and a base arm naming a file its
revision does not carry stopped pytest on the unmatched path with exit 4. The
landing read that as an unreadable arm and refused the run as missing suite
evidence.

These cases build a temporary repository whose head adds one test file, then
measure the pair the way the landing pass does and read what each arm ran.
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
        "from module import VALUE\n\n\ndef test_one():\n    assert VALUE == 2\n",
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


def _qualified() -> str:
    return "tests/test_added.py::test_one"


def _command() -> str:
    return (
        f"{sys.executable} -m pytest -p no:cacheprovider -q "
        f"tests/test_first.py tests/test_second.py {_qualified()}"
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
    """The test targets one arm's recorded command names."""
    command = observation["command"]
    words = command if isinstance(command, list) else shlex.split(command)
    return [word for word in words if word.startswith("tests/")]


def test_the_command_names_a_qualified_target_by_the_file_it_qualifies() -> None:
    named = landing_measure.command_test_files(
        f"pytest tests/test_first.py tests/test_second.py {_qualified()}"
    )

    assert _qualified() in named, named
    # A module pytest does not collect stays out even when it carries an id.
    assert (
        landing_measure.command_test_files("pytest tests/helper.py::test_one")
        == []
    )


def test_the_landing_pass_judges_the_qualified_target_by_its_file(
    tmp_path: Path,
) -> None:
    """The base arm leaves the qualified target out and reaches a summary.

    The command names the added file by a test id beside two files both
    revisions carry, and the run declares only one of those two. The base
    revision holds no file for the qualified target, so the base arm runs the
    two existing files and the target is named left out of it; the head arm
    runs all three.
    """
    measured = _landing_pass(tmp_path, ["tests/test_first.py"])

    assert measured.unreadable == ""
    base = measured.suite["base"]
    head = measured.suite["head"]
    assert base["exit_status"] in (0, 1), base
    assert base["file_count"] == 2, base
    assert base["failure_ids"] == [], base
    assert head["file_count"] == 3, head
    assert head["failure_ids"] == [], head
    assert measured.suite["left_out"] == {_qualified(): ["base"]}
    assert _named(base) == ["tests/test_first.py", "tests/test_second.py"], base
    assert _named(head) == [
        "tests/test_first.py",
        "tests/test_second.py",
        _qualified(),
    ], head
    base_log = Path(base["log_path"]).read_text(encoding="utf-8")
    assert "2 passed" in base_log, base_log
    head_log = Path(head["log_path"]).read_text(encoding="utf-8")
    assert "3 passed" in head_log, head_log