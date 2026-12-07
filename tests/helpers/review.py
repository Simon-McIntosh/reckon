"""Review text a promotion gate accepts.

A promotion gated on a review refuses a record that does not exercise the run
it judges, so every fixture whose subject is not the review grammar still has
to present a review carrying the positive control. This composes that text once
instead of restating the grammar in each file. A test whose subject is the
refusal builds its own record, because a review's defect cannot be expressed
through a helper that always produces a complete one.
"""

from __future__ import annotations


def positive_control_lines() -> tuple[str, ...]:
    """The three elements a review must state to gate a promotion."""
    return (
        "REDERIVED: the manifest's gate result, re-derived as 1 passed from its log",
        "GATE_RERUN: the recorded gate at the reviewed head: passed",
        "CONTROL_CHECK: the declared mutation: reddened 1 test, as declared",
    )


def with_positive_control(text: str) -> str:
    """Append the three positive-control elements to a review's emitted text."""
    lines = [text, *positive_control_lines()]
    return "\n".join(line for line in lines if line)
