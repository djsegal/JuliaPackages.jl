#!/usr/bin/env python3
"""Stage, run, compare and import exact census shards on anvil."""

import argparse
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

import census_campaign as campaign
import census_capsule as capsule
from census_full import coordinate, sync_receipt
from census_tiers import ANVIL, RESERVATION_SCOPE, reservation_path, reservation_paths, tier
from storage_guard import STOP_AT


FENCE = "loopback_denied_source_read_only_sibling_denied"
ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "docs/evidence/1377zzzq/fixture-baselines.json"
LEDGER = Path("build-census/anvil")


def write(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write("\n")


def read(path):
    return json.loads(path.read_bytes())


def require_space(root):
    if shutil.disk_usage(root).free < STOP_AT:
        raise RuntimeError(f"Census disk floor crossed: {root}")


def fixture(root, active, registries, output):
    baseline, shards = {}, []
    fingerprint = campaign.registry_fingerprint(registries)
    for entry in read(FIXTURE):
        name = entry["name"]
        source = root / "build-census/offline-full/current" / active / "attempts" / name / "receipt.json"
        if capsule.digest(source) != entry["sha256"]:
            raise ValueError(f"Frozen macOS baseline changed: {name}")
        receipt = read(source)
        if receipt["registry_set_sha256"] != fingerprint:
            raise ValueError(f"Registry authority differs from the frozen fixture: {name}")
        baseline[name] = receipt["results"]
        shards.append({"name": name, "full": True, "rows": [r["request"] for r in receipt["results"]]})
    keys = [coordinate(row) for shard in shards for row in shard["rows"]]
    if len(keys) != 20 or len(set(keys)) != 20:
        raise ValueError("Frozen fixture must contain 20 unique roots")
    write(output / "fixture.json", dict(generation=active, registries=registries, chunks=[shards]))
    write(output / "macos.json", baseline)


def production_plan(root, size, maximum=None, leave_macos=0, only=None):
    if size < 1 or leave_macos < 0 or (maximum is not None and maximum < 0):
        raise ValueError("Invalid production batch sizing")
    active = campaign.generation(root)
    rows, registries = campaign.plan(root, active)
    policy = campaign.TierLedger(root, active, rows, set())
    outcomes = policy.status()
    # A carried failure still counts, and is re-attempted at the new generation.
    stale = policy.stale()
    pending = [row for row in rows if tier(policy.counts.get(row["uuid"], 0)) == 1
               and (coordinate(row) not in outcomes or coordinate(row) in stale)]
    in_flight = {coordinate(row) for path in (root / campaign.CAMPAIGN).glob("*/attempts/*/admission.json")
                 if not path.with_name("receipt.json").is_file() and not path.with_name("receipt-conflict.json").is_file()
                 for row in read(path)[2]}
    # The laptop starts at the front of the queue. Anvil starts at the other end.
    pending = [row for row in pending[leave_macos:] if coordinate(row) not in in_flight]
    pending = list(reversed(pending))[:maximum]
    if only is not None:
        pending = [row for row in pending if list(coordinate(row)) in only]
    shards = []
    for full in (False, True):
        group = [row for row in pending if (row["registry_uuid"] != capsule.GENERAL) == full]
        for offset in range(0, len(group), 4):
            shards.append(dict(name=f"shard-{len(shards):04d}", full=full, rows=group[offset:offset + 4]))
    chunks = [shards[offset:offset + size] for offset in range(0, len(shards), size)]
    return dict(generation=active, registries=registries, chunks=chunks)


def reserve(root, output, size, maximum, leave_macos, only=None):
    require_space(root)
    with (root / "build-census/census.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan = production_plan(root, size, maximum, leave_macos, only)
        path = reservation_path(root, plan["generation"])
        if plan["chunks"]:
            summary = read(root / campaign.CAMPAIGN / "latest.json")
            if (summary.get("anvil_reservation_scope") != RESERVATION_SCOPE
                    or summary["registry_generation"] != plan["generation"]):
                raise RuntimeError("The live laptop campaign has yet to load this registry generation with Anvil admissions")
            path.parent.mkdir(parents=True, exist_ok=True)
            if reservation_paths(root):
                raise RuntimeError("An existing Anvil reservation must finish first")
        write(output, plan)
        if plan["chunks"]:
            # The plan and the live admission record name the same immutable bytes.
            os.link(output, path)
            sync_receipt(path)


def release_reservation(root, plan_path):
    plan = read(plan_path)
    if not plan["chunks"]:
        return
    path = reservation_path(root, plan["generation"])
    with (root / "build-census/census.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if read(path) != plan:
            raise ValueError("Current reservation belongs to another batch")
        released = path.with_name(f"released-{capsule.digest(path)}.json")
        if released.exists():
            raise ValueError("Reservation was already archived")
        path.rename(released)
        sync_receipt(released)


def stage(root, output):
    from runpy import run_path
    require_space(root)
    output.mkdir()
    active = run_path(str(FIXTURE.with_name("replay.py")))["GENERATION"]
    _, registries = campaign.plan(root, active)
    fixture(root, active, registries, output)
    stage_registries(root, {"registries": registries}, output / "raw/registries")


def stage_registries(root, plan, raw):
    require_space(root)
    raw.mkdir(parents=True, exist_ok=True)
    checksums = {}
    with TemporaryDirectory(prefix=".registry-", dir=raw) as temporary:
        for entry in plan["registries"].values():
            relative = Path(entry["archive"]).name
            if not relative.endswith(".tar.gz") or any(char.isspace() for char in relative):
                raise ValueError(f"Unsafe registry archive name: {relative}")
            target = raw / relative
            staging = target
            if not target.is_file():
                staging = Path(temporary) / relative
                shutil.copyfile(root / "raw/registries" / relative, staging)
            if capsule.digest(staging) != entry["sha256"]:
                raise ValueError(f"Registry checksum changed: {relative}")
            if staging != target:
                staging.rename(target)
            checksums[relative] = entry["sha256"]
    return checksums


def verify_linux_fence(prefix, source, job, sibling, environment):
    source_file = source / "cache-marker"
    source_file.write_text("sealed")
    sibling.write_text("sibling")
    check = """
import errno, pathlib, socket, sys
source, sibling, writable = map(pathlib.Path, sys.argv[1:4])
assert source.read_text() == "sealed"
writable.write_text("writable")
for action in (lambda: source.write_text("changed"), sibling.read_text,
               lambda: sibling.write_text("changed")):
    try:
        action()
    except PermissionError:
        pass
    else:
        raise RuntimeError("Census filesystem fence permitted access")
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[4])), timeout=2)
except OSError as error:
    assert error.errno == errno.ENETUNREACH
else:
    raise RuntimeError("Census network fence permitted a connection")
"""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with (job / "isolation.log").open("x") as log:
            subprocess.run([*prefix, "/usr/bin/python3", "-c", check, str(source_file), str(sibling),
                            str(job / "write-proof"), str(listener.getsockname()[1])],
                           env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=10, check=True)


def linux_producer(root, work, plan, shard, fence):
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise RuntimeError("Anvil producer requires x86_64 Linux")
    require_space(root)
    rows = shard["rows"]
    registries = plan["registries"]
    general = registries[capsule.GENERAL]
    others = [registries[key] for key in sorted(registries) if key != capsule.GENERAL] if shard["full"] else []
    production = dict(scope=campaign.CURRENT_FULL_REGISTRY_SCOPE if others else "campaign_1377zzzs",
                      registry_generation=plan["generation"], coverage_policy=capsule.COVERAGE_POLICY,
                      registry_set_sha256=campaign.registry_fingerprint(registries if others else {capsule.GENERAL: general}),
                      campaign_queue="heavy" if not plan.get("fixture") else "normal",
                      skip_empty_artifact_scan=True)

    def prefix(runner, job):
        return [str(fence), str(job), str(runner.sealed), str(work / "registries"), str(runner.julia)]

    def linux_digest(path):
        # The shared runner names the macOS libraries when recording provenance.
        target = path.with_suffix(".so") if path.suffix == ".dylib" else path
        return capsule_digest(target)

    def phase(command, data, name, *, selector=False, timeout=capsule.PHASE_TIMEOUT, **kwargs):
        # Each Slurm element owns its Julia processes and runs one capsule at a time.
        return capsule.run_guarded(command, data, timeout, **kwargs), 0

    capsule_digest = capsule.digest
    with patch.object(capsule.CapsuleRun, "prefix", prefix), patch.multiple(
            capsule, digest=linux_digest, managed_phase=phase, verify_policy=verify_linux_fence):
        receipt = capsule.run_capsule(root, work, rows, general["sha256"], True, True, (), general, production,
                                      resolver_registries=others, scratch=work, managed=True)
    fence_sha = capsule.digest(fence)
    for row in receipt["results"]:
        row.update(platform=ANVIL, profile_sha256=fence_sha)
        if environment := row.get("runtime_identity", {}).get("environment"):
            environment.pop("macos", None)
            environment.update(platform=ANVIL, profile_sha256=fence_sha)
    receipt.update(platform=ANVIL, profile_sha256=fence_sha,
                   registry_generation=plan["generation"], fence=FENCE)
    return receipt


DIAGNOSTIC_LOG_LIMIT = 64 * 1024


def _persist_diagnostic_log(work, source, destination, relative):
    if source.is_symlink() or not source.is_file():
        return None
    resolved = source.resolve()
    if not resolved.is_relative_to(work):
        return None
    raw = resolved.read_bytes()
    truncated = len(raw) > DIAGNOSTIC_LOG_LIMIT
    if truncated:
        prefix = f"[truncated to last {DIAGNOSTIC_LOG_LIMIT} bytes]\n".encode()
        raw = prefix + raw[-DIAGNOSTIC_LOG_LIMIT:]
    target = destination / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return {"path": str(relative), "sha256": capsule.digest(target), "bytes": len(raw), "truncated": truncated}


def _collect_failure_diagnostics(work, destination, receipt):
    non_verified = [row for row in receipt["results"] if row.get("status") != "verified"]
    if not non_verified:
        return
    shared_logs = []
    for candidate in sorted((work / "resolver").glob("*.log")) + [work / "fence/isolation.log"]:
        if candidate.is_file() and not candidate.is_symlink():
            rel = Path("diagnostics") / candidate.relative_to(work)
            if entry := _persist_diagnostic_log(work, candidate, destination, rel):
                shared_logs.append(entry)
    for row in non_verified:
        entries = list(shared_logs)
        if job_name := row.get("job"):
            job_dir = work / job_name
            if job_dir.is_dir() and not job_dir.is_symlink() and job_dir.resolve().is_relative_to(work):
                for candidate in sorted(job_dir.glob("*.log")):
                    rel = Path(job_name) / candidate.name
                    if entry := _persist_diagnostic_log(work, candidate, destination, rel):
                        entries.append(entry)
        if entries:
            row["diagnostic_logs"] = entries


def execute(root, plan, index, output, producer, *, repetitions=1):
    if repetitions not in (1, 2):
        raise ValueError("Expected one production run or two fixture runs")
    require_space(root)
    output.mkdir(parents=True, exist_ok=False)
    shards = plan["chunks"][index]
    all_keys = [coordinate(row) for shard in shards for row in shard["rows"]]
    if not all_keys or len(all_keys) != len(set(all_keys)):
        raise campaign.LedgerConflict("Empty task or duplicate root admission")
    for run in range(repetitions):
        for shard in shards:
            with TemporaryDirectory(prefix="capsule-", dir=output.parent) as tmp:
                work = Path(tmp).resolve()
                try:
                    receipt = producer(root, work, plan, shard)
                except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                    for log in (work / "fence/isolation.log", work / "resolver/resolve.log"):
                        if log.is_file():
                            print(f"{log.name}: {log.read_text(errors='replace')[-4000:]}", flush=True)
                    raise
                campaign.check_receipt(work, receipt, {coordinate(row) for row in shard["rows"]})
                destination = output / str(run) / shard["name"]
                destination.mkdir(parents=True)
                for row in receipt["results"]:
                    if row["status"] != "verified":
                        continue
                    relative = Path(row["job"]) / "Manifest.toml"
                    manifest = (work / relative).resolve()
                    if not manifest.is_relative_to(work) or capsule.digest(manifest) != row["phases"]["install"]["manifest_after"]:
                        raise ValueError("Verified installed manifest is missing or changed")
                    target = destination / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(manifest, target)
                _collect_failure_diagnostics(work, destination, receipt)
                write(destination / "receipt.json", receipt)


def sealed(row):
    fields = ("status", "reason_code", "deferred_lazy_artifacts", "registry_authorities", "resolved_manifest_sha256")
    return {key: row.get(key) for key in fields} | {
        "request": row["request"],
        "sources": [{key: value for key, value in source.items()
                     if key not in ("archive_bytes", "archive_sha256", "cache")} for source in row.get("sources", ())],
        "artifacts": [{key: artifact[key] for key in ("tree", "sha256", "declared_url")}
                      for artifact in row.get("artifacts", ())],
        "verified_phases": {phase: {key: outcome.get(key) for key in ("status", "manifest_before", "manifest_after")}
                            for phase, outcome in row["phases"].items()},
    }


def compared(before, after):
    left = {coordinate(row["request"]): row for row in before}
    right = {coordinate(row["request"]): row for row in after}
    if len(left) != len(before) or len(right) != len(after) or left.keys() != right.keys():
        raise campaign.LedgerConflict("Fixture lost a root or admitted a root twice")
    differences = {}
    for key, row in left.items():
        a, b = sealed(row), sealed(right[key])
        delta = {field: {"mac_or_first": a[field], "linux_or_second": b[field]}
                 for field in a if a[field] != b[field]}
        if delta:
            differences[row["request"]["name"]] = delta
    return differences


def score(plan, baseline, output):
    with_linux = {}
    deterministic = {}
    verified = Counter()
    for shard in plan["chunks"][0]:
        name = shard["name"]
        mac = baseline[name]
        linux = [read(output / str(run) / name / "receipt.json")["results"] for run in range(2)]
        deterministic.update(compared(*linux))
        with_linux.update(compared(mac, linux[0]))
        for rows in linux:
            verified.update(row["status"] for row in rows)
    return dict(determinism_matches=20 - len(deterministic), determinism_differences=deterministic,
                cross_platform_differences=with_linux,
                linux_outcomes_across_both_runs=verified)


def import_task(root, plan, index, output, *, evaluation_only=False):
    require_space(root)
    active = plan["generation"]
    shards = plan["chunks"][index]
    expected = [coordinate(row) for shard in shards for row in shard["rows"]]
    if len(expected) != len(set(expected)):
        raise campaign.LedgerConflict("Duplicate root in task admission")
    captures = []
    expected_files = {output / "0" / shard["name"] / "receipt.json" for shard in shards}
    if set(output.glob("*/*/receipt.json")) != expected_files:
        raise campaign.LedgerConflict("Lost or unexpected shard output")
    for shard in shards:
        source = output / "0" / shard["name"]
        capture = source / "receipt.json"
        receipt = read(capture)
        keys = {coordinate(row) for row in shard["rows"]}
        campaign.check_receipt(source, receipt, keys)
        if (receipt["fence"], receipt["platform"], receipt["registry_generation"]) != (FENCE, ANVIL, active):
            raise ValueError(f"Invalid anvil receipt provenance: {capture}")
        for row in receipt["results"]:
            if row["platform"] != ANVIL:
                raise ValueError(f"Invalid anvil root platform: {capture}")
            if row["status"] == "verified":
                manifest = (source / row["job"] / "Manifest.toml").resolve()
                if not manifest.is_relative_to(source.resolve()) or capsule.digest(manifest) != row["phases"]["install"]["manifest_after"]:
                    raise ValueError(f"Invalid installed manifest: {capture}")
        captures.append((source, capsule.digest(capture), keys))
    if evaluation_only:
        return len(captures)
    ledger = root / LEDGER / active / "attempts"
    ledger.mkdir(parents=True, exist_ok=True)
    count = 0
    with (root / "build-census/census.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require_space(root)
        already = campaign.prior_results(root, active, set(expected), per_platform=True)
        for source, checksum, keys in captures:
            target = ledger / checksum
            if target.is_dir() and capsule.digest(target / "receipt.json") == checksum:
                continue
            if any((key, ANVIL) in already for key in keys):
                raise campaign.LedgerConflict(f"Duplicate anvil admission in {source}")
        for source, checksum, keys in captures:
            target = ledger / checksum
            if target.is_dir():
                continue
            with TemporaryDirectory(prefix=".receive-", dir=ledger.parent) as temporary:
                staging = Path(temporary) / checksum
                shutil.copytree(source, staging)
                if capsule.digest(staging / "receipt.json") != checksum:
                    raise ValueError(f"Receipt copy checksum mismatch: {source}")
                staging.rename(target)
                sync_receipt(target / "receipt.json")
            count += len(keys)
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, args in {
        "stage": ("root", "output"), "plan": ("root", "output"), "reserve": ("root", "output"),
        "release": ("root", "plan"), "stage-registries": ("root", "plan", "output"), "run": ("root", "plan", "index", "output", "fence"),
        "score": ("plan", "baseline", "output"), "import": ("root", "plan", "index", "output"),
    }.items():
        sub = commands.add_parser(command)
        for name in args:
            sub.add_argument(name, type=int if name == "index" else Path)
        if command in {"plan", "reserve"}:
            sub.add_argument("--shards-per-task", type=int, default=8)
            sub.add_argument("--limit", type=int)
            sub.add_argument("--leave-macos", type=int, default=0)
            sub.add_argument("--only", type=lambda path: read(Path(path)), help="JSON list of root coordinates")
        if command == "run":
            sub.add_argument("--fixture", action="store_true")
    args = parser.parse_args()
    if args.command == "stage":
        stage(args.root, args.output)
    elif args.command == "plan":
        write(args.output, production_plan(args.root, args.shards_per_task, args.limit, args.leave_macos, args.only))
    elif args.command == "reserve":
        reserve(args.root, args.output, args.shards_per_task, args.limit, args.leave_macos, args.only)
    elif args.command == "release":
        release_reservation(args.root, args.plan)
    elif args.command == "stage-registries":
        for name, checksum in sorted(stage_registries(args.root, read(args.plan), args.output).items()):
            print(f"{checksum}  {name}")
    elif args.command == "run":
        plan = read(args.plan) | {"fixture": args.fixture}
        producer = lambda root, work, plan, shard: linux_producer(root, work, plan, shard, args.fence)
        execute(args.root, plan, args.index, args.output, producer, repetitions=2 if args.fixture else 1)
    elif args.command == "import":
        print(import_task(args.root, read(args.plan), args.index, args.output))
    else:
        result = score(read(args.plan), read(args.baseline), args.output)
        print(json.dumps(result, indent=2))
        return int(result["determinism_matches"] != 20 or bool(result["cross_platform_differences"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
