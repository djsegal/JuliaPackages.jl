#!/usr/bin/env bash
# Submit, wait, collect, and score one batch from the laptop.
set -euo pipefail

mode=$1
pin=$2
data=$3
local_stage=$4
local_plan=$5
width=${6:-8}
tools=$HOME/code/science-space/tools
repo=$(git rev-parse --show-toplevel)
wait_for_local_load() {
    while ! sysctl -n vm.loadavg | awk '{exit !($2 < 25)}'; do
        sleep 30
    done
}
[[ "$pin" =~ ^[0-9a-f]{40}$ ]]
[[ "$width" =~ ^[1-9][0-9]*$ ]]
case "$mode" in bootstrap|fixture|production) ;; *) exit 2;; esac
digest=$(shasum -a 256 "$local_plan" | cut -d ' ' -f 1)
batch=$local_stage/$mode-$pin-$digest
mkdir -p "$batch"
# CENSUS_INPUTS_PIN reads an earlier pin's verified inputs and archive cache in place instead of copying them.
inputs_pin=${CENSUS_INPUTS_PIN:-$pin}
[[ "$inputs_pin" =~ ^[0-9a-f]{40}$ ]]
remote=/srv/jobs/shared/$inputs_pin/census-inputs
remote_plan=$remote/$mode-$digest.json
count=$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["chunks"]))' "$local_plan")
if [ "$count" = 0 ]; then
    echo "No remaining Tier 1 roots"
    exit 0
fi
ssh -o BatchMode=yes anvil df -h /srv
python3 -c 'import shutil,sys; sys.exit(shutil.disk_usage(sys.argv[1]).free < 52_000_000_000)' "$data"
args=(--shared -p long -A science -r "$pin" -R "$repo"
      -n "juliacensus1396b-${pin:0:8}-$mode" --desc "Pinned Linux census $mode")
if [ "$mode" = production ]; then
    generation=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["generation"])' "$local_plan")
    cmp "$local_plan" "$data/build-census/anvil/$generation/reserved.json"
    fixture_digest=$(shasum -a 256 "$local_stage/fixture.json" | cut -d ' ' -f 1)
    fixture=$local_stage/fixture-$pin-$fixture_digest
    mem=$(python3 - "$fixture/parity.json" "$fixture/maxrss-kib" <<'PY'
import json
import sys
from pathlib import Path

parity = json.loads(Path(sys.argv[1]).read_text())
if parity["determinism_matches"] != 20 or parity["cross_platform_differences"]:
    raise SystemExit("Linux fixture parity is required before production")
peak = int(Path(sys.argv[2]).read_text())
if peak <= 0:
    raise SystemExit("Fixture MaxRSS must be positive")
print((peak * 5 + 4095) // 4096)
PY
)
    # A canary-measured request replaces the fixture-derived one when the budgets are raised.
    mem=${CENSUS_TASK_MEM_MIB:-$mem}
    [[ "$mem" =~ ^[1-9][0-9]*$ ]]
    stage_per_task=$(python3 -c 'import json; print(-(-json.load(open("scripts/anvil/budgets.json"))["shard_scratch_bytes"] // 2**30))')
    args+=(-t 2:55:00 -c 1 -m "${mem}M" --array "0-$((count - 1))%$width")
    # Each active task runs one capsule at a time under its shard scratch limit. Allow another GiB for receipts.
    export BOX_STAGE_GIB=$((1 + stage_per_task * (width < count ? width : count)))
elif [ "$mode" = fixture ]; then
    bootstrap_id=$(cat "$local_stage/bootstrap-$pin-$digest/job-id")
    [[ "$bootstrap_id" =~ ^[0-9]+$ ]]
    args+=(-t 2:00:00 -c 1 -m 8G -d "afterok:$bootstrap_id")
    export BOX_STAGE_GIB=4
else
    args+=(-t 2:55:00 -c 8 -m 24G)
    export BOX_STAGE_GIB=34
fi
# A measured footprint (CENSUS_STAGE_GIB) replaces the worst-case declaration; the report records its measurement.
export BOX_STAGE_GIB=${CENSUS_STAGE_GIB:-$BOX_STAGE_GIB}
export BOX_SKIP_LFS=1 BOX_FIRST_RUN=1 NO_AUTO_RETRY=1
export LONG_JUSTIFIED="Exact Julia source bootstrap or several bounded strict census shards"
export BOX_PROTECT="juliapackages anvil1396 census inputs and receipts"
if [ ! -s "$batch/job-id" ]; then
    wait_for_local_load
    "$tools/box_submit.sh" --dry-run "${args[@]}" -- bash scripts/anvil/worker.sh \
        "$remote" "$remote_plan" "$digest" "$mode" > "$batch/submit-dry-run.txt"
    if [ "$mode" = production ]; then
        python3 -B bin/census_anvil.py stage-registries "$data" "$local_plan" \
            "$local_stage/raw/registries" > "$batch/registries.sha256"
        rsync -a --ignore-existing --bwlimit=400 "$local_stage/raw/registries/" "anvil:$remote/raw/registries/"
        ssh -o BatchMode=yes anvil "cd '$remote/raw/registries' && sha256sum --strict -c --quiet -" \
            < "$batch/registries.sha256"
    fi
    rsync -a --bwlimit=400 "$local_plan" "anvil:$remote_plan"
    "$tools/box_submit.sh" "${args[@]}" -- bash scripts/anvil/worker.sh \
        "$remote" "$remote_plan" "$digest" "$mode" | tee "$batch/submit.txt"
    sed -nE 's/^submitted job ([0-9]+) .*/\1/p' "$batch/submit.txt" > "$batch/job-id"
fi
job=$(cat "$batch/job-id")
[[ "$job" =~ ^[0-9]+$ ]]

export BOX_RESULTS_DIR=$batch/harvest
export BOX_RESULTS_MIN_FREE_GIB=49
mkdir -p "$BOX_RESULTS_DIR"
while :; do
    # The last array element reuses the master ID, so squeue -j cannot tell when siblings still run.
    ssh -o BatchMode=yes anvil "sacct -nX -P -j $job -o JobID,JobIDRaw,State,Start,End" > "$batch/accounting.tsv"
    active=$(awk -F'|' '$3 ~ /^(PENDING|RUNNING|COMPLETING|REQUEUED|SUSPENDED|CONFIGURING)/' "$batch/accounting.tsv")
    # Read rows on fd 3: ssh and box_fetch inside the loop would otherwise consume them from stdin.
    while IFS='|' read -r -u 3 task id state start end; do
        [[ "$id" =~ ^[0-9]+$ ]] || continue
        case "$state" in PENDING|RUNNING|COMPLETING|REQUEUED|SUSPENDED|CONFIGURING) continue;; esac
        [ -n "$end" ] && [ "$end" != Unknown ] || continue
        if [ "$start" = Unknown ]; then
            printf 'Job %s ended %s before starting\n' "$task" "$state" >&2
            continue
        fi
        local_job=$BOX_RESULTS_DIR/$id
        if [ ! -f "$local_job/.collected" ]; then
            wait_for_local_load
            # box_fetch refuses the element that shares the master ID while siblings still run; retry next poll.
            ssh -o BatchMode=yes anvil "cd /srv/jobs/$id && sha256sum -c --quiet MANIFEST.sha256" || continue
            "$tools/box_fetch.sh" "$id" --collect-only || continue
        fi
        if [ "$state" != COMPLETED ]; then
            printf 'Job %s ended %s. Evidence at %s\n' "$task" "$state" "$local_job" >&2
            continue
        fi
        if [ "$mode" = fixture ]; then
            wait_for_local_load
            python3 -B bin/census_anvil.py score "$local_plan" "$local_stage/macos.json" \
                "$local_job/outputs/census" | tee "$batch/parity.json"
        elif [ "$mode" = production ] && [ ! -f "$batch/imported-$id" ]; then
            wait_for_local_load
            imported=$(python3 -B bin/census_anvil.py import "$data" "$local_plan" "${task##*_}" "$local_job/outputs/census")
            printf '%s\n' "$imported" | tee "$batch/imported-$id"
        fi
    done 3< "$batch/accounting.tsv"
    # sacct can omit a job for a few seconds after submission; wait until it lists every element.
    listed=$(awk -F'|' 'NF' "$batch/accounting.tsv" | wc -l | tr -d ' ')
    if [ -z "$active" ] && [ "$listed" -ge "$([ "$mode" = production ] && echo "$count" || echo 1)" ]; then
        break
    fi
    sleep 30
done
python3 - "$batch/accounting.tsv" "$count" "$mode" <<'PY'
import sys
from pathlib import Path
accounting = Path(sys.argv[1])
lines = [line.split("|") for line in accounting.read_text().splitlines() if line.strip()]
if len(lines) != int(sys.argv[2]) or any(row[2] != "COMPLETED" for row in lines):
    raise SystemExit("Batch has missing or failed Slurm elements")
if sys.argv[3] == "production" and any(not (accounting.parent / f"imported-{row[1]}").is_file() for row in lines):
    raise SystemExit("Batch has unimported elements; the reservation stays held")
PY
if [ "$mode" = fixture ]; then
    ssh -o BatchMode=yes anvil "sacct -nP -j $job --format=JobID,MaxRSS" |
        awk -F'|' -v id="$job.batch" '$1 == id && $2 ~ /^[1-9][0-9]*K$/ { print $2 + 0; found=1 } END { exit !found }' \
        > "$batch/maxrss-kib"
fi
if [ "$mode" = production ]; then
    python3 -B bin/census_anvil.py release "$data" "$local_plan"
fi
