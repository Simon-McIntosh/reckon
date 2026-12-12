"""A section added to a plan after its requests were queued is queued too.

A plan's request is queued against the text it was read at. When the plan gains
an implementable section afterwards, that section had no request: the plan
queued yesterday and the review it stored cover the sections that existed then,
so the new one waited on nothing and nobody. These cases hold the admission
pass to filing it, under the plan's own coordinating session, and to filing a
section whose review is owed as a held request rather than leaving it out —
a section left out of the queue can only be released by a coordinator's turn.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import queue_admission, runs
from reckon.crew.admission import queueing, reviews
from reckon.crew.runs import pointer_path

PROJECT = "proj"
PLAN = "plan-a"
COORDINATOR = "coordinator-live"
SERVICE = queueing.SERVICE_SESSION

CONFIG = {
    "service_queues_plans": True,
    "default_backend": "clive",
    "local_backend": "clive",
    "backends": {
        "clive": {
            "launch": "cli",
            "command": "codex",
            "model": "local-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "--no-pager", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
    )


def _plan_html(
    sections=("s1", "s2"),
    declared=("s1",),
    waits: dict[str, list[str]] | None = None,
) -> str:
    declarations = json.dumps(dict.fromkeys(declared, "implementable")).replace(
        '"', "&quot;"
    )
    depends_on = json.dumps(waits or {}).replace('"', "&quot;")
    body = "".join(
        f'<h2 id="{name}">Section {name}</h2>'
        f"<p>Build {name}.</p>"
        f"<p><strong>Done when</strong> the {name} check passes.</p>"
        for name in sections
    )
    return (
        "<!doctype html>\n"
        f'<meta name="docs-project" content="{PROJECT}">\n'
        '<meta name="reckon-type" content="plan">\n'
        f'<meta name="plan-slug" content="{PLAN}">\n'
        '<meta name="plan-status" content="active">\n'
        '<meta name="plan-version" content="3">\n'
        f'<meta name="plan-section-declarations" content="{declarations}">\n'
        f'<meta name="plan-section-depends-on" content="{depends_on}">\n'
        f"{body}\n"
    )


def _seed_checkout(root: Path, *, review_gate: str) -> Path:
    scripts = root / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    plans_dir = root / "docs" / "plans"
    plans_dir.mkdir(parents=True)
    state_dir = root / "docs" / "state" / PROJECT
    state_dir.mkdir(parents=True)
    (state_dir / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    (state_dir / "flight.yaml").write_text(
        f"service_queues_plans: true\nplan_review_gate: {review_gate}\n",
        encoding="utf-8",
    )
    (plans_dir / f"{PLAN}.html").write_text(
        _plan_html(waits={"s1": [f"{PLAN}#s2"]}), encoding="utf-8"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "worker@example.invalid")
    _git(root, "config", "user.name", "Worker")
    _git(root, "add", "--", "docs", "skills")
    _git(
        root,
        "commit",
        "--no-gpg-sign",
        "-q",
        "-m",
        "chore: seed checkout",
        "-m",
        "Seed the checkout the queue fill reads.",
    )
    return root


def _add_section(root: Path, name: str) -> None:
    """Declare the section implementable, as an edit to the plan does."""
    path = root / "docs" / "plans" / f"{PLAN}.html"
    path.write_text(
        _plan_html(
            declared=("s1", name),
            waits={"s1": [f"{PLAN}#{name}"]},
        ),
        encoding="utf-8",
    )


def _config(overrides: dict | None = None) -> dict:
    config = json.loads(json.dumps(CONFIG))
    config.update(overrides or {})
    return config


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(config_home / "cache" / "velocity"))
    root = _seed_checkout(tmp_path / "checkout", review_gate="report")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    queueing.forget_filled()
    return root


def _pass(root: Path, *, config: dict | None = None) -> dict:
    return queueing.PlanQueue().fill(
        config_for=lambda _project: config or _config(),
        projects={PROJECT: root / "docs"},
    )


def _live_coordinator(plan: str = PLAN, session: str = COORDINATOR) -> str:
    """A live run of ``session`` that makes it the plan's coordinator."""
    run_id = f"r-20260101T000000000000-{plan}-frame"
    now = datetime.now(UTC).isoformat()
    runs._write_json(
        pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": session,
            "plan": plan,
            "node": {"id": f"{plan}-frame", "plan": plan},
            "phase": "running",
            "created_at": now,
            "dispatched_at": now,
        },
    )
    return run_id


def _requests() -> dict[str, dict]:
    """Live requests of this project, keyed by the section they build."""
    return {
        str((pointer.get("node") or {}).get("section") or ""): pointer
        for pointer in runs.list_live(project=PROJECT)
        if str(pointer.get("phase") or "") in ("queued", "awaiting-upstream", "held")
    }


# --- cases -------------------------------------------------------------------


def test_a_section_added_after_queueing_is_queued_under_its_coordinator(
    repository: Path,
) -> None:
    """The plan gains s2 after s1 was queued, and the next pass files s2."""
    _live_coordinator()
    first = _pass(repository)
    assert first["queued"] == 1, first
    queued = _requests()
    assert sorted(queued) == ["s1"], queued
    assert queued["s1"]["session"] == COORDINATOR, queued["s1"]

    _add_section(repository, "s2")
    second = _pass(repository)
    assert second["queued"] == 1, second
    filed = _requests()
    assert "s2" in filed, filed
    assert filed["s2"]["session"] == COORDINATOR, filed["s2"]
    assert (filed["s2"].get("dispatch_options") or {}).get("queued_by") == SERVICE


def test_a_new_sections_owed_review_is_queued_and_held(repository: Path) -> None:
    """A section whose review is owed is filed held, not left out of the queue."""
    _live_coordinator()
    _pass(repository)
    _add_section(repository, "s2")
    (repository / "docs" / "state" / PROJECT / "flight.yaml").write_text(
        "service_queues_plans: true\nplan_review_gate: enforce\n", encoding="utf-8"
    )

    launched: list[object] = []

    def launch(**kwargs):  # pragma: no cover - the pass must launch nothing
        launched.append(kwargs)
        raise AssertionError(
            "nothing queued may launch: one section waits and one is held"
        )

    result = queue_admission.admit_once(
        config_for=lambda _pointer: _config({"plan_review_gate": "enforce"}),
        launcher=launch,
    )
    filed = _requests()
    assert sorted(filed) == ["s1", "s2"], (result, filed)
    held = filed.get("s2")
    assert held is not None, (result, filed)
    assert held["session"] == COORDINATOR, held
    assert held["phase"] == queue_admission.HELD_PHASE, held
    assert (held.get("queue_hold") or {}).get("reason") == (
        reviews.PLAN_REVIEW_HELD_REASON
    ), held
    assert launched == [], launched
