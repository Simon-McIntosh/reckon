"""A landing arm resolves its revision's relative path sources.

A project that keeps sibling checkouts declares them in ``[tool.uv.sources]``
as paths relative to its own root. A landing arm that builds its own environment
does not sit beside its checkout — it sits under node-local scratch — so those
relative paths point at nothing there, and uv refuses with a bare
"Distribution not found" URL. The arm resolves each source to the project the
main checkout resolves it to, and a sync against a source that resolves nowhere
is refused naming the source and the path it looked for. A measured tree keeps
the primary environment instead when its source resolves nowhere, because a
sync there cannot succeed.

The runner is a stand-in for the project's tooling: it resolves a path source
the way uv does — relative to the manifest's own root, failing with uv's own
sentence when no project is at that path — and builds an environment inside the
tree it is asked about. Each case drives the measurement's own setup path, so
the resolution under test is the one a landing arm performs.
"""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest

from reckon.crew import landing_measure

TEST_FILE = "tests/test_subject.py"
BASE_PYPROJECT = """\
[project]
name = "fixture"
version = "0.1.0"
"""
HEAD_PYPROJECT = """\
[project]
name = "fixture"
version = "0.1.0"
dependencies = ["nova"]

[tool.uv.sources]
nova = { path = "../nova", editable = true }
"""
SIBLING_PYPROJECT = """\
[project]
name = "nova"
version = "0.1.0"
"""
TEST = "def test_subject():\n    assert True\n"


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _primary_environment(repo: Path) -> Path:
    """The checkout's shared environment, holding less than the revision declares."""
    site = repo / ".venv" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    (site / "fixture-0.1.0.dist-info").mkdir()
    return repo / ".venv"


def _build_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A checkout declaring a sibling path source the shared environment lacks."""
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    repository = tmp_path / "Code" / "fixture"
    sibling = tmp_path / "Code" / "nova"
    repository.mkdir(parents=True)
    sibling.mkdir()
    (sibling / "pyproject.toml").write_text(SIBLING_PYPROJECT, encoding="utf-8")
    _git(sibling, "init", "-q", "-b", "main")
    _git(sibling, "config", "user.email", "worker@example.invalid")
    _git(sibling, "config", "user.name", "Worker")
    _git(sibling, "add", "pyproject.toml")
    _git(sibling, "commit", "-qm", "test: prepare sibling\n\nRecord fixture input.")

    _git(repository, "init", "-q", "-b", "main")
    _git(repository, "config", "user.email", "worker@example.invalid")
    _git(repository, "config", "user.name", "Worker")
    (repository / "pyproject.toml").write_text(BASE_PYPROJECT, encoding="utf-8")
    (repository / "tests").mkdir()
    (repository / "tests" / "test_subject.py").write_text(TEST, encoding="utf-8")
    _git(repository, "add", "pyproject.toml", TEST_FILE)
    _git(repository, "commit", "-qm", "test: prepare base\n\nRecord fixture input.")
    base = _git(repository, "rev-parse", "HEAD")
    (repository / "tests" / "test_subject.py").write_text(
        TEST + "\n\ndef test_second():\n    assert True\n", encoding="utf-8"
    )
    (repository / "pyproject.toml").write_text(HEAD_PYPROJECT, encoding="utf-8")
    _git(repository, "add", "pyproject.toml", TEST_FILE)
    _git(repository, "commit", "-qm", "test: prepare head\n\nRecord delivered input.")
    head = _git(repository, "rev-parse", "HEAD")
    primary = _primary_environment(repository)
    return {
        "repo": repository,
        "sibling": sibling,
        "base": base,
        "head": head,
        "primary": primary,
        "logs": tmp_path / "logs",
        "head_tree": tmp_path / "head-worktree",
    }


@pytest.fixture()
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    return _build_repository(tmp_path, monkeypatch)


def _declared_sources(tree: Path) -> tuple[str, ...]:
    data = tomllib.loads((tree / "pyproject.toml").read_text(encoding="utf-8"))
    sources = data.get("tool", {}).get("uv", {}).get("sources", {})
    return tuple(
        entry["path"]
        for entry in sources.values()
        if isinstance(entry, dict) and "path" in entry
    )


class Recorder:
    """A stand-in for uv that resolves path sources the way uv does."""

    def __init__(self) -> None:
        self.syncs: list[dict] = []
        self.arms: list[dict] = []

    def __call__(self, argv, **options):
        if Path(argv[0]).name == "uv":
            return self._sync(argv, options)
        return self._arm(argv, options)

    def _sync(self, argv, options):
        tree = Path(options["cwd"])
        resolved: dict[str, str] = {}
        for relative in _declared_sources(tree):
            expected = (tree / relative).resolve()
            if not (expected / "pyproject.toml").is_file():
                return subprocess.CompletedProcess(
                    list(argv),
                    2,
                    "",
                    "error: Failed to determine installation plan\n"
                    f"  Caused by: Distribution not found at: file://{expected}\n",
                )
            resolved[relative] = str(expected)
        target = Path(options["env"]["UV_PROJECT_ENVIRONMENT"])
        site = target / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True, exist_ok=True)
        (site / "nova-0.1.0.dist-info").mkdir(exist_ok=True)
        (target / "synced-by-arm").write_text("", encoding="utf-8")
        self.syncs.append({"cwd": str(tree), "resolved": resolved})
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    def _arm(self, argv, options):
        tree = Path(options["cwd"])
        environment = (tree / ".venv").resolve()
        self.arms.append(
            {"tree": str(tree), "environment": str(environment), "argv": list(argv)}
        )
        if not environment.exists():
            return subprocess.CompletedProcess(list(argv), 1, "1 failed\n", "")
        return subprocess.CompletedProcess(list(argv), 0, "1 passed\n", "")


def _head_worktree(delivery: dict) -> None:
    head_tree = delivery["head_tree"]
    _git(
        delivery["repo"],
        "worktree",
        "add",
        "--detach",
        str(head_tree),
        delivery["head"],
    )
    (head_tree / ".venv").symlink_to(delivery["primary"])


def _measure(delivery: dict):
    repo = delivery["repo"]
    recorder = Recorder()
    with landing_measure.base_checkout(repo, delivery["base"]) as base_tree:
        measured = landing_measure.measure_run(
            command="PYTHONPATH=. .venv/bin/python -m pytest -q tests/test_subject.py",
            tree=delivery["head_tree"],
            base_sha=delivery["base"],
            head_sha=delivery["head"],
            base_tree=base_tree,
            logs_dir=delivery["logs"],
            test_files=[TEST_FILE],
            project="fixture",
            changed=[],
            config={"landing": {}},
            repo=repo,
            run=recorder,
            timeout=60,
        )
    return measured, recorder


def test_a_syncing_arm_resolves_its_relative_path_source(delivery, tmp_path):
    """The head arm's sync finds the sibling project and the arm's gate runs."""
    _head_worktree(delivery)
    measured, recorder = _measure(delivery)

    assert measured.unreadable == ""
    head_syncs = [
        sync for sync in recorder.syncs if Path(sync["cwd"]) == delivery["head_tree"]
    ]
    assert head_syncs, "the head tree never syncs its own environment"
    expected = str((delivery["repo"] / "../nova").resolve())
    assert all(sync["resolved"]["../nova"] == expected for sync in head_syncs)
    assert [arm for arm in recorder.arms if arm["tree"] == str(delivery["head_tree"])]


def test_a_missing_sibling_leaves_the_tree_on_the_primary_environment(
    delivery, tmp_path
):
    """A sync that cannot resolve its source is not attempted at all."""
    _head_worktree(delivery)
    delivery["sibling"].rename(tmp_path / "moved-away")

    measured, recorder = _measure(delivery)

    assert measured.unreadable == ""
    assert not [
        sync for sync in recorder.syncs if Path(sync["cwd"]) == delivery["head_tree"]
    ]
    assert [arm for arm in recorder.arms if arm["tree"] == str(delivery["head_tree"])]


def test_a_sync_with_a_missing_sibling_is_refused_in_the_arms_words(delivery, tmp_path):
    """A sync against an absent source refuses naming it, not with uv's URL."""
    _head_worktree(delivery)
    delivery["sibling"].rename(tmp_path / "moved-away")

    with pytest.raises(landing_measure.BaseCheckoutError) as refused:
        landing_measure.sync_environment(
            delivery["head_tree"], main_checkout=delivery["repo"]
        )

    message = str(refused.value)
    assert "'../nova'" in message
    assert str((delivery["repo"] / "../nova").resolve()) in message
    assert "Distribution not found" not in message


def test_the_links_are_released_with_the_environment(delivery, tmp_path):
    """A link this measurement created does not outlive its arms."""
    _head_worktree(delivery)
    link = delivery["head_tree"] / "../nova"
    _measure(delivery)

    assert not Path(link).is_symlink()
    assert delivery["sibling"].is_dir()
