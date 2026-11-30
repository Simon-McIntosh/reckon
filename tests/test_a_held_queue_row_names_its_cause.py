"""A held queue row names the real cause and its holder.

A queued request that admission holds behind another live run's write claim
shows that hold on its queue row: the kind of hold, the run that holds it and
the path the two overlap. The fair-share ordering that placed it describes a
turn the request is not waiting for, so it is shown only for a request whose
next step is waiting its turn.

The shape this guards against: a request sat at queue position 1 for hours
showing a weighted fair-share reason while admission was holding it on a
directory claim over a write path every peer also declared, and the cause was
readable only in the obligations detail.
"""

# ruff: noqa: F811 - the fixture is imported and also named as each test's parameter.

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import queue_admission, runs
from reckon.crew import queue_view as queue_view_module
from reckon.crew.node import TaskNode
from tests.test_a_claim_refused_launch_returns_to_the_queue import (
    CLAIMED,
    HOLDER_ID,
    _LaunchProbe,
    _stopped_holder,
)
from tests.test_a_queued_run_is_admitted import (  # noqa: F401 - fixture
    PROJECT,
    SESSION,
    _config_for,
    admit_repo,
)

HELD_ID = "r-held-on-a-claim"
FREE_ID = "r-fair-share"
FREE_PATH = "notes/written-by-the-free-request.txt"


def _queue_request(
    repository: Path,
    *,
    run_id: str,
    write_paths: list[str],
) -> None:
    """Store one queued request in the temporary crew home."""
    node = TaskNode(
        id=run_id,
        goal="write the paths the request declares",
        plan="plan-a",
        section="dispatch",
        done_when="pytest reports passed",
        write_paths=write_paths,
        time_budget="20m",
        spec_level="exact",
    )
    joined = datetime.now(UTC).isoformat()
    runs.queue_dispatch(
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repository),
            "node": node.as_dict(),
            "backend": "clive",
            "launch": "cli",
            "local": True,
            "picker_selection": {},
            "phase": "queued",
            "queued_at": joined,
            "created_at": joined,
            "hold": {"held": True},
            "dispatch_options": {
                "project": PROJECT,
                "plan_slug": "plan-a",
                "section": "dispatch",
                "session": SESSION,
                "local": True,
                "no_watch": True,
                "overrides": [],
            },
        }
    )


def _row(document: dict[str, Any], run_id: str) -> dict[str, Any]:
    rows = [row for row in document["requests"] if row["run_id"] == run_id]
    assert rows, f"{run_id} missing from the queue view: {document['requests']!r}"
    return rows[0]


def test_a_held_row_names_the_claim_and_its_holder(
    admit_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row states the hold, the holding run and the overlapping path."""
    _, resolve = _config_for()
    _queue_request(admit_repo, run_id=HELD_ID, write_paths=[CLAIMED])
    _stopped_holder(admit_repo, tmp_path, claimed=CLAIMED)
    launch = _LaunchProbe(monkeypatch)

    result = queue_admission.admit_once(config_for=resolve)

    assert launch.attempted == [], "a held claim must cost the pass no dispatch"
    assert result["held"] == [HELD_ID]

    document = queue_view_module.queue_view(PROJECT)
    row = _row(document, HELD_ID)

    assert row["reason"].startswith("held-on-claim"), row["reason"]
    assert row["wait_part"] == "held", row["wait_part"]
    assert HOLDER_ID in row["reason"], row["reason"]
    assert CLAIMED in row["reason"], row["reason"]
    assert row["hold"]["verdict"] == "held-on-claim", row["hold"]


def test_a_request_with_no_hold_shows_its_fair_share_position(
    admit_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request with nothing holding it keeps the ordering's own reason."""
    _, resolve = _config_for()
    _queue_request(admit_repo, run_id=HELD_ID, write_paths=[CLAIMED])
    _stopped_holder(admit_repo, tmp_path, claimed=CLAIMED)
    _LaunchProbe(monkeypatch)
    queue_admission.admit_once(config_for=resolve)

    # Queued after the pass that held its neighbour, so nothing has examined it
    # and no hold of its own is recorded.
    _queue_request(admit_repo, run_id=FREE_ID, write_paths=[FREE_PATH])

    document = queue_view_module.queue_view(PROJECT)
    row = _row(document, FREE_ID)

    assert row["wait_part"] == "slot", row
    assert "hold" not in row, row
    assert isinstance(row["position"], int), row
    # The reason is the ordering's own word for the request, unchanged.
    placements = queue_admission.queued_placements(runs.list_live())
    assert row["reason"] == placements[FREE_ID]["reason"], row
    assert row["position"] == placements[FREE_ID]["position"], row
