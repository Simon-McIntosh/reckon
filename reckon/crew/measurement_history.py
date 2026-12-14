"""The per-file rate a project's landings leave for later bound sizing.

A landing sizes each bound above its floor from how long this project's
populations actually take to read. That history used to be the measurement
record of the project's live runs alone, so it vanished with the run: the first
landing after a project's measured runs had landed read no rate at all, priced
every population arm at zero and submitted it under the floor, where the
scheduler cancelled it two thirds of the way through.

What a landing measured is therefore kept here, keyed by project, so it
outlives the run that measured it. A record is the population arms one
measurement read, in the same shape the bound sizer already reads, so a
project's median seconds per file is unchanged in meaning — only its lifetime.

The store is best effort: a record that cannot be written leaves the landing
that was already measured alone. It is a hint for the next bound, never a
gate on this one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon.crew.runs import crew_home

#: How many measurements one project's record keeps. A median over the recent
#: habits of a project is what a bound wants; an unbounded file would carry
#: every landing the project ever ran, and the reads cost storage each time.
HISTORY_KEEP = 60


def _slug(project: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", project).strip("-") or "project"


def history_path(project: str) -> Path:
    """The file one project's recorded population rates live in."""
    return crew_home() / "measurement-history" / f"{_slug(project)}.json"


def stored(project: str) -> list[dict[str, Any]]:
    """The measurements earlier landings of this project left behind.

    Each record is shaped as a measurement, carrying the population arms it
    read, so the same rate reader prices this project's next bound from it.
    An unreadable or absent file is a project with no history, which is what
    the floor is for.
    """
    if not project:
        return []
    try:
        payload = json.loads(history_path(project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, Mapping):
        return []
    records = payload.get("measurements")
    if not isinstance(records, list):
        return []
    return [dict(record) for record in records if isinstance(record, Mapping)]


def record(measured: Mapping[str, Any], project: str = "") -> bool:
    """Keep the population arms one measurement read for this project.

    Only a measurement that carries a population arm with an elapsed time and a
    file count says anything about a rate; every other record is left out, so a
    suite-only or unreadable measurement contributes no fabricated zero. The
    returned flag says whether a record was added, for a caller that wants to
    know rather than for the landing to act on.
    """
    name = str(project or measured.get("project") or "")
    if not name:
        return False
    population = measured.get("population")
    if not isinstance(population, Mapping):
        return False
    arms = {
        section: dict(arm)
        for section, arm in population.items()
        if isinstance(arm, Mapping) and _carries_a_rate(arm)
    }
    if not arms:
        return False
    records = stored(name)
    records.append(
        {
            "project": name,
            "recorded_at": datetime.now(tz=UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "population": arms,
        }
    )
    payload = {"project": name, "measurements": records[-HISTORY_KEEP:]}
    path = history_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch = path.with_name(f".{path.name}.{datetime.now(tz=UTC).timestamp()}")
        scratch.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        scratch.replace(path)
    except OSError:
        return False
    return True


def _carries_a_rate(arm: Mapping[str, Any]) -> bool:
    """Whether one arm recorded the elapsed time and file count a rate needs."""
    elapsed = arm.get("elapsed_seconds")
    count = arm.get("file_count")
    if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)):
        return False
    if isinstance(count, bool) or not isinstance(count, (int, float)) or count <= 0:
        return False
    return elapsed > 0


def rates(records: Iterable[Mapping[str, Any]]) -> list[float]:
    """Every seconds-per-file reading a set of records carries, for a reader."""
    from reckon.crew.landing_measure import seconds_per_file

    values: list[float] = []
    for record in records:
        if isinstance(record, Mapping):
            values.extend(seconds_per_file(record))
    return values
