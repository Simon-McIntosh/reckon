"""Draw how often the two retired refusal escapes are still typed.

Left: the share of corrective-exempt promotions that still carried
--no-impl-change, read from the run ledger, with the October census's own
figure for reference. Right: transcript uses per hundred relevant runs for the
two measured weeks. Every number is read from escape-rates.json beside this
script, which the census receipts populate, so the figure cannot show a value
the receipts do not carry. The script refuses to save a label that leaves the
canvas or overlaps another label.
"""

from __future__ import annotations

import json
import pathlib

import matplotlib.pyplot as plt

HERE = pathlib.Path(__file__).resolve().parent
TARGET = HERE / "escape-rates.svg"
WIDTH, HEIGHT = 14.0, 7.2
NO_IMPL = "#2e8b57"
OUTCOME = "#3a6ea5"
LEDGER = "#6a4b9e"
RECEIPTS = json.loads((HERE / "escape-rates.json").read_text())


def ledger_share(week):
    control = week["ledger_control"]
    return (
        100.0
        * control["of_those_carrying_no_impl_change"]
        / (control["corrective_run_exempt_promotions"])
    )


def label(axis, text, at, offset, colour, align="center"):
    return axis.annotate(
        text,
        at,
        xytext=offset,
        textcoords="offset points",
        ha=align,
        va="center",
        color=colour,
        fontsize=14,
    )


def check(figure, labels):
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    frame = figure.bbox
    boxes = [(text, text.get_window_extent(renderer)) for text in labels]
    for text, box in boxes:
        if (
            box.x0 < frame.x0
            or box.y0 < frame.y0
            or box.x1 > frame.x1
            or box.y1 > frame.y1
        ):
            raise SystemExit(f"label leaves the canvas: {text.get_text()!r}")
    for first in range(len(boxes)):
        for second in range(first + 1, len(boxes)):
            if boxes[first][1].overlaps(boxes[second][1]):
                raise SystemExit(
                    "labels overlap: "
                    f"{boxes[first][0].get_text()!r} and "
                    f"{boxes[second][0].get_text()!r}"
                )


def main():
    plt.style.use("data-ink")
    figure, (left, right) = plt.subplots(
        1, 2, figsize=(WIDTH, HEIGHT), gridspec_kw={"width_ratios": [1, 1.15]}
    )
    weeks = RECEIPTS["weeks"]
    labels = []

    ledger = [
        RECEIPTS["october_ledger_share"]["value"],
        ledger_share(weeks[0]),
        ledger_share(weeks[1]),
    ]
    marks = ["October", "Nov 9-16", "Nov 16-23"]
    left.plot(
        range(len(ledger)),
        ledger,
        color=LEDGER,
        linewidth=3.0,
        marker="o",
        markersize=9,
        zorder=3,
    )
    for index, value in enumerate(ledger):
        offset = (14, -2) if index == len(ledger) - 1 else (0, 14)
        align = "left" if index == len(ledger) - 1 else "center"
        labels.append(
            label(left, f"{value:.1f}%", (index, value), offset, LEDGER, align)
        )
    left.set_xticks(range(len(marks)), marks)
    left.set_ylim(0, 50)
    left.set_ylabel("promotions still carrying --no-impl-change [%]")

    no_impl = [
        week["rates_per_hundred"]["--no-impl-change on corrective"] for week in weeks
    ]
    outcome = [week["rates_per_hundred"]["--outcome on review"] for week in weeks]
    right.plot(
        range(2),
        no_impl,
        color=NO_IMPL,
        linewidth=3.0,
        marker="o",
        markersize=9,
        zorder=3,
    )
    right.plot(
        range(2),
        outcome,
        color=OUTCOME,
        linewidth=3.0,
        marker="o",
        markersize=9,
        zorder=3,
    )
    labels.append(
        label(right, "--no-impl-change", (1, no_impl[-1]), (12, 0), NO_IMPL, "left")
    )
    labels.append(label(right, "--outcome", (1, outcome[-1]), (12, 0), OUTCOME, "left"))
    right.set_xticks(range(2), ["Nov 9-16", "Nov 16-23"])
    right.set_xlim(-0.25, 2.05)
    right.set_ylim(0, 70)
    right.set_ylabel("uses per hundred relevant runs")

    for axis in (left, right):
        axis.spines["top"].set_visible(False)
        axis.spines["right"].set_visible(False)

    figure.tight_layout()
    check(figure, labels)
    figure.savefig(TARGET, format="svg", metadata={"Date": None})
    print(f"wrote {TARGET}")
    print("ledger", [round(value, 1) for value in ledger])
    print("no-impl", no_impl, "outcome", outcome)


if __name__ == "__main__":
    main()
