"""A red primary branch is not a failed gate.

The primary branch can already carry failures a delivery did not cause, so both
suite arms exit 1 at every revision. A delivery is judged by the failures its
head arm adds to a completed baseline arm, not by either arm's exit status:
zero added is accepted on the pair, and an added id is refused by name. A pair
that records no completed baseline observation states no comparison at all and
is refused as missing that observation.

These cases drive the landing pass itself against that evidence: the run is
delivered, the review is stored, and promotion is stubbed. Every repository,
store and live pointer resolves inside a temporary configuration home, so
nothing here runs a suite or touches the operator's fleet.
"""

from __future__ import annotations

import json

import pytest

from tests.test_the_lander_leaves_a_red_run_to_its_coordinator import (
    NEW_FAILURE,
    RUN,
    SUITE,
    _accept,
    _promoted,
    _refusal,
    _write_arms,
)
from tests.test_the_lander_leaves_a_red_run_to_its_coordinator import (
    delivery as _fixture,
)

delivery = _fixture

#: Two failures the primary branch already carries. Both arms exit 1 on them.
RED_ON_PRIMARY = (
    "tests/test_alpha.py::test_red_on_primary_one",
    "tests/test_alpha.py::test_red_on_primary_two",
)


def _write_raw_arms(manifest, *, baseline=None, after=None) -> None:
    """Write the run's suite pair from the records as given, or omit an arm."""
    kept = [
        line
        for line in manifest.read_text(encoding="utf-8").splitlines()
        if not line.startswith(("baseline_suite:", "after_suite:"))
    ]
    lines = list(kept)
    if baseline is not None:
        lines.append(f"baseline_suite: {json.dumps(baseline)}")
    if after is not None:
        lines.append(f"after_suite: {json.dumps(after)}")
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _arm(head, *, ids, exit_status=1, completed=True):
    return {
        "revision": head,
        "command": SUITE,
        "completed": completed,
        "exit_status": exit_status,
        "failure_ids": list(ids),
    }


def test_a_red_primary_with_the_same_failure_ids_is_accepted(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both arms exit 1 on the same two failures: the delivery adds none."""
    _write_arms(
        delivery["manifest"],
        delivery["base"],
        delivery["head"],
        base_exit=1,
        base_ids=RED_ON_PRIMARY,
        head_exit=1,
        head_ids=RED_ON_PRIMARY,
    )
    _accept(base=str(delivery["base"]), head=str(delivery["head"]))

    result = _promoted(delivery, monkeypatch)

    assert result["obligations"] == [], result
    assert result["landed"] == [RUN], result


def test_one_added_failure_id_is_refused_by_name(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head names one failure the completed baseline does not."""
    _write_arms(
        delivery["manifest"],
        delivery["base"],
        delivery["head"],
        base_exit=1,
        base_ids=RED_ON_PRIMARY,
        head_exit=1,
        head_ids=(*RED_ON_PRIMARY, NEW_FAILURE),
    )
    _accept(base=str(delivery["base"]), head=str(delivery["head"]))

    result = _refusal(delivery)

    guard = result["obligations"][0]["guard"]
    assert guard.startswith("red-suite:"), guard
    assert NEW_FAILURE in guard, guard


def test_no_baseline_arm_is_refused_for_the_missing_observation(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A head arm alone states no baseline to compare its failures against."""
    _write_raw_arms(
        delivery["manifest"],
        after=_arm(delivery["head"], ids=RED_ON_PRIMARY),
    )
    _accept(base=str(delivery["base"]), head=str(delivery["head"]))

    result = _refusal(delivery)

    guard = result["obligations"][0]["guard"]
    assert guard.startswith("red-suite:"), guard
    assert "no completed baseline observation" in guard, guard


def test_an_incomplete_baseline_arm_is_refused_for_the_missing_observation(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A baseline that stopped before its summary is no completed observation.

    Its ids happen to cover every failure the head names, which is exactly the
    shape that reads as clean if the completion flag is not asked about.
    """
    _write_raw_arms(
        delivery["manifest"],
        baseline=_arm(delivery["base"], ids=RED_ON_PRIMARY, completed=False),
        after=_arm(delivery["head"], ids=RED_ON_PRIMARY),
    )
    _accept(base=str(delivery["base"]), head=str(delivery["head"]))

    result = _refusal(delivery)

    guard = result["obligations"][0]["guard"]
    assert guard.startswith("red-suite:"), guard
    assert "no completed baseline observation" in guard, guard
