# Orchestrator harness — Codex CLI

Harness-local: every sentence turns on a capability of the host the orchestrator
runs inside. This file records what is absent as much as what is present.

## Capabilities

| Capability | Present | How |
|---|---|---|
| Background dispatch | partly | A command can be detached with the harness's shell, but nothing binds it to the session, so the orchestrator owns the bookkeeping. `reckon crew dispatch` already does, so a spawned worker is unaffected. |
| Wake on completion | no | A non-interactive turn ends when the model stops; nothing re-invokes it on a process exit. Poll within the turn, or hand resumption to an external scheduler. |
| Self-scheduling | no | No primitive schedules the next turn. Resuming a held wave needs an external trigger, and setting one up is the lead's call. |
| Budget visibility | yes | The account surface answers a limits read over the app server's line protocol, running no model. Set `budget_check: true` and the pre-flight reads live headroom. |

## Resuming a held wave

Not available here. A held wave reports its utilisation and reset time and stops.
Do not substitute polling for scheduling: holding the turn open spends the
orchestrator's context and loses everything if the turn ends first. This host is
the better one to read headroom from, not the worse — the asymmetry is in
scheduling, not visibility.