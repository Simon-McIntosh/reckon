# ruff: noqa: F811 - imported pytest fixture is injected by name.

"""A session's own harness decides attendance, independently of its follower."""

from __future__ import annotations

import json
import os
import socket
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import (
    forgotten_runs,
    harness_sessions,
    lost_session_work,
    lost_sessions,
    queue_admission,
    runs,
)
from reckon.crew.follower_registration import (
    _FollowerRegistration,
    follower_state,
    renew_follower_lease,
)
from tests.test_a_lost_sessions_reviews_retire import _age_pointer, _queued_review
from tests.test_a_queued_run_is_admitted import (
    PROJECT,
    _config_for,
    _lane_document,
    _queue,
    admit_repo,  # noqa: F401
)

ENDED = "ended-coordinator"
ACTIVE = "active-coordinator"
AGE_SECONDS = 80 * 3600


@pytest.fixture
def proxy_fleet(admit_repo, tmp_path, monkeypatch):
    """An ended harness with a proxy, and a live harness delivering to a file."""
    for name in (
        "RECKON_FOLLOWER_OWNER",
        "RECKON_SESSION_HOST_SETTLE",
        "RECKON_FOLLOWER_IMAGE_COMMIT",
        "RECKON_FOLLOWER_SOURCE_ROOT",
    ):
        monkeypatch.delenv(name, raising=False)
    stamp = time.time() - AGE_SECONDS
    absent_pid = int(Path("/proc/sys/kernel/pid_max").read_text().strip()) + 4096
    harness_dir = tmp_path / "harness"
    harness_dir.mkdir()
    monkeypatch.setenv("RECKON_HARNESS_SESSIONS_DIR", str(harness_dir))
    for session, pid in ((ENDED, absent_pid), (ACTIVE, os.getpid())):
        (harness_dir / f"{session}.json").write_text(
            json.dumps({"sessionId": session, "pid": pid, "name": session})
        )
        _queued_review(admit_repo, run_id=f"review-{session}", session=session)
        runs.queue_dispatch(
            _queue(
                admit_repo,
                run_id=f"implement-{session}",
                node_id=f"implement-{session}",
                session=session,
            )
        )
        for role in ("review", "implement"):
            _age_pointer(f"{role}-{session}", session=session, age_hours=80)
        directory = runs.run_dir(f"finished-{session}")
        directory.mkdir(parents=True)
        stream = directory / "stream.jsonl"
        stream.write_text('{"type":"assistant"}\n')
        manifest = directory / "manifest.md"
        manifest.write_text(f"node: finished-{session}\nstatus: complete\n")
        pointer = {
            "run_id": f"finished-{session}",
            "project": PROJECT,
            "session": session,
            "node": {
                "id": "finished",
                "plan": "plan-a",
                "section": "dispatch",
                "role": "implement",
            },
            "phase": "complete",
            "pid": absent_pid,
            "launcher_host": socket.gethostname(),
            "created_at": datetime.fromtimestamp(stamp, UTC).isoformat(),
            "log_path": str(stream),
            "manifest_path": str(manifest),
            "repo": str(admit_repo),
            "worktree": str(admit_repo),
            "base_sha": "",
        }
        runs._write_json(runs.pointer_path(pointer["run_id"]), pointer)
        for path in (stream, manifest, runs.pointer_path(pointer["run_id"])):
            os.utime(path, (stamp, stamp))

    proxy = _FollowerRegistration(PROJECT, ENDED, delivery="stream")
    file_reader = _FollowerRegistration(PROJECT, ACTIVE, delivery="file")
    assert proxy.acquire() and file_reader.acquire()
    try:
        for registration in (proxy, file_reader):
            os.utime(registration._handle.name, (stamp, stamp))
            renew_follower_lease(PROJECT, registration.session)
        assert follower_state(PROJECT, ENDED)["live"] is True
        assert follower_state(PROJECT, ACTIVE)["live"] is False
        addresses = harness_sessions.addresses([ENDED, ACTIVE])
        assert addresses[ENDED]["reachable"] is False
        assert addresses[ACTIVE]["reachable"] is True
        # A proxy can carry the ended id in both of the fallback readings.
        monkeypatch.setattr(
            lost_sessions,
            "live_process_sessions",
            lambda *_args, **_kw: {ENDED, ACTIVE},
        )
        monkeypatch.setattr(
            lost_sessions,
            "live_census_pairs",
            lambda: {(PROJECT, ENDED), (PROJECT, ACTIVE)},
        )
        yield admit_repo
    finally:
        proxy.release()
        file_reader.release()


def test_a_proxy_cannot_prevent_retirement_and_the_lead_decision(proxy_fleet):
    config, resolve = _config_for()
    config["roles"]["review"] = {}
    config["backends"]["clive"]["lane_document"] = str(
        _lane_document(proxy_fleet.parent, worker_slots=0)
    )
    result = queue_admission.admit_once(
        config_for=resolve,
        launcher=lambda *_a, **_kw: pytest.fail("no launch expected"),
    )
    assert result["retired_lost_session"] == [f"review-{ENDED}"], result
    assert not runs.pointer_path(f"review-{ENDED}").exists()
    assert runs.pointer_path(f"review-{ACTIVE}").exists()
    assert runs.pointer_path(f"implement-{ACTIVE}").exists()
    decisions = lost_session_work.open_decisions()
    assert [row["lost_session"] for row in decisions] == [ENDED]
    assert {row["run_id"] for row in decisions[0]["records"]} == {
        f"implement-{ENDED}",
        f"finished-{ENDED}",
    }


def test_the_ended_sessions_unattended_age_ignores_proxy_renewals(proxy_fleet):
    now = time.time()
    pointers = runs.list_live(project=PROJECT)
    ended = [p for p in pointers if p["session"] == ENDED]
    active = [p for p in pointers if p["session"] == ACTIVE]
    first = runs._unattended_seconds(PROJECT, ENDED, now_seconds=now, pointers=ended)
    renew_follower_lease(PROJECT, ENDED, now=now + 3600)
    later = runs._unattended_seconds(
        PROJECT, ENDED, now_seconds=now + 3600, pointers=ended
    )
    assert first >= AGE_SECONDS - 60
    assert later == pytest.approx(first + 3600)
    assert (
        runs._unattended_seconds(PROJECT, ACTIVE, now_seconds=now, pointers=active) == 0
    )
    assert lost_sessions.session_lost(PROJECT, ACTIVE, pointers=active)["lost"] is False


def test_the_forgotten_sweep_finds_only_the_ended_sessions_run(proxy_fleet):
    rows = forgotten_runs.forgotten_runs(PROJECT)
    assert [row["run_id"] for row in rows] == [f"finished-{ENDED}"]
    assert rows[0]["unattended_seconds"] >= AGE_SECONDS - 60


def test_a_process_carrying_another_session_does_not_attend_this_one(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RECKON_HARNESS_SESSIONS_DIR", str(tmp_path / "harness"))
    monkeypatch.setattr(
        lost_sessions, "live_process_sessions", lambda _sessions: {ACTIVE}
    )
    monkeypatch.setattr(lost_sessions, "live_census_pairs", set)
    assert lost_sessions.session_attended(PROJECT, ACTIVE) is True
    assert lost_sessions.session_attended(PROJECT, ENDED) is None
    old = datetime.fromtimestamp(time.time() - AGE_SECONDS, UTC).isoformat()
    answer = lost_sessions.session_lost(
        PROJECT,
        ENDED,
        pointers=[{"created_at": old}],
        live_sessions={ACTIVE},
        census_pairs=set(),
    )
    assert answer["lost"] is True
