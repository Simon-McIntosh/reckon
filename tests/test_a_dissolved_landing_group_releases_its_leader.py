"""A dissolved landing group does not hold its leader's own landing.

A landing group is recorded as one promotion request under its leader's run id.
When a member has moved off the head the group was saved with, the group is
dissolved: every unpromoted member is released to be judged again on its own,
from the head it stands at now. The request that recorded the group ends
refused with the dissolved guard.

That refusal judged the group, not the leader. The leader's next landing is an
ordinary request of its own, and it must be recorded as that request: neither
answered with the dissolved group as a duplicate, which records the group's
refusal on the run every pass and re-measures it forever, nor replayed with the
group's saved members once the code reloads, which dissolves the same group
again at the same stale head.

The negative control is an ordinary refused request, which still answers a
later request as a duplicate: a terminal refusal of the run's own work keeps
its obligation until a coordinator acts.
"""

from __future__ import annotations

from typing import Any

import pytest

from reckon.crew import promotion_requests, runs
from reckon.crew.pending_landing import DISSOLVED_GROUP_GUARD

PROJECT = "dissolved-group-fixture"
SESSION = "coordinator-a"
LEADER = "r-20261118T185447788898-leader"
STALE_HEAD = "50b19c917769f00b85af08f829d6c5d809fd0059"
CURRENT_HEAD = "93a4c6978b7dc04190b21a6db1ff74fa53389b56"


def _delivered(run_id: str) -> dict[str, Any]:
    pointer: dict[str, Any] = {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "role": "implement",
        "phase": "complete",
        "promotion_status": promotion_requests.REFUSED,
        "node": {"id": run_id, "plan": "plan-a", "section": "s3"},
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    return pointer


def _refused(run_id: str, *, kind: str, error: str, result: dict) -> None:
    runs._write_json(
        promotion_requests._request_path(run_id),
        {
            "ok": False,
            "run_id": run_id,
            "request_id": "earlier",
            "phase": promotion_requests.REFUSED,
            "kind": kind,
            "project": PROJECT,
            "session": SESSION,
            # Judged by the image now running, so only the test that says the
            # image was replaced takes the replay path.
            "code_revision": promotion_requests._JUDGING_CODE_REVISION,
            "error": error,
            "result": result,
            "options": {
                "members": [
                    {
                        "pointer": {"run_id": run_id, "project": PROJECT},
                        "head": STALE_HEAD,
                        "options": {"run_id": [run_id]},
                    }
                ]
            }
            if kind == "landing-group"
            else {"run_id": [run_id]},
        },
    )


def _dissolved_group(run_id: str) -> None:
    reason = (
        f"{run_id}: it stands at {CURRENT_HEAD}, not the reviewed head the group "
        "was saved with"
    )
    _refused(
        run_id,
        kind="landing-group",
        error=f"{DISSOLVED_GROUP_GUARD}; released to be judged on its own: {reason}",
        result={"ok": False, "dissolved": True, "released": [run_id]},
    )


LANDING = {"run_id": [LEADER], "land": True, "gate": "passed"}


def test_the_leader_lands_as_its_own_request_after_the_group_dissolves() -> None:
    _delivered(LEADER)
    _dissolved_group(LEADER)

    receipt = promotion_requests.request_promotion(
        LEADER, kind="command", options=LANDING
    )

    assert not receipt.get("duplicate"), receipt
    assert receipt["phase"] == promotion_requests.REQUESTED
    assert receipt["kind"] == "command"
    assert receipt["options"] == LANDING
    stored = promotion_requests.read_promotion(LEADER)
    assert stored["kind"] == "command"
    assert runs.read_pointer(LEADER)["promotion_status"] == (
        promotion_requests.REQUESTED
    )


def test_a_reloaded_image_does_not_replay_the_dissolved_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _delivered(LEADER)
    _dissolved_group(LEADER)
    # Every refusal on record was judged by an image since replaced; as in the
    # real check, a request that is not a refusal is never one.
    monkeypatch.setattr(
        promotion_requests,
        "_refusal_uses_replaced_code",
        lambda request: request.get("phase") == promotion_requests.REFUSED,
    )

    receipt = promotion_requests.request_promotion(
        LEADER, kind="command", options=LANDING
    )

    assert receipt["kind"] == "command", receipt
    assert receipt["options"] == LANDING
    assert "members" not in receipt["options"]


def test_an_ordinary_refusal_still_answers_as_a_duplicate() -> None:
    _delivered(LEADER)
    _refused(
        LEADER,
        kind="command",
        error="the suite added failures at the reviewed head",
        result={"ok": False},
    )

    receipt = promotion_requests.request_promotion(
        LEADER, kind="command", options=LANDING
    )

    assert receipt.get("duplicate") is True
    assert receipt["phase"] == promotion_requests.REFUSED
    assert receipt["request_id"] == "earlier"
