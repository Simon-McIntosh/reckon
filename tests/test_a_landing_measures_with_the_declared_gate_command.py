"""A landing measures a run with the command its gate declaration names.

Promotion acceptance judges a run's arms against its declared gate command when
it has one, but the lander measured every run with the project's armed template.
A run whose arms ran a different suite, for instance a script with no test of
its own measured through the project tests that read it, declared that command
and was still refused by its landing, because the template resolved to no test
file for it. The lander now measures with the declared command, the same one
acceptance reads, and records that command on the measurement it keeps.
"""

from __future__ import annotations

from reckon.crew import landing_measure, queue_landing
from tests.test_a_declared_gate_duration_bounds_its_arms import (  # noqa: F401
    RUN_A,
    RUN_B,
    SUITE,
    _recording_runner,
    landing,
)

DECLARED = "sh -c 'echo declared-gate-marker'"


def _scripts(seen: list[list[str]]) -> list[str]:
    return [argv[argv.index("--wrap") + 1] for argv in seen]


def test_a_declared_command_is_what_the_landing_runs(landing, monkeypatch):  # noqa: F811
    seen: list[list[str]] = []
    monkeypatch.setattr(
        landing_measure, "_RUN", _recording_runner(landing_measure._RUN, seen)
    )
    measured = queue_landing._measure_delivery(
        {**landing.pointer, "run_id": RUN_A, "gate_declaration": {"command": DECLARED}},
        RUN_A,
        landing.head,
        str(landing.worktree),
        (),
        request=None,
    )
    scripts = _scripts(seen)
    assert scripts
    assert all("declared-gate-marker" in script for script in scripts), scripts
    assert measured.command == DECLARED


def test_an_undeclared_run_is_measured_with_the_project_template(landing, monkeypatch):  # noqa: F811
    seen: list[list[str]] = []
    monkeypatch.setattr(
        landing_measure, "_RUN", _recording_runner(landing_measure._RUN, seen)
    )
    measured = queue_landing._measure_delivery(
        {**landing.pointer, "run_id": RUN_B, "gate_declaration": None},
        RUN_B,
        landing.head,
        str(landing.worktree),
        (),
        request=None,
    )
    assert seen
    assert not any("declared-gate-marker" in script for script in _scripts(seen))
    assert measured.command == SUITE


def test_the_command_rule_prefers_a_declaration_over_the_template():
    template = {"suite_command": "pytest -q {node_test_files}"}
    assert landing_measure.landing_command(template) == "pytest -q {node_test_files}"
    declared = {**template, "gate_declaration": {"command": "  pytest -q t.py  "}}
    assert landing_measure.landing_command(declared) == "pytest -q t.py"
    blank = {**template, "gate_declaration": {"command": ""}}
    assert landing_measure.landing_command(blank) == "pytest -q {node_test_files}"
