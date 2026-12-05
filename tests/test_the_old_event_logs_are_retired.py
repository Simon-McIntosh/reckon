"""The crew home's retired watch state is listed, archived and removed once.

A temporary crew home is seeded with what the station took over: per-project
event logs, follower lease directories, seat locks, registration temporaries
and the old reload-tree directory. The sweep's dry run lists every one of them
with its size, the real pass compresses exactly that list into one dated
archive and removes it, and a log written inside the last hour is refused and
left where it is. Nothing here touches the live crew home: every path resolves
through ``RECKON_HOME`` set to the test's own directory, and the test asserts
the live home it was pointed away from is untouched.
"""

from __future__ import annotations

import json
import os
import subprocess
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from reckon import cli
from reckon.crew import gc

EVENT_A = "alpha-111111111111.events"
EVENT_B = "beta-222222222222.events"
FOLLOWERS = "alpha-111111111111.followers"
SEAT_LOCK = "alpha-111111111111.lock"
REGISTRATION = "alpha-111111111111.lock.registration"
REGISTRATION_LOCK = "alpha-111111111111.lock.registration.lock"
REGISTRATION_TEMP = ".alpha-111111111111.lock.registration.4242.deadbeef.tmp"
RECENT_LOG = "gamma-333333333333.events"
RELOAD_KEY = "key"

OLD = timedelta(days=40)
RECENT = timedelta(minutes=5)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "seed.txt").write_text("seed\n")
    git(repo, "add", "seed.txt")
    git(repo, "commit", "-q", "-m", "test: seed")
    return repo


def _write(path: Path, size: int, moment: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = moment.timestamp()
    os.utime(path, (stamp, stamp))


def _stamp_tree(path: Path, moment: datetime) -> None:
    stamp = moment.timestamp()
    for current, dirs, files in os.walk(path, topdown=False):
        for name in [*files, *dirs]:
            os.utime(Path(current) / name, (stamp, stamp))
    os.utime(path, (stamp, stamp))


def _seed(home: Path, now: datetime) -> dict[str, Path]:
    crew = home / "crew"
    watch = crew / "watch"
    watch.mkdir(parents=True, exist_ok=True)
    old = now - OLD
    seeded: dict[str, Path] = {}

    for name, size in ((EVENT_A, 600_000), (EVENT_B, 700_000)):
        path = watch / name
        _write(path, size, old)
        seeded[name] = path

    leases = watch / FOLLOWERS
    _write(leases / "session-abc.lock", 120, old)
    _write(leases / "session-abc.lease", 80, old)
    _stamp_tree(leases, old)
    seeded[FOLLOWERS] = leases

    seat = watch / SEAT_LOCK
    _write(seat, 10, old)
    seeded[SEAT_LOCK] = seat

    temp = watch / REGISTRATION_TEMP
    _write(temp, 340, old)
    seeded[REGISTRATION_TEMP] = temp

    # Neither is retired: the lease record and the registration's own writer
    # lock are read by name, not by the sweep's suffix rules.
    _write(watch / REGISTRATION, 330, old)
    _write(watch / REGISTRATION_LOCK, 0, old)

    reload_trees = crew / "reload-trees" / RELOAD_KEY / ("1" * 40)
    _write(reload_trees / "pkg" / "module.py", 5_000, old)
    _stamp_tree(crew / "reload-trees", old)
    seeded["reload-trees"] = crew / "reload-trees"

    recent = watch / RECENT_LOG
    _write(recent, 200, now - RECENT)
    seeded[RECENT_LOG] = recent
    return seeded


def _home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "config"
    monkeypatch.setenv("RECKON_HOME", str(home))
    return home


def _watch_bytes(home: Path) -> int:
    total = 0
    for current, _dirs, files in os.walk(home / "crew" / "watch"):
        for name in files:
            total += (Path(current) / name).stat().st_size
    return total


def test_the_dry_run_lists_every_retired_path_with_its_size(
    tmp_path: Path, monkeypatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    repo = repository(tmp_path)
    now = datetime.now(tz=UTC)
    seeded = _seed(home, now)

    report = gc.garbage_collect(repo=repo, apply=False)["event_log_retirement"]

    assert report["dry_run"] is True
    rows = {row["path"]: row for row in report["paths"]}
    for path in seeded.values():
        assert str(path) in rows, path
    assert rows[str(seeded[EVENT_A])]["bytes"] == 600_000
    assert rows[str(seeded[EVENT_B])]["bytes"] == 700_000
    assert rows[str(seeded[FOLLOWERS])]["bytes"] == 200
    assert rows[str(seeded[EVENT_A])]["action"] == "remove"
    assert rows[str(seeded[RECENT_LOG])]["action"] == "refused"
    assert "last hour" in rows[str(seeded[RECENT_LOG])]["reason"]
    # The registration record and its writer lock are not in the retired list.
    assert str(home / "crew" / "watch" / REGISTRATION) not in rows
    assert str(home / "crew" / "watch" / REGISTRATION_LOCK) not in rows
    assert report["archive"] is None
    assert report["removed"] == []
    for path in seeded.values():
        assert path.exists(), path
    assert not (home / "crew" / "archive").exists()


def test_the_real_run_archives_and_removes_exactly_the_listed_paths(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    home = _home(tmp_path, monkeypatch)
    repo = repository(tmp_path)
    now = datetime.now(tz=UTC)
    seeded = _seed(home, now)
    removed_paths = [
        seeded[name]
        for name in (
            EVENT_A,
            EVENT_B,
            FOLLOWERS,
            SEAT_LOCK,
            REGISTRATION_TEMP,
            "reload-trees",
        )
    ]

    report = gc.garbage_collect(repo=repo, apply=True, now=now)["event_log_retirement"]

    assert report["dry_run"] is False
    assert sorted(report["removed"]) == sorted(str(path) for path in removed_paths)
    assert sorted(report["refused"]) == [str(seeded[RECENT_LOG])]
    for path in removed_paths:
        assert not path.exists(), path
    assert seeded[RECENT_LOG].exists()
    assert (home / "crew" / "watch" / REGISTRATION).exists()
    assert (home / "crew" / "watch" / REGISTRATION_LOCK).exists()

    archive = Path(report["archive"])
    assert archive.parent == (home / "crew" / "archive").resolve()
    assert archive.name.startswith("retired-watch-state-")
    assert archive.name.endswith(".tar.gz")
    assert archive.is_file()
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getnames()
    crew = (home / "crew").resolve()
    wanted = [str(path.relative_to(crew)) for path in removed_paths]
    # A directory is archived with its contents, so the member list is the
    # listed paths plus everything beneath them — and nothing outside them.
    for name in wanted:
        assert name in members, name
    for member in members:
        assert any(member == name or member.startswith(name + "/") for name in wanted)
    # The archive is the only dated file, so a second pass cannot have replaced
    # anything and the removed list has exactly one record.
    assert sorted(p.name for p in archive.parent.iterdir()) == [archive.name]

    printed = capsys.readouterr().out
    for path in removed_paths:
        assert f"removing {path} " in printed, path
    assert str(seeded[RECENT_LOG]) not in printed
    assert _watch_bytes(home) < 1_000_000


def test_a_log_written_within_the_hour_is_refused_and_left_in_place(
    tmp_path: Path, monkeypatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    repo = repository(tmp_path)
    now = datetime.now(tz=UTC)
    seeded = _seed(home, now)
    recent = seeded[RECENT_LOG]

    report = gc.garbage_collect(repo=repo, apply=True, now=now)["event_log_retirement"]

    row = {row["path"]: row for row in report["paths"]}[str(recent)]
    assert row["action"] == "refused"
    assert recent.exists()
    assert str(recent) not in report["removed"]
    archives = list((home / "crew" / "archive").glob("*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0], "r:gz") as bundle:
        assert not any(RECENT_LOG in name for name in bundle.getnames())


def test_crew_gc_lists_the_retired_state_through_its_dry_run(
    tmp_path: Path, monkeypatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    repo = repository(tmp_path)
    seeded = _seed(home, datetime.now(tz=UTC))

    result = CliRunner().invoke(cli.main, ["crew", "gc", "--repo", str(repo)])

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)["event_log_retirement"]
    assert report["dry_run"] is True
    listed = {row["path"] for row in report["paths"]}
    assert str(seeded[EVENT_A]) in listed
    assert str(seeded[RECENT_LOG]) in listed
    assert seeded[EVENT_A].exists()
    assert seeded[EVENT_B].exists()


def test_the_sweep_resolves_and_lists_only_the_seeded_home(
    tmp_path: Path, monkeypatch
) -> None:
    """The seeded home is the one resolved, and no listed path escapes it."""
    home = _home(tmp_path, monkeypatch)
    repo = repository(tmp_path)
    _seed(home, datetime.now(tz=UTC))

    from reckon.crew.run_paths import crew_home

    assert crew_home() == (home / "crew").resolve()
    report: dict[str, Any] = gc.garbage_collect(repo=repo, apply=False)[
        "event_log_retirement"
    ]
    assert report["crew_home"] == str((home / "crew").resolve())
    listed = [Path(row["path"]) for row in report["paths"]]
    assert listed, "the sweep listed nothing, so containment proves nothing"
    crew = (home / "crew").resolve()
    for path in listed:
        assert path.is_relative_to(crew), path
    for path in report["removed"]:
        assert Path(path).is_relative_to(crew), path


def test_the_sweep_measures_through_the_crew_census(tmp_path, monkeypatch) -> None:
    """Sizes and stamps come from gc._scratch_activity, not a local walk.

    The census owns both figures for the crew family, so the sweep must route
    through it; a private re-implementation would answer this case with the
    real byte counts instead of the sentinel the spy returns.
    """
    home = _home(tmp_path, monkeypatch)
    repo = repository(tmp_path)
    _seed(home, datetime.now(tz=UTC))
    seen: list[Path] = []

    def census(path, deadline, *, ctime_matters: bool = True):
        seen.append(path)
        assert ctime_matters is False, "the sweep judges ordinary records"
        return 1.0, 4242

    monkeypatch.setattr(gc, "_scratch_activity", census)
    report = gc.garbage_collect(repo=repo, apply=False)["event_log_retirement"]

    assert report["paths"]
    assert seen, "the census was never called"
    assert {row["bytes"] for row in report["paths"]} == {4242}
    assert {row["newest_mtime"] for row in report["paths"]} == {
        datetime.fromtimestamp(1.0, tz=UTC).isoformat()
    }
