#!/usr/bin/env bash
# Retire only this lane's exact, fully harvested jobs and batch pin.
set -euo pipefail

pin=$1
shift
[[ "$pin" =~ ^[0-9a-f]{40}$ ]]
[ "$#" -gt 0 ]
jobs=()
while IFS= read -r receipt; do
    folder=$(dirname "$receipt")
    id=$(basename "$folder")
    [[ "$id" =~ ^[0-9]+$ ]]
    (cd "$folder" && shasum -a 256 -c .collected)
    worktree=$(head -1 "$folder/SHARED_WORKTREE")
    case "$worktree" in /srv/jobs/shared/"$pin"/JuliaPackages_v3.jl) ;; *) exit 2;; esac
    jobs+=("$id")
done < <(find "$@" -path '*/harvest/*/.collected' -type f | sort -u)
[ "${#jobs[@]}" -gt 0 ]
tools=$HOME/code/research-core/tools
remote=/srv/jobs/shared/$pin
owner=$(ssh -o BatchMode=yes anvil "sed -n 's/^kind=job owner_job=\([0-9][0-9]*\) .*/\1/p' '$remote/.protected'")
[[ "$owner" =~ ^[0-9]+$ ]]
collected=0
for id in "${jobs[@]}"; do
    [ "$id" != "$owner" ] || collected=1
done
[ "$collected" -eq 1 ]
ssh -o BatchMode=yes anvil bash -s -- "$pin" --job "$owner" --collected "/srv/jobs/$owner/.collected" \
    --reason 'juliapackages-anvil1396-harvest-verified' < "$tools/box_release_pin.sh"
ssh -o BatchMode=yes anvil bash -s -- "$pin" <<'REMOTE'
set -euo pipefail
pin=$1
path=/srv/jobs/shared/$pin
test -d "$path/census-inputs"
test ! -e "$path/.protected"
queue=$(squeue -h -o '%k %Z')
if printf '%s
' "$queue" | grep -F "$pin"; then
    echo "An active job still references this pin" >&2
    exit 2
fi
trash "$path"
test ! -e "$path"
df -h /srv
REMOTE
args=()
for id in "${jobs[@]}"; do args+=(--job "$id"); done
ssh -o BatchMode=yes anvil bash -s -- "${args[@]}" < "$tools/box_compute_only_gc.sh" \
    | awk '/^WOULD_DELETE |^KEEP LIVE |^COMPUTE-GC /'
ssh -o BatchMode=yes anvil bash -s -- --apply "${args[@]}" < "$tools/box_compute_only_gc.sh" \
    | awk '/^DELETE |^KEEP LIVE |^COMPUTE-GC /'
ssh -o BatchMode=yes anvil bash -s -- "${jobs[@]}" <<'REMOTE'
set -euo pipefail
for id in "$@"; do test ! -e "/srv/jobs/$id"; done
df -h /srv
REMOTE
