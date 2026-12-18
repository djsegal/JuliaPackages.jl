#!/usr/bin/env python3
"""Resume a sequential build census on an isolated Julia worker."""
import argparse
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from statistics import median, quantiles
import subprocess
import sys
import tarfile
from time import monotonic, time
import tomllib
from uuid import UUID


from registry_census import REGISTRY_FILES, fixture_registries
from storage_guard import STOP_AT, run_guarded
ROOT = Path(__file__).resolve().parents[1]
FIRST_TRANCHE_SIZE = 20
GENERAL = "23338594-aafe-5451-b93e-139f81909106"
RETRY_SECONDS = 86400


def julia_count(*, excluding_children_of=()):
    running = julia_pids()
    if excluding_children_of:
        drivers = julia_pids(excluding_children_of)
        running -= drivers
        if drivers:
            running -= julia_pids(drivers)
    return len(running)


def julia_pids(parents=()):
    command = ["pgrep", "-x"]
    if parents:
        command.extend(["-P", ",".join(map(str, parents))])
    result = subprocess.run([*command, "julia"], capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise RuntimeError("Unable to count running Julia processes")
    return set(result.stdout.splitlines())


def jobs(queue):
    with queue.open() as stream:
        for index, line in enumerate(stream):
            name, uuid, version = line.rstrip("\n").split("\t")
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
                raise ValueError(f"Invalid package name on row {index + 1}")
            if not re.fullmatch(r"[\dA-Za-z.+-]+", version):
                raise ValueError(f"Invalid version on row {index + 1}")
            yield name, str(UUID(uuid)), version


def build_priority(root, dependencies):
    observations = root / "downloads.json"
    downloads = json.loads(observations.read_text())["counts"] if observations.is_file() else {}
    with_dependencies = {}
    if dependencies.is_file():
        with dependencies.open() as stream:
            for line in stream:
                depender, dependee = line.rstrip("\n").split("\t")
                with_dependencies.setdefault(dependee, set()).add(depender)
    return lambda uuid: (-downloads.get(uuid, 0), -len(with_dependencies.get(uuid, ())))


def build_targets(census, queue, excluded=()):
    versions = {uuid: version for _, uuid, version in queue}
    targets = {}
    with census.open() as stream:
        for package in map(json.loads, stream):
            uuid = package["uuid"]
            if uuid not in versions:
                continue
            claims = []
            for entry in package["registrations"]:
                registry = entry["registry"]
                if registry["uuid"] in excluded:
                    continue
                release = entry["versions"].get(versions[uuid], {})
                tree = release.get("git-tree-sha1", "")
                if not release.get("yanked") and re.fullmatch(r"[a-f0-9]{40}", tree):
                    claims.append((registry["uuid"], registry["sha256"], tree))
            if claims:
                registry, checksum, tree = next((claim for claim in claims if claim[0] == GENERAL), claims[0])
                targets[uuid] = {"registry": registry, "registry_sha256": checksum, "tree": tree}
    return targets


def receipt_scope(observation, job, julia, target):
    name, uuid, version = job
    if [observation.get(key) for key in ("name", "uuid", "version", "julia")] != [name, uuid, version, julia]:
        return "identity_mismatch"
    if not target or not observation.get("source_tree"):
        return "version_only"
    if observation["source_tree"] != target["tree"]:
        return "tree_conflict"
    if observation.get("resolved_version") != version or not re.fullmatch(r"[a-f0-9]{64}", observation.get("manifest_sha256") or ""):
        return "incomplete_manifest"
    return "exact_tree_matched"


def terminal_outcome(observation, job, julia, target, registry_set):
    scope = receipt_scope(observation, job, julia, target)
    if observation.get("target") != target or observation.get("registry_set_sha256") != registry_set:
        return None
    if scope == "exact_tree_matched" and observation.get("load") is True:
        return scope
    if (scope == "version_only" and target
            and observation.get("failure_phase") == "install"
            and observation.get("failure_class") == "dependency_resolution"):
        return "resolver_rejected"


def read_receipt(path):
    try:
        result = json.loads(path.read_text())
        return result if isinstance(result, dict) else {}
    except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
        return {}


def receipt_history(directory):
    history = {}
    for path in sorted(directory.joinpath("history").glob("*.json")):
        stem, _, digest = path.stem.rpartition("-")
        if re.fullmatch(r"[a-f0-9]{64}", digest):
            history.setdefault(stem, []).append(path)
    return history


def matching_outcome(path, history, job, julia, target, registry_set):
    for candidate in (path, *history.get(path.stem, ())):
        if outcome := terminal_outcome(read_receipt(candidate), job, julia, target, registry_set):
            return outcome


def registry_snapshot(census, excluded):
    registries = {}
    with census.open() as stream:
        for line in stream:
            for registration in json.loads(line)["registrations"]:
                registry = registration["registry"]
                if registry["uuid"] not in excluded:
                    registries[registry["uuid"]] = registry
    return registries


def registry_fingerprint(registries):
    checksums = {uuid: registry["sha256"] for uuid, registry in registries.items()}
    return sha256(json.dumps(checksums, sort_keys=True).encode()).hexdigest()


def prepare_registries(root, depot, registries, shared):
    """Make pinned registries available to the isolated Pkg resolver."""
    for uuid, registry in registries.items():
        target = depot / "registries" / str(UUID(uuid))
        shared_target = shared / "registries" / str(UUID(uuid))
        if (target / ".snapshot").is_file() and (target / ".snapshot").read_text() == registry["sha256"]:
            continue
        if target != shared_target and (shared_target / ".snapshot").is_file() and (shared_target / ".snapshot").read_text() == registry["sha256"]:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(shared_target, target_is_directory=True)
            continue
        archive = root / "raw/registries" / Path(registry["archive"]).name
        with archive.open("rb") as source:
            if file_digest(source, "sha256").hexdigest() != registry["sha256"]:
                raise ValueError(f"{archive.name}: registry checksum mismatch")
        if target.exists():
            raise ValueError(f"{target}: registry snapshot already exists with different provenance")
        partial = target.with_suffix(".partial")
        with tarfile.open(archive, "r|*") as source:
            for member in source:
                path = PurePosixPath(member.name)
                if not member.isfile() or path.name not in REGISTRY_FILES:
                    continue
                relative = path.parts[1:]
                if path.is_absolute() or ".." in relative or not relative:
                    raise ValueError(f"{archive.name}: invalid registry path")
                if shutil.disk_usage(root).free < STOP_AT:
                    raise OSError("Reached the build-census disk floor while preparing registries")
                output = partial.joinpath(*relative)
                output.parent.mkdir(parents=True, exist_ok=True)
                with source.extractfile(member) as stream, output.open("wb") as file:
                    shutil.copyfileobj(stream, file)
        with (partial / "Registry.toml").open("rb") as stream:
            if tomllib.load(stream)["uuid"] != uuid:
                raise ValueError(f"{archive.name}: registry UUID mismatch")
        (partial / ".snapshot").write_text(registry["sha256"])
        partial.rename(target)


class AllocationError(Exception):
    """Disk usage could not be measured safely."""


def allocated_bytes(*paths):
    command = ["du", "-sk", *map(str, paths)]
    environment = {**os.environ, "LC_ALL": "C"}
    # BSD du writes "du: <path>: ..."; GNU du writes "du: cannot access '<path>': ..." or, for a directory
    # removed between stat and open, "du: cannot read directory '<path>': ...".
    descendants = tuple(prefix + str(path).rstrip('/') + "/" for path in paths
                        for prefix in ("du: ", "du: cannot access '", "du: cannot read directory '"))
    for attempt in range(3):
        try:
            measurement = subprocess.run(command, env=environment, capture_output=True, text=True, check=True)
            output = measurement.stdout
        except subprocess.CalledProcessError as error:
            diagnostics = (error.stderr or "").splitlines()
            if error.returncode == 1 and diagnostics and all(
                    line.startswith(descendants) and line.endswith(": No such file or directory")
                    for line in diagnostics):
                # A file vanished while du walked the tree: measure again, then accept the last total.
                if attempt < 2:
                    continue
                output = error.stdout
            elif (error.returncode == 1 and diagnostics and
                  all(line.endswith(": Interrupted system call") for line in diagnostics) and attempt < 2):
                continue
            else:
                raise AllocationError(error.stderr.strip() if error.stderr else str(error)) from error
        except (OSError, UnicodeError) as error:
            raise AllocationError(str(error)) from error
        try:
            totals = [int(line.split(maxsplit=1)[0]) for line in output.splitlines()]
            if len(totals) != len(paths) or any(total < 0 for total in totals):
                raise ValueError("Missing or invalid disk usage totals")
            return sum(totals) * 1024
        except (ValueError, IndexError, AttributeError) as error:
            raise AllocationError(str(error)) from error


def record_first_tranche(path, tranche, result, elapsed, storage_paths):
    row = json.loads(result.read_text())
    with result.open("rb") as stream:
        checksum = file_digest(stream, "sha256").hexdigest()
    tranche["attempts"].append({
        **{key: row.get(key) for key in ("uuid", "version", "install", "precompile", "load", "test",
                                        "failure_phase", "failure_class")},
        "result_sha256": checksum, "elapsed_seconds": round(elapsed, 3),
    })
    tranche["last_finished_unix"] = time()
    if len(tranche["attempts"]) == FIRST_TRANCHE_SIZE:
        tranche["allocated_bytes_after"] = allocated_bytes(*storage_paths)
        durations = [attempt["elapsed_seconds"] for attempt in tranche["attempts"]]
        wall = tranche["last_finished_unix"] - tranche["started_unix"]
        tranche["summary"] = {
            "median_seconds": median(durations),
            "p90_seconds": round(quantiles(durations, n=10, method="inclusive")[-1], 3),
            "wall_seconds": round(wall, 3),
            "attempts_per_wall_day": round(len(durations) * 86400 / wall, 2),
            "timeout_count": sum(attempt["failure_class"] == "timeout" for attempt in tranche["attempts"]),
            "added_allocated_bytes": tranche["allocated_bytes_after"] - tranche["allocated_bytes_before"],
        }
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(tranche, indent=2) + "\n")
    partial.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("queue", type=Path)
    parser.add_argument("--julia", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--julia-version", required=True)
    parser.add_argument("--wait-for-mirror", action="store_true")
    worker = parser.add_mutually_exclusive_group(required=True)
    worker.add_argument("--sandbox-profile", type=Path)
    worker.add_argument("--isolated-worker", action="store_true",
                        help="Confirm this worker has no personal credentials or private mounts")
    args = parser.parse_args()
    root = args.data_root.resolve()
    if not (root / "SPACE_READY").is_file():
        parser.exit(2, "Waiting for SPACE_READY\n")
    if args.wait_for_mirror:
        receipt = root / "scheduled-mirror.json"
        mirror = json.loads(receipt.read_text()) if receipt.is_file() else {}
        if not mirror.get("first_pass_finished") and mirror.get("state") not in {"complete", "partial"}:
            parser.exit(0, "Waiting for the mirror pass to finish\n")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", args.julia_version):
        parser.error("--julia-version must be a stable Julia release")
    if (args.wait_for_mirror and args.julia_version == "1.13.5"
            and root == Path(os.environ.get("JULIAPACKAGES_DATA", "data")).resolve()
            and (root / "build-census/campaign-1377zzzs/enabled").is_file()):
        from census_campaign import run_campaign
        return run_campaign(root)
    # The reviewed offline pilot is separate. Neither legacy execution switch
    # proves that a production target has a sealed, complete offline input.
    parser.exit(0, "Census admission closed: verified offline production inputs required\n")
    output = root / "build-census" / f"julia-{args.julia_version}"
    output.mkdir(parents=True, exist_ok=True)
    with (output.parent / "census.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        return run(args, root, output, mirror if args.wait_for_mirror else {})


def run(args, root, output, mirror):
    queue = list(jobs(args.queue))
    census = root / "registry-v3.jsonl"
    excluded = fixture_registries()

    def build_plan(census, requested):
        targets = build_targets(census, requested, excluded)
        registries = registry_snapshot(census, excluded)
        return targets, registries, registry_fingerprint(registries)

    targets, registries, registry_set = build_plan(census, queue)
    history = receipt_history(output)

    def completed(job):
        _, uuid, version = job
        if uuid not in targets:
            return True
        path = output / f"{uuid}-{version}.json"
        return matching_outcome(path, history, job, args.julia_version, targets[uuid], registry_set) is not None

    generation = None
    feed = root / "maintenance/general-feed.json"
    if args.wait_for_mirror and feed.is_file() and all(map(completed, queue)):
        active = json.loads(feed.read_text()).get("active")
        if active and mirror.get("inventory") == f"registry-current/{active}/registry.jsonl" and mirror.get("state") in {"complete", "partial"}:
            generation = root / "registry-current" / active
            census = generation / "registry.jsonl"
            queue = list(jobs(generation / "build.tsv"))
            targets, registries, registry_set = build_plan(census, queue)
    clean_environment = None
    tranche = None
    if args.sandbox_profile:
        depot = root / "depot"
        shared = depot / "build-census"
        worker_depot = shared / "generations" / registry_set
        if all(map(completed, queue)):
            return
        worker_depot.mkdir(parents=True, exist_ok=True)
        prepare_registries(root, worker_depot, registries, shared)
        clean_environment = {
            "PATH": "/usr/bin:/bin",
            "TMPDIR": str(output),
            "JULIA_DEPOT_PATH": f"{worker_depot}:{shared}:{depot}",
            "JULIA_SSL_CA_ROOTS_PATH": "/private/etc/ssl/cert.pem",
            "JULIA_PKG_PRECOMPILE_AUTO": "0",
            "JULIA_PKG_GC_AUTO": "false",
            "JULIA_NUM_PRECOMPILE_TASKS": "1",
            "JULIAPACKAGES_PIN_REGISTRIES": "1",
            "JULIAPACKAGES_BUILD_CACHE_MODE": "isolated_shared_depot",
        }
        if args.wait_for_mirror and not generation:
            tranche_path = output.parent / f"first-tranche-julia-{args.julia_version}.json"
            storage_paths = (output, worker_depot)
            if tranche_path.is_file():
                tranche = json.loads(tranche_path.read_text())
            else:
                with args.queue.open("rb") as stream:
                    queue_checksum = file_digest(stream, "sha256").hexdigest()
                tranche = {"queue_sha256": queue_checksum, "julia": args.julia_version,
                           "started_unix": time(), "allocated_bytes_before": allocated_bytes(*storage_paths),
                           "target_attempts": FIRST_TRANCHE_SIZE, "attempts": []}
    for job in queue:
        name, uuid, version = job
        target = targets.get(uuid)
        result = output / f"{uuid}-{version}.json"
        if not target or completed(job):
            continue
        previous = read_receipt(result)
        if (previous.get("target") == target and previous.get("registry_set_sha256") == registry_set
                and time() - result.stat().st_mtime < RETRY_SECONDS):
            continue
        if shutil.disk_usage(root).free < STOP_AT:
            print("Reached the build-census disk floor", file=sys.stderr)
            return 2
        if julia_count():
            print("The Julia process slots are in use", file=sys.stderr)
            return 2
        attempt = output / f"{uuid}-{version}-{time():.6f}.attempt"
        command = [
            str(args.julia.resolve()), f"--project={ROOT}", "--startup-file=no",
            str(ROOT / "bin/build_probe.jl"), name, uuid, version,
            str(output / f"environment-{attempt.stem}"), str(attempt),
        ]
        if args.sandbox_profile:
            command = ["/usr/bin/sandbox-exec", "-f", str(args.sandbox_profile.resolve()), *command]
        started = monotonic()
        with attempt.with_suffix(".log").open("x") as log:
            failure = run_guarded(command, root, args.timeout, log=log, julia_count=julia_count,
                                  cwd=output, env=clean_environment)
        if failure in {"disk_floor", "julia_limit"}:
            print(f"Build census paused: {failure}", file=sys.stderr)
            return 2
        observation = read_receipt(attempt)
        if not observation:
            observation = {"name": name, "uuid": uuid, "version": version, "julia": args.julia_version,
                           "failure_class": "missing_result" if failure == "verified" else failure}
        if result.is_file():
            history = output / "history"
            history.mkdir(exist_ok=True)
            with result.open("rb") as stream:
                checksum = file_digest(stream, "sha256").hexdigest()
            historical = history / f"{result.stem}-{checksum}.json"
            if not historical.exists():
                historical_partial = historical.with_suffix(".partial")
                shutil.copy2(result, historical_partial)
                historical_partial.replace(historical)
        partial = result.with_suffix(".partial")
        partial.write_text(json.dumps({**observation, "target": target,
                                       "registry_set_sha256": registry_set,
                                       "source_scope": receipt_scope(observation, job, args.julia_version, target)}) + "\n")
        partial.replace(result)
        if tranche is not None and len(tranche["attempts"]) < FIRST_TRANCHE_SIZE:
            record_first_tranche(tranche_path, tranche, result, monotonic() - started, storage_paths)


if __name__ == "__main__":
    sys.exit(main())
