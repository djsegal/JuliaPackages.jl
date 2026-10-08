#!/usr/bin/env bash
# Reduce the cores requested by this lane's pending fixture to fit backfill.
set -euo pipefail

[ "$#" -ge 2 ] && [ "$#" -le 4 ]
job=$1
pin=$2
mode=${3:---dry-run}
existing=${4:-8}
[[ "$job" =~ ^[0-9]+$ && "$pin" =~ ^[0-9a-f]{40}$ ]]
[ "$mode" = --dry-run ] || [ "$mode" = --apply ]
[ "$existing" -eq 8 ] || [ "$existing" -eq 4 ]

ssh -o BatchMode=yes -o ConnectTimeout=8 anvil bash -s -- "$job" "$pin" "$mode" "$existing" <<'REMOTE'
set -euo pipefail
job=$1
pin=$2
mode=$3
existing=$4
requested=$((existing / 2))
before=$(scontrol show job -o "$job")
case " $before " in
  *" JobName=juliacensus1396-fixture "*" JobState=PENDING "*" Partition=long "*" NumCPUs=$existing "*" CPUs/Task=$existing "*" Comment=$pin "*) ;;
  *) echo "Refused: expected the pending fixture with its declared resource settings at the exact pin" >&2; exit 2;;
esac
squeue --start -h -j "$job" -o 'Before %i %T %C %S %R'
echo "Proposed: job $job, $requested CPUs per task, original memory and wall limits"
if [ "$mode" = --apply ]; then
    scontrol update "JobId=$job" "NumCPUs=$requested" "CPUsPerTask=$requested"
    after=$(scontrol show job -o "$job")
    case " $after " in
      *" JobName=juliacensus1396-fixture "*" Partition=long "*" NumCPUs=$requested "*" CPUs/Task=$requested "*" Comment=$pin "*) ;;
      *) echo "Refused: Slurm did not report the expected revised allocation" >&2; exit 2;;
    esac
    squeue --start -h -j "$job" -o 'After %i %T %C %S %R'
fi
REMOTE
