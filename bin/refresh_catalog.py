#!/usr/bin/env python3
"""Refresh Sandia catalog inputs and publish changes to the loopback preview."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import gzip
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from advisory_feed import projection_path, refresh as refresh_advisories
from catalog_input_scan import directory_stamps
from check_publication import replay_identity, valid_replay
from catalog_release import compress, write_checksum
from catalog_snapshots import digest, retain, verify_snapshot
from release_tags import PROJECTION as RELEASE_TAG_PROJECTION
from compose_catalog import (PKGEVAL_HISTORY_BOOTSTRAP, EDITORIAL_V, EDITORIAL_W, EDITORIAL_X, EDITORIAL_Y, EDITORIAL_Z, EDITORIAL_ZA, EDITORIAL_ZB, PUBLISHER_SUITES, SELECTED_ASSERTION, ACADEMIC_REGISTRY, ADVISORY_INPUT, ALTERNATE_SOURCE_HISTORY, CITATION_INPUT, DOCUMENTATION_INPUT, FIXTURE_EXCLUSIONS, PARTIAL_REGISTRY, PROJECT_INPUTS, PROJECT_SCOPE_REVIEWS, REGISTRY_REDIRECTS, RELEASE_PURPOSE_INPUT, SHARED_PURPOSE_REVIEWS,
                             PUBLISHER_MANUALS, PUBLISHER_MIGRATIONS, README_SOURCE_REVIEWS, REGISTRY_SOURCE_CHECKS, REVIEWED_LABELS, REVIEWED_SOURCE_HISTORY, STABLE_RNG_RUNTIME,
                             RECOVERED_REGISTRY_SOURCES, SOURCE_RELATIONSHIPS, STDLIB_INPUTS, STDLIB_LABEL_INPUT, STDLIB_PURPOSE, STDLIB_EXAMPLE_INPUTS, TAR_EXAMPLE_INPUTS)
from github_catalog import repositories
from mirror_activity import main as refresh_activity
from mirror_repositories import refresh_changed_mirrors
from passage_pilot import refresh_passages
from publisher_readme_passages import refresh_publisher_readmes
from pkgeval_feed import refresh as refresh_pkgeval
from refresh_general import inventory_sources, probe_head, public_repository, refresh_general, verified_archive
from registry_census import AUTHORITY_INPUT, REGISTRY_ORIGIN_REVIEWS
from storage_guard import STOP_AT
from runtime_projection import BLOCKSPARSEARRAYS_TEST, MANIFEST_PILOTS, DIAGNOSTICS, WARM_IMPORT, execution_receipt_paths, full_receipt_paths, receipt_paths, publisher_files, timing_files
from check_manual_links import LEDGER as MANUAL_LEDGER
from census_full import current_admission_paths
from reviewed_intake import (ARCHIVE_MANIFEST, DISCOVERY_GROUPS, DISCOVERY_MANIFEST, EDITORIAL_MANIFESTS, IDENTITY_GROUPS, MANIFEST as REVIEWED_INTAKE,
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


def downloads_snapshot(raw, checksum):
    if isinstance(checksum, str) and len(checksum) == 64 and all(c in "0123456789abcdef" for c in checksum):
        return raw / f"sha256-{checksum}.csv.gz"
    return None


def refresh_downloads(root):
    raw = root / "raw/pkgserver"
    raw.mkdir(exist_ok=True)
    state = raw / "current.json"
    output = root / "downloads.json"
    prior = read_json(state)
    headers = {"User-Agent": "JuliaPackages catalog refresh"}
    # Bind validators to the last successful source and generated summary.
    checksum = prior.get("source_sha256")
    snapshot = downloads_snapshot(raw, checksum)

    def valid_summary():
        return output.is_file() and prior.get("summary_sha256") == digest(output)

    if snapshot and (valid_summary() or (snapshot.is_file() and digest(snapshot) == checksum)):
        for key in ("ETag", "Last-Modified"):
            if key in prior:
                headers[{"ETag": "If-None-Match", "Last-Modified": "If-Modified-Since"}[key]] = prior[key]
    unchanged = False
    try:
        with urlopen(Request(DATA_URL, headers=headers), timeout=30) as response:
            current = {key: response.headers[key] for key in ("ETag", "Last-Modified") if key in response.headers}
            partial = raw / "current.csv.gz.partial"
            with partial.open("wb") as target:
                shutil.copyfileobj(response, target)
    except HTTPError as error:
        if error.code != 304:
            raise
        error.close()
        if snapshot and valid_summary():
            return
        if not checksum:
            # Older receipts stored the source checksum only in downloads.json.
            checksum = read_json(output).get("sha256")
        snapshot = downloads_snapshot(raw, checksum)
        if not snapshot or not snapshot.is_file() or digest(snapshot) != checksum:
            raise ValueError("304 without a verified package request source") from error
        current = prior.copy()
        unchanged = True
    else:
        checksum = digest(partial)
        snapshot = raw / f"sha256-{checksum}.csv.gz"
        partial.replace(snapshot)
    if checksum != prior.get("source_sha256") or not valid_summary():
        try:
            subprocess.run([sys.executable, SCRIPTS / "package_downloads.py", snapshot, output], check=True)
        except subprocess.CalledProcessError as error:
            if unchanged:
                raise ValueError("Cannot rebuild package request summary after 304") from error
            raise
        summary = read_json(output)
        if summary.get("sha256") != checksum or not {"counts", "daily_counts", "start", "end"} <= summary.keys():
            raise ValueError("Missing or incomplete package request summary")
    atomic_json(state, {**current, "source_sha256": checksum, "summary_sha256": digest(output)})


def file_stamp(path):
    value = path.stat()
    return str(path), value.st_mtime_ns, value.st_size


def execution_receipt_stamps(root, *, include_sources=False):
    # The capsule seals receipt.json by rename. Hash bytes so a replaced receipt
    # invalidates publication even if its length and timestamp match.
    base = root / "build-census/offline-general"
    stamps, sources = [], set()
    for path in execution_receipt_paths(base):
        body = path.read_bytes()
        stamps.append((str(path), sha256(body).hexdigest()))
        if include_sources:
            try:
                receipt = json.loads(body)
                archive = Path(receipt["registry_archive"]["archive"]).name
                for index, row in enumerate(receipt.get("results", [])):
                    if not isinstance(row, dict):
                        continue
                    sources.update(publisher_files(path, row.get("upstream_test"), index))
                    if row.get("warm_import"):
                        sources.update(timing_files(path, row, index))
            except (KeyError, TypeError, ValueError):
                continue  # The projector skips malformed receipts.
            sources.add(root / "raw/registries" / archive)
            sources.add(root / "registry-current" / path.parent.parent.name / "ready")

    # The projector verifies archive bytes. Stat the backing files here so a
    # removal or replacement triggers projection without hashing archives twice.
    for path in sorted(sources):
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        stamps.append((str(path), f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"))
    return stamps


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
            refresh_changed_mirrors(root, census, set())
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
    # Publication consumes existing evidence. Model review and preview activation are separate actions.
    publish(root, wait=local_only or bool(registry_replay))
    if not local_only and (root / "SPACE_READY").is_file():
        refresh_activity(root, limit=24)


def refresh_sources(root):
    try:
        refresh_downloads(root)
    except (URLError, TimeoutError, subprocess.CalledProcessError) as error:
        print(f"Package-server refresh failed: {error}", file=sys.stderr)
    try:
        refresh_pkgeval(root)
    except OSError as error:
        print(f"PkgEval daily refresh failed: {error}", file=sys.stderr)
    try:
        refresh_general(root)
        reconcile_registries(root)
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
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
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        print(f"GitHub event refresh failed: {error}", file=sys.stderr)


def reconcile_registries(root, limit=2):
    """Check the oldest active authorities left outside the frequent polling rotation."""
    receipt = root / "maintenance/general-feed.json"
    feed = read_json(receipt)
    active = feed.get("active")
    if not active:
        return
    census = root / "registry-current" / active / "registry.jsonl"
    states = feed.get("sources", {})
    cutoff = datetime.fromtimestamp(time() - 7 * 86400, timezone.utc).isoformat()
    due = []
    for uuid, registry in inventory_sources(census).items():
        checked = states.get(uuid, {}).get("checked_at") or ""
        if checked < cutoff and (repository := public_repository(uuid, registry)):
            due.append((checked, uuid, repository, registry["archive"]))
    staged = []
    raw = root / "raw/registries"
    for _, uuid, repository, archive in sorted(due)[:limit]:
        if shutil.disk_usage(root).free < STOP_AT:
            break
        checked = datetime.now(timezone.utc).isoformat()
        state = {**states.get(uuid, {}), "checked_at": checked, "repository": repository}
        try:
            head = probe_head(repository)["commit"]
            state["observed_head"] = head
            if archive.endswith(f"-{head}.tar.gz"):
                state["outcome"] = "unchanged"
            else:
                name = verified_archive(raw, uuid, repository, head, strict=True)
                staged.append((uuid, head, raw / name))
                state["outcome"] = "changed_pending_archive"
        except (OSError, KeyError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
            state["outcome"] = type(error).__name__
        states[uuid] = state
    if staged:
        refresh_general(root, replay=staged)
        staged_uuids = {uuid for uuid, _, _ in staged}
        feed = read_json(receipt)
        feed["sources"].update({uuid: state for uuid, state in states.items() if uuid not in staged_uuids})
        atomic_json(receipt, feed)
    elif due:
        atomic_json(receipt, {**feed, "sources": states})


def publication_lock(stack, root, wait):
    lock = stack.enter_context((root / "maintenance/refresh.lock").open("a"))
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
    except BlockingIOError:
        return False
    return lock


def projected_snapshot():
    rails = SCRIPTS.parent.parent / "julia_packages"
    # Serialize the read with an import that survived its parent process.
    code = """Package.transaction do
      Package.lock_slugs
      puts JSON.generate(Package.connection_pool.internal_metadata[CatalogImport::SNAPSHOT_KEY])
    end"""
    output = subprocess.check_output(
        ["/bin/sh", "-c", '. ./bin/dev_env.sh && exec bundle exec rails runner "$1"', "rails", code],
        cwd=rails, text=True, timeout=120)
    return json.loads(output.strip().splitlines()[-1])


def check_projection_files(folder, catalog, history):
    with gzip.open(folder / "catalog.jsonl.gz") as stream:
        if file_digest(stream, "sha256").hexdigest() != digest(catalog):
            raise ValueError("Rails input differs from retained catalog")
    retained = folder / "fixture-history.json"
    if json.loads(history.read_bytes()) != (json.loads(retained.read_bytes()) if retained.exists() else {}):
        raise ValueError("Rails input differs from retained exclusion history")


def finish_commit(root, job):
    state = root / "maintenance"
    pin = job["catalog_sha256"]
    paths = [
        (root / "catalog-staged.jsonl", root / "catalog.jsonl", job["raw_sha256"]),
        (root / "catalog-staged.jsonl.gz", root / "catalog.jsonl.gz", pin),
        (state / "fixture-tombstones-staged.json", state / "fixture-tombstones.json", job["history_sha256"]),
    ]
    for staged, dest, expected in paths:
        source = staged if staged.exists() else dest
        if digest(source) != expected:
            raise ValueError(f"Catalog commit checksum mismatch for {source.name}")
    for staged, dest, _ in paths:
        if staged.exists():
            staged.replace(dest)
    write_checksum(root / "catalog.sha256", pin, "catalog.jsonl.gz")
    atomic_json(root / "catalog-counts.json", job["counts"])
    atomic_json(state / "passage-tail.json", {"snapshot": pin, "registry_generation": job["registry_generation"],
                                              "state": "pending"})
    receipt = {key: job[key] for key in ("inputs_sha256", "catalog_sha256", "rails_projection_sha256")}
    atomic_json(state / "catalog-refresh.json", {**receipt, "loaded_at": datetime.now(timezone.utc).isoformat()})
    (state / "catalog-commit.json").unlink()


def recover_commit(root):
    state = root / "maintenance"
    journal = state / "catalog-commit.json"
    if not journal.exists():
        return
    job = read_json(journal)
    current = read_json(state / "catalog-refresh.json")
    pin = job["catalog_sha256"]
    if len(pin) != 64 or any(c not in "0123456789abcdef" for c in pin):
        raise ValueError("Invalid pending catalog snapshot")
    projected = projected_snapshot()
    if projected == pin:
        verify_snapshot(root / "snapshots" / pin, pin)
    if current != job["previous"]:
        if projected == pin and all(current.get(k) == job[k] for k in
                                    ("inputs_sha256", "catalog_sha256", "rails_projection_sha256")):
            # The receipt is written last. Preserve its load time on restart.
            journal.unlink()
            return
        raise ValueError("Publication changed during catalog commit")
    if projected == current.get("catalog_sha256") and projected != pin:
        if not all(path.is_file() for path in (root / "catalog-staged.jsonl", root / "catalog-staged.jsonl.gz",
                                               state / "fixture-tombstones-staged.json")):
            raise ValueError("Database reverted during file replacement")
        journal.unlink()
        return
    if projected != pin:
        raise ValueError("Pending catalog differs from the database")
    finish_commit(root, job)


def publish(root, *, wait=False, passage_catch_up=None, fingerprint_only=False):
    while _publish(root, wait=wait, passage_catch_up=passage_catch_up, fingerprint_only=fingerprint_only):
        if not wait or shutil.disk_usage(root).free < STOP_AT:
            return


def _publish(root, *, wait, passage_catch_up, fingerprint_only):
    with ExitStack() as locks:
        if not fingerprint_only:
            # Leave an active publication undisturbed. Release this probe before scanning inputs.
            with ExitStack() as probe:
                if not publication_lock(locks if passage_catch_up is not None else probe, root, wait):
                    return
                recover_commit(root)
                if passage_catch_up is None and resume_passage_tail(root):
                    return
        began = monotonic()
        feed = root / "maintenance/general-feed.json"
        receipt = root / "maintenance/catalog-refresh.json"
        active = read_json(feed).get("active")
        prior_receipt = receipt.read_bytes() if receipt.is_file() else None
        if passage_catch_up is not None:
            catch_up_passages(root, passage_catch_up)
            return
        generation = root / "registry-current" / active if active else None
        census = generation / "registry.jsonl" if generation else root / "registry-v3.jsonl"
        downloads = root / "downloads.json"
        queue = generation / "build.tsv" if generation else root / "build-queue.tsv"
        dependencies = generation / "dependencies.tsv" if generation else root / "dependencies.tsv"
        raw = root / "raw"
        labels = SCRIPTS.parent / "data/labels.jsonl"
        gap_labels = root / "maintenance/catalog-gap-labels.jsonl"
        builds = root / "build-census/julia-1.13.5"
        projects = [raw / f"{forge}-projects" for forge in FORGES]
        metadata, readmes = raw / "github-registered", raw / "github-readmes"
        release_readmes = raw / "release-readmes"
        reviewed_release_readmes = raw / "reviewed-release-readmes"
        release_ci = raw / "release-ci"
        release_fields = raw / "release-fields"
        release_receipts = root / "release-trees/receipts"
        publications = raw / "discovery/linked-repositories.json"
        pkgeval = raw / "pkgeval/daily.json"
        profile = {}
        inputs = [census, downloads, queue, dependencies, labels, SCRIPTS / "compose_catalog.py", SCRIPTS / "binary_artifacts.py",
                  SCRIPTS / "runtime_projection.py", SCRIPTS / "census_full.py", *current_admission_paths(), DIAGNOSTICS,
                  SCRIPTS / "artifact_platforms.jl", SCRIPTS / "catalog_snapshots.py", SCRIPTS / "catalog_release.py",
                  RECOVERED_REGISTRY_SOURCES, REGISTRY_ORIGIN_REVIEWS, FIXTURE_EXCLUSIONS, *STDLIB_INPUTS, *PROJECT_INPUTS,
                  DOCUMENTATION_INPUT, PUBLISHER_MANUALS, CITATION_INPUT, ADVISORY_INPUT, STDLIB_LABEL_INPUT, RELEASE_PURPOSE_INPUT,
                  AUTHORITY_INPUT, PROJECT_SCOPE_REVIEWS, SOURCE_RELATIONSHIPS, REVIEWED_SOURCE_HISTORY, SHARED_PURPOSE_REVIEWS,
                  ALTERNATE_SOURCE_HISTORY, PUBLISHER_MIGRATIONS, STABLE_RNG_RUNTIME, REVIEWED_LABELS, README_SOURCE_REVIEWS, REGISTRY_SOURCE_CHECKS, PARTIAL_REGISTRY, REGISTRY_REDIRECTS, ACADEMIC_REGISTRY,
                  STDLIB_PURPOSE, *STDLIB_EXAMPLE_INPUTS, *TAR_EXAMPLE_INPUTS,
                  SCRIPTS.parent / "data/description_reviews.jsonl", SCRIPTS.parent / "data/documented_examples.jsonl",
                  SCRIPTS.parent / "data/community_links.jsonl", SCRIPTS.parent / "data/downstream_references.jsonl"]
        inputs.append(SCRIPTS / "check_manual_links.py")
        inputs.extend((SCRIPTS / "integrate_labels.py", SCRIPTS.parent / "data/label-shards/1392/coverage.json"))
        inputs.append(SCRIPTS / "release_tags.py")
        if (root / RELEASE_TAG_PROJECTION).is_file():
            inputs.append(root / RELEASE_TAG_PROJECTION)
        if gap_labels.is_file():
            inputs.append(gap_labels)
        inputs.extend(sorted(EDITORIAL_V.glob("*.jsonl")))
        inputs.extend(path for path in (EDITORIAL_W / "release-descriptions.jsonl",
                                       EDITORIAL_W / "release-purpose.jsonl",
                                       EDITORIAL_W / "publisher-descriptions.jsonl") if path.is_file())
        inputs.extend(path for name in ("release-descriptions", "release-purpose", "publisher-source-tests", "citation-metadata")
                      if (path := EDITORIAL_X / f"{name}.jsonl").is_file())
        inputs.extend(path for name in ("release-descriptions", "release-purpose")
                      if (path := EDITORIAL_Y / f"{name}.jsonl").is_file())
        inputs.extend(path for directory in (EDITORIAL_Z, EDITORIAL_ZA, EDITORIAL_ZB)
                      for name in ("release-descriptions", "release-purpose", "publisher-descriptions")
                      if (path := directory / f"{name}.jsonl").is_file())
        inputs.extend(path for path in (SELECTED_ASSERTION, *PUBLISHER_SUITES) if path.is_file())
        inputs.extend(path for path in (WARM_IMPORT, BLOCKSPARSEARRAYS_TEST) if path.is_file())
        for pilot, manifest, *_ in MANIFEST_PILOTS:
            if pilot.is_file() and manifest.is_file():
                inputs.extend([pilot, manifest])
        if (manual_ledger := root / MANUAL_LEDGER).is_file():
            inputs.append(manual_ledger)
        reviewed = [path for group in ("fields", "topics", "descriptions") for path in staged_paths(root, group)]
        inputs.extend(staged_paths(root, "publisher_manuals"))
        identity = [path for group in IDENTITY_GROUPS for path in staged_paths(root, group)]
        if identity:
            inputs.extend(identity)
            if not all(path.is_file() for path in reviewed):
                raise ValueError("Missing catalog inputs required for reviewed release identity")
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
        inputs.append(SCRIPTS / "pkgeval_feed.py")
        if PKGEVAL_HISTORY_BOOTSTRAP.is_file():
            inputs.append(PKGEVAL_HISTORY_BOOTSTRAP)
        if pkgeval.is_file():
            inputs.append(pkgeval)
        started = monotonic()
        stamps = [file_stamp(path) for path in inputs]
        profile["explicit_inputs"] = {"paths": len(stamps), "stat_seconds": round(monotonic() - started, 3)}
        github_projects, github_code_projects, *other_projects = projects
        # Start the largest stores first so their reads can overlap the smaller scans.
        directories = [github_code_projects, github_projects, release_fields, release_receipts,
                       release_readmes, readmes, metadata, builds, raw / "reviewed-publisher-readmes",
                       reviewed_release_readmes, release_ci, *other_projects]

        def stamp_directory(directory):
            rows, timings = directory_stamps(directory, file_stamp)
            scope = str(directory.relative_to(root))
            print(f"Catalog input scope {scope}: {json.dumps(timings)}.", flush=True)
            return scope, rows, timings

        with ThreadPoolExecutor(max_workers=4) as executor:
            directory_results = executor.map(stamp_directory, directories)
            for scope, discover in (("general_receipts", lambda: receipt_paths(root / "build-census/offline-general")),
                                    ("full_receipts", lambda: full_receipt_paths(root))):
                start = monotonic()
                paths = discover()
                profile[scope] = {"paths": len(paths), "glob_seconds": round(monotonic() - start, 3)}
                start = monotonic()
                stamps.extend(file_stamp(path) for path in paths)
                profile[scope]["stat_seconds"] = round(monotonic() - start, 3)
                print(f"Catalog input scope {scope}: {json.dumps(profile[scope])}.", flush=True)
            for scope, rows, timings in directory_results:
                profile[scope] = timings
                stamps.extend(rows)
        execution_stamps = execution_receipt_stamps(root, include_sources=True)
        profile["execution_receipts"] = {"paths": len(execution_stamps)}
        stamps.extend(execution_stamps)
        inputs_digest = sha256(json.dumps(sorted(stamps)).encode()).hexdigest()
        print(f"Catalog input discovery and fingerprint: {monotonic() - began:.3f}s.", flush=True)
        print(f"Catalog input profile: {json.dumps(profile, sort_keys=True)}.", flush=True)
        if fingerprint_only:
            print(inputs_digest, flush=True)
            return
        lock = publication_lock(locks, root, wait)
        if not lock:
            return
        if ((root / "maintenance/catalog-commit.json").exists() or active != read_json(feed).get("active") or
                prior_receipt != (receipt.read_bytes() if receipt.is_file() else None)):
            print("Catalog publication advanced during fingerprinting. Discarding the input scan.", flush=True)
            return True
        previous = read_json(receipt)
        catalog = root / "catalog.jsonl"
        rails = SCRIPTS.parent.parent / "julia_packages"
        projection = sha256((rails / "app/services/catalog_import.rb").read_bytes()).hexdigest()
        projection_changed = previous.get("rails_projection_sha256") != projection
        if previous.get("inputs_sha256") == inputs_digest:
            if projection_changed:
                pin = previous["catalog_sha256"]
                folder = root / "snapshots" / pin
                history = root / "maintenance/fixture-tombstones.json"
                verify_snapshot(folder, pin)
                check_projection_files(folder, catalog, history)
                import_catalog(rails, catalog, dependencies, history,
                               lock=lock, snapshot=previous["catalog_sha256"])
                atomic_json(receipt, {**previous, "rails_projection_sha256": projection,
                                      "loaded_at": datetime.now(timezone.utc).isoformat()})
            else:
                refresh_readmes(rails)
            publish_coverage(root, catalog, rails, active, previous["catalog_sha256"])
            return

        staged = root / "catalog-staged.jsonl"
        staged_archive = root / "catalog-staged.jsonl.gz"
        fixture_tombstones = root / "maintenance/fixture-tombstones-staged.json"
        python = sys.executable
        compose = [python, SCRIPTS / "compose_catalog.py", census, staged, *projects,
                   "--github-metadata", metadata, "--github-readmes", readmes,
                   "--release-readmes", release_readmes, "--reviewed-release-readmes", reviewed_release_readmes,
                   "--release-ci", release_ci,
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
        checksum = root / "catalog.sha256"
        prior_hash = previous.get("catalog_sha256")
        if not prior_hash and checksum.is_file():
            prior_hash = checksum.read_text().split()[0]
        if prior_hash:
            compose.extend(["--previous-catalog", root / "snapshots" / prior_hash])
        if gap_labels.is_file():
            compose.extend(["--labels", gap_labels])
        composing = monotonic()
        counts = subprocess.check_output(compose, text=True)
        print(f"Catalog compose: {monotonic() - composing:.3f}s.", flush=True)
        publishing = monotonic()
        tombstones = json.loads(fixture_tombstones.read_bytes())
        catalog_hash = compress(staged, staged_archive, tombstones=tombstones)
        retain(staged_archive, root, prior_hash, registry_generation=generation, tombstones=tombstones)
        if catalog_hash == prior_hash and previous:
            if projection_changed:
                check_projection_files(root / "snapshots" / catalog_hash, catalog, fixture_tombstones)
                import_catalog(rails, catalog, dependencies, fixture_tombstones, lock=lock, snapshot=catalog_hash)
            else:
                refresh_readmes(rails)
            if projection_changed:
                previous["loaded_at"] = datetime.now(timezone.utc).isoformat()
            atomic_json(receipt, {**previous, "inputs_sha256": inputs_digest,
                                  "catalog_sha256": catalog_hash, "rails_projection_sha256": projection})
            publish_coverage(root, catalog, rails, active, catalog_hash)
            print(f"Catalog archive unchanged. Rails projection replay: {projection_changed}.", flush=True)
            return
        snapshot = root / "snapshots" / catalog_hash
        delta = read_json(snapshot / "manifest.json").get("delta")
        base_summary = summarize(root, staged, active, catalog_hash)
        atomic_json(coverage_path(root, catalog_hash), base_summary)
        delta_path = snapshot / "delta.jsonl.gz" if (
            delta and delta["from"] == prior_hash and previous and not projection_changed) else None
        job = {"previous": previous, "catalog_sha256": catalog_hash, "registry_generation": active,
               "inputs_sha256": inputs_digest, "rails_projection_sha256": projection, "counts": json.loads(counts),
               "raw_sha256": digest(staged), "history_sha256": digest(fixture_tombstones)}
        atomic_json(root / "maintenance/catalog-commit.json", job)
        importing = monotonic()
        import_catalog(rails, staged, dependencies, fixture_tombstones, delta_path,
                       lock=lock, delta_sha256=delta["sha256"] if delta_path else None, snapshot=catalog_hash,
                       delta_base=prior_hash if delta_path else None)
        imported = monotonic()
        print(f"Rails catalog import ({'delta' if delta_path else 'full'}): {imported - importing:.3f}s.", flush=True)
        finish_commit(root, job)
        print("Updated the catalog, bulk export, and preview database.", flush=True)
        publish_coverage(root, catalog, rails, active, catalog_hash, base_summary=base_summary)
        print(f"Catalog publication and coverage: {monotonic() - publishing - (imported - importing):.3f}s.", flush=True)


def import_catalog(rails, catalog, dependencies, fixture_tombstones, delta=None, *, lock, delta_sha256=None, snapshot=None, delta_base=None):
    env = dict(os.environ, JULIAPACKAGES_DEPENDENCIES=str(dependencies), JULIAPACKAGES_CATALOG=str(catalog),
               JULIAPACKAGES_FIXTURE_TOMBSTONES=str(fixture_tombstones))
    for key, value in (("JULIAPACKAGES_IMPORT_SNAPSHOT", snapshot), ("JULIAPACKAGES_IMPORT_BASE", delta_base)):
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    env.pop("JULIAPACKAGES_CATALOG_DELTA", None)
    if delta:
        env["JULIAPACKAGES_CATALOG_DELTA"] = str(delta)
    env.pop("JULIAPACKAGES_CATALOG_DELTA_SHA256", None)
    if delta and delta_sha256:
        env["JULIAPACKAGES_CATALOG_DELTA_SHA256"] = delta_sha256
    # Keep staged files locked if the publisher dies before Rails takes its database lock.
    subprocess.run(["/bin/sh", "-c", ". ./bin/dev_env.sh && exec bundle exec rails custom_seed:catalog_refresh"],
                   env=env, cwd=rails, check=True, pass_fds=(lock.fileno(),))


def refresh_readmes(rails):
    subprocess.run(["/bin/sh", "-c", ". ./bin/dev_env.sh && exec bundle exec rails custom_seed:catalog_readmes"],
                   cwd=rails, check=True)


def current_measurement(corpus, snapshot):
    return corpus.get("catalog_revision") == snapshot and not corpus.get("refresh_status")


def catch_up_passages(root, limit):
    # The publication lock is held through import, coverage measurement and discovery.
    maintenance = root / "maintenance"
    journal = maintenance / "passage-catch-up.json"
    publication = read_json(maintenance / "catalog-refresh.json")
    snapshot = publication.get("catalog_sha256")
    identity = {"snapshot": snapshot, "loaded_at": publication.get("loaded_at")}
    summary = read_json(coverage_path(root, snapshot)) if snapshot else {}
    summary = summary or read_json(root / "catalog-summary.json")
    if not snapshot or summary.get("catalog_revision") != snapshot:
        raise ValueError("Publish the catalog normally before passage catch-up")

    rails = SCRIPTS.parent.parent / "julia_packages"
    pending = read_json(journal)
    if pending and pending.get("publication") == identity:
        # A crash inside the importer can leave committed passages without a batch receipt.
        stats = pending.get("batch", {"stage": "interrupted"})
    else:
        missing = passage_gaps(rails)
        atomic_json(journal, {"publication": identity})
        stats = refresh_passages(root, root / "catalog.jsonl", rails, limit=limit,
                                 missing=missing, current_only=True,
                                 generation=summary.get("registry_refresh", {}).get("active_generation"))
        if stats.get("stage") != "complete":
            journal.unlink()
            raise RuntimeError(f"Passage catch-up incomplete: {stats['stage']}")
        if stats.get("attempts") == 0 and current_measurement(summary.get("passage_corpus", {}), snapshot):
            journal.unlink()
            return
        atomic_json(journal, {"publication": identity, "batch": stats})

    summary["passage_corpus"] = measure_passages(rails, snapshot, stats)
    save_summary(root, snapshot, summary)
    prepare_discovery(root, rails, snapshot)
    journal.unlink()
    print(json.dumps(summary["passage_corpus"], sort_keys=True), flush=True)


def publish_coverage(root, catalog, rails, generation, snapshot, *, base_summary=None):
    tail = root / "maintenance/passage-tail.json"
    identity = {"snapshot": snapshot, "registry_generation": generation}
    atomic_json(tail, {**identity, "state": "pending"})
    stats = {"stage": "failed"}
    try:
        cursor = root / "maintenance/passage-gap-cursor.json"
        after = read_json(cursor).get("after") or ""
        page = passage_gap_page(rails, after)
        print(f"Passage gap page: {len(page['missing'])} missing, through {page['through']}.", flush=True)
        stats = refresh_passages(root, catalog, rails, missing=set(page["missing"]), generation=generation)
        if stats.get("stage") == "complete":
            try:
                stats["publisher_readme_batch"] = refresh_publisher_readmes(root, catalog, rails)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"Publisher README refresh deferred: {type(error).__name__}", file=sys.stderr)
                stats["publisher_readme_batch"] = {"stage": "deferred", "error": type(error).__name__}
    finally:
        summary = refresh_summary(root, catalog, generation, snapshot, stats, base_summary=base_summary)
    if stats.get("stage") == "complete":
        if not current_measurement(summary.get("passage_corpus", {}), snapshot):
            raise RuntimeError("Passage coverage measurement incomplete")
        prepare_discovery(root, rails, snapshot)
        pending = {**identity, "state": "search_pending", "through": page["through"],
                   "publication": read_json(root / "maintenance/catalog-refresh.json")}
        atomic_json(tail, pending)
        finish_publication(root, rails, pending, summary)
    else:
        raise RuntimeError(f"Passage refresh incomplete: {stats['stage']}")


def finish_publication(root, rails, pending, summary):
    snapshot = pending["snapshot"]
    generation = pending["registry_generation"]
    maintenance = root / "maintenance"
    replay_search(root, rails, snapshot)
    record_daily_publication(root, snapshot, generation, summary)
    atomic_json(maintenance / "passage-gap-cursor.json", {"after": pending["through"]})
    (maintenance / "passage-catch-up.json").unlink(missing_ok=True)
    atomic_json(maintenance / "passage-tail.json", {"snapshot": snapshot, "registry_generation": generation,
                                                    "state": "complete"})


def replay_search(root, rails, snapshot, *, port=3777):
    """Retry a failed or unavailable replay on the next publication pass."""
    publication = read_json(root / "maintenance/catalog-refresh.json")
    corpus = read_json(coverage_path(root, snapshot)).get("passage_corpus") or {}
    identity = replay_identity(publication, snapshot, corpus)
    receipt = root / "maintenance/search-replay.json"
    previous = read_json(receipt)
    if valid_replay(previous, identity):
        return
    command = [sys.executable, rails / "bin/search_benchmark.py", "--port", str(port),
               "--snapshot", snapshot, "--minimum-task-hits", "7"]
    try:
        result = subprocess.run(command, cwd=rails, capture_output=True, text=True, timeout=300)
        output = json.loads(result.stdout) if result.stdout else None
        report = {"exit_code": result.returncode, "result": output, "error": result.stderr[-4000:]}
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        report = {"exit_code": None, "error": str(error)}
    print(f"Catalog search replay exit {report['exit_code']}.", flush=True)
    result = {"identity": identity, **report, "observed_at": datetime.now(timezone.utc).isoformat()}
    retained = root / "snapshots" / snapshot
    if not valid_replay(result, identity):
        atomic_json(receipt, result)
        raise RuntimeError("Catalog search replay failed or returned incomplete results")
    if retained.is_dir():
        atomic_json(retained / "search-replay.json", result)
    atomic_json(receipt, result)


def resume_passage_tail(root):
    pending = read_json(root / "maintenance/passage-tail.json")
    if pending.get("state") not in ("pending", "search_pending"):
        return False
    snapshot = read_json(root / "maintenance/catalog-refresh.json").get("catalog_sha256")
    generation = read_json(root / "maintenance/general-feed.json").get("active")
    if (snapshot, generation) != (pending.get("snapshot"), pending.get("registry_generation")):
        return False
    if not snapshot or (root / "catalog.sha256").read_text().split()[0] != snapshot:
        raise ValueError("Pending passage tail differs from the published catalog")
    summary = read_json(coverage_path(root, snapshot))
    if summary.get("catalog_revision") != snapshot:
        raise ValueError("Pending passage tail has no matching published coverage")
    if pending["state"] == "search_pending":
        if pending["publication"] != read_json(root / "maintenance/catalog-refresh.json"):
            return False
        if not current_measurement(summary.get("passage_corpus", {}), snapshot):
            raise ValueError("Pending search has no matching passage counts")
        finish_publication(root, SCRIPTS.parent.parent / "julia_packages", pending, summary)
        return True
    print(f"Resuming passage coverage for published catalog {snapshot}.", flush=True)
    publish_coverage(root, root / "catalog.jsonl", SCRIPTS.parent.parent / "julia_packages",
                     generation, snapshot, base_summary=summary)
    return True


def passage_gap_page(rails, after):
    cursor = f"'{UUID(after)}'::uuid" if after else "NULL"
    sql = (rails / "db/passage_gaps.sql").read_text().strip().removesuffix(";")
    options = os.environ.get("PGOPTIONS", "")
    environment = dict(os.environ, PGOPTIONS=f"{options} -c default_transaction_read_only=on -c statement_timeout=90000".strip())
    return json.loads(subprocess.check_output(
        ["/bin/sh", "-c", '. ./bin/dev_env.sh && exec psql -X -qAt -v ON_ERROR_STOP=1 '
         '-h "$JULIAPACKAGES_PG_SOCKET" -d julia_packages_development -c "$1"', "psql",
         f"PREPARE passage_gaps AS {sql}; EXECUTE passage_gaps({cursor}, 256);"],
        cwd=rails, text=True, timeout=120, env=environment,
    ))


def prepare_discovery(root, rails, snapshot):
    result = passage_task(rails, "prepare_discovery", JULIAPACKAGES_DISCOVERY_SNAPSHOT=snapshot,
                          JULIAPACKAGES_DISCOVERY_ROOT=str(root))
    publication = read_json(root / "maintenance/catalog-refresh.json")
    if (publication.get("catalog_sha256") != snapshot or result.get("snapshot") != snapshot
            or not result.get("loaded_at") or result["loaded_at"] != publication.get("loaded_at")):
        raise ValueError("Discovery projection does not match the publication")
    with (root / "snapshots" / snapshot / "explore-v1.json").open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != result.get("sha256"):
            raise ValueError("Discovery projection checksum mismatch")


def passage_task(rails, task, **variables):
    seconds = 180 if task == "passage_coverage" else 90
    options = os.environ.get("PGOPTIONS", "")
    # Bound reads on the server as well as the client so a timed-out task releases PostgreSQL I/O.
    environment = dict(os.environ, **variables, PGOPTIONS=f"{options} -c statement_timeout={seconds * 1000}".strip())
    return json.loads(subprocess.check_output(
        ["/bin/sh", "-c", '. ./bin/dev_env.sh && exec bundle exec rails "$1"', "rails", f"catalog:{task}"],
        cwd=rails, text=True, timeout=seconds + 60, env=environment,
    ))


def passage_gaps(rails):
    return set(passage_task(rails, "passage_gaps"))


def measure_passages(rails, snapshot, stats):
    started = monotonic()
    corpus = passage_task(rails, "passage_coverage")
    return {**corpus, "catalog_revision": snapshot, "observed_at": datetime.now(timezone.utc).isoformat(),
            "index_batch": stats, "measurement_seconds": round(monotonic() - started, 3)}


def coverage_path(root, snapshot):
    return root / "snapshots" / snapshot / "coverage.json"


def save_summary(root, snapshot, summary):
    path = coverage_path(root, snapshot)
    if path.parent.is_dir():
        atomic_json(path, summary)
    atomic_json(root / "catalog-summary.json", summary)


def summarize(root, catalog, generation, snapshot):
    mirror = read_json(root / "scheduled-mirror.json")
    inventory = root / mirror.get("inventory", "registry-v3.jsonl")
    command = [sys.executable, SCRIPTS / "catalog_summary.py", catalog, "--inventory", inventory]
    if generation:
        command.extend(["--registry-generation", generation])
    return {"catalog_revision": snapshot, **json.loads(subprocess.check_output(command, text=True))}


def refresh_summary(root, catalog, generation, snapshot, stats=None, *, base_summary=None):
    summary = base_summary if base_summary is not None else summarize(root, catalog, generation, snapshot)
    rails = SCRIPTS.parent.parent / "julia_packages"
    previous = next((corpus for path in (coverage_path(root, snapshot), root / "catalog-summary.json")
                     if (corpus := read_json(path).get("passage_corpus"))
                     and corpus.get("catalog_revision") == snapshot), {})
    try:
        publisher_import = (stats or {}).get("publisher_readme_batch", {}).get("import_receipt")
        if current_measurement(previous, snapshot) and stats and stats.get("attempts") == 0 and not publisher_import:
            summary["passage_corpus"] = previous
        else:
            summary["passage_corpus"] = measure_passages(rails, snapshot, stats)
    except (subprocess.SubprocessError, json.JSONDecodeError) as error:
        print(f"Passage coverage measurement failed: {error}", file=sys.stderr)
        if previous:
            summary["passage_corpus"] = {**previous, "refresh_status": "retained_after_measurement_failure"}
    save_summary(root, snapshot, summary)
    return summary


def record_daily_publication(root, snapshot, generation, summary):
    now = datetime.now(timezone.utc)
    daily = root / "maintenance/catalog-daily"
    daily.mkdir(exist_ok=True)
    manifest = read_json(root / "snapshots" / snapshot / "manifest.json")
    receipt = daily / f"{now.date().isoformat()}.json"
    atomic_json(receipt, {"observed_at": now.isoformat(), "snapshot": snapshot,
                          "registry_generation": generation, "delta": manifest.get("delta"),
                          "catalog_uuids": summary["catalog_uuids"],
                          "weekly_reconciliation": summary["weekly_reconciliation"]})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--local-only", action="store_true", help="Publish cached observations without fetching.")
    parser.add_argument("--registry-replay", type=Path, nargs=2, action="append", metavar=("EVIDENCE", "ARCHIVE"),
                        help="Stage a verified local registry archive through the acquisition and publication locks.")
    parser.add_argument("--probe-registries-only", action="store_true", help="Record one bounded batch of public registry HEAD checks.")
    parser.add_argument("--passage-catch-up", type=int, choices=range(1, 257), metavar="1-256",
                        help="Index missing current ordinary owners from checked local archives and bare trees.")
    parser.add_argument("--fingerprint-only", action="store_true", help="Measure the current inputs without publishing.")
    args = parser.parse_args()
    if args.fingerprint_only:
        if args.registry_replay or args.probe_registries_only or args.local_only or args.passage_catch_up:
            parser.error("Fingerprint measurement only reads existing inputs")
        publish(args.root.resolve(), fingerprint_only=True)
        sys.exit()
    if args.passage_catch_up:
        if args.registry_replay or args.probe_registries_only or args.local_only:
            parser.error("Passage catch-up uses the currently published catalog")
        publish(args.root.resolve(), wait=True, passage_catch_up=args.passage_catch_up)
        sys.exit()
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
