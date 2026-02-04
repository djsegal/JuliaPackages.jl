#!/usr/bin/env python3
"""Refresh Sandia catalog inputs and publish changes to the loopback preview."""
import argparse
from datetime import datetime, timezone
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from advisory_feed import projection_path, refresh as refresh_advisories
from catalog_release import compress, write_checksum
from catalog_snapshots import retain
from compose_catalog import (ADVISORY_INPUT, ALTERNATE_SOURCE_HISTORY, CITATION_INPUT, DOCUMENTATION_INPUT, FIXTURE_EXCLUSIONS, PROJECT_INPUTS, PROJECT_SCOPE_REVIEWS, RELEASE_PURPOSE_INPUT,
                             REVIEWED_LABELS, REVIEWED_SOURCE_HISTORY,
                             RECOVERED_REGISTRY_SOURCES, SOURCE_RELATIONSHIPS, STDLIB_INPUTS, STDLIB_LABEL_INPUT, STDLIB_PURPOSE, STDLIB_EXAMPLE_INPUTS, TAR_EXAMPLE_INPUTS)
from github_catalog import repositories
from mirror_activity import main as refresh_activity
from mirror_repositories import refresh_changed_mirrors
from passage_pilot import refresh_passages
from refresh_general import refresh_general
from registry_census import AUTHORITY_INPUT, REGISTRY_ORIGIN_REVIEWS
from storage_guard import STOP_AT
from runtime_projection import receipt_paths
from reviewed_intake import (ARCHIVE_MANIFEST, DISCOVERY_GROUPS, DISCOVERY_MANIFEST, EDITORIAL_MANIFESTS, MANIFEST as REVIEWED_INTAKE,
                             RELEASE_GROUPS, RELEASE_MANIFEST, SCOPE_GROUPS, SCOPE_MANIFEST, staged_paths)

SCRIPTS = Path(__file__).resolve().parent
DATA_URL = "https://julialang-logs.s3.amazonaws.com/public_outputs/current/package_requests_by_date.csv.gz"
FORGES = ("github", "github-code", "gitlab", "codeberg", "sourcehut", "bitbucket")


def atomic_json(path, payload):
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(payload, sort_keys=True) + "\n")
    partial.replace(path)


def read_json(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def refresh_downloads(root):
    raw = root / "raw/pkgserver"
    raw.mkdir(exist_ok=True)
    state = raw / "current.json"
    prior = read_json(state)
    headers = {"User-Agent": "JuliaPackages catalog refresh"}
    for key in ("ETag", "Last-Modified"):
        if key in prior:
            headers[{"ETag": "If-None-Match", "Last-Modified": "If-Modified-Since"}[key]] = prior[key]
    try:
        with urlopen(Request(DATA_URL, headers=headers), timeout=30) as response:
            current = {key: response.headers[key] for key in ("ETag", "Last-Modified") if key in response.headers}
            partial = raw / "current.csv.gz.partial"
            with partial.open("wb") as target:
                shutil.copyfileobj(response, target)
    except HTTPError as error:
        if error.code == 304:
            return
        raise
    with partial.open("rb") as stream:
        checksum = file_digest(stream, "sha256").hexdigest()
    snapshot = raw / f"sha256-{checksum}.csv.gz"
    partial.replace(snapshot)
    output = root / "downloads.json"
    if read_json(output).get("sha256") != checksum:
        subprocess.run([sys.executable, SCRIPTS / "package_downloads.py", snapshot, output], check=True)
    atomic_json(state, current)


def file_stamp(path):
    value = path.stat()
    return str(path), value.st_mtime_ns, value.st_size


def refresh_github(root, census, metadata, readmes):
    state = root / "maintenance/github-events.json"
    prior = read_json(state)
    url = "https://api.github.com/events?per_page=100"
    headers = {"User-Agent": "JuliaPackages catalog refresh", "Accept": "application/vnd.github+json"}
    if prior.get("etag"):
        headers["If-None-Match"] = prior["etag"]
    try:
        with urlopen(Request(url, headers=headers), timeout=30) as response:
            etag = response.headers.get("ETag")
            events = json.load(response)
    except HTTPError as error:
        if error.code == 304 and prior.get("registry") == file_stamp(census)[1]:
            return
        if error.code != 304:
            raise
        etag, events = prior.get("etag"), []
    seen = set(prior.get("event_ids", []))
    changed = {event["repo"]["name"].lower() for event in events
               if event["type"] in {"PushEvent", "ReleaseEvent"} and event["id"] not in seen}
    known = set(repositories(census))
    changed_path = root / "maintenance/github-changed.json"
    atomic_json(changed_path, sorted(changed & known))
    python = sys.executable
    subprocess.run([python, SCRIPTS / "github_catalog.py", census, metadata, "--changed", changed_path], check=True)
    subprocess.run([python, SCRIPTS / "github_readmes.py", metadata, readmes, "--limit", "100"], check=True)
    refresh_changed_mirrors(root, census, changed & known)
    atomic_json(state, {"etag": etag, "registry": file_stamp(census)[1],
                        "event_ids": [event["id"] for event in events] or prior.get("event_ids", [])})


def main(root, local_only=False, registry_replay=None, probe_only=False):
    if shutil.disk_usage(root).free < STOP_AT:
        return
    if not local_only or registry_replay or probe_only:
        with (root / "maintenance/refresh-acquisition.lock").open("a") as acquisition:
            try:
                fcntl.flock(acquisition, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if registry_replay or probe_only:
                    raise
            else:
                if registry_replay:
                    refresh_general(root, replay=registry_replay)
                elif probe_only:
                    refresh_general(root, probe_only=True)
                else:
                    refresh_sources(root)
    if probe_only:
        return
    publish(root, wait=bool(registry_replay))
    if not local_only and (root / "SPACE_READY").is_file():
        refresh_activity(root, limit=24)


def refresh_sources(root):
    try:
        refresh_downloads(root)
    except (URLError, TimeoutError, subprocess.CalledProcessError) as error:
        print(f"Package-server refresh failed: {error}", file=sys.stderr)
    try:
        refresh_general(root)
    except (URLError, ValueError, TimeoutError, subprocess.SubprocessError) as error:
        print(f"Registry refresh failed: {error}", file=sys.stderr)
    active = read_json(root / "maintenance/general-feed.json").get("active")
    census = root / "registry-current" / active / "registry.jsonl" if active else root / "registry-v3.jsonl"
    try:
        refresh_advisories(root, active, census)
    except (OSError, KeyError, TypeError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"Official advisory refresh failed: {error}", file=sys.stderr)
    try:
        os.environ.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
        refresh_github(root, census, root / "raw/github-registered", root / "raw/github-readmes")
    except (URLError, TimeoutError, subprocess.SubprocessError, RuntimeError) as error:
        print(f"GitHub event refresh failed: {error}", file=sys.stderr)


def publish(root, *, wait=False):
    with (root / "maintenance/refresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            return
        active = read_json(root / "maintenance/general-feed.json").get("active")
        generation = root / "registry-current" / active if active else None
        census = generation / "registry.jsonl" if generation else root / "registry-v3.jsonl"
        downloads = root / "downloads.json"
        queue = generation / "build.tsv" if generation else root / "build-queue.tsv"
        dependencies = generation / "dependencies.tsv" if generation else root / "dependencies.tsv"
        raw = root / "raw"
        labels = SCRIPTS.parent / "data/labels.jsonl"
        builds = root / "build-census/julia-1.13.5"
        projects = [raw / f"{forge}-projects" for forge in FORGES]
        metadata, readmes = raw / "github-registered", raw / "github-readmes"
        release_readmes = raw / "release-readmes"
        release_ci = raw / "release-ci"
        release_fields = raw / "release-fields"
        release_receipts = root / "release-trees/receipts"
        publications = raw / "discovery/linked-repositories.json"
        pkgeval = raw / "pkgeval/daily.json"
        inputs = [census, downloads, queue, dependencies, labels, SCRIPTS / "compose_catalog.py", SCRIPTS / "binary_artifacts.py",
                  SCRIPTS / "runtime_projection.py", SCRIPTS / "artifact_platforms.jl", SCRIPTS / "catalog_snapshots.py",
                  *receipt_paths(root),
                  RECOVERED_REGISTRY_SOURCES, REGISTRY_ORIGIN_REVIEWS, FIXTURE_EXCLUSIONS, *STDLIB_INPUTS, *PROJECT_INPUTS,
                  DOCUMENTATION_INPUT, CITATION_INPUT, ADVISORY_INPUT, STDLIB_LABEL_INPUT, RELEASE_PURPOSE_INPUT,
                  AUTHORITY_INPUT, PROJECT_SCOPE_REVIEWS, SOURCE_RELATIONSHIPS, REVIEWED_SOURCE_HISTORY,
                  ALTERNATE_SOURCE_HISTORY, REVIEWED_LABELS,
                  STDLIB_PURPOSE, *STDLIB_EXAMPLE_INPUTS, *TAR_EXAMPLE_INPUTS,
                  SCRIPTS.parent / "data/description_reviews.jsonl", SCRIPTS.parent / "data/documented_examples.jsonl",
                  SCRIPTS.parent / "data/community_links.jsonl", SCRIPTS.parent / "data/downstream_references.jsonl"]
        reviewed = [path for group in ("fields", "topics", "descriptions") for path in staged_paths(root, group)]
        if all(path.is_file() for path in reviewed):
            inputs.extend([REVIEWED_INTAKE, RELEASE_MANIFEST, DISCOVERY_MANIFEST, SCRIPTS / "reviewed_intake.py", *reviewed])
            inputs.extend(path for path in EDITORIAL_MANIFESTS if path.is_file())
            if SCOPE_MANIFEST.is_file():
                inputs.append(SCOPE_MANIFEST)
                inputs.extend(path for group in SCOPE_GROUPS for path in staged_paths(root, group))
                if ARCHIVE_MANIFEST.is_file():
                    inputs.append(ARCHIVE_MANIFEST)
            for group in (*RELEASE_GROUPS, *DISCOVERY_GROUPS):
                paths = staged_paths(root, group)
                if all(path.is_file() for path in paths):
                    inputs.extend(paths)
        advisory_projection = projection_path(root)
        if advisory_projection and advisory_projection.is_file():
            inputs.append(advisory_projection)
        if publications.is_file():
            inputs.append(publications)
        if pkgeval.is_file():
            inputs.append(pkgeval)
        inputs.extend(path for directory in [builds, metadata, readmes, release_readmes, release_ci, release_fields,
                                             release_receipts, *projects]
                      for path in directory.glob("*.json"))
        inputs_digest = sha256(json.dumps(sorted(file_stamp(path) for path in inputs)).encode()).hexdigest()
        receipt = root / "maintenance/catalog-refresh.json"
        previous = read_json(receipt)
        catalog = root / "catalog.jsonl"
        rails = SCRIPTS.parent.parent / "julia_packages"
        if previous.get("inputs_sha256") == inputs_digest:
            publish_coverage(root, catalog, rails, active, previous["catalog_sha256"])
            return

        staged = root / "catalog-staged.jsonl"
        staged_archive = root / "catalog-staged.jsonl.gz"
        fixture_tombstones = root / "maintenance/fixture-tombstones-staged.json"
        python = sys.executable
        compose = [python, SCRIPTS / "compose_catalog.py", census, staged, *projects,
                   "--github-metadata", metadata, "--github-readmes", readmes,
                   "--release-readmes", release_readmes, "--release-ci", release_ci,
                   "--release-fields", release_fields, "--release-receipts", release_receipts,
                   "--downloads", downloads, "--build-queue", queue,
                   "--build-results", builds, "--labels", labels, "--publication-links", publications,
                   "--fixture-tombstones", fixture_tombstones, "--runtime-root", root]
        if advisory_projection in inputs:
            compose.extend(["--advisory-feed", advisory_projection])
        if REVIEWED_INTAKE in inputs:
            compose.extend(["--reviewed-root", root])
        if active:
            compose.extend(["--registry-generation", active])
        if pkgeval.is_file():
            compose.extend(["--pkgeval", pkgeval])
        counts = subprocess.check_output(compose, text=True)
        archive = root / "catalog.jsonl.gz"
        checksum = root / "catalog.sha256"
        prior_hash = previous.get("catalog_sha256")
        if not prior_hash and checksum.is_file():
            prior_hash = checksum.read_text().split()[0]
        catalog_hash = compress(staged, staged_archive)
        retain(staged_archive, root, prior_hash, registry_generation=generation)
        if catalog_hash == prior_hash and previous:
            atomic_json(receipt, {**previous, "inputs_sha256": inputs_digest, "catalog_sha256": catalog_hash})
            publish_coverage(root, catalog, rails, active, catalog_hash)
            print("Catalog archive unchanged. Refreshed coverage without reimporting packages.", flush=True)
            return
        snapshot = root / "snapshots" / catalog_hash
        delta = read_json(snapshot / "manifest.json").get("delta")
        seed_env = dict(os.environ, JULIAPACKAGES_DEPENDENCIES=str(dependencies), JULIAPACKAGES_CATALOG=str(staged),
                        JULIAPACKAGES_FIXTURE_TOMBSTONES=str(fixture_tombstones))
        seed_env.pop("JULIAPACKAGES_CATALOG_DELTA", None)
        if delta and delta["from"] == prior_hash and previous:
            seed_env["JULIAPACKAGES_CATALOG_DELTA"] = str(snapshot / "delta.jsonl.gz")
        subprocess.run(["/bin/sh", "-c", ". ./bin/dev_env.sh && exec bundle exec rails custom_seed:catalog_refresh"],
                       env=seed_env, cwd=rails, check=True)
        staged.replace(catalog)
        staged_archive.replace(archive)
        write_checksum(checksum, catalog_hash, archive.name)
        atomic_json(root / "catalog-counts.json", json.loads(counts))
        fixture_tombstones.replace(root / "maintenance/fixture-tombstones.json")
        atomic_json(receipt, {"inputs_sha256": inputs_digest, "catalog_sha256": catalog_hash,
                              "loaded_at": datetime.now(timezone.utc).isoformat()})
        print("Updated the catalog, bulk export, and preview database.", flush=True)
        publish_coverage(root, catalog, rails, active, catalog_hash)


def publish_coverage(root, catalog, rails, generation, snapshot):
    try:
        refresh_passages(root, catalog, rails)
    finally:
        refresh_summary(root, catalog, generation, snapshot)


def refresh_summary(root, catalog, generation, snapshot):
    mirror = read_json(root / "scheduled-mirror.json")
    inventory = root / mirror.get("inventory", "registry-v3.jsonl")
    command = [sys.executable, SCRIPTS / "catalog_summary.py", catalog, "--inventory", inventory]
    if generation:
        command.extend(["--registry-generation", generation])
    summary = json.loads(subprocess.check_output(command, text=True))
    rails = SCRIPTS.parent.parent / "julia_packages"
    try:
        corpus = subprocess.check_output(
            ["/bin/sh", "-c", ". ./bin/dev_env.sh && exec bundle exec rails catalog:passage_coverage"],
            cwd=rails, text=True, timeout=90,
        )
        summary["passage_corpus"] = {**json.loads(corpus), "catalog_revision": snapshot,
                                     "observed_at": datetime.now(timezone.utc).isoformat()}
    except (subprocess.SubprocessError, json.JSONDecodeError) as error:
        print(f"Passage coverage measurement failed: {error}", file=sys.stderr)
        previous = read_json(root / "catalog-summary.json").get("passage_corpus") or {}
        if previous.get("catalog_revision") == snapshot:
            summary["passage_corpus"] = {**previous, "refresh_status": "retained_after_measurement_failure"}
    atomic_json(root / "catalog-summary.json", {"catalog_revision": snapshot, **summary})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--local-only", action="store_true", help="Publish cached observations without fetching.")
    parser.add_argument("--registry-replay", type=Path, nargs=2, action="append", metavar=("EVIDENCE", "ARCHIVE"),
                        help="Stage a verified local registry archive through the acquisition and publication locks.")
    parser.add_argument("--probe-registries-only", action="store_true", help="Record one bounded batch of public registry HEAD checks.")
    args = parser.parse_args()
    replay = []
    for evidence, archive in args.registry_replay or []:
        review = read_json(evidence)
        expected = review.get("archive_sha256") or review["sha256"]
        with archive.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != expected:
                parser.error("Replay archive differs from reviewed checksum")
        replay.append((review.get("registry_uuid") or review["uuid"], review.get("observed_head") or review["commit"], archive))
    if replay and args.probe_registries_only:
        parser.error("Choose either local replay or public probes")
    main(args.root.resolve(), local_only=args.local_only, registry_replay=replay, probe_only=args.probe_registries_only)
