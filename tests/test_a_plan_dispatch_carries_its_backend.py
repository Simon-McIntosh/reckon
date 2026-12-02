"""A whole-plan dispatch carries the lane its caller named.

A plan queue is a batch of section requests, and a batch is queued entry by
entry through the same writer a single-section dispatch uses. The lane a caller
names with ``--backend`` has to travel the whole way: the command resolves it,
the batch applies it to every entry that names none of its own, and the stored
request records it. Without it the queue's own choice stands, which is the
local lane when one is configured and otherwise the default, so a caller that
names nothing keeps today's routing.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew import dispatch_batch, runs
from reckon.crew.dispatch import queue_requests
from reckon.crew.node import TaskNode

PROJECT = "proj"
SESSION = "coordinator-a"

#: The lane the queue chooses by itself: a configured local lane wins over the
#: default, so both are set and both are the same name here.
QUEUE_LANE = "clive"
#: The lane a caller names, other than the one the queue would pick.
NAMED_LANE = "codex"

CONFIG = {
    "default_backend": QUEUE_LANE,
    "local_backend": QUEUE_LANE,
    "backends": {
        QUEUE_LANE: {
            "launch": "cli",
            "command": "codex",
            "model": "local-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        },
        NAMED_LANE: {
            "launch": "cli",
            "command": "codex",
            "model": "remote-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        },
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}

SECTIONS = ("s1", "s2")
PLAN = "backend-plan"


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "--no-pager", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
    )


def _plan_html_text(slug: str, sections=SECTIONS) -> str:
    quote = '"'
    declarations = json.dumps(dict.fromkeys(sections, "implementable")).replace(
        quote, "&quot;"
    )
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
        f'<meta name="plan-slug" content="{slug}">\n'
        '<meta name="plan-status" content="active">\n'
        '<meta name="plan-version" content="3">\n'
        f'<meta name="plan-section-declarations" content="{declarations}">\n'
        f"{body}\n"
    )


def _seed_checkout(root: Path) -> Path:
    """A checkout the dispatch gates accept, with its one two-section plan."""
    scripts = root / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    plans_dir = root / "docs" / "plans"
    plans_dir.mkdir(parents=True)
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "docs" / "state" / PROJECT / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    (plans_dir / f"{PLAN}.html").write_text(_plan_html_text(PLAN), encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "worker@example.invalid")
    _git(root, "config", "user.name", "Worker")
    _git(root, "add", "--", "docs", "skills")
    _git(
        root,
        "commit",
        "-q",
        "-m",
        "chore: seed checkout",
        "-m",
        "Seed the checkout the dispatch gates read.",
    )
    return root


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(config_home / "cache" / "velocity"))
    root = _seed_checkout(tmp_path / "checkout")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _config_for(_project: str) -> dict:
    return json.loads(json.dumps(CONFIG))


def _whole_plan(repository: Path, backend_name: str = "") -> dict:
    return dispatch_batch.queue_plan(
        PROJECT,
        PLAN,
        session=SESSION,
        config_for=_config_for,
        repo_root=repository,
        backend_name=backend_name,
    )


def _queued_backends(result: dict) -> dict[str, str]:
    """The backend each queued row's stored request records, by section."""
    backends: dict[str, str] = {}
    for row in result["results"]:
        if row["status"] != "queued":
            continue
        pointer = runs.read_pointer(str(row["run_id"]))
        backends[str(row["section"])] = str(pointer.get("backend") or "")
    return backends


def test_a_whole_plan_dispatch_queues_every_section_on_the_named_lane(
    repository: Path,
) -> None:
    """--backend queues both sections on that lane, not the queue's own."""
    result = _whole_plan(repository, backend_name=NAMED_LANE)

    assert result["queued"] == len(SECTIONS), result
    assert _queued_backends(result) == {
        "s1": NAMED_LANE,
        "s2": NAMED_LANE,
    }


def test_a_whole_plan_dispatch_without_a_lane_queues_on_the_queues_choice(
    repository: Path,
) -> None:
    """With no lane named both sections keep the queue's chosen lane."""
    result = _whole_plan(repository)

    assert result["queued"] == len(SECTIONS), result
    assert _queued_backends(result) == {
        "s1": QUEUE_LANE,
        "s2": QUEUE_LANE,
    }


def test_a_queued_single_section_records_the_same_lane(repository: Path) -> None:
    """A single-section request queued with the lane records the same field."""
    node = TaskNode(
        id="backend-one-section",
        goal="build s1",
        plan=PLAN,
        section="s1",
        spec_level="guided",
        time_budget="25m",
    )

    stored = queue_requests(
        [node],
        project=PROJECT,
        session=SESSION,
        repo_root=repository,
        config=_config_for(PROJECT),
        backend_name=NAMED_LANE,
    )

    assert stored, stored
    (run_id,) = list(stored)
    assert str(runs.read_pointer(run_id).get("backend") or "") == NAMED_LANE
