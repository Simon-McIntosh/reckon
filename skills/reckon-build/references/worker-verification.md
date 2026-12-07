# Worker verification — reading what a worker produced

Read this when a worker has landed. A manifest reports what the worker knows it
did, including what it knows went wrong. It cannot report what the worker
believes is correct and isn't — so self-reporting is reliable for fence
violations, vacuous measures and declared deviations, and reading is the only
thing that catches confidently-wrong work.

## The gate cannot stand alone

When the implementing worker writes both the check and the code, a pass measures
internal consistency. Four measured shapes all had green gates: a fixture that
never reaches the change; an instrument agreeing with a fixture written by its
own author; a gate that ran but never finished because it was backgrounded; a
measure asking for a condition the data never satisfies.

## The cheap checks, in yield order

1. Manifest mtime against dispatch time — a stale manifest describes a previous
   attempt, and no content check can see that.
2. `commits:` against `git -C <worktree> rev-parse HEAD`.
3. `git -C <worktree> status --porcelain` — dirty means the commit list is
   incomplete, whatever the manifest says.
4. `git show --stat <sha>` against the declared exclusive paths.
5. The gate log at its claimed path: the header names the same tests as the
   `tests:` line and its last line agrees with the claim.
6. The status word against process liveness.
7. Declared deviations last — they show honesty, not correctness.

## Read the diff by anomaly

Derive the change's expected shape, filter for lines that do not match it, and
read the residue. On a rule applied to 118 sites this surfaced five hits and
three of four real defects. Fall back to a hunk read where the pattern is
non-uniform or the file carries blast radius.

Depth follows blast radius × mechanicalness. Scripted change at scale: full
anomaly scan. Small hand edit: skim. A shared predicate: read it in full. Pure
refactor with bit-identity: manifest and stat only. Read test diffs for inputs
and assertions, above all whether fixtures are synthetic. Role, spec level and
backend do not set depth.

## Name the measure yourself

Name the done-when measure numerically, so the worker can prove you wrong. A
worker held to a stated numeric contract has contradicted the coordinator with
it; one writing its own gate loses that capability.

## Independent review

Batch one read-only review node per wave when a merged production diff's gate is
an identity comparison, its fixtures are synthetic, it touches a shared
authority, or it was integrated without a line read. Record the reviewer's
provenance beside the coordinator's.

## The manifest is a report, not the record

An empty `commits:` means the field is empty, never that no work was done:
resolve the worktree head and diff it against the base. Reconcile a `complete`
status against the run classification too.

Prove a landing by a marker the change introduced, never by the absence of one
it removed — check the positive marker exists at the head and the removed marker
is gone, because a dropped deletion is as silent as a dropped addition.