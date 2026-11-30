"""The gate's population as first armed, beside the population its rule names.

Each revision carries two bars: the test files the gate ran on its first
measurement (grey) and the test files whose imports reach a changed module
(feature colour). The gap is the population the measure's sentence claims and
the first gate did not run; both re-armed gates ran the feature-colour
population exactly, which the fragment records.

The population is not read from a list this script also plots: the head count
is a live scan of the tree by gate_population, the base count is the committed
list that scan's own check ties to the head by this node's test file, and
gate_population.check refuses a fragment, a capture or a drawing that has
drifted from the tree. The save gate is the repository's, and its loader is the
one the lane figure already carries — taken from there rather than written
again here — with this figure's bars handed to it as the data the labels must
stay clear of.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import Patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gate_population  # noqa: E402

OUT = HERE / "gate-population.svg"

GUARD = (
    HERE.parents[1]
    / "a-project-reads-as-one-picture"
    / "work-in-flight-sits-on-its-section/section_row_readers.py"
)
LANE_FIGURE = (
    HERE.parents[1]
    / "work-flows-to-the-lane"
    / "work-flows-to-the-lane-s67/working-workers.py"
)

WIDTH_IN = 14.0
HEIGHT_IN = 7.2
DPI = 100
LABEL_PT = 16
TICK_PT = 14
SUBJECT = "#2f6f8f"
REFERENCE = "#929292"

REVISIONS = ("base", "head")
REVISION_LABELS = {"base": "ca7d6b19", "head": "36069355"}


def load_figure_module(name: str, path: Path):
    """Import a figure module by path; the repository does not package these."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def quoted() -> dict[tuple[str, str, str], str]:
    rows = {}
    for line in (
        (HERE / "captures/gate-arms.txt").read_text(encoding="utf-8").splitlines()
    ):
        if line.strip():
            arm, stage, kind, value = line.split("\t", 3)
            rows[(arm, stage, kind)] = value
    return rows


def _first_round_files(command: str) -> int:
    words = command.split()
    return len(words) - words.index("-q") - 1


def main() -> None:
    problems = gate_population.check()
    if problems:
        raise SystemExit("gate population check failed:\n" + "\n".join(problems))

    rows = quoted()
    named_counts = {
        "base": len(gate_population.load_list("population-base.txt")),
        "head": len(gate_population.scan(gate_population.TREE)),
    }
    plt.style.use("data-ink")
    figure, axis = plt.subplots(figsize=(WIDTH_IN, HEIGHT_IN), dpi=DPI)
    width = 0.32
    tops = []
    for index, arm in enumerate(REVISIONS):
        armed = _first_round_files(rows[(arm, "first-round", "command")])
        named = named_counts[arm]
        rearmed = int(rows[(arm, "re-armed", "files")])
        if rearmed != named:
            raise SystemExit(f"{arm}: the re-armed gate ran {rearmed}, not {named}")
        for offset, value, colour, label in (
            (-width / 2, armed, REFERENCE, str(armed)),
            (width / 2, named, SUBJECT, f"{named} (+{named - armed})"),
        ):
            axis.bar(index + offset, value, width=width - 0.02, color=colour, zorder=3)
            axis.text(
                index + offset,
                value + 3,
                label,
                ha="center",
                va="bottom",
                fontsize=TICK_PT,
            )
            left = index + offset - width / 2
            tops.append(((left, value), (left + width - 0.02, value)))
    axis.set_xticks(range(len(REVISIONS)))
    axis.set_xticklabels(
        [f"{arm} ({REVISION_LABELS[arm]})" for arm in REVISIONS], fontsize=TICK_PT
    )
    axis.set_ylabel("test files [count]", fontsize=LABEL_PT)
    axis.set_ylim(0, max(named_counts.values()) * 1.14)
    axis.set_xlim(-0.6, len(REVISIONS) - 0.4)
    axis.tick_params(labelsize=TICK_PT)
    figure.legend(
        handles=[
            Patch(color=REFERENCE, label="first measurement"),
            Patch(color=SUBJECT, label="named by the imports"),
        ],
        loc="upper center",
        ncol=2,
        frameon=False,
        fontsize=TICK_PT,
        bbox_to_anchor=(0.5, 0.99),
    )
    gate = load_figure_module("lane_figure", LANE_FIGURE).load_guard(GUARD)
    gate.DATA_LINES[:] = tops
    gate.DATA_MARKERS[:] = []
    gate._check(figure, axis)
    figure.savefig(OUT, bbox_inches="tight", facecolor="white")
    plt.close(figure)
    print("wrote", OUT)


if __name__ == "__main__":
    main()
