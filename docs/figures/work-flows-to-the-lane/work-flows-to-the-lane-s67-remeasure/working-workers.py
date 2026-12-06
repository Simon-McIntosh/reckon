"""Draw working workers from the census's frozen, clipped worker-span events."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from itertools import pairwise
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

MEASURED = "#1f5fa8"
LIMIT = "#52514e"
MEAN = "#0b0b0b"
CANVAS_IN = (14.0, 7.2)
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]


def save_checked(fig, axis, vertices, output):
    """Use the repository's shared text and plotted-data checks before saving."""
    guard_path = (
        ROOT
        / "docs/figures/a-project-reads-as-one-picture"
        / "work-in-flight-sits-on-its-section/section_row_readers.py"
    )
    spec = importlib.util.spec_from_file_location("figure_guard", guard_path)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    guard.DATA_LINES[:] = [vertices]
    guard.DATA_MARKERS[:] = []
    guard._check(fig, axis)
    svg = HERE / "working-workers.svg"
    fig.savefig(svg, format="svg")
    text = svg.read_text()
    dimensions = 'width="1008pt" height="518.4pt"'
    assert dimensions in text
    sized = text.replace(dimensions, 'width="31.1cm" height="16cm"', 1)
    svg.write_text("\n".join(line.rstrip() for line in sized.splitlines()) + "\n")
    fig.savefig(output, dpi=100)
    print("figure_check=passed; svg=" + str(svg) + "; preview=" + str(output))


def main():
    report = json.loads(
        (
            ROOT
            / "docs/evidence/fragments/work-flows-to-the-lane"
            / "work-flows-to-the-lane-s67-remeasure.census.json"
        ).read_text()
    )
    window = report["window"]
    start, end = [dt.datetime.fromisoformat(t) for t in window["window"]]
    events = json.loads((HERE / "worker-events.json").read_text())
    count = 0
    vertices = [(0.0, 0)]
    for instant, delta in events:
        hour = (dt.datetime.fromisoformat(instant) - start).total_seconds() / 3600
        vertices.append((hour, count))
        count += delta
        vertices.append((hour, count))
    vertices.append(((end - start).total_seconds() / 3600, count))
    integral = sum((b[0] - a[0]) * a[1] for a, b in pairwise(vertices))
    measured = window["working_workers"]
    assert round(integral / 4, 2) == measured["mean"]
    assert max(y for _, y in vertices) == measured["peak"]
    plt.style.library["data-ink"] = matplotlib.rc_params_from_file(
        HERE / "data-ink.mplstyle", use_default_template=False
    )
    plt.style.use("data-ink")
    fig, axis = plt.subplots(figsize=CANVAS_IN)
    fig.subplots_adjust(left=0.085, right=0.97, bottom=0.15, top=0.80)
    axis.plot(
        *zip(*vertices, strict=True),
        color=MEASURED,
        linewidth=3,
        zorder=3,
        label="working workers",
    )
    axis.axhline(
        measured["mean"],
        color=MEAN,
        linewidth=2.6,
        linestyle="--",
        zorder=2,
        label=f"mean {measured['mean']}",
    )
    axis.axhline(
        12, color=LIMIT, linewidth=1.2, linestyle=":", zorder=1, label="minimum mean 12"
    )
    axis.set(
        xlim=(0, 4),
        ylim=(0, 18),
        xlabel="hours from 23:00 UTC",
        ylabel="working workers",
        xticks=range(5),
        yticks=range(0, 19, 3),
    )
    fig.legend(loc="upper center", bbox_to_anchor=(0.5, 0.96), ncol=3, frameon=False)
    save_checked(fig, axis, vertices, Path(sys.argv[1]))
    print(
        f"trace_mean={integral / 4:.2f}; peak={measured['peak']}; spans={measured['workers']}"
    )


if __name__ == "__main__":
    main()
