"""Clone pairs over the promotion family, by corpus and revision.

Each bar is a ``reckon.clones.clone_matches`` census of the same three
modules — ``promotion_scope.py``, ``promotion_gate.py`` and
``promotion_checks.py`` — as the corpus a changed function may match against
widens: the three modules alone, the promotion family beside them, the crew
package, and the whole tree. Two revisions are drawn: the plan's baseline
commit and the integrated head this node's treatment sits on.

The number is the detector's own count of function pairs sharing a six-line
window, one pair per matched function pair. The plan quotes 107 pairs over
these modules at its baseline commit; no corpus reproduces it, and the census
is drawn so a reader can see which corpora were tried rather than take either
figure on trust.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ.setdefault("MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "reckon-mpl"))

import matplotlib.pyplot as plt

CORPORA = ("the three\nmodules", "promotion\nfamily", "reckon/crew", "the whole\ntree")
BASE = (26, 39, 67, 787)
HEAD = (36, 74, 170, 1851)
PLAN_BASELINE = 107

BASE_REVISION = "646bbacf5"
HEAD_REVISION = "a1400d2297"

SUBJECT = "#2f6f8f"
REFERENCE = "#929292"
LIMIT = "#929292"

WIDTH_IN = 14.0
HEIGHT_IN = 7.2
DPI = 100
LABEL_PT = 16
TICK_PT = 14


def _draw(ax, positions, values, colour, width, offset, label):
    xs = [position + offset for position in positions]
    bars = ax.bar(xs, values, width=width, color=colour, zorder=3, label=label)
    for bar, value in zip(bars, values, strict=True):
        ax.annotate(
            str(value),
            (bar.get_x() + bar.get_width() / 2, bar.get_height()),
            textcoords="offset points",
            xytext=(0, 3),
            ha="center",
            fontsize=TICK_PT,
            color="#333333",
        )
    return bars


def build() -> plt.Figure:
    fig, (left, right) = plt.subplots(
        1,
        2,
        figsize=(WIDTH_IN, HEIGHT_IN),
        dpi=DPI,
        gridspec_kw={"width_ratios": [1.05, 1.0], "wspace": 0.22},
    )
    for ax in (left, right):
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.set_axisbelow(True)
        ax.tick_params(labelsize=TICK_PT)
        ax.set_xlabel("corpus a changed function may match", fontsize=LABEL_PT)

    positions = [0, 1, 2, 3]
    for ax, index in ((left, [0, 1]), (right, [2, 3])):
        ax.set_xticks([positions[i] for i in index])
        ax.set_xticklabels([CORPORA[i] for i in index], fontsize=TICK_PT)
        ax.set_ylabel("clone pairs [count]", fontsize=LABEL_PT)

    _draw(
        left,
        (0, 1),
        [BASE[i] for i in (0, 1)],
        REFERENCE,
        0.34,
        -0.17,
        f"at {BASE_REVISION}",
    )
    _draw(
        left,
        (0, 1),
        [HEAD[i] for i in (0, 1)],
        SUBJECT,
        0.34,
        0.17,
        f"at {HEAD_REVISION}",
    )
    _draw(right, (2, 3), [BASE[i] for i in (2, 3)], REFERENCE, 0.34, -0.17, None)
    _draw(right, (2, 3), [HEAD[i] for i in (2, 3)], SUBJECT, 0.34, 0.17, None)

    left.set_ylim(0, 122)
    right.set_ylim(0, 2100)
    left.set_xlim(-0.55, 1.55)
    right.set_xlim(1.45, 3.55)

    left.axhline(
        PLAN_BASELINE, color=LIMIT, linewidth=1.2, linestyle=(0, (1, 2)), zorder=1
    )
    left.annotate(
        f"plan baseline {PLAN_BASELINE}: no corpus reproduces it",
        (1.55, PLAN_BASELINE),
        textcoords="offset points",
        xytext=(0, 4),
        ha="right",
        fontsize=TICK_PT,
        color="#555555",
    )

    handles = [
        plt.Rectangle((0, 0), 1, 1, color=REFERENCE),
        plt.Rectangle((0, 0), 1, 1, color=SUBJECT),
    ]
    fig.legend(
        handles,
        [f"baseline {BASE_REVISION}", f"integrated head {HEAD_REVISION}"],
        loc="upper center",
        ncol=2,
        frameon=False,
        fontsize=TICK_PT,
    )
    fig.subplots_adjust(left=0.06, right=0.985, top=0.86, bottom=0.14)
    return fig


def save(fig: plt.Figure, path: Path) -> None:
    fig.savefig(path, format="svg")
    plt.close(fig)


if __name__ == "__main__":
    target = Path(__file__).resolve().parent / "clone-census-by-corpus.svg"
    save(build(), target)
    print(target)
