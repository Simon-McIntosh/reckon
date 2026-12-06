"""A failure the landing measurement cleared is not charged to the run.

A worker's suite arms run each test once, so a flaky test that fails in its
head arm reads as a failure the head added, and promotion refused the run on
it. The landing then measured the same head over its population, re-ran every
failure in isolation and found nothing added, and the request was measured
again from the start: a seventy-minute measurement that could never land. An
arm failure is now cleared when the landing measured that head, ran the test's
file and did not see it fail, or isolated it as a flake. A test whose file the
landing never ran stays charged.
"""

from __future__ import annotations

import json

import pytest

from reckon.crew import promotion_records, queue_landing

RUN = "r-20261206T000000000000-flaky-arms"
HEAD = "c2fd99b6e6958cc09a0f63a13009c063b992b2dc"
FLAKY = "tests/test_slow.py::test_resident_memory_is_flat"
ISOLATED = "tests/test_spawn.py::test_the_retry_stops"
UNMEASURED = "tests/test_elsewhere.py::test_never_ran"
REAL = "tests/test_slow.py::test_really_broken"


def _write(tmp_path, monkeypatch, **overrides):
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    measurement = {
        "head": HEAD,
        "unreadable": "",
        "real": [],
        "flakes": [ISOLATED],
        "population": {
            "files": ["tests/test_slow.py", "tests/test_spawn.py"],
            "head": {"failure_ids": [], "command": ["pytest", "-q"]},
        },
        "suite": {"head": {"failure_ids": [], "command": ["pytest", "-q"]}},
        **overrides,
    }
    path = queue_landing._measurement_path(RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(measurement), encoding="utf-8")


def _cleared(added, head=HEAD):
    return promotion_records._added_failures_the_landing_cleared(RUN, head, added)


def test_a_test_the_landing_ran_and_saw_pass_is_cleared(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch)
    assert _cleared([FLAKY]) == [FLAKY]


def test_a_test_the_landing_isolated_as_a_flake_is_cleared(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch)
    assert _cleared([ISOLATED]) == [ISOLATED]


def test_a_test_the_landing_never_ran_stays_charged(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch)
    assert _cleared([UNMEASURED]) == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"real": [REAL]},
        {
            "population": {
                "files": ["tests/test_slow.py"],
                "head": {"failure_ids": [REAL]},
            }
        },
    ],
)
def test_a_failure_the_landing_also_saw_stays_charged(tmp_path, monkeypatch, overrides):
    _write(tmp_path, monkeypatch, **overrides)
    assert _cleared([REAL]) == []


def test_a_measurement_of_another_head_clears_nothing(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch)
    assert _cleared([FLAKY], head="0" * 40) == []


def test_an_unreadable_measurement_clears_nothing(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, unreadable="the base arm timed out")
    assert _cleared([FLAKY]) == []


def test_no_measurement_clears_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    assert _cleared([FLAKY]) == []
