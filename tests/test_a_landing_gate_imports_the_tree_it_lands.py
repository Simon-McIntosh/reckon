"""A landing gate imports the project package from the tree it lands.

A src-layout project's shared environment holds an editable install of the
main checkout. An arm that runs in the landing tree but imports the package
through that install measures the main checkout's code: a test of a module the
node adds cannot even be collected, and a passing gate can pass on the main
branch rather than the merge. These cases build such a repository and read
both what the gate imports and what it refuses.
"""

from __future__ import annotations

import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

from reckon.crew import landing_measure

NEW_MODULE = "src/package/new_module.py"
NEW_TEST = "tests/test_new_module.py"

MAIN_PACKAGE = """VALUE = "main checkout"
"""

TREE_PACKAGE = """VALUE = "landing tree"
"""

NEW_MODULE_SOURCE = '''"""A module the delivery adds to the package."""

ADDED = "the tree's module"
'''

NEW_TEST_SOURCE = """from package import new_module
from package import VALUE


def test_the_module_the_node_added_is_collectable():
    assert new_module.ADDED == "the tree's module"


def test_the_package_is_the_tree():
    assert VALUE == "landing tree"
"""


@pytest.fixture(autouse=True)
def _no_outfitting_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child pytest that inherits an outfitting option runs another suite."""
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _shared_environment(root: Path, main: Path) -> Path:
    """A shared pytest-capable environment carrying an editable install.

    The install is the ``.pth`` file an editable install writes: a path into
    the main checkout's package root, which puts that checkout on the import
    path of every interpreter that uses the environment.
    """
    environment = root / "shared-venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--system-site-packages", str(environment)],
        check=True,
        capture_output=True,
        text=True,
    )
    site = next((environment / "lib").glob("python*/site-packages"))
    # The runner the test itself uses supplies pytest; a real shared
    # environment carries it the same way.
    _write(site / "test_runner.pth", f"{sysconfig.get_paths()['purelib']}\n")
    _write(site / "main_checkout.pth", f"{main / 'src'}\n")
    return environment


def _main_checkout(root: Path, environment: Path) -> Path:
    main = root / "main"
    _write(main / "src" / "package" / "__init__.py", MAIN_PACKAGE)
    (main / ".venv").symlink_to(environment, target_is_directory=True)
    return main


def _landing_tree(root: Path, environment: Path, *, carries_package: bool) -> Path:
    """A landing tree, linked to the shared environment like a worktree."""
    tree = root / "landing"
    _write(tree / NEW_TEST, NEW_TEST_SOURCE)
    (tree / ".venv").symlink_to(environment, target_is_directory=True)
    if carries_package:
        _write(tree / "src" / "package" / "__init__.py", TREE_PACKAGE)
        _write(tree / NEW_MODULE, NEW_MODULE_SOURCE)
    else:
        (tree / "src").mkdir(parents=True, exist_ok=True)
    return tree


def _measure(root: Path, main: Path, tree: Path, environment: Path):
    command = (
        f"{environment / 'bin' / 'python'} -m pytest -p no:cacheprovider -q "
        "{node_test_files}"
    )
    base = root / "base"
    base.mkdir()
    return landing_measure.measure_run(
        command=command,
        tree=tree,
        base_sha="0" * 40,
        head_sha="1" * 40,
        base_tree=base,
        logs_dir=root / "logs",
        test_files=[NEW_TEST],
        changed=[],
        repo=main,
        timeout=300,
    )


def test_a_node_that_adds_a_module_gates_on_an_import_of_it(tmp_path: Path) -> None:
    environment = _shared_environment(tmp_path, tmp_path / "main")
    main = _main_checkout(tmp_path, environment)
    tree = _landing_tree(tmp_path, environment, carries_package=True)

    measured = _measure(tmp_path, main, tree, environment)

    assert measured.unreadable == "", measured.unreadable
    head_log = Path(measured.suite["head"]["log_path"]).read_text(encoding="utf-8")
    assert "ImportError" not in head_log, head_log
    # The main checkout's package is never what the gate read.
    assert str(main / "src") not in head_log, head_log
    assert "2 passed" in head_log, head_log
    assert measured.suite["head"]["exit_status"] == 0, measured.suite["head"]
    assert measured.suite["head"]["failure_ids"] == [], measured.suite["head"]
    assert measured.real == (), measured.real
    assert "2 passed" in head_log, head_log
    # The main checkout's package is never what the gate read.
    assert str(main / "src") not in head_log, head_log


def test_a_gate_that_would_import_the_main_checkout_is_refused(tmp_path: Path) -> None:
    environment = _shared_environment(tmp_path, tmp_path / "main")
    main = _main_checkout(tmp_path, environment)
    tree = _landing_tree(tmp_path, environment, carries_package=False)

    measured = _measure(tmp_path, main, tree, environment)

    assert measured.unreadable, "the gate ran over another checkout's package"
    assert str(main / "src") in measured.unreadable, measured.unreadable
    assert str(tree / "src") in measured.unreadable, measured.unreadable
    # Refused before its tests ran: no arm was taken.
    assert measured.suite == {}, measured.suite
    assert not (tmp_path / "logs" / "suite-head.log").exists()


def test_the_import_path_puts_the_tree_first(tmp_path: Path) -> None:
    """The tree's package root precedes whatever the environment supplies."""
    (tmp_path / "src").mkdir()

    path = landing_measure.tree_import_path(tmp_path, inherited="/main/src:/elsewhere")

    entries = path.split(":")
    assert entries[0] == str(tmp_path / "src"), entries
    assert entries[1] == str(tmp_path), entries
    assert entries[2:] == ["/main/src", "/elsewhere"], entries


def test_a_flat_layout_uses_the_tree_root(tmp_path: Path) -> None:
    (tmp_path / "package").mkdir()

    assert landing_measure.tree_package_root(tmp_path) == tmp_path
