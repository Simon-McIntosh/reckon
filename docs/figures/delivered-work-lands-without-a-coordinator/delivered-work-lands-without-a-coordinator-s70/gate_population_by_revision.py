"""The gate's population as first armed, beside the population its rule names.

Each revision carries two bars: the test files the gate ran on its first
measurement (grey) and the test files whose imports reach a changed module,
resolved by parsing the imports (feature colour). The gap is the population the
measure's sentence claims and the first gate did not run; both re-armed gates
ran the feature-colour population exactly, which the fragment records.

Every count is read from the captures beside this script: the first-round
command lines are word-counted the same way the gate counted them, and the
population lists are those the re-armed gates were given.
"""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import Patch

HERE = Path(__file__).resolve().parent
CAPTURES = HERE / "captures"
OUT = HERE / "gate-population.svg"

WIDTH_IN = 14.0
HEIGHT_IN = 7.2
DPI = 100
LABEL_PT = 16
TICK_PT = 14
SUBJECT = "#2f6f8f"
REFERENCE = "#929292"

REVISIONS = (
    ("base", "ca7d6b19", CAPTURES / "population-base.txt"),
    ("head", "36069355", CAPTURES / "population-head.txt"),
)


def quoted() -> dict[tuple[str, str, str], str]:
    rows = {}
    for line in (CAPTURES / "gate-arms.txt").read_text(encoding="utf-8").splitlines():
        if line.strip():
            arm, stage, kind, value = line.split("\t", 3)
            rows[(arm, stage, kind)] = value
    return rows


def _first_round_files(command: str) -> int:
    words = command.split()
    return len(words) - words.index("-q") - 1


def _check_labels(figure) -> None:
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    canvas = figure.get_tightbbox(renderer).transformed(figure.dpi_scale_trans)
    boxes = []
    for axis in figure.axes:
        for text in (axis.xaxis.label, axis.yaxis.label, *axis.texts):
            if not text.get_text().replace(" ", ""):
                continue
            box = text.get_window_extent(renderer=renderer)
            if box.width and box.height:
                boxes.append((text.get_text(), box))
    problems = []
    for name, box in boxes:
        if (
            box.x0 < canvas.x0 - 1
            or box.x1 > canvas.x1 + 1
            or box.y0 < canvas.y0 - 1
            or box.y1 > canvas.y1 + 1
        ):
            problems.append(f"{name!r} leaves the canvas")
    problems.extend(
        f"{left[0]!r} overlaps {right[0]!r}"
        for left, right in combinations(boxes, 2)
        if left[1].overlaps(right[1])
    )
    if problems:
        raise SystemExit("figure check failed:\n" + "\n".join(problems))


def main() -> None:
    rows = quoted()
    plt.style.use("data-ink")
    figure, axis = plt.subplots(figsize=(WIDTH_IN, HEIGHT_IN), dpi=DPI)
    width = 0.32
    top = 0
    for index, (arm, _revision, population) in enumerate(REVISIONS):
        armed = _first_round_files(rows[(arm, "first-round", "command")])
        named = len(population.read_text(encoding="utf-8").split())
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
        top = max(top, named)
    axis.set_xticks(range(len(REVISIONS)))
    axis.set_xticklabels(
        [f"{arm} ({revision})" for arm, revision, _ in REVISIONS], fontsize=TICK_PT
    )
    axis.set_ylabel("test files [count]", fontsize=LABEL_PT)
    axis.set_ylim(0, top * 1.14)
    axis.set_xlim(-0.6, len(REVISIONS) - 0.4)
    axis.set_xticks(range(len(REVISIONS)))
    axis.set_xticklabels(
        [f"{arm} ({revision})" for arm, revision, _ in REVISIONS], fontsize=TICK_PT
    )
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
        bbox_to_anchor=(0.5, 1.02),
    )
    _check_labels(figure)
    figure.savefig(OUT, bbox_inches="tight", facecolor="white")
    plt.close(figure)
    print("wrote", OUT)


if __name__ == "__main__":
    main()
