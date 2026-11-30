"""The gate population the measure names, read by the owner that builds it.

The measure states that the gate ran every test file whose imports reach a
module this change touches. That population is the repository's own answer:
``reckon.crew.landing_measure.importer_population`` resolves a test file's
imports from its syntax tree and also keeps a file that names a changed module
by a qualified string, which is how a ``monkeypatch.setattr`` of
``"reckon.crew.plan_review._plan_inventory_item"`` reaches the change without
importing it. This module reads through that owner rather than restating its
rules, so a repair there reaches the figure and this check alike.

The drawing imports this module for its population, and this module holds the
checks that keep the claim attached to the tree rather than to a list someone
memorised:

  * the scan of the head tree is the committed ``population-head.txt``;
  * the committed list differs from the base list by exactly this node's own
    test file, which is what the fragment says the difference is;
  * the fragment states those two sizes;
  * the drawing loads the repository's shared save gate through the figure that
    owns the loader, and carries neither its own gate nor its own copy of the
    loader.

Run: python gate_population.py [--tree PATH] [--fragment PATH] [--drawing PATH]
"""

from __future__ import annotations

import argparse
import re
import sys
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

# The owner lives in the tree being measured, not in this figure directory.
if str(TREE) not in sys.path:
    sys.path.insert(0, str(TREE))

from reckon.crew.landing_measure import importer_population  # noqa: E402

NODE_TEST = "tests/test_a_held_plans_reason_survives_an_unweighed_pass.py"

CHANGED = (
    "reckon/crew/obligations.py",
    "reckon/crew/plan_review.py",
    "reckon/crew/queue_admission.py",
    "reckon/crew/admission/shared.py",
    "reckon/crew/admission/reviews.py",
)


def scan(tree: Path = TREE) -> list[str]:
    """Every test file under ``tree`` whose imports reach a changed module."""
    return list(importer_population(CHANGED, tree))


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
    if re.search(r"^def load_guard", source, re.MULTILINE):
        problems.append("the drawing carries its own copy of the save-gate loader")
    if "working-workers.py" not in source:
        problems.append(
            "the drawing does not take the save-gate loader from the figure that owns it"
        )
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
