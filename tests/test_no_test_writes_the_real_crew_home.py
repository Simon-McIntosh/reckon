"""Fixture dispatches leave the operator's live directory untouched."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from reckon import _store
from reckon.crew import runs
from tests import conftest
from tests.conftest import (
    FIXTURE_PROJECTS,
    assert_fixture_pointers_unchanged,
    fixture_pointers,
    real_store_home,
)

POINTER_TESTS = (
    "tests/test_reviews_and_implementations_share_the_seats.py",
    "tests/test_a_queued_launch_keeps_the_run_record.py",
    "tests/test_no_caller_waits_on_a_promotion.py",
    "tests/test_a_sessions_duties_run_while_its_follower_is_alive.py",
    "tests/test_concurrent_dispatch_of_one_node.py",
)
CONTROL_ENV = "RECKON_CREW_POINTER_LEAK_CONTROL"


def test_reading_the_real_home_keeps_concurrent_writers_isolated(monkeypatch):
    """A real-home read cannot change another thread's pointer destination."""
    expected = runs.pointer_path("fixture-probe")
    original = _store._config_home
    observed = []

    def resolve(env=None):
        thread = threading.Thread(
            target=lambda: observed.append(runs.pointer_path("fixture-probe"))
        )
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()
        return original(env)

    monkeypatch.setattr(_store, "_config_home", resolve)
    real_store_home()
    assert observed == [expected], (
        f"concurrent pointer destinations: {observed}; expected {expected}"
    )


def test_a_resolution_between_tests_stays_in_the_session_home(
    monkeypatch, held_reckon_home
):
    """Nothing resolves the operator's store while no test's override is in force.

    A test's own isolation is undone at teardown, and work the test left running
    writes after that point: a reaper, a landing thread, a promotion. Those
    writes resolved the configuration home with no override in force, so on the
    operator's machine they reached the real crew store. The session home is the
    floor under that gap, and this asserts the floor is in place rather than
    trusting the fixture to have been applied.
    """
    monkeypatch.undo()
    home = _store._config_home()
    assert home == held_reckon_home, (
        f"a resolution between tests reached {home}, not the session home {held_reckon_home}"
    )
    assert runs.live_dir() == held_reckon_home / "crew" / "live"


def test_the_pointer_listing_sees_fixture_projects_only(tmp_path):
    for project in (*sorted(FIXTURE_PROJECTS), "operator-project"):
        (tmp_path / f"{project}.json").write_text(json.dumps({"project": project}))
    snapshot = fixture_pointers(tmp_path)
    assert set(snapshot) == {f"{name}.json" for name in FIXTURE_PROJECTS}
    for name, record in snapshot.items():
        path = tmp_path / name
        assert record["content"] == path.read_bytes()
        assert record["mtime_ns"] == path.stat().st_mtime_ns


def test_no_test_writes_the_real_crew_home(tmp_path, capsys):
    """Run each fixture producer and compare the real directory before and after."""
    before = fixture_pointers()
    with capsys.disabled():
        print("resident fixture pointers before:", sorted(before), flush=True)
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-q",
        *POINTER_TESTS,
    ]
    result = subprocess.run(
        command,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=480,
        check=False,
    )
    (tmp_path / "pointer-tests.log").write_text(result.stdout + result.stderr)
    print(result.stdout, result.stderr)
    after = fixture_pointers(include_names=before)
    with capsys.disabled():
        print("fixture pointers after:", sorted(after), flush=True)
    assert_fixture_pointers_unchanged(before, after)
    # A completed red run still measures pointer isolation; its failures are
    # reported separately by the scoped gate that also collects these files.
    assert result.returncode in (0, 1), "fixture producers did not reach a test summary"
    assert " passed" in result.stdout, "fixture producers collected no passing controls"


@pytest.fixture()
def deliberately_leaking_fixture(tmp_path, monkeypatch):
    """Point the guard's operator-directory reading at a disposable stand-in."""
    directory = tmp_path / "operator-live"
    directory.mkdir()
    monkeypatch.setattr(conftest, "real_crew_live_directory", lambda: directory)

    def leak():
        path = directory / "fixture-leak-control.json"
        path.write_text(json.dumps({"project": "alpha", "run_id": path.stem}))
        return path

    return leak


def test_a_deliberate_leak_is_reported_while_the_pointer_exists(
    deliberately_leaking_fixture,
):
    before = fixture_pointers()
    path = deliberately_leaking_fixture()
    assert path.exists()
    assert set(fixture_pointers()) == {path.name}
    expectation = (
        contextlib.nullcontext()
        if os.environ.get(CONTROL_ENV) == "leak"
        else pytest.raises(
            AssertionError, match=r"fixture pointers leaked.*fixture-leak-control"
        )
    )
    with expectation:
        assert_fixture_pointers_unchanged(before, fixture_pointers())
    assert path.exists(), "the guard must report the leak while the pointer exists"


@pytest.mark.parametrize("mutation", ["add", "content", "mtime", "project"])
def test_the_guard_refuses_each_pointer_mutation(tmp_path, mutation):
    path = tmp_path / "resident.json"
    path.write_text(json.dumps({"project": "alpha"}))
    before = fixture_pointers(tmp_path)
    if mutation == "add":
        (tmp_path / "added.json").write_bytes(path.read_bytes())
    elif mutation == "project":
        path.write_text(json.dumps({"project": "operator-project"}))
    elif mutation == "content":
        path.write_text(json.dumps({"project": "alpha", "changed": True}))
        os.utime(path, ns=(path.stat().st_atime_ns, before[path.name]["mtime_ns"]))
    else:
        os.utime(path, ns=(path.stat().st_atime_ns, before[path.name]["mtime_ns"] + 1))
    with pytest.raises(AssertionError, match="fixture pointers leaked"):
        assert_fixture_pointers_unchanged(
            before, fixture_pointers(tmp_path, include_names=before)
        )


def test_resident_fixture_pointers_are_allowed_when_unchanged(tmp_path):
    (tmp_path / "resident.json").write_text(json.dumps({"project": "alpha"}))
    before = fixture_pointers(tmp_path)
    assert before
    assert_fixture_pointers_unchanged(
        before, fixture_pointers(tmp_path, include_names=before)
    )
