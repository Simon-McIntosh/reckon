"""A section's own gate command reaches the run and the lander's arm.

A plan section may declare the command its nodes are measured with, so a
section whose work lives in one test file is measured over that file rather
than over the project's whole suite. The declaration is prose in the section,
read at dispatch, carried on the run as its gate declaration and as the
command the landing pass arms, and refused when it names more than one shell
command — a declaration is one command or it is not a gate. A section that
declares none keeps the project's armed command, so the two paths are measured
by the same instrument and the difference is only which command it names.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from reckon.crew import (
    dispatch_batch,
    landing_measure,
    queue_admission,
    queue_landing,
    runs,
)

PROJECT = "proj"
SESSION = "coordinator-a"
PLAN = "plan-a"
LANE = "stub-lane"
TEST_FILE = "tests/test_declared_gate.py"

DECLARED_COMMAND = f"pytest {TEST_FILE} -q"
PROJECT_COMMAND = f"pytest {TEST_FILE} --tb=no -q"

CONFIG = {
    "default_backend": LANE,
    "local_backend": LANE,
    "backends": {
        LANE: {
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

NEGATIVE_CONTROL = (
    "Changing the helper's return value in src/module.py makes the check fail."
)


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


def _plan_document() -> str:
    quote = '"'
    declared = (
        "<p>Measure this section with one command.</p>"
        f"<p>Gate command: <code>{DECLARED_COMMAND}</code></p>"
    )
    undeclared = "<p>Measure this section with the project's own command.</p>"
    compound = (
        "<p>The declaration names two commands rather than one.</p>"
        f"<p>Gate command: {DECLARED_COMMAND} &amp;&amp; {PROJECT_COMMAND}</p>"
    )
    return (
        "<!doctype html>\n"
        f"<meta name={quote}docs-project{quote} content={quote}{PROJECT}{quote}>\n"
        f"<meta name={quote}reckon-type{quote} content={quote}plan{quote}>\n"
        f"<meta name={quote}plan-slug{quote} content={quote}{PLAN}{quote}>\n"
        f"<meta name={quote}plan-status{quote} content={quote}active{quote}>\n"
        f"<h2 id={quote}s1{quote}>§1</h2>{declared}\n"
        f"<h2 id={quote}s1-1{quote}>§1.1</h2>{declared}\n"
        f"<h2 id={quote}s2{quote}>§2</h2>{undeclared}\n"
        f"<h2 id={quote}s3{quote}>§3</h2>{compound}\n"
    )


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))

    repository = tmp_path / "checkout"
    scripts = repository / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    state = repository / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    plans = repository / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / f"{PLAN}.html").write_text(_plan_document(), encoding="utf-8")
    module = repository / "src" / "module.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("def helper():\n    return 1\n", encoding="utf-8")
    check = repository / TEST_FILE
    check.parent.mkdir(parents=True)
    check.write_text("def test_the_declared_gate_runs():\n    pass\n", encoding="utf-8")
    _git(repository, "init", "-q", "-b", "main")
    _git(repository, "config", "user.email", "worker@example.invalid")
    _git(repository, "config", "user.name", "Worker")
    _git(repository, "add", "--", "docs", "src", "tests", "skills")
    _git(repository, "commit", "-q", "-m", "chore: seed the gate checkout")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    return repository


def _entry(section: str, node: str) -> dict:
    return {
        "project": PROJECT,
        "plan": PLAN,
        "section": section,
        "node": node,
        "role": "implement",
        "spec_level": "exact",
        "goal": "Measure the section with the command it declares.",
        "done_when": f"pytest {TEST_FILE} reports 1 passed.",
        "write_paths": [TEST_FILE],
        "negative_control": NEGATIVE_CONTROL,
        "time_budget": "20m",
        "allow_unreviewed_plan": True,
        "local": True,
    }


def _queue(repository: Path, entries: list[dict], config: dict) -> dict:
    return dispatch_batch.queue_batch(
        entries,
        session=SESSION,
        config_for=lambda _project: json.loads(json.dumps(config)),
        repo_root=repository,
    )


def _launch(repository: Path, config: dict, section: str, node: str) -> dict:
    result = _queue(repository, [_entry(section, node)], config)
    assert result["queued"] == 1, json.dumps(result, indent=2)
    run_id = result["results"][0]["run_id"]
    admitted = queue_admission.admit_once(
        config_for=lambda _pointer: json.loads(json.dumps(config)),
        launcher=lambda plan, *, log_path, stderr_path, prompt_path: os.getpid(),
    )
    assert run_id in admitted["launched"], admitted
    return runs.read_pointer(run_id)


def _captured_arm_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pointer: dict
) -> str:
    """The command the lander's arm is handed for one delivered run.

    The checkout machinery is stubbed, so the assertion is about the command
    the landing pass selects — the run record is the only input to the arm —
    rather than about a suite run this test would have to pay for.
    """
    seen: list[str] = []

    def measure_run(*, command: str, head_sha: str, project: str, **kwargs):
        seen.append(command)
        return landing_measure.Measurement(
            command=command,
            suite={},
            population={},
            head=head_sha,
            project=project,
        )

    @contextlib.contextmanager
    def scratch(*args, **kwargs) -> Iterator[Path]:
        scratch_tree = tmp_path / "arm"
        scratch_tree.mkdir(exist_ok=True)
        yield scratch_tree

    monkeypatch.setattr(landing_measure, "measure_run", measure_run)
    monkeypatch.setattr(landing_measure, "base_tree_for_measure", scratch)
    monkeypatch.setattr(
        landing_measure, "delivered_paths", lambda *args, **kwargs: [TEST_FILE]
    )
    monkeypatch.setattr(landing_measure, "measures_on_partition", lambda config: False)
    monkeypatch.setattr(
        queue_landing,
        "_primary_revision",
        lambda pointer: str(pointer.get("base_sha") or ""),
    )
    monkeypatch.setattr(queue_landing, "_measure_config", lambda pointer: {})
    monkeypatch.setattr(queue_landing, "_measure_timeout", lambda pointer: 900.0)
    monkeypatch.setattr(queue_landing, "_landed_elsewhere", lambda *a, **k: False)
    monkeypatch.setattr(queue_landing, "_record_suite_evidence", lambda *a, **k: None)

    def derive(pointer, *, changed, tree, revision):
        return {"test_files": [], "changed": list(changed)}

    from reckon.crew import delivery_scope

    monkeypatch.setattr(delivery_scope, "derive", derive)

    head = str(pointer.get("base_sha") or "head-sha")
    measured = queue_landing._measure_delivery(
        pointer,
        str(pointer["run_id"]),
        head,
        str(pointer["repo"]),
    )
    assert seen, measured.unreadable
    return seen[0]


# ── a declared command is the run's gate and the lander's arm ───────────────


def test_a_declared_section_gate_is_carried_and_measured(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pointer = _launch(project, CONFIG, "s1", "declared-gate")

    assert pointer["gate_declaration"]["command"] == DECLARED_COMMAND
    assert pointer["suite_command"] == DECLARED_COMMAND

    arm_command = _captured_arm_command(monkeypatch, tmp_path, pointer)

    assert arm_command == DECLARED_COMMAND


# ── an undeclared section keeps the project's armed command ─────────────────


def test_an_undeclared_section_is_measured_with_the_projects_command(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = json.loads(json.dumps(CONFIG))
    config["gates"] = {"suite_command": PROJECT_COMMAND}

    pointer = _launch(project, config, "s2", "undeclared-gate")

    assert "gate_declaration" not in pointer
    assert pointer["suite_command"] == PROJECT_COMMAND

    arm_command = _captured_arm_command(monkeypatch, tmp_path, pointer)

    assert arm_command == PROJECT_COMMAND


# ── a declaration that is not one shell command is refused ──────────────────


def test_a_declaration_naming_two_commands_is_refused_naming_the_section(
    project: Path,
) -> None:
    result = _queue(project, [_entry("s3", "compound-gate")], CONFIG)

    assert result["refused"] == 1, result
    row = result["results"][0]
    assert row["status"] == "refused", row
    reason = str(row["reason"])
    assert f"{PROJECT}:{PLAN}#s3" in reason, reason
    assert "single shell command" in reason, reason
    assert "&&" in reason, reason


def test_a_declaration_carrying_a_placeholder_is_refused_naming_the_section(
    project: Path,
) -> None:
    """A declaration that describes the check cannot be executed as one."""
    document = _plan_document().replace(
        f"<p>Gate command: <code>{DECLARED_COMMAND}</code></p>",
        "<p>Gate command: pytest &lt;the test file&gt; -q</p>",
    )
    plan_path = project / "docs" / "plans" / f"{PLAN}.html"
    plan_path.write_text(document, encoding="utf-8")

    result = _queue(project, [_entry("s1", "placeholder-gate")], CONFIG)

    assert result["refused"] == 1, result
    reason = str(result["results"][0]["reason"])
    assert f"{PROJECT}:{PLAN}#s1" in reason, reason
    assert "single shell command" in reason, reason
    assert "angle-bracket placeholder" in reason, reason


# ── every authored spelling reads the one declaration ───────────────────────


def test_a_dotted_spelling_reads_the_declaration_authored_under_the_hyphenated_id(
    project: Path,
) -> None:
    """A request may spell a numbered section either way the plan was authored.

    The dispatch reads the declaration through the shared section id
    candidates, so the dotted spelling finds the paragraph authored beside the
    hyphenated id instead of refusing with the prose reader's own vocabulary.
    """
    pointer = _launch(project, CONFIG, "s1.1", "dotted-spelling-gate")

    assert pointer["gate_declaration"]["command"] == DECLARED_COMMAND
    assert pointer["suite_command"] == DECLARED_COMMAND


def test_a_section_absent_from_the_plan_keeps_its_own_refusal(
    project: Path,
) -> None:
    """An absent section is reported by the plan-visibility path, not this read.

    The gate reader yields nothing for a section the plan does not author, so
    the dispatch goes on to refuse with the plan and section named in a form
    the caller can correct. Answering the absence here would refuse an entry
    that supplied every field it needed for reasons the plan-visibility
    refusal does not describe.
    """
    from reckon.crew import TaskNode

    node = TaskNode(
        id="absent-section-gate",
        goal="Measure a section the plan does not declare.",
        plan=PLAN,
        section="§8",
        role="implement",
        spec_level="exact",
        done_when=f"pytest {TEST_FILE} reports 1 passed.",
        write_paths=[TEST_FILE],
        negative_control=NEGATIVE_CONTROL,
        time_budget="20m",
    )

    filled = dispatch_batch.apply_section_defaults(
        node, project=PROJECT, repo_root=project
    )

    assert "gate_command" not in filled, filled
    assert node.gate_command == ""


def test_a_dotted_spelling_finds_the_sections_queue_answer() -> None:
    """A row authored under one spelling answers a request under the other."""
    rows = {"s1-1": {"section": "s1-1", "may": True}}

    class _Answers(dispatch_batch._QueueReads):
        def __init__(self) -> None:
            pass

        def answers(self, *args, **kwargs):
            return rows

    assert _Answers().answer(PROJECT, PLAN, "s1.1") == rows["s1-1"]
