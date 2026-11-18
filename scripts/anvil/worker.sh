#!/usr/bin/env bash
# Run inside the shared Slurm checkout. All mutable output lives in the job folder.
set -euo pipefail

data=$1
plan=$2
checksum=$3
mode=$4
job_id=${SLURM_JOB_ID:?Slurm job ID is required}
index=${SLURM_ARRAY_TASK_ID:-0}
job=/srv/jobs/$job_id
test -d "$job"
printf '%s  %s\n' "$checksum" "$plan" | sha256sum --strict -c -
mkdir -p "$job/outputs"
if [ "$mode" = bootstrap ]; then
    exec bash scripts/anvil/bootstrap.sh "$data" "$job"
fi
# Anvil raises the laptop pilot budgets explicitly. Values and reasons: docs/evidence/census1415/report.md.
export CENSUS_CAPSULE_BUDGETS
CENSUS_CAPSULE_BUDGETS=$(cat scripts/anvil/budgets.json)
cc -O2 -Wall -Wextra -Werror scripts/anvil/fence.c -o "$job/census-fence"
args=()
if [ "$mode" = fixture ]; then
    args+=(--fixture)
fi
[ "$mode" = fixture ] || [ "$mode" = production ]
exec /usr/bin/python3 -B bin/census_anvil.py run "$data" "$plan" "$index" "$job/outputs/census" \
    "$job/census-fence" "${args[@]}"
