"""A run released by a dissolved landing group is judged again on its own.

A landing group whose member moved is dissolved, and its unpromoted members
are released to be judged again on their own from the heads they stand at. The
landing pass records the dissolution on the run it was landing as a refusal,
and a recorded refusal holds while the code and review stamps it was made under
are unchanged. Nothing moves either stamp for a released run, so the run sat as
"refused" and was never judged again.

The refusal text here is the one ``dissolve_landing_group`` returns, so the
test follows the production wording rather than a copy of it. An ordinary
refusal under the same stamps still holds; that is the positive control. The
negative control is the base revision, where the dissolution holds too.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from reckon.crew import pending_landing, queue_landing

CODE_STAMP = "c" * 40
REVIEW_STAMP = "r" * 40
HEAD = "a" * 40


def _dissolution_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The refusal a landing group with no promoted member returns."""
    monkeypatch.setenv("RECKON_HOME", str(tmp_path))
    group = {
        "run_id": "r-20261201T000000000000-leader",
        "members": {"r-20261201T000000000000-leader": {"head": HEAD}},
    }
    dissolved, released = pending_landing.dissolve_landing_group(
        group,
        promoted={},
        moved={
            "r-20261201T000000000000-leader": (
                "it stands at a new head, not the reviewed head the group was "
                "saved with"
            )
        },
    )
    assert dissolved is not None and dissolved.get("dissolved") is True
    assert released == ["r-20261201T000000000000-leader"]
    return str(dissolved["error"])


def _refusal(guard: str) -> dict:
    return {
        "head": HEAD,
        "guard": guard,
        "status": "refused",
        "code_stamp": CODE_STAMP,
        "review_stamp": REVIEW_STAMP,
        "attempts": 1,
        "failed_at": 0.0,
    }


def test_a_dissolved_group_refusal_does_not_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = _dissolution_guard(tmp_path, monkeypatch)
    assert not queue_landing._refusal_holds(
        _refusal(guard), CODE_STAMP, REVIEW_STAMP
    ), (
        "a run its dissolved landing group released is held as refused under "
        f"unchanged stamps, so it is never judged on its own: {guard!r}"
    )


def test_an_ordinary_refusal_under_the_same_stamps_still_holds() -> None:
    assert queue_landing._refusal_holds(
        _refusal("review acceptance: a blocking finding or an incomplete record"),
        CODE_STAMP,
        REVIEW_STAMP,
    )
