"""One sweep resolves a project's plan coordinators once, across every session.

An admission-owned duty is charged to its plan's coordinator, and resolving the
coordinators builds the session directory. Each session's slice of a sweep
publishes its own snapshot, so without a sweep-wide answer the directory was
built once per session, about three quarters of a sweep on a project with many
coordinating sessions.
"""

from __future__ import annotations

import pytest

from reckon.crew import obligations
from reckon.crew.dispatch_batch import ADMISSION_SERVICE_SESSION


def _row(run_id: str) -> dict:
    return {
        "run_id": run_id,
        "project": "sample",
        "plan": "plan-a",
        "session": ADMISSION_SERVICE_SESSION,
    }


@pytest.fixture()
def resolutions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def resolve(project: str, *, live_only: bool = False) -> dict[str, str]:
        calls.append(project)
        return {"plan-a": "coordinator-session"}

    monkeypatch.setattr(obligations, "_plan_coordinator_sessions", resolve)
    return calls


def test_every_session_slice_of_one_sweep_shares_one_resolution(
    resolutions: list[str],
) -> None:
    with obligations.admission_coordinators_shared():
        for _session in ("s-one", "s-two", "s-three"):
            with obligations.live_pointer_snapshot("sample", pointers=[]):
                for index in range(4):
                    charged = obligations.duty_charge_session(_row(f"r-{index}"), None)
                    assert charged == "coordinator-session"

    assert resolutions == ["sample"]


def test_without_the_sweep_scope_each_slice_resolves_on_its_own(
    resolutions: list[str],
) -> None:
    for _session in ("s-one", "s-two"):
        with obligations.live_pointer_snapshot("sample", pointers=[]):
            for index in range(3):
                obligations.duty_charge_session(_row(f"r-{index}"), None)

    assert resolutions == ["sample", "sample"]


def test_a_new_sweep_resolves_again(resolutions: list[str]) -> None:
    for _sweep in range(2):
        with (
            obligations.admission_coordinators_shared(),
            obligations.live_pointer_snapshot("sample", pointers=[]),
        ):
            obligations.duty_charge_session(_row("r-0"), None)

    assert resolutions == ["sample", "sample"]


def test_every_coordinator_reader_in_one_block_shares_one_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, bool]] = []

    def resolve(project: str, *, live_only: bool = False) -> dict[str, str]:
        calls.append((project, live_only))
        return {"plan-a": "coordinator-session"}

    monkeypatch.setattr(obligations, "_resolve_plan_coordinator_sessions", resolve)

    with obligations.admission_coordinators_shared():
        for _reader in range(3):
            assert obligations._plan_coordinator_sessions("sample") == {
                "plan-a": "coordinator-session"
            }
            obligations._plan_coordinator_sessions("sample", live_only=True)
        answer = obligations._plan_coordinator_sessions("sample")
        answer["plan-b"] = "changed by a caller"
        assert "plan-b" not in obligations._plan_coordinator_sessions("sample")

    obligations._plan_coordinator_sessions("sample")

    assert calls == [("sample", False), ("sample", True), ("sample", False)]
