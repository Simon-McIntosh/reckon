"""A promoted plan review retains its composing session in coordinator history."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon import crew, flight, ledger, run_store
from reckon.crew import dispatch_batch, plan_coordinator, recovery, review, runs
from tests.helpers.git import git
from tests.test_review_plan_command import CONFIG
from tests.test_review_plan_command import project as project  # noqa: PLC0414

SESSION = "review-composer"


def _prepare_plan(repo: Path, path: Path) -> None:
    path.write_text(
        path.read_text()
        .replace(
            "</head>",
            '<meta name="plan-sprint" content="isolated-sprint">'
            '<meta name="plan-section-declarations" '
            'content=\'{"delivery":"implementable","verification":"implementable"}\'>'
            "</head>",
        )
        .replace(
            "<p>Extend the existing mechanism.</p>",
            "<p>Extend the existing mechanism.</p>"
            "<p><strong>Done when</strong> the delivery check passes.</p>",
        )
        .replace(
            "</body>",
            '<h2 id="verification">Verification</h2>'
            "<p>Verify the existing mechanism.</p>"
            "<p><strong>Done when</strong> the verification check passes.</p></body>",
        )
    )
    ledger_file = ledger.ledger_path("sample", root=repo)
    ledger_file.parent.mkdir(parents=True, exist_ok=True)
    ledger_file.write_text(json.dumps({"data": {"runs": []}}))
    ledger_relative = str(ledger_file.relative_to(repo))
    git(repo, "add", "docs/plans/fixture.html", ledger_relative)
    git(
        repo,
        "commit",
        "-qm",
        "test: define plan sections",
        "-m",
        "Exercise whole-plan ownership.",
    )
    git(repo, "rm", ledger_relative)
    git(
        repo,
        "commit",
        "-qm",
        "test: retire ledger projection",
        "-m",
        "Promotion writes only the durable store.",
    )


def _resolution(repo: Path) -> dict:
    return plan_coordinator.resolve_plan_coordinators("sample", root=repo)["plans"][
        "fixture"
    ]


@pytest.mark.parametrize("session", [SESSION, dispatch_batch.ADMISSION_SERVICE_SESSION])
def test_promoted_review_preserves_coordinator(project, monkeypatch, session):
    _, repo, path = project
    monkeypatch.setattr(
        flight, "resolve", lambda *a, **k: SimpleNamespace(config=CONFIG)
    )
    _prepare_plan(repo, path)
    dispatch = importlib.import_module("reckon.crew.dispatch")
    base = git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(
        dispatch,
        "_create_worktree",
        lambda *args: {"path": str(repo), "base": "HEAD", "base_sha": base},
    )
    subject = recovery.plan_review_subject(
        "sample", "fixture", session, rubric="content"
    )
    composed = recovery.dispatch_review_for_run(subject, config=CONFIG)
    assert composed["dispatched"] is True, composed
    run_id = composed["review_run_id"]
    expected = SESSION if session == SESSION else None
    before = _resolution(repo)
    assert before["coordinator"] == expected, before
    pointer = runs.read_pointer(run_id)
    report = next(
        Path(item) / "report.md"
        for item in pointer["node"]["write_paths"]
        if Path(item).is_dir()
    )
    Path(pointer["manifest_path"]).write_text(
        f"node: {pointer['node']['id']}\nstatus: complete\n"
    )
    report.write_text(
        "".join(f"RUBRIC {item}: passes\n" for item in review.PLAN_REVIEW_ITEMS)
    )
    runs._write_json(
        runs.run_dir(run_id) / "exit.json", {"run_id": run_id, "exit_code": 0}
    )

    result = crew.complete(run_id, gate="not-run", root=repo, promoted_by="review-self")
    assert result["run_id"] == run_id, result
    assert not runs.pointer_path(run_id).exists()
    stored = run_store.stored_run_rows("sample", run_ids=[run_id])
    assert len(stored) == 1, stored
    assert stored[0]["session"] == session
    assert ledger.run_rows_from_documents("sample", root=repo) == []
    after = _resolution(repo)
    preview = dispatch_batch.queue_plan(
        "sample",
        "fixture",
        session=session,
        repo_root=repo,
        config_for=lambda _: {**CONFIG, "plan_review_gate": "enforce"},
        dry_run=True,
    )
    print(
        json.dumps(
            {
                "session": session,
                "before": before,
                "after": after,
                "stored_run_id": stored[0]["run_id"],
                "dispatch": preview,
            },
            sort_keys=True,
        )
    )
    assert after["coordinator"] == expected, after
    if session == SESSION:
        assert len(preview["results"]) == 2, preview
        assert all(
            row.get("queue_answer") == dispatch_batch.QUEUE_ANSWER_REVIEW
            for row in preview["results"]
        ), preview


def test_stored_history_is_bounded_and_live_pointer_wins(project, monkeypatch):
    monkeypatch.setattr(
        flight, "resolve", lambda *a, **k: SimpleNamespace(config=CONFIG)
    )
    _, repo, _ = project
    now = datetime.now(UTC)
    with run_store.RunStore() as store:
        for run_id, session, age in (
            ("expired", "expired-session", timedelta(days=9)),
            ("recent", SESSION, timedelta(minutes=5)),
        ):
            instant = (now - age).isoformat()
            store.sync_run(
                "sample",
                ledger.build_record(
                    run_id=run_id,
                    plan="fixture",
                    node="review-of-fixture",
                    session=session,
                    dispatched_at=instant,
                    completed_at=instant,
                    gate="passed",
                ),
            )
    assert len(run_store.stored_run_rows("sample")) == 2
    rows = plan_coordinator._run_rows(
        "sample",
        repo,
        [],
        modified_since=(now - timedelta(days=8)).timestamp(),
    )
    assert set(rows) == {"recent"}, rows
    assert _resolution(repo)["coordinator"] == SESSION
    live = {
        "run_id": "recent",
        "session": "live-session",
        "plan": "fixture",
        "created_at": now.isoformat(),
    }
    resolved = plan_coordinator.resolve_plan_coordinators(
        "sample",
        root=repo,
        now=now,
        pointers=[live],
    )
    assert resolved["plans"]["fixture"]["coordinator"] == "live-session"


@pytest.mark.parametrize("registered", [True, False])
def test_explicit_checkout_keeps_its_own_history(project, tmp_path, registered):
    home, repo, _ = project
    other = tmp_path / "other-checkout"
    plans = other / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / "fixture.html").write_text(
        '<html><head><meta name="plan-owner" content="Fixture owner"></head></html>'
    )
    instant = datetime.now(UTC).isoformat()
    local_row = {
        "run_id": "local-run",
        "plan": "fixture",
        "session": "local-session",
        "dispatched_at": instant,
        "completed_at": instant,
    }
    ledger.run_path("sample", "local-run", root=other).parent.mkdir(parents=True)
    ledger.write_run_file("sample", local_row, root=other)
    with run_store.RunStore() as store:
        store.sync_run(
            "sample",
            {
                **local_row,
                "run_id": "foreign-run",
                "session": "foreign-session",
            },
        )
    assert run_store.stored_run_exists("sample")
    assert _resolution(repo)["coordinator"] == "foreign-session"
    if not registered:
        (home / "mounts.json").write_text("{}")
    assert _resolution(other)["coordinator"] == "local-session"
