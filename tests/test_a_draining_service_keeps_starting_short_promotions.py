"""A draining promotion service keeps starting the work that cannot hold the drain.

Once its code moves, the service starts no promotion that could keep it from
being replaced and waits for the ones in flight. It stopped starting every
promotion, so a single landing measured for hours held every review promotion
and acceptance across the fleet for as long. It now keeps starting a review
promotion, which submits no job, and an acceptance while a landing already
holds the drain open; a new landing waits for the replacement.
"""

from __future__ import annotations

import threading

import pytest

from reckon.crew import promotion_requests, runs
from reckon.crew.promotion_requests import PromotionService


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "crew"))
    return tmp_path


def _request(run_id: str, *, kind: str = "acceptance", land: bool = False):
    runs._write_json(
        runs.pointer_path(run_id),
        {"run_id": run_id, "phase": "complete", "project": "proj", "session": "s"},
    )
    options = {"land": True} if land else {}
    promotion_requests.request_promotion(run_id, kind=kind, options=options)


def test_the_rule_names_what_a_draining_service_starts():
    rule = promotion_requests._starts_while_draining
    landing = {"kind": "command", "options": {"land": True}}
    group = {"kind": "landing-group"}
    review = {"kind": "review-self"}
    acceptance = {"kind": "acceptance"}
    assert not rule(landing, landing_in_flight=True)
    assert not rule(group, landing_in_flight=True)
    assert rule(review, landing_in_flight=False)
    assert rule(acceptance, landing_in_flight=True)
    assert not rule(acceptance, landing_in_flight=False)


def test_a_draining_service_holds_a_new_landing_and_starts_an_acceptance(
    home, monkeypatch
):
    release = threading.Event()
    started: list[str] = []

    def execute(request):
        started.append(str(request["run_id"]))
        assert release.wait(10)
        return {"ok": True, "promoted": True, "commits": []}

    monkeypatch.setattr(
        promotion_requests, "_request_waits", lambda request: (False, "")
    )
    service = PromotionService(width=4, execute=execute)
    _request("run-landing", kind="command", land=True)
    assert service.tick() == ["run-landing"]
    service.begin_drain()

    _request("run-accept")
    _request("run-second-landing", kind="command", land=True)
    launched = service.tick()
    # The landing in flight holds the drain open, so the acceptance starts;
    # the new landing waits for the replacement.
    assert launched == ["run-accept"]
    release.set()
    service.settle(10)


def test_with_no_landing_in_flight_an_acceptance_waits(home, monkeypatch):
    monkeypatch.setattr(
        promotion_requests, "_request_waits", lambda request: (False, "")
    )
    service = PromotionService(
        width=4, execute=lambda request: {"ok": True, "promoted": True}
    )
    service.begin_drain()
    _request("run-accept")
    assert service.tick() == []
