#!/bin/bash
# A short saturated-lane arm at a chosen admission pass budget.
#
# A saturated lane's pass spends its room wait until the pass deadline, so the
# bound a pass meets is the budget it was given: this arm holds the lane full
# and changes only that budget, leaving the pass durations to show it.
#
#   lane_eighty_budget_probe.sh <budget-seconds> <run-dir> <worktree> <hosts> [window-seconds]
set -uo pipefail

BUDGET="${1:?usage: lane_eighty_budget_probe.sh <budget> <run-dir> <worktree> <hosts> [window]}"
RUN_DIR="${2:?run dir}"
WORKTREE="${3:?worktree}"
HOSTS_ARG="${4:?comma separated hosts}"
WINDOW="${5:-300}"

ARM="$RUN_DIR/arms/budget-${BUDGET}-${SLURM_JOB_ID:-$$}"
mkdir -p "$ARM"
export TMPDIR="/tmp/$USER-${SLURM_JOB_ID:-$$}"
mkdir -p "$TMPDIR"
trap 'rm -rf "$TMPDIR"' EXIT
export PYTHONPATH="$WORKTREE"
export PYTHONDONTWRITEBYTECODE=1

PY=/home/ITER/mcintos/Code/reckon/.venv/bin/python
readarray -t HOSTS < <(printf '%s' "$HOSTS_ARG" | tr ',' '\n')
LOCAL="${HOSTS[0]}"
REMOTE="$(printf '%s' "${HOSTS[1]:-},${HOSTS[2]:-}" | sed 's/,*$//; s/^,//')"
readarray -t SAMPLES < <(python3 -c "print(max(2, $WINDOW // 300 + 1))")

cd "$WORKTREE"

# The cohorts on the other nodes are deliberate steps of this allocation.
export RECKON_ALLOW_NESTED_LAUNCH=1

"$PY" scripts/measure_lane_at_eighty.py measure \
  --run-dir "$ARM" \
  --width 80 \
  --requests 500 \
  --local-node "$LOCAL" \
  --mem-mb 250 \
  --hold-ms 1000 \
  --tool-ms 1250 \
  --poll-ms 250 \
  --ramp-seconds 600 \
  --settle-seconds 60 \
  --window-seconds "$WINDOW" \
  --window-samples "${SAMPLES[0]}" \
  --sample-seconds 300 \
  --max-pass-seconds 30 \
  --pass-budget-seconds "$BUDGET" \
  --min-in-flight 72 \
  --min-live 175 \
  --stop-on-oom \
  --target 180 --max-launches-per-pass 24 \
  --remote-nodes "$REMOTE" --remote-workers 50 --start-remote
echo "EXIT=$?"