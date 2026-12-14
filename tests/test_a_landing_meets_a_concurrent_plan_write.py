"""A landing finishes when a second writer commits the plan underneath it.

The landing takes a preimage of the plan before promotion and writes its
comment into the document on disk. A second writer — a peer promotion landing
its own section comment from a copy it read a moment earlier — can commit the
plan between that snapshot and the landing's commit, and its commit carries the
copy's bytes, not the landing's comment. The landing then meets a committed
document that no longer holds its record.

Refusing there leaves the run half-landed: its ledger row is written but
untracked, its head unmerged and its pointer live, which is a coordinator's
hand edit away from being finished. The landing instead appends its comment to
the committed document again and commits, so both records survive.
"""

from __future__ import annotations

# ruff: noqa: F811 - the fixture is imported and also named as each test's parameter.
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from reckon import _plan_html, ledger
from reckon import cli as cli_module
from reckon.crew import promotion
from reckon.crew.promotion_scope import _landing_comment_update
from reckon.crew.runs import pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import _complete_land
from tests.test_a_landing_survives_a_plan_edit import (  # noqa: F401 - fixture
    PLAN_PATH,
    PROJECT,
    SECTION,
    _commit_plan,
    _is_ancestor,
    run,
)

PEER_RUN_ID = "r-20261210T060222800726-peer-landing"


def _commit_a_peer_landing_comment(repository: Path, preimage: bytes) -> None:
    """A second landing commits its comment from a copy read before ours."""
    text = preimage.decode("utf-8")
    state = _plan_html.read_state(text)
    payload, _anchor, _comment, _existing = _landing_comment_update(
        state,
        section=SECTION,
        run_id=PEER_RUN_ID,
        narrative="the peer run's own landing record",
        author="reckon coordinator",
        when="2026-12-10T06:12:00Z",
    )
    payload = {**payload, "version": int(state.get("version") or 0) + 1}
    rendered = _plan_html.write_state(text, payload, drop_authored_impl_meta=True)
    (repository / PLAN_PATH).write_text(rendered, encoding="utf-8")
    _commit_plan(repository, "promote(peer): not-run")


def _commit_a_prose_edit(repository: Path, preimage: bytes) -> None:
    """A second writer commits an authored prose edit read before ours."""
    text = preimage.decode("utf-8").replace(
        "The authored text.", "The editor's later prose."
    )
    (repository / PLAN_PATH).write_text(text, encoding="utf-8")
    _commit_plan(repository, "docs: the editor's later prose")


def _inject_a_second_writer(
    monkeypatch: pytest.MonkeyPatch,
    writer,
) -> None:
    """Run the second writer's commit between the snapshot and the commit.

    ``_commit_with_plan_snapshot`` is reached after the landing has written its
    comment and the ledger row, and before it stages and commits either, which
    is the window the second writer's commit landed in.
    """
    real = promotion._commit_with_plan_snapshot

    def wrapper(snapshot, **kwargs):
        if snapshot is not None:
            writer(snapshot)
        return real(snapshot, **kwargs)

    monkeypatch.setattr(promotion, "_commit_with_plan_snapshot", wrapper)


def _assert_the_landing_finished(
    run: dict[str, Any], *, commented: bool = True
) -> None:
    repository = run["repository"]
    head_plan = _git(repository, "show", f"HEAD:{PLAN_PATH}")
    assert _is_ancestor(run["origin"], run["head"], "main"), (
        "the reviewed head never landed"
    )
    row = Path(ledger.run_path(PROJECT, run["run_id"], repository))
    relative = row.relative_to(repository).as_posix()
    assert _git(repository, "ls-files", "--", relative), (
        "the landing left its ledger row uncommitted"
    )
    assert _git(repository, "status", "--porcelain", "--", relative) == ""
    assert not pointer_path(run["run_id"]).exists(), "the landing left its pointer live"
    if commented:
        assert "c-run-" + run["run_id"] in head_plan, (
            "the landing's own comment is missing from the committed plan"
        )


def test_a_landing_meets_a_peer_comment_committed_after_its_snapshot(
    run: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = run["repository"]
    _inject_a_second_writer(
        monkeypatch,
        lambda snapshot: _commit_a_peer_landing_comment(repository, snapshot.content),
    )

    result = _complete_land(run)

    assert result.exit_code == 0, result.output
    _assert_the_landing_finished(run)
    head_plan = _git(repository, "show", f"HEAD:{PLAN_PATH}")
    assert "c-run-" + PEER_RUN_ID in head_plan, (
        "the second writer's landing record was dropped from the committed plan"
    )


def test_a_landing_meets_a_committed_prose_edit_after_its_snapshot(
    run: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = run["repository"]
    _inject_a_second_writer(
        monkeypatch,
        lambda snapshot: _commit_a_prose_edit(repository, snapshot.content),
    )

    result = _complete_land(run)

    assert result.exit_code == 0, result.output
    _assert_the_landing_finished(run)
    assert "The editor's later prose." in _git(repository, "show", f"HEAD:{PLAN_PATH}")


def test_a_landing_that_writes_no_comment_meets_a_committed_plan_edit(
    run: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A landing with nothing to write on the plan is not in conflict with it."""
    repository = run["repository"]
    _inject_a_second_writer(
        monkeypatch,
        lambda snapshot: _commit_a_prose_edit(repository, snapshot.content),
    )

    result = CliRunner().invoke(
        cli_module.main,
        [
            "crew",
            "complete",
            "--wait",
            "--run",
            run["run_id"],
            "--gate",
            "passed",
            "--commit",
            run["head"],
            "--outcome",
            "",
            "--checkout-path",
            str(repository),
            "--no-impl-change",
            "the fixture lands one file and moves no plan",
            "--gate-command",
            "true",
            "--gate-exit-status",
            "0",
            "--gate-log-path",
            str(run["gate_log"]),
            "--land",
        ],
    )

    assert result.exit_code == 0, result.output
    _assert_the_landing_finished(run, commented=False)
    assert "The editor's later prose." in _git(repository, "show", f"HEAD:{PLAN_PATH}")
    plan_text = _git(repository, "show", f"HEAD:{PLAN_PATH}")
    assert "c-run-" not in plan_text, (
        "a landing that wrote no comment landed one anyway"
    )
