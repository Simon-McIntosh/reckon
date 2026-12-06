"""Pass this measurement's frozen inputs to the existing worker-trace renderer."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]


def load_renderer():
    """Load the study's existing drawing owner."""
    path = HERE.parent / "work-flows-to-the-lane-s67" / "working-workers.py"
    spec = importlib.util.spec_from_file_location("worker_trace_renderer", path)
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    return renderer


def main(argv: list[str]) -> int:
    report = (
        ROOT
        / "docs/evidence/fragments/work-flows-to-the-lane"
        / "work-flows-to-the-lane-s67-remeasure.census.json"
    )
    start, end = json.loads(report.read_text())["window"]["window"]
    return load_renderer().main(
        [
            argv[0],
            start,
            end,
            str(HERE / "working-workers.svg"),
            "--events",
            str(HERE / "worker-events.json"),
            "--report",
            str(report),
            "--style",
            str(HERE / "data-ink.mplstyle"),
            "--preview",
            argv[1],
        ]
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
