"""A figure review runs only on an unmetered lane that declares image input.

A review whose profile requires a modality draws only from lanes that declare
that modality and that the meteredness reader reports as unmetered. A metered
lane that declares image input therefore never becomes a figure-review
candidate, even when it is the owning run's backend. A review that requires
nothing is unchanged.
"""

from __future__ import annotations

from reckon.crew import recovery

UNMETERED_IMAGE_BACKEND = "clive"
METERED_IMAGE_BACKEND = "codex"
LOCAL_BACKEND = "local-flash"


def _backend(command, modalities=None):
    settings = {
        "launch": "cli",
        "command": command,
        "model": "some-model",
        "effort": "high",
        "sandbox": "worktree-full",
        "session_reuse": True,
        "time_budget": "25m",
    }
    if modalities is not None:
        settings["input_modalities"] = modalities
    return settings


CONFIG = {
    "default_backend": LOCAL_BACKEND,
    "local_backend": LOCAL_BACKEND,
    "backends": {
        LOCAL_BACKEND: _backend("local-cli"),
        UNMETERED_IMAGE_BACKEND: _backend("clive-cli", ["text", "image"]),
        METERED_IMAGE_BACKEND: _backend("codex", ["text", "image"]),
    },
    "roles": {"implement": {}, "review": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
    recovery.REVIEW_EXCLUDED_BACKENDS_KEY: [METERED_IMAGE_BACKEND],
}

CONFIG_NOTHING_EXCLUDED = {
    **CONFIG,
    recovery.REVIEW_EXCLUDED_BACKENDS_KEY: [],
}

CONFIG_ONLY_METERED_IMAGE = {
    **CONFIG,
    "backends": {
        LOCAL_BACKEND: _backend("local-cli"),
        METERED_IMAGE_BACKEND: _backend("codex", ["text", "image"]),
    },
    recovery.REVIEW_EXCLUDED_BACKENDS_KEY: [],
}


def test_a_figure_review_takes_the_unmetered_image_lane_not_the_metered_one():
    candidates = recovery._review_lane_candidates(CONFIG, profile="figure")
    assert candidates == [UNMETERED_IMAGE_BACKEND]


def test_the_metered_image_lane_is_not_a_figure_candidate_even_unexcluded():
    candidates = recovery._review_lane_candidates(
        CONFIG_NOTHING_EXCLUDED, profile="figure"
    )
    assert candidates == [UNMETERED_IMAGE_BACKEND]


def test_the_metered_owning_lane_does_not_lead_a_figure_review():
    candidates = recovery._review_lane_candidates(
        CONFIG, owning_backend=METERED_IMAGE_BACKEND, profile="figure"
    )
    assert candidates == [UNMETERED_IMAGE_BACKEND]


def test_the_unmetered_image_lane_leads_when_it_owns_the_run():
    candidates = recovery._review_lane_candidates(
        CONFIG, owning_backend=UNMETERED_IMAGE_BACKEND, profile="figure"
    )
    assert candidates == [UNMETERED_IMAGE_BACKEND]


def test_a_text_review_is_unchanged_by_the_unmetered_rule():
    for profile in (None, "text"):
        assert recovery._review_lane_candidates(CONFIG, profile=profile) == [
            LOCAL_BACKEND,
            UNMETERED_IMAGE_BACKEND,
        ]
        assert recovery._review_lane_candidates(
            CONFIG_NOTHING_EXCLUDED, profile=profile
        ) == [LOCAL_BACKEND, UNMETERED_IMAGE_BACKEND, METERED_IMAGE_BACKEND]


def test_a_figure_review_with_only_a_metered_image_lane_gets_no_lane():
    assert (
        recovery._review_lane_candidates(CONFIG_ONLY_METERED_IMAGE, profile="figure")
        == []
    )
    reason = recovery._no_lane_reason(
        "r-test", CONFIG_ONLY_METERED_IMAGE, kind="review", profile="figure"
    )
    assert "unmetered" in reason
    assert "image" in reason


def test_a_text_review_gets_a_lane_where_a_figure_review_gets_none():
    assert recovery._review_lane_candidates(
        CONFIG_ONLY_METERED_IMAGE, profile="text"
    ) == [LOCAL_BACKEND, METERED_IMAGE_BACKEND]
    assert (
        recovery._review_lane_candidates(CONFIG_ONLY_METERED_IMAGE, profile="figure")
        == []
    )
