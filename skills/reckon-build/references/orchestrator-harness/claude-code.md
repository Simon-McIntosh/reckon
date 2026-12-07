# Orchestrator harness — Claude Code

Harness-local: every sentence turns on a capability of the host the orchestrator
runs inside. Process rules are in `sprint-orchestration.md`; a worker's rules are
in `worker-protocol.md`.

## Capabilities

Background dispatch exists (`Bash` with `run_in_background`); a dispatch is never
one, because it runs in the foreground and returns once the supervisor is
running. Wake on completion exists. Self-scheduling has three forms. The harness
exposes no machine-readable budget for its own session: treat it as unknown.

## Arming the fleet watch

Where the `reckon-crew-host` plugin is linked, dispatch asks the session host for
the follower: `watch.delivery` reads `host` and `arming_line` is empty, and
nothing re-arms it — opening a `Monitor` beside it double-delivers. Arm by hand
only where `watch.delivery` reads `monitor`: a Codex session, a Claude
session without the plugin, or a `-p` session.

`Monitor` delivers one notification per stdout line, `run_in_background` one on
exit. The follower is line-producing and belongs in `Monitor` as the session's
only monitor: a backgrounded shell follower yields silence, and silence reads
exactly like a quiet fleet.

Arm the attach line verbatim — the monitor's shell does not inherit this
session's `PATH`, and a bare `reckon` exits 127 before the first line. The
payload's `attach_line` is absolute. Add `--lifetime 29m` under the host's
thirty-minute cap, or `--lifetime 9m` in a `-p` session where the cap is ten.
Keep colour, which carries each row's state; `--theme dark|light` is the only
appearance flag. The `description` is the target being executed (`<project>
<sprint-or-plan>`), never a status sentence: it prints identically for every
event, and an unchanging status claim reads as a stale liveness assertion.

One producer, one follower per session. `--session` scopes delivery and registers
the session as attached; add `--observe-session <peer>` on the same monitor,
never a second. Both arm-before and attach-late open with one baseline row per
live run, stamped with that run's own clock. A `Monitor` expiry takes the
wrapper, not the follower, so a fallback armed with `--lifetime 29m` ends itself
first and its final line is the one to re-arm on; a follower re-attaching
replays what changed while it was away.

Do not filter: a filter matching nothing gives the pane `No output available`,
indistinguishable from a dead follower. `--run <id>` narrows on the transition's
own fields. The three figures partition the fleet: `working`, `blocked` (needs
the coordinator, a stall included) and `unpromoted` (delivered, awaiting a gate).
`session_attached` is the only field that says this session will be woken;
`watcher_live` and `seat_held` are project-global.

## What this session owns, and when it ends

- **A host-delivered follower is not re-armed**, and where one is, nothing is
  orphaned. A `Monitor` fallback adds one orphan per re-arm that does not stop
  its predecessor, so arm on the old follower's final line, never beside it.
- **The session-end step is a process listing**, because this host is where the
  orphans come from: bracket the pattern, exclude your own ancestry by pid,
  discard near-zero ages, and stop what it prints, the follower included.
- **No backgrounded dispatch loop or wave script**: it survives the turn and
  keeps dispatching after the session ends.
- **A search is bounded at the producer** (`timeout`, `-maxdepth`) on an absolute
  path: this host runs `find` as `bfs`, and `| head` bounds nothing.

## Resuming a held wave

A quota reset is a time, so the follower can never deliver it; everything else a
follower delivers and must never be polled or slept on. Three forms, in
increasing commitment: a detached wait that sleeps to the reset and re-runs the
pre-flight (the default), `ScheduleWakeup` when the session runs self-paced, and
`CronCreate` for a hold outlasting the session, which is outward-facing and needs
the lead's authorisation. Report the resumption on the hold's four axes. When
none is available, report the reset and stop — degraded, not broken; never
dispatch into a spent quota.

## Coordinator-obligations hooks

`coordinator_obligations.py --hook prompt` is registered under `SessionStart`
and `UserPromptSubmit`; `--hook stop` under `Stop`, blocking a turn end once per
list while a duty is unacknowledged. Both run under the checkout's own
`.venv/bin/python`, because the bare shebang cannot import `reckon` and fails
silently. `hooks install --scope user` is a dry run; `--write` merges. Run it from
the main checkout, never a worktree, whose reclamation leaves the commands
resolving to nothing.