"""Draw a declared window that has drifted above the context its lane serves.

The figures are the measured ones: the configuration declared 1,016,576 usable
input tokens, the lane's own endpoints document publishes a max_context of
262,144, and the launcher's 32,000-token output reservation leaves 230,144
usable. An estimate of 286,715 tokens (a one-megabyte file at 3.5 bytes per
token) sits inside the declared window and above what the endpoint can hold,
which is the band the pre-dispatch guard previously admitted and the endpoint
then refused.
"""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib import ticker

HERE = Path(__file__).resolve().parent
STYLE = Path.home() / ".config/matplotlib/stylelib/data-ink.mplstyle"
plt.style.use(str(STYLE))

DECLARED_WINDOW = 1_016_576
ENDPOINT_CONTEXT = 262_144
USABLE_WINDOW = 230_144
NODE_ESTIMATE = 286_715

GREY = "#929292"
SERVED = "#2f6fb0"
USABLE = "#7aa7d4"
NEAR_BLACK = "#0b0b0b"
REFUSED = "#b3261e"


def main() -> None:
    figure, axis = plt.subplots(figsize=(31.1 / 2.54, 16.0 / 2.54))
    rows = [
        ("declared window (configuration)", DECLARED_WINDOW, GREY),
        ("endpoint max_context", ENDPOINT_CONTEXT, SERVED),
        ("usable after output reservation", USABLE_WINDOW, USABLE),
    ]
    positions = [2, 1, 0]
    for position, (_label, value, colour) in zip(positions, rows, strict=True):
        axis.barh(position, value, height=0.55, color=colour, zorder=2)
        axis.text(
            value - 16_000,
            position,
            f"{value / 1000:.0f}k",
            ha="right",
            va="center",
            fontsize=14,
            color=NEAR_BLACK if colour == USABLE else "white",
        )
    axis.axvline(
        NODE_ESTIMATE,
        color=NEAR_BLACK,
        linestyle=(0, (4, 3)),
        linewidth=2.0,
        zorder=3,
    )
    axis.text(
        NODE_ESTIMATE + 10_000,
        2.52,
        f"node estimate {NODE_ESTIMATE / 1000:.0f}k",
        ha="left",
        va="bottom",
        fontsize=14,
        color=NEAR_BLACK,
    )
    axis.text(
        NODE_ESTIMATE + 14_000,
        0.62,
        "refused above the serve",
        ha="left",
        va="center",
        fontsize=14,
        color=REFUSED,
    )
    axis.set_yticks(positions, [row[0] for row in rows])
    axis.set_xlim(0, 1_200_000)
    axis.set_ylim(-0.6, 2.75)
    axis.set_xlabel("usable input tokens [k]")
    axis.xaxis.set_major_formatter(
        ticker.FuncFormatter(lambda value, _pos: f"{value / 1000:.0f}")
    )
    figure.tight_layout()
    for text in axis.texts:
        text.set_clip_on(False)
    output = HERE / "declared_window_against_the_endpoint.svg"
    figure.savefig(output, format="svg", metadata={"Date": None})
    print(output)


if __name__ == "__main__":
    main()
