"""A population that timed out is given a wider bound on its own retry.

An arm's bound covers its file count at the recorded seconds per file, read at
the workers it runs with. A delivery imported by most of the suite ran 1,323
files, timed out at the 30-minute floor at 99 per cent, and was retried under
the same floor, because its one slow reading sat among dozens of small
populations and did not move the median. The run's own last population arms now
set the least rate its next bounds use, so the retry is sized from what that
population actually took. A population arm reads its files at eight workers, so
the rate it contributes is eight times its wall clock per file: that is what
one file costs when it is read on its own.
"""

from __future__ import annotations

from reckon.crew import landing_measure


def _record(population_seconds: float, files: int, suite_seconds: float = 10.0):
    return {
        "suite": {
            "base": {"elapsed_seconds": suite_seconds, "file_count": 1},
            "head": {"elapsed_seconds": suite_seconds, "file_count": 1},
        },
        "population": {
            "base": {"elapsed_seconds": population_seconds, "file_count": files},
            "head": {"elapsed_seconds": population_seconds, "file_count": files},
            "candidate_sha": "c" * 40,
        },
    }


def test_the_runs_own_timed_out_population_sets_the_rate() -> None:
    previous = _record(1834.5, 1323)
    rate = landing_measure.sized_rate(0.2, previous)
    assert rate == 1834.5 * landing_measure.POPULATION_WORKERS / 1323
    _workers, bound = landing_measure.arm_size(1800.0, 1323, rate)
    assert bound > 2 * 1800.0, "the retry's bound at least doubles"


def test_an_ordinary_run_keeps_the_project_median() -> None:
    assert landing_measure.sized_rate(0.9, None) == 0.9
    fast = _record(30.0, 300)
    assert landing_measure.sized_rate(0.9, fast) == 0.9


def test_suite_arms_never_size_a_population() -> None:
    # Ten seconds for one suite file is start-up cost, not a per-file rate.
    # The population's 100 s over 1,000 files was read at eight workers, so it
    # costs 0.8 s per file when a file is read on its own.
    previous = _record(100.0, 1000, suite_seconds=10.0)
    assert landing_measure.sized_rate(None, previous) == 0.8


def test_no_reading_at_all_leaves_the_floor() -> None:
    assert landing_measure.sized_rate(None, None) is None
    assert landing_measure.arm_bound(1800.0, 1323, None) == 1800.0


def test_measure_run_sizes_its_bounds_from_the_previous_record(
    tmp_path, monkeypatch
) -> None:
    seen: list[object] = []
    real = landing_measure.sized_rate

    def spy(project_rate, previous):
        seen.append(previous)
        return real(project_rate, previous)

    def stop(*_args, **_kwargs):
        raise RuntimeError("stop once the bounds are sized")

    monkeypatch.setattr(landing_measure, "sized_rate", spy)
    monkeypatch.setattr(landing_measure, "armed_argv", stop)
    previous = _record(1834.5, 1323)
    try:
        landing_measure.measure_run(
            command="pytest -q {node_test_files}",
            tree=tmp_path,
            base_sha="a" * 40,
            head_sha="b" * 40,
            base_tree=tmp_path,
            logs_dir=tmp_path / "logs",
            config={"landing": {}},
            previous=previous,
        )
    except RuntimeError:
        pass
    assert seen == [previous]
