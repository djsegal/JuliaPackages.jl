#!/usr/bin/env python3
"""Admit an exact bounded shard of a pinned full-registry queue."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile

from build_census import build_priority, build_targets, jobs, julia_count, registry_fingerprint, registry_snapshot
from census_capsule import (CURRENT_FULL_REGISTRY_SCOPE, FULL_REGISTRY_SCOPE, GENERAL, JOB_DISK_LIMIT, SOURCE_BUDGET,
                            JuliaSlotBusy, digest, run)
from census_packed import BuildPaused
from registry_census import fixture_registries
from storage_guard import STOP_AT


ORIGINAL = Path(__file__).resolve().parents[1] / "docs/evidence/1377zo/original-full-admission.json"
CURRENT = ORIGINAL.parents[1] / "1377zzb/current-full-admission.json"
READY = Path("maintenance/owner-after-1377zv-admission/sealed-ready-queue.json")
READY_SHA256 = "a3559a01b774cf7959d38168304271ab71401ea58d98a5577962f8435ecad207"
FULL_LEDGER = Path("build-census/offline-full/original")
SAN_DATA = Path("${JULIAPACKAGES_DATA}")


def current_admission_paths():
    return sorted(CURRENT.parent.parent.glob("*/current-full-admission*.json"))


def current_admissions():
    admissions = {}
    cohorts = {}
    for path in current_admission_paths():
        pin = json.loads(path.read_text())
        rows = pin.pop("cohort")
        generation = pin["registry_generation"]
        header = admissions.setdefault(generation, pin)
        if header != pin:
            raise ValueError(f"Conflicting admission authority for {generation}")
        cohort = cohorts.setdefault(generation, {})
        for row in rows:
            if cohort.setdefault(row["uuid"], row) != row:
                raise ValueError(f"Conflicting admission root for {generation}: {row['uuid']}")
    return {generation: dict(pin, cohort=list(cohorts[generation].values()))
            for generation, pin in admissions.items()}


def current_admission(active):
    return current_admissions().get(active)


def admission_files(root, pin):
    if active := pin.get("registry_generation"):
        from census_general import generation

        snapshot = root / "registry-current" / active
        if active != generation(root) or not (snapshot / "ready").is_file():
            raise ValueError("Current full-registry admission generation is no longer active")
        return snapshot / "registry.jsonl", snapshot / "build.tsv"
    return root / "registry-v3.jsonl", root / "build-queue.tsv"


def admit(root, uuids, pin=None):
    pin = pin or json.loads(ORIGINAL.read_text())
    census, queue = admission_files(root, pin)
    if (digest(census), digest(queue)) != (pin["registry_sha256"], pin["queue_sha256"]):
        raise ValueError("Census inputs differ from the admission pin")
    excluded = fixture_registries()
    registries = registry_snapshot(census, excluded)
    if (len(registries), registry_fingerprint(registries)) != (pin["registry_sets"], pin["registry_set_sha256"]):
        raise ValueError("Registry set differs from the admission pin")
    if pin.get("general_archive_sha256", registries[GENERAL]["sha256"]) != registries[GENERAL]["sha256"]:
        raise ValueError("General archive differs from the admission pin")
    roots = list(jobs(queue))
    identities = {uuid: (name, version) for name, uuid, version in roots}
    targets = build_targets(census, roots, excluded)
    if len(targets) != pin["eligible"] or not set(uuids) <= targets.keys():
        raise ValueError("Requested roots are outside the eligible queue")
    cohort = [
        {"name": identities[uuid][0], "uuid": uuid, "version": identities[uuid][1],
         "tree": targets[uuid]["tree"], "registry_uuid": targets[uuid]["registry"]}
        for uuid in uuids
    ]
    return pin, registries, cohort


def coordinate(row):
    return tuple(row[key] for key in ("uuid", "registry_uuid", "version", "tree"))


def receipt_paths(root, active=None):
    ledger = FULL_LEDGER if active is None else FULL_LEDGER.parent / "current" / active
    return sorted((root / ledger).glob("attempts/*/receipt.json"))


def all_receipt_paths(root):
    return receipt_paths(root) + sorted((root / FULL_LEDGER.parent / "current").glob("*/attempts/*/receipt.json"))


def current_ready(root, pin, limit):
    active = pin["registry_generation"]
    attempted, prior = set(), set()
    for path in sorted((root / FULL_LEDGER.parent / "current").glob("*/attempts/*/receipt.json")):
        ledger = attempted if path.parents[2].name == active else prior
        ledger.update(coordinate(row["request"]) for row in json.loads(path.read_text())["results"])
    ready = [row for row in pin["cohort"] if coordinate(row) not in attempted]
    priority = build_priority(root, root / "registry-current" / active / "dependencies.tsv")
    return sorted(ready, key=lambda row: (*priority(row["uuid"]), coordinate(row) in prior))[:limit]


def ready_rows(root):
    queue = root / READY
    if digest(queue) != READY_SHA256:
        raise ValueError("Source-ready queue differs from the reviewed pin")
    return json.loads(queue.read_text())["ready"]


def next_rows(root, limit, range_frontier=False, with_dependencies=False, alternate=False):
    attempted = {
        coordinate(row["request"])
        for path in receipt_paths(root)
        for row in json.loads(path.read_text())["results"]
    }
    selected = []
    priority = build_priority(root, root / "dependencies.tsv")
    for row in sorted(ready_rows(root), key=lambda row: priority(row["uuid"])):
        request = {**row, "registry_uuid": row["registry"]}
        if ((range_frontier and not row["range_frontier"])
                or (with_dependencies and not row["direct_and_weak_dependency_count"])
                or (alternate and row["registry"] == GENERAL)):
            continue
        if coordinate(request) not in attempted:
            selected.append(request)
            if len(selected) == limit:
                break
    return selected


def sync_receipt(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())
    # Persist the receipt rename and newly created attempt directory.
    for directory in path.parents[:5]:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("uuid", nargs="*", help="Explicit queued roots, including manual retries")
    parser.add_argument("--next", type=int, choices=range(1, 9), metavar="1-8",
                        help="Claim unattempted roots from the pinned source-ready queue")
    parser.add_argument("--range-frontier", action="store_true", help="Limit queue selection to validated root ranges")
    parser.add_argument("--with-dependencies", action="store_true", help="Limit queue selection to roots declaring dependencies")
    parser.add_argument("--alternate", action="store_true", help="Limit queue selection to non-General roots")
    parser.add_argument("--current", action="store_true", help="Select from the independently pinned active cohort")
    parser.add_argument("--scheduled-tail", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.scheduled_tail and (not args.current or args.next != 4):
        parser.error("The scheduled current tail admits a four-root shard")
    if bool(args.uuid) == bool(args.next) or ((args.range_frontier or args.with_dependencies or args.alternate) and not args.next):
        parser.error("Choose explicit roots or --next. Selection filters require --next.")
    if len(args.uuid) > 8 or len(set(args.uuid)) != len(args.uuid):
        parser.error("Pass up to eight distinct original queue UUIDs")
    if args.current and (args.range_frontier or args.with_dependencies or args.alternate):
        parser.error("The current cohort does not support selection filters")
    root = SAN_DATA
    if not root.is_relative_to(Path("${DATA_VOLUME}")) or not Path("${DATA_VOLUME}").is_mount() or not (root / "SPACE_READY").is_file():
        parser.error("Mounted Sandia and SPACE_READY required")
    with (root / "build-census/census.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(75, "Shared census lock is busy\n")
        fixture = root / "maintenance/1377zzzq-census-fixture"
        if args.next == 4 and not args.current and (fixture / "pending").exists():
            from runpy import run_path
            if julia_count() or shutil.disk_usage(root).free < STOP_AT + SOURCE_BUDGET + JOB_DISK_LIMIT:
                parser.exit(75, "Julia slot or Sandia reserve unavailable\n")
            (fixture / "pending").rename(fixture / "started")
            script = ORIGINAL.parents[1] / "1377zzzq/replay.py"
            run_path(str(script))["replay"](root, fixture, admit, current_admission, sync_receipt)
            (fixture / "started").rename(fixture / "complete")
        if args.current:
            from census_general import generation

            pin = current_admission(generation(root))
            if not pin:
                parser.exit(75, "The active generation has no verified current full-registry admission\n")
        else:
            pin = json.loads(ORIGINAL.read_text())
        active = pin.get("registry_generation")
        if args.current:
            admission_files(root, pin)
            if args.next:
                selected = current_ready(root, pin, args.next)
            else:
                admitted = {row["uuid"]: row for row in pin["cohort"]}
                if not set(args.uuid) <= admitted.keys():
                    parser.error("Requested roots are outside the verified current admission")
                selected = [admitted[uuid] for uuid in args.uuid]
        else:
            selected = (next_rows(root, args.next, args.range_frontier, args.with_dependencies, args.alternate)
                        if args.next else [])
        if args.next and not selected:
            print("No unattempted roots in this queue selection")
            return
        pin, registries, cohort = admit(root, args.uuid or [row["uuid"] for row in selected], pin)
        for request, candidate in zip(cohort, selected):
            if coordinate(request) != coordinate(candidate) or request["name"] != candidate["name"]:
                raise ValueError("Source-ready queue coordinate differs from admission")
            request.update({key: candidate[key] for key in ("archive_sha256", "project_blob")})
        if julia_count() or shutil.disk_usage(root).free < STOP_AT + SOURCE_BUDGET + JOB_DISK_LIMIT:
            parser.error("Julia slot or Sandia reserve unavailable")
        for registry in registries.values():
            if digest(root / "raw/registries" / Path(registry["archive"]).name) != registry["sha256"]:
                raise ValueError(f"Registry archive digest differs for {registry['uuid']}")
        attempts = root / (FULL_LEDGER.parent / "current" / active if active else FULL_LEDGER) / "attempts"
        attempts.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="shard-", dir=attempts))
        print(work, flush=True)
        general = registries[GENERAL]
        result = run(root, work, cohort, general["sha256"], False, True, (), general, {
            "scope": CURRENT_FULL_REGISTRY_SCOPE if active else FULL_REGISTRY_SCOPE,
            **({"registry_generation": active} if active else {}),
            "registry_set_sha256": pin["registry_set_sha256"],
            "eligible_roots": pin["eligible"],
            **({"scheduled_tail": True} if args.scheduled_tail else {}),
        }, resolver_registries=[registries[uuid] for uuid in sorted(registries) if uuid != GENERAL], packed=True)
        sync_receipt(work / "receipt.json")
        print(json.dumps(result["completed"]), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (BuildPaused, JuliaSlotBusy) as error:
        print(str(error), flush=True)
        raise SystemExit(75) from None
