"""Every promotion obligation's advised command is accepted by the verb it names.

A refused or failed promotion leaves a duty whose ``next_command`` is replayed by
a coordinator. The ``complete`` verb refuses a non-passing gate without an
outcome ("a non-passing gate requires --outcome"), so an advised command that
names ``--gate not-run`` and no ``--outcome`` sends the coordinator into a second
refusal and leaves them to work out the missing option.

This module reads the command each such obligation prints for a fixture run,
parses it with the verb's own argument parser and runs it through the CLI. The
refusal that is asserted absent is the missing or unknown option; any other
refusal a promotion raises (a missing review, an unmeasured gate) is the verb
still working on the run, not a malformed command.

Every crew directory resolves inside the temporary configuration home that the
session fixture installs, so the operator's own stores are never read or
written.
"""

from __future__ import annotations

import importlib
import json
import shlex

import click
import pytest
from click.testing import CliRunner

from reckon.cli import main
from reckon.crew import promotion_requests, runs
from tests.helpers.git import git

obligations = importlib.import_module("reckon.crew.obligations")

PROJECT = "promotion-advice-fixture"
SESSION = "promotion-advice-session"
RUN = "r-promotion-advice"

# The refusal ``complete`` raises for a non-passing gate the caller gave no
# summary for. The advised command must never reproduce it as printed.
MISSING_OUTCOME = "requires --outcome"
UNKNOWN_OPTION = "no such option"


@pytest.fixture()
def delivered(tmp_path):
    """A delivered run whose manifest carries a commit but no passing gate arm.

    The manifest's ``status`` is terminal and no worker is live, so a completion
    is offered; with no completed passing arm the composed verdict is
    ``not-run``, which is the case a refused promotion leaves behind.
    """
    root = tmp_path / "repo"
    root.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Fixture"),
        ("config", "user.email", "fixture@example.invalid"),
    ):
        git(root, *args)
    (root / "seed.txt").write_text("base\n")
    git(root, "add", "seed.txt")
    git(root, "commit", "-qm", "test: seed fixture")
    base = git(root, "rev-parse", "HEAD")
    (root / "seed.txt").write_text("delivered\n")
    git(root, "add", "seed.txt")
    git(root, "commit", "-qm", "test: deliver fixture")
    head = git(root, "rev-parse", "HEAD")
    manifest = tmp_path / "manifest.md"
    manifest.write_text(
        f"status: complete\ncommits: [{head}]\nlanding: delivered the seed change\n"
    )
    pointer = {
        "run_id": RUN,
        "project": PROJECT,
        "session": SESSION,
        "phase": "complete",
        "repo": str(root),
        "worktree": str(root),
        "base_sha": base,
        "manifest_path": str(manifest),
        "process_alive": False,
        "role": "implement",
        "node": {"id": "promotion-advice", "write_paths": ["seed.txt"]},
    }
    runs._write_json(runs.pointer_path(RUN), pointer)
    return pointer, head


def _duty(pointer, kind="promotion-failed", command=None):
    return {
        "kind": kind,
        "run_id": pointer["run_id"],
        "age_seconds": 1,
        "next_command": command
        or f"reckon crew complete --run {pointer['run_id']} --gate passed",
    }


def _parse(command: str):
    """Parse one advised command with the verb's own argument parser."""
    tokens = shlex.split(command)
    assert tokens.pop(0) == "reckon"
    group = main
    context = None
    while isinstance(group, click.Group):
        context = group.make_context(group.name, tokens, parent=context)
        name, group, tokens = group.resolve_command(
            context, context._protected_args + context.args
        )
    return group.make_context(name, tokens, parent=context)


def _assert_runnable(command: str) -> str:
    """Parse and invoke one advised command, refusing only a malformed option.

    A missing required argument or an unknown option is the defect this module
    guards. Any other refusal the verb raises means the command reached the run
    and judged it, which is not this module's subject.
    """
    _parse(command)
    result = CliRunner().invoke(main, shlex.split(command)[1:])
    output = str(result.output)
    assert result.exit_code != 2, output
    assert MISSING_OUTCOME not in output, output
    assert UNKNOWN_OPTION not in output.lower(), output
    return output


@pytest.mark.parametrize(
    "kind",
    [
        "promotion-failed",
        "review-ready",
        "promotable-stale",
        obligations.HELD_BY_FINISHED_RUN_DUTY_KIND,
    ],
)
def test_every_settlement_duty_advises_a_runnable_command(delivered, kind):
    pointer, _head = delivered
    rows, _deferred = obligations._partition_acknowledged([_duty(pointer, kind)], {})
    assert rows, f"{kind} produced no duty"
    for row in rows:
        _assert_runnable(row["next_command"])


def test_the_promotion_failure_duty_advises_a_runnable_command(delivered):
    """The request-backed duty composes its own command, before any normalising."""
    pointer, _head = delivered
    _write_failed_request(pointer, gate="not-run")
    items = promotion_requests.failure_obligations(PROJECT, SESSION)
    assert items, "the failed request produced no duty"
    for item in items:
        _assert_runnable(item["next_command"])


def _write_failed_request(pointer, *, gate: str) -> None:
    path = promotion_requests._requests_dir() / f"{pointer['run_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "run_id": pointer["run_id"],
                "phase": "promotion-failed",
                "project": pointer["project"],
                "session": pointer["session"],
                "finished_at": "2026-11-29T10:00:00+00:00",
                "error": "the evidenced gate could not produce an outcome",
                "options": {"gate": gate},
            }
        )
    )


def test_the_promotion_failure_command_is_the_outcome_gate_case(delivered):
    """The negative control: this case is the one that raised --outcome.

    At the base revision the composed command names ``--gate not-run`` with no
    outcome and the verb refuses it for the missing option; after the fix the
    composed command carries the outcome and the verb accepts it.
    """
    pointer, _head = delivered
    command = obligations.recovery_classification._promotion_command(
        pointer["run_id"], pointer, [delivered[1]]
    )
    assert "--gate not-run" in command, command
    _assert_runnable(command)
