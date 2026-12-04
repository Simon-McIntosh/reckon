"""An answered plan-review finding leaves a held obligations answer at once.

The station derives a session's unanswered plan-review findings on its tick and
serves that answer until the next one, which can be minutes away. A coordinator
who answered every finding was still shown them, and still blocked at stop, for
the whole interval, and could not tell a lagging list from a lost answer.

Each such row names the stored review file every finding was read from, and the
read that every consumer of a held answer goes through re-reads those files. The
test holds a payload naming two findings, answers one in the review file, and
asserts the read drops it, then answers the other and asserts the row is gone.
A review file that cannot be read keeps the row as it was held.
"""

from __future__ import annotations

import json
from pathlib import Path

from reckon.crew import obligation_snapshot

PLAN = "alpha"


def _review(path: Path, responses: dict) -> None:
    path.write_text(
        json.dumps(
            {
                "plan_slug": PLAN,
                "findings": [{"id": "wiring-1"}, {"id": "done_when-1"}],
                "responses": responses,
            }
        ),
        encoding="utf-8",
    )


def _payload(path: Path) -> dict:
    return {
        "project": "sample",
        "session": "s",
        "summary": {"count": 1, "oldest_age_seconds": 60},
        "obligations": [
            {
                "kind": "plan-review-unanswered",
                "run_id": "r-review",
                "plan": PLAN,
                "finding_ids": ["wiring-1", "done_when-1"],
                "unanswered_count": 2,
                "age_seconds": 60,
                "reason": f"2 unanswered finding(s) on the stored review of plan {PLAN}",
                "next_command": (
                    f"reckon crew review --project sample --plan {PLAN} "
                    "--answer wiring-1 --acted (or --declined '<reason>' or --carried)"
                ),
                obligation_snapshot.PLAN_REVIEW_FINDINGS_BY_RECORD: {
                    str(path): ["wiring-1", "done_when-1"]
                },
            }
        ],
    }


def test_an_answer_stored_after_the_snapshot_is_honoured(tmp_path: Path) -> None:
    review = tmp_path / "review.json"
    _review(review, {})
    held = _payload(review)

    unchanged = obligation_snapshot.without_departed_run_duties(held)
    assert len(unchanged["obligations"]) == 1
    assert unchanged["obligations"][0]["unanswered_count"] == 2

    _review(review, {"wiring-1": {"action": "acted"}})
    narrowed = obligation_snapshot.without_departed_run_duties(held)
    row = narrowed["obligations"][0]
    assert row["finding_ids"] == ["done_when-1"]
    assert row["unanswered_count"] == 1
    assert "--answer done_when-1 " in row["next_command"]
    assert narrowed["summary"]["count"] == 1

    _review(
        review,
        {"wiring-1": {"action": "acted"}, "done_when-1": {"action": "carried"}},
    )
    cleared = obligation_snapshot.without_departed_run_duties(held)
    assert cleared["obligations"] == []
    assert cleared["summary"]["count"] == 0


def test_an_unreadable_review_keeps_the_held_row(tmp_path: Path) -> None:
    held = _payload(tmp_path / "missing.json")

    kept = obligation_snapshot.without_departed_run_duties(held)

    assert kept["obligations"] == held["obligations"]
