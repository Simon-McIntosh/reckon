"""A committed path outside a run's declared scope is refused naming the remedy.

A coordinator reading the refusal reached for the manifest's own path fields,
which this check does not read, and the run stayed blocked. The finding now
names ``crew widen``, the verb that adds a path to the run's declared scope.
"""

from __future__ import annotations

from reckon.crew import dispatch_sessions


def test_the_finding_names_crew_widen_for_its_run_and_path() -> None:
    finding = dispatch_sessions.scope_finding(
        "docs/figures/topic/driver.py", "a figure topic directory", "r-run"
    )

    assert finding.startswith("committed path outside declared scope:")
    assert (
        "reckon crew widen --run r-run --write-path docs/figures/topic/driver.py"
        in (finding)
    )


def test_a_record_naming_no_run_keeps_the_bare_finding() -> None:
    finding = dispatch_sessions.scope_finding("a.py", "outside the repository", "")

    assert (
        finding
        == "committed path outside declared scope: a.py (outside the repository)"
    )
