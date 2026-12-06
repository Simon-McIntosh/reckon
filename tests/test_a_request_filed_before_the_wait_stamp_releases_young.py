"""A request filed before waits carried their own start releases with a fresh age.

Release moves a request's arrival stamp past the span it spent waiting on its
upstream, so the order and the stall check count only time it could launch. The
span starts at ``waiting_since``; a request filed before that field existed has
only ``waits_at``, which each move between waiting phases rewrites. Such a
request released with nearly all its upstream wait still counted, so it was
judged stalled on its first launchable pass and ordered above priority
overrides. Its wait now starts no later than its creation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from reckon.crew import queue_order

CREATED = datetime(2026, 11, 30, 3, 55, tzinfo=UTC)
RELEASED = CREATED + timedelta(days=5)


def _record(**fields):
    return {
        "created_at": CREATED.isoformat(),
        "queued_at": CREATED.isoformat(),
        **fields,
    }


def test_an_unstamped_wait_moved_late_starts_at_creation():
    record = _record(waits_at=(RELEASED - timedelta(minutes=2)).isoformat())
    queue_order.exclude_waiting_from_age(record, released_at=RELEASED)
    assert datetime.fromisoformat(record["queued_at"]) == RELEASED


def test_a_stamped_wait_keeps_its_own_start():
    since = CREATED + timedelta(days=4)
    record = _record(
        waiting_since=since.isoformat(),
        waits_at=(RELEASED - timedelta(minutes=2)).isoformat(),
    )
    queue_order.exclude_waiting_from_age(record, released_at=RELEASED)
    assert datetime.fromisoformat(record["queued_at"]) == CREATED + timedelta(days=1)


def test_the_arrival_never_moves_past_the_release():
    record = _record(queued_at=(CREATED + timedelta(hours=1)).isoformat())
    queue_order.exclude_waiting_from_age(record, released_at=RELEASED)
    assert datetime.fromisoformat(record["queued_at"]) == RELEASED


def test_a_record_with_no_stamp_is_left_alone():
    record = {"queued_at": CREATED.isoformat()}
    queue_order.exclude_waiting_from_age(record, released_at=RELEASED)
    assert record["queued_at"] == CREATED.isoformat()
