#!/usr/bin/env bash
# Fetch candidate archives on the login node into <cache>.incoming; scripts/anvil/cache-verify.py (in a Slurm job)
# tree-verifies them. Input on stdin: "uuid tree" lines.
set -u
export incoming=$1
mkdir -p "$incoming"
one() {
    [ -e "$incoming/$2.tar.gz" ] && return
    code=$(curl -sS --max-time 300 --max-filesize 67108864 -A juliapackages-census-stage -o "$incoming/$2.part" \
        -w '%{http_code}' "https://storage.julialang.net/package/$1/$2")
    # Failed partials stay as .part; cache-verify ignores them and the whole incoming dir is trashed after.
    if [ "$code" = 200 ] && [ -f "$incoming/$2.part" ]; then mv "$incoming/$2.part" "$incoming/$2.tar.gz"; fi
    echo "$code $2"
}
export -f one
xargs -P 12 -L 1 bash -c 'one "$@"' _
