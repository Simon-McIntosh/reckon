"""Draw the gate a delivered-but-blocked run passes to be reviewed.

Every label is emitted as a glyph outline rather than a ``<text>`` element, so
the diagram reads the same under a rasteriser that carries no fonts. The figure
is one 1400x660 canvas, drawn from the element lists below.
"""

from __future__ import annotations

import sys
from pathlib import Path

from matplotlib.font_manager import FontProperties
from matplotlib.path import Path as MplPath
from matplotlib.textpath import TextPath

WIDTH = 1400
HEIGHT = 660
INK = "#222222"
FAINT = "#929292"
EDGE = "#6b6b6b"
GREEN = "#2e8b57"
FONT = FontProperties(family="DejaVu Sans")

# (x, y, width, height, stroke, stroke_width)
BOXES = [
    (60, 50, 540, 104, INK, 1.6),
    (700, 50, 640, 104, FAINT, 1.4),
    (60, 210, 540, 104, INK, 1.6),
    (700, 210, 640, 104, FAINT, 1.4),
    (60, 370, 540, 104, INK, 1.6),
    (700, 370, 640, 104, FAINT, 1.4),
    (700, 506, 640, 120, GREEN, 2.0),
]

# (x1, y1, x2, y2, stroke, marker)
LINES = [
    (600, 102, 694, 102, FAINT, "g"),
    (600, 262, 694, 262, FAINT, "g"),
    (600, 422, 694, 422, FAINT, "g"),
    (330, 154, 330, 204, INK, "h"),
    (330, 314, 330, 364, INK, "h"),
]

# The final elbow from the third gate to the composed box.
ELBOW = "M330,474 L330,560 L694,560"

# (x, baseline y, font size, fill, text)
LABELS = [
    (90, 95, 24, INK, "the run's reading is blocked"),
    (90, 130, 21, INK, "(not scoring, not promotable)"),
    (345, 188, 19, EDGE, "yes"),
    (660, 92, 19, EDGE, "no"),
    (730, 95, 21, EDGE, "another reading decides: this gate is not reached"),
    (90, 255, 24, INK, "its manifest names commits it delivered"),
    (90, 290, 21, INK, "(or commits past its base)"),
    (345, 348, 19, EDGE, "yes"),
    (660, 252, 19, EDGE, "no"),
    (730, 255, 21, EDGE, "a lane refusal or an empty delivery holds no head"),
    (730, 285, 21, EDGE, "to read"),
    (90, 415, 24, INK, "its delivery was recorded"),
    (90, 450, 21, INK, "(the receipt the census and the pane key on)"),
    (660, 412, 19, EDGE, "no"),
    (730, 408, 21, EDGE, "stopped mid-work to ask for help: the run waits"),
    (730, 438, 21, EDGE, "on its coordinator, and a review would read a"),
    (730, 468, 21, EDGE, "head the resume is about to move"),
    (345, 540, 19, EDGE, "yes"),
    (730, 540, 21, GREEN, "a review is composed"),
    (730, 572, 21, INK, "by the admission pass, crew review --run,"),
    (730, 604, 21, INK, "or the sweep's own request"),
]


def path_data(text: str, size: float) -> str:
    """The glyph outlines of one label, baseline at the origin."""
    path = TextPath((0, 0), text, size=size, prop=FONT)
    codes = MplPath.MOVETO, MplPath.LINETO, MplPath.CURVE3, MplPath.CURVE4, MplPath.CLOSEPOLY
    move, line, quad, cubic, close = codes
    parts: list[str] = []
    index = 0
    while index < len(path.codes):
        code = path.codes[index]
        x, y = path.vertices[index]
        if code == move:
            parts.append(f"M{x:.2f},{y:.2f}")
        elif code == line:
            parts.append(f"L{x:.2f},{y:.2f}")
        elif code == quad:
            x1, y1 = path.vertices[index + 1]
            parts.append(f"Q{x:.2f},{y:.2f} {x1:.2f},{y1:.2f}")
            index += 1
        elif code == cubic:
            x1, y1 = path.vertices[index + 1]
            x2, y2 = path.vertices[index + 2]
            parts.append(
                f"C{x:.2f},{y:.2f} {x1:.2f},{y1:.2f} {x2:.2f},{y2:.2f}"
            )
            index += 2
        elif code == close:
            parts.append("Z")
        index += 1
    return " ".join(parts)


def render() -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" '
            f'height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}" role="img" '
            'aria-labelledby="t">'
        ),
        '  <title id="t">Which blocked readings a review is composed for</title>',
        "  <defs>",
        '    <marker id="h" markerWidth="10" markerHeight="10" refX="8" refY="5" '
        'orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#222222"/></marker>',
        '    <marker id="g" markerWidth="10" markerHeight="10" refX="8" refY="5" '
        'orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#929292"/></marker>',
        "  </defs>",
    ]
    for x, y, width, height, stroke, stroke_width in BOXES:
        lines.append(
            f'  <rect x="{x}" y="{y}" width="{width}" height="{height}" rx="6" '
            f'fill="none" stroke="{stroke}" stroke-width="{stroke_width}"/>'
        )
    for x1, y1, x2, y2, stroke, marker in LINES:
        lines.append(
            f'  <line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{stroke}" '
            f'stroke-width="1.6" fill="none" marker-end="url(#{marker})"/>'
        )
    lines.append(
        f'  <path d="{ELBOW}" stroke="{INK}" stroke-width="1.6" fill="none" '
        'marker-end="url(#h)"/>'
    )
    for x, y, size, fill, text in LABELS:
        data = path_data(text, size)
        lines.append(
            f'  <path transform="translate({x} {y}) scale(1 -1)" d="{data}" '
            f'fill="{fill}"/>'
        )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    target = (
        Path(arguments[0])
        if arguments
        else Path(__file__).with_name("blocked_reading_review_gate.svg")
    )
    target.write_text(render(), encoding="utf-8")
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())