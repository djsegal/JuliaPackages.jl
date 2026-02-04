#!/usr/bin/env python3
"""Retain content-addressed catalog snapshots and UUID changes on Sandia."""
import argparse
from datetime import datetime, timezone
import gzip
from hashlib import file_digest, sha256
from heapq import nlargest
import json
import os
from pathlib import Path
import re
import shutil

from storage_guard import STOP_AT
from registry_census import public_url
from compose_catalog import GENERAL


def records(path):
    reader = gzip.open if path.suffix == ".gz" else Path.open
    with reader(path, "rb") as stream:
        for line in stream:
            yield json.loads(line)["uuid"], line


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def dated_releases(archive):
    seen = set()
    for uuid, line in records(archive):
        package = json.loads(line)
        origin = package.get("registry_origin", package)
        release = (origin.get("forge") or {}).get("latestRelease") or {}
        url = public_url(release.get("url"))
        tag = release.get("tagName")
        date = release.get("publishedAt")
        if not (url and tag and date) or url in seen or origin.get("subdir"):
            continue
        try:
            stamp = datetime.fromisoformat(date)
            if stamp.tzinfo is None:
                continue
        except ValueError:
            continue
        seen.add(url)
        yield {"uuid": uuid, "name": package.get("name"), "tag": tag, "source": url,
               "published_at": stamp.astimezone(timezone.utc).isoformat()}


def runtime_milestones(package):
    coordinates = {(entry["registry"]["uuid"], version, release.get("git-tree-sha1"))
                   for entry in package.get("registrations", []) for version, release in entry["versions"].items()}
    keys = ("uuid", "name", "version", "tree", "registry", "registry_name", "julia", "julia_revision",
            "platform", "profile_sha256", "observed_at", "registry_set_sha256", "registry_generation",
            "receipt_sha256", "resolved_manifest_sha256", "final_manifest_sha256")
    for receipt in package["runtime_observations"]:
        if receipt.get("runtime_observation") or receipt.get("uuid") != package["uuid"]:
            continue
        if not all(receipt.get(key) for key in ("receipt_sha256", "resolved_manifest_sha256", "final_manifest_sha256")):
            continue
        if tuple(receipt.get(key) for key in ("registry", "version", "tree")) not in coordinates:
            continue
        phases = receipt["phases"]
        measured = [name for name in ("install", "precompile", "load") if name in phases]
        phase = next((name for name in measured if phases[name]["status"] != "verified"), measured[-1] if measured else None)
        if phase:
            result = phases[phase]
            yield {**{key: receipt.get(key) for key in keys}, "kind": "runtime_observation", "phase": phase,
                   "status": result["status"], "result": result}


def dated_observations(archive, root):
    seen_repositories = set()
    activity = root / "repository-activity"
    for uuid, line in records(archive):
        package = json.loads(line)
        name = package.get("name")
        if package.get("runtime_observations"):
            yield from runtime_milestones(package)
        for observation in package.get("release_observations", []):
            yield {"kind": "release", "uuid": uuid, "name": name, "version": observation["version"],
                   "registry": observation["registry"], "tree": observation["tree"], "method": observation["status"],
                   "source": observation.get("project") or observation.get("source"),
                   "observed_at": observation["observed_at"]}
        for registration in package.get("registrations", []):
            repository = registration.get("repository")
            if not repository:
                continue
            repository = repository.rstrip("/").removesuffix(".git")
            if repository in seen_repositories:
                continue
            seen_repositories.add(repository)
            path = activity / (sha256(repository.encode()).hexdigest() + ".json")
            if not path.is_file():
                continue
            receipt = json.loads(path.read_text())
            yield {"kind": "mirror", "uuid": uuid, "name": name, "revision": receipt["revision"],
                   "source": repository, "observed_at": receipt["observed_at"]}


def registry_transitions(before, after, observed_at):
    prior = {}
    revisions = {}
    for uuid, line in records(before):
        for entry in json.loads(line).get("registrations", []):
            registry = entry["registry"]
            revisions[registry["uuid"]] = registry["sha256"]
            prior[uuid, registry["uuid"]] = entry["versions"]
    for uuid, line in records(after):
        package = json.loads(line)
        for entry in package.get("registrations", []):
            registry = entry["registry"]
            registry_uuid = registry["uuid"]
            previous_revision = revisions.get(registry_uuid)
            if not previous_revision or registry["sha256"] == previous_revision:
                continue
            older = prior.get((uuid, registry_uuid), {})
            for version, release in entry["versions"].items():
                tree = release.get("git-tree-sha1", "")
                if not re.fullmatch(r"[a-f0-9]{40}", tree):
                    continue
                if version not in older:
                    kind = "registry_addition"
                elif release.get("yanked") and not older[version].get("yanked"):
                    kind = "registry_yank"
                else:
                    continue
                yield {"kind": kind, "uuid": uuid, "name": package["name"], "version": version,
                       "registry": registry_uuid, "registry_name": registry.get("name", "General" if registry_uuid == GENERAL else registry_uuid),
                       "tree": tree, "observed_at": observed_at, "registry_before": previous_revision,
                       "registry_after": registry["sha256"],
                       "source": f"https://storage.julialang.net/package/{uuid}/{tree}"}


def historical_registry_transitions(root, current):
    ready = current / "ready"
    if not ready.is_file():
        return
    at = ready.stat().st_mtime
    retained = sorted((path.stat().st_mtime, path.parent) for path in
                      (root / "registry-current").glob("*/ready") if path.stat().st_mtime <= at)[-4:]
    for (_, before), (observed, after) in zip(retained, retained[1:]):
        yield from registry_transitions(before / "registry.jsonl", after / "registry.jsonl",
                                        datetime.fromtimestamp(observed, timezone.utc).isoformat())


def retain(source, root, previous=None, registry_generation=None):
    if shutil.disk_usage(root).free < STOP_AT:
        raise OSError("Reached the catalog snapshot disk floor")
    if previous and not re.fullmatch(r"[a-f0-9]{64}", previous):
        raise ValueError("Invalid previous snapshot")
    index = root / "snapshots"
    index.mkdir(exist_ok=True)
    checksum = digest(source)
    destination = index / checksum
    if destination.is_dir():
        return checksum

    partial = index / f"{checksum}.partial"
    partial.mkdir(exist_ok=True)
    retained = partial / "catalog.jsonl.gz"
    if not retained.is_file():
        os.link(source, retained)
    if digest(retained) != checksum:
        raise ValueError("Snapshot archive changed while publishing")

    prior_archive = index / previous / "catalog.jsonl.gz" if previous else None
    counts = {"added": 0, "changed": 0, "deleted": 0, "unchanged": 0}
    count = 0
    delta = None
    if prior_archive and prior_archive.is_file() and previous != checksum:
        prior = {uuid: sha256(line).digest() for uuid, line in records(prior_archive)}
        delta_path = partial / "delta.jsonl.gz"
        with delta_path.open("wb") as target, gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0) as compressed:
            for uuid, line in records(retained):
                count += 1
                before = prior.pop(uuid, None)
                kind = "added" if before is None else "unchanged" if before == sha256(line).digest() else "changed"
                counts[kind] += 1
                if kind != "unchanged":
                    compressed.write(json.dumps({"op": kind, "uuid": uuid, "package": json.loads(line)},
                                                ensure_ascii=False).encode() + b"\n")
            for uuid in sorted(prior):
                compressed.write(json.dumps({"op": "deleted", "uuid": uuid}).encode() + b"\n")
                counts["deleted"] += 1
        delta = {"from": previous, "sha256": digest(delta_path), "counts": counts}
    else:
        count = sum(1 for _ in records(retained))

    observed_at = datetime.now(timezone.utc).isoformat()
    grouped = {"release": [], "mirror": [], "registry_addition": [], "registry_yank": [], "runtime_observation": []}
    for event in dated_observations(retained, root):
        grouped[event["kind"]].append(event)
    if prior_archive and prior_archive.is_file() and previous != checksum:
        prior_observations = prior_archive.with_name("observations.json")
        if prior_observations.is_file():
            for event in json.loads(prior_observations.read_text()):
                if event["kind"] in {"registry_addition", "registry_yank"}:
                    grouped[event["kind"]].append(event)
        if registry_generation:
            for event in historical_registry_transitions(root, registry_generation):
                grouped[event["kind"]].append(event)
        for event in registry_transitions(prior_archive, retained, observed_at):
            grouped[event["kind"]].append(event)
    observations = [event for group in grouped.values() for event in nlargest(
        25, list({tuple(row.get(key) for key in ("uuid", "version", "tree", "revision", "registry", "method",
                                                "registry_before", "registry_after", "phase", "receipt_sha256")): row for row in reversed(group)}.values()),
        key=lambda row: (row["observed_at"], row["uuid"], row.get("receipt_sha256", "")))]
    evidence_path = partial / "observations.json"
    evidence_path.write_text(json.dumps(observations, ensure_ascii=False) + "\n")
    document = {"schema_version": 1, "snapshot": checksum, "packages": count, "delta": delta,
                "observations_sha256": digest(evidence_path),
                "observed_at": observed_at}
    if registry_generation:
        document["registry_generation"] = registry_generation.name
    (partial / "manifest.json").write_text(json.dumps(document, sort_keys=True) + "\n")
    releases = nlargest(40, dated_releases(retained), key=lambda row: (row["published_at"], row["uuid"]))
    (partial / "changes.json").write_text(json.dumps(releases, ensure_ascii=False) + "\n")
    partial.rename(destination)
    return checksum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--previous")
    args = parser.parse_args()
    print(retain(args.archive, args.archive.parent, args.previous))


if __name__ == "__main__":
    main()
