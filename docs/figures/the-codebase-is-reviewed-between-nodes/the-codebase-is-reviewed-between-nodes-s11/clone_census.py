"""Clone pairs over the promotion family, by corpus and revision.

Each bar is a ``reckon.clones.clone_matches`` census of the same three
modules — ``promotion_scope.py``, ``promotion_gate.py`` and
``promotion_checks.py`` — as the corpus a changed function may match against
widens: the three modules alone, the promotion family beside them, the crew
package, the ``reckon/`` package the plan measured over, the detector's own
default corpus, and every tracked Python file.

Two revisions are drawn: the plan's baseline commit and the integrated head
this node's treatment sits on. The plan quotes 107 pairs over these modules at
its baseline; the ``reckon/`` bar reproduces it exactly, and its split matches
the plan's own account too — 60 of the 107 pairs run from
``promotion_scope.py``. No wider corpus is meant to reproduce it.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ.setdefault("MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "reckon-mpl"))

import matplotlib.pyplot as plt

CORPORA = (
    "three\nmodules",
    "promotion\nfamily",
    "reckon/crew",
    "reckon/\n(the plan's)",
    "default\n(reckon/ + tests/)",
    "every\ntracked .py",
)
BASE = (26, 39, 67, 107, 787, 833)
HEAD = (36, 74, 170, 255, 1851, 1944)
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
        gridspec_kw={"width_ratios": [1.55, 1.0], "wspace": 0.18},
    )
    for ax in (left, right):
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.set_axisbelow(True)
        ax.tick_params(labelsize=TICK_PT)
        ax.set_xlabel("corpus a changed function may match", fontsize=LABEL_PT)

    positions = [0, 1, 2, 3, 4, 5]
    left_index = [0, 1, 2, 3]
    right_index = [4, 5]
    left.set_xticks([positions[i] for i in left_index])
    left.set_xticklabels([CORPORA[i] for i in left_index], fontsize=TICK_PT)
    right.set_xticks([positions[i] for i in right_index])
    right.set_xticklabels([CORPORA[i] for i in right_index], fontsize=TICK_PT)
    for ax in (left, right):
        ax.set_ylabel("clone pairs [count]", fontsize=LABEL_PT)

    _draw(
        left,
        [positions[i] for i in left_index],
        [BASE[i] for i in left_index],
        REFERENCE,
        0.34,
        -0.17,
        f"at {BASE_REVISION}",
    )
    _draw(
        left,
        [positions[i] for i in left_index],
        [HEAD[i] for i in left_index],
        SUBJECT,
        0.34,
        0.17,
        f"at {HEAD_REVISION}",
    )
    _draw(
        right,
        [positions[i] for i in right_index],
        [BASE[i] for i in right_index],
        REFERENCE,
        0.34,
        -0.17,
        None,
    )
    _draw(
        right,
        [positions[i] for i in right_index],
        [HEAD[i] for i in right_index],
        SUBJECT,
        0.34,
        0.17,
        None,
    )

    left.set_ylim(0, 300)
    right.set_ylim(0, 2100)
    left.set_xlim(-0.55, 3.55)
    right.set_xlim(3.45, 5.55)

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
