"""A close whose work continues in another plan says so in its outcome.

A close resolves every open followup itself, so a followup appended to carry
the continuation is resolved by the same write and cannot satisfy the rule.
The close's outcome therefore carries it: naming another plan's build
invocation is a continuation, as is recording that the chain ends.
"""

from __future__ import annotations

import pytest

import reckon._store as _store_module
import reckon.mcp as mcp_module
from tests.test_a_plan_closes_in_one_op import (
    SLUG,
    _open_followup,
    _write_evidence,
    _write_plan,
    setup,  # noqa: F401
)


def _close(project: str, outcome: str) -> dict:
    return mcp_module._edit_plan(
        project,
        SLUG,
        [{"op": "close", "status": "done", "outcome": outcome, "by": "reckon-build"}],
        0,
    )


def _finished_plan(docs_dir) -> None:
    _write_plan(
        docs_dir,
        SLUG,
        {
            "version": 0,
            "section_declarations": {"s1": "done"},
            "followups": [_open_followup("f1")],
        },
    )
    _write_evidence(docs_dir, SLUG)


@pytest.mark.parametrize(
    "outcome",
    [
        "landed; continues in /reckon-build diagnostic-group-weights-retired",
        "landed; next is /reckon-build other-project:successor-plan §2",
        "every section landed — no followup",
    ],
)
def test_a_close_naming_the_next_plan_or_the_end_is_accepted(
    setup,  # noqa: F811
    outcome: str,
) -> None:
    docs_dir, _, project = setup
    _finished_plan(docs_dir)

    result = _close(project, outcome)

    assert result["ok"] is True, result
    data, _version = _store_module.read_plan(project, SLUG)
    assert data["status"] == "done"
    assert data["followups"][0]["outcome"] == outcome


def test_a_close_naming_only_its_own_plan_is_refused_with_the_close_remedy(
    setup,  # noqa: F811
) -> None:
    docs_dir, _, project = setup
    _finished_plan(docs_dir)

    result = _close(project, f"landed; see /reckon-build {SLUG} §1")

    assert result["ok"] is False
    assert _store_module.CLOSE_CONTINUATION_REQUIRED in result["detail"]
    assert "append a followup" not in result["detail"], (
        "a close resolves every followup, so it must not offer appending one"
    )


def test_a_resolve_landing_keeps_the_followup_remedy() -> None:
    """The followup remedy stays right where a followup can carry the chain."""
    state = {
        "type": "plan",
        "slug": SLUG,
        "status": "done",
        "followups": [_open_followup("f1")],
    }
    resolve = [
        {
            "op": "resolve",
            "target": "followups",
            "id": "f1",
            "by": "reckon-build",
            "outcome": "landed",
        }
    ]
    with pytest.raises(_store_module.OpError) as refusal:
        _store_module.apply_ops(state, resolve, False)

    assert str(refusal.value).endswith(_store_module.CONTINUATION_REQUIRED)
