"""A landing arm builds offline around an unfetchable dependency, or names it.

The landing measure builds each arm's environment with the network off, so an
arm installs exactly what the cache holds rather than whatever a registry
served that minute. Offline, a build fails when the cache lacks a dependency
the lock names, and that failure says nothing about the delivery. The cases
here pin the four outcomes that must stay distinct:

* a dependency the cache holds builds offline and the arm measures, with the
  pass count its run reported;
* a git revision the cache lacks is recorded as unmeasured, naming the
  dependency and the pin it asks for, and no test id is charged to the
  delivery;
* a registry package the cache lacks is recorded as unmeasured naming that
  package, never as the lock's git pin, because offline uv reports both with
  the same hint;
* a project with no git pin builds and measures as it did before.

A further set keeps the classification honest. A base tree whose revision pins
a dependency raises the one exception the landing records as unmeasured, a
build failure that names no dependency stays an unreadable check, and the
partitioned arm's log is classified the same way as the in-place build's
failure.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew import landing_measure, queue_landing

TEST_FILE = "tests/test_subject.py"
PINNED = "fidgit"
PIN_TAG = "v0.1.0"
BASE_TEST = "def test_subject():\n    assert True\n"
HEAD_TEST = "import random\n\n\ndef test_subject():\n    assert random is not None\n"


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _project_manifest(bare: Path | None) -> str:
    """A project manifest, optionally with one dependency pinned to a git tag."""
    text = """\
[project]
name = "specimen"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["pytest"]
"""
    if bare is not None:
        text += (
            "\n[tool.uv.sources]\n"
            f'{PINNED} = {{ git = "file://{bare}", tag = "{PIN_TAG}" }}\n'
        )
    return text


def _lock_text(bare: Path, revision: str) -> str:
    """The lock uv 0.11.7 writes for one dependency pinned to a git tag."""
    return f"""\
version = 1
revision = 3
requires-python = ">=3.12"

[[package]]
name = "specimen"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [
    {{ name = "{PINNED}" }},
]

[package.metadata]
requires-dist = [{{ name = "{PINNED}", git = "file://{bare}?tag={PIN_TAG}" }}]

[[package]]
name = "{PINNED}"
version = "0.1.0"
source = {{ git = "file://{bare}?tag={PIN_TAG}#{revision}" }}
"""


def _pinned_repository(tmp_path: Path) -> Path:
    """A bare repository holding one revision of the pinned package."""
    source = tmp_path / "pinned-source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname = "fidgit"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (source / "fidgit.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(source, "init", "-q")
    _git(source, "config", "user.email", "fixture@example.invalid")
    _git(source, "config", "user.name", "Fixture")
    _git(source, "add", "pyproject.toml", "fidgit.py")
    _git(source, "commit", "-qm", "test: the pinned package\n\nRecord the pin.")
    _git(source, "tag", PIN_TAG)
    bare = tmp_path / "pinned.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(source), str(bare)], check=True)
    return bare


def _primary_environment(repo: Path) -> Path:
    """A shared environment holding the project but not its pinned dependency."""
    site = repo / ".venv" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    (site / "specimen-0.1.0.dist-info").mkdir()
    (site / "pytest-8.0.0.dist-info").mkdir()
    return repo / ".venv"


def _build_repository(tmp_path: Path, *, pinned: bool) -> dict:
    """A repository whose head revision is what the landing measures.

    The base revision declares a subset of the shared environment's packages,
    so the base arm links it and builds nothing. The head is where a delivery
    adds the dependency pinned to a git revision.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    _git(repo, "config", "user.name", "Fixture")
    bare = _pinned_repository(tmp_path) if pinned else None
    (repo / "pyproject.toml").write_text(_project_manifest(None), encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_subject.py").write_text(BASE_TEST, encoding="utf-8")
    _git(repo, "add", "pyproject.toml", TEST_FILE)
    _git(repo, "commit", "-qm", "test: prepare base\n\nRecord fixture inputs.")
    base = _git(repo, "rev-parse", "HEAD")

    (repo / "tests" / "test_subject.py").write_text(HEAD_TEST, encoding="utf-8")
    (repo / "pyproject.toml").write_text(_project_manifest(bare), encoding="utf-8")
    _git(repo, "add", "pyproject.toml", TEST_FILE)
    if bare is not None:
        revision = _git(bare, "rev-parse", "HEAD")
        (repo / "uv.lock").write_text(_lock_text(bare, revision), encoding="utf-8")
        _git(repo, "add", "uv.lock")
    _git(repo, "commit", "-qm", "test: prepare head\n\nRecord delivered input.")
    head = _git(repo, "rev-parse", "HEAD")
    return {
        "repo": repo,
        "base": base,
        "head": head,
        "bare": bare,
        "primary": _primary_environment(repo),
    }


def _head_worktree(delivery: dict, tmp_path: Path) -> Path:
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
    return head_tree


def _pin_failure(delivery: dict) -> str:
    """The sentence uv prints when a pinned revision is not in the cache."""
    revision = _git(delivery["bare"], "rev-parse", "HEAD")
    return (
        "  Failed to download and build `fidgit @\n"
        f"  │ git+file://{delivery['bare']}@{revision}`\n"
        "  ├─▶ Git operation failed\n"
        f"  ├─▶ failed to fetch commit `{revision}`\n"
        "  ╰─▶ process didn't exit successfully: "
        f"`git fetch --force --update-head-ok 'file://{delivery['bare']}' "
        f"'+{revision}:refs/commit/{revision}'` (exit status: 128)\n"
    )


class Recorder:
    """A stand-in for the measurement's subprocess runner.

    A ``uv sync`` fails with uv's own git-pin sentence when the runner is told
    the cache does not hold the pin, so the classification reads the text uv
    actually prints. Every other command is the armed suite, which passes.
    """

    def __init__(self, *, cache_holds_pin: bool = True, pin_failure: str = "") -> None:
        self.cache_holds_pin = cache_holds_pin
        self.pin_failure = pin_failure
        self.syncs: list[dict] = []
        self.arms: list[dict] = []

    def __call__(self, argv, **options):
        if Path(str(argv[0])).name == "uv":
            return self._sync(argv, options)
        return self._arm(argv, options)

    def _sync(self, argv, options):
        tree = Path(options["cwd"])
        target = Path(options["env"]["UV_PROJECT_ENVIRONMENT"])
        self.syncs.append(
            {
                "cwd": str(tree),
                "target": str(target),
                "argv": list(argv),
                "environment": dict(options["env"]),
            }
        )
        if not self.cache_holds_pin:
            return subprocess.CompletedProcess(list(argv), 1, "", self.pin_failure)
        site = target / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True, exist_ok=True)
        for name in ("specimen", PINNED, "pytest"):
            (site / f"{name}-0.1.0.dist-info").mkdir(exist_ok=True)
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    def _arm(self, argv, options):
        tree = Path(options["cwd"])
        self.arms.append({"tree": str(tree), "argv": list(argv)})
        return subprocess.CompletedProcess(list(argv), 0, "1 passed\n", "")


def _measure(delivery: dict, head_tree: Path, tmp_path: Path, recorder: Recorder):
    with landing_measure.base_checkout(delivery["repo"], delivery["base"]) as base_tree:
        return landing_measure.measure_run(
            command="PYTHONPATH=. .venv/bin/python -m pytest -q tests/test_subject.py",
            tree=head_tree,
            base_sha=delivery["base"],
            head_sha=delivery["head"],
            base_tree=base_tree,
            logs_dir=tmp_path / "logs",
            test_files=[TEST_FILE],
            project="specimen",
            changed=[],
            config={"landing": {}},
            run=recorder,
            timeout=60,
        )


@pytest.fixture()
def pinned_delivery(tmp_path: Path) -> dict:
    return _build_repository(tmp_path, pinned=True)


@pytest.fixture()
def unpinned_delivery(tmp_path: Path) -> dict:
    return _build_repository(tmp_path, pinned=False)


def test_a_cached_pin_builds_offline_and_measures(
    pinned_delivery: dict, tmp_path: Path
) -> None:
    """The arm's environment is built with the network off and the suite runs."""
    head_tree = _head_worktree(pinned_delivery, tmp_path)
    recorder = Recorder(cache_holds_pin=True)

    measured = _measure(pinned_delivery, head_tree, tmp_path, recorder)

    assert measured.unmeasured == ""
    assert measured.unreadable == ""
    assert measured.real == ()
    assert measured.suite["head"]["exit_status"] == 0
    assert "1 passed" in Path(measured.suite["head"]["log_path"]).read_text()
    syncs = [sync for sync in recorder.syncs if Path(sync["cwd"]) == head_tree]
    assert syncs, "the head arm's environment was never built"
    assert syncs[0]["environment"]["UV_OFFLINE"] == "1", (
        "the build reached the network: the arm would install whatever the "
        "registry served instead of what the cache holds"
    )
    assert any(Path(arm["tree"]) == head_tree for arm in recorder.arms), (
        "the head arm never ran"
    )


def test_an_absent_pin_is_unmeasured_naming_the_dependency_and_its_pin(
    pinned_delivery: dict, tmp_path: Path
) -> None:
    """A cache miss on a lock pin is no verdict, and it names what was missing."""
    head_tree = _head_worktree(pinned_delivery, tmp_path)
    recorder = Recorder(
        cache_holds_pin=False, pin_failure=_pin_failure(pinned_delivery)
    )

    measured = _measure(pinned_delivery, head_tree, tmp_path, recorder)

    assert measured.unmeasured, "a cache miss on a lock pin took a verdict"
    assert PINNED in measured.unmeasured
    assert PIN_TAG in measured.unmeasured
    assert measured.unreadable == ""
    assert measured.real == ()
    assert recorder.arms == [], "an arm ran though its environment was never built"
    guard = queue_landing._measure_guard(measured)
    assert guard.startswith("landing measure unmeasured: "), (
        f"the refusal read as a failed gate: {guard}"
    )
    assert PINNED in guard and PIN_TAG in guard
    assert queue_landing._is_environmental(guard), (
        "a cache miss on a lock pin is retried once the cache can serve it, "
        "not held against the delivery"
    )


def test_a_base_tree_pinned_to_an_absent_revision_raises_the_unmeasured_case(
    pinned_delivery: dict, tmp_path: Path
) -> None:
    """The base tree's own build raises the exception the landing records."""
    base_tree = tmp_path / "base-tree"
    _git(
        pinned_delivery["repo"],
        "worktree",
        "add",
        "--detach",
        str(base_tree),
        pinned_delivery["head"],
    )
    recorder = Recorder(
        cache_holds_pin=False, pin_failure=_pin_failure(pinned_delivery)
    )

    with pytest.raises(landing_measure.OfflineDependencyUnavailableError) as raised:
        landing_measure._link_environment(
            pinned_delivery["repo"], base_tree, runner=recorder
        )

    assert PINNED in str(raised.value)
    assert PIN_TAG in str(raised.value)
    assert isinstance(raised.value, landing_measure.BaseCheckoutError)


def test_a_project_with_no_git_pin_builds_as_before(
    unpinned_delivery: dict, tmp_path: Path
) -> None:
    """An unpinned project still links its environment and measures."""
    head_tree = _head_worktree(unpinned_delivery, tmp_path)
    recorder = Recorder(cache_holds_pin=True)

    measured = _measure(unpinned_delivery, head_tree, tmp_path, recorder)

    assert measured.unmeasured == ""
    assert measured.unreadable == ""
    assert measured.suite["head"]["exit_status"] == 0
    assert landing_measure.git_pins(head_tree) == ()


def test_the_pin_named_is_the_one_the_build_reported(tmp_path: Path) -> None:
    """A lock with two git pins names only the one the build could not fetch."""
    tree = tmp_path / "two-pins"
    tree.mkdir()
    (tree / "uv.lock").write_text(
        """\
version = 1

[[package]]
name = "specimen"
version = "0.1.0"
source = { virtual = "." }

[[package]]
name = "held"
version = "0.1.0"
source = { git = "https://example.invalid/held?tag=v1.0.0#1111111111111111111111111111111111111111" }

[[package]]
name = "missing"
version = "0.2.0"
source = { git = "https://example.invalid/missing?tag=v2.0.0#2222222222222222222222222222222222222222" }
""",
        encoding="utf-8",
    )
    detail = (
        "  Failed to download and build `missing @\n"
        "  │ git+https://example.invalid/missing@2222222222222222222222222222222222222222`\n"
        "  ├─▶ Git operation failed\n"
    )

    reason = landing_measure.unavailable_offline_dependency(detail, tree)

    assert "`missing`" in reason
    assert "v2.0.0" in reason
    assert "`held`" not in reason, "the build named one pin and the lock holds two"


def test_a_build_failure_that_names_no_git_source_stays_unreadable(
    unpinned_delivery: dict, tmp_path: Path
) -> None:
    """A defective build is the arm's own error, not a missing cache entry."""
    tree = tmp_path / "broken"
    tree.mkdir()
    (tree / "uv.lock").write_text("# lock\n", encoding="utf-8")
    recorder = Recorder(
        cache_holds_pin=False,
        pin_failure="error: failed to build the project: a compiler is missing\n",
    )

    with pytest.raises(landing_measure.BaseCheckoutError) as raised:
        landing_measure.sync_environment(tree, runner=recorder)

    assert not isinstance(
        raised.value, landing_measure.OfflineDependencyUnavailableError
    )
    assert "a compiler is missing" in str(raised.value)


#: What uv 0.11.7 prints offline for a registry package the cache does not hold.
#: It carries the same "network was disabled" hint as a missing git revision,
#: which is why the classification may not read that hint alone.
_REGISTRY_CACHE_MISS = """\
  No solution found when resolving dependencies:
  ╰─▶ Because packaging was not found in the cache and your project depends
      on packaging==24.2, we can conclude that your project's requirements
      are unsatisfiable.

      hint: Packages were unavailable because the network was disabled. When
      the network is disabled, registry packages may only be read from the
      cache.
"""

_ONE_PIN_LOCK = """\
version = 1

[[package]]
name = "specimen"
version = "0.1.0"
source = { virtual = "." }

[[package]]
name = "fidgit"
version = "0.1.0"
source = { git = "https://example.invalid/fidgit?tag=v0.1.0#1111111111111111111111111111111111111111" }
"""


def test_an_uncached_registry_package_is_not_reported_as_the_lock_pin(
    tmp_path: Path,
) -> None:
    """The same offline hint reaches two causes, and only one is the git pin."""
    tree = tmp_path / "registry-miss"
    tree.mkdir()
    (tree / "uv.lock").write_text(_ONE_PIN_LOCK, encoding="utf-8")

    reason = landing_measure.unavailable_offline_dependency(_REGISTRY_CACHE_MISS, tree)

    assert "packaging" in reason
    assert "fidgit" not in reason, (
        "an uncached registry wheel was reported as the lock's git pin"
    )
    assert PIN_TAG not in reason


def test_an_uncached_registry_package_is_unmeasured_naming_that_package(
    tmp_path: Path,
) -> None:
    """A registry miss takes no verdict either, but it names the right package."""
    tree = tmp_path / "registry-miss"
    tree.mkdir()
    (tree / "uv.lock").write_text(_ONE_PIN_LOCK, encoding="utf-8")
    recorder = Recorder(cache_holds_pin=False, pin_failure=_REGISTRY_CACHE_MISS)

    with pytest.raises(landing_measure.OfflineDependencyUnavailableError) as raised:
        landing_measure.sync_environment(tree, runner=recorder)

    assert "packaging" in str(raised.value)
    assert "fidgit" not in str(raised.value)


def _pinned_lock(tmp_path: Path) -> tuple[Path, str]:
    """A tree whose lock pins one dependency, and the revision it pins."""
    bare = _pinned_repository(tmp_path)
    revision = _git(bare, "rev-parse", "HEAD")
    tree = tmp_path / "pinned-tree"
    tree.mkdir()
    (tree / "uv.lock").write_text(_lock_text(bare, revision), encoding="utf-8")
    return tree, revision


def test_a_partitioned_arms_setup_failure_is_read_from_its_log(
    tmp_path: Path,
) -> None:
    """The node that builds the arm's environment reports the fetch uv could not do."""
    tree, revision = _pinned_lock(tmp_path)
    log = tmp_path / "partitioned-arm.log"
    log.write_text(
        "  Failed to download and build `fidgit @\n"
        f"  │ git+file://{tree.parent}/pinned.git@{revision}`\n"
        "  ├─▶ Git operation failed\n"
        f"  ├─▶ failed to fetch commit `{revision}`\n",
        encoding="utf-8",
    )
    arm = landing_measure.Arm(
        command=("pytest",),
        exit_status=1,
        failure_ids=(),
        log_path=str(log),
        setup_failed=True,
    )

    reason = landing_measure._arm_unmeasured_pin(arm, tree)

    assert PINNED in reason
    assert PIN_TAG in reason


def test_a_partitioned_arms_other_setup_failure_stays_a_refusal(
    tmp_path: Path,
) -> None:
    """An arm that failed for its own reason is not excused as unmeasured."""
    tree, _revision = _pinned_lock(tmp_path)
    log = tmp_path / "partitioned-arm.log"
    log.write_text(
        "error: failed to build the project: a compiler is missing\n",
        encoding="utf-8",
    )
    arm = landing_measure.Arm(
        command=("pytest",),
        exit_status=1,
        failure_ids=(),
        log_path=str(log),
        setup_failed=True,
    )

    assert landing_measure._arm_unmeasured_pin(arm, tree) == ""


class _Yield:
    """A context manager standing in for a checkout the measurement enters."""

    def __init__(self, value: Path) -> None:
        self.value = value

    def __enter__(self) -> Path:
        return self.value

    def __exit__(self, *exception) -> bool:
        return False


def test_a_landing_whose_build_cannot_fetch_a_dependency_is_unmeasured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The landing pass records the build's gap instead of charging the delivery."""
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    head = "a" * 40
    tree = tmp_path / "tree"
    tree.mkdir()
    reason = "the pinned dependency `fidgit` at tag `v0.1.0` is not available offline"
    monkeypatch.setattr(
        landing_measure,
        "delivered_paths",
        lambda *_args, **_kwargs: ["reckon/crew/landing_measure.py"],
    )
    monkeypatch.setattr(
        landing_measure, "changes_no_measured_input", lambda *_a, **_k: False
    )
    monkeypatch.setattr(
        landing_measure, "base_checkout", lambda *_a, **_k: _Yield(tree)
    )
    monkeypatch.setattr(
        landing_measure,
        "base_tree_for_measure",
        lambda *_a, **_k: _Yield(tmp_path / "base" / "tree"),
    )
    from reckon.crew import delivery_scope

    monkeypatch.setattr(
        delivery_scope,
        "derive",
        lambda *_a, **_k: {
            "armed_command": "pytest",
            "test_files": [],
            "importer_population": [],
            "review_neighbourhood": [],
        },
    )

    def refuses(**_kwargs):
        raise landing_measure.OfflineDependencyUnavailableError(reason)

    monkeypatch.setattr(landing_measure, "measure_run", refuses)

    measured = queue_landing._measure_delivery(
        {
            "project": "specimen",
            "base_sha": "b" * 40,
            "repo": str(tmp_path),
            "suite_command": "pytest {node_test_files}",
            "node": {"id": "implementation"},
        },
        "r-git-pin",
        head,
        str(tree),
        promoted=True,
        request={
            "config": {"landing": {}},
            "logs_dir": str(tmp_path / "logs"),
            "primary": head,
        },
    )

    assert measured.unmeasured == reason
    assert measured.unreadable == ""
    guard = queue_landing._measure_guard(measured)
    assert guard == f"landing measure unmeasured: {reason}"
    assert queue_landing._is_environmental(guard)


def test_a_stored_unmeasured_measurement_is_measured_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record that took no verdict is retried rather than reused."""
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    head = "a" * 40
    command = "pytest {node_test_files}"
    path = queue_landing._measurement_path("r-git-pin")
    path.parent.mkdir(parents=True)
    record = {
        "command": command,
        "head": head,
        "project": "specimen",
        "suite": {},
        "population": {},
        "isolated": {},
        "real": [],
        "unreadable": "",
    }
    path.write_text(json.dumps(record), encoding="utf-8")

    assert queue_landing._stored_measurement("r-git-pin", head, command) is not None

    record["unmeasured"] = "the dependency `packaging==24.2` is not in the local cache"
    path.write_text(json.dumps(record), encoding="utf-8")

    assert queue_landing._stored_measurement("r-git-pin", head, command) is None
