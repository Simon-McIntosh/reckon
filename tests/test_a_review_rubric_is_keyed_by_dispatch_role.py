"""A run review's rubric is keyed by the role the run was dispatched with.

An investigation and an implementation are weighed by their own rubric: the
investigation under the claims rubric, because it leaves no diff and runs no
suite, and the implementation under the landed-node dimensions. Every run
already carries its dispatch role, so keying on it needs nothing new declared.
This module holds the mapping and the resolver the composed brief reads, and
the default that keeps a role with no entry measured on the landed rubric.
"""

from __future__ import annotations

from reckon.crew import recovery
from reckon.crew import review as review_module


def test_an_investigation_is_scored_under_the_claims_rubric() -> None:
    assert (
        review_module.review_rubric_for_role("investigate")
        == review_module.CLAIMS_RUBRIC
    )


def test_a_landed_role_is_scored_on_the_landed_rubric() -> None:
    assert (
        review_module.review_rubric_for_role("implement")
        == review_module.LANDED_REVIEW_RUBRIC
    )
    assert (
        review_module.review_rubric_for_role("test")
        == review_module.LANDED_REVIEW_RUBRIC
    )


def test_a_role_with_no_entry_falls_to_the_landed_rubric() -> None:
    assert (
        review_module.review_rubric_for_role("unlisted-role")
        == review_module.LANDED_REVIEW_RUBRIC
    )


def test_the_brief_resolver_reads_the_role_not_a_second_predicate() -> None:
    investigation = {
        "role": "investigate",
        "node": {"id": "health-scan", "plan": "fixture", "section": "s2"},
    }
    implementation = {
        "role": "implement",
        "node": {"id": "landed-node", "plan": "fixture", "section": "s2"},
    }

    assert (
        recovery._run_review_rubric(investigation)
        == review_module.CLAIMS_RUBRIC
    )
    assert (
        recovery._run_review_rubric(implementation)
        == review_module.LANDED_REVIEW_RUBRIC
    )
