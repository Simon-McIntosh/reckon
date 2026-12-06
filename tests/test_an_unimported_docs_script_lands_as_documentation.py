"""A Python file under docs that no test imports is not a measured input.

A Python file under the documentation tree counts as source, because a runner
could import it. A figure's drawing script is never imported by a test, so a
delivery confined to evidence, figures and their scripts left the landing
measure with no test to run, and every landing of it was refused as
unmeasurable. Given the delivered tree, such a file is now documentation unless
a test imports it or names its path, and those are still measured.
"""

from __future__ import annotations

from pathlib import Path

from reckon.crew import landing_measure

SCRIPT = "docs/figures/topic/working-workers.py"
EVIDENCE = "docs/evidence/fragments/topic/record.html"


def _tree(tmp_path: Path, *, imported: bool = False) -> Path:
    (tmp_path / "docs/figures/topic").mkdir(parents=True)
    (tmp_path / SCRIPT).write_text("print('drawn')\n", encoding="utf-8")
    (tmp_path / "docs/tool.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    body = "import docs.tool\n" if imported else "import json\n"
    (tmp_path / "tests/test_something.py").write_text(
        body + "\ndef test_it():\n    pass\n", encoding="utf-8"
    )
    return tmp_path


def test_a_delivery_of_evidence_and_an_unimported_script_measures_nothing(tmp_path):
    tree = _tree(tmp_path)
    assert landing_measure.changes_no_measured_input([EVIDENCE, SCRIPT], tree)


def test_without_the_tree_a_docs_script_is_still_measured(tmp_path):
    assert not landing_measure.changes_no_measured_input([EVIDENCE, SCRIPT])


def test_a_docs_module_a_test_imports_is_still_measured(tmp_path):
    tree = _tree(tmp_path, imported=True)
    assert not landing_measure.changes_no_measured_input(
        [EVIDENCE, "docs/tool.py"], tree
    )


def test_a_docs_script_a_test_runs_by_path_is_still_measured(tmp_path):
    tree = _tree(tmp_path)
    (tree / "tests/test_runs_the_script.py").write_text(
        f"SCRIPT = {SCRIPT!r}\n\ndef test_runs():\n    pass\n", encoding="utf-8"
    )
    assert not landing_measure.changes_no_measured_input([EVIDENCE, SCRIPT], tree)


def test_a_source_file_beside_the_script_is_still_measured(tmp_path):
    tree = _tree(tmp_path)
    assert not landing_measure.changes_no_measured_input(
        [SCRIPT, "reckon/crew/station.py"], tree
    )
