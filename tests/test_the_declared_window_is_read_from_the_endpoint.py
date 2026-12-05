"""A declared input window is checked against what the lane's endpoint serves.

The pre-dispatch context guard weighs an estimate against a window the
configuration declares. That figure is a claim about the deployment, and when a
lane's serve is changed to a narrower context the claim can keep admitting
several times the tokens any request can carry: the guard then cannot fire,
because every estimate it is given is below the number it is compared with.
Absence of a fit failure is not a window serving.

The endpoints document is the deployment's own publication of what it runs. Its
``max_context`` is read here and weighed beside a declared window, so an
estimate above the serve is refused naming both figures, and a declared window
above the serve is recorded as a disagreement even when the estimate itself
fits inside the serve.

The cases range over the input domain: a lane whose document publishes nothing
reads unknown rather than zero and is not refused for it; a document serving a
different model is not this lane's figure; and a lane that declares no window
at all keeps the endpoint bound rather than becoming unbounded.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from reckon import capability, crew
from reckon.crew import routing

BACKEND = "local"
MODEL = "deepseek-v4.1-flash"
DECLARED_WINDOW_TOKENS = 1_016_576
SERVED_CONTEXT_TOKENS = 262_144
ACCEPTED_WINDOW_TOKENS = 230_144
STANDING_TOKENS = 1_000
OVERSIZED_BYTES = 1_000_000
FITTING_BYTES = 100_000


def _backend_settings(
    *,
    declared: int | None = DECLARED_WINDOW_TOKENS,
    document: str | None = None,
) -> dict[str, Any]:
    settings: dict[str, Any] = {
        "launch": "cli",
        "command": "clive",
        "model": MODEL,
        "effort": "high",
        "sandbox": "worktree-full",
        "local": True,
    }
    if declared is not None:
        settings["usable_input_window"] = declared
    if document is not None:
        settings["endpoints_document"] = document
    return settings


def _document(tmp_path: Path, endpoints: list[dict[str, Any]]) -> str:
    path = tmp_path / "endpoints.json"
    path.write_text(json.dumps({"endpoints": endpoints}), encoding="utf-8")
    return str(path)


def _verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: dict[str, Any],
    file_bytes: int = FITTING_BYTES,
) -> dict[str, Any] | None:
    def standing(*_args: Any, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return STANDING_TOKENS, {"effective_tokens": STANDING_TOKENS}

    monkeypatch.setattr(routing, "_standing_context_input", standing)
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    (repo / "module.py").write_text("x" * file_bytes, encoding="utf-8")
    resolution = crew.DispatchPlan(
        run_id="run",
        backend=BACKEND,
        launch="cli",
        backend_settings=settings,
        node=crew.TaskNode(
            id="node",
            goal="exercise the endpoint window comparison",
            plan="plan-a",
            estimated_hours=2.0,
            write_paths=["module.py"],
        ),
        budget_ceiling="1h",
        validation=crew.NodeValidation(ok=True),
        execution_fit=capability.ExecutionFit(
            role="implement",
            execution_capable=True,
            matched_measure=None,
            override=False,
        ),
    )
    return routing._context_fit_verdict(resolution=resolution, repo=repo)


def test_an_estimate_above_the_served_context_is_refused_naming_both_figures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The declared window admits; the serve does not. The guard must fire."""
    document = _document(
        tmp_path, [{"model_id": MODEL, "max_context": SERVED_CONTEXT_TOKENS}]
    )

    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(document=document),
        file_bytes=OVERSIZED_BYTES,
    )

    assert verdict is not None
    assert verdict["allowed"] is False
    assert verdict["window_source"] == "endpoint served context"
    assert verdict["window_agreement"] == "declared-above-endpoint"
    assert verdict["window_tokens"] == SERVED_CONTEXT_TOKENS
    assert verdict["declared_window_tokens"] == DECLARED_WINDOW_TOKENS
    assert verdict["endpoint_context_tokens"] == SERVED_CONTEXT_TOKENS
    assert str(DECLARED_WINDOW_TOKENS) in verdict["reason"]
    assert str(SERVED_CONTEXT_TOKENS) in verdict["reason"]


def test_the_refusal_names_the_declared_window_above_the_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal sentence a reader sees carries the disagreement."""
    document = _document(
        tmp_path, [{"model_id": MODEL, "max_context": SERVED_CONTEXT_TOKENS}]
    )
    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(document=document),
        file_bytes=OVERSIZED_BYTES,
    )

    refusal = routing._context_refusal(verdict, nested_context=True)

    assert str(DECLARED_WINDOW_TOKENS) in refusal["detail"]
    assert str(SERVED_CONTEXT_TOKENS) in refusal["detail"]
    assert "endpoint" in refusal["detail"]
    assert refusal["window_source"] == "endpoint served context"
    assert refusal["window_agreement"] == "declared-above-endpoint"


def test_a_declared_window_within_the_serve_is_recorded_as_agreement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The accepted figure (the serve less its output reservation) agrees."""
    document = _document(
        tmp_path, [{"model_id": MODEL, "max_context": SERVED_CONTEXT_TOKENS}]
    )

    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(declared=ACCEPTED_WINDOW_TOKENS, document=document),
        file_bytes=FITTING_BYTES,
    )

    assert verdict is not None
    assert verdict["allowed"] is True
    assert verdict["window_source"] == "declared window"
    assert verdict["window_tokens"] == ACCEPTED_WINDOW_TOKENS
    assert verdict["window_agreement"] == "within-endpoint"
    assert verdict["endpoint_context_tokens"] == SERVED_CONTEXT_TOKENS


def test_a_disagreement_is_recorded_even_when_the_node_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale window is reported rather than silently accepted."""
    document = _document(
        tmp_path, [{"model_id": MODEL, "max_context": SERVED_CONTEXT_TOKENS}]
    )

    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(document=document),
        file_bytes=FITTING_BYTES,
    )

    assert verdict is not None
    assert verdict["allowed"] is True
    assert verdict["window_source"] == "endpoint served context"
    assert verdict["window_tokens"] == SERVED_CONTEXT_TOKENS
    assert verdict["window_agreement"] == "declared-above-endpoint"


def test_a_lane_with_no_endpoint_document_keeps_its_declared_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpublished deployment reads unknown, never zero."""
    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(),
        file_bytes=FITTING_BYTES,
    )

    assert verdict is not None
    assert verdict["allowed"] is True
    assert verdict["window_source"] == "declared window"
    assert verdict["window_tokens"] == DECLARED_WINDOW_TOKENS
    assert verdict["window_agreement"] == "unknown"
    assert verdict["endpoint_context_tokens"] is None


def test_an_unreadable_document_reads_unknown_rather_than_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing publication is not evidence the lane cannot serve."""
    missing = tmp_path / "absent.json"

    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(document=str(missing)),
        file_bytes=FITTING_BYTES,
    )

    assert verdict is not None
    assert verdict["allowed"] is True
    assert verdict["window_source"] == "declared window"
    assert verdict["window_agreement"] == "unknown"
    assert "cannot be read" in verdict["endpoint_reading"]["detail"]


def test_a_document_serving_another_model_is_not_this_lanes_figure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lane document may list several models; only this lane's is read."""
    document = _document(
        tmp_path, [{"model_id": "a-different-model", "max_context": 1_000_000}]
    )

    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(document=document),
        file_bytes=FITTING_BYTES,
    )

    assert verdict is not None
    assert verdict["window_agreement"] == "unknown"
    assert verdict["endpoint_context_tokens"] is None
    assert "a-different-model" in verdict["endpoint_reading"]["detail"]


def test_a_document_without_max_context_reads_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry that publishes no context cannot bound the estimate."""
    document = _document(tmp_path, [{"model_id": MODEL}])

    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(document=document),
        file_bytes=FITTING_BYTES,
    )

    assert verdict is not None
    assert verdict["window_agreement"] == "unknown"
    assert verdict["endpoint_context_tokens"] is None
    assert "no max_context" in verdict["endpoint_reading"]["detail"]


def test_a_lane_that_declares_no_window_keeps_the_endpoint_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absence of a declared window is not a licence to exceed the serve."""
    document = _document(
        tmp_path, [{"model_id": MODEL, "max_context": SERVED_CONTEXT_TOKENS}]
    )

    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(declared=None, document=document),
        file_bytes=OVERSIZED_BYTES,
    )

    assert verdict is not None
    assert verdict["allowed"] is False
    assert verdict["window_source"] == "endpoint served context"
    assert verdict["window_agreement"] == "no-declared-window"
    assert verdict["window_tokens"] == SERVED_CONTEXT_TOKENS


def test_a_lane_with_no_window_and_no_document_is_ungated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lane stating no ceiling is unbounded, never refused for it."""
    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(declared=None),
        file_bytes=OVERSIZED_BYTES,
    )

    assert verdict is None


def test_a_backend_naming_no_model_reads_unknown_rather_than_a_neighbours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pooled census would answer with another model's deployment."""
    document = _document(
        tmp_path, [{"model_id": "another-model", "max_context": SERVED_CONTEXT_TOKENS}]
    )
    settings = _backend_settings(document=document)
    settings.pop("model")

    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=settings,
        file_bytes=FITTING_BYTES,
    )

    assert verdict is not None
    assert verdict["window_agreement"] == "unknown"
    assert verdict["endpoint_context_tokens"] is None
    assert "names no model" in verdict["endpoint_reading"]["detail"]


def test_the_window_is_read_through_the_owner_flight_reports_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard shares the endpoint reader; it does not carry a second one."""
    document = _document(tmp_path, [{"model_id": MODEL, "max_context": 99_999}])
    from reckon import flight

    seen: list[dict[str, Any]] = []
    original = flight.endpoints_document_reading

    def spy(backend: dict[str, Any]) -> dict[str, Any]:
        seen.append(dict(backend))
        return original(backend)

    monkeypatch.setattr(flight, "endpoints_document_reading", spy)
    verdict = _verdict(
        tmp_path,
        monkeypatch,
        settings=_backend_settings(document=document),
        file_bytes=FITTING_BYTES,
    )

    assert seen, "the guard read the document without going through the shared reader"
    assert verdict is not None
    assert verdict["endpoint_context_tokens"] == 99_999
