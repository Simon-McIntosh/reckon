"""The picker reads each lane from that lane's own facts.

A metered lane whose account probe is fresh has answered and is unspent, so it
is offered with the allowance the window it reports grants it, whether or not a
run of this project has used it before. A local wrapper built on another lane's
CLI draws on its own served model, so that lane's reservation travels beside it
as evidence rather than removing it; with the local lane still offered, a held
pick continues on it and the lane's own admission queues the node.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import dispatch_plan
from reckon.crew.picker import snapshot
from tests.test_picker_in_dispatch import repo as _pick_repo  # noqa: F401
from tests.test_picker_reserved_lanes import HARDEST, ROUTINE, _request

CONFIG = {
    "default_backend": "codex",
    "budget": {"pace_multiple": 1.1},
    "local_backend": "clive",
    "roles": {"implement": {}, "review": {}},
    "picker_reserved_lanes": {
        "claude": {
            "floor": {
                "reasoning": "deep",
                "verification": "strict",
                "risk": ["elevated", "critical"],
            },
            "or_after_attempts": 2,
            "window_ceiling": 0.6,
        }
    },
    "backends": {
        "clive": {
            "launch": "cli",
            "command": "clive",
            "model": "local-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "time_budget": "45m",
        },
        "codex": {
            "launch": "cli",
            "command": "codex",
            "model": "astra",
            "effort": "high",
            "budget_group": "codex-sub",
            "sandbox": "worktree-full",
            "time_budget": "45m",
        },
        "claude-opus": {
            "launch": "cli",
            "command": "claude",
            "model": "opus",
            "effort": "high",
            "budget_group": "claude",
            "sandbox": "worktree-full",
            "time_budget": "45m",
        },
    },
    "fences": {"time_budget": "45m", "needs_help_after_failures": 2},
}


def _paid_lanes_document(path: Path, *, observed_at: datetime) -> None:
    """Account probes fresh on five-hour windows nothing has spent.

    Codex is the untouched lane this node is about. The Claude account is read
    fresh and well under its ceiling so the reservation's own tier term is what
    withholds it from a routine node, rather than an absent reading.
    """

    def window() -> dict:
        return {
            "period": "five_hour",
            "state": "observed",
            "utilisation": 0.0,
            "resets_at": (observed_at + timedelta(hours=4)).isoformat(),
            "source": "account-surface",
            "observed_at": observed_at.isoformat(),
            "age_seconds": 1.0,
            "stale": False,
        }

    path.write_text(
        json.dumps(
            {
                "accounts": {
                    name: {
                        "account": name,
                        "state": "observed",
                        "source": "account-surface",
                        "observed_at": observed_at.isoformat(),
                        "windows": {"five_hour": window()},
                    }
                    for name in ("codex", "claude-opus")
                }
            }
        ),
        encoding="utf-8",
    )


def _lane_document(path: Path) -> None:
    """A local lane the router admits no worker to."""
    path.write_text(
        json.dumps(
            {
                "headroom": 0,
                "admission": {
                    "worker_slots": 0,
                    "new_session_worker_slots": 0,
                    "sessions": {"session": {"worker_slots": 0}},
                    "observed_seconds": 900,
                    "verdict": "full",
                },
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def repo(_pick_repo: Path) -> Path:  # noqa: F811
    """The planning repository the picker is asked about."""
    return _pick_repo


@pytest.fixture
def lanes(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The composed budget view and config the picker is asked to weigh.

    Fleet reads are frozen except the lane document, which the candidate scan
    reads for itself: the local lane's zero slots are the fact this test pins.
    """
    lane_path = tmp_path / "lane.json"
    _lane_document(lane_path)
    paid_path = tmp_path / "paid-lanes.json"
    observed = datetime.now(UTC)
    _paid_lanes_document(paid_path, observed_at=observed)

    monkeypatch.setenv("RECKON_PAID_LANES_DOCUMENT", str(paid_path))
    monkeypatch.setenv("RECKON_LOCAL_LANE_DOCUMENT", str(lane_path))
    monkeypatch.setattr(snapshot.routing, "shared_verdict_inputs", lambda *a: {})
    monkeypatch.setattr(
        snapshot.routing,
        "_context_fit_verdict",
        lambda **k: {"allowed": True, "window_tokens": 100000},
    )
    monkeypatch.setattr(
        snapshot.routing, "_competence_verdict", lambda **k: {"allowed": True}
    )
    monkeypatch.setattr(
        snapshot, "_dispatch_lane_gate", lambda backend: {"state": "open"}
    )
    monkeypatch.setattr(
        snapshot.resumption,
        "probe_lane_availability",
        lambda *a, **k: pytest.fail("a cached pick must not probe a lane"),
    )
    config = copy.deepcopy(CONFIG)
    config["backends"]["clive"]["lane_document"] = str(lane_path)
    view = snapshot._compose_budget_report(
        "example",
        config,
        repo,
        [],
        observed,
        cached_only=True,
        session="session",
    )
    return config, view


def _candidates(config, view, repo: Path, *, capability=ROUTINE):
    return snapshot.candidates(
        _request(capability=capability),
        config,
        repo,
        records=[],
        verdict_inputs={},
        budget_snapshot=view,
        cached_only=True,
    )


def _by_backend(options):
    return {candidate.backend: candidate for candidate in options}


def test_a_fresh_codex_probe_is_offered_with_the_allowance_its_window_grants(
    lanes, repo: Path
):
    """An unspent metered account is available, not unknown, and carries its
    own allowance: the window's elapsed share, which nothing has spent."""
    config, view = lanes
    options = _candidates(config, view, repo)
    candidates = _by_backend(options)

    codex = candidates["codex"]
    assert codex.reasons == []
    assert codex.availability == "served"
    assert codex.utilisation_pct == pytest.approx(0.0)
    assert codex.pace_allowance is not None
    assert codex.pace_allowance > 0.0


def test_the_local_lane_is_offered_on_its_own_account_and_queues_a_hold(
    lanes, repo: Path
):
    """The local wrapper is not removed for the Claude lane's reservation, even
    with no free slot, so a held pick continues on it."""
    config, view = lanes
    options = _candidates(config, view, repo)
    candidates = _by_backend(options)

    local = candidates["clive"]
    offered = [candidate.backend for candidate in options if not candidate.reasons]
    assert "clive" in offered
    assert local.worker_slots == 0
    assert local.reservation is not None
    assert local.reservation["family"] == "claude"
    assert not any(reason.startswith("reserved-lane:") for reason in local.reasons)
    assert any(reason.startswith("reserved-lane:") for reason in local.preferences)

    # The Claude lane itself is still withheld from a routine node, for its own
    # policy's tier term.
    claude = candidates["claude-opus"]
    assert any(
        reason.startswith("reserved-lane:") and "hardest tier" in reason
        for reason in claude.reasons
    )

    held = {
        "action": "hold",
        "backend": None,
        "offered": [
            candidate.as_dict() | {"reason": "eligible"}
            for candidate in options
            if not candidate.reasons
        ],
        "excluded": [candidate.as_dict() for candidate in options if candidate.reasons],
    }
    continued, picker_hold = dispatch_plan.continue_hold_on_its_offered_local_lane(
        picker_selection=held, config=config, route="picker"
    )

    assert picker_hold is not None
    assert continued["action"] == "route"
    assert continued["backend"] == "clive"
    assert continued["local"] is True


def test_a_hard_node_still_reaches_the_reserved_claude_lane(lanes, repo: Path):
    """The reservation keeps its own lane offered to the tier it names."""
    config, view = lanes
    options = _candidates(config, view, repo, capability=HARDEST)
    claude = _by_backend(options)["claude-opus"]
    assert not any(reason.startswith("reserved-lane:") for reason in claude.reasons), (
        claude.reasons
    )
