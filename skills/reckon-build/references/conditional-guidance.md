# Conditional operating guidance

Read a section here only when a rule in `SKILL.md` has made its situation
relevant. These rules bind; the prose around them is what was removed.

## Continuity and prerequisites

A session continues the task it began and nothing else. A deliberate
continuation is `crew resume` of the same run, a backend change on that run, or
that node's own repair or re-review; every new node, scope or widened file set
starts fresh. On a relaunch `pending_work` is the authoritative set, and a
shipped plan is excluded from it — re-read it only when a pending plan depends
on it, and then its landed contract and locked decisions only.

Before treating a prerequisite as user-owned, inspect `roadmap.wiring_findings`.
A consumer of landed evidence belongs in `informs`; a section waiting for
evidence is a gate with a measure, visible in `gate_blockers`. A superseded
umbrella, dangling slug, cycle or sprint-order inversion is a wiring defect:
repair the relationship and re-run `roadmap`. Ask the user only for a genuine,
genuinely unmet prerequisite.

## The done-when is the specification

A worker is graded on the done-when, not on prose. Every claim in the goal must
appear as something that emits evidence; find any sentence left unmeasured.
State removals as a negative measurement, and put the negative control's
execution in the done-when — a declaration records the mutation but does not
prove the check was made to fail. Spend cheap capacity on narrower nodes, and
inspect what a headroom figure was derived from before holding work on it.

## Dispatch lifecycle

A CLI run is resumed or stopped through `crew resume` and `crew stop`. An
in-harness run has no spawned process: continue, answer or cancel it through its
attached task. A coordinator inheriting live work starts with `crew recover`.

After a worker's commit is integrated, rerun its own gate at the head that will
ship with `crew verify-gate` and `--checkout-path`; it refuses a non-integrated
tree and reports `not-run`, never `passed`, when it cannot run. A passing worker
gate proves only its own base. Fold the stream with `crew observe` before
promotion; an unknown budget signal is not exhaustion.

`crew` views: `live`, `scopes`, `drain`, `ledger`, `records`, `summary`,
`flight`, `budget`, `lanes`, `directory`. The CLI is for state-changing verbs. A
cross-repository finding is sent as a finding, not an instruction.

## Follower and stalled fleet

Run state is pull-only, so producer and follower are distinct. One project
producer turns pointer changes into transitions; one session follower delivers
them here. `--observe-session` observes peers without registering them.
`session_attached`, not producer liveness, proves delivery. Arm the payload's
`attach_line` before the first CLI dispatch, and keep colour: it carries row
state.

Silence is ambiguous — transitions do not announce absence. When they stop,
query the live view for zero `working` beside non-zero `blocked` or
`unpromoted`, and compare process liveness with manifest status. One arming
lasts the session; use `crew watch --stop` only to replace a producer, never to
quiet active work.

## Incomplete reports

A provider refusal is not automatically a worker failure: inspect the worktree
and resume the session while the pointer exists. An idle worker without a report
is not automatically failed: check its manifest, logs and artifacts, then ask for
the named delivery. If work is genuinely incomplete, dispatch a corrective worker
and release no dependent node.