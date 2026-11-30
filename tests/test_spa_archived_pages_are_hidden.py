"""Archived pages of every type stay out of listings until the reader shows them.

The server stamps a page archived when it sits under a typed root's archive/
directory. Each listing -- the plan and artifact indexes, the search palette, a
plan's resources and the graph's fans -- leaves such a page out by default and
lists it again when the reader turns "Show archived" on.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.spa_browser_harness import authored_shell_source

ROOT = Path(__file__).resolve().parents[1]
SHELL = authored_shell_source(ROOT).read_text()
GRAPH = (ROOT / "docs" / "ui" / "graph.jsx").read_text(encoding="utf-8")


def _function_source(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unterminated function {name}")


def _evaluate(functions: list[tuple[str, str]], expression: str):
    script = "\n".join(_function_source(source, name) for source, name in functions)
    result = subprocess.run(
        ["node", "-e", f"{script}\nconsole.log(JSON.stringify({expression}));"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def _page(slug: str, kind: str, *, archived: bool = False, **fields) -> dict:
    page = {"slug": slug, "type": kind, "modified": "2026-11-30", "status": "active"}
    if archived:
        page["archived"] = "1"
    page.update(fields)
    return page


INDEX = [
    (SHELL, name)
    for name in (
        "isArchivedItem",
        "sortItems",
        "artifactState",
        "artifactIsDone",
        "artifactIndexRows",
    )
]


def test_an_archived_research_page_is_left_out_of_its_index_until_shown() -> None:
    pages = [
        _page("live-study", "research"),
        _page("old-study", "research", archived=True),
    ]
    hidden = _evaluate(
        INDEX,
        f"artifactIndexRows({json.dumps(pages)}, 'research', 'edited', 'desc', '', false, false)"
        ".map(item => item.slug)",
    )
    shown = _evaluate(
        INDEX,
        f"artifactIndexRows({json.dumps(pages)}, 'research', 'edited', 'desc', '', false, true)"
        ".map(item => item.slug).sort()",
    )
    assert hidden == ["live-study"]
    assert shown == ["live-study", "old-study"]


def test_archived_evidence_and_plans_are_hidden_the_same_way() -> None:
    pages = [
        _page("record", "evidence", verdict="pass"),
        _page("old-record", "evidence", archived=True, verdict="pass"),
        _page("plan-a", "plan"),
        _page("plan-b", "plan", archived=True),
    ]
    evidence = _evaluate(
        INDEX,
        f"artifactIndexRows({json.dumps(pages)}, 'evidence', 'edited', 'desc', '', false, false)"
        ".map(item => item.slug)",
    )
    plans = _evaluate(
        INDEX,
        f"artifactIndexRows({json.dumps(pages)}, 'plan', 'edited', 'desc', '', false, false)"
        ".map(item => item.slug)",
    )
    assert evidence == ["record"]
    assert plans == ["plan-a"]


def test_the_search_palette_leaves_archived_pages_out_until_shown() -> None:
    state = {
        "project": "demo",
        "inventory": [
            _page("live-study", "research"),
            _page("old-study", "research", archived=True),
        ],
    }
    functions = [(SHELL, "isArchivedItem"), (SHELL, "paletteItems")]
    hidden = _evaluate(
        functions, f"paletteItems({json.dumps(state)}, [], false).map(row => row.slug)"
    )
    shown = _evaluate(
        functions, f"paletteItems({json.dumps(state)}, [], true).map(row => row.slug)"
    )
    assert hidden == ["live-study"]
    assert sorted(shown) == ["live-study", "old-study"]


def test_a_plans_resources_leave_its_archived_research_out_until_shown() -> None:
    state = {
        "plans": {
            "the-plan": _page("the-plan", "plan"),
            "live-study": _page("live-study", "research"),
            "old-study": _page("old-study", "research", archived=True),
        },
        "attachment_relations": [
            {"source": "live-study", "target": "the-plan"},
            {"source": "old-study", "target": "the-plan"},
        ],
    }
    functions = [(SHELL, "isArchivedItem"), (SHELL, "attachmentGroups")]
    hidden = _evaluate(
        functions,
        f"attachmentGroups({json.dumps(state)}, 'the-plan', false).research.map(i => i.slug)",
    )
    shown = _evaluate(
        functions,
        f"attachmentGroups({json.dumps(state)}, 'the-plan', true).research"
        ".map(i => i.slug).sort()",
    )
    assert hidden == ["live-study"]
    assert shown == ["live-study", "old-study"]


def test_the_graph_leaves_archived_research_out_of_a_plans_inputs_until_shown() -> None:
    inventory = [
        _page("the-plan", "plan"),
        _page("live-study", "research", informs=["the-plan"]),
        _page("old-study", "research", archived=True, informs=["the-plan"]),
    ]
    functions = [
        (GRAPH, "_artifactKey"),
        (GRAPH, "_refSlug"),
        (GRAPH, "_buildReverseIndex"),
    ]
    hidden = _evaluate(
        functions,
        f"_buildReverseIndex({json.dumps(inventory)}, false).researchInputs['the-plan']",
    )
    shown = _evaluate(
        functions,
        f"_buildReverseIndex({json.dumps(inventory)}, true).researchInputs['the-plan']",
    )
    assert [key.split(":")[-1] for key in hidden] == ["live-study"]
    assert sorted(key.split(":")[-1] for key in shown) == ["live-study", "old-study"]


def test_every_listing_has_a_visible_show_archived_control() -> None:
    """The control the preference hangs on is drawn, not only stored."""
    assert "function ShowArchivedToggle(" in SHELL
    assert SHELL.count("<ShowArchivedToggle />") >= 2
    assert "Show archived" in SHELL
