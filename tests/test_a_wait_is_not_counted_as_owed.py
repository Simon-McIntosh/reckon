"""A wait no action of the session shortens is listed, never counted as owed.

A coordinator reads two things about one obligations list: the figure in the
header and the instruction to work the list down. A request parked on its
upstream section is a wait the lane's own admission pass ends; nothing the
session can run shortens it. Counting it in the header tells a session that
work is owed which it cannot do, and the reported reading was exactly that: a
line saying ``1 waiting, no action shortens them`` sitting under an
``outstanding`` figure that had counted it.

The wait is still listed, because a reader needs to see it. What changes is the
figure: it counts the duties the session owes, and the wait keeps its own line.

Every case builds a synthesised configuration home and repository, so no reader
reaches a real checkout or the operator's own crew home. The stop assertions
read :func:`_blocking_items`, the verdict the stop path itself reads: an empty
list is the hook allowing the stop, and a non-empty one blocks it. The
derived-view case uses the same derivation the fleet publishes from.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import runs
from reckon.crew.obligations import obligations as obligations_view
from reckon.hooks.coordinator_obligations import _blocking_items, format_checklist
from tests.helpers.git import git as _git

PROJECT = "owed-wait-fixture"
SESSION = "owed-wait-session"
OBSERVED_AT = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
WORK_INSTRUCTION = "work the list to empty"


@pytest.fixture()
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(home / "mounts.json"))
    return home


@pytest.fixture()
def repository(tmp_path: Path, config_home: Path) -> Path:
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "seed.txt"),
        ("commit", "-q", "-m", "test: seed owed-wait fixture"),
    ):
        _git(root, *arguments)
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _row(kind: str, *, run_id: str, age: int = 30, **extra: object) -> dict:
    """One duty row of the shape the snapshot hands the hook."""
    row = {
        "kind": kind,
        "run_id": run_id,
        "node": f"{run_id}-node",
        "age_seconds": age,
        "next_command": f"reckon crew resume --run {run_id}",
    }
    row.update(extra)
    return row


def _wait_row(**extra: object) -> dict:
    """A request waiting on its upstream: no command shortens it."""
    return _row("run-queued", run_id="run-awaiting-upstream", age=600, **extra)


def _payload(*rows: dict) -> dict:
    return {
        "project": PROJECT,
        "session": SESSION,
        "obligations": list(rows),
        "summary": {
            "count": len(rows),
            "oldest_age_seconds": max(
                (int(row["age_seconds"]) for row in rows), default=0
            ),
            "unreconciled_runs": 1,
        },
    }


def _rendered(payload: dict) -> str:
    return format_checklist(payload, limit_resets=[])


def _write_pointer(
    repository: Path,
    tmp_path: Path,
    *,
    run_id: str,
    phase: str,
) -> None:
    """Record one live pointer for the fixture session, in ``phase``."""
    root = tmp_path / "manifests"
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / f"{run_id}.md"
    manifest.write_text(f"node: {run_id}\nstatus: in-progress\n", encoding="utf-8")
    head = _git(repository, "rev-parse", "HEAD")
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repository),
            "worktree": str(repository),
            "base_sha": head,
            "process_alive": False,
            "role": "implement",
            "manifest_path": str(manifest),
            "phase": phase,
            "node": {
                "id": run_id,
                "plan": "fixture-plan",
                "section": "fixture-section",
                "time_budget": "20m",
                "write_paths": ["seed.txt"],
            },
        },
    )


def test_a_wait_alone_is_listed_and_counts_as_nothing_owed() -> None:
    """The reported reading: one wait, listed, and an outstanding figure of zero."""
    payload = _payload(_wait_row())

    rendered = _rendered(payload)
    lines = rendered.splitlines()

    assert "0 outstanding" in lines[0], rendered
    assert "no action shortens them" in rendered, rendered
    assert "run-queued 1" in rendered, rendered
    assert WORK_INSTRUCTION not in rendered, rendered

    assert _blocking_items(payload["obligations"]) == []


def test_an_actionable_item_is_counted_and_holds_the_stop() -> None:
    """Adding one duty the session owes moves the figure and blocks the stop.

    The wait is still listed beside it, so the count names only the duty it
    calls outstanding rather than the rows on the page.
    """
    blocked = _row("blocked", run_id="run-blocked", age=60)
    payload = _payload(_wait_row(), blocked)

    rendered = _rendered(payload)
    lines = rendered.splitlines()

    assert "1 outstanding" in lines[0], rendered
    assert "2 outstanding" not in rendered, rendered
    assert "no action shortens them" in rendered, rendered
    assert WORK_INSTRUCTION in rendered, rendered

    assert _blocking_items(payload["obligations"]) == [blocked]


def test_the_derived_view_counts_no_wait_as_owed(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The figure the fleet publishes excludes the wait, and the row is kept."""
    import reckon.crew.obligations as derivation

    monkeypatch.setattr(derivation, "_utc_now", lambda: OBSERVED_AT)
    _write_pointer(
        repository, tmp_path, run_id="run-awaiting-upstream", phase="awaiting-upstream"
    )

    view = obligations_view(PROJECT, SESSION)

    assert len(view["obligations"]) == 1, view["obligations"]
    (wait,) = view["obligations"]
    assert wait["kind"] == "run-queued", wait
    assert wait["owed"] is False, wait
    assert view["summary"]["count"] == 0, view["summary"]

    rendered = _rendered(view)
    assert "0 outstanding" in rendered.splitlines()[0], rendered
    assert _blocking_items(view["obligations"]) == []


def test_the_wait_vocabulary_has_one_implementation() -> None:
    """One owner for the rule, and the named kinds still say what it holds.

    The predicate and its vocabulary live in the snapshot module because the
    prompt hook loads that by path and must not import the derivation. The
    derivation re-exports the same objects, so a caller reading either module
    reaches one implementation; the named kinds are checked against the set so
    a renamed kind turns this red rather than letting the set and the rows
    drift apart.
    """
    import reckon.crew.obligations as derivation
    from reckon.crew import obligation_snapshot

    assert derivation.duty_is_owed is obligation_snapshot.duty_is_owed
    assert derivation.owed_count is obligation_snapshot.owed_count
    assert (
        derivation.NON_BLOCKING_DUTY_KINDS
        is obligation_snapshot.NON_BLOCKING_DUTY_KINDS
    )

    assert set(obligation_snapshot.NON_BLOCKING_DUTY_KINDS) == {
        derivation.REVIEW_QUEUED_DUTY_KIND,
        derivation.REVIEW_IN_FLIGHT_DUTY_KIND,
        derivation.QUEUED_RUN_DUTY_KIND,
        derivation.STALLED_RUN_DUTY_KIND,
        derivation.INDEX_LAG_DUTY_KIND,
        derivation.SCOPE_HELD_DUTY_KIND,
        derivation.REPAIR_ROUND_DUTY_KIND,
        derivation.ROUTE_DEFAULTED_DUTY_KIND,
        "unreadable-review-record",
        "node-disk-stale",
        "node-disk-missing",
        "node-disk-unreadable",
    }


def test_a_stamp_answers_before_a_kind_does() -> None:
    """The stamp is authoritative; an unstamped row takes the shared rule."""
    from reckon.hooks.coordinator_obligations import _row_is_actionable

    assert _row_is_actionable({**_wait_row(), "owed": False}) is False
    assert _row_is_actionable({**_wait_row(), "owed": True}) is True
    assert _row_is_actionable(_row("blocked", run_id="run-stamped", owed=True)) is True
    assert (
        _row_is_actionable(_row("blocked", run_id="run-stamped", owed=False)) is False
    )
    unstamped = _row("blocked", run_id="run-unstamped")
    assert _row_is_actionable(unstamped) is True
    assert _row_is_actionable(_wait_row()) is False


def test_the_station_recounts_only_the_duties_owed(
    repository: Path, tmp_path: Path
) -> None:
    """A raised sweep failure joins the owed count; the wait stays uncounted."""
    from reckon.crew import station_obligations

    _write_pointer(repository, tmp_path, run_id="run-sweep-failed", phase="working")
    payload = _payload(_wait_row())

    settled = station_obligations._with_sweep_failures(
        payload, [{"run_id": "run-sweep-failed", "error": "station sweep failed"}]
    )

    kinds = [row["kind"] for row in settled["obligations"]]
    assert kinds == ["run-queued", "sweep-failed"], kinds
    assert settled["summary"]["count"] == 1, settled["summary"]


def test_a_bounded_row_carries_no_stamp_and_still_counts() -> None:
    """The reply's 400-byte row leaves the stamp off; its kind still answers.

    A delivery-decision row is the one shape whose field set is bounded, so
    the classification cannot ride on it without breaking that bound. Every
    counter reads a row by its kind when no stamp is present, so the row is
    still counted as the duty it is.
    """
    import json

    from reckon.crew import obligations
    from reckon.hooks.coordinator_obligations import _row_is_actionable

    row = obligations._with_action_form(
        {
            "kind": "landing-refused",
            "run_id": "r-bounded",
            "age_seconds": 0,
            "reason": "review acceptance: a blocking finding",
            "next_command": "reckon crew complete --run r-bounded --gate passed --land",
            "_delivery_decision": "the-section",
        }
    )

    assert "owed" not in row, row
    assert len(json.dumps(row)) <= 400, row
    assert _row_is_actionable(row) is True
