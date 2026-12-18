#!/usr/bin/env python3
"""Replay reviewed Example 0.5.5 without joining production census outcomes."""
import argparse
import fcntl
import json
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import subprocess
import tempfile
from time import monotonic
import tomllib

from build_census import allocated_bytes, julia_count
from recover_release_trees import COMPRESSED_LIMIT, archive_tree, open_archive
from storage_guard import STOP_AT, run_guarded

TREE = "e1f0e1a832ccd8e97d6d0348dec33ee139a5aeaf"
ARCHIVE = "87dd4f0b8977bbdc95ce08fa896d635aafaa3e65ddd06af5e9a2c3eaa432cad8"
UUID = "7876af07-990d-54b4-ab0e-23690620f79a"
REVISION = "f7631d187504626452bee31f4609bbd0ffbcad16"
PROFILE = Path(__file__).with_name("sandia-census-offline.sb")

JULIA = '''
using Pkg, SHA
Pkg.offline(true)
phase, source, artifact = ARGS
@assert VERSION == v"1.13.5"
@assert Base.GIT_VERSION_INFO.commit == "REVISION"
id = Base.PkgId(Base.UUID("PACKAGE_UUID"), "Example")
@assert bytes2hex(Pkg.GitTools.tree_hash(source)) == "SOURCE_TREE"
if !isempty(artifact)
    @assert Pkg.Artifacts.artifact_exists(Base.SHA1(artifact))
end
println("platform=", Base.BinaryPlatforms.triplet(Base.BinaryPlatforms.HostPlatform()))
if phase == "resolve"
    Pkg.resolve()
else
    @assert realpath(Base.locate_package(id)) == joinpath(source, "src", "Example.jl")
    if phase == "install"
        Pkg.instantiate(; manifest=true, update_registry=false, allow_build=false, allow_autoprecomp=false)
    elseif phase == "precompile"
        cached = Base.compilecache(id)
        cached isa Exception && throw(cached)
        @assert cached !== nothing
        println("compilecache=", cached)
    elseif phase == "load"
        Base.require(id)
    elseif phase == "test"
        include(joinpath(source, "test", "runtests.jl"))
    end
end
println("manifest_sha256=", bytes2hex(open(sha256, joinpath(dirname(Base.active_project()), "Manifest.toml"))))
'''


def verify_policy(prefix, source, job, sibling, environment):
    source_file = source / "cache-marker"
    source_file.write_text("verified read-only input\n")
    sibling.write_text("sibling input\n")
    script = '''
        test -r "$1" && cat "$1" && echo writable > "$2" || exit 1
        if (echo changed > "$1") || cat "$3" || (echo changed > "$3"); then exit 2; fi
    '''
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2), listener.accept()[0]:
            pass
        with (job / "isolation.log").open("x") as log:
            subprocess.run([*prefix, "/bin/sh", "-c", script, "sh", str(source_file),
                            str(job / "write-proof"), str(sibling)], env=environment, stdout=log,
                           stderr=subprocess.STDOUT, check=True, timeout=5)
            result = subprocess.run([*prefix, "/usr/bin/nc", "-G", "1", "-z", "-v", "127.0.0.1", str(port)],
                                    env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=5)
        if result.returncode != 1:
            raise RuntimeError("Sandbox socket denial verification failed")
        listener.settimeout(0.5)
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            pass
        else:
            connection.close()
            raise RuntimeError("Sandbox opened a local connection")
    if source_file.read_text() != "verified read-only input\n" or sibling.read_text() != "sibling input\n":
        raise RuntimeError("Sandbox wrote outside its private directory")


def stage_archive(archive, target, digest, tree, *, limit=COMPRESSED_LIMIT, tree_verified=False, artifact_codecs=False):
    with archive.open("rb") as stream:
        body = stream.read(limit + 1)
    if len(body) > limit or sha256(body).hexdigest() != digest or (
            not tree_verified and archive_tree(body, artifact_codecs=artifact_codecs) != tree):
        raise ValueError(f"{archive.name}: exact archive bytes or tree unavailable")
    target.mkdir(parents=True)
    target = target.resolve()
    links = []
    with open_archive(body, artifact_codecs=artifact_codecs) as stream:
        for member in stream:
            path = target / member.name
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                path.parent.mkdir(parents=True, exist_ok=True)
                with stream.extractfile(member) as content, path.open("xb") as output:
                    shutil.copyfileobj(content, output)
                path.chmod(0o555 if member.mode & 0o100 else 0o444)
            elif member.issym():
                link = PurePosixPath(member.linkname)
                if link.is_absolute() or not Path(os.path.abspath(path.parent / link)).is_relative_to(target):
                    raise ValueError("Archive symlink must stay inside the sealed tree")
                links.append((path, member.linkname))
            else:
                raise ValueError("Unsupported archive member")
    for path, link in links:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(link)
    for path, _ in links:
        # A dangling link that stays inside the tree is valid package content.
        if not path.resolve().is_relative_to(target):
            raise ValueError("Archive symlink escaped the sealed tree")


def run(root, scratch, zlib_archive=None):
    if julia_count() or shutil.disk_usage(root).free < STOP_AT:
        raise RuntimeError("Julia slots or disk reserve unavailable")
    started = monotonic()
    work = Path(tempfile.mkdtemp(prefix="example-", dir=scratch)).resolve()
    source, job = work / "sealed", work / "job"
    source.mkdir()
    job.mkdir()
    depot = job / "depot"
    depot.mkdir()
    package = source / "Example"
    archive = root / "release-trees" / f"{TREE}.tar.gz"
    stage_archive(archive, package, ARCHIVE, TREE)
    project = tomllib.loads((package / "Project.toml").read_text())
    if (project["name"], project["uuid"], project["version"]) != ("Example", UUID, "0.5.5"):
        raise ValueError("Example identity mismatch")
    (job / "Project.toml").write_text(f'[deps]\nExample = "{UUID}"\n[sources]\nExample = {{path = "{package}"}}\n')
    runner = source / "phase.jl"
    runner.write_text(JULIA.replace("REVISION", REVISION).replace("PACKAGE_UUID", UUID).replace("SOURCE_TREE", TREE))
    julia_root = (root / "toolchains/julia-1.13.5").resolve()
    artifact = {}
    if zlib_archive:
        declarations = julia_root / "share/julia/stdlib/v1.13/Zlib_jll/StdlibArtifacts.toml"
        row = next(entry for entry in tomllib.loads(declarations.read_text())["Zlib"]
                   if (entry["arch"], entry["os"]) == ("aarch64", "macos"))
        tree, download = row["git-tree-sha1"], row["download"][0]
        stage_archive(zlib_archive, source / "artifacts" / tree, download["sha256"], tree)
        artifact = {"tree": tree, "archive_sha256": download["sha256"], "url": download["url"],
                    "archive_bytes": zlib_archive.stat().st_size,
                    "platform": "aarch64-apple-darwin", "scope": "separate_static_cache_probe"}
    prefix = ["/usr/bin/sandbox-exec", "-D", f"JOB_DIR={job}", "-D", f"SOURCE_DIR={source}",
              "-D", f"JULIA_ROOT={julia_root}", "-f", str(PROFILE)]
    env = {"PATH": "/usr/bin:/bin", "TMPDIR": str(job), "HOME": str(job), "JULIA_DEPOT_PATH": f"{depot}:{source}",
           "JULIA_LOAD_PATH": "@:@stdlib", "JULIA_PKG_OFFLINE": "true", "JULIA_PKG_SERVER": "",
           "JULIA_PKG_PRECOMPILE_AUTO": "0", "JULIA_PKG_GC_AUTO": "false", "JULIA_NUM_THREADS": "1",
           "JULIA_NUM_PRECOMPILE_TASKS": "1"}
    verify_policy(prefix, source, job, work / "sibling-cache", env)
    report = {"scope": "reviewed_path_source_pilot", "name": "Example", "version": "0.5.5", "uuid": UUID,
              "julia": "1.13.5", "julia_revision": REVISION,
              "source_tree": TREE, "archive_sha256": ARCHIVE, "archive_bytes": archive.stat().st_size,
              "test_sha256": sha256((package / "test/runtests.jl").read_bytes()).hexdigest(),
              "artifact": artifact or None,
              "sealed_allocated_bytes": allocated_bytes(source), "isolation": "loopback_denied_source_and_sibling_protected",
              "profile_sha256": sha256(PROFILE.read_bytes()).hexdigest(), "phases": {}}
    command = [*prefix, str(julia_root / "bin/julia"), "--startup-file=no",
               f"--project={job}", "--pkgimages=existing", "--compiled-modules=existing"]
    for phase in ("resolve", "install", "precompile", "load", "test"):
        if julia_count():
            raise RuntimeError("Julia slots unavailable between phases")
        before = allocated_bytes(depot)
        phase_start = monotonic()
        path = work / f"{phase}.log"
        with path.open("x") as log:
            result = run_guarded([*command, str(runner), phase, str(package), artifact.get("tree", "")],
                                 root, 120, log=log, julia_count=julia_count, cwd=job, env=env)
        phases = report["phases"]
        phases[phase] = {"status": result, "wall_seconds": round(monotonic() - phase_start, 3),
                         "depot_delta_bytes": allocated_bytes(depot) - before}
        if result != "verified":
            break
        for line in path.read_text().splitlines():
            key, _, value = line.partition("=")
            if key in {"platform", "manifest_sha256"}:
                if key in report and report[key] != value:
                    raise RuntimeError(f"Different {key} after {phase}")
                report[key] = value
    report["wall_seconds"] = round(monotonic() - started, 3)
    report["depot_allocated_bytes"] = allocated_bytes(depot)
    (work / "receipt.json").write_text(json.dumps(report, indent=2) + "\n")
    print(work / "receipt.json")
    return int(any(row["status"] != "verified" for row in report["phases"].values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--zlib-archive", type=Path, help="Local archive matching the shipped macOS arm64 declaration")
    args = parser.parse_args()
    root = args.data_root.resolve()
    scratch = args.scratch.resolve()
    if not scratch.is_relative_to(root / "maintenance") or not (root / "SPACE_READY").is_file():
        parser.error("A Sandia maintenance path and SPACE_READY are required")
    with (root / "build-census/census.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise SystemExit(run(root, scratch, args.zlib_archive))
