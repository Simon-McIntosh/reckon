"""A section marked reserved is never filed by an automatic pass.

The lead switched the service's plan filing off because it queued sections a
coordinator runs by hand. A plan can now declare a section reserved for hand
dispatch beside its other section declarations; automatic filing — the
service's plan fill and an idle wait's filing — leaves such a section alone and
names it, with the reason, on the pass row. A coordinator's own whole-plan
dispatch is unchanged and files all three sections.

At base the reservation is not read, so the first case also queues the second
section and the idle wait files it.
"""

from __future__ import annotations

import json
import subprocess
import types
from pathlib import Path

import pytest

from reckon import flight
from reckon.crew import dispatch_batch, queue_admission, runs
from reckon.crew.admission import queueing
from reckon.crew.node import TaskNode

PROJECT = "proj"
SESSION = "coordinator-hand"
COORDINATOR = "coordinator-other"
PLAN = "plan-reserved"
SECTIONS = ("s1", "s2", "s3")
RESERVED = "s2"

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

FILED = frozenset({"queued", "awaiting-upstream", "held"})


def _attribute(value: object) -> str:
    return json.dumps(value).replace('"', "&quot;")


def _plan_html() -> str:
    declarations = dict.fromkeys(SECTIONS, "implementable")
    # s3 waits on the reserved section
    depends_on = {"s3": [f"{PLAN}#s2"]}
    headings = "\n".join(
        f'<h2 id="{name}">§{name[1:]}</h2>\n'
        f"<p>Build {name}.</p>\n"
        f"<p><strong>Done when</strong> the {name} check passes.</p>"
        for name in SECTIONS
    )
    return (
        "<!doctype html>\n"
        f'<meta name="docs-project" content="{PROJECT}">\n'
        '<meta name="reckon-type" content="plan">\n'
        f'<meta name="plan-slug" content="{PLAN}">\n'
        '<meta name="plan-status" content="active">\n'
        '<meta name="plan-version" content="2">\n'
        f'<meta name="plan-section-declarations" content="{_attribute(declarations)}">\n'
        f'<meta name="plan-section-depends-on" content="{_attribute(depends_on)}">\n'
        f'<meta name="plan-section-reserved" content="{_attribute([RESERVED])}">\n'
        f"{headings}\n"
    )


def _run(repository: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "--no-pager", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
    )


def _seed_checkout(root: Path) -> Path:
    scripts = root / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    plans_dir = root / "docs" / "plans"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    plans_dir.mkdir(parents=True)
    (root / "docs" / "state" / PROJECT / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    (plans_dir / f"{PLAN}.html").write_text(_plan_html(), encoding="utf-8")
    _run(root, "init", "-q", "-b", "main")
    _run(root, "config", "user.email", "worker@example.invalid")
    _run(root, "config", "user.name", "Worker")
    _run(root, "add", "--", "docs", "skills")
    _run(
        root,
        "commit",
        "--no-gpg-sign",
        "-q",
        "-m",
        "chore: seed checkout",
        "-m",
        "Seed the plan the reservation is declared in.",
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
    queueing.forget_filled()
    return root


def _config() -> dict:
    return json.loads(json.dumps(CONFIG))


def _service_pass(repository: Path) -> dict:
    """One automatic filing pass, as the admission service runs it."""
    return queueing.PlanQueue().fill(
        config_for=lambda _project: _config(),
        projects={PROJECT: repository / "docs"},
    )


def _coordinators_dispatch(repository: Path) -> dict:
    return dispatch_batch.queue_plan(
        PROJECT,
        PLAN,
        session=SESSION,
        config_for=lambda _project: _config(),
        repo_root=repository,
    )


def _live_for(section: str) -> list[dict]:
    rows = []
    for pointer in runs.list_live(project=PROJECT):
        node = pointer.get("node") or {}
        name = str(node.get("section") or pointer.get("section") or "")
        if name == section:
            rows.append(pointer)
    return rows


def _filed_sections() -> list[str]:
    return sorted(
        str((pointer.get("node") or {}).get("section") or pointer.get("section") or "")
        for pointer in runs.list_live(project=PROJECT)
        if str(pointer.get("phase") or "") in FILED
    )


def test_one_pass_files_the_sections_and_holds_the_reserved_one(
    repository: Path,
) -> None:
    """A service pass queues s1 and s3 and leaves the reserved s2 unqueued."""
    report = _service_pass(repository)

    assert _live_for(RESERVED) == [], _live_for(RESERVED)
    assert "s1" in _filed_sections(), _filed_sections()
    assert "s3" in _filed_sections(), _filed_sections()

    plan_row = report["projects"][0]["plans"][0]
    reserved = plan_row.get("reserved") or []
    assert [row["section"] for row in reserved] == [RESERVED], plan_row
    assert "reserved" in reserved[0]["reason"], reserved[0]


def test_an_idle_wait_files_nothing_for_the_reserved_section(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued request waiting on s2 files nothing for it, naming it reserved."""
    monkeypatch.setattr(
        flight,
        "resolve",
        lambda *_arguments, **_keywords: types.SimpleNamespace(config=_config()),
    )
    queue_admission.queue_requests(
        [
            TaskNode(
                id="waiter-s3",
                goal="build s3",
                plan=PLAN,
                section="s3",
                done_when="the s3 check passes",
                write_paths=["s3.txt"],
                time_budget="20m",
                spec_level="exact",
            )
        ],
        project=PROJECT,
        session=SESSION,
        repo_root=repository,
        config=_config(),
        run_ids={"waiter-s3": "r-waiter-s3"},
    )

    queue_admission.advance_waiting_requests(runs.list_live(project=PROJECT))

    assert _live_for(RESERVED) == [], _live_for(RESERVED)
    waiter = runs.read_pointer("r-waiter-s3")
    assert isinstance(waiter, dict), waiter
    assert waiter.get("upstream_filed") in (None, []), waiter.get("upstream_filed")
    reasons = " ".join(
        str(row.get("reason") or "") for row in waiter.get("upstream_unqueued") or []
    )
    assert "reserved" in reasons, waiter.get("upstream_unqueued")


def test_a_coordinators_whole_plan_dispatch_queues_the_reserved_section(
    repository: Path,
) -> None:
    """A coordinator's own dispatch files all three sections, reserved included."""
    result = _coordinators_dispatch(repository)

    rows = {row["section"]: row for row in result["results"]}
    assert rows[RESERVED]["status"] in FILED, rows
    assert _live_for(RESERVED), result
    assert _filed_sections() == sorted(SECTIONS), _filed_sections()
