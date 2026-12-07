"""The data an admission pass leaves the service holding, named and sized.

A pass decodes run documents, plan documents and review records, and several
of the stores it fills outlive the pass, so a service that runs for days is
measured by what those stores retain rather than by the largest pass it ever
ran. When a pass ends over its memory bound the row it writes names the
largest of them, each with the bytes it holds, so an overrun can be traced
from the depth of the verdict log alone rather than by attaching to the
process.

The stores are registered here rather than in each owner, because what a
reader needs is one ranking across all of them: five separate figures in five
places do not answer which one set the resident size. Releasing through the
same table is what keeps the report and the remedy agreeing -- a store that is
named but never dropped keeps setting the figure.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from typing import Any

#: How many holdings an over-bound row names, largest first. A row is read to
#: find the holder, and the holder of a multi-gigabyte overrun is at the top.
REPORTED_HOLDINGS = 5

#: How many objects one store's census follows. A pass is bounded in time by
#: its caller, and an over-bound pass has a pass to finish: a store far past
#: this is reported as a floor, which still names and ranks the holder.
CENSUS_OBJECTS = 400_000


def deep_bytes(value: Any, *, max_objects: int = 2_000_000) -> int:
    """Estimate the bytes ``value`` retains, following containers and attributes.

    ``sys.getsizeof`` alone reports the size of a container and none of what it
    points at, so a dict of plan states reads as a few kilobytes however many
    documents it holds. This walks the structure instead, counting each object
    once, and stops at ``max_objects``: the budget bounds the cost of a census
    over a store that has grown beyond any legitimate working set, and the
    figure it yields there is a floor that still ranks the holder correctly.
    """
    total = 0
    seen: set[int] = set()
    stack: list[Any] = [value]
    visited = 0
    scalars = (str, bytes, int, float, complex, bool, type(None))
    while stack:
        item = stack.pop()
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        visited += 1
        if visited > max_objects:
            break
        try:
            total += sys.getsizeof(item)
        except TypeError:  # a proxy that will not report its own size
            continue
        if isinstance(item, scalars):
            continue
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)
        elif hasattr(item, "__dict__"):
            stack.extend(vars(item).values())
        slots = getattr(type(item), "__slots__", ())
        if isinstance(slots, str):
            slots = (slots,)
        for slot in slots:
            try:
                stack.append(getattr(item, slot))
            except AttributeError:
                continue
    return total


class Holding:
    """One store a pass can leave holding data.

    ``probe`` answers the bytes it holds; ``release`` drops them and is absent
    for a store that cannot be dropped safely, which is then reported and left
    alone.
    """

    __slots__ = ("name", "probe", "release")

    def __init__(
        self,
        name: str,
        probe: Callable[[], Any],
        release: Callable[[], None] | None,
    ) -> None:
        self.name = name
        self.probe = probe
        self.release = release

    def bytes(self) -> int:
        return int(self.probe() or 0)


def holdings() -> list[Holding]:
    """Every store a pass can leave holding data, in report order.

    The owners are imported here rather than at module load, so this module
    imports cleanly on its own and a store whose module is not loaded is never
    paid for.
    """
    from reckon import file_memo
    from reckon.crew import plan_review, section_obligations

    return [
        Holding("plan reads", _plan_reads_bytes, section_obligations.clear_plan_reads),
        Holding("parse memo", _file_memo_bytes, file_memo.clear),
        Holding("plan listings", _plan_review_bytes, plan_review.clear_plan_caches),
    ]


def _plan_reads_bytes() -> int:
    from reckon.crew import section_obligations

    return deep_bytes(
        section_obligations.plan_reads_snapshot(), max_objects=CENSUS_OBJECTS
    )


def _file_memo_bytes() -> int:
    from reckon import file_memo

    return deep_bytes(file_memo.memo_snapshot(), max_objects=CENSUS_OBJECTS)


def _plan_review_bytes() -> int:
    from reckon.crew import plan_review

    return deep_bytes(plan_review.plan_cache_snapshot(), max_objects=CENSUS_OBJECTS)


def total_bytes() -> int:
    """What every registered store holds together, in bytes."""
    return sum(holding.bytes() for holding in holdings())


def largest_holdings(limit: int = REPORTED_HOLDINGS) -> list[dict[str, Any]]:
    """The largest stores still holding data, largest first.

    A store that holds nothing is left out: a report naming every empty store
    would bury the one line that matters, and a store holding nothing cannot be
    the holder of an overrun.
    """
    measured = [
        {"name": holding.name, "bytes": holding.bytes()} for holding in holdings()
    ]
    measured = [row for row in measured if int(row["bytes"]) > 0]
    measured.sort(key=lambda row: -int(row["bytes"]))
    return measured[: max(0, int(limit))]


def release_all(holding_names: Iterable[str] | None = None) -> dict[str, Any]:
    """Drop what each registered store holds and report what came of it.

    ``holding_names`` names the stores to drop; omitting it drops every store
    that offers a release. Each figure is taken before its drop, so the report
    says what the store held rather than the zero it holds afterwards. A store
    whose release raises is recorded as a failure rather than stopping the
    others: the remaining stores are the ones a later reading will be set by,
    and a release that could not run is exactly what a reader of the row needs
    to see when the figure does not come down.
    """
    wanted = None if holding_names is None else set(holding_names)
    dropped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for holding in holdings():
        if wanted is not None and holding.name not in wanted:
            continue
        if holding.release is None:
            continue
        held = holding.bytes()
        try:
            holding.release()
        except Exception as exc:  # noqa: BLE001 - one store must not stop the rest
            failed.append(
                {
                    "name": holding.name,
                    "bytes": held,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        dropped.append({"name": holding.name, "bytes": held})
    return {"dropped": dropped, "failed": failed}
