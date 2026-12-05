#!/usr/bin/env python3
"""Draw the lane's hour: in-flight requests, live workers, admission passes.

    .venv/bin/python lane_at_eighty.py <arm-dir> <out.svg>

``arm-dir`` is one arm's run directory holding ``artifacts/samples.json``,
``artifacts/passes.json`` and ``artifacts/report.json``. The figure reports
those samples against the three bounds the record asserts; it computes nothing
but minutes measured from the window's opening sample.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

plt.style.use("data-ink")

IN_FLIGHT = "#2b6cb0"
LIVE = "#2e8b57"
PASS = "#6b46c1"
LIMIT = "#929292"
WIDTH_BOUND = 80.0
IN_FLIGHT_FLOOR = 72.0
LIVE_FLOOR = 175.0
PASS_CEILING = 30.0


def _minutes(stamp: str, zero: datetime) -> float:
    return (datetime.fromisoformat(stamp) - zero).total_seconds() / 60.0


def draw(artifacts: Path, out: Path) -> None:
    samples = json.loads((artifacts / "samples.json").read_text())
    passes = json.loads((artifacts / "passes.json").read_text())
    report = json.loads((artifacts / "report.json").read_text())

    window = [s for s in samples if s["note"].startswith("window")]
    zero = datetime.fromisoformat(window[0]["at"])
    minutes = [_minutes(s["at"], zero) for s in window]
    in_flight = [s["in_flight"] for s in window]
    live = [s["live_total"] for s in window]

    window_passes = [p for p in passes if p["note"].startswith("window")]
    x_passes = [_minutes(p["at"], zero) for p in window_passes]
    y_passes = [p["seconds"] for p in window_passes]

    figure, axes = plt.subplots(
        3, 1, figsize=(14, 7.2), sharex=True, layout="constrained"
    )
    top, middle, bottom = axes

    top.step(minutes, in_flight, where="post", color=IN_FLIGHT, linewidth=3.0)
    top.plot(minutes, in_flight, "o", color=IN_FLIGHT, markersize=5)
    top.axhline(IN_FLIGHT_FLOOR, color=LIMIT, linestyle=":", linewidth=1.2)
    top.axhline(WIDTH_BOUND, color=LIMIT, linestyle="--", linewidth=1.2)
    top.text(0.5, IN_FLIGHT_FLOOR, " floor 72", color=LIMIT, fontsize=14, va="bottom")
    top.text(0.5, WIDTH_BOUND, " width 80", color=LIMIT, fontsize=14, va="bottom")
    top.set_ylabel("in flight")

    middle.step(minutes, live, where="post", color=LIVE, linewidth=3.0)
    middle.plot(minutes, live, "o", color=LIVE, markersize=5)
    middle.axhline(LIVE_FLOOR, color=LIMIT, linestyle=":", linewidth=1.2)
    middle.text(0.5, LIVE_FLOOR, " floor 175", color=LIMIT, fontsize=14, va="bottom")
    middle.set_ylabel("live workers")

    bottom.plot(
        x_passes,
        y_passes,
        color=PASS,
        linewidth=2.6,
        marker="o",
        markersize=4.5,
    )
    bottom.axhline(PASS_CEILING, color=LIMIT, linestyle=":", linewidth=1.2)
    bottom.text(0.5, PASS_CEILING, " bound 30 s", color=LIMIT, fontsize=14, va="bottom")
    bottom.set_ylabel("pass [s]")
    bottom.set_xlabel("minutes into the window")

    right = max(max(minutes), max(x_passes, default=0.98)) * 1.02
    for axis in axes:
        axis.spines[["top", "right"]].set_visible(False)
        axis.set_xlim(0, right)

    handles = [
        Line2D([], [], color=IN_FLIGHT, linewidth=3.0, label="requests in flight"),
        Line2D([], [], color=LIVE, linewidth=3.0, label="live worker processes"),
        Line2D([], [], color=PASS, linewidth=2.6, label="admission pass"),
    ]
    figure.legend(
        handles=handles,
        loc="outside upper center",
        ncol=3,
        frameon=False,
        fontsize=14,
    )
    figure.savefig(out)
    plt.close(figure)
    print(
        json.dumps(
            {
                "in_flight_median": report["in_flight"]["median"],
                "live_min": report["live_total"]["min"],
                "pass_max": report["admission_passes"]["window_max_seconds"],
            }
        )
    )


if __name__ == "__main__":
    draw(Path(sys.argv[1]) / "artifacts", Path(sys.argv[2]))
