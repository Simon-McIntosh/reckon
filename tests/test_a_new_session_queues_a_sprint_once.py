"""An explicit batch takes unowned plans on without a preparatory dispatch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import dispatch_batch, plan_coordinator, runs
from tests.test_a_plan_is_taken_on_within_a_shared_sprint import (
    OTHER_SESSION,
    PROJECT,
    SESSION,
    _config_for,
    _plan_html_text,
    _seed_checkout,
    _seed_run,
)

UNOWNED = ("alpha", "beta", "gamma")
OWNED = "peer-plan"
SECTIONS = ("assembly", "verification")


@pytest.fixture()
def sprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, a_running_session) -> Path:
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(home / "cache" / "velocity"))
    root = _seed_checkout(
        tmp_path / "checkout",
        {
            slug: _plan_html_text(slug, "delivery", SECTIONS)
            for slug in (*UNOWNED, OWNED)
        },
    )
    (home / "mounts.json").write_text(json.dumps({PROJECT: str(root / "docs")}))
    _seed_run(OWNED, OTHER_SESSION)
    a_running_session(OTHER_SESSION)
    ownership = plan_coordinator.resolve_plan_coordinators(PROJECT, root=root)
    assert ownership["plans"][OWNED]["coordinator"] == OTHER_SESSION
    assert not any(
        row.get("coordinator") == SESSION for row in ownership["plans"].values()
    )
    return root


def _batch(plans: tuple[str, ...]) -> list[dict]:
    return [
        {
            "project": PROJECT,
            "plan": plan,
            "section": section,
            "node": f"{plan}-{section}",
            "goal": f"Build {plan} {section}",
            "spec_level": "guided",
            "time_budget": "20m",
        }
        for plan in plans
        for section in SECTIONS
    ]


def _queue(root: Path, plans: tuple[str, ...]) -> dict:
    return dispatch_batch.queue_batch(
        _batch(plans), session=SESSION, config_for=_config_for, repo_root=root
    )


def _assert_unowned_queued(result: dict) -> None:
    for row in result["results"]:
        if row["plan"] not in UNOWNED:
            continue
        assert row["status"] in {"queued", "awaiting-upstream"}, row
        assert row["queue_answer"] == dispatch_batch.QUEUE_ANSWER_MAY, row
        assert "reason" not in row, row


def test_a_new_session_queues_every_unowned_section_in_its_first_batch(
    sprint: Path,
) -> None:
    result = _queue(sprint, UNOWNED)
    print("FIRST_BATCH=" + json.dumps(result, sort_keys=True))
    _assert_unowned_queued(result)
    assert result["queued"] == len(UNOWNED) * len(SECTIONS), result
    assert result["refused"] == 0, result
    pointers = list(runs.list_live(project=PROJECT))
    own = [row for row in pointers if row["session"] == SESSION]
    assert {(row["plan"], row["section"]) for row in own} == {
        (plan, section) for plan in UNOWNED for section in SECTIONS
    }
    assert len(own) == len(UNOWNED) * len(SECTIONS)

    again = _queue(sprint, UNOWNED)
    assert {row["status"] for row in again["results"]} == {"already-queued"}
    assert {row["run_id"] for row in again["results"]} == {
        row["run_id"] for row in result["results"]
    }
    assert len(list(runs.list_live(project=PROJECT))) == len(pointers)


@pytest.mark.parametrize("owned_first", [True, False])
def test_a_mixed_batch_refuses_only_another_coordinators_sections(
    sprint: Path, owned_first: bool
) -> None:
    plans = (OWNED, *UNOWNED) if owned_first else (*UNOWNED, OWNED)
    result = _queue(sprint, plans)
    print("MIXED_BATCH=" + json.dumps(result, sort_keys=True))
    _assert_unowned_queued(result)
    assert result["queued"] == len(UNOWNED) * len(SECTIONS), result
    assert result["refused"] == len(SECTIONS), result
    for row in result["results"]:
        if row["plan"] == OWNED:
            assert row["status"] == "refused", row
            assert row["reason"] == f"plan coordinated by session {OTHER_SESSION}"
            assert "run_id" not in row
    peers = [row for row in runs.list_live(project=PROJECT) if row["plan"] == OWNED]
    assert len(peers) == 1, peers
    assert peers[0]["session"] == OTHER_SESSION
