"""Read the log a follower or producer writes its reload decisions to.

A reload decision is kept off the pane's stream, which carries only the rows a
session must act on, so a case that proves one was made reads it where it is
written: the project's own reload log file.
"""

from __future__ import annotations

import time

from reckon.crew.follower_reload import follower_reload_log_path


def read_reload_log_until(
    project: str,
    marker: str,
    *,
    timeout: float,
    poll: float = 0.05,
    subject: str = "follower",
) -> str:
    """Return the reload log's text once it carries ``marker``.

    Waiting for ``marker`` is what this helper does, so a case asserts on the
    decision's own wording rather than on the marker again.
    """
    path = follower_reload_log_path(project)
    deadline = time.monotonic() + timeout
    while True:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        if marker in text:
            return text
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"the {subject} never logged a line with {marker!r}: {text!r}"
            )
        time.sleep(poll)
