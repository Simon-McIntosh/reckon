"""Landings measure at the lander's width.

The lander runs as many promotions as the flight config allows, and every one
of them lands only through a scheduler measurement. The measurement slots were
read from an environment variable alone, so a sixteen-wide lander parked
fourteen promotions behind two jobs, each taking up to ninety minutes.

The width now follows the resolved flight config. ``landing.measurement_width``
sets it directly; an absent key falls back to the promotion width, which the
lander itself resolves from ``promotion.width`` and otherwise defaults to its
own sixteen. The environment variable still overrides both for one process.
Each pass row reports how many measurements it is using, so a fleet landing two
an hour reads that from its own record.
"""

from __future__ import annotations

import pytest

from reckon.crew import landing_measure, queue_landing, runs


def _host_layer(monkeypatch, tmp_path, data: str) -> None:
    """Point the host flight layer at a file this test writes."""
    path = tmp_path / "flight.yaml"
    path.write_text(data, encoding="utf-8")
    monkeypatch.setenv("RECKON_FLIGHT_CONFIG", str(path))


def _stub_submissions(monkeypatch) -> list[str]:
    """Record each submitted measurement and return a durable job identity."""
    submitted: list[str] = []

    def submit(request_path, *, config, bound):
        submitted.append(str(request_path))
        return {
            "job_id": str(len(submitted)),
            "log_path": str(request_path.parent / "job.log"),
            "result_path": str(request_path.parent / "result.json"),
            "status": "pending",
        }

    monkeypatch.setattr(landing_measure, "submit_measurement", submit)
    return submitted


def _landings(monkeypatch, tmp_path, count: int):
    """Write ``count`` live pointers and return the shared pass state."""
    submitted = _stub_submissions(monkeypatch)
    pointers = {}
    for number in range(count):
        run_id = f"r-landing-{number}"
        pointer = {
            "run_id": run_id,
            "project": "",
            "session": "owner",
            "repo": "",
        }
        pointers[run_id] = pointer
        runs._write_json(runs.pointer_path(run_id), pointer)
    return submitted, set(), pointers


def _submit(active, pointers, run_id: str):
    return queue_landing._scheduled_measurement(
        pointers[run_id], run_id, "head", "primary", [], active
    )


def test_the_configured_key_sets_the_width(monkeypatch, tmp_path) -> None:
    _host_layer(monkeypatch, tmp_path, "landing:\n  measurement_width: 6\n")

    assert landing_measure.measurement_width() == 6


@pytest.mark.parametrize("promotion_width", [16, 3])
def test_an_absent_key_follows_the_promotion_width(
    monkeypatch, tmp_path, promotion_width
) -> None:
    _host_layer(monkeypatch, tmp_path, f"promotion:\n  width: {promotion_width}\n")

    assert landing_measure.measurement_width() == promotion_width


@pytest.mark.parametrize(
    "layer",
    ["{}\n", "landing:\n  measurement_width: 6\n"],
    ids=["key-absent", "key-set"],
)
def test_the_environment_overrides_for_one_process(
    monkeypatch, tmp_path, layer
) -> None:
    _host_layer(monkeypatch, tmp_path, layer)
    monkeypatch.setenv(landing_measure.MEASUREMENT_WIDTH_ENV, "1")

    assert landing_measure.measurement_width() == 1


@pytest.mark.parametrize(
    ("layer", "width"),
    [
        ("landing:\n  measurement_width: 6\n", 6),
        ("promotion:\n  width: 3\n", 3),
    ],
    ids=["configured-key", "promotion-width"],
)
def test_the_pass_holds_the_configured_number_of_slots(
    monkeypatch, tmp_path, layer, width
) -> None:
    _host_layer(monkeypatch, tmp_path, layer)
    submitted, active, pointers = _landings(monkeypatch, tmp_path, width + 1)

    for number in range(width):
        _submit(active, pointers, f"r-landing-{number}")

    assert len(submitted) == width
    assert len(active) == width

    waiting = f"r-landing-{width}"
    assert _submit(active, pointers, waiting) is None
    assert len(submitted) == width


def test_the_environment_holds_one_slot(monkeypatch, tmp_path) -> None:
    _host_layer(monkeypatch, tmp_path, "landing:\n  measurement_width: 6\n")
    monkeypatch.setenv(landing_measure.MEASUREMENT_WIDTH_ENV, "1")
    submitted, active, pointers = _landings(monkeypatch, tmp_path, 2)

    _submit(active, pointers, "r-landing-0")
    assert _submit(active, pointers, "r-landing-1") is None
    assert len(submitted) == 1


def test_a_pass_row_reports_measurements_in_flight(monkeypatch) -> None:
    pointers = [
        {
            "run_id": "r-measuring",
            "measure_only": {"section": "s1"},
            "landing_measurement_job": {
                "job_id": "41",
                "log_path": "/logs/measure.log",
                "status": "pending",
            },
        }
    ]
    monkeypatch.setattr(queue_landing.runs, "list_live", lambda: pointers)
    monkeypatch.setattr(
        landing_measure, "measurement_job_state", lambda _job: "RUNNING"
    )

    result = queue_landing._land_deliveries()

    assert result["measurements_in_flight"] == 1
