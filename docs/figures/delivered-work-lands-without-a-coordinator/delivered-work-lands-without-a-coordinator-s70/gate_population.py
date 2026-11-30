"""The gate population the measure names, read from a tree, and its checks.

The measure states that the gate ran every test file whose imports reach a
module this change touches. This module reads that population by parsing each
test file's imports, so a parenthesised multi-line ``from reckon.crew import
(a, b)`` names the same modules as the one-line form, and a run-time
``importlib.import_module("pkg.mod")`` is caught by a scan of the same text.

The drawing imports this module for its population, and this module holds the
checks that keep the claim attached to the tree rather than to a list someone
memorised:

  * the scan of the head tree is the committed ``population-head.txt``;
  * the committed list differs from the base list by exactly this node's own
    test file, which is what the fragment says the difference is;
  * the fragment states those two sizes;
  * the drawing loads the repository's shared save gate from the figure that
    owns it instead of carrying its own copy.

Run: python gate_population.py [--tree PATH] [--fragment PATH] [--drawing PATH]
"""

from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
DRAWING = HERE / "gate_population_by_revision.py"
FRAGMENT = (
    HERE.parents[2]
    / "evidence/fragments/delivered-work-lands-without-a-coordinator"
    / "delivered-work-lands-without-a-coordinator-s70.html"
)
TREE = HERE.parents[3]

NODE_TEST = "tests/test_a_held_plans_reason_survives_an_unweighed_pass.py"

CHANGED = {
    "reckon.crew.obligations",
    "reckon.crew.plan_review",
    "reckon.crew.queue_admission",
    "reckon.crew.admission.shared",
    "reckon.crew.admission.reviews",
}
# The packages and leaves a changed module can be imported from by name.
PARENTS = {module.rsplit(".", 1)[0] for module in CHANGED}
LEAVES = {module.rsplit(".", 1)[1] for module in CHANGED}


def imported_modules(tree: ast.AST | None) -> set[str]:
    names: set[str] = set()
    if tree is None:
        return names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
            names.update(
                f"{node.module}.{alias.name}"
                for alias in node.names
                if alias.name != "*"
            )
    return names


def dynamic_strings(text: str) -> set[str]:
    return {
        module for module in CHANGED if f'"{module}"' in text or f"'{module}'" in text
    }


def reaches(names: set[str], strings: set[str]) -> bool:
    if strings:
        return True
    for name in names:
        if name in CHANGED:
            return True
        parent, _, leaf = name.rpartition(".")
        if parent in PARENTS and leaf in LEAVES:
            return True
    return False


def scan(tree: Path) -> list[str]:
    """Every test file under ``tree`` whose imports reach a changed module."""
    hits = []
    for path in sorted((tree / "tests").rglob("test_*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            parsed = ast.parse(text)
        except SyntaxError:
            parsed = None
        if reaches(imported_modules(parsed), dynamic_strings(text)):
            hits.append(str(path.relative_to(tree)))
    return hits


def load_list(name: str) -> list[str]:
    return (CAPTURES / name).read_text(encoding="utf-8").split()


def check(tree: Path = TREE, fragment: Path = FRAGMENT, drawing: Path = DRAWING):
    """Problems with the claim as the repository holds it; empty means it holds."""
    head = scan(tree)
    base = load_list("population-base.txt")
    captured = load_list("population-head.txt")
    problems = []
    if head != captured:
        only_scan = sorted(set(head) - set(captured))
        only_list = sorted(set(captured) - set(head))
        problems.append(
            f"population-head.txt is not the scan: {len(head)} scanned, "
            f"{len(captured)} listed; unlisted {only_scan[:3]}, unscaned {only_list[:3]}"
        )
    if set(head) - set(base) != {NODE_TEST}:
        problems.append(
            "head and base lists differ by more than this node's own test file"
        )
    if set(base) - set(head):
        problems.append("the base list names files the head scan does not")

    stated = fragment.read_text(encoding="utf-8")
    match = re.search(
        r"(\d+)\s+(?:test\s+)?files\s+at\s+head\s+and\s+(\d+)", stated, re.IGNORECASE
    )
    if match is None:
        problems.append("the fragment states no gate population size")
    else:
        head_stated, base_stated = int(match.group(1)), int(match.group(2))
        if head_stated != len(head):
            problems.append(
                f"fragment states {head_stated} head files, the scan finds {len(head)}"
            )
        if base_stated != len(base):
            problems.append(
                f"fragment states {base_stated} base files, the list holds {len(base)}"
            )

    source = drawing.read_text(encoding="utf-8")
    if "load_guard(" not in source:
        problems.append("the drawing does not load the repository's shared save gate")
    if re.search(r"^def _check_labels", source, re.MULTILINE):
        problems.append("the drawing carries its own copy of the save gate")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tree", type=Path, default=TREE)
    parser.add_argument("--fragment", type=Path, default=FRAGMENT)
    parser.add_argument("--drawing", type=Path, default=DRAWING)
    args = parser.parse_args()
    problems = check(args.tree, args.fragment, args.drawing)
    if problems:
        print("gate population check FAILED")
        print("\n".join("  " + problem for problem in problems))
        return 1
    print(
        "gate population check passed:",
        len(load_list("population-head.txt")),
        "test files at head,",
        len(load_list("population-base.txt")),
        "at base",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
