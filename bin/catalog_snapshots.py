#!/usr/bin/env python3
"""Retain content-addressed catalog snapshots and UUID changes on Sandia."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import gzip
from hashlib import file_digest, sha256
from heapq import nlargest
import json
import os
from pathlib import Path
from statistics import median
import re
import shutil

from pkgeval_feed import SNAPSHOT_HISTORY, history_observations
from storage_guard import STOP_AT
from registry_census import public_url
from compose_catalog import GENERAL
from catalog_release import COMPRESSION_LEVEL, fixture_history_bytes


def records(path):
    reader = gzip.open if path.suffix == ".gz" else Path.open
    with reader(path, "rb") as stream:
        for line in stream:
            package = json.loads(line)
            yield package["uuid"], package, line


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def dated_releases(archive):
    seen = set()
    for uuid, package, _ in records(archive):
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


def warm_regressions(rows):
    # Compare consecutive, independently sealed repetitions of the same execution.
    groups = defaultdict(list)
    for row in rows:
        timing = row.get("warm_import") or {}
        if (not timing.get("logs_verified") or not row.get("execution_key")
                or row.get("runtime_status") != "verified" or timing["receipt_sha256"] != row["receipt_sha256"]):
            continue
        key = tuple(row.get(k) for k in ("execution_key", "registry", "version", "tree", "final_manifest_sha256",
                                           "julia", "julia_revision", "platform", "profile_sha256"))
        try:
            stamp = datetime.fromisoformat(row["observed_at"])
        except (ValueError, TypeError, KeyError):
            continue
        if all(key) and stamp.tzinfo:
            groups[key].append((stamp, row))
    for group in groups.values():
        group.sort(key=lambda item: item[0])
        for (start, before), (end, after) in zip(group, group[1:]):
            if before["receipt_sha256"] == after["receipt_sha256"] or start == end:
                continue
            old, new = ([s["require_ns"] for s in r["warm_import"]["samples"]] for r in (before, after))
            if min(new) <= max(old) or median(new) * 5 < median(old) * 6:
                continue
            identity = {k: after[k] for k in ("uuid", "name", "version", "tree", "registry", "julia",
                                               "platform", "observed_at", "receipt_sha256", "execution_key")}
            yield {**identity, "kind": "runtime_regression", "phase": "load",
                   "baseline_receipt_sha256": before["receipt_sha256"], "baseline_observed_at": before["observed_at"],
                   "manifest_sha256": after["final_manifest_sha256"], "baseline_manifest_sha256": before["final_manifest_sha256"],
                   "baseline_samples_ns": old, "samples_ns": new,
                   "summary": f"Warm import median rose from {median(old):,d} ns to {median(new):,d} ns "
                              "on the same release and manifest. Cache contents and run conditions can vary."}


def runtime_milestones(package):
    coordinates = {(entry["registry"]["uuid"], version, release.get("git-tree-sha1"))
                   for entry in package.get("registrations", []) for version, release in entry["versions"].items()}
    keys = ("uuid", "name", "version", "tree", "registry", "registry_name", "julia", "julia_revision",
            "platform", "profile_sha256", "observed_at", "registry_set_sha256", "registry_generation",
            "receipt_sha256", "resolved_manifest_sha256", "final_manifest_sha256")
    timings = []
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
        if phase == "load" and phases[phase]["status"] == "verified" and receipt.get("warm_import"):
            timings.append(receipt)
        if phase:
            result = phases[phase]
            identity = {key: receipt.get(key) for key in keys}
            if "execution_selection" in receipt:
                identity["execution_selection"] = receipt["execution_selection"]
            if "receipt_result_index" in receipt:
                identity["method"] = f"capsule-result-{receipt['receipt_result_index']}"
            yield {**identity, "kind": "runtime_observation", "phase": phase,
                   "status": result["status"], "result": result}

    yield from warm_regressions(timings)


def dated_observations(archive, root, *, per_package=False, pkgeval_history=None):
    seen_repositories = set()
    activity = root / "repository-activity"
    for uuid, package, _ in records(archive):
        name = package.get("name")
        if pkgeval_history is not None and history_observations(package):
            selected = {key: package[key] for key in ("uuid", "pkgeval", "historical_pkgeval") if key in package}
            pkgeval_history.write(json.dumps(selected, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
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
            identity = (uuid, repository) if per_package else repository
            if identity in seen_repositories:
                continue
            seen_repositories.add(identity)
            path = activity / (sha256(repository.encode()).hexdigest() + ".json")
            if not path.is_file():
                continue
            receipt = json.loads(path.read_text())
            yield {"kind": "mirror", "uuid": uuid, "name": name, "revision": receipt["revision"],
                   "source": repository, "observed_at": receipt["observed_at"]}


def registry_transitions(before, after, observed_at):
    prior = {}
    revisions = {}
    for uuid, package, _ in records(before):
        for entry in package.get("registrations", []):
            registry = entry["registry"]
            revisions[registry["uuid"]] = registry["sha256"]
            prior[uuid, registry["uuid"]] = entry["versions"]
    for uuid, package, _ in records(after):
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
                kinds = []
                if version not in older or older[version].get("git-tree-sha1") != tree:
                    kinds.append("registry_addition")
                if version in older and release.get("yanked") and not older[version].get("yanked"):
                    kinds.append("registry_yank")
                for kind in kinds:
                    yield {"kind": kind, "uuid": uuid, "name": package["name"], "version": version,
                       "registry": registry_uuid, "registry_name": registry.get("name", "General" if registry_uuid == GENERAL else registry_uuid),
                       "tree": tree, "observed_at": observed_at, "registry_before": previous_revision,
                       "registry_after": registry["sha256"],
                       "source": f"https://storage.julialang.net/package/{uuid}/{tree}"}


def registry_history(root, current):
    ready = current / "ready"
    if not ready.is_file():
        return []
    at = ready.stat().st_mtime
    return sorted((path.stat().st_mtime, path.parent / "registry.jsonl") for path in
                  (root / "registry-current").glob("*/ready") if path.stat().st_mtime <= at)[-6:]


def transition_coordinate(row):
    return tuple(row[key] for key in ("registry", "uuid", "version", "tree", "kind"))


def reconcile_transitions(rows, history):
    """Fold overlapping observations within one continuous presence or withdrawal."""
    coords = {transition_coordinate(row) for row in rows}
    states = defaultdict(list)
    wanted = {key[1] for key in coords}
    seen = set()
    for _, archive in history:
        present = defaultdict(set)
        revisions = {}
        registered = set()
        for uuid, package, _ in records(archive):
            for entry in package.get("registrations", []):
                registry = entry["registry"]
                authority = registry["uuid"]
                revisions[authority] = registry["sha256"]
                registered.add(uuid)
                if uuid not in wanted:
                    continue
                for version, release in entry["versions"].items():
                    coord = authority, uuid, version, release.get("git-tree-sha1")
                    for kind in ("registry_addition", "registry_yank"):
                        key = (*coord, kind)
                        if key in coords and (kind == "registry_addition" or release.get("yanked")):
                            present[authority].add(key)
        first = (registered - seen) if seen else set()
        for authority in states.keys() | revisions.keys():
            track = states[authority]
            revision = revisions.get(authority)
            if not track or track[-1][0] != revision:
                track.append((revision, present[authority], first))
        seen.update(registered)

    groups = defaultdict(list)
    for row in rows:
        key = transition_coordinate(row)
        track = states[key[0]]
        revisions = [revision for revision, _, _ in track]
        pair = row["registry_before"], row["registry_after"]
        if all(revisions.count(revision) == 1 for revision in pair):
            before, after = map(revisions.index, pair)
            if (before < after and None not in revisions[before:after + 1]
                    and key not in track[before][1] and key in track[after][1]):
                start = after
                while start > before + 1 and key in track[start - 1][1]:
                    start -= 1
                pair = revisions[start - 1], revisions[start]
        groups[key, pair].append(row)

    for (key, pair), group in groups.items():
        adjacent = [row for row in group if (row["registry_before"], row["registry_after"]) == pair]
        if not adjacent:
            yield from group
            continue
        event = min(adjacent, key=lambda row: row["observed_at"]).copy()
        transitions = {(row["registry_before"], row["registry_after"]): row
                       for row in sorted(
                           (item for row in group for item in row.get("registry_transitions", [row])),
                           key=lambda row: row["observed_at"], reverse=True)}
        if len(transitions) > 1:
            event["registry_transitions"] = [
                {field: row[field] for field in ("registry_before", "registry_after", "observed_at")}
                for row in sorted(transitions.values(), key=lambda row: row["observed_at"])
            ]
        if event["kind"] == "registry_addition" and any(
               left[0] == pair[0] and right[0] == pair[1] and key in right[1] and key[1] in right[2]
               for left, right in zip(states[key[0]], states[key[0]][1:])):
            event["first_observed_registration"] = True
        yield event


def observation_key(row):
    return tuple(row.get(key) for key in ("kind", "uuid", "version", "tree", "revision", "registry", "method",
                                         "registry_before", "registry_after", "phase", "receipt_sha256",
                                         "baseline_receipt_sha256"))


def observation_order(row):
    # Reversing prior events for deduplication must not reverse ties on every refresh.
    return (row["observed_at"], row["uuid"], row.get("receipt_sha256", ""), json.dumps(observation_key(row)))


def recent_observations(rows, limit):
    return nlargest(limit, {observation_key(row): row for row in reversed(rows)}.values(),
                    key=observation_order)


def retain_package_feeds(partial, previous, releases, observations, replacements=None, *, expected_shards=None):
    shards = defaultdict(dict)
    prior_shards = {}

    def history(uuid):
        return shards[uuid[:3]].setdefault(uuid, {"releases": [], "observations": []})

    for event in releases:
        history(event["uuid"])["releases"].append(event)
    for event in observations:
        history(event["uuid"])["observations"].append(event)
    if previous:
        paths = list((previous / "package-feeds").glob("*.json"))
        if expected_shards is not None and {path.stem for path in paths} != set(expected_shards):
            raise ValueError("Parent package feed inventory mismatch")
        for shard in paths:
            body = shard.read_bytes()
            prior_shards[shard.stem] = (shard, sha256(body).hexdigest())
            if expected_shards is not None and prior_shards[shard.stem][1] != expected_shards[shard.stem]:
                raise ValueError("Parent package feed checksum mismatch")
            for uuid, feed in json.loads(body).items():
                for kind, events in feed.items():
                    # Derive comparisons again from verified samples. Keep raw historical observations.
                    history(uuid)[kind].extend(e for e in events if e.get("kind") != "runtime_regression")

    directory = partial / "package-feeds"
    directory.mkdir(exist_ok=True)
    checksums = {}
    for prefix, shard in sorted(shards.items()):
        for feed in shard.values():
            feed["releases"] = nlargest(40, {row["source"]: row for row in reversed(feed["releases"])}.values(),
                                        key=lambda row: (row["published_at"], row["source"]))
            by_kind = defaultdict(list)
            events = feed["observations"]
            if replacements:
                events = [replacements.get(observation_key(event), event) for event in events]
            for event in events:
                by_kind[event["kind"]].append(event)
            feed["observations"] = sorted((row for group in by_kind.values() for row in recent_observations(group, 25)),
                                          key=observation_order, reverse=True)
        path = directory / f"{prefix}.json"
        body = (json.dumps(shard, ensure_ascii=False, sort_keys=True) + "\n").encode()
        checksum = sha256(body).hexdigest()
        prior_path, prior_checksum = prior_shards.get(prefix, (None, None))
        if not path.exists() and checksum == prior_checksum:
            os.link(prior_path, path)
        elif not path.exists() or digest(path) != checksum:
            replacement = path.with_suffix(".tmp")
            replacement.write_bytes(body)
            replacement.replace(path)
        checksums[prefix] = checksum
    return checksums


def retain_fixture_history(folder, tombstones):
    path = folder / "fixture-history.json"
    path.write_bytes(fixture_history_bytes(tombstones))
    return digest(path)


def release_feed_bytes(events):
    releases = nlargest(40, events, key=lambda row: (row["published_at"], row["uuid"]))
    return (json.dumps(releases, ensure_ascii=False) + "\n").encode()


def compact_manifest(document):
    compact = {key: value for key, value in document.items() if key != "package_feeds"}
    compact["package_feed_shards"] = len(document["package_feeds"])
    return compact


def verify_snapshot(folder, pin, *, tombstones=None):
    """Check all immutable files before reusing a snapshot or resuming publication."""
    document = json.loads((folder / "manifest.json").read_bytes())
    compact = json.loads((folder / "manifest-compact.json").read_bytes())
    shards = document.get("package_feeds")
    if (document.get("snapshot") != pin or not isinstance(shards, dict)
            or compact != compact_manifest(document)):
        raise ValueError("Retained catalog manifests disagree")
    history = document.get("fixture_history_sha256")
    if tombstones is not None:
        expected = sha256(fixture_history_bytes(tombstones)).hexdigest() if tombstones else None
        if history != expected:
            raise ValueError("Retained catalog has different exclusion history")
    files = {"catalog.jsonl.gz": pin,
             "observations.json": document["observations_sha256"], SNAPSHOT_HISTORY: document["pkgeval_history_sha256"]}
    if "changes_sha256" in document:
        files["changes.json"] = document["changes_sha256"]
    if history:
        files["fixture-history.json"] = history
    if document["delta"] is not None:
        files["delta.jsonl.gz"] = document["delta"]["sha256"]
    for name in ("fixture-history.json", "delta.jsonl.gz"):
        if name not in files and (folder / name).exists():
            raise ValueError(f"Unexpected retained file {name}")
    feeds = folder / "package-feeds"
    paths = list(feeds.glob("*.json"))
    if {path.stem for path in paths} != set(shards):
        raise ValueError("Retained package feed inventory mismatch")
    files.update({path.relative_to(folder): shards[path.stem] for path in paths})
    for name, checksum in files.items():
        path = folder / name
        if not path.is_file() or digest(path) != checksum:
            raise ValueError(f"Retained checksum mismatch for {name}")
    if "changes_sha256" not in document:
        # Legacy manifests did not pin the release feed. Rebuild it from the verified archive.
        if (folder / "changes.json").read_bytes() != release_feed_bytes(dated_releases(folder / "catalog.jsonl.gz")):
            raise ValueError("Retained changes.json differs from the catalog")
    return document


def retain(source, root, previous=None, registry_generation=None, *, tombstones=None):
    if shutil.disk_usage(root).free < STOP_AT:
        raise OSError("Reached the catalog snapshot disk floor")
    if previous and not re.fullmatch(r"[a-f0-9]{64}", previous):
        raise ValueError("Invalid previous snapshot")
    index = root / "snapshots"
    index.mkdir(exist_ok=True)
    checksum = digest(source)
    destination = index / checksum
    if destination.is_dir():
        verify_snapshot(destination, checksum, tombstones=tombstones)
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
    if prior_archive:
        if not prior_archive.is_file() or digest(prior_archive) != previous:
            raise ValueError("Parent catalog missing or changed")
        prior = {uuid: sha256(line).digest() for uuid, _, line in records(prior_archive)}
        delta_path = partial / "delta.jsonl.gz"
        with delta_path.open("wb") as target, gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0, compresslevel=COMPRESSION_LEVEL) as compressed:
            for uuid, package, line in records(retained):
                count += 1
                before = prior.pop(uuid, None)
                kind = "added" if before is None else "unchanged" if before == sha256(line).digest() else "changed"
                counts[kind] += 1
                if kind != "unchanged":
                    compressed.write(json.dumps({"op": kind, "uuid": uuid, "package": package},
                                                ensure_ascii=False).encode() + b"\n")
            for uuid in sorted(prior):
                reason = "reviewed_fixture_exclusion" if uuid in (tombstones or {}) else "absent_from_catalog"
                compressed.write(json.dumps({"op": "deleted", "uuid": uuid, "reason": reason}).encode() + b"\n")
                counts["deleted"] += 1
        delta = {"from": previous, "sha256": digest(delta_path), "counts": counts}
    else:
        count = sum(1 for _ in records(retained))

    observed_at = datetime.now(timezone.utc).isoformat()
    grouped = {"release": [], "mirror": [], "registry_addition": [], "registry_yank": [], "runtime_observation": [], "runtime_regression": []}
    history_path = partial / SNAPSHOT_HISTORY
    with history_path.open("wb") as target, gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0, compresslevel=COMPRESSION_LEVEL) as compressed:
        package_events = list(dated_observations(retained, root, per_package=True, pkgeval_history=compressed))
    mirrors = set()
    for event in package_events:
        if event["kind"] == "mirror":
            if event["source"] in mirrors:
                continue
            mirrors.add(event["source"])
        grouped[event["kind"]].append(event)
    replacements = {}
    expected_shards = None
    if prior_archive:
        parent = json.loads(prior_archive.with_name("manifest.json").read_bytes())
        expected_shards = parent.get("package_feeds")
        if not isinstance(expected_shards, dict):
            raise ValueError("Parent package feed inventory missing")
        body = prior_archive.with_name("observations.json").read_bytes()
        if parent.get("snapshot") != previous or sha256(body).hexdigest() != parent.get("observations_sha256"):
            raise ValueError("Parent observation checksum mismatch")
        # A history-only revision may be rebuilt without the activity cache.
        carry_mirrors = counts["unchanged"] == count and not counts["deleted"]
        for event in json.loads(body):
            if event["kind"] in {"registry_addition", "registry_yank"}:
                grouped[event["kind"]].append(event)
            elif carry_mirrors and event["kind"] == "mirror" and event["source"] not in mirrors:
                grouped["mirror"].append(event)
                mirrors.add(event["source"])
        history = registry_history(root, registry_generation) if registry_generation else []
        for (_, before), (stamp, after) in zip(history, history[1:]):
            for event in registry_transitions(before, after, datetime.fromtimestamp(stamp, timezone.utc).isoformat()):
                grouped[event["kind"]].append(event)
        for event in registry_transitions(prior_archive, retained, observed_at):
            grouped[event["kind"]].append(event)
        if history:
            raw = grouped["registry_addition"] + grouped["registry_yank"]
            reconciled = list(reconcile_transitions(raw, history))
            for kind in ("registry_addition", "registry_yank"):
                grouped[kind] = [event for event in reconciled if event["kind"] == kind]
            by_transition = {
                (transition_coordinate(event), row["registry_before"], row["registry_after"]): event
                for event in reconciled for row in event.get("registry_transitions", [event])
            }
            replacements = {
                observation_key(event): by_transition[transition_coordinate(event), event["registry_before"], event["registry_after"]]
                for event in raw
            }
    observations = [event for group in grouped.values() for event in recent_observations(group, 25)]
    evidence_path = partial / "observations.json"
    evidence_path.write_text(json.dumps(observations, ensure_ascii=False) + "\n")
    document = {"schema_version": 1, "snapshot": checksum, "packages": count, "delta": delta,
                "observations_sha256": digest(evidence_path),
                "pkgeval_history_sha256": digest(history_path),
                "observed_at": observed_at}
    if tombstones:
        document["fixture_history_sha256"] = retain_fixture_history(partial, tombstones)
    if registry_generation:
        document["registry_generation"] = registry_generation.name
    publisher_events = list(dated_releases(retained))
    package_events.extend(grouped["registry_addition"])
    package_events.extend(grouped["registry_yank"])
    document["package_feeds"] = retain_package_feeds(partial, prior_archive.parent if prior_archive else None,
                                                    publisher_events, package_events, replacements,
                                                    expected_shards=expected_shards)
    (partial / "changes.json").write_bytes(release_feed_bytes(publisher_events))
    document["changes_sha256"] = digest(partial / "changes.json")
    (partial / "manifest.json").write_text(json.dumps(document, sort_keys=True) + "\n")
    compact = compact_manifest(document)
    (partial / "manifest-compact.json").write_text(json.dumps(compact, sort_keys=True) + "\n")
    verify_snapshot(partial, checksum, tombstones=tombstones)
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
