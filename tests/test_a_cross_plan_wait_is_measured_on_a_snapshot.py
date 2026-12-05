"""What a roadmap read answers about a declared cross-plan wait.

A constructed snapshot, rather than a live mount, is the only place this has a
known answer: the critical path crosses plans through a declared section wait,
and the waiting plan carries a followup whose prompt names that wait. The three
readings pinned here are the controls' own, so a change to the critical path's
derivation moves a test rather than a fragment's prose.

The base arm imports a different revision, so it is extracted from this
repository's history rather than fetched: the revision named below is the one
whose parent commit introduced the lift the head owns.
"""

from pathlib import Path

from tests.cross_plan_section_snapshot import (
    CHAIN_HOURS,
    DOWNSTREAM,
    EDGE_SOURCE,
    EDGE_TARGET,
    UPSTREAM,
    WAITING,
    _extract_revision,
    run_controls,
)

BASE_REVISION = "bab5944999df49e880a1de9758dc6441270f8c48"


def test_a_cross_plan_wait_is_measured_on_a_snapshot(tmp_path):
    head = Path(__file__).resolve().parents[1]
    base = _extract_revision(head, BASE_REVISION, tmp_path / "base-tree")

    readings = run_controls(head, base, tmp_path / "controls")

    head_path = readings["head_with_edge"]["critical_path"]
    base_path = readings["base_with_edge"]["critical_path"]
    removed_path = readings["head_without_edge"]["critical_path"]

    assert head_path["plans"] == [UPSTREAM, WAITING, DOWNSTREAM]
    assert head_path["sections"] == [
        EDGE_TARGET,
        EDGE_SOURCE,
        f"{DOWNSTREAM}#s1",
    ]
    assert head_path["worker_hours"] == CHAIN_HOURS

    assert base_path != head_path
    assert base_path["plans"] == [DOWNSTREAM]

    assert removed_path != head_path
    assert removed_path["worker_hours"] < CHAIN_HOURS
    assert readings["head_without_edge"]["undeclared_wait"] == [
        {"ref": EDGE_TARGET, "waiting": EDGE_SOURCE}
    ]

    for arm in ("head_with_edge", "base_with_edge", "head_without_edge"):
        answered = {
            question: answer["outcome"]
            for question, answer in readings[arm]["four_questions"].items()
        }
        assert set(answered.values()) == {"answered"}, (arm, answered)
