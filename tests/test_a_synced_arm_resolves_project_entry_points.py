"""Archived projects expose their own entry points without running a backend.

The scheduler boundary is captured, then its actual environment step runs on
an archive without git metadata. Both routes use real offline uv syncs with a
local wheel and an empty cache; neither can obtain the project's build backend.
"""

from __future__ import annotations

import io
import shlex
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from reckon.crew import landing_measure

TEST_FILE = "tests/test_bundle.py"
MANIFEST = """[project]
name = "arm-fixture"
dynamic = ["version"]
requires-python = ">=3.12"
dependencies = ["arm-dependency==1.0"]

[project.entry-points."arm.bundles"]
fixture = "arm_fixture:bundle"

[project.scripts]
arm-fixture = "arm_fixture:bundle"

[project.gui-scripts]
arm-fixture-gui = "arm_fixture:bundle"

[build-system]
requires = ["hatchling", "hatch-vcs"]
build-backend = "hatchling.build"

[tool.hatch.version]
source = "vcs"

[tool.uv]
no-index = true
find-links = ["wheels"]
"""
LOCK = """version = 1
revision = 3
requires-python = ">=3.12"

[[package]]
name = "arm-dependency"
version = "1.0"
source = {registry = "wheels"}
wheels = [{path = "arm_dependency-1.0-py3-none-any.whl"}]

[[package]]
name = "arm-fixture"
version = "0.1.0"
source = {editable = "."}
dependencies = [{name = "arm-dependency"}]

[package.metadata]
requires-dist = [{name = "arm-dependency", specifier = "==1.0"}]
"""
SUBJECT = """from importlib.metadata import entry_points
from pathlib import Path
import arm_dependency


def test_bundle():
    tree = Path.cwd().resolve()
    assert not (tree / ".git").exists()
    assert arm_dependency.PRESENT
    entries = entry_points(group="arm.bundles", name="fixture")
    assert len(entries) == 1, "project entry point is absent"
    bundle = next(iter(entries)).load()
    assert bundle() == tree / "src" / "arm_fixture" / "__init__.py"
    assert next(iter(entry_points(group="console_scripts", name="arm-fixture"))).load() is bundle
    assert next(iter(entry_points(group="gui_scripts", name="arm-fixture-gui"))).load() is bundle


if __name__ == "__main__":
    test_bundle()
    print("1 passed")
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "pyproject.toml").write_text(MANIFEST)
    (repo / "uv.lock").write_text(LOCK)
    (repo / "src" / "arm_fixture").mkdir(parents=True)
    (repo / "src" / "arm_fixture" / "__init__.py").write_text(
        "from pathlib import Path\n\ndef bundle():\n    return Path(__file__).resolve()\n"
    )
    (repo / "tests").mkdir()
    (repo / TEST_FILE).write_text(SUBJECT)
    wheels = repo / "wheels"
    wheels.mkdir()
    metadata = "arm_dependency-1.0.dist-info"
    with zipfile.ZipFile(wheels / "arm_dependency-1.0-py3-none-any.whl", "w") as wheel:
        wheel.writestr("arm_dependency.py", "PRESENT = True\n")
        wheel.writestr(
            f"{metadata}/METADATA",
            "Metadata-Version: 2.1\nName: arm-dependency\nVersion: 1.0\n",
        )
        wheel.writestr(
            f"{metadata}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        wheel.writestr(f"{metadata}/RECORD", "")
    _git(repo, "add", "pyproject.toml", "uv.lock", "src", "tests", "wheels")
    _git(
        repo,
        "commit",
        "-qm",
        "test: record entry point fixture\n\nArchive the manifest and its local dependency.",
    )
    revision = _git(repo, "rev-parse", "HEAD")
    primary = repo / ".venv"
    # Only metadata is needed for the coverage comparison. Syncs cannot use
    # this directory as an interpreter or obtain an entry point from it.
    site = (
        primary
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    (site / "arm_fixture-0.1.0.dist-info").mkdir(parents=True)
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "empty-cache"))
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    return repo, revision, primary


def _archive(repo: Path, revision: str, tree: Path) -> None:
    tree.mkdir(parents=True)
    archive = subprocess.check_output(["git", "-C", str(repo), "archive", revision])
    with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
        stream.extractall(tree, filter="data")
    assert not (tree / ".git").exists()


def _partition_environment(
    repo: Path, revision: str, tmp_path: Path, monkeypatch
) -> str:
    scripts = []

    def submission(**options):
        scripts.append(options["script"])
        # Capture below script generation; no scheduler service is needed to
        # execute the very same archive and environment step in this test.
        return "all_debug", ["captured"], {}

    monkeypatch.setattr(landing_measure, "partition_submission", submission)

    def runner(argv, **options):
        return subprocess.CompletedProcess(argv, 0, "", "")

    run = landing_measure._partition_runner(
        runner,
        repo=repo,
        base_tree=tmp_path / "base",
        base_sha=revision,
        head_sha=revision,
        partition="all_debug",
        long_partition="rigel",
        test_files=(),
    )
    run(
        [".venv/bin/python", TEST_FILE],
        cwd=str(tmp_path / "head"),
        timeout=30,
        arm_log_path=str(tmp_path / "captured.log"),
        arm_environment={},
    )
    script = scripts[0]
    start = script.index("printf '# environment:")
    return script[start : script.index('\ncd "$scratch/tree"', start)]


@pytest.mark.parametrize("route", ["in_process", "partitioned"])
def test_a_synced_archive_resolves_its_own_entry_points(
    project, tmp_path, monkeypatch, route
):
    repo, revision, _ = project
    scratch = tmp_path / "scratch"
    tree = scratch / "tree"
    _archive(repo, revision, tree)
    log = tmp_path / f"arm-{route}.log"
    command = [".venv/bin/python", TEST_FILE]
    if route == "in_process":
        (tree / ".venv").symlink_to(project[2])
        prepared = landing_measure.prepare_measured_tree(repo, tree)
        assert prepared.built
        try:
            arm = landing_measure._arm(
                command,
                tree,
                log,
                subprocess.run,
                revision=revision,
                environment=prepared.overrides(),
            )
            output = log.read_text()
            assert arm.exit_status == 0, output
            assert "# environment: synced\n" in output
        finally:
            prepared.release()
        assert (tree / ".venv").is_symlink()
        assert not list(tree.glob(".venv/lib/python*/site-packages/*arm*.pth"))
    else:
        environment = _partition_environment(repo, revision, tmp_path, monkeypatch)
        script = (
            'set -euo pipefail\ntrap \'printf "EXIT=%s\\n" "$?"\' EXIT\n'
            f"printf '# revision: %s\\n# tree: %s\\n' {shlex.quote(revision)} {shlex.quote(str(tree))}\n"
            f"scratch={shlex.quote(str(scratch))}\n{environment}\n"
            'cd "$scratch/tree"\nexport PYTHONPATH="$scratch/tree/src:$scratch/tree"\n'
            f"printf '# command: %s\\n' {shlex.quote(shlex.join(command))}\n"
            f"{shlex.join(command)}\n"
        )
        with log.open("w") as stream:
            finished = subprocess.run(
                ["bash", "-c", script],
                stdout=stream,
                stderr=subprocess.STDOUT,
                check=False,
            )
        output = log.read_text()
        assert "# environment: synced\n" in output
        assert "# command:" in output, output
        assert finished.returncode == 0, output
    assert "1 passed" in output, output


@pytest.mark.parametrize("route", ["in_process", "partitioned"])
def test_an_archive_covered_by_the_primary_environment_keeps_it(
    project, tmp_path, monkeypatch, route
):
    repo, revision, primary = project
    site = next(primary.glob("lib/python*/site-packages"))
    (site / "arm_dependency-1.0.dist-info").mkdir()
    tree = tmp_path / "scratch" / "tree"
    _archive(repo, revision, tree)
    if route == "in_process":
        landing_measure._link_environment(repo, tree)
        assert (tree / ".venv").resolve() == primary
        arm = landing_measure._arm(
            [sys.executable, "-c", "print('1 passed')"],
            tree,
            tmp_path / "arm-primary-in_process.log",
            subprocess.run,
            revision=revision,
        )
        assert arm.exit_status == 0
        assert "# environment: primary\n" in Path(arm.log_path).read_text()
    else:
        step = _partition_environment(repo, revision, tmp_path, monkeypatch)
        assert "# environment: primary" in step
        assert "uv sync" not in step
        finished = subprocess.run(
            ["bash", "-c", f"scratch={shlex.quote(str(tree.parent))}\n{step}"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "# environment: primary\n" in finished.stdout
        assert (tree / ".venv").resolve() == primary
