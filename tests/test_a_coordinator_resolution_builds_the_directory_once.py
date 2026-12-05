"""Resolving a project's plan coordinators builds the session directory once.

A resolution asks for the live sessions and then for the active ones over the
same pointers. Each answer read the session directory, which decodes the
ledger and every live pointer, so every resolution paid for that build twice.
"""

from __future__ import annotations

import pytest

from reckon.crew import plan_coordinator


@pytest.fixture()
def builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def directory(*, project: str, pointers, queue_places: bool) -> dict:
        calls.append(project)
        return {
            "coordinators": [
                {"session": "s-working", "state": "dispatching"},
                {"session": "s-between", "state": "between-turns"},
            ]
        }

    monkeypatch.setattr(plan_coordinator.directory, "directory", directory)
    monkeypatch.setattr(plan_coordinator, "_run_rows", lambda *a, **k: {})
    return calls


def test_one_resolution_builds_the_directory_once(builds: list[str]) -> None:
    plan_coordinator.resolve_plan_coordinators("sample", pointers=[])

    assert builds == ["sample"]


def test_live_and_active_sessions_still_differ(builds: list[str]) -> None:
    token = plan_coordinator._RESOLUTION_STATES.set({})
    try:
        live = plan_coordinator._live_sessions("sample", [])
        active = plan_coordinator._active_sessions("sample", [])
    finally:
        plan_coordinator._RESOLUTION_STATES.reset(token)

    assert live == {"s-working"}
    assert active == {"s-working", "s-between"}
    assert builds == ["sample"]


def test_each_resolution_reads_the_directory_afresh(builds: list[str]) -> None:
    plan_coordinator.resolve_plan_coordinators("sample", pointers=[])
    plan_coordinator.resolve_plan_coordinators("sample", pointers=[])

    assert builds == ["sample", "sample"]
