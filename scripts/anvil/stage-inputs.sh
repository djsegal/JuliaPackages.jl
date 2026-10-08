#!/usr/bin/env bash
# Stage one batch's checksummed snapshot and source toolchain on its shared pin.
set -euo pipefail
pin=$1
local_stage=$2
source_archive=$3
full_archive=$4
[[ "$pin" =~ ^[0-9a-f]{40}$ ]]
test -d "$local_stage/raw/registries"
[ "$(shasum -a 256 "$source_archive" | cut -d ' ' -f 1)" = \
    51581d406aa4fa05f65f2abc81dcc474fb11af4833c09ed6a9f1a2cfa8b06916 ]
[ "$(shasum -a 256 "$full_archive" | cut -d ' ' -f 1)" = \
    bb3b574b1641c2889600863ee0182c31d2888eec27901471725090f08b1fd98e ]
remote=/srv/jobs/shared/$pin/census-inputs
args=(-o BatchMode=yes anvil)
ssh "${args[@]}" df -h /srv
[[ "$(ssh "${args[@]}" "df -B1 --output=avail /srv | tail -1 | tr -d ' '")" -ge 107374182400 ]]
ssh "${args[@]}" "test ! -e '$remote'; mkdir -p '$remote/raw' '$remote/build-census'"
rsync -a --bwlimit=400 "$local_stage/raw/" "anvil:$remote/raw/"
rsync -a --bwlimit=400 "$local_stage/fixture-sources/" "anvil:$remote/release-trees/"
rsync -a --bwlimit=400 "$source_archive" "anvil:$remote/julia-1.13.5.tar.gz"
cert=cacert-2026-12-03.pem
tar -xOf "$full_archive" "julia-1.13.5/deps/srccache/$cert" |
    ssh "${args[@]}" "cat > '$remote/$cert'"
ssh "${args[@]}" "printf '%s  %s\n' 51581d406aa4fa05f65f2abc81dcc474fb11af4833c09ed6a9f1a2cfa8b06916 '$remote/julia-1.13.5.tar.gz' | sha256sum --strict -c -"
