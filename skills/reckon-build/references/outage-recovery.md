# Recovering from a provider outage

Read this when a dispatched run reads `blocked`, before touching
`crew complete` or `crew resume`.

## The cause

A provider refusal kills the worker's turn without killing its session. The
manifest is absent or stale, so the classifier reads `blocked`, but the worktree
is as the worker left it and the transcript is resumable.

## The trap

An empty `session_id` on a live pointer means only that `observe` has not run
against it yet; it is not a verdict that the run is unresumable. Two coordinators
read the empty field as "gone" on the same day: one promoted five recoverable
runs, destroying their resume paths in the act of marking them done; the other
left a run blocked for five hours after its refusal had already lifted.

## The order

1. **Inspect the worktree** for committed and uncommitted work:
   `git -C <worktree> status --porcelain` and `git -C <worktree> log
   <base_sha>..HEAD`.
2. **Resume the session** with `crew resume --advice "<answer>"`. Put "commit
   what you already have before continuing" in the advice every time, as a
   standing clause: a resumed worker holding uncommitted work is one kill from
   losing it, and a print-mode worker has no channel to receive the warning
   later.
3. **Reconcile only once resume is impossible.** Promotion deletes the live
   pointer, and the pointer or stream is where a resume finds the session, so
   promoting first forecloses resume permanently.

Both counter-instincts are wrong. Promoting first to tidy the fleet destroys the
recovery, and a blocked run holding a session is unfinished work, not clutter.
`observe` never calls the provider and is safe either way.

## When resume is wrong

When the cause is inside the transcript, resume reproduces it exactly. The tell
is a run that returns and dies immediately at the same place — one resume is the
diagnosis, a second is a loop. Ask: could what killed this turn still be in the
session? An attachment, an oversized tool result, a rejected message: inside — so
bank the worktree instead, commit its files, attribute them to the run in the
commit and the plan comment, and promote as a partial. A restart, a refusal, a
quota: outside, so resume.

## The automatic path

`crew resume --ready --project <project>` sweeps runs whose hold or declared
external wait has ended, bounded at one resume per stop condition. `crew follow`
runs that sweep on a two-minute cadence, so an attached coordinator needs to
notice nothing. Do not restart a follower after a merge: it re-execs itself on
a newer package while keeping its registration, and says so in the pane when it
cannot.

`crew recover` classifies pointers left by an interrupted orchestrator and
repairs the record only; it does not resume or promote. `crew complete` refuses
to promote a blocked run whose session is recoverable. Ignore
`--waive-resume-path` offered in that refusal: it is not wired to the CLI, so
resume the session or reconcile another way.