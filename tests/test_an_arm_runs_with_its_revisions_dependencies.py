"""A landing arm runs in an environment holding its revision's dependencies.

A landing arm used to run every revision in the primary checkout's
environment. That is right for a delivery that only changes source: the
environment already holds everything the revision declares. It is wrong for a
delivery that adds a workspace package through ``pyproject.toml`` and
``uv.lock``, because the arm's new test imports a package the shared
environment does not hold, and the arm fails for want of an install rather than
for a defect in the code.

The cases here are the deliverable's own. A measurement whose head adds a
workspace package runs its head arm in an environment holding that package and
lands when it adds no failure; the base arm of the same measurement runs in the
primary environment; a base arm whose revision declares a subset of the primary
environment's dependencies runs there and builds nothing; the environment a
head arm needs is built inside that arm's own tree and is gone once the
measurement ends; and a measurement whose dependency pins are unchanged builds
no environment at all.

The runner is a stand-in for the project's tooling: ``uv sync`` creates an
environment inside the tree it is asked about, and the armed command passes or
fails by whether that environment can supply the package its test imports.
"""

from __future__ import annotations

import shlex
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
dependencies = ["pytest"]

[tool.uv]
sources = {pytest = {workspace = true}}
"""
HEAD_PYPROJECT = """\
[project]
name = "fixture"
version = "0.1.0"
dependencies = ["pytest"]

[tool.uv]
sources = {pytest = {workspace = true}}

[tool.uv.workspace]
members = ["packages/one_ids"]
"""
MEMBER_PYPROJECT = """\
[project]
name = "nova-one-ids"
version = "0.1.0"
"""
BASE_TEST = "def test_subject():\n    assert True\n"
HEAD_TEST = "import nova_one_ids\n\n\ndef test_subject():\n    assert nova_one_ids\n"
PRIMARY_PACKAGES = ("fixture", "pytest")
ADDED_PACKAGE = "nova-one-ids"


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _site(environment: Path) -> Path | None:
    matches = list(environment.glob("lib/python*/site-packages"))
    return matches[0] if matches else None


def _declared(tree: Path) -> set[str]:
    """The normalised names the fixture's own manifests declare."""
    root = tomllib.loads((tree / "pyproject.toml").read_text(encoding="utf-8"))
    names = {root["project"]["name"], *root["project"].get("dependencies", ())}
    names = {name.split()[0] for name in names}
    workspace = root.get("tool", {}).get("uv", {}).get("workspace", {})
    for member in workspace.get("members", ()):
        manifest = tree / member / "pyproject.toml"
        if manifest.is_file():
            member_data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            names.add(member_data["project"]["name"])
    return {name.replace("_", "-").lower() for name in names}


def _primary_environment(repo: Path) -> Path:
    site = repo / ".venv" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    for name in PRIMARY_PACKAGES:
        (site / f"{name}-0.1.0.dist-info").mkdir()
    return repo / ".venv"


def _build_repository(
    tmp_path: Path,
    monkeypatch,
    *,
    add_package: bool,
    head_pyproject: str = HEAD_PYPROJECT,
) -> dict:
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    (repo / "pyproject.toml").write_text(BASE_PYPROJECT, encoding="utf-8")
    (repo / "uv.lock").write_text("# lock\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_subject.py").write_text(BASE_TEST, encoding="utf-8")
    _git(repo, "add", "pyproject.toml", "uv.lock", TEST_FILE)
    _git(repo, "commit", "-qm", "test: prepare base\n\nRecord fixture inputs.")
    base = _git(repo, "rev-parse", "HEAD")

    (repo / "tests" / "test_subject.py").write_text(HEAD_TEST, encoding="utf-8")
    _git(repo, "add", TEST_FILE)
    if add_package:
        (repo / "packages" / "one_ids").mkdir(parents=True)
        (repo / "packages" / "one_ids" / "pyproject.toml").write_text(
            MEMBER_PYPROJECT, encoding="utf-8"
        )
        (repo / "pyproject.toml").write_text(head_pyproject, encoding="utf-8")
        _git(
            repo,
            "add",
            "pyproject.toml",
            "packages/one_ids/pyproject.toml",
        )
    _git(repo, "commit", "-qm", "test: prepare head\n\nRecord delivered input.")
    head = _git(repo, "rev-parse", "HEAD")
    primary = _primary_environment(repo)
    return {
        "repo": repo,
        "base": base,
        "head": head,
        "primary": primary,
        "workspace": tmp_path / "workspace",
    }


@pytest.fixture()
def adding_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    return _build_repository(tmp_path, monkeypatch, add_package=True)


@pytest.fixture()
def sibling_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A head that adds a package to a workspace naming a sibling checkout."""
    return _build_repository(
        tmp_path,
        monkeypatch,
        add_package=True,
        head_pyproject=HEAD_PYPROJECT.replace(
            "sources = {pytest = {workspace = true}}",
            'sources = {pytest = {workspace = true}, sibling = {path = "../sibling"}}',
        ),
    )


@pytest.fixture()
def unchanged_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    return _build_repository(tmp_path, monkeypatch, add_package=False)


class Recorder:
    """A stand-in for the measurement's subprocess runner."""

    def __init__(self) -> None:
        self.syncs: list[dict] = []
        self.arms: list[dict] = []

    def __call__(self, argv, **options):
        if Path(argv[0]).name == "uv":
            return self._sync(argv, options)
        return self._arm(argv, options)

    def _sync(self, argv, options):
        tree = Path(options["cwd"])
        target = Path(options["env"]["UV_PROJECT_ENVIRONMENT"])
        self.syncs.append({"cwd": str(tree), "target": str(target), "argv": list(argv)})
        site = target / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True, exist_ok=True)
        for name in _declared(tree):
            (site / f"{name}-0.1.0.dist-info").mkdir(exist_ok=True)
        (target / "synced-by-arm").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    def _arm(self, argv, options):
        tree = Path(options["cwd"])
        environment = (tree / ".venv").resolve()
        site = _site(environment)
        holds = site is not None and any(
            entry.name.replace("_", "-").startswith(ADDED_PACKAGE)
            for entry in site.iterdir()
        )
        imports = (tree / TEST_FILE).is_file() and "nova_one_ids" in (
            tree / TEST_FILE
        ).read_text(encoding="utf-8")
        self.arms.append(
            {
                "tree": str(tree),
                "environment": str(environment),
                "holds_added_package": holds,
                "argv": list(argv),
            }
        )
        if imports and not holds:
            output = f"FAILED {TEST_FILE}::test_subject\n1 failed\n"
            return subprocess.CompletedProcess(list(argv), 1, output, "")
        return subprocess.CompletedProcess(list(argv), 0, "1 passed\n", "")


def _measure(delivery: dict, tmp_path: Path):
    repo = delivery["repo"]
    recorder = Recorder()
    with landing_measure.base_checkout(repo, delivery["base"]) as base_tree:
        measured = landing_measure.measure_run(
            command="PYTHONPATH=. .venv/bin/python -m pytest -q tests/test_subject.py",
            tree=delivery["head_tree"],
            base_sha=delivery["base"],
            head_sha=delivery["head"],
            base_tree=base_tree,
            logs_dir=tmp_path / "logs",
            test_files=[TEST_FILE],
            project="fixture",
            changed=[],
            config={"landing": {}},
            run=recorder,
            timeout=60,
        )
        base_tree_path = base_tree
    return measured, recorder, base_tree_path


def _head_worktree(delivery: dict, tmp_path: Path) -> None:
    head_tree = tmp_path / "head-worktree"
    _git(
        delivery["repo"],
        "worktree",
        "add",
        "--detach",
        str(head_tree),
        delivery["head"],
    )
    (head_tree / ".venv").symlink_to(delivery["primary"])
    delivery["head_tree"] = head_tree


def _arm_for(recorder: Recorder, tree: Path) -> dict:
    matches = [arm for arm in recorder.arms if Path(arm["tree"]) == tree]
    assert matches, f"no arm ran in {tree}"
    return matches[0]


def test_a_head_that_adds_a_package_runs_in_an_environment_that_holds_it(
    adding_delivery, tmp_path
):
    """The head arm imports the package its delivery added."""
    _head_worktree(adding_delivery, tmp_path)
    measured, recorder, _ = _measure(adding_delivery, tmp_path)

    assert measured.unreadable == ""
    assert measured.real == ()
    head = _arm_for(recorder, adding_delivery["head_tree"])
    assert head["holds_added_package"]
    assert Path(head["environment"]) == adding_delivery["head_tree"] / ".venv"
    assert Path(head["environment"]) != adding_delivery["primary"].resolve()


def test_the_base_arm_of_that_measurement_runs_in_the_primary_environment(
    adding_delivery, tmp_path
):
    """The base revision declares nothing the primary environment lacks."""
    _head_worktree(adding_delivery, tmp_path)
    _, recorder, base_tree = _measure(adding_delivery, tmp_path)

    base = _arm_for(recorder, base_tree)
    assert Path(base["environment"]) == adding_delivery["primary"].resolve()


def test_a_base_arm_declaring_a_subset_builds_no_environment(adding_delivery, tmp_path):
    """A subset declaration is measured in the shared environment, unbuilt."""
    _head_worktree(adding_delivery, tmp_path)
    _, recorder, base_tree = _measure(adding_delivery, tmp_path)

    assert [sync for sync in recorder.syncs if Path(sync["cwd"]) == base_tree] == []


def test_the_synced_environment_ends_with_the_measurement(adding_delivery, tmp_path):
    """The environment is built inside the arm's tree and is gone afterwards."""
    _head_worktree(adding_delivery, tmp_path)
    head_tree = adding_delivery["head_tree"]
    _, recorder, _ = _measure(adding_delivery, tmp_path)

    synced = [sync for sync in recorder.syncs if Path(sync["cwd"]) == head_tree]
    assert synced, "the head arm's environment was never built"
    built = Path(synced[0]["target"])
    assert built.parent == head_tree
    assert not (built / "synced-by-arm").exists()

    link = head_tree / ".venv"
    assert link.is_symlink()
    assert link.resolve() == adding_delivery["primary"].resolve()


def test_unchanged_pins_build_no_environment(unchanged_pins, tmp_path):
    """A delivery that changes no dependency needs no environment built."""
    _head_worktree(unchanged_pins, tmp_path)
    measured, recorder, _ = _measure(unchanged_pins, tmp_path)

    assert measured.unreadable == ""
    assert recorder.syncs == []


def test_the_synced_environment_is_not_left_in_the_primary_checkout(
    adding_delivery, tmp_path
):
    """Nothing the measurement builds lands in the shared environment."""
    _head_worktree(adding_delivery, tmp_path)
    primary = adding_delivery["primary"]
    before = set(primary.rglob("*"))
    _measure(adding_delivery, tmp_path)
    after = set(primary.rglob("*"))

    assert after == before


class SchedulerRecorder:
    """A stand-in for the batch scheduler a partitioned arm is submitted to."""

    def __init__(self, base: str, head: str) -> None:
        self.base = base
        self.head = head
        self.scripts: list[str] = []

    def __call__(self, argv, **options):
        script = argv[argv.index("--wrap") + 1]
        self.scripts.append(script)
        tokens = shlex.split(script)
        log = Path(tokens[-2])
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("1 passed\nEXIT=0\n", encoding="utf-8")
        return subprocess.CompletedProcess(list(argv), 0, "1 passed\n", "")

    def script_for(self, revision: str) -> str:
        matches = [item for item in self.scripts if f"archive {revision} " in item]
        assert matches, f"no arm was submitted for {revision}"
        return matches[0]


def _measure_partitioned(delivery: dict, tmp_path: Path):
    repo = delivery["repo"]
    recorder = SchedulerRecorder(delivery["base"], delivery["head"])
    measured = landing_measure.measure_run(
        command="PYTHONPATH=. .venv/bin/python -m pytest -q tests/test_subject.py",
        tree=tmp_path / "head-arm",
        base_sha=delivery["base"],
        head_sha=delivery["head"],
        base_tree=tmp_path / "base-arm",
        logs_dir=tmp_path / "logs",
        test_files=[TEST_FILE],
        project="fixture",
        changed=[],
        config={"landing": {"measure_partition": "all_debug"}},
        repo=repo,
        run=recorder,
        timeout=60,
    )
    return measured, recorder


def test_a_partitioned_head_arm_syncs_its_own_environment(adding_delivery, tmp_path):
    """The head arm's job builds the environment its revision declares."""
    measured, recorder = _measure_partitioned(adding_delivery, tmp_path)

    assert measured.unreadable == ""
    head_script = recorder.script_for(adding_delivery["head"])
    assert "# environment: synced" in head_script
    assert "uv sync" in head_script
    base_script = recorder.script_for(adding_delivery["base"])
    assert "# environment: primary" in base_script
    assert "uv sync" not in base_script


def test_a_partitioned_measurement_with_unchanged_pins_builds_nothing(
    unchanged_pins, tmp_path
):
    """No arm of an unchanged-pin measurement syncs an environment."""
    _, recorder = _measure_partitioned(unchanged_pins, tmp_path)

    assert recorder.scripts
    assert all("uv sync" not in script for script in recorder.scripts)
    assert all("# environment: primary" in script for script in recorder.scripts)


def test_a_partitioned_arm_naming_a_sibling_source_links_the_primary(
    sibling_delivery, tmp_path
):
    """A node-local tree has no siblings, so a sync there cannot resolve one.

    The head declares a package the primary environment lacks, which alone
    would sync, but its manifest names ``../sibling``: the arm links the primary
    environment and its log header names the source instead of failing setup.
    """
    measured, recorder = _measure_partitioned(sibling_delivery, tmp_path)

    assert measured.unreadable == ""
    head_script = recorder.script_for(sibling_delivery["head"])
    assert "uv sync" not in head_script
    assert (
        "# environment: primary (a sync cannot resolve the path source ../sibling"
        in head_script
    )


def test_a_tree_naming_a_missing_sibling_source_needs_no_sync(
    sibling_delivery, tmp_path
):
    """A local tree whose sibling source does not exist keeps the primary."""
    _head_worktree(sibling_delivery, tmp_path)
    tree = sibling_delivery["head_tree"]
    assert not (tree / "../sibling").exists()

    assert not landing_measure.needs_synced_environment(
        tree, sibling_delivery["primary"]
    )


def test_a_tree_whose_sibling_source_exists_still_syncs(sibling_delivery, tmp_path):
    """Where the sibling is present the sync can succeed, so it is still built."""
    _head_worktree(sibling_delivery, tmp_path)
    tree = sibling_delivery["head_tree"]
    (tree.parent / "sibling").mkdir(exist_ok=True)

    assert landing_measure.needs_synced_environment(tree, sibling_delivery["primary"])


def test_an_arm_sync_installs_dependencies_without_building_the_project(
    adding_delivery, tmp_path
):
    """An arm installs only what the revision declares, never the project itself.

    The tree is first on the arm's import path, so building the project needs
    only its build backend, which an offline cache need not hold: a project whose
    backend was never cached failed every arm in setup before its tests ran.
    """
    _head_worktree(adding_delivery, tmp_path)
    head_tree = adding_delivery["head_tree"]
    _, recorder, _ = _measure(adding_delivery, tmp_path)

    synced = [sync for sync in recorder.syncs if Path(sync["cwd"]) == head_tree]
    assert synced
    assert all("--no-install-project" in sync["argv"] for sync in synced)


def test_a_partitioned_arm_sync_does_not_build_the_project(adding_delivery, tmp_path):
    _, recorder = _measure_partitioned(adding_delivery, tmp_path)

    head_script = recorder.script_for(adding_delivery["head"])
    sync_lines = [line for line in head_script.splitlines() if "uv sync" in line]
    assert sync_lines
    assert all("--no-install-project" in line for line in sync_lines)
