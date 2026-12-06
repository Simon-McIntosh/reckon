"""Promotions held after one pass, for each width the lander was given.

Six ready requests and an executor that holds every slot it is given. The
first three bars are one service instance reading its configuration each pass;
the last is the same instance after the width was lowered to one while five
promotions ran, which starts none and stops none.
"""

from __future__ import annotations

from pathlib import Path

import matplotlib.pyplot as plt

HERE = Path(__file__).resolve().parent

CASES = [
    ("width 2", 2, "two held"),
    ("width 5", 5, "five held"),
    ("no width set", 6, "six held, the whole queue"),
    ("width 1 over five running", 5, "none started, five left running"),
]
COLOUR = "#2f6f9f"
READY = 6


SHEET = Path.home() / ".config/matplotlib/stylelib/data-ink.mplstyle"


def main() -> None:
    try:
        plt.style.use("data-ink")
    except OSError:
        if SHEET.exists():
            plt.style.use(str(SHEET))
    figure, axes = plt.subplots(figsize=(14, 7.2))
    positions = range(len(CASES))
    held = [case[1] for case in CASES]
    axes.bar(
        positions,
        held,
        width=0.55,
        color=COLOUR,
        zorder=2,
        label="promotions held after the pass",
    )
    axes.axhline(
        READY,
        color="#8a8a8a",
        linewidth=1.2,
        linestyle=(0, (3, 3)),
        zorder=1,
    )
    axes.annotate(
        "six ready requests",
        xy=(0.99, READY + 0.12),
        xycoords=("axes fraction", "data"),
        ha="right",
        va="bottom",
        fontsize=14,
        color="#52514e",
    )
    for x, (_, value, note) in zip(positions, CASES):
        axes.annotate(
            note,
            xy=(x, value),
            xytext=(0, 6),
            textcoords="offset points",
            ha="center",
            fontsize=14,
            color=COLOUR,
        )
    axes.set_xticks(list(positions), [case[0] for case in CASES])
    axes.set_ylabel("promotions held")
    axes.set_ylim(0, READY + 1.5)
    axes.set_yticks(range(0, READY + 1))
    axes.spines["top"].set_visible(False)
    axes.spines["right"].set_visible(False)
    figure.tight_layout()
    figure.savefig(HERE / "slots-by-width.svg")


if __name__ == "__main__":
    main()