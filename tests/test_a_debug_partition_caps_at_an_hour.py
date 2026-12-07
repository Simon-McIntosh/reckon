"""A measure bound past an hour never goes to a debug partition.

Every ``*_debug`` partition on the cluster ends a job at one hour, and the
scheduler never starts a submission asking for more: it pends with
``PartitionTimeLimit``. A project declaring ``sun_debug`` as its measure
partition had its population arms submitted there with a 1h40m limit, and the
landing waited on jobs that could never run. A debug partition the shipped
table does not name now carries the one-hour maximum, so a longer bound moves
to the long partition.
"""

from __future__ import annotations

import pytest

from reckon.crew import landing_measure


@pytest.mark.parametrize("partition", ["sun_debug", "vega_debug", "rigel_debug"])
def test_an_unlisted_debug_partition_admits_one_hour(partition: str) -> None:
    assert landing_measure.partition_max_seconds(partition) == 3600.0


def test_a_bound_past_an_hour_leaves_a_debug_partition() -> None:
    bound = 100 * 60.0

    assert landing_measure.partition_for_bound("sun_debug", "rigel", bound) == "rigel"
    assert (
        landing_measure.partition_for_bound("sun_debug", "rigel", 50 * 60.0)
        == "sun_debug"
    )


def test_a_declared_maximum_still_wins_over_the_debug_rule() -> None:
    config = {"landing": {"partition_max_seconds": {"sun_debug": "2h"}}}

    assert landing_measure.partition_max_seconds("sun_debug", config) == 7200.0


def test_a_partition_nobody_names_stays_unbounded() -> None:
    assert landing_measure.partition_max_seconds("some_partition") is None
