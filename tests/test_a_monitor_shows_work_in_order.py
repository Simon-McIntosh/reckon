"""The Monitor stream shows the work, not the reviews' churn, in event order.

A coordinator reading the pane follows the work it dispatched. A review is not
separate work: it is a state the dispatched run is in, so its progress is drawn
on that run's own row and adds none of its own. A plan review is news only
where it stored findings the plan left unanswered — a clean review tells the
coordinator nothing — and it draws the one row reporting the findings are
ready. Finally, the stream carries each event in the order it happened, so a
halt recorded before a run lands cannot reach the reader after the landing and
read as a fresh failure of work that has finished.

The first test drives one recorded sequence through the pane's row policy. It
covers two reviews of one run, a clean plan review, a plan review with two
unanswered findings, and a halt recorded before a landing but delivered after
it. The second replays the committed stream file, so the row the policy prints
for an implement run is counted against a real sequence and not only against a
fixture's idea of one.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from reckon.crew import ticker

# The row field a plan review carries its unanswered finding count on. Read
# through the module so the recorded sequence can be replayed against an image
# that predates the field, which is what the negative control does.
FINDINGS_FIELD = getattr(ticker, "PLAN_REVIEW_FINDINGS_FIELD", "open_findings")

SESSION = "s-own"
IMPL = "r-impl-1"
IMPL_NODE = "impl-node"
CODE_REVIEW = "r-code-review-1"
CODE_REVIEW_NODE = f"review-of-{IMPL}-0123456789ab"
FIGURE_REVIEW = "r-figure-review-1"
FIGURE_REVIEW_NODE = f"review-of-{IMPL}-abcdef012345"
CLEAN_PLAN_REVIEW = "r-plan-review-clean"
CLEAN_PLAN_REVIEW_NODE = "plan-review-of-a-plan"
FINDINGS_PLAN_REVIEW = "r-plan-review-findings"
FINDINGS_PLAN_REVIEW_NODE = "plan-review-of-a-plan"

STREAM = (
    Path(__file__).resolve().parent.parent
    / "docs/evidence/fragments/queued-work-needs-no-workaround/s57-monitor-stream.txt"
)


def _row(run_id: str, node: str, from_state, to_state, **overrides):
    row = {
        "event": "transition",
        "run_id": run_id,
        "node": node,
        "session": SESSION,
        "from_state": from_state,
        "to_state": to_state,
    }
    row.update(overrides)
    return row


def _run_review(run_id: str, node: str, from_state, to_state, **overrides):
    """A review run's row, naming the run it reads as the producer writes it."""
    return _row(
        run_id,
        node,
        from_state,
        to_state,
        reviewed_run_id=IMPL,
        reviewed_node=IMPL_NODE,
        role="review",
        **overrides,
    )


def _print(sequence):
    """Feed timed events through one pane and return every row printed."""
    path = ticker.PaneRowPath(own_session=SESSION)
    printed = []
    for moment, event in sequence:
        printed.extend(path.flush(now=moment))
        printed.extend(path.feed(event, now=moment))
    printed.extend(path.flush(now=1e9))
    return printed


def _words(rows):
    return [ticker._pane_word(row) for row in rows]


RECORDED_SENTENCE = (
    "at the base revision, the same sequence prints separate review rows and "
    "the late help row"
)


def _sequence():
    """The recorded sequence: one dispatch, two reviews of it, two plan reviews.

    Each pair is ``(delivered at, event)``. The halt row carries an observation
    time before the run's landing and is fed after it, which is the delivery
    order a lagging follower sees when a hold releases late.
    """
    return [
        (0.0, _row(IMPL, IMPL_NODE, None, "dispatched")),
        (5.0, _row(IMPL, IMPL_NODE, "dispatched", "starting")),
        (10.0, _row(IMPL, IMPL_NODE, "starting", "working")),
        (30.0, _row(IMPL, IMPL_NODE, "working", "complete")),
        # The code review of the dispatched run: its progress belongs on the
        # dispatched run's own row.
        (70.0, _run_review(CODE_REVIEW, CODE_REVIEW_NODE, None, "dispatched")),
        (75.0, _run_review(CODE_REVIEW, CODE_REVIEW_NODE, "dispatched", "starting")),
        (80.0, _run_review(CODE_REVIEW, CODE_REVIEW_NODE, "starting", "working")),
        (120.0, _run_review(CODE_REVIEW, CODE_REVIEW_NODE, "working", "complete")),
        (120.0, _run_review(CODE_REVIEW, CODE_REVIEW_NODE, "working", "recorded")),
        # A second review of the same run — the figure review — starts while
        # the run is already drawn in review, and adds no row either.
        (160.0, _run_review(FIGURE_REVIEW, FIGURE_REVIEW_NODE, None, "dispatched")),
        (140.0, _run_review(FIGURE_REVIEW, FIGURE_REVIEW_NODE, "starting", "working")),
        (160.0, _run_review(FIGURE_REVIEW, FIGURE_REVIEW_NODE, "working", "recorded")),
        # A plan review that stored no findings: nothing to tell the
        # coordinator, so no row at all.
        (
            180.0,
            _row(
                CLEAN_PLAN_REVIEW,
                CLEAN_PLAN_REVIEW_NODE,
                None,
                "dispatched",
                role="review",
                **{FINDINGS_FIELD: 0},
            ),
        ),
        (
            200.0,
            _row(
                CLEAN_PLAN_REVIEW,
                CLEAN_PLAN_REVIEW_NODE,
                "working",
                "recorded",
                role="review",
                **{FINDINGS_FIELD: 0},
            ),
        ),
        # A plan review that stored two unanswered findings: one row.
        (
            220.0,
            _row(
                FINDINGS_PLAN_REVIEW,
                FINDINGS_PLAN_REVIEW_NODE,
                None,
                "dispatched",
                role="review",
                **{FINDINGS_FIELD: 2},
            ),
        ),
        (
            240.0,
            _row(
                FINDINGS_PLAN_REVIEW,
                FINDINGS_PLAN_REVIEW_NODE,
                "working",
                "recorded",
                role="review",
                **{FINDINGS_FIELD: 2},
            ),
        ),
        # The dispatched run lands.
        (270.0, _row(IMPL, IMPL_NODE, "complete", "recorded")),
        # A halt the run reported before it landed, delivered after the
        # landing: it reports a state the landing already superseded.
        (
            310.0,
            _row(
                IMPL,
                IMPL_NODE,
                "complete",
                "blocked",
                detail="shot 1450 needs the operator",
                observed_at="2026-11-29T18:04:30Z",
            ),
        ),
    ]


def test_the_pane_shows_the_dispatch_and_draws_its_reviews_on_its_row() -> None:
    printed = _print(_sequence())
    words = _words(printed)

    # At the base revision this sequence draws separate rows for each review's
    # delivery and landing and a late halt row after the landing row; this
    # test's negative control is that sentence, reproduced in the gate log.
    assert words == ["working", "delivered", "in review", "landed", "landed"], (
        f"{RECORDED_SENTENCE}; got {words!r}"
    )

    # The one in-review row is the dispatched run's own, so a reader follows
    # the review on the row of the work it reads.
    assert [row.get("run_id") for row in printed] == [
        IMPL,
        IMPL,
        IMPL,
        FINDINGS_PLAN_REVIEW,
        IMPL,
    ], [row.get("run_id") for row in printed]
    assert printed[2].get("node") == IMPL_NODE, printed[2].get("node")
    assert printed[2].get("review_run_id") == CODE_REVIEW, printed[2].get(
        "review_run_id"
    )

    # Neither review run contributes a row of its own, however far it runs.
    review_rows = [
        row for row in printed if row.get("run_id") in (CODE_REVIEW, FIGURE_REVIEW)
    ]
    assert review_rows == [], _words(review_rows)

    # The clean plan review prints nothing; the findings-bearing one prints
    # exactly the row that says its findings are ready.
    clean = [row for row in printed if row.get("run_id") == CLEAN_PLAN_REVIEW]
    assert clean == [], _words(printed)


def test_the_rows_follow_the_order_of_the_events_they_report() -> None:
    printed = _print(_sequence())
    findings = next(row for row in printed if row.get("run_id") == FINDINGS_PLAN_REVIEW)
    landing = [row for row in printed if row.get("run_id") == IMPL][-1]

    # The plan review stored its findings before the run landed, and the pane
    # draws them in that order.
    assert printed.index(findings) < printed.index(landing)

    # The halt was recorded before the landing (its observation time is
    # earlier) and delivered after it, and the stream carries no halt row at
    # all.
    assert "help" not in _words(printed), _words(printed)


# The live path: a plan review's transition rows name the review and nothing
# about its record, so the follower attaches the unanswered count it reads from
# the store the dispatch gate reads. These tests drive that follower helper and
# the policy together, against a review store of their own.
PLAN = "a-plan"
PLAN_REVIEW_RUN = f"r-plan-review-of-{PLAN}"
PLAN_REVIEW_NODE = f"plan-review-of-{PLAN}"


def _stored_review(tmp_path, monkeypatch, *, unanswered: int) -> None:
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    from reckon.crew import plan_review

    plan_review.store_plan_review(
        {
            "project": "proj",
            "plan_slug": PLAN,
            "plan_version": 1,
            "reviewed_revision": "abc1234",
            "findings": [{"id": f"F{index + 1}"} for index in range(unanswered)],
            "responses": {},
            "review_run_id": PLAN_REVIEW_RUN,
        }
    )


def _live_plan_review_rows(run_id: str = PLAN_REVIEW_RUN):
    """The station's rows for one plan review, carrying no findings count."""
    return [
        (0.0, _row(run_id, PLAN_REVIEW_NODE, None, "dispatched", project="proj")),
        (
            10.0,
            _row(run_id, PLAN_REVIEW_NODE, "dispatched", "working", project="proj"),
        ),
        (60.0, _row(run_id, PLAN_REVIEW_NODE, "working", "recorded", project="proj")),
    ]


def _follow_and_print(rows, *, enrich: bool):
    from reckon import crew_follow_commands as follow

    path = ticker.PaneRowPath(own_session=SESSION)
    printed: list[dict] = []
    for moment, event in rows:
        delivered = follow._with_stored_findings_count(event) if enrich else event
        printed.extend(path.feed(delivered, now=moment))
    printed.extend(path.flush(now=1e9))
    return printed


def test_a_clean_stored_plan_review_prints_nothing(tmp_path, monkeypatch) -> None:
    _stored_review(tmp_path, monkeypatch, unanswered=0)

    printed = _follow_and_print(_live_plan_review_rows(), enrich=True)

    assert printed == [], _words(printed)


def test_a_stored_plan_review_with_findings_prints_its_landing(
    tmp_path, monkeypatch
) -> None:
    _stored_review(tmp_path, monkeypatch, unanswered=2)

    printed = _follow_and_print(_live_plan_review_rows(), enrich=True)

    # The one row is its landing: the store holds findings the coordinator must
    # read, and the launch before it says nothing the landing does not.
    assert _words(printed) == ["landed"], _words(printed)
    assert printed[0].get("run_id") == PLAN_REVIEW_RUN


def test_without_the_stored_count_a_clean_review_is_drawn(
    tmp_path, monkeypatch
) -> None:
    """The unenriched rows are this change's negative control on the live path."""
    _stored_review(tmp_path, monkeypatch, unanswered=0)

    printed = _follow_and_print(_live_plan_review_rows(), enrich=False)

    assert _words(printed) == ["working", "landed"], _words(printed)


# The committed stream file is the pane's own rendered output, so its rows are
# parsed back into the events the policy reads. The pane's job cell drops the
# review prefix from a review run's node; a review row is therefore rebuilt
# with the reviewed run named, as the producer writes it, so the policy sees
# the same relation the live fleet carries.
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_ROW = re.compile(r"^(\d\d):(\d\d):(\d\d)\s+(\S+)\s+(.*?)\s{2,}(\S.*?)\s{2,}")


def _replayed_events() -> list[dict]:
    events: list[dict] = []
    day = 0
    previous = None
    for line in STREAM.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("[stderr]"):
            continue
        match = _ROW.match(_ANSI.sub("", line))
        if not match:
            continue
        hour, minute, second, role, job, transition = match.groups()
        if "→" in transition:
            left, right = (part.strip() for part in transition.split("→"))
        else:
            left, right = "", transition.strip()
        moment = int(hour) * 3600 + int(minute) * 60 + int(second)
        if previous is not None and moment < previous - 6 * 3600:
            day += 1
        previous = moment
        events.append(
            {
                "event": "transition",
                "run_id": f"{role}:{job}",
                "node": job,
                "role": role,
                "session": SESSION,
                "from_state": None if (not left or left == "new") else left,
                "to_state": right,
                "observed_at": f"2026-11-29T{hour}:{minute}:{second}Z",
                "_epoch": day * 86400 + moment,
            }
        )
    return events


def test_the_recorded_stream_prints_one_row_per_implement_state_change() -> None:
    events = _replayed_events()
    assert events, f"the committed stream parses to no rows: {STREAM} holds none"

    rows = ticker.replay_row_policy(
        events, own_session=SESSION, clock=lambda event: event["_epoch"]
    )
    implement = [row for row in rows if row.get("role") == "implement"]
    assert implement, "the stream holds implement rows and the pane draws them"

    keys = [(row.get("run_id"), row.get("to_state")) for row in implement]
    assert len(keys) == len(set(keys)), (
        "a monitor shows work, not review churn: an implement run's state "
        f"change is drawn once; got {[k for k, n in Counter(keys).items() if n > 1]!r}"
    )

    recorded = {
        (event["run_id"], event["to_state"])
        for event in events
        if event.get("role") == "implement"
    }
    assert set(keys) <= recorded, set(keys) - recorded
