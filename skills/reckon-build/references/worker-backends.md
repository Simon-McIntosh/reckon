# Worker backends — maintainer notes

**Not agent-facing.** `reckon/_backends.py` is the only module that speaks a
harness's dialect, which is why no skill, plan or prompt names a backend flag.
A difference between backends is either in that file or it does not exist.

## The single branch

Callers branch once on `launch` kind. `cli` is an external process reckon
spawns: dispatch creates the worktree, starts the supervisor, writes the live
pointer and returns a run id. `in-harness` is the calling harness's own
delegation primitive, which reckon cannot spawn: it prepares worktree, manifest
and fences, returns a directive, and the caller binds back with `crew attach`.
Calling `launch_plan` on an in-harness backend raises rather than substituting.

A dialect is selected by the backend's **command**, not its name (a config may
call one `fast`); an unknown command raises and lists what is translatable.

## What a dialect owns

- **Argument construction.** The stream flag, worktree, model and effort, and the
  sandbox tier. The full tier maps to "no sandbox", because a filesystem sandbox
  is inherited by children and breaks test runners; the worktree is the boundary.
  A restrained tier names the roots outside the workspace — the main repository
  root, because a detached worktree's index lives there, and the manifest
  directory. The prompt travels on stdin, because a positional one can be
  swallowed by a variadic option, and the working directory is part of the
  boundary.
- **Session capture.** The resumable id from the stream's start event, which lets
  a session outlive its workspace and is what the escape hatch depends on.
- **Stream interpretation.** Phase is derived: no events means not yet reported,
  a terminal event means finished. A stream stopping without one reads `working`
  forever, so liveness is recorded beside it. Read the verdict from the error
  flag, never a status label; one harness labels a failed turn `success`.

## Budget asymmetry

One stream emits a structured rate-limit event, another per-turn tokens with no
headroom. The normalised block carries `known` or `unknown`, and
`budget_exhausted()` returns `True`, `False` or `None`. `None` is the point:
absence is never exhaustion. A probe may read an account surface on another
transport, but every failure returns an unknown block naming the reason.

## Lane facts that must not be assumed

A lane's ceiling belongs to its deployment and moves; this file records no
number. A reckon-side ceiling counts live runs and a server limit counts
simultaneous requests, so equal numbers are not aligned. A 429 on an unmetered
lane is backpressure, not exhaustion: it has no reset time and clears when a slot
frees. Key on the structured retry record, never the refusal sentence, which
both misses real refusals and appears in ordinary text. For the local lane,
stderr carries no status on any outcome. One label, "process gone without a
complete manifest", names two stream-separated failures: retry exhaustion
mid-turn, and a completed turn with the deliverable written but no manifest.

## Fixtures and a new dialect

Observations are tested against streams recorded under `tests/fixtures/backends/`;
a test asserts every dialect has one. Adding a dialect: probe live and record
success and failure streams, add the dialect supplying argv, tier mapping, the
resume form and `observe`, then parameterise the existing tests over it.