"""The paid-lanes pass runs with the tools its lanes need.

A unit the manager starts inherits none of the installing shell's environment,
so a probe that launches a backend's tool by name cannot find it unless the
unit carries the invoking user's tool path. And when a probe fails because its
tool could not be launched at all, nothing was measured: waiting out the
staleness horizon would leave a repaired environment showing unknown for up to
an hour.

Every case here is driven from a recorded answer or a temporary ``PATH``; no
test launches a provider.
"""

from __future__ import annotations

import os
import shlex
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon import _backends
from reckon.crew import paid_lanes

NOW = datetime(2026, 11, 30, 13, 30, tzinfo=UTC)

CODEX_BACKENDS = {
    "codex": {
        "name": "codex",
        "launch": "cli",
        "command": "codex",
        "budget_check": True,
        "budget_group": "codex-sub",
    },
}


def _stub_tool(directory: Path, name: str) -> Path:
    """A stub executable, because the subject is where the unit looks, not it."""
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / name
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    return stub


def _unit_path(unit: str) -> str | None:
    """The PATH the unit's own ``Environment=`` line sets, or ``None``."""
    for line in unit.splitlines():
        if not line.startswith("Environment="):
            continue
        (entry,) = shlex.split(line[len("Environment=") :])
        name, _, value = entry.partition("=")
        if name == paid_lanes.PATH_ENV:
            return value
    return None


def _install(tmp_path: Path) -> Path:
    """Install the publishing unit into a temporary user-unit directory."""
    calls: list[list[str]] = []
    result = paid_lanes.install_timer(
        executable=sys.executable,
        directory=tmp_path / "units",
        run=lambda args: calls.append(list(args)),
    )
    return Path(result["service"])


def test_the_generated_unit_carries_the_invoking_tool_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unit names the path the installing shell had, so a probe can launch."""
    bin_dir = tmp_path / "bin"
    _stub_tool(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin:/bin")
    monkeypatch.delenv(paid_lanes.RECKON_HOME_ENV, raising=False)

    unit = _install(tmp_path).read_text()

    assert _unit_path(unit) == f"{bin_dir}{os.pathsep}/usr/bin:/bin"


def test_the_unit_path_resolves_the_probe_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorded path finds the stub, rather than merely containing its text."""
    bin_dir = tmp_path / "bin"
    stub = _stub_tool(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin:/bin")
    monkeypatch.delenv(paid_lanes.RECKON_HOME_ENV, raising=False)

    recorded = _unit_path(_install(tmp_path).read_text())

    assert recorded is not None
    assert shutil.which("codex", path=recorded) == str(stub)


def test_an_explicit_environment_keeps_its_own_path(tmp_path: Path) -> None:
    """A caller that names a path is not overruled by the installing shell's."""
    unit = paid_lanes.render_service_unit(
        executable=sys.executable,
        root=tmp_path,
        environment={"PATH": "/opt/tools/bin:/usr/bin"},
    )

    assert _unit_path(unit) == "/opt/tools/bin:/usr/bin"


# ── A launch failure is retried on the next run ─────────────────────────────


def _prior_document(*, attempted_at: datetime, failure: str) -> dict:
    """A published document whose codex account probe last failed."""
    return {
        "accounts": {
            "codex": {
                "probe": {
                    "attempted_at": attempted_at.isoformat(),
                    "failure": failure,
                },
            }
        }
    }


def _publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, failure: str):
    """Publish with the probe replaced by a recorder, so nothing is launched."""
    reached: list[str] = []

    def _record(**kwargs):
        reached.append(kwargs["backend_name"])
        return _backends.unknown_budget("recorder: no request was made")

    monkeypatch.setattr(_backends, "probe_budget", _record)

    path = tmp_path / "paid-lanes.json"
    paid_lanes.write_document_atomically(
        _prior_document(attempted_at=NOW - timedelta(minutes=2), failure=failure),
        path,
    )
    document = paid_lanes.publish_document(
        {"backends": CODEX_BACKENDS},
        {},
        path=path,
        moment=NOW,
        local_lane={"state": "unknown"},
    )
    return reached, document


def test_a_probe_that_failed_to_launch_is_attempted_on_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two minutes is inside the guard, but a launch failure names no reading:
    the tool was never started, so the next pass tries again."""
    failure = (
        "account-limit read failed to run — "
        "[Errno 2] No such file or directory: 'codex'"
    )

    reached, _document = _publish(tmp_path, monkeypatch, failure=failure)

    assert reached == ["codex"]


def test_a_probe_that_measured_nothing_for_another_reason_waits_out_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard still bounds an account read that ran and gave no figure."""
    failure = "account-limit read returned no answer within 20s"

    reached, document = _publish(tmp_path, monkeypatch, failure=failure)

    assert reached == []
    assert (
        document["accounts"]["codex"]["probe"]["attempted_at"]
        == (NOW - timedelta(minutes=2)).isoformat()
    )


def test_the_classifier_reads_the_shape_the_probe_writes(monkeypatch) -> None:
    """The recorded reason is the probe funnel's own, not a literal the test picked.

    A process that never started surfaces from the funnel as a ``FileNotFoundError``
    folded into its detail string; that string is what the publisher later
    classifies, so the tie between the two is asserted where the funnel produces it.
    """

    def _cannot_launch(probe) -> None:
        raise FileNotFoundError(2, "No such file or directory", "codex")

    monkeypatch.setattr(_backends, "run_probe", _cannot_launch)

    block = _backends.probe_budget(
        backend_name="codex", backend=CODEX_BACKENDS["codex"]
    )

    assert block["headroom"] == "unknown"
    assert paid_lanes.probe_failed_to_launch(block["detail"])
    assert "codex" in block["detail"]
