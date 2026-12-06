"""Unread stopped work is visible to the project without creating a debt."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import (
    lead_decisions,
    obligation_snapshot,
    promotion,
    recovery,
    recovery_classification,
    recovery_watch,
    runs,
    station,
    station_obligations,
    station_store,
)
from reckon.hooks.coordinator_obligations import _blocking_items, format_checklist
from tests.helpers.git import git

PROJECT = "reader-fixture"
SESSIONS = ("first-reader", "second-reader")
KIND = "stopped-runs-without-reader"
STOPPED = (
    "blocked",
    "blocked-upstream",
    "needs-help",
    "abandoned",
    "failed",
    "interrupted",
    "exited-unfinished",
    "unreadable",
    "cut-off",
    "ended-without-manifest",
    "launch-failed",
    "refused-at-admission",
    "unwritten",
    "stalled",
    "stopped",
)


@pytest.fixture
def fleet(tmp_path, monkeypatch, isolated_reckon_home):
    now = datetime.now(UTC)
    home = isolated_reckon_home / "crew"
    docs = tmp_path / "project" / "docs"
    (docs / "plans").mkdir(parents=True)
    mounts = isolated_reckon_home / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(docs)}))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    store = station_store.StationStore(tmp_path / "station")
    pointers, states = {}, {}
    monkeypatch.setattr(store, "tick", lambda **kwargs: None)
    monkeypatch.setattr(store, "classify_tick", lambda **kwargs: dict(states))
    monkeypatch.setattr(
        station_store.StationStore, "pointer_fields", lambda self: dict(pointers)
    )
    live = set(SESSIONS)
    monkeypatch.setattr(
        station_obligations,
        "follower_rows",
        lambda project: [
            {"session": session, "live": True} for session in sorted(live)
        ],
    )
    monkeypatch.setattr(
        station_obligations, "live_host_sessions", lambda project: set()
    )
    monkeypatch.setattr(station, "_sessions_to_sweep", lambda pointers: [])
    monkeypatch.setattr(
        station.recovery_watch, "_ledger_run_id_reader", lambda project: set
    )
    monkeypatch.setattr(
        recovery_classification,
        "_blocked_session_resolution",
        lambda *args: {"resolved": True, "session_id": "fixture", "source": "fixture"},
    )
    monkeypatch.setattr(recovery_watch, "_stall_wait_reason", lambda pointer: None)

    # Ordinary duties stay fixed while the real station duty worker compares
    # them with the classifier's recorded fleet on every tick.
    def publish(store, *, project, home, changed=True, now=None, submit=None):
        if submit is not None:
            submit(project, home=home, changed=changed, moment=now)

    monkeypatch.setattr(station_obligations, "publish", publish)
    for session in SESSIONS:
        document = obligation_snapshot.document_for(
            {
                "project": PROJECT,
                "session": session,
                "obligations": [],
                "acknowledged": [],
                "summary": {"count": 0},
            },
            computed_at=now,
            stream_offset=0,
            producer=station_obligations._station_producer(store),
            findings=[],
        )
        store.write_obligation(
            session, {"identity": session, "document": document}, changed_at=now
        )

    repo = tmp_path / "repository"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "commit", "-q", "--allow-empty", "-m", "test: seed fixture")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-q", "--allow-empty", "-m", "test: retained work")

    def add(run_id, classification="blocked"):
        directory = runs.run_dir(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        pointer = {
            "run_id": run_id,
            "project": PROJECT,
            "session": "ended-reader",
            "phase": "working",
            "process_alive": False,
            "manifest_path": str(directory / "manifest.md"),
            "log_path": str(directory / "stream.jsonl"),
            "stderr_path": str(directory / "stderr.log"),
            "worktree": str(tmp_path / "absent-tree"),
            "node": {"id": run_id, "plan": "fixture-plan", "time_budget": "20m"},
        }
        manifest = None
        stream = [{"type": "turn.started"}]
        end = None
        if classification in {"blocked", "failed", "needs-help"}:
            manifest = (
                "status: failed\n"
                if classification == "failed"
                else "status: blocked\n"
            )
            if classification == "blocked":
                pointer["admission_landing"] = {
                    "status": "refused",
                    "guard": "the delivered head's suite has failures",
                }
            if classification == "needs-help":
                manifest += (
                    "NEEDS-HELP: choose storage\ntried: both stores\n"
                    "options: keep or replace\nleaning: keep\ncost-if-wrong: rebuild\n"
                )
        elif classification in {
            "blocked-upstream",
            "launch-failed",
            "stopped",
            "held",
            "queued",
        }:
            pointer["phase"] = classification
        elif classification == "unreadable":
            manifest = "status: waiting\nwait_condition: missing probe\n"
        elif classification == "unwritten":
            manifest = "status: complete | blocked | failed\n"
        elif classification == "interrupted":
            end = {"signal": 15, "signal_name": "SIGTERM", "exit_code": -15}
        elif classification == "cut-off":
            pointer.update(dialect="omp", backend="fixture", command="omp")
            manifest = "status: in-progress\n"
            stream = [
                {
                    "type": "tool_execution_start",
                    "toolCallId": "call",
                    "toolName": "bash",
                    "args": {"command": "sleep 1200"},
                }
            ]
            end = {
                "exit_code": 0,
                "ended_during": "working",
                "last_record_type": "tool_execution_start",
            }
        elif classification in {"ended-without-manifest", "exited-unfinished"}:
            manifest = "status: in-progress\n"
            stream.append({"type": "result", "subtype": "success"})
            end = {"exit_code": 0, "last_record_type": "result"}
            if classification == "exited-unfinished":
                pointer.update(worktree=str(repo), base_sha=base)
        elif classification == "refused-at-admission":
            pointer.update(launch="cli", dialect="claude", argv=["claude", "-p"])
            usage = dict.fromkeys(
                (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                ),
                0,
            )
            stream = [
                {
                    "type": "assistant",
                    "error": "invalid_request",
                    "message": {
                        "model": "<synthetic>",
                        "usage": usage,
                        "content": [{"type": "text", "text": "Prompt is too long"}],
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "terminal_reason": "blocking_limit",
                    "is_error": True,
                    "num_turns": 1,
                    "duration_api_ms": 0,
                    "usage": usage,
                    "result": "Prompt is too long",
                },
            ]
        elif classification == "stalled":
            pointer["process_alive"] = True
        elif classification in {"delivered", "promoted-awaiting-landing"}:
            manifest = "status: complete\ncommits: none\n"
            if classification == "promoted-awaiting-landing":
                from reckon import ledger
                from reckon.crew import pending_landing

                head = git(
                    repo,
                    "commit-tree",
                    "HEAD^{tree}",
                    "-p",
                    "HEAD",
                    "-m",
                    "test: delivered work",
                )
                pointer.update(repo=str(repo), worktree=str(repo), base_sha=base)
                row_path = ledger.run_path(PROJECT, run_id, str(repo))
                row_path.parent.mkdir(parents=True, exist_ok=True)
                row_path.write_text(
                    json.dumps(
                        {"run_id": run_id, "project": PROJECT, "commits": [head]}
                    )
                )
                pending_landing.write_pending(run_id, PROJECT)
        elif classification != "abandoned":
            raise AssertionError(f"missing recipe for {classification}")
        if manifest:
            Path(pointer["manifest_path"]).write_text(manifest)
        log = Path(pointer["log_path"])
        log.write_text("".join(json.dumps(row) + "\n" for row in stream))
        if classification == "stalled":
            os.utime(log, (now.timestamp() - 1800,) * 2)
        if end:
            (directory / recovery.EXIT_RECORD_NAME).write_text(
                json.dumps(
                    {
                        "run_id": run_id,
                        "worker_pid": None,
                        "exited_at": now.isoformat(),
                        "stream_records_seen": len(stream),
                        **end,
                    }
                )
            )
        runs._write_json(runs.pointer_path(run_id), pointer)
        snapshot = recovery._watch_snapshot(
            pointer, moment=now.timestamp(), stall_seconds=900, cache={}
        )
        if classification == "promoted-awaiting-landing":
            assert snapshot["state"] == "complete", snapshot
            assert snapshot["promotion_recorded"] is True, snapshot
        elif classification != "delivered":
            assert snapshot["recovery_classification"] == classification, snapshot
        else:
            assert snapshot["state"] == "completed_unpromoted", snapshot
        pointers[run_id], states[run_id] = pointer, snapshot
        return pointer

    producer = station.Station(store, home=home, projects=lambda: {PROJECT: tmp_path})

    def tick(seconds=0):
        producer.tick(now=now + timedelta(seconds=seconds))
        producer.duties.drain(timeout=10)
        assert not producer.duties.in_flight(), "duty publication finished"

    yield store, tick, add, pointers, states, live, home
    producer.duties.drain(timeout=10)
    store.close()


def _document(store, session):
    return station_obligations.stored_document(store.read_obligation(session))


def _reports(store, session):
    return [
        row for row in _document(store, session)["obligations"] if row["kind"] == KIND
    ]


def _read(store, run_id):
    document = _document(store, SESSIONS[0])
    document["obligations"].append(
        {"kind": "blocked", "run_id": run_id, "age_seconds": 0}
    )
    document["summary"]["count"] = obligation_snapshot.owed_count(
        document["obligations"]
    )
    store.write_obligation(
        SESSIONS[0],
        {"identity": "reader", "document": document},
        changed_at=datetime.now(UTC),
    )


@pytest.mark.parametrize("classification", STOPPED)
def test_each_stopped_classification_is_named_until_another_reader_carries_it(
    fleet, classification
):
    store, tick, add, _, _, _, home = fleet
    add("r-read")
    _read(store, "r-read")
    add("r-unread")
    add("r-typed", classification)
    add("r-delivered", "delivered")
    add("r-promoted", "promoted-awaiting-landing")
    add("r-discarded")
    discard = promotion.discard_record_path("r-discarded")
    discard.write_text(
        json.dumps(
            {"run_id": "r-discarded", "discarded_at": datetime.now(UTC).isoformat()}
        )
    )
    assert promotion.discard_recorded("r-discarded"), "discard receipt is visible"
    tick()
    for session in SESSIONS:
        (report,) = _reports(store, session)
        assert report["run_ids"] == ["r-typed", "r-unread"]
        assert report["run_id"] in report["run_ids"]
        assert all(run in report["detail"] for run in report["run_ids"])
        assert report["informational"] is True
        assert report["owed"] is False
        assert obligation_snapshot.duty_is_owed(report) is False
        assert _blocking_items([report]) == [], "informational report permits stopping"
        checklist = format_checklist(_document(store, session), limit_resets=[])
        assert all(run in checklist for run in report["run_ids"]), checklist
        assert f"{int(session == SESSIONS[0])} outstanding" in checklist
        assert _document(store, session)["summary"]["count"] == int(
            session == SESSIONS[0]
        )
    assert _blocking_items([{"kind": "blocked", "run_id": "positive-control"}]), (
        "ordinary debt blocks"
    )
    before = store.read_obligation(SESSIONS[1])
    tick(1)
    assert store.read_obligation(SESSIONS[1]) == before, "report is not its own reader"
    _read(store, "r-unread")
    tick(2)
    assert _reports(store, SESSIONS[1])[0]["run_ids"] == ["r-typed"]
    _read(store, "r-typed")
    tick(3)
    assert all(not _reports(store, session) for session in SESSIONS)
    exported = json.loads(
        obligation_snapshot.station_snapshot_path(PROJECT, home=home).read_text()
    )
    assert all(
        not any(row["kind"] == KIND for row in doc["obligations"])
        for doc in exported["sessions"].values()
    )


def _lead_decision(**extra):
    return lead_decisions.record_decision(
        {
            "project": PROJECT,
            "session": SESSIONS[0],
            "plan": "transport",
            "section": "payload",
            "question": "Which route carries the work?",
            "context": "Both routes can carry this work.",
            "options": ["wait", "route"],
            "recommended": "route",
            "held_runs": ["r-unread"],
            "held_requests": [],
            "held_sections": [],
            **extra,
        }
    )


@pytest.mark.parametrize("bucket", ["decisions", "pending", "taken_and_reversible"])
def test_a_plan_answer_releases_the_decisions_reader(fleet, bucket):
    from reckon._plan_html import write_state
    from reckon.flight import mounted_project_docs

    store, tick, add, _, _, _, _ = fleet
    add("r-unread")
    tick()
    assert _reports(store, SESSIONS[1])[0]["run_ids"] == ["r-unread"]
    plan = mounted_project_docs()[PROJECT] / "plans" / "transport.html"

    def write_plan(choice):
        plan.write_text(
            write_state(
                "<html><head><title>Transport</title></head><body></body></html>",
                {
                    "slug": "transport",
                    "status": "active",
                    "decisions": {"route": {"title": "Which route?", "choice": choice}},
                },
            )
        )

    write_plan("")
    extra = (
        {"pending_on": {"run_id": "r-prerequisite"}}
        if bucket == "pending"
        else {
            "choice": "route",
            "reversible": True,
            "standing_rule": "Use an available route",
        }
        if bucket == "taken_and_reversible"
        else {}
    )
    decision = _lead_decision(decision_key="route", **extra)
    assert [row["id"] for row in lead_decisions.read_decisions(PROJECT)[bucket]] == [
        decision["id"]
    ]
    tick(1)
    assert all(not _reports(store, session) for session in SESSIONS)
    write_plan("route")
    assert lead_decisions._read_record(lead_decisions.decision_path(decision["id"]))[
        "choice"
    ] == extra.get("choice", "")
    view = lead_decisions.read_decisions(PROJECT)
    assert not any(
        view[key]
        for key in ("decisions", "pending", "taken_and_reversible", "plan_block")
    ), "the linked plan answer removes the decision from every visible list"
    tick(2)
    for session in SESSIONS:
        assert [row["run_ids"] for row in _reports(store, session)] == [["r-unread"]]


@pytest.mark.parametrize("reader", ["lead", "review", "repair", "landing"])
def test_a_decision_or_work_in_flight_is_a_reader(fleet, reader):
    store, tick, add, pointers, _, _, home = fleet
    pointer = add("r-unread")
    tick()
    assert _reports(store, SESSIONS[1])
    if reader == "lead":
        decision = _lead_decision()
        path = lead_decisions.decision_path(decision["id"])
        clear = path.unlink
    elif reader == "review":
        reviewer = {
            "run_id": "r-review",
            "project": PROJECT,
            "phase": "working",
            "node": {"id": "review", "role": "review"},
        }
        runs._write_json(runs.pointer_path("r-review"), reviewer)
        pointers["r-review"] = reviewer
        pointer["review_dispatch"] = {"status": "dispatched", "run_id": "r-review"}

        def clear():
            pointer.pop("review_dispatch")
    elif reader == "repair":
        pointer["repair_dispatch"] = {"status": "resumed", "round_id": "r-unread@abc"}
        pointer["process_alive"] = True

        def clear():
            pointer.update(process_alive=False)
    else:
        from reckon.crew.host_lease import HostLease

        lease = HostLease(
            home,
            promotion._promotion_lease_name("r-unread"),
            "fixture-host",
            os.getpid(),
            "",
        )
        assert lease.claim()
        clear = lease.release
    runs._write_json(runs.pointer_path("r-unread"), pointer)
    tick(1)
    assert all(not _reports(store, session) for session in SESSIONS)
    clear()
    runs._write_json(runs.pointer_path("r-unread"), pointer)
    tick(2)
    assert _reports(store, SESSIONS[1])[0]["run_ids"] == ["r-unread"]


@pytest.mark.parametrize(
    "classification", ["held", "queued", "delivered", "promoted-awaiting-landing"]
)
def test_work_awaiting_its_normal_progress_is_not_stopped(fleet, classification):
    store, tick, add, _, _, _, _ = fleet
    add("r-progress", classification)
    tick()
    assert all(not _reports(store, session) for session in SESSIONS)


def test_an_ended_sessions_duty_is_not_a_reader(fleet):
    store, tick, add, _, _, live, _ = fleet
    add("r-read")
    _read(store, "r-read")
    live.remove(SESSIONS[0])
    tick()
    assert _reports(store, SESSIONS[1])[0]["run_ids"] == ["r-read"]
