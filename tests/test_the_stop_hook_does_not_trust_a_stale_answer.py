"""A live station's retained duties have their own freshness bound."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from reckon.crew import obligation_snapshot, review, review_dispositions, station_store
from reckon.hooks import coordinator_obligations as hook

PROJECT = "retained-answer-fixture"
SESSION = "retained-answer-session"
RUN_ID = "run-retained-finding"
HEAD = "a" * 40


@pytest.fixture()
def retained(home, tmp_path, monkeypatch):
    """Retain one review finding while its disposition changes on disk."""
    moment = datetime.now(UTC)
    monkeypatch.setattr(obligation_snapshot, "_utc_now", lambda: moment)
    monkeypatch.setattr(hook, "snapshot_module", lambda: obligation_snapshot)
    monkeypatch.setattr(hook, "locate_sessions", lambda event: [(PROJECT, SESSION)])
    docs = tmp_path / "repo" / "docs"
    (docs / "state" / PROJECT).mkdir(parents=True)
    mounts = home / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(docs)}))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    pointer = obligation_snapshot.live_pointer_path(RUN_ID)
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(json.dumps({"run_id": RUN_ID, "phase": "complete"}))
    monkeypatch.setattr(
        review, "review_store_root", lambda base_dir=None: home / "reviews"
    )
    review.store_review(
        {
            **review.parse_review(
                "\n".join(
                    [f"SCORE {name}: 20" for name in review.REVIEW_DIMENSIONS]
                    + ["FINDING pkg/input.py:1 blocking: the input is unverified"]
                )
            ),
            "project": PROJECT,
            "reviewed_run_id": RUN_ID,
            "review_run_id": "review-retained-finding",
            "reviewed_base_sha": HEAD,
            "reviewed_head_sha": HEAD,
        }
    )
    calls = []

    def current(project, session):
        from reckon.crew import obligations

        calls.append((project, session))
        finding = obligations._open_review_finding(project, RUN_ID)
        items = (
            [{"kind": "review-refused", "run_id": RUN_ID, "age_seconds": 0}]
            if finding is not None
            else []
        )
        return {
            "project": project,
            "session": session,
            "obligations": items,
            "summary": {"count": len(items)},
        }

    monkeypatch.setattr(hook, "_obligations_view", lambda: current)
    payload = current(PROJECT, SESSION)
    assert payload["summary"]["count"] == 1, payload
    calls.clear()
    review_dispositions.record_finding_disposition(
        PROJECT,
        RUN_ID,
        0,
        kind="folded",
        node="input-validation",
        reviewed_head_sha=HEAD,
    )
    assert current(PROJECT, SESSION)["summary"]["count"] == 0
    calls.clear()
    store = station_store.StationStore(tmp_path / "station")
    monkeypatch.setattr(
        obligation_snapshot,
        "station_runtime_candidate",
        lambda **kwargs: (store.root, "fixture"),
    )

    def publish(age, *, source):
        stored = moment - timedelta(seconds=age)
        document = obligation_snapshot.document_for(
            {
                **payload,
                "stale": {
                    "stored_at": stored.timestamp(),
                    "age_seconds": age,
                    "reason": "project refresh is still reading inputs",
                },
            },
            computed_at=stored,
            stream_offset=0,
            producer={},
        )
        store.heartbeat(now=moment)
        if source == "station":
            store.write_obligation(
                SESSION,
                {"document": document, "identity": "retained"},
                changed_at=stored,
            )
        else:
            path = obligation_snapshot.station_snapshot_path(PROJECT)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "project": PROJECT,
                        "sessions": {SESSION: document},
                        "station": {"heartbeat": moment.isoformat()},
                    }
                )
            )
        answer = obligation_snapshot.read_station_answer(PROJECT, SESSION)
        assert answer is not None and answer["source"] == source, answer
        assert answer["stale"] is False and answer["answer_stale"] is True
        assert answer["payload"]["stale"]["age_seconds"] == age
        return answer

    try:
        yield publish, calls
    finally:
        store.close()


@pytest.mark.parametrize("source", ["station", "snapshot"])
def test_a_stale_retained_answer_does_not_block_on_a_disposed_finding(
    retained, capsys, source
):
    publish, calls = retained
    publish(obligation_snapshot.FRESHNESS_WINDOW_SECONDS + 1, source=source)

    assert hook._stop({}) == 0

    output = capsys.readouterr().out
    assert not output or json.loads(output).get("decision") != "block", output
    assert calls == [(PROJECT, SESSION)], (
        "the stop must read the disposed finding's current state"
    )


@pytest.mark.parametrize("source", ["station", "snapshot"])
def test_a_fresh_retained_answer_still_decides_the_stop(retained, capsys, source):
    publish, calls = retained
    publish(obligation_snapshot.FRESHNESS_WINDOW_SECONDS, source=source)

    assert hook._stop({}) == 0

    answer = json.loads(capsys.readouterr().out)
    assert answer["decision"] == "block", answer
    assert RUN_ID in answer["reason"]
    assert calls == [], "a retained answer within its bound must be used as it is"


def test_an_expired_retained_answer_uses_the_bounded_derivation(
    retained, capsys, monkeypatch
):
    publish, calls = retained
    publish(obligation_snapshot.FRESHNESS_WINDOW_SECONDS + 1, source="station")
    monkeypatch.setattr(hook, "stop_derivation_budget", lambda: 0)

    assert hook._stop({}) == 0

    answer = json.loads(capsys.readouterr().out)
    assert "decision" not in answer, answer
    assert "retained answer" in answer["systemMessage"]
    assert "stop budget" in answer["systemMessage"]
    assert calls == [], "an exhausted budget must not run the derivation"
