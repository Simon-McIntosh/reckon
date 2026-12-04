"""A measurement job whose result is a refusal names that refusal's cause.

A run that armed no suite command writes a result carrying only that reason,
with no delivery identity. The reader compared the identity first and refused
with "the job result names a different delivery", so the coordinator read a
mismatch and never the cause it could act on: configure a suite command.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import landing_measure

HEAD = "a" * 40
PRIMARY = "b" * 40
COMMAND = "PYTHONPATH=. .venv/bin/python -m pytest -q {node_test_files}"


def _job(tmp_path: Path, record: dict) -> dict:
    log = tmp_path / "job.log"
    log.write_text("measured\nEXIT=0\n", encoding="utf-8")
    result = tmp_path / "result.json"
    result.write_text(json.dumps(record), encoding="utf-8")
    return {
        "job_id": "1",
        "log_path": str(log),
        "result_path": str(result),
        "head": HEAD,
        "command": COMMAND,
        "primary": PRIMARY,
    }


@pytest.fixture(autouse=True)
def _completed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        landing_measure, "measurement_job_state", lambda job: "COMPLETED"
    )


def test_a_refusal_result_names_its_own_reason(tmp_path: Path) -> None:
    reason = (
        f"{landing_measure.REASON_ARMED_NO_SUITE_COMMAND}; configure one before landing"
    )
    job = _job(
        tmp_path, {"command": "", "suite": {}, "population": {}, "unreadable": reason}
    )
    with pytest.raises(landing_measure.MeasurementJobError) as raised:
        landing_measure.read_measurement_job(job)
    message = str(raised.value)
    assert "names a different delivery" in message
    assert landing_measure.REASON_ARMED_NO_SUITE_COMMAND in message


def test_a_mismatch_with_no_recorded_reason_reads_as_before(tmp_path: Path) -> None:
    record = {
        "command": COMMAND,
        "head": "c" * 40,
        "suite": {},
        "isolated": {},
        "population": {"main_sha": PRIMARY},
    }
    with pytest.raises(landing_measure.MeasurementJobError) as raised:
        landing_measure.read_measurement_job(_job(tmp_path, record))
    assert str(raised.value).endswith("the job result names a different delivery")
