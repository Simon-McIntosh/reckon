"""Draw scratch announcements from the station regression's two arm logs."""

import argparse
import json
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.text import Text


def readings(path):
    for line in path.read_text().splitlines():
        match = re.match(r"^[.F]*scratch_hysteresis=(.*)$", line)
        if match:
            item = json.loads(match[1])
            if item["floor_bytes"] == 100:
                return item
    raise ValueError(f"No measured floor-100 sequence in {path}")


def cumulative(batches):
    total = 0
    result = []
    for batch in batches:
        total += len(batch)
        result.append(total)
    return result


def save_checked(fig, svg, png):
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    texts = [
        (artist, artist.get_window_extent(renderer))
        for artist in fig.findobj(Text)
        if artist.get_visible() and artist.get_text().strip()
    ]
    errors = []
    for artist, box in texts:
        if not fig.bbox.contains(box.x0, box.y0) or not fig.bbox.contains(
            box.x1, box.y1
        ):
            errors.append(f"outside canvas: {artist.get_text()}")
    for index, (artist, box) in enumerate(texts):
        for other, other_box in texts[index + 1 :]:
            if box.overlaps(other_box):
                errors.append(f"text overlap: {artist.get_text()} / {other.get_text()}")
    for axis in fig.axes:
        for artist in axis.texts:
            box = artist.get_window_extent(renderer)
            for line in axis.lines:
                path = line.get_path().transformed(line.get_transform())
                if path.intersects_bbox(box, filled=False):
                    errors.append(f"direct label over data: {artist.get_text()}")
    if errors:
        raise ValueError("; ".join(errors))
    print(
        f"layout: {len(texts)} text artists inside canvas; no text overlaps; no direct labels over data"
    )
    caption = (
        "Synthetic station readings with a 100-byte configured floor: the crossing line is 200 bytes "
        "and the exact recovery boundary is 210 bytes. Eight oscillations through that boundary "
        "produce 17 announcements at the base and one with hysteresis. Reading 18 (211 bytes) "
        "recovers once; readings 19 and 20 stay quiet; reading 21 crosses again. "
        "Both curves are derived from the recorded station output, not a model."
    )
    fig.savefig(svg, metadata={"Description": caption})
    text = svg.read_text()
    text = re.sub(
        r'width="[^"]+" height="[^"]+"', 'width="31.111cm" height="16cm"', text, count=1
    )
    svg.write_text(text)
    fig.savefig(png, dpi=100)
    print(caption)
    print(f"figure: {svg}")
    print(f"inspection render: {png}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    base, head = [readings(args.run / name) for name in ("baseline.log", "head.log")]
    assert base["readings_bytes"] == head["readings_bytes"]
    plt.style.use("/home/ITER/mcintos/.config/matplotlib/stylelib/data-ink.mplstyle")
    plt.rcParams.update({"svg.fonttype": "none"})
    fig = plt.figure(figsize=(14, 7.2), dpi=100)
    top = fig.add_axes((0.09, 0.58, 0.86, 0.28))
    lower = fig.add_axes((0.09, 0.14, 0.86, 0.29))
    x = list(range(len(head["readings_bytes"])))
    free = [value - head["crossing_bytes"] for value in head["readings_bytes"]]
    (line,) = top.plot(
        x, free, color="#929292", linewidth=2.6, marker="o", markersize=4, zorder=3
    )
    top.plot(
        [-0.5, 21.5], [0, 0], color="#666666", linewidth=1.2, linestyle=":", zorder=1
    )
    top.plot(
        [-0.5, 21.5], [10, 10], color="#666666", linewidth=1.2, linestyle=":", zorder=1
    )
    top.set_ylabel("free space above crossing [B]")
    top.set_ylim(-3, 14)
    top.set_yticks([-1, 5, 11])
    top.tick_params(axis="x", labelbottom=False)
    # The boundary names sit beyond the last reading, clear of the trace.
    top.text(22, 0, "crossing", fontsize=14, va="center", color="#666666")
    top.text(22, 10, "recovery boundary", fontsize=14, va="center", color="#666666")
    (original,) = lower.plot(
        x,
        cumulative(base["states_by_pass"]),
        color="#929292",
        linewidth=2.6,
        drawstyle="steps-post",
        zorder=2,
    )
    (design,) = lower.plot(
        x,
        cumulative(head["states_by_pass"]),
        color="#666666",
        linewidth=3,
        linestyle="--",
        drawstyle="steps-post",
        zorder=3,
    )
    lower.set_ylabel("announcements [count]")
    lower.set_xlabel("station reading [index]")
    lower.set_ylim(-1, 21)
    lower.set_yticks([0, 5, 10, 15, 20])
    for axis in (top, lower):
        axis.set_xlim(-0.5, 26)
        axis.set_xticks([0, 4, 8, 12, 16, 18, 21])
        axis.spines[["top", "right"]].set_visible(False)
        axis.grid(False)
    fig.legend(
        [line, original, design],
        ["free space", "base announcements", "hysteresis announcements"],
        loc="upper center",
        ncol=3,
        frameon=False,
        bbox_to_anchor=(0.5, 0.99),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    save_checked(fig, args.output, args.run / "announcements.png")


if __name__ == "__main__":
    main()
