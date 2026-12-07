"""An idle wait files only the section it names, never its plan's width.

A request waiting on an unbuilt section is filed by the admission pass so the
work one step upstream is somebody's. That filing is not a coordinator's
dispatch: a coordinator chooses which of a plan's sections to load, and a wait
files nothing it did not name. So the pass files the section the wait names and
leaves every other section of that plan alone, which is what keeps a plan's
width the coordinator's decision rather than a side effect of one request's
upstream.

It also files nothing for a coordinator's own account of the section: one an
open decision holds, one their acknowledged hold covers, or one whose request
was discarded before. Each of those is a decision an automatic filing must not
undo.

At base the whole-plan dispatch files every implementable section, so the first
case here files the plan's third section as well as its first.
"""

from __future__ import annotations

import json
import subprocess
import types
from pathlib import Path

import pytest

from reckon import flight
from reckon.crew import promotion, queue_admission, queue_edit, runs
from reckon.crew.node import TaskNode

PROJECT = "proj"
SESSION = "coordinator-a"
PLAN = "plan-target"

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


def _config(overrides: dict | None = None) -> dict:
    config = json.loads(json.dumps(CONFIG))
    config.update(overrides or {})
    return config


def _run(repository: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "--no-pager", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
    )


def _attribute(value: object) -> str:
    return json.dumps(value).replace('"', "&quot;")


def _plan_html(*, decision_sections: tuple[str, ...] = ()) -> str:
    """One plan with three implementable sections, the second waiting on the first."""
    declarations = {"s1": "implementable", "s2": "implementable", "s3": "implementable"}
    depends_on = {"s2": [f"{PLAN}#s1"]}
    decisions = ""
    if decision_sections:
        scoped = ",".join(decision_sections)
        decisions = (
            '<section data-reckon="decisions" id="decisions" class="r-decisions">\n'
            f'<div class="r-dec" data-key="route" data-choice="" data-sections="{scoped}">\n'
            '<p class="r-dec-q">which route?</p>\n'
            '<p class="r-dec-ctx">only this section waits on the answer</p>\n'
            '<p class="r-dec-rat"></p>\n'
            "</div>\n</section>\n"
        )
    headings = "\n".join(
        f'<h2 id="s{index}">§{index}</h2>\n'
        f"<p>Build s{index}.</p>\n"
        f"<p><strong>Done when</strong> the s{index} check passes.</p>"
        for index in (1, 2, 3)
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
        f"{headings}\n{decisions}"
    )


def _write_plan(repository: Path, text: str) -> Path:
    path = repository / "docs" / "plans" / f"{PLAN}.html"
    path.write_text(text, encoding="utf-8")
    return path


def _commit(repository: Path, message: str) -> None:
    _run(repository, "add", "--", "docs")
    _run(repository, "commit", "-q", "-m", message, "-m", "Fixtures the waits read.")


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(config_home / "cache" / "velocity"))

    root = tmp_path / "checkout"
    scripts = root / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    state = root / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    (root / "docs" / "plans").mkdir(parents=True)
    _write_plan(root, _plan_html())
    _run(root, "init", "-q", "-b", "main")
    _run(root, "config", "user.email", "worker@example.invalid")
    _run(root, "config", "user.name", "Worker")
    _run(root, "add", "--", "docs", "skills")
    _run(root, "commit", "-q", "-m", "chore: seed the checkout", "-m", "Seed it.")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


@pytest.fixture()
def project_config(repository: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    holder = {"config": _config()}

    def resolve(*_arguments, **_keywords):
        return types.SimpleNamespace(config=holder["config"])

    monkeypatch.setattr(flight, "resolve", resolve)
    return holder


def _queue_section(repository: Path, section: str, *, run_id: str) -> dict:
    return queue_admission.queue_requests(
        [
            TaskNode(
                id=f"waiter-{section}",
                goal=f"build {section}",
                plan=PLAN,
                section=section,
                done_when=f"the {section} check passes",
                write_paths=[f"{section}.txt"],
                time_budget="20m",
                spec_level="exact",
            )
        ],
        project=PROJECT,
        session=SESSION,
        repo_root=repository,
        config=_config(),
        run_ids={f"waiter-{section}": run_id},
    )


def _live() -> list[dict]:
    return runs.list_live(project=PROJECT)


def _pointer(run_id: str) -> dict:
    pointer = runs.read_pointer(run_id)
    assert isinstance(pointer, dict), run_id
    return pointer


def _requests_for(section: str) -> list[dict]:
    rows = []
    for pointer in _live():
        node = pointer.get("node") or {}
        if str(node.get("plan") or pointer.get("plan") or "") != PLAN:
            continue
        if str(node.get("section") or pointer.get("section") or "") == section:
            rows.append(pointer)
    return rows


def _sections_live() -> list[str]:
    return [
        str((pointer.get("node") or {}).get("section") or "")
        for pointer in _live()
        if str((pointer.get("node") or {}).get("plan") or "") == PLAN
    ]


def test_one_pass_files_the_named_section_only(
    repository: Path, project_config: dict
) -> None:
    """A wait on s1 files s1 under the waiter's session and leaves s3 alone."""
    _queue_section(repository, "s2", run_id="r-waiter")
    queue_admission.advance_waiting_requests(_live())

    assert _sections_live().count("s1") == 1, _live()
    assert _sections_live().count("s3") == 0, _live()
    filed = _requests_for("s1")[0]
    assert str(filed.get("session") or "") == SESSION, filed

    # The filing is reported on the waiting request's own pass row, naming the
    # waiting request and the section filed for it.
    waiter = _pointer("r-waiter")
    assert waiter.get("upstream_filed") == [
        {"request": "r-waiter", "section": "s1", "run_id": filed.get("run_id")}
    ], waiter.get("upstream_filed")
    assert waiter.get("wait_class") == "progressing", waiter


def test_a_second_pass_files_nothing_new(
    repository: Path, project_config: dict
) -> None:
    """Once the named section is filed, the next pass adds no request."""
    _queue_section(repository, "s2", run_id="r-waiter")
    queue_admission.advance_waiting_requests(_live())
    before = sorted(str(row.get("run_id")) for row in _live())

    queue_admission.advance_waiting_requests(_live())

    assert sorted(str(row.get("run_id")) for row in _live()) == before, _live()
    assert _sections_live().count("s1") == 1, _live()
    assert _sections_live().count("s3") == 0, _live()


def test_an_open_decision_keeps_the_section_unfiled(
    repository: Path, project_config: dict
) -> None:
    """An open decision scoped to s1 keeps the wait from filing it."""
    _write_plan(repository, _plan_html(decision_sections=("s1",)))
    _commit(repository, "chore: hold s1 behind a decision")
    _queue_section(repository, "s2", run_id="r-waiter")

    queue_admission.advance_waiting_requests(_live())

    assert _requests_for("s1") == [], _live()
    assert _sections_live().count("s3") == 0, _live()
    waiter = _pointer("r-waiter")
    assert waiter.get("upstream_filed") in (None, []), waiter.get("upstream_filed")
    reasons = " ".join(
        str(row.get("reason") or "") for row in waiter.get("upstream_unqueued") or []
    )
    assert "decision" in reasons, waiter.get("upstream_unqueued")


def test_a_coordinators_hold_keeps_the_section_unfiled(
    repository: Path, project_config: dict
) -> None:
    """A coordinator's hold on the plan keeps the wait from filing its section."""
    _queue_section(repository, "s2", run_id="r-waiter")
    queue_edit.hold_plan(
        PROJECT, PLAN, reason="the coordinator is steering this width", session=SESSION
    )

    queue_admission.advance_waiting_requests(_live())

    assert _requests_for("s1") == [], _live()
    assert _sections_live().count("s3") == 0, _live()
    waiter = _pointer("r-waiter")
    assert waiter.get("upstream_filed") in (None, []), waiter.get("upstream_filed")
    reasons = " ".join(
        str(row.get("reason") or "") for row in waiter.get("upstream_unqueued") or []
    )
    assert "hold" in reasons, waiter.get("upstream_unqueued")


def test_a_discarded_section_is_not_filed(
    repository: Path, project_config: dict
) -> None:
    """A section whose request was discarded is left for a coordinator."""
    _queue_section(repository, "s2", run_id="r-waiter")
    _queue_section(repository, "s1", run_id="r-discarded-s1")
    promotion.discard("r-discarded-s1")

    queue_admission.advance_waiting_requests(_live())

    assert _requests_for("s1") == [], _live()
    assert _sections_live().count("s3") == 0, _live()
