"""Draw the twelve served reads against the 30 s read deadline.

Each question is one call per mount, timed around the served tool. The bar is
the elapsed seconds; the dotted line is the deadline the read declaration
applies. A bar past the line is a read that did not answer inside its deadline,
and the two marked ``refused`` were abandoned at the deadline with a
``read-slow`` refusal instead of an answer.

The numbers are the recorded sweep in the run directory's ``measure`` folder,
one reading per question per mount.
"""

from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import Patch

OUT = Path(__file__).with_name("deadline_by_root.svg")

DEADLINE = 30.0
OVER = "#b3261e"
BAR_HEIGHT = 0.24
STEP = BAR_HEIGHT + 0.06
LABEL_SIZE = 11

# The three mounts, each keeping one colour across the figure.
MOUNTS = (
    ("power_convertor", "#3f6fa8"),
    ("nova", "#2f7d55"),
    ("reckon", "#6a4f9a"),
)

# Per question: elapsed seconds for each mount in MOUNTS order, and the notes
# that mark a read which did not answer inside its deadline.
ROWS = (
    ("what is critical", (4.44, 47.61, 32.75), ("", "over", "refused")),
    ("what blocks\na section", (3.88, 25.64, 27.80), ("", "", "")),
    ("who holds\na named file", (2.78, 4.81, 11.48), ("", "", "")),
    ("what should\nrun next", (4.81, 43.94, 33.00), ("", "over", "refused")),
)


def main() -> None:
    fig, ax = plt.subplots(figsize=(14, 7.2), dpi=100)

    for row, (_, values, notes) in enumerate(ROWS):
        for index, value in enumerate(values):
            offset = (index - (len(values) - 1) / 2) * STEP
            over = value > DEADLINE
            ax.barh(
                row + offset,
                value,
                height=BAR_HEIGHT,
                color=MOUNTS[index][1],
                edgecolor=OVER if over else "none",
                linewidth=1.6 if over else 0.0,
            )
            suffix = " refused" if notes[index] == "refused" else ""
            inside = not over and value > DEADLINE - 8.0
            ax.text(
                value - 0.6 if inside else value + 0.6,
                row + offset,
                f"{value:.1f} s{suffix}",
                va="center",
                ha="right" if inside else "left",
                fontsize=LABEL_SIZE,
                color="white" if inside else (OVER if over else "#222222"),
            )

    ax.axvline(DEADLINE, color="#5a5a5a", linestyle=(0, (2, 2)), linewidth=1.4)
    ax.text(
        DEADLINE + 0.6,
        -0.45,
        "30 s read deadline",
        fontsize=LABEL_SIZE,
        color="#5a5a5a",
    )

    ax.set_yticks(list(range(len(ROWS))))
    ax.set_yticklabels([row[0] for row in ROWS], fontsize=12)
    ax.invert_yaxis()
    ax.set_xlabel("elapsed seconds", fontsize=14)
    ax.set_xlim(0, 56)
    ax.spines[["top", "right"]].set_visible(False)
    ax.tick_params(axis="x", labelsize=LABEL_SIZE)

    handles = [Patch(color=colour, label=name) for name, colour in MOUNTS]
    handles.append(
        Patch(facecolor="none", edgecolor=OVER, linewidth=1.6, label="over deadline")
    )
    fig.legend(
        handles=handles, loc="upper center", ncol=4, frameon=False, fontsize=LABEL_SIZE
    )
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    fig.savefig(OUT)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
