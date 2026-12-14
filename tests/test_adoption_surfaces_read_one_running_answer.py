"""Every adoption surface reads the one running answer.

A session can be running and idle. Its harness is up and its host is live, but
every run pointer it still holds is terminal, so nothing in the queue says it is
dispatching right now. The automatic lost-session pass chose the coordinator it
adopts work into by exactly that dispatching-now reading, so a running but idle
session was offered adoption by plan ownership and by manual adoption and by
neither from the automatic pass.

Whether a session runs is one census-backed answer: a live host names its owner
process and the harness record names the session that process carries, so a
session whose host has not yet been asked to follow a project reads as running
all the same. The automatic pass, plan ownership and manual adoption all read
it, so the three cannot disagree about one session.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import lost_session_work, plan_coordinator, runs
from reckon.crew.run_paths import crew_home
from reckon.crew.runs import pointer_path

PROJECT = "proj"

#: Running but idle: a live census host and a harness record naming a live
#: process, and every pointer it holds already terminal.
IDLE_RUNNING = "coordinator-running-idle"

#: No live host and no harness record: nothing observes it as running.
NO_HOST = "coordinator-no-host"

#: The sessions whose work the automatic pass considers.
LOST_ONE = "worker-session-one"
LOST_TWO = "worker-session-two"

IDLE_PLAN = "idle-coordinated-plan"
ABSENT_PLAN = "absent-coordinated-plan"

SECTIONS = ("s1", "s2")


def _plan_html_text(slug: str) -> str:
    declarations = json.dumps(dict.fromkeys(SECTIONS, "implementable")).replace(
        '"', "&quot;"
    )
    body = "".join(
        f'<h2 id="{name}">Section {name}</h2>'
        f"<p>Build {name}.</p>"
        f"<p><strong>Done when</strong> the {name} check passes.</p>"
        for name in SECTIONS
    )
    return (
        "<!doctype html>\n"
        f'<meta name="docs-project" content="{PROJECT}">\n'
        '<meta name="reckon-type" content="plan">\n'
        f'<meta name="plan-slug" content="{slug}">\n'
        '<meta name="plan-sprint" content="S1">\n'
        '<meta name="plan-status" content="active">\n'
        '<meta name="plan-version" content="3">\n'
        f'<meta name="plan-section-declarations" content="{declarations}">\n'
        f"{body}\n"
    )


@pytest.fixture()
def repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_reckon_home
) -> Path:
    """A mounted checkout the coordinator resolver and the pass agree on."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(config_home / "cache" / "velocity"))
    root = tmp_path / "checkout"
    plans_dir = root / "docs" / "plans"
    plans_dir.mkdir(parents=True)
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "docs" / "state" / PROJECT / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    for slug in (IDLE_PLAN, ABSENT_PLAN):
        (plans_dir / f"{slug}.html").write_text(_plan_html_text(slug), encoding="utf-8")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


@pytest.fixture()
def a_running_session():
    """Publish the census pair and harness record that make a session run.

    The fleet answers whether a session runs from the session-host census: a
    live host names its owner process and the harness record names the session
    that process carries. This test process is the named owner, and no child is
    published, so the session is running before any host follows a project for
    it.
    """
    from reckon.crew import harness_sessions, run_paths, session_host

    def seed(session: str) -> str:
        owner_pid = os.getpid()
        directory = harness_sessions.sessions_dir()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{owner_pid}.json").write_text(
            json.dumps({"sessionId": session, "pid": owner_pid, "name": session}),
            encoding="utf-8",
        )
        census = run_paths.crew_home() / "session-hosts"
        census.mkdir(parents=True, exist_ok=True)
        stem = f"{owner_pid}-{session}"
        (census / f"{stem}.json").write_text(
            json.dumps(
                {
                    "pid": owner_pid,
                    "owner": {
                        "pid": owner_pid,
                        "start_time": session_host.process_start_time(owner_pid) or "",
                    },
                    "children": [],
                    "waiting_for_dispatch": True,
                    "updated_at": "",
                }
            ),
            encoding="utf-8",
        )
        return stem

    return seed


def _seed_pointer(
    plan: str, session: str, *, section: str, phase: str, minutes_ago: int
) -> str:
    """A live pointer a session left behind, in the phase the case names."""
    run_id = f"r-{plan}-{section}-{session}-{phase}"
    stamp = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
        "session": session,
        "plan": plan,
        "section": section,
        "node": {"id": f"{plan}-{section}", "plan": plan, "section": section},
        "phase": phase,
        "classification": phase,
        "process_alive": phase == "working",
        "created_at": stamp,
        "dispatched_at": stamp,
        "queued_at": stamp,
    }
    runs._write_json(pointer_path(run_id), pointer)
    return run_id


def _idle_coordinator(plan: str, session: str) -> str:
    """A session's terminal run: it dispatched this plan and works on nothing now."""
    return _seed_pointer(plan, session, section="s1", phase="complete", minutes_ago=10)


def _raise_set_aside(session: str, run_id: str, plan: str) -> str:
    """The disposition record the automatic pass raises for held work."""
    record_id = lost_session_work.decision_id(session)
    path = crew_home() / "set-aside-work" / f"{record_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "id": record_id,
                "project": PROJECT,
                "session": session,
                "lost_session": session,
                "records": [{"run_id": run_id, "project": PROJECT, "plan": plan}],
                "orphaned_refusals": [],
                "choice": "",
                "modified": datetime.now(UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    return record_id


def test_the_automatic_pass_reads_the_one_running_answer(
    repository: Path, a_running_session
) -> None:
    """The idle-but-running plan adopts; the plan with no live host does not."""
    a_running_session(IDLE_RUNNING)
    idle_row = _idle_coordinator(IDLE_PLAN, IDLE_RUNNING)
    absent_row = _idle_coordinator(ABSENT_PLAN, NO_HOST)
    adoptable = _seed_pointer(
        IDLE_PLAN, LOST_ONE, section="s2", phase="working", minutes_ago=30
    )
    retained = _seed_pointer(
        ABSENT_PLAN, LOST_TWO, section="s2", phase="working", minutes_ago=30
    )

    outcome = lost_session_work.raise_lost_session_work(
        [
            runs.read_pointer(run_id)
            for run_id in (idle_row, absent_row, adoptable, retained)
        ],
        answers=[
            {"session": LOST_ONE, "lost": True},
            {"session": LOST_TWO, "lost": True},
        ],
    )

    assert outcome["adopted"] == [adoptable], outcome
    assert runs.read_pointer(adoptable)["session"] == IDLE_RUNNING
    assert runs.read_pointer(adoptable)["adopted_from"] == LOST_ONE
    # The plan whose coordinator has no live host keeps its work for a person.
    assert runs.read_pointer(retained)["session"] == LOST_TWO
    held = {
        row["run_id"]
        for record in lost_session_work.set_aside_work()
        for row in record.get("records") or ()
    }
    assert retained in held and adoptable not in held, held


def test_plan_ownership_reads_the_one_running_answer(
    repository: Path, a_running_session
) -> None:
    """The idle-but-running session holds its plan; the one with no host does not."""
    a_running_session(IDLE_RUNNING)
    idle_row = _idle_coordinator(IDLE_PLAN, IDLE_RUNNING)
    absent_row = _idle_coordinator(ABSENT_PLAN, NO_HOST)

    resolution = plan_coordinator.resolve_plan_coordinators(
        PROJECT, pointers=[runs.read_pointer(idle_row), runs.read_pointer(absent_row)]
    )
    plans = resolution["plans"]

    # The dispatching-now reading the pass used to take names neither of them,
    # which is what let the three surfaces disagree about one session.
    assert plans[IDLE_PLAN]["live"] is False, plans[IDLE_PLAN]
    assert plans[ABSENT_PLAN]["live"] is False, plans[ABSENT_PLAN]
    assert plans[IDLE_PLAN]["running"] is True, plans[IDLE_PLAN]
    assert plan_coordinator.coordinator_in_force(plans[IDLE_PLAN]) == IDLE_RUNNING
    assert plans[ABSENT_PLAN]["running"] is False, plans[ABSENT_PLAN]
    assert plan_coordinator.coordinator_in_force(plans[ABSENT_PLAN]) == ""


def test_manual_adoption_reads_the_one_running_answer(
    repository: Path, a_running_session
) -> None:
    """An adopt into the idle-but-running session is taken; into no host refused."""
    a_running_session(IDLE_RUNNING)
    first = _seed_pointer(
        IDLE_PLAN, LOST_ONE, section="s2", phase="working", minutes_ago=30
    )
    second = _seed_pointer(
        IDLE_PLAN, LOST_TWO, section="s2", phase="working", minutes_ago=30
    )
    first_record = _raise_set_aside(LOST_ONE, first, IDLE_PLAN)
    second_record = _raise_set_aside(LOST_TWO, second, IDLE_PLAN)

    answered = lost_session_work.answer_decision(
        first_record, {first: {"action": "adopt", "session": IDLE_RUNNING}}
    )

    assert answered["adopted"] == [first], answered
    assert runs.read_pointer(first)["session"] == IDLE_RUNNING
    with pytest.raises(ValueError, match="not running"):
        lost_session_work.answer_decision(
            second_record, {second: {"action": "adopt", "session": NO_HOST}}
        )
    assert runs.read_pointer(second)["session"] == LOST_TWO
