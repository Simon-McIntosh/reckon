"""Draw the claim-step-age decision figure.

Text is emitted as vector paths (``svg.fonttype = "path"``) so a renderer
without the font installed still draws every label.
"""

from __future__ import annotations

import matplotlib
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

matplotlib.rcParams["svg.fonttype"] = "path"

KEPT = "#929292"
RELEASED = "#2f6db3"
INK = "#333333"
STRANDED_MINUTES = 15
CEILING_MINUTES = 60


def main() -> None:
    fig = plt.figure(figsize=(31.1 / 2.54, 16.0 / 2.54))
    ax = fig.add_axes([0.20, 0.16, 0.78, 0.78])
    ax.set_xlim(-24, 70)
    ax.set_ylim(0, 2.0)

    for spine in ("top", "right", "left"):
        ax.spines[spine].set_visible(False)
    ax.spines["bottom"].set_bounds(0, 70)

    ax.set_xticks(range(0, 71, 10))
    ax.tick_params(axis="x", labelsize=14, colors=INK, length=5, width=1.2)
    ax.set_yticks([])
    ax.set_xlabel("claim step age [min]", fontsize=16, color=INK)

    row_one = 1.5
    row_two = 0.55
    height = 0.28

    # Threshold rules behind the bars.
    for minutes, label in (
        (STRANDED_MINUTES, "stranded bound, 15"),
        (CEILING_MINUTES, "ceiling, 60"),
    ):
        ax.axvline(minutes, color=KEPT, linestyle=(0, (4, 4)), linewidth=1.2, zorder=0)
        ax.text(minutes, 1.95, label, ha="center", va="bottom", fontsize=14, color=INK)

    # Row one: a live local holder that predates the claim.
    ax.add_patch(
        Rectangle(
            (0, row_one - height / 2), CEILING_MINUTES, height, color=KEPT, zorder=2
        )
    )
    ax.add_patch(
        Rectangle(
            (CEILING_MINUTES, row_one - height / 2),
            70 - CEILING_MINUTES,
            height,
            color=RELEASED,
            zorder=2,
        )
    )
    ax.text(
        CEILING_MINUTES / 2,
        row_one,
        "kept",
        ha="center",
        va="center",
        fontsize=14,
        color="white",
        zorder=3,
    )
    ax.text(
        # Right of the 61-minute case marker, which sits just past the ceiling.
        66.2,
        row_one,
        "released",
        ha="center",
        va="center",
        fontsize=12,
        color="white",
        fontstretch="condensed",
        zorder=3,
    )
    ax.text(
        -1,
        row_one,
        "live local holder\nstarted before the claim",
        ha="right",
        va="center",
        fontsize=14,
        color=INK,
    )

    # Row two: no live local holder.
    ax.add_patch(
        Rectangle(
            (0, row_two - height / 2), STRANDED_MINUTES, height, color=KEPT, zorder=2
        )
    )
    ax.add_patch(
        Rectangle(
            (STRANDED_MINUTES, row_two - height / 2),
            70 - STRANDED_MINUTES,
            height,
            color=RELEASED,
            zorder=2,
        )
    )
    ax.text(
        STRANDED_MINUTES / 2,
        row_two,
        "kept",
        ha="center",
        va="center",
        fontsize=14,
        color="white",
        zorder=3,
    )
    ax.text(
        (STRANDED_MINUTES + 70) / 2,
        row_two,
        "released",
        ha="center",
        va="center",
        fontsize=14,
        color="white",
        zorder=3,
    )
    ax.text(
        -1,
        row_two,
        "no live local holder\ndead, reused, foreign or younger",
        ha="right",
        va="center",
        fontsize=14,
        color=INK,
    )

    # The two cases the test drives, on row one. Each marker contrasts with the
    # bar beneath it: ink on the grey kept bar, and a white fill with an ink
    # edge on the blue released bar, where ink alone would be hard to pick out.
    ax.plot([20], [row_one], marker="o", markersize=9, color=INK, zorder=4)
    ax.text(
        21,
        row_one - height / 2 - 0.18,
        "20 min",
        ha="left",
        va="top",
        fontsize=14,
        color=INK,
    )
    ax.plot(
        [61],
        [row_one],
        marker="o",
        markersize=9,
        markerfacecolor="white",
        markeredgecolor=INK,
        markeredgewidth=1.2,
        linestyle="none",
        zorder=4,
    )
    ax.text(
        62,
        row_one - height / 2 - 0.18,
        "61 min",
        ha="left",
        va="top",
        fontsize=14,
        color=INK,
    )

    fig.savefig(
        "claim-age-decision.svg",
        format="svg",
        metadata={"Date": None},
    )
    plt.close(fig)


if __name__ == "__main__":
    main()
