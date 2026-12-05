"""Fixture dispatches leave the operator's live directory untouched."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from reckon import _store
from reckon.crew import runs
from tests.conftest import (
    FIXTURE_PROJECTS,
    assert_no_fixture_pointers,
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


def test_the_pointer_listing_sees_fixture_projects_only(tmp_path):
    for project in (*sorted(FIXTURE_PROJECTS), "operator-project"):
        (tmp_path / f"{project}.json").write_text(json.dumps({"project": project}))
    assert fixture_pointers(tmp_path) == {
        f"{name}.json": name for name in FIXTURE_PROJECTS
    }


def test_no_test_writes_the_real_crew_home(tmp_path):
    """Run each fixture producer and compare the real directory before and after."""
    directory = real_store_home() / "crew" / "live"
    before = fixture_pointers(directory)
    print("fixture pointers before:", before)
    assert before == {}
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
    after = fixture_pointers(directory)
    print("fixture pointers after:", after)
    assert after == before
    # A completed red run still measures pointer isolation; its failures are
    # reported separately by the scoped gate that also collects these files.
    assert result.returncode in (0, 1), "fixture producers did not reach a test summary"
    assert " passed" in result.stdout, "fixture producers collected no passing controls"


@pytest.mark.skipif(
    not os.environ.get(CONTROL_ENV),
    reason="real pointer control requires explicit arming",
)
def test_a_deliberate_leak_is_reported_while_the_pointer_exists():
    """The control removes only its own pointer on failure or interruption."""
    directory = real_store_home() / "crew" / "live"
    before = fixture_pointers(directory)
    assert before == {}
    path = directory / f"fixture-leak-control-{uuid.uuid4().hex}.json"
    handlers = {}
    created = False

    def interrupt(signum, _frame):
        raise KeyboardInterrupt(f"pointer control interrupted by signal {signum}")

    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            handlers[signum] = signal.signal(signum, interrupt)
        with path.open("x", encoding="utf-8") as stream:
            created = True
            json.dump(
                {"project": "alpha", "run_id": path.stem, "phase": "guard-control"},
                stream,
            )
        assert fixture_pointers(directory) == {path.name: "alpha"}
        print("control pointer exists:", path)
        expectation = (
            pytest.raises(AssertionError, match="fixture pointers leaked")
            if os.environ[CONTROL_ENV] == "expect-refusal"
            else contextlib.nullcontext()
        )
        with expectation:
            assert_no_fixture_pointers(directory)
    finally:
        try:
            if created:
                path.unlink()
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
        after = fixture_pointers(directory)
        print("control cleanup fixture pointers:", after)
        assert after == before
