#!/usr/bin/env bash
# Build the pinned Julia release from its official GitHub source archive.
set -euo pipefail

data=$1
job=$2
repository=$PWD
target=$data/toolchains/julia-1.13.5
revision=f7631d187504626452bee31f4609bbd0ffbcad16
check() {
    "$1/bin/julia" --startup-file=no -e \
        "VERSION == v\"1.13.5\" && Base.GIT_VERSION_INFO.commit == \"$revision\" || exit(1)"
    test -d "$1/share/julia/compiled"
}
if [ -x "$target/bin/julia" ]; then
    check "$target"
    exit
fi
printf '%s  %s\n' 51581d406aa4fa05f65f2abc81dcc474fb11af4833c09ed6a9f1a2cfa8b06916 \
    "$data/julia-1.13.5.tar.gz" | sha256sum --strict -c -
mkdir -p "$data/toolchains" "$job/bootstrap-home" "$job/bootstrap-src"
build=$job/bootstrap-src
tar -xzf "$data/julia-1.13.5.tar.gz" -C "$build"
source=$build/julia-1.13.5
cert=cacert-2026-12-03.pem
mkdir -p "$source/deps/srccache"
cp "$data/$cert" "$source/deps/srccache/$cert"
printf '%s  %s\n' "$(cat "$source/deps/checksums/$cert/sha512")" \
    "$source/deps/srccache/$cert" | sha512sum --strict -c -
mkdir -p "$job/outputs"
pending=$data/toolchains/.julia-1.13.5-$SLURM_JOB_ID
/usr/bin/env -i HOME="$job/bootstrap-home" PATH=/usr/bin:/bin \
    GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 \
    OPENBLAS_NUM_THREADS=1 JULIA_NUM_THREADS=1 JULIA_PKG_SERVER=https://pkg.julialang.org \
    /usr/bin/make -C "$source" -j "${SLURM_CPUS_PER_TASK:?}" \
    prefix="$pending" JLDOWNLOAD="$repository/scripts/anvil/fetch-build-input.sh" \
    USE_BINARYBUILDER=1 DEPS_GIT=0 install > "$job/outputs/toolchain-build.log" 2>&1 || {
        tail -40 "$job/outputs/toolchain-build.log" >&2
        exit 1
    }
check "$pending"
test ! -e "$target"
mv "$pending" "$target"
printf 'Julia revision %s built from verified GitHub release source\n' "$revision"
