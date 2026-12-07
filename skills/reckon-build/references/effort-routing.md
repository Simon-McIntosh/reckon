# Effort routing

The coordinator declares one dial per dispatch, `--spec-level
exact|guided|open`; flight config resolves backend, model, effort and time
budget through `roles.<role>.by_spec_level`. A `--set` override rewrites the
mapping itself and still wins. Flight config owns every model and effort
identifier; this file owns the decision.

## Choose the level by ownership

| Level | The section provides | The worker owns |
|---|---|---|
| `exact` | The prescribed change and the named check | Transcription and verification; a prescription that fails its own check is a blocker to report, not a licence to redesign. |
| `guided` | The fixed design and the measure | Deriving the implementation within it. |
| `open` | The last goal, constraints and measure | Design and implementation. |

Choose the level first, never inflating it to enable a cheaper worker. Settled
design is written exactly and routed down; unsettled design is declared
`guided` or `open` and the reasoning is paid for once, by the worker.

Read mappings from `crew(project, view="routing")`: sample depth, pass, rework,
median input and cost per durable node. Compare rows with the same role and
level, and prefer the lowest worker-plus-coordinator cost per durable node once
its sample is adequate; keep the incumbent while coordinator spend is unknown or
the candidate has no live rework evidence. A node routed to a lane its gate
forbids is a config bug regardless of cost.

## The small-model lane

It buys speed on work whose correctness is already pinned; it is never a way to
write uncertain code quickly. Route only when all hold:

1. The level is `exact` with a prescriptive section and named check, or
   `guided` with the measurement handed over as a bound the worker can check.
2. The done-when is a runnable named check; prose disqualifies.
3. The node is small until the lane has a measured competence horizon, after
   which that gate governs.
4. No `--requires-decision` keys.
5. A mechanical role only — never `review` or `investigate`.
6. While the configuration has fewer than twenty ledger runs, audit the full
   diff, not only the manifest and gate.
7. Two consecutive gate failures close the lane until the specifications are
   re-examined.

Count gate failures in the breaker, never infrastructure failures — a run that
died with no diff and no manifest is evidence about the transport. A gate
failure on an exact-tier node indicts the specification first.

A lane with its own meter sets `budget_check: true`, keeps dispatches token-lean
and cannot be planned as fleet share.

## Pinning

Pin `effort` on every backend: an unpinned harness inherits the user's
interactive setting, so the ledger cannot see what ran. Reuse a session only
when its recorded model matches this dispatch's model; a cross-model resume
drags the old model's history into the new window.

## Onboarding a model

Probe each identifier; define an accepted one in the host layer with pinned
effort and `budget_check`, selected by no role; shadow it against live primaries
for ten controlled pairs; pilot the first twenty; then lock the winner into
`roles.<role>.by_spec_level`. Shadow evidence qualifies a tier for its pilot;
only live gated evidence opens routing. Cross-project defaults live in the host
layer, a project layer carries only deviations, and the shipped layer stays
provider-neutral.