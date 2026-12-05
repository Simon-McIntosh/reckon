"""A request's ageing clock counts only the time it could have launched.

The queue ranks a request past ``STARVATION_AGE_SECONDS`` above every priority
override, so a spent session budget cannot starve another session.

A request's age reads from its ``queued_at``. Time a hold kept it from launching
is not launchable time: a wait on an upstream section, a wait on a readiness
gate or decision of its own plan, and a plan-review hold all have to be
excluded. The plan-review hold already moves ``queued_at`` forward by the span
it held; this covers the upstream and readiness waits the same way, so a request
released from hours of waiting is ordered behind prioritised work until it has
itself been launchable for the starvation bound.

Waiting for a free lane slot is not such a hold: a request kept in the queue by
a full lane is launchable work and still ages. A move between the two waiting
phases is one continuous hold, so it keeps the start it recorded rather than
counting only the tail of the wait as launchable.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import queue_admission, runs
from reckon.crew.admission import shared as admission_shared
from reckon.crew.node import TaskNode

PROJECT = "proj"
SESSION = "coordinator-a"
PLAN = "plan-a"

CONFIG = {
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

WAIT_FOR_UPSTREAM = timedelta(minutes=45)
LAUNCHABLE_THEN = timedelta(minutes=31)


def _run(repository: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


def _meta(name: str, value: str) -> str:
    escaped = value.replace('"', "&quot;")
    return f'<meta name="{name}" content="{escaped}">\n'


def _plan_html(declarations: dict[str, str], waits: dict[str, list[str]]) -> str:
    return (
        "<!doctype html>\n"
        + _meta("docs-project", PROJECT)
        + _meta("reckon-type", "plan")
        + _meta("plan-slug", PLAN)
        + _meta("plan-status", "active")
        + _meta("plan-section-declarations", json.dumps(declarations))
        + _meta("plan-section-depends-on", json.dumps(waits))
        + '<h2 id="s1">S1</h2>\n<h2 id="s2">S2</h2>\n<h2 id="s3">S3</h2>\n'
    )


def _plan_path(repository: Path) -> Path:
    return repository / "docs" / "plans" / f"{PLAN}.html"


def _commit_plan(repository: Path, message: str) -> None:
    path = _plan_path(repository)
    _run(repository, "add", "--", str(path.relative_to(repository)))
    _run(repository, "commit", "-q", "-m", message)


def _rewrite_meta(repository: Path, name: str, value: str) -> None:
    path = _plan_path(repository)
    text = path.read_text(encoding="utf-8")
    escaped = value.replace('"', "&quot;")
    patched = re.sub(
        rf'name="{name}" content="[^"]*"',
        f'name="{name}" content="{escaped}"',
        text,
    )
    path.write_text(patched, encoding="utf-8")


def _declare(repository: Path, section: str) -> None:
    path = _plan_path(repository)
    text = path.read_text(encoding="utf-8")
    match = re.search(r'name="plan-section-declarations" content="([^"]*)"', text)
    assert match is not None, "the fixture always writes a declarations meta"
    raw = match.group(1)
    declarations = json.loads(raw.replace("&quot;", '"'))
    declarations[section] = "done"
    patched = text.replace(raw, json.dumps(declarations).replace('"', "&quot;"), 1)
    path.write_text(patched, encoding="utf-8")
    _commit_plan(repository, f"chore: land {section}")


def _gate_section(repository: Path, section: str, source_section: str) -> None:
    path = _plan_path(repository)
    text = path.read_text(encoding="utf-8")
    block = (
        '<section data-reckon="gates">'
        f'<div class="r-gate" data-id="g1" data-section="{section}"'
        ' data-status="open" data-verdict=""'
        f' data-gating-plan="{PLAN}#{source_section}">'
        "<p>the section lands green</p></div></section>"
    )
    path.write_text(text + block, encoding="utf-8")
    _commit_plan(repository, "chore: author the gate")


@pytest.fixture()
def plan_repo(tmp_path: Path, home: Path) -> Path:
    """A checkout holding one plan whose section 2 waits on section 1."""
    repository = tmp_path / "checkout"
    state = repository / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    (repository / "docs" / "plans").mkdir(parents=True)
    _run(repository, "init", "-q", "-b", "main")
    _run(repository, "config", "user.email", "worker@example.invalid")
    _run(repository, "config", "user.name", "Worker")
    _plan_path(repository).write_text(
        _plan_html(
            {"s1": "implementable", "s2": "implementable", "s3": "implementable"},
            {"s2": [f"{PLAN}#s1"]},
        ),
        encoding="utf-8",
    )
    _commit_plan(repository, "chore: author the plan")
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    return repository


def _config_for():
    config = json.loads(json.dumps(CONFIG))

    def resolve(pointer):
        return config

    return resolve


def _node(node_id: str, section: str) -> TaskNode:
    return TaskNode(
        id=node_id,
        goal=f"build {section}",
        plan=PLAN,
        section=section,
        done_when=f"pytest reports passed for {section}",
        write_paths=[f"{section}.txt"],
        time_budget="20m",
        spec_level="exact",
    )


def _queue(repository: Path, sections: list[tuple[str, str]]) -> dict[str, dict]:
    nodes = [_node(node_id, section) for node_id, section in sections]
    stored = queue_admission.queue_requests(
        nodes,
        project=PROJECT,
        session=SESSION,
        repo_root=repository,
        config=CONFIG,
        run_ids={node.id: f"r-{node.id}" for node in nodes},
    )
    return {str(run_id): pointer for run_id, pointer in stored.items()}


def _backdate(run_id: str, span: timedelta) -> None:
    """Move a pointer's arrival stamps back by ``span``, as waiting would."""

    def shift(current: dict) -> dict:
        for key in ("queued_at", "waits_at", "waiting_since"):
            stamp = current.get(key)
            if stamp:
                current[key] = (datetime.fromisoformat(stamp) - span).isoformat()
        return current

    runs._mutate_pointer(run_id, shift)


def _prioritise(run_id: str, points: int = 5) -> None:
    def raise_it(current: dict) -> dict:
        current["priority"] = points
        return current

    runs._mutate_pointer(run_id, raise_it)


def _close_gate(repository: Path) -> None:
    """Record the gate's verdict, as the pass that read its measure does."""
    path = _plan_path(repository)
    text = path.read_text(encoding="utf-8")
    text = re.sub(
        r'(data-id="g1"[^>]*?)data-status="open"([^>]*?)data-verdict=""',
        r'\1data-status="closed"\2data-verdict="passed"',
        text,
    )
    path.write_text(text, encoding="utf-8")
    _commit_plan(repository, "chore: record the gate's verdict")


def _release(repository: Path) -> None:
    """Land the plan's upstream and run the release an admission pass runs."""
    _declare(repository, "s1")
    queue_admission.advance_waiting_requests(runs.list_live(project=PROJECT))


def _order(now: datetime) -> list[str]:
    live = [dict(pointer) for pointer in runs.list_live(project=PROJECT)]
    queued = [
        pointer
        for pointer in live
        if str(pointer.get("phase") or "") == queue_admission.QUEUED_PHASE
    ]
    ordered = queue_admission.fair_share_admission_order(
        queued, live, now=now, config_for=_config_for()
    )
    return [str(pointer.get("run_id") or "") for pointer in ordered]


def test_a_request_released_after_a_long_upstream_wait_is_not_ageing(
    plan_repo: Path,
) -> None:
    stored = _queue(plan_repo, [("n2", "s2"), ("n3", "s3")])
    assert stored["r-n2"]["phase"] == queue_admission.AWAITING_UPSTREAM_PHASE
    _backdate("r-n2", WAIT_FOR_UPSTREAM)
    _prioritise("r-n3")

    _release(plan_repo)
    assert runs.read_pointer("r-n2")["phase"] == queue_admission.QUEUED_PHASE

    order = _order(datetime.now(UTC))
    assert order.index("r-n3") < order.index("r-n2"), (
        "45 minutes awaiting an upstream are not launchable time, so the "
        "prioritised request queued after it still leads"
    )


def test_a_request_released_after_a_long_readiness_wait_is_not_ageing(
    plan_repo: Path,
) -> None:
    _gate_section(plan_repo, "s2", "s1")
    _rewrite_meta(plan_repo, "plan-section-depends-on", json.dumps({}))
    _commit_plan(plan_repo, "chore: the gate is the only wait")

    stored = _queue(plan_repo, [("n2", "s2"), ("n3", "s3")])
    assert stored["r-n2"]["phase"] == queue_admission.AWAITING_UPSTREAM_PHASE
    assert any(str(ref).startswith("readiness:") for ref in stored["r-n2"]["waits"]), (
        "the request waits on its own plan's readiness gate"
    )
    _backdate("r-n2", WAIT_FOR_UPSTREAM)
    _prioritise("r-n3")

    _declare(plan_repo, "s1")
    _close_gate(plan_repo)
    queue_admission.advance_waiting_requests(runs.list_live(project=PROJECT))
    assert runs.read_pointer("r-n2")["phase"] == queue_admission.QUEUED_PHASE

    order = _order(datetime.now(UTC))
    assert order.index("r-n3") < order.index("r-n2"), (
        "45 minutes held on a readiness gate are not launchable time"
    )


def test_a_request_waiting_only_for_a_lane_slot_is_ageing(plan_repo: Path) -> None:
    stored = _queue(plan_repo, [("n1", "s1"), ("n3", "s3")])
    assert stored["r-n1"]["phase"] == queue_admission.QUEUED_PHASE
    _backdate("r-n1", LAUNCHABLE_THEN)
    _prioritise("r-n3")

    order = _order(datetime.now(UTC))
    assert order.index("r-n1") < order.index("r-n3"), (
        "waiting for a free lane slot is launchable time, so 31 minutes of it "
        "still reach the starvation bound"
    )


def test_a_move_between_waiting_phases_keeps_the_wait_start(plan_repo: Path) -> None:
    stored = _queue(plan_repo, [("n2", "s2"), ("n3", "s3")])
    assert stored["r-n2"]["phase"] == queue_admission.AWAITING_UPSTREAM_PHASE
    _backdate("r-n2", WAIT_FOR_UPSTREAM)
    started = runs.read_pointer("r-n2")["waiting_since"]

    assert queue_admission._move_pointer("r-n2", queue_admission.BLOCKED_UPSTREAM_PHASE)
    moved = runs.read_pointer("r-n2")
    assert moved["phase"] == queue_admission.BLOCKED_UPSTREAM_PHASE
    assert str(moved.get("waiting_since")) == str(started), (
        "a move between waiting phases is one continuous hold, so it keeps the "
        "start it already recorded"
    )

    _prioritise("r-n3")
    _release(plan_repo)
    assert runs.read_pointer("r-n2")["phase"] == queue_admission.QUEUED_PHASE

    order = _order(datetime.now(UTC))
    assert order.index("r-n3") < order.index("r-n2"), (
        "the wait spans both phases, and the whole 45 minutes is excluded"
    )


def test_a_released_request_launchable_for_31_minutes_is_ageing(
    plan_repo: Path,
) -> None:
    _queue(plan_repo, [("n2", "s2"), ("n3", "s3")])
    _backdate("r-n2", WAIT_FOR_UPSTREAM)
    _prioritise("r-n3")
    _release(plan_repo)

    _backdate("r-n2", LAUNCHABLE_THEN)
    order = _order(datetime.now(UTC))
    assert order.index("r-n2") < order.index("r-n3"), (
        "31 minutes of launchable time pass the starvation bound, so the "
        "released request leads again"
    )


def test_a_plan_review_hold_keeps_todays_order(plan_repo: Path) -> None:
    _queue(plan_repo, [("n1", "s1"), ("n3", "s3")])
    started = datetime.now(UTC) - WAIT_FOR_UPSTREAM
    _backdate("r-n1", WAIT_FOR_UPSTREAM)

    def hold(current: dict) -> dict:
        current["queue_hold"] = {
            "prior_phase": queue_admission.QUEUED_PHASE,
            "started_at": started.isoformat(),
            "reason": admission_shared.PLAN_REVIEW_HELD_REASON,
            "automatic": True,
        }
        current["phase"] = admission_shared.HELD_PHASE
        return current

    runs._mutate_pointer("r-n1", hold)
    released = queue_admission._release_plan_review_holds(
        runs.list_live(project=PROJECT), config_for=_config_for()
    )
    assert released == ["r-n1"]

    _prioritise("r-n3")
    order = _order(datetime.now(UTC))
    assert order.index("r-n3") < order.index("r-n1"), (
        "a plan-review hold keeps today's order: its span is already excluded"
    )
