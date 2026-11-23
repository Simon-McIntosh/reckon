"""What one coordinator read costs in row reads and plan lookups, base and head.

The counts are the fixture's own: 2,100 rows' worth of ledger documents and live
pointers, most outside the dispatch window and a third of them reviews. The base
revision applies the review-subject rule once per review row and resolves a plan
before checking the window; the head revision builds the subject index once per
read and checks the window first. Both arms are measured by counting
`count_head.py` at the tree each describes, so every number drawn is one of the
printed counts.

The save refuses a figure whose text runs off the canvas or overlaps another
label.
"""

from __future__ import annotations

from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import Patch

HERE = Path(__file__).resolve().parent

WIDTH_IN = 14.0
HEIGHT_IN = 7.2
DPI = 100
LABEL_PT = 16
TICK_PT = 14

# Grey names the revision the change was measured against; the feature colour
# names the read this section builds.
BASE = "#929292"
HEAD = "#2e8b57"

# Each entry is a measurement in the fixture and the two arms' counts.
MEASURES = (
    ("subject-rule node-id reads", 1505700, 2100),
    ("rows whose plan is resolved", 2817, 550),
)
POPULATION = 2100
LIMIT = (1.0, 8_000_000.0)


def _visible_ticks(axis) -> list:
    low, high = sorted(axis.get_xlim())
    return [
        label
        for value, label in zip(axis.get_xticks(), axis.get_xticklabels(), strict=False)
        if low <= value <= high
    ]


def _check_labels(figure) -> None:
    """Refuse text that leaves the canvas or overlaps another label."""
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    canvas = figure.get_tightbbox(renderer).transformed(figure.dpi_scale_trans)
    boxes = []
    for axis in figure.axes:
        texts = [
            axis.xaxis.label,
            axis.yaxis.label,
            *_visible_ticks(axis),
            *axis.texts,
        ]
        for text in texts:
            if not text.get_text().replace(" ", ""):
                continue
            box = text.get_window_extent(renderer=renderer)
            if box.width == 0 or box.height == 0:
                continue
            boxes.append((text.get_text(), box))
    problems = []
    for name, box in boxes:
        if (
            box.x0 < canvas.x0 - 1
            or box.x1 > canvas.x1 + 1
            or box.y0 < canvas.y0 - 1
            or box.y1 > canvas.y1 + 1
        ):
            problems.append(f"offscreen: {name!r}")
    problems.extend(
        f"overlap: {boxes[i][0]!r} with {boxes[j][0]!r}"
        for i in range(len(boxes))
        for j in range(i + 1, len(boxes))
        if boxes[i][1].overlaps(boxes[j][1])
    )
    if problems:
        raise SystemExit("figure check failed:\n" + "\n".join(problems))


def main() -> int:
    plt.style.use("data-ink")
    figure, axis = plt.subplots(figsize=(WIDTH_IN, HEIGHT_IN), dpi=DPI)
    positions = list(range(len(MEASURES), 0, -1))
    height = 0.3
    base_values = [base for _label, base, _head in MEASURES]
    head_values = [head for _label, _base, head in MEASURES]
    axis.set_xscale("log")
    axis.barh(
        [position + height / 2 for position in positions],
        base_values,
        height=height,
        color=BASE,
        linewidth=0,
        zorder=2,
    )
    axis.barh(
        [position - height / 2 for position in positions],
        head_values,
        height=height,
        color=HEAD,
        linewidth=0,
        zorder=3,
    )
    axis.set_yticks(positions)
    axis.set_yticklabels([label for label, _base, _head in MEASURES], fontsize=TICK_PT)
    axis.set_xlim(*LIMIT)
    axis.set_xlabel("count, log scale", fontsize=LABEL_PT)
    axis.tick_params(axis="x", labelsize=TICK_PT)
    axis.axvline(POPULATION, color=BASE, linewidth=1.2, linestyle=(0, (1, 2)), zorder=1)
    for position, value in zip(positions, base_values, strict=True):
        axis.text(
            value * 1.15,
            position + height / 2,
            f"{value:,}",
            va="center",
            ha="left",
            fontsize=TICK_PT,
            color=BASE,
        )
    for position, value in zip(positions, head_values, strict=True):
        axis.text(
            value * 1.15,
            position - height / 2,
            f"{value:,}",
            va="center",
            ha="left",
            fontsize=TICK_PT,
            color=HEAD,
        )
    axis.text(
        POPULATION * 1.06,
        positions[0] + 1.1,
        f"fixture population {POPULATION:,}",
        va="center",
        ha="left",
        fontsize=TICK_PT,
        color=BASE,
    )
    axis.set_ylim(positions[-1] - 0.9, positions[0] + 1.6)
    figure.legend(
        handles=[
            Patch(color=BASE, label="base"),
            Patch(color=HEAD, label="head"),
        ],
        loc="upper center",
        ncol=2,
        frameon=False,
        fontsize=TICK_PT,
        bbox_to_anchor=(0.5, 1.02),
    )
    _check_labels(figure)
    figure.savefig(
        HERE / "resolution_cost.svg",
        bbox_inches="tight",
        facecolor="white",
    )
    plt.close(figure)
    print("wrote", HERE / "resolution_cost.svg")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
