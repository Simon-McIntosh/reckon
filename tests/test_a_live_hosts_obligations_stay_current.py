"""A live session host keeps its session's obligations current, and the hook
never asks that session to arm a second follower.

A session host owns the follower for its session. When the follower settles the
session holds no live registration, so the station's sweep, which enumerated
only live follower registrations, dropped the session from publication. Its
obligations record froze at whatever it last said — "no registration remains"
— while the session still owned a stored plan review with unanswered findings.
The prompt hook then read the aged record and told the coordinator to run
``reckon crew follow`` by hand, which is a second follower the one-follower
rule forbids.

This module drives the sweep for a synthesised project whose session has a live
host, a settled follower registration and a stored plan review with three
unanswered findings. Two ticks publish the record with the review's obligation,
the exported snapshot lists the session, and the hook names the host rather
than offering a manual follower command.

The negative control runs the same module at the unchanged base revision: the
record is never rewritten and the hook advises ``crew follow``.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import (
    follower_registration,
    obligation_snapshot,
    plan_review,
    station_obligations,
    station_store,
)
from reckon.hooks import coordinator_obligations

PROJECT = "live-host-fixture"
PLAN = "live-host-plan"
SESSION = "session-with-a-live-host"

_PLAN_HTML = """<html><head>
<meta name="docs-project" content="{project}">
<meta name="plan-slug" content="{slug}">
<meta name="plan-status" content="active">
<meta name="plan-version" content="1">
<meta name="plan-section-declarations" content='{{"s1": "implementable"}}'>
</head><body></body></html>
"""


@pytest.fixture()
def fleet(isolated_reckon_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A mounted project under an isolated configuration home."""
    home = isolated_reckon_home
    repo = tmp_path / "repo"
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "state" / PROJECT).mkdir(parents=True)
    (repo / "docs" / "plans" / f"{PLAN}.html").write_text(
        _PLAN_HTML.format(project=PROJECT, slug=PLAN), encoding="utf-8"
    )
    # The fleet state resolves the project's worktrees through the checkout the
    # mount points into, so the fixture is a git repository with one commit.
    subprocess.run(
        ["git", "init", "-q", str(repo)], check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        check=True,
        capture_output=True,
    )
    mounts = home / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8")
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    return {"home": home, "repo": repo}


def _store_review() -> None:
    """Store a plan review owned by the session with three unanswered findings."""
    plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 1,
            "rubric": "plan_review",
            "session": SESSION,
            "dispatched_at": "2026-11-01T00:00:00+00:00",
            "timestamp": "2026-11-01T00:00:00+00:00",
            "findings": [
                {"id": "f1", "type": "wiring"},
                {"id": "f2", "type": "wiring"},
                {"id": "f3", "type": "wiring"},
            ],
            "responses": {},
            "section_digests": {"s1": "digest-s1", "_document": "digest-doc"},
        }
    )


def _seed_stale_snapshot(now: datetime) -> None:
    """A snapshot the settled follower's producer left, aged and on old code.

    It reads ``follower-released``: the recorded producer is alive on this host
    so the seat is not consulted, but its code stamp differs and the session
    has no delivering follower, which is the state the incident met.
    """
    pid = os.getpid()
    start = obligation_snapshot.process_start_time(pid) or "0"
    document = {
        "project": PROJECT,
        "session": SESSION,
        "computed_at": (now - timedelta(hours=1)).isoformat(),
        "stream_offset": 0,
        "producer": {
            "pid": pid,
            "pid_start_time": start,
            "started_at": "",
            "code_stamp": "an-older-checkout",
        },
        "obligations": [],
        "acknowledged": [],
        "summary": {"count": 0, "oldest_age_seconds": 0, "unreconciled_runs": 0},
    }
    obligation_snapshot.write_snapshot(PROJECT, SESSION, document)


def _settled_registration() -> None:
    """A registration left behind by a follower the host has since settled."""
    with follower_registration.follower_registration(PROJECT, SESSION):
        pass


def _host_census(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Write a live host record naming the session and its settled follower."""
    pid = os.getpid()
    start = obligation_snapshot.process_start_time(pid) or "0"
    directory = home / "session-hosts"
    directory.mkdir(parents=True, exist_ok=True)
    record = {
        "pid": pid,
        "owner": {"pid": pid, "start_time": start},
        "children": [
            {
                "project": PROJECT,
                "session": SESSION,
                "pid": None,
                "settled_at": "2026-11-29T18:37:00+00:00",
            }
        ],
        "waiting_for_dispatch": True,
        "updated_at": "2026-11-29T18:37:00+00:00",
    }
    (directory / f"{pid}-{start}.json").write_text(
        json.dumps(record), encoding="utf-8"
    )
    monkeypatch.setenv("RECKON_SESSION_HOST_STATE_DIR", str(directory))
    monkeypatch.setenv("CLAUDE_PID", str(pid))
    return directory


def _tick(store, home: Path, moment: datetime) -> None:
    store.heartbeat(now=moment)
    station_obligations.publish(
        store, project=PROJECT, home=home, changed=True, now=moment
    )


def _prompt_output(fleet: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    coordinator_obligations._prompt(
        {
            "session_id": SESSION,
            "cwd": str(fleet["repo"] / "docs"),
            "hook_event_name": "UserPromptSubmit",
        }
    )
    return capsys.readouterr().out


def test_a_live_hosts_obligations_stay_current(
    fleet: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime.now(UTC)
    _store_review()
    _seed_stale_snapshot(now)
    _settled_registration()
    _host_census(fleet["home"], monkeypatch)

    station_root = tmp_path / "station"
    station_root.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(station_root))
    store = station_store.StationStore(station_root)
    home = obligation_snapshot.crew_home()

    assert store.read_obligation(SESSION) is None, "nothing is published before a tick"

    _tick(store, home, now)
    _tick(store, home, now + timedelta(seconds=5))

    stored = store.read_obligation(SESSION)
    emitted = _prompt_output(fleet, capsys)
    # The one assertion the negative control reports against: at the unchanged
    # base revision the record is never rewritten and the hook offers the
    # manual follower command, so the failure reports both facts at once.
    assert stored is not None and "crew follow" not in emitted, {
        "record_rewritten": stored is not None,
        "hook_advises_crew_follow": "crew follow" in emitted,
        "emitted": emitted,
    }
    document = stored["payload"]["document"]
    assert document["project"] == PROJECT
    rows = [
        row
        for row in document["obligations"]
        if row.get("kind") == "plan-review-unanswered"
    ]
    assert len(rows) == 1, document
    assert rows[0]["unanswered_count"] == 3, rows[0]
    assert sorted(rows[0]["finding_ids"]) == ["f1", "f2", "f3"], rows[0]

    answer = obligation_snapshot.read_station_answer(PROJECT, SESSION, now=now, home=home)
    assert answer is not None, "the session is listed in the exported snapshot"
    assert answer["payload"]["session"] == SESSION
    assert answer.get("stale") is False

    assert f"session host (pid {os.getpid()})" in emitted, emitted
    assert "plan-review-unanswered" in emitted or "unanswered finding" in emitted, emitted
