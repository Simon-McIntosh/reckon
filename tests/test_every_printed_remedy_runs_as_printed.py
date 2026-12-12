"""Every promotion remedy the obligations print is accepted as the verb is printed.

A coordinator pastes an obligation row's ``next_command``, so the composition
has to state the options the state requires. Three delivered states print a
``crew complete`` remedy: a run whose gate is not recorded as passing needs an
``--outcome``; a run whose passing head nothing has landed needs ``--land``,
because a plain promotion refuses a head the primary branch does not carry; and
a run whose review is complete and awaits its promotion needs the landing the
reviewed delivery calls for.

The test parses every printed command with the CLI's own argument parser and
runs the ones that do not merge in dry-run, so the refusal that surfaces (if
the run is judged and refused) is never a missing or unknown option.
``--land`` and ``--dry-run`` are a deliberate conflict, so a command that
lands is validated by its parser and by the assertion that names the landing
its head requires.

Every crew directory resolves inside the temporary configuration home the
session fixture installs, so the operator's stores are never read or written.
"""

from __future__ import annotations

import importlib
import json
import shlex
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from reckon import _plan_html, cli
from reckon.crew import promotion_requests, runs
from reckon.crew import review as review_module
from tests.conftest import EXECUTABLE_GATE_COMMAND
from tests.helpers.git import git
from tests.helpers.review import with_positive_control

obligations = importlib.import_module("reckon.crew.obligations")

PROJECT = "printed-remedy-fixture"
PLAN = "printed-remedy-target"
SESSION = "printed-remedy-session"

NOT_RUN = "r-20261130T090000000001-not-run"
UNLANDED = "r-20261130T090000000002-unlanded"
AWAITING = "r-20261130T090000000003-awaiting"
LANDED = "r-20261130T090000000004-landed"

# The refusals that mean the printed command is malformed. A promotion that
# judges the run and refuses it for its evidence is the verb working, not this
# module's subject.
MALFORMED_REFUSALS = (
    "requires --outcome",
    "no such option",
)
# ``--land`` merges and pushes, so the verb refuses it under ``--dry-run``.
# That conflict is a promise the dry run keeps, not a malformed argument.
LAND_UNDER_DRY_RUN = "which --dry-run promises not to do"


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> Path:
    """A committed repository with an origin, mounted as the project's docs."""
    root = tmp_path / "repo"
    plan = root / "docs" / "plans" / f"{PLAN}.html"
    plan.parent.mkdir(parents=True)
    bare = (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{PLAN}</title>"
        '</head><body><main class="plan-doc"></main></body></html>\n'
    )
    plan.write_text(
        _plan_html.write_state(
            bare,
            {
                "type": "plan",
                "slug": PLAN,
                "title": "Printed Remedy Target",
                "status": "active",
                "version": 0,
                "comments": {},
                "decisions": {
                    "landing": {
                        "choice": "manual",
                        "rationale": "Confirm the delivered work before publication.",
                    }
                },
            },
        ),
        encoding="utf-8",
    )
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "worker@example.invalid")
    git(root, "config", "user.name", "Worker")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    git(root, "add", "seed.txt", "docs")
    git(root, "commit", "-q", "-m", "chore: seed repository")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-q", str(origin))
    git(root, "remote", "add", "origin", str(origin))
    git(root, "push", "-qu", "origin", "main")
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _review(run_id: str, base: str, head: str) -> None:
    record = review_module.parse_review(
        with_positive_control(
            "\n".join(f"SCORE {name}: 20" for name in review_module.REVIEW_DIMENSIONS)
        )
    )
    record.update(
        project=PROJECT,
        reviewed_run_id=run_id,
        review_run_id=f"r-review-of-{run_id}",
        reviewed_base_sha=base,
        reviewed_head_sha=head,
    )
    review_module.store_review(record)


def _seed(
    repository: Path,
    tmp_path: Path,
    run_id: str,
    *,
    after_suite: bool,
    on_branch: bool = False,
) -> dict:
    """One delivered run on its own detached tree, with its review stored."""
    base = git(repository, "rev-parse", "HEAD")
    if on_branch:
        # The primary branch already carries this head, so the checkout
        # itself is the run's tree and nothing is delivered past it.
        worktree = repository
        head = base
    else:
        worktree = tmp_path / "trees" / run_id
        worktree.parent.mkdir(parents=True, exist_ok=True)
        git(repository, "worktree", "add", "--detach", str(worktree), base)
        (worktree / f"{run_id}.txt").write_text("delivered\n", encoding="utf-8")
        git(worktree, "add", f"{run_id}.txt")
        git(worktree, "commit", "-qm", f"feat: deliver {run_id}")
        head = git(worktree, "rev-parse", "HEAD")
    manifest = tmp_path / f"{run_id}.md"
    log = tmp_path / f"{run_id}.log"
    log.write_text("1 passed\nEXIT=0\n", encoding="utf-8")
    arm = {
        "revision": head,
        "command": EXECUTABLE_GATE_COMMAND,
        "exit_status": 0,
        "log_path": str(log),
        "completed": True,
        "failure_count": 0,
        "failure_ids": [],
    }
    lines = [
        f"node: {run_id}",
        "status: complete",
        f"commits: [{head}]",
        f"changed_paths: {json.dumps([f'{run_id}.txt'])}",
        f"tests: {EXECUTABLE_GATE_COMMAND}",
        f"baseline_suite: {json.dumps({**arm, 'revision': base})}",
        "checkpoint: Completed the delivered fixture.",
        "landing: Delivered the candidate and its passing check.",
        "negative_control: none: fixture delivery",
    ]
    if after_suite:
        lines.append(f"after_suite: {json.dumps(arm)}")
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repository),
        "worktree": str(worktree),
        "base_sha": base,
        "role": "implement",
        "phase": "blocked",
        "launch": "in-harness",
        "process_alive": False,
        "manifest_path": str(manifest),
        "node": {
            "id": run_id,
            "plan": PLAN,
            "section": "delivered",
            "role": "implement",
            "write_paths": [f"{run_id}.txt"],
            "time_budget": "20m",
        },
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    _review(run_id, base, head)
    return {**pointer, "head": head, "base": base}


def _refusal_request(pointer: dict) -> None:
    """A stored promotion request the previous attempt was refused on."""
    runs._write_json(
        promotion_requests._request_path(pointer["run_id"]),
        {
            "run_id": pointer["run_id"],
            "project": PROJECT,
            "session": SESSION,
            "phase": "promotion-failed",
            "kind": "command",
            "requested_at": "2026-11-30T08:00:00+00:00",
            "finished_at": "2026-11-30T08:01:00+00:00",
            "priority_override": None,
            "error": "the primary branch does not carry the reviewed head",
            "options": {"gate": "passed", "failure_classification": ""},
        },
    )


def _printed(project: str = PROJECT, session: str = SESSION) -> dict[str, str]:
    view = obligations.obligations(project, session)
    printed: dict[str, str] = {}
    for row in view["obligations"]:
        command = str(row.get("next_command") or "")
        if "complete" in command and "crew" in command:
            printed.setdefault(str(row["run_id"]), command)
    return printed


def _parse(command: str):
    """Parse one printed command with the CLI's own argument parser."""
    tokens = shlex.split(command)
    assert tokens.pop(0) == "reckon"
    group = cli.main
    context = None
    while isinstance(group, click.Group):
        context = group.make_context(group.name, tokens, parent=context)
        name, group, tokens = group.resolve_command(
            context, context._protected_args + context.args
        )
    return group.make_context(name, tokens, parent=context)


def _assert_accepted_as_printed(command: str) -> None:
    """Parse the command, then run it in dry-run unless it lands."""
    parsed = _parse(command)
    assert parsed.params["gate"] in {"passed", "failed", "not-run"}, command
    if parsed.params.get("land"):
        return
    result = CliRunner().invoke(cli.main, [*shlex.split(command)[1:], "--dry-run"])
    output = str(result.output)
    assert result.exit_code == 0, output
    for refusal in MALFORMED_REFUSALS:
        assert refusal not in output, output
    assert LAND_UNDER_DRY_RUN not in output, output


def test_the_not_run_remedy_is_accepted_as_printed(repository, tmp_path):
    _seed(repository, tmp_path, NOT_RUN, after_suite=False)
    command = _printed()[NOT_RUN]
    assert "--gate not-run" in command, command
    _assert_accepted_as_printed(command)
    assert "--outcome" in command, command


def test_the_unlanded_passing_remedy_is_accepted_as_printed(repository, tmp_path):
    pointer = _seed(repository, tmp_path, UNLANDED, after_suite=True)
    _refusal_request(pointer)
    command = _printed()[UNLANDED]
    assert "--gate passed" in command, command
    # The run's head is on its own tree and nothing landed it, so a plain
    # promotion is refused for the head the primary branch lacks.
    assert "--land" in command, command
    _assert_accepted_as_printed(command)


def test_the_awaiting_promotion_remedy_is_accepted_as_printed(repository, tmp_path):
    _seed(repository, tmp_path, AWAITING, after_suite=True)
    command = _printed()[AWAITING]
    assert "--gate passed" in command, command
    assert "--land" in command, command
    _assert_accepted_as_printed(command)


def test_the_landing_composer_reads_the_shared_option_values_reader():
    """One reader of a token shape, so the two cannot drift apart."""
    from reckon.crew import placement

    assert obligations.option_values is placement.option_values


def test_a_landed_head_keeps_the_plain_remedy(repository, tmp_path):
    pointer = _seed(repository, tmp_path, LANDED, after_suite=True, on_branch=True)
    command = (
        f"reckon crew complete --run {LANDED} --gate passed --wait "
        f"--commit {pointer['head']}"
    )
    # The primary branch already carries the promoted head, so a plain
    # promotion is accepted and the composer leaves the command as it is.
    assert obligations._landing_for_a_passing_head(command, pointer) == command


def test_an_unlanded_head_gains_its_landing(repository, tmp_path):
    pointer = _seed(repository, tmp_path, UNLANDED, after_suite=True)
    command = (
        f"reckon crew complete --run {UNLANDED} --gate passed --wait "
        f"--commit {pointer['head']}"
    )
    assert (
        obligations._landing_for_a_passing_head(command, pointer) == command + " --land"
    )
