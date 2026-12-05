"""The crew reads a duration in exactly one place.

A duration reaches the crew as a declaration a user or a coordinator writes —
``90m``, ``1h30m``, ``4500`` or ``01:15:00``. When several readers each parse it
with their own regex they disagree about which of those forms they accept, so a
value accepted at one boundary is refused at the next. This suite pins the one
parser the readers share and the one refusal message they give.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon import calibration
from reckon.crew import (
    dispatch_picker,
    landing_measure,
    node,
    placement,
    promotion_records,
    run_time_profile,
)

#: Every form the one notation covers: a suffix run, several suffix runs, a
#: day run, a bare count of seconds, and a clock.
ACCEPTED_FORMS = {
    "90m": 5400,
    "1h30m": 5400,
    "2d": 172800,
    "4500": 4500,
    "01:15:00": 4500,
}


def test_each_form_reads_to_the_same_seconds_through_every_reader() -> None:
    """A form accepted at one boundary is accepted, to the same figure, everywhere."""
    for form, expected in ACCEPTED_FORMS.items():
        assert node.parse_duration(form) == expected, form
        declared = promotion_records.declared_gate_seconds(
            {"gate_declaration": {"duration": form}}
        )
        assert int(declared) == expected, form
        ceiling = landing_measure.partition_max_seconds(
            "pool", {"landing": {"partition_max_seconds": {"pool": form}}}
        )
        assert int(ceiling) == expected, form
        # The profile reader reports minutes, so the seconds it names are the
        # same seconds once the unit it publishes is taken into account.
        assert run_time_profile._budget_minutes(form) * 60 == expected, form


def test_the_debug_limit_states_every_form_identically_below_its_window() -> None:
    """Clock, suffix and bare seconds read to one limit under the project window."""
    assert placement.debug_job_time_limit("00:15:00") == "00:15:00"
    assert placement.debug_job_time_limit("900") == "00:15:00"
    assert placement.debug_job_time_limit("15m") == "00:15:00"


def test_a_zero_duration_reads_as_zero_and_is_not_refused() -> None:
    """A zero budget is a real declaration, so it reads as zero everywhere."""
    assert node.parse_duration("0s") == 0
    assert node.parse_duration("0") == 0
    assert node.parse_duration(0) == 0
    assert (
        int(
            landing_measure.partition_max_seconds(
                "pool", {"landing": {"partition_max_seconds": {"pool": "0s"}}}
            )
        )
        == 0
    )
    assert (
        promotion_records.declared_gate_seconds(
            {"gate_declaration": {"duration": "0s"}}
        )
        == 0.0
    )


def test_a_calibration_reads_a_budget_the_other_readers_read() -> None:
    """An overrun is judged against the budget as the one parser reads it.

    The calibration loop reads a recorded ``time_budget`` to decide whether a
    run overran its allowance. A budget written as two runs (``1h30m``) is a
    form every other reader accepts, so a loop that did not read it would
    judge an overrun it should have withheld. At the base revision this row was
    judged as an overrun-free sample, which is what makes the case a measure.
    """
    runs = [
        {
            "plan": "measured-work",
            "agent_key": "measured-worker",
            "worker_seconds": 5 * 5400,
            "time_budget": "1h30m",
            "completed_at_source": "stream_mtime",
        }
    ]

    result = calibration.calibrate_plan_estimates(
        runs,
        plan_estimates={"measured-work": 2.0},
        agent_speed_factors={"measured-worker": 1.0},
    )

    assert result.excluded["duration_over_budget"] == 1


def test_a_dispatch_deadline_reads_the_same_forms_as_every_other_reader() -> None:
    """A deadline written as an offset resolves by the one parser too.

    The dispatch deadline is the one duration the crew reads to produce an
    instant rather than a figure, so its notation must still be the shared one:
    each accepted form names the same offset from now, and the instant form is
    left to the timestamp reader.
    """
    for form, offset in ACCEPTED_FORMS.items():
        before = datetime.now(UTC)
        resolved = dispatch_picker.parse_dispatch_due(form)
        after = datetime.now(UTC)
        assert resolved is not None, form
        instant = datetime.fromisoformat(resolved)
        assert (
            before + timedelta(seconds=offset)
            <= instant
            <= after + timedelta(seconds=offset)
        ), form


def test_a_malformed_duration_is_refused_with_one_message() -> None:
    """Every reader that refuses gives the one canonical sentence."""
    malformed = "half an hour"
    canonical = node.duration_refusal(malformed)

    with pytest.raises(node.CrewError) as direct:
        node.parse_duration(malformed)
    assert str(direct.value) == canonical

    with pytest.raises(node.CrewError) as limited:
        placement.debug_job_time_limit(malformed)
    assert str(limited.value) == canonical

    with pytest.raises(ValueError, match="partition_max_seconds") as ceiling:
        landing_measure.partition_max_seconds(
            "pool", {"landing": {"partition_max_seconds": {"pool": malformed}}}
        )
    # The partition reader names the config key it refused, and carries the one
    # canonical sentence unchanged inside its own message.
    assert canonical in str(ceiling.value)
    # "partition_max_seconds" appears, so a typo there is named rather than lost.

    # A reader of a stored record does not refuse; an unreadable duration leaves
    # a project's own floor to bound the arms.
    assert (
        promotion_records.declared_gate_seconds(
            {"gate_declaration": {"duration": malformed}}
        )
        is None
    )


def test_no_second_duration_parser_remains() -> None:
    """Only the one module carries the declaration notation.

    A parser of the notation shows one of its features: a scheduler clock (a
    two-digit minute field), one-or-more suffix runs summed together, or a
    character class of the unit letters. Every other crew reader hands the
    value to the one parser instead, and the calibration loop is scanned
    because it reads the same ``time_budget`` a node declares.
    """
    clock_signature = re.compile(r"\[0-5\]")
    run_signature = re.compile(r"\(\?:\\d\+\[smhd\]\)\+")
    unit_signature = re.compile(re.escape("[") + "(?:smhd|smh|hms)" + re.escape("]"))
    carrying: list[str] = []
    package_root = Path(node.__file__).resolve().parent
    candidates = sorted(package_root.rglob("*.py"))
    candidates.append(package_root.parent / "calibration.py")
    for module_path in candidates:
        text = module_path.read_text(encoding="utf-8")
        if (
            clock_signature.search(text)
            or run_signature.search(text)
            or unit_signature.search(text)
        ):
            carrying.append(module_path.name)
    assert carrying == ["node.py"], (
        "the duration notation is parsed in more than one place: " + ", ".join(carrying)
    )
