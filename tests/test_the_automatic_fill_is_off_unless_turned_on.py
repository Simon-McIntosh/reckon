"""Automatic filing needs a project's opt-in; explicit work can reach upstream."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import flight
from reckon.crew import queue_admission, runs
from reckon.crew.admission import queueing
from reckon.crew.dispatch_batch import queue_batch
from tests.test_the_service_queues_what_may_be_queued import (
    CONFIG,
    PLAN,
    PROJECT,
    _plan_html_text,
    _seed_checkout,
)


def _sections(project: str) -> list[str]:
    return sorted(row["node"]["section"] for row in runs.list_live(project=project))


def test_automatic_fill_requires_each_projects_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(home / "velocity"))
    config = {
        key: value for key, value in CONFIG.items() if key != "service_queues_plans"
    }
    (home / "flight.yaml").write_text(json.dumps(config), encoding="utf-8")
    other = "other"
    roots = {}
    for project in (PROJECT, other):
        text = _plan_html_text(PLAN).replace(
            f'content="{PROJECT}"', f'content="{project}"'
        )
        depends = json.dumps({"s2": [f"{PLAN}#s1"]}).replace('"', "&quot;")
        text += f'<meta name="plan-section-depends-on" content="{depends}">\n'
        root = _seed_checkout(tmp_path / project, {PLAN: text})
        state = root / "docs" / "state" / project
        state.mkdir(exist_ok=True)
        (state / "index.json").write_text(
            json.dumps({"project": project, "data": {"_version": 0}}),
            encoding="utf-8",
        )
        (state / "flight.yaml").write_text("{}\n", encoding="utf-8")
        roots[project] = root
    projects = {project: root / "docs" for project, root in roots.items()}
    (home / "mounts.json").write_text(
        json.dumps({project: str(docs) for project, docs in projects.items()}),
        encoding="utf-8",
    )
    fill = queueing.PlanQueue()
    first = fill.fill(projects=projects)
    assert first["queued"] == 0, first
    assert _sections(PROJECT) == _sections(other) == []
    assert all(
        row["reason"] == "service queueing is off for this project"
        for row in first["projects"]
    ), first
    print("No setting: first project=0, second project=0; fill reports off")

    flight.project_config_path(PROJECT, roots[PROJECT]).write_text(
        "service_queues_plans: true\n", encoding="utf-8"
    )
    enabled = fill.fill(projects=projects)
    assert enabled["queued"] == 3, enabled
    assert _sections(PROJECT) == ["s1", "s2", "s3"]
    assert _sections(other) == []
    print("First project opted in: first project=3, second project=0")

    result = queue_batch(
        [
            {
                "project": other,
                "plan": PLAN,
                "section": "s2",
                "node": "explicit-waiter",
                "goal": "build the waiting section",
                "time_budget": "20m",
                "spec_level": "exact",
            }
        ],
        session="coordinator-explicit",
        config_for=lambda project: (
            flight.resolve(project, checkout_path=roots[project]).config
        ),
        repo_root=roots[other],
    )
    assert result["queued"] == 1, result
    assert _sections(other) == ["s2"]
    assert runs.list_live(project=other)[0]["phase"] == "awaiting-upstream"
    print("Explicit dispatch with no setting: second project sections=['s2']")

    queue_admission.advance_waiting_requests(runs.list_live(project=other))
    assert _sections(other) == ["s1", "s2"]
    upstream = next(
        row for row in runs.list_live(project=other) if row["node"]["section"] == "s1"
    )
    assert upstream["session"] == "coordinator-explicit", upstream
    assert not flight.service_queues_plans(
        flight.resolve(other, checkout_path=roots[other]).config
    )
    print("Idle wait with no setting: upstream s1 filed; unrelated s3 absent")


@pytest.mark.parametrize("config", [None, {}, {"service_queues_plans": None}])
def test_a_configuration_without_an_opt_in_does_not_enable_filing(config) -> None:
    assert flight.service_queues_plans(config) is False
