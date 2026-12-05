#!/bin/bash
# One measurement arm for the eighty-wide lane: either the allowance-gated
# admission the lane uses, or the pre-slot behaviour where every queued request
# starts a process at once.
set -uo pipefail

MODE="${1:?usage: lane_eighty_arm.sh positive|negative <run-dir> <worktree> [hosts]}"
RUN_DIR="${2:?run dir}"
WORKTREE="${3:?worktree}"

ARM="$RUN_DIR/arms/$MODE-${SLURM_JOB_ID:-$$}"
mkdir -p "$ARM"
export TMPDIR="/tmp/$USER-${SLURM_JOB_ID:-$$}"
mkdir -p "$TMPDIR"
trap 'rm -rf "$TMPDIR"' EXIT
export PYTHONPATH="$WORKTREE"
export PYTHONDONTWRITEBYTECODE=1

PY=/home/ITER/mcintos/Code/reckon/.venv/bin/python
if [ -n "${4:-}" ]; then
  readarray -t HOSTS < <(printf '%s' "$4" | tr ',' '\n')
else
  readarray -t HOSTS < <(scontrol show hostnames "${SLURM_JOB_NODELIST:-$SLURM_NODELIST}")
fi
LOCAL="${HOSTS[0]}"

cd "$WORKTREE"

# The cohorts on the other nodes are deliberate steps of this allocation,
# not a nested launch of a new job.
export RECKON_ALLOW_NESTED_LAUNCH=1

COMMON=(
  --run-dir "$ARM"
  --width 80
  --requests 500
  --local-node "$LOCAL"
  --mem-mb 250
  --hold-ms 1000
  --tool-ms 1250
  --poll-ms 250
  --ramp-seconds 600
  --settle-seconds 60
  --window-seconds 3600
  --window-samples 13
  --sample-seconds 300
  --max-pass-seconds 30
  --pass-budget-seconds 20
  --min-in-flight 72
  --min-live 175
  --stop-on-oom
)

if [ "$MODE" = positive ]; then
  REMOTE="${HOSTS[1]:-},${HOSTS[2]:-}"
  REMOTE="$(echo "$REMOTE" | sed 's/,*$//; s/^,//')"
  "$PY" scripts/measure_lane_at_eighty.py measure "${COMMON[@]}" \
    --target 180 --max-launches-per-pass 24 \
    --remote-nodes "$REMOTE" --remote-workers 50 --start-remote
else
  "$PY" scripts/measure_lane_at_eighty.py measure "${COMMON[@]}" \
    --target 500 --max-launches-per-pass 500 --ignore-allowance
fi
echo "EXIT=$?"