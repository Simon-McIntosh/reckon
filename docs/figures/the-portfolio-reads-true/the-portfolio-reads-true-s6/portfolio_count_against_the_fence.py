"""Non-shipped plans against the pruning fence, under each close ceiling.

The figure shows one measure — how many reckon plans are not shipped — at the
2026-10-10 baseline, today, and after every plan a close can reach under two
readers: the store's close guard and the roadmap's looser readiness column.
The fence is the plan's target of 50. Text is drawn as glyph outlines so the
SVG renders identically with no font stack.
"""

import os
import tempfile
from pathlib import Path

os.environ.setdefault(
    "MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "reckon-matplotlib")
)


import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib.text import Text

WIDTH_CM = 31.1
HEIGHT_CM = 16.0
BAR = "#929292"
SUBJECT = "#1f5f8b"
FENCE = "#b03a2e"
MUTED = "#555555"
INK = "#222222"

HERE = Path(__file__).resolve().parent
OUT = HERE / "portfolio-count-against-the-fence.svg"


def main() -> None:
    plt.rcParams.update(
        {
            "svg.fonttype": "path",
            "font.size": 14,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.spines.left": False,
            "axes.edgecolor": MUTED,
            "xtick.color": MUTED,
            "ytick.color": INK,
            "figure.facecolor": "white",
            "axes.facecolor": "white",
        }
    )

    labels = [
        "now",
        "store-admissible\ncloses (10)",
        "2026-10-10\nbaseline",
        "roadmap-closable\ncloses (24)",
    ]
    values = [80, 70, 63, 56]
    colors = [SUBJECT, BAR, "#b9b9b9", BAR]

    fig, ax = plt.subplots(figsize=(WIDTH_CM / 2.54, HEIGHT_CM / 2.54), dpi=100)
    y = range(len(labels))
    ax.barh(list(y), values, color=colors, height=0.55, zorder=2)
    for yi, value in zip(y, values, strict=True):
        ax.text(
            value + 1.2,
            yi,
            str(value),
            va="center",
            ha="left",
            fontsize=14,
            color=INK,
            zorder=3,
        )

    ax.axvline(50, color=FENCE, linewidth=1.2, linestyle=(0, (2, 2)), zorder=1)
    ax.text(
        50 - 1.2,
        len(labels) - 1.55,
        "fence 50",
        color=FENCE,
        fontsize=14,
        ha="right",
        va="center",
    )

    ax.set_yticks(list(y))
    ax.set_yticklabels(labels, fontsize=14)
    ax.set_xlabel("plans not in status shipped or done", fontsize=16, color=INK)
    ax.set_xlim(0, 92)
    ax.set_xticks([0, 20, 40, 60, 80])
    ax.tick_params(axis="x", labelsize=14)
    ax.tick_params(axis="y", length=0)
    ax.spines["left"].set_visible(False)
    fig.subplots_adjust(left=0.34, right=0.985, top=0.95, bottom=0.22)

    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    canvas = fig.bbox
    offenders = []
    for artist in fig.findobj(Text):
        if not artist.get_visible() or not artist.get_text().strip():
            continue
        bbox = artist.get_window_extent(renderer=renderer)
        if (
            bbox.x0 < canvas.x0 - 0.5
            or bbox.y0 < canvas.y0 - 0.5
            or bbox.x1 > canvas.x1 + 0.5
            or bbox.y1 > canvas.y1 + 0.5
        ):
            offenders.append(artist.get_text().replace("\n", " / "))
    if offenders:
        raise SystemExit(
            "refusing to write: text outside the canvas: " + "; ".join(offenders)
        )

    fig.savefig(OUT, format="svg")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
