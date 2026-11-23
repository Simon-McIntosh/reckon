"""The crew reads a duration in exactly one place.

A duration reaches the crew as a declaration a user or a coordinator writes —
``90m``, ``1h30m``, ``4500`` or ``01:15:00``. When several readers each parse it
with their own regex they disagree about which of those forms they accept, so a
value accepted at one boundary is refused at the next. This suite pins the one
parser the readers share and the one refusal message they give.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from reckon.crew import landing_measure, node, placement, promotion_records

#: Every form the existing readers accepted before they shared one parser:
#: a suffix run, several suffix runs, a bare count of seconds, and a clock.
ACCEPTED_FORMS = {
    "90m": 5400,
    "1h30m": 5400,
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
    """Only one module in the crew carries a regex for the duration notation."""
    # A duration parser is a module carrying either feature of the declaration
    # notation: a scheduler clock (a two-digit minute field) or one-or-more
    # suffix runs summed together.
    clock_signature = re.compile(r"\[0-5\]")
    run_signature = re.compile(r"\(\?:\\d\+\[smh\]\)\+")
    carrying: list[str] = []
    package_root = Path(node.__file__).resolve().parent
    for module_path in sorted(package_root.rglob("*.py")):
        text = module_path.read_text(encoding="utf-8")
        if clock_signature.search(text) or run_signature.search(text):
            carrying.append(module_path.name)
    assert carrying == ["node.py"], (
        "the duration notation is parsed in more than one place: " + ", ".join(carrying)
    )
