"""Draw working workers from the live census or a frozen event receipt.

    python working-workers.py <window-start> <window-end> <out.svg>
    python working-workers.py <window-start> <window-end> <out.svg> \
        --events <events.json> --report <census.json> --preview <preview.png>

The live mode reads the census's worker spans. Frozen mode consumes the clipped
span events beside a recorded census and checks its mean and peak before drawing.
Both modes share study colours, canvas, references and the repository's figure
save gate, which refuses clipped, overlapping and data-obscuring labels.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import sys
from itertools import pairwise
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

MEASURED = "#1f5fa8"  # the subject: workers actually working
LIMIT = "#52514e"  # the bound and its label
MEAN = "#0b0b0b"  # the measured summary, near-black dashed
CANVAS_IN = (14.0, 7.2)
GUARD = (
    Path(__file__).resolve().parents[4]
    / "docs/figures/a-project-reads-as-one-picture"
    / "work-in-flight-sits-on-its-section/section_row_readers.py"
)


def load_guard(path=GUARD):
    """Import the repository's figure save gate from the module that owns it."""
    spec = importlib.util.spec_from_file_location("figure_save_gate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def place_mean_label(ax, fig, mean, x, series, gate, *, size=14) -> None:
    """Lift the summary label clear of the sampled plotted segments."""
    points = ax.transData.transform(gate._samples(series))
    for lift in range(0, 67, 6):
        label = ax.annotate(
            f" mean {mean} ",
            (x, mean),
            xycoords="data",
            textcoords="offset points",
            xytext=(0, lift),
            color=MEAN,
            fontsize=size,
            va="bottom",
            ha="left",
        )
        fig.canvas.draw()
        box = label.get_window_extent(fig.canvas.get_renderer())
        if not any(box.contains(px, py) for px, py in points):
            return
        label.remove()
    raise SystemExit("no clear place for the mean label")


def frozen_trace(events_path, report_path, start, end):
    """Read exact clipped events and prove the recorded mean and peak."""
    report = json.loads(report_path.read_text())["window"]
    assert [dt.datetime.fromisoformat(t) for t in report["window"]] == [start, end]
    events = json.loads(events_path.read_text())
    assert events == sorted(events)
    hours = (end - start).total_seconds() / 3600
    assert hours > 0
    vertices = [(0.0, 0)]
    count = 0
    for instant, delta in events:
        hour = (dt.datetime.fromisoformat(instant) - start).total_seconds() / 3600
        assert 0 <= hour <= hours and delta in (-1, 1)
        vertices.append((hour, count))
        count += delta
        assert count >= 0
        vertices.append((hour, count))
    assert count == 0
    vertices.append((hours, count))
    mean = sum((b[0] - a[0]) * a[1] for a, b in pairwise(vertices)) / hours
    measured = report["working_workers"]
    assert round(mean, 2) == measured["mean"]
    assert max(y for _, y in vertices) == measured["peak"]
    print(
        f"trace_mean={mean:.2f}; peak={measured['peak']}; spans={measured['workers']}"
    )
    return vertices, measured["mean"]


def live_trace(start, end):
    """Read the census and sample its spans once per minute."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "scripts"))
    import lane_window_census as census

    runs, _counts = census.load_runs()
    spans = census.worker_spans(runs)
    report = census.census(start, end, runs, spans, {}, [])
    minutes = int((end - start).total_seconds() // 60)
    vertices = []
    for minute in range(minutes + 1):
        when = start + dt.timedelta(minutes=minute)
        count = sum(1 for first, last, _run in spans if first <= when < last)
        vertices.append((minute / 60.0, count))
    return vertices, report["working_workers"]["mean"]


def draw_trace(vertices, mean, hours, output, preview=None):
    """Draw and save through the shared label and plotted-data guard."""
    plt.style.use("data-ink")
    gate = load_guard()
    fig, ax = plt.subplots(figsize=CANVAS_IN)
    fig.subplots_adjust(left=0.07, right=0.975, bottom=0.145, top=0.9)
    xs, counts = zip(*vertices, strict=True)
    ax.step(xs, counts, where="post", color=MEASURED, linewidth=3.0, zorder=3)
    peak = max(counts)
    ax.set_ylim(0, max(14, peak + 2))
    ax.axhline(12, color=LIMIT, linewidth=1.2, linestyle=(0, (1.5, 2.5)), zorder=1)
    ax.axhline(mean, color=MEAN, linewidth=2.6, linestyle=(0, (5, 3)), zorder=2)
    ax.set_xlim(0, hours)
    ax.set_xticks(range(int(hours) + 1))
    ax.set_xlabel("hours into the window")
    ax.set_ylabel("working workers")
    ax.text(hours, 12, " bound 12", color=LIMIT, fontsize=14, va="bottom", ha="right")
    place_mean_label(ax, fig, mean, hours * 0.85, vertices, gate)
    gate.DATA_LINES[:] = [vertices]
    gate.DATA_MARKERS[:] = []
    gate._check(fig, ax)
    fig.savefig(output, format="svg")
    text = output.read_text()
    dimensions = 'width="1008pt" height="518.4pt"'
    assert dimensions in text
    sized = text.replace(dimensions, 'width="31.1cm" height="16cm"', 1)
    output.write_text("\n".join(line.rstrip() for line in sized.splitlines()) + "\n")
    if preview:
        fig.savefig(preview, dpi=100)
    plt.close(fig)
    print(f"figure_check=passed; svg={output}; mean={mean}; peak={peak}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", type=dt.datetime.fromisoformat)
    parser.add_argument("end", type=dt.datetime.fromisoformat)
    parser.add_argument("output", type=Path)
    parser.add_argument("--events", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--style", type=Path)
    args = parser.parse_args(argv[1:])
    if bool(args.events) != bool(args.report):
        parser.error("--events and --report are required together")
    if args.end <= args.start:
        parser.error("the window must end after it starts")
    if args.style:
        plt.style.library["data-ink"] = matplotlib.rc_params_from_file(
            args.style, use_default_template=False
        )
    if args.events:
        vertices, mean = frozen_trace(args.events, args.report, args.start, args.end)
    else:
        vertices, mean = live_trace(args.start, args.end)
    hours = (args.end - args.start).total_seconds() / 3600
    draw_trace(vertices, mean, hours, args.output, args.preview)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
