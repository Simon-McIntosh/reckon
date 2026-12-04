"""Run ownership is enforced where the pane releases rows, across projects."""

from datetime import UTC, datetime

import pytest

from reckon.crew import lift_watch, ticker
from reckon.crew_follow_commands import follower_row_path

SESSION = "session-own"
PEER = "session-peer"


def _row(project, run_id, session, previous, current):
    return {
        "event": "transition",
        "project": project,
        "run_id": run_id,
        "node": run_id,
        "session": session,
        "from_state": previous,
        "to_state": current,
        "detail": "worker needs an answer" if current == "blocked" else "",
    }


@pytest.mark.parametrize("delivery", ["policy", "follower"])
def test_only_owned_runs_draw_across_projects_with_a_broadcast(delivery):
    def path():
        if delivery == "follower":
            return follower_row_path(session=SESSION, lift_claim=lambda *_: True)
        return ticker.PaneRowPath(own_session=SESSION, lift_claim=lambda *_: True)

    paths = {project: path() for project in ("alpha", "beta")}
    rows = []
    runs = (
        ("alpha", "own-alpha", SESSION),
        ("beta", "own-beta", SESSION),
        ("beta", "foreign-beta", PEER),
    )
    for previous, current, moment in (
        ("queued", "working", 0.0),
        ("working", "completed_unpromoted", 100.0),
    ):
        for project, run_id, session in runs:
            rows.extend(
                paths[project].feed(
                    _row(project, run_id, session, previous, current), now=moment
                )
            )
        for pane in paths.values():
            rows.extend(pane.flush(now=moment + 60.0))

    reset = lift_watch._reset_row(
        "beta",
        {
            "id": "reset-global",
            "group": "orchestrators",
            "session": "",
            "reason": "limits reset",
            "clock": "five_hour",
        },
        moment=datetime(2026, 12, 4, tzinfo=UTC),
    )
    rows.extend(paths["beta"].feed(reset, now=200.0))
    rows.extend(paths["beta"].flush(now=260.0))

    run_rows = [row for row in rows if row.get("run_id")]
    assert {(row["project"], row["run_id"]) for row in run_rows} >= {
        ("alpha", "own-alpha"),
        ("beta", "own-beta"),
    }
    assert all(row["session"] == SESSION for row in run_rows), run_rows
    assert {row["run_id"] for row in run_rows} == {"own-alpha", "own-beta"}
    for run_id in ("own-alpha", "own-beta"):
        assert {row["to_state"] for row in run_rows if row["run_id"] == run_id} == {
            "working",
            "completed_unpromoted",
        }
    assert any(row.get("to_state") == lift_watch.LIMIT_RESET for row in rows)
    rendered = [ticker.Ticker(color=False).render(row) for row in rows]
    assert any("own-alpha" in line for line in rendered)
    assert any("own-beta" in line for line in rendered)
    assert all("foreign-beta" not in line for line in rendered)


@pytest.mark.parametrize("delivery", ["policy", "follower"])
def test_a_run_without_an_owner_is_not_a_broadcast(delivery):
    pane = (
        follower_row_path(session=SESSION, lift_claim=lambda *_: True)
        if delivery == "follower"
        else ticker.PaneRowPath(own_session=SESSION, lift_claim=lambda *_: True)
    )
    row = _row("beta", "unattributed", "", "working", "completed_unpromoted")
    assert pane.feed(row, now=0.0) + pane.flush(now=60.0) == []


def test_explicit_observation_keeps_its_named_session():
    pane = follower_row_path(
        session=SESSION, observed=(PEER,), lift_claim=lambda *_: True
    )
    row = _row("beta", "observed-run", PEER, "working", "completed_unpromoted")
    rows = pane.feed(row, now=0.0) + pane.flush(now=60.0)
    assert [row["run_id"] for row in rows] == ["observed-run"]


def test_explicit_run_selection_restores_only_missing_ownership():
    pane = follower_row_path(
        session=SESSION, run_ids=("selected-run",), lift_claim=lambda *_: True
    )
    foreign = _row("beta", "selected-run", PEER, "working", "completed_unpromoted")
    assert pane.feed(foreign, now=0.0) + pane.flush(now=60.0) == []
    unknown = _row("beta", "unselected-run", "", "working", "completed_unpromoted")
    assert pane.feed(unknown, now=100.0) + pane.flush(now=160.0) == []
    own = _row("beta", "selected-run", "", "working", "completed_unpromoted")
    rows = pane.feed(own, now=200.0) + pane.flush(now=260.0)
    assert [row["run_id"] for row in rows] == ["selected-run"]
    assert rows[0]["session"] == SESSION
    assert own["session"] == ""
