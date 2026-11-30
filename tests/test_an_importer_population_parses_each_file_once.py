"""An importer population parses each unchanged test file once per process.

The station's review reflex resolves a reviewed run's armed tests on every
pass, and when the run names none it asks which test files import the modules
it changed. That read every test file in the tree and parsed it each time: a
60-second profile of the station on 30 November put 26 per cent of its samples
there, most of them in the parse. Each file's answer is now kept against its
identity and modification stamp, so a second ask of an unchanged tree parses
nothing, and an edited file is read again.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from reckon.crew import landing_measure


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    (tree / "pkg").mkdir()
    (tree / "pkg" / "subject.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tree / "tests" / "test_uses.py").write_text(
        "from pkg import subject\n", encoding="utf-8"
    )
    (tree / "tests" / "test_other.py").write_text("import os\n", encoding="utf-8")
    return tree


@pytest.fixture(autouse=True)
def _fresh_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(landing_measure, "_IMPORTER_VERDICTS", {})


def _counting_parse(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    parsed: list[str] = []
    real = ast.parse

    def counting(source, filename="<unknown>", *args, **kwargs):
        parsed.append(str(filename))
        return real(source, filename, *args, **kwargs)

    monkeypatch.setattr(landing_measure.ast, "parse", counting)
    return parsed


def test_a_second_ask_of_an_unchanged_tree_parses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path)
    parsed = _counting_parse(monkeypatch)

    first = landing_measure.importer_population(["pkg/subject.py"], tree)
    second = landing_measure.importer_population(["pkg/subject.py"], tree)

    assert first == second == ("tests/test_uses.py",)
    assert len(parsed) == 2, parsed


def test_an_edited_file_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path)
    landing_measure.importer_population(["pkg/subject.py"], tree)
    other = tree / "tests" / "test_other.py"
    other.write_text("from pkg import subject\nimport os\n", encoding="utf-8")
    stamp = other.stat()
    os.utime(other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
    parsed = _counting_parse(monkeypatch)

    found = landing_measure.importer_population(["pkg/subject.py"], tree)

    assert found == ("tests/test_other.py", "tests/test_uses.py")
    assert parsed == ["tests/test_other.py"]


def test_another_module_set_is_answered_on_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path)
    (tree / "pkg" / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
    landing_measure.importer_population(["pkg/subject.py"], tree)

    assert landing_measure.importer_population(["pkg/other.py"], tree) == ()


def test_the_store_stays_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path)
    monkeypatch.setattr(landing_measure, "IMPORTER_VERDICT_LIMIT", 1)
    landing_measure.importer_population(["pkg/subject.py"], tree)
    landing_measure.importer_population(["pkg/subject.py"], tree)

    assert len(landing_measure._IMPORTER_VERDICTS) <= 2
