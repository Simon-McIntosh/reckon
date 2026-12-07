"""A landing's measure finishes inside one attempt and is never run twice.

Two defects kept large landings from ever settling. The population shares were
submitted one after another, so a three-share base arm and its head arm took
about seventy minutes. And the admission service reloads every half hour by
starting a new process while the old one drains: the new process read the old
process's ``promotion-running`` request as abandoned and started it again, so a
measure longer than the reload interval was restarted before it could finish.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon.crew import landing_measure
from reckon.crew import promotion_requests as requests
from reckon.crew.host_lease import local_host


@pytest.mark.parametrize(
    ("config", "expected_peak"),
    [
        (None, 1),
        ({"landing": {"population_concurrent_shares": 3}}, 3),
    ],
)
def test_population_shares_run_as_many_at_once_as_configured(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: dict | None,
    expected_peak: int,
) -> None:
    files = [f"tests/test_{index}.py" for index in range(6)]
    monkeypatch.setattr(
        landing_measure,
        "population_shares",
        lambda names, **_kwargs: [names[0:2], names[2:4], names[4:6]],
    )
    lock = threading.Lock()
    in_flight = 0
    peak = 0

    def fake_arm(
        command, tree, log_path, runner, bound, variables, *, file_count, **_extra
    ):
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.2)
        with lock:
            in_flight -= 1
        return SimpleNamespace(log=log_path, files=file_count)

    combined: list = []
    monkeypatch.setattr(landing_measure, "_arm", fake_arm)
    monkeypatch.setattr(
        landing_measure,
        "_combine_share_arms",
        lambda arms, whole: combined.extend(arms) or "combined",
    )

    result = landing_measure._population_arm(
        ["pytest"],
        files,
        tree=tmp_path,
        log_path=tmp_path / "population-base.log",
        runner=None,
        variables={},
        bound=lambda count: 60,
        config=config,
        rate=None,
        partition="all_debug",
    )

    assert result == "combined"
    assert peak == expected_peak
    assert [arm.log.name for arm in combined] == [
        "population-base.0.log",
        "population-base.1.log",
        "population-base.2.log",
    ]


def _running(**fields) -> dict:
    return {
        "run_id": "r-owned",
        "phase": requests.RUNNING,
        "started_at": datetime.now(UTC).isoformat(),
        **fields,
    }


def test_an_attempt_owned_by_a_live_process_here_is_not_started_again() -> None:
    parent = os.getppid()
    request = _running(attempt_host=local_host(), attempt_pid=parent)

    assert requests.attempt_owned_elsewhere(request) is True


def test_an_attempt_whose_owner_exited_is_free_to_start_again() -> None:
    request = _running(attempt_host=local_host(), attempt_pid=2**22 + 12345)

    assert requests.attempt_owned_elsewhere(request) is False


def test_an_attempt_owned_by_this_process_or_by_nobody_is_free() -> None:
    assert (
        requests.attempt_owned_elsewhere(
            _running(attempt_host=local_host(), attempt_pid=os.getpid())
        )
        is False
    )
    assert requests.attempt_owned_elsewhere(_running()) is False
    assert (
        requests.attempt_owned_elsewhere(
            {
                **_running(attempt_host=local_host(), attempt_pid=os.getppid()),
                "phase": "promotion-requested",
            }
        )
        is False
    )


def test_a_foreign_host_attempt_is_presumed_alive_only_for_a_bounded_time() -> None:
    fresh = _running(attempt_host="another-node", attempt_pid=4242)
    stale = _running(
        attempt_host="another-node",
        attempt_pid=4242,
        started_at=(
            datetime.now(UTC) - timedelta(seconds=requests.FOREIGN_ATTEMPT_SECONDS + 60)
        ).isoformat(),
    )

    assert requests.attempt_owned_elsewhere(fresh) is True
    assert requests.attempt_owned_elsewhere(stale) is False
