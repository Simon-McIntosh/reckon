"""Stored duties follow review answers without waiting for a project sweep."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from reckon.crew import (
    obligation_snapshot,
    obligations,
    plan_review,
    review,
    review_dispositions,
    runs,
    station,
    station_obligations,
    station_store,
)
from reckon.hooks import coordinator_obligations as hook

PROJECT = "stored-input-fixture"
SESSION = "coordinator-input-fixture"
RUN = "run-input-fixture"
PLAN = "input-validation"
HEAD = "a" * 40
ORIGIN = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture()
def retained(home, tmp_path, monkeypatch):
    docs = tmp_path / "repo" / "docs"
    docs.mkdir(parents=True)
    mounts = home / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(docs)}))
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    moment = [ORIGIN]
    monkeypatch.setattr(obligation_snapshot, "_utc_now", lambda: moment[0])
    monkeypatch.setattr(hook, "snapshot_module", lambda: obligation_snapshot)
    monkeypatch.setattr(hook, "locate_sessions", lambda event: [(PROJECT, SESSION)])
    monkeypatch.setattr(
        hook,
        "_obligations_view",
        lambda: pytest.fail("the hook must use the stored answer"),
    )
    pointer = runs.pointer_path(RUN)
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(
        json.dumps({"run_id": RUN, "project": PROJECT, "session": SESSION})
    )
    monkeypatch.setattr(
        station_obligations,
        "follower_rows",
        lambda project: [{"session": SESSION, "live": True}],
    )
    monkeypatch.setattr(
        station_obligations, "live_host_sessions", lambda project: set()
    )
    monkeypatch.setattr(station_obligations, "_station_producer", lambda store: {})
    monkeypatch.setattr(
        obligations, "report_unread_stopped_runs", lambda *a, **k: False
    )
    store = station_store.StationStore(tmp_path / "station")
    monkeypatch.setattr(
        obligation_snapshot,
        "station_runtime_candidate",
        lambda **kwargs: (store.root, "fixture"),
    )
    sweep_requests = []
    node = station.Station(
        store,
        home=home / "crew",
        projects=lambda: {PROJECT: docs},
        clock=lambda: moment[0],
        sweeps=SimpleNamespace(
            request=lambda *args, **kwargs: sweep_requests.append(kwargs)
        ),
    )
    monkeypatch.setattr(node.reflex, "_list", lambda: [json.loads(pointer.read_text())])
    try:
        yield SimpleNamespace(
            home=home / "crew",
            store=store,
            node=node,
            moment=moment,
            sweep_requests=sweep_requests,
            pointer=pointer,
        )
    finally:
        node.duties.drain(timeout=10)
        assert not node.duties.in_flight()
        store.close()


def _derive_only(monkeypatch, rows):
    """Keep the duty under test real while excluding unrelated fleet populations."""
    monkeypatch.setattr(
        obligation_snapshot,
        "fleet_state",
        lambda *args, **kwargs: SimpleNamespace(findings=[]),
    )
    monkeypatch.setattr(
        obligation_snapshot,
        "payload_for",
        lambda state, session: {
            "project": PROJECT,
            "session": session,
            "obligations": rows(),
            "summary": {"count": len(rows())},
        },
    )


def _stored(retained):
    return station_obligations.stored_document(retained.store.read_obligation(SESSION))


def _publish(retained):
    retained.store.tick(home=retained.home)
    retained.store.heartbeat(now=retained.moment[0])
    station_obligations.publish(
        retained.store,
        project=PROJECT,
        home=retained.home,
        changed=True,
        now=retained.moment[0],
    )
    assert _stored(retained)["summary"]["count"] == 1
    retained.node.reflex.arm_once()
    retained.node.duties.drain(timeout=10)
    retained.sweep_requests.clear()


def _advance_without_sweep(retained, seconds):
    retained.moment[0] = ORIGIN + timedelta(seconds=seconds)
    retained.store.heartbeat(now=retained.moment[0])
    retained.node.reflex.arm_once()
    retained.node.duties.drain(timeout=10)
    assert all(not row["changed"] for row in retained.sweep_requests)


def _assert_cleared(retained, capsys):
    document = _stored(retained)
    assert document["obligations"] == [], document
    assert document["summary"]["count"] == 0
    exported = json.loads(
        obligation_snapshot.station_snapshot_path(
            PROJECT, home=retained.home
        ).read_text()
    )
    assert exported["sessions"][SESSION]["obligations"] == []
    hook._stop({})
    output = capsys.readouterr().out
    assert not output or json.loads(output).get("decision") != "block", output


@pytest.mark.parametrize("seconds", [20, 60])
def test_an_answer_rewrites_the_stored_duty_before_the_sweep(
    retained, monkeypatch, capsys, seconds
):
    path = plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 1,
            "session": SESSION,
            "timestamp": ORIGIN.isoformat(),
            "findings": [
                {"id": "wiring-input", "type": "wiring", "severity": "would-change"}
            ],
            "responses": {},
        }
    )
    from reckon.crew import review_lifecycle

    monkeypatch.setattr(
        review_lifecycle,
        "review_lifecycles",
        lambda project: {str(path): review_lifecycle.OPEN},
    )
    monkeypatch.setattr(
        obligations, "_plan_coordinator_sessions", lambda project: {PLAN: SESSION}
    )

    def rows():
        return obligations.plan_review_unanswered_items_by_session(
            PROJECT, now=retained.moment[0]
        ).get(SESSION, [])

    _derive_only(monkeypatch, rows)
    _publish(retained)
    assert _stored(retained)["obligations"][0]["kind"] == "plan-review-unanswered"
    record = json.loads(path.read_text())
    record["responses"] = {"wiring-input": {"action": "acted"}}
    assert plan_review.store_plan_review(record) == path
    assert rows() == []
    _advance_without_sweep(retained, seconds)
    _assert_cleared(retained, capsys)


@pytest.mark.parametrize("stored_run", [RUN, "run-without-a-live-pointer"])
def test_unchanged_inputs_keep_the_stored_document(retained, monkeypatch, stored_run):
    calls = []

    def rows():
        return [{"kind": "review-refused", "run_id": stored_run, "age_seconds": 0}]

    _derive_only(monkeypatch, rows)

    def derive(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(findings=[])

    monkeypatch.setattr(obligation_snapshot, "fleet_state", derive)
    _publish(retained)
    before = retained.store.read_obligation(SESSION)
    _advance_without_sweep(retained, 30)
    assert retained.store.read_obligation(SESSION) == before
    assert len(calls) == 1, "quiet beats must not repeat the fleet derivation"


@pytest.mark.parametrize("seconds", [20, 60])
def test_a_disposal_rewrites_the_stored_duty_before_the_sweep(
    retained, monkeypatch, capsys, seconds
):
    review.store_review(
        {
            **review.parse_review(
                "\n".join(
                    [f"SCORE {name}: 20" for name in review.REVIEW_DIMENSIONS]
                    + ["FINDING pkg/input.py:1 blocking: the input is unverified"]
                )
            ),
            "project": PROJECT,
            "reviewed_run_id": RUN,
            "review_run_id": "review-input",
            "reviewed_base_sha": HEAD,
            "reviewed_head_sha": HEAD,
        }
    )

    def rows():
        finding = obligations._open_review_finding(PROJECT, RUN)
        return (
            [{"kind": "review-refused", "run_id": RUN, "age_seconds": 0}]
            if finding
            else []
        )

    _derive_only(monkeypatch, rows)
    _publish(retained)
    hook._stop({})
    assert json.loads(capsys.readouterr().out)["decision"] == "block"
    review_dispositions.record_finding_disposition(
        PROJECT,
        RUN,
        0,
        kind="folded",
        node="input-validation",
        reviewed_head_sha=HEAD,
    )
    assert rows() == []
    _advance_without_sweep(retained, seconds)
    _assert_cleared(retained, capsys)


def test_a_dimension_disposal_rewrites_the_stored_duty(retained, monkeypatch, capsys):
    review.store_review(
        {
            **review.parse_review(
                "\n".join(
                    f"SCORE {name}: {5 if name == 'durability' else 20}"
                    for name in review.REVIEW_DIMENSIONS
                )
            ),
            "project": PROJECT,
            "reviewed_run_id": RUN,
            "review_run_id": "review-dimension",
            "reviewed_base_sha": HEAD,
            "reviewed_head_sha": HEAD,
        }
    )
    monkeypatch.setattr(
        obligations.recovery, "_review_head_and_tree", lambda pointer: (HEAD, None)
    )
    monkeypatch.setattr(obligations, "_review_is_hot", lambda *args, **kwargs: True)

    def rows():
        return obligations._sub_floor_items_by_session(
            PROJECT,
            {"durability": 10},
            now=retained.moment[0],
        ).get(SESSION, [])

    _derive_only(monkeypatch, rows)
    _publish(retained)
    assert _stored(retained)["obligations"][0]["dimension"] == "durability"
    hook._stop({})
    assert json.loads(capsys.readouterr().out)["decision"] == "block"
    review_dispositions.record_dimension_disposition(
        PROJECT,
        RUN,
        "durability",
        kind="folded",
        node="input-validation",
        reviewed_head_sha=HEAD,
    )
    assert rows() == []
    _advance_without_sweep(retained, 20)
    _assert_cleared(retained, capsys)


def _review_input(retained, monkeypatch, change):
    if change == "plan-answer":
        path = plan_review.store_plan_review(
            {
                "project": PROJECT,
                "plan_slug": PLAN,
                "plan_version": 1,
                "session": SESSION,
                "timestamp": ORIGIN.isoformat(),
                "findings": [{"id": "wiring-input", "severity": "would-change"}],
                "responses": {},
            }
        )
        from reckon.crew import review_lifecycle

        monkeypatch.setattr(
            review_lifecycle,
            "review_lifecycles",
            lambda project: {str(path): review_lifecycle.OPEN},
        )
        monkeypatch.setattr(
            obligations, "_plan_coordinator_sessions", lambda project: {PLAN: SESSION}
        )

        def rows():
            return obligations.plan_review_unanswered_items_by_session(
                PROJECT, now=retained.moment[0]
            ).get(SESSION, [])

        def answer():
            record = json.loads(path.read_text())
            record["responses"] = {"wiring-input": {"action": "acted"}}
            plan_review.store_plan_review(record)

        return rows, answer

    review.store_review(
        {
            **review.parse_review(
                "\n".join(
                    [
                        f"SCORE {name}: {5 if name == 'durability' else 20}"
                        for name in review.REVIEW_DIMENSIONS
                    ]
                    + ["FINDING pkg/input.py:1 blocking: the input is unverified"]
                )
            ),
            "project": PROJECT,
            "reviewed_run_id": RUN,
            "review_run_id": "review-held-input",
            "reviewed_base_sha": HEAD,
            "reviewed_head_sha": HEAD,
        }
    )
    if change == "finding-disposal":

        def rows():
            if obligations._open_review_finding(PROJECT, RUN) is None:
                return []
            return [{"kind": "review-refused", "run_id": RUN, "age_seconds": 0}]

        def answer():
            review_dispositions.record_finding_disposition(
                PROJECT,
                RUN,
                0,
                kind="folded",
                node="input-validation",
                reviewed_head_sha=HEAD,
            )

        return rows, answer

    monkeypatch.setattr(
        obligations.recovery, "_review_head_and_tree", lambda pointer: (HEAD, None)
    )
    monkeypatch.setattr(obligations, "_review_is_hot", lambda *a, **k: True)

    def rows():
        return obligations._sub_floor_items_by_session(
            PROJECT, {"durability": 10}, now=retained.moment[0]
        ).get(SESSION, [])

    def answer():
        review_dispositions.record_dimension_disposition(
            PROJECT,
            RUN,
            "durability",
            kind="folded",
            node="input-validation",
            reviewed_head_sha=HEAD,
        )

    return rows, answer


@pytest.mark.parametrize(
    "change", ["plan-answer", "finding-disposal", "dimension-disposal"]
)
@pytest.mark.parametrize("already_waiting", [False, True])
def test_a_review_change_refreshes_while_the_tick_is_committing(
    retained, monkeypatch, capsys, change, already_waiting
):
    import threading

    rows, answer = _review_input(retained, monkeypatch, change)
    _derive_only(monkeypatch, rows)
    _publish(retained)
    published = threading.Event()
    entered = threading.Event()
    original_publish = station_obligations.publish
    original_wait = retained.node.duties._await_committed

    def publish(*args, **kwargs):
        result = original_publish(*args, **kwargs)
        published.set()
        return result

    def await_committed(*args, **kwargs):
        entered.set()
        return original_wait(*args, **kwargs)

    monkeypatch.setattr(station_obligations, "publish", publish)
    monkeypatch.setattr(retained.node.duties, "_await_committed", await_committed)
    try:
        with retained.node.duties.committing():
            if already_waiting:
                retained.node.duties.request(
                    PROJECT, home=retained.home, changed=False, moment=ORIGIN
                )
                assert entered.wait(3), "the tick-origin duty never reached its barrier"
                assert not published.is_set(), (
                    "tick-origin work must wait for its commit"
                )
            retained.moment[0] = ORIGIN + timedelta(seconds=60)
            answer()
            assert rows() == []
            retained.moment[0] = ORIGIN + timedelta(seconds=120)
            retained.store.heartbeat(now=retained.moment[0])
            retained.node.reflex.arm_once()
            assert published.wait(3), (
                "independent refresh waited for the held tick barrier"
            )
            assert retained.node.duties._committing > 0
            _assert_cleared(retained, capsys)
            assert (
                datetime.fromisoformat(_stored(retained)["computed_at"])
                == retained.moment[0]
            )
            assert not retained.store.events(), (
                "input refresh must not publish phase transitions"
            )
    finally:
        retained.node.duties.drain(timeout=10)


def test_an_input_beat_leaves_the_first_derivation_to_the_tick(retained, monkeypatch):
    calls = []

    def rows():
        return [{"kind": "review-refused", "run_id": RUN, "age_seconds": 0}]

    _derive_only(monkeypatch, rows)

    def derive(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(findings=[])

    monkeypatch.setattr(obligation_snapshot, "fleet_state", derive)
    retained.node.reflex.arm_once()
    retained.node.duties.drain(timeout=10)
    assert calls == [], "the independent beat started a project's first derivation"
    assert retained.store.read_obligation(SESSION) is None
    _publish(retained)
    assert len(calls) == 1, (
        "the tick's initial publication must still derive the answer"
    )
