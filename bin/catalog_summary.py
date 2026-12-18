#!/usr/bin/env python3
"""Count unique catalog identities, mirror histories, and matching build observations."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from functools import cache
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
from urllib.parse import urlsplit

from build_census import (GENERAL, build_targets, jobs, matching_outcome, read_receipt, receipt_history, receipt_scope,
                          registry_fingerprint, registry_snapshot)
from census_full import ORIGINAL, READY, coordinate, current_admission, ready_rows, receipt_paths as full_receipt_paths
from discover import cached_project_observation, cached_repository_counts, missing_page_numbers
from github_catalog import github_repo
from mirror_repositories import repository_urls
from recover_release_trees import ARCHIVE_LIMIT_OUTCOMES, receipt_archive_path
from registry_census import fixture_registries, public_url
from reviewed_intake import reviewed_archived_origin, staged_paths, staged_rows
from storage_guard import FLOOR

PRIOR_GITHUB_SHORTFALLS = Path(__file__).resolve().parents[1] / "data/github-leaf-reconciliation.json"
LINKED_SOURCE_SCOPES = {
    "discourse": ("Julia Discourse", "First three Package Announcements pages, up to eight topic refreshes"),
    "general_registration_requests": ("General registration requests", "Newest 20 open new-package requests"),
    "joss": ("Journal of Open Source Software", "First two pages of the Julia paper listing"),
    "juliacon_proceedings": ("JuliaCon Proceedings", "Up to 12 pages of published proceedings"),
    "juliacon_schedule": ("JuliaCon schedule", "2024–2026 conference schedules"),
    "sourcehut": ("SourceHut", "First two pages each for Julia and .jl project searches"),
    "zenodo": ("Zenodo", "First two pages of software records with Julia keywords"),
}


def linked_discovery(root):
    sources = {}
    for path in sorted((root / "maintenance").glob("linked-discovery-*.json"), reverse=True):
        try:
            receipt = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        for key, (name, scope) in LINKED_SOURCE_SCOPES.items():
            observation = receipt["sources"].get(key)
            if not observation:
                continue
            checked_at = receipt["observed_at"]
            source = sources.setdefault(key, {"name": name, "scope": scope, "checked_at": checked_at,
                                              "status": observation["status"]})
            if "archive" in observation and "archive" not in source:
                source["archive"] = {**observation["archive"], "checked_at": checked_at}
                source["scope"] = "Three recent Package Announcements pages and a rolling archive page"
            if key == "zenodo" and observation.get("ordering") == "newest":
                source["scope"] = "Newest two pages of software records with Julia keywords"
            if observation["status"] == "observed" and "last_success" not in source:
                source["last_success"] = {"checked_at": checked_at, "repository_link_pairs": observation["links"]}
                if listing_time := observation.get("listing_fetched_at"):
                    source["last_success"]["listing_fetched_at"] = listing_time
        if all("last_success" in sources.get(key, {}) for key in LINKED_SOURCE_SCOPES):
            break
    return sources


def linked_project_checks(root):
    cache = root / "raw/discovery/linked-repositories.json"
    if not cache.is_file():
        return {}, {}
    hosts = {"bitbucket.org": ("Bitbucket", "bitbucket-projects"), "git.sr.ht": ("SourceHut", "sourcehut-projects")}
    checks, verified = {}, {}
    for repository in json.loads(cache.read_text()):
        host = urlsplit(repository).hostname
        if host not in hosts:
            continue
        name, directory = hosts[host]
        summary = checks.setdefault(host, {"name": name, "linked_repositories": 0, "observations": Counter(),
                                           "catalog_outcomes": Counter()})
        summary["linked_repositories"] += 1
        path = root / "raw" / directory / (sha256(repository.encode()).hexdigest() + ".json")
        if not path.is_file():
            summary["observations"]["pending"] += 1
            continue
        row = json.loads(path.read_text())
        summary["observations"][row["status"]] += 1
        if row["status"] == "verified":
            verified.setdefault(row["uuid"], []).append((host, repository))
    return checks, verified


def registry_catalog_reconciliation(inventory, catalog_claims):
    if not inventory.is_file():
        return None
    excluded_registries = fixture_registries()
    with inventory.open() as stream:
        active = {(row["uuid"], claim["registry"]["uuid"], claim["registry"]["sha256"])
                  for row in map(json.loads, stream) for claim in row["registrations"]
                  if claim["registry"]["uuid"] not in excluded_registries}
    matched = active & catalog_claims
    return {"eligible_uuids": len({uuid for uuid, _, _ in active}),
            "cataloged_uuids": len({uuid for uuid, _, _ in matched}),
            "active_registration_claims": len(active), "matched_registration_claims": len(matched),
            "missing_registration_claims": len(active - matched),
            "catalog_claims_outside_active_inventory": len(catalog_claims - active)}


def build_summary(inventory, queue, julia, results, history):
    build = Counter()
    observed = None
    queue_jobs = list(jobs(queue))
    queued = {(uuid, version): (name, uuid, version) for name, uuid, version in queue_jobs}
    census = queue.with_name("registry.jsonl" if queue.name == "build.tsv" else "registry-v3.jsonl")
    census = census if census.is_file() else inventory
    targets = build_targets(census, queue_jobs)
    excluded = fixture_registries()
    production = build_targets(census, queue_jobs, excluded)
    registry_set = registry_fingerprint(registry_snapshot(census, excluded))
    paths = {path.stem: path for path in results.glob("*.json")}
    for stem in paths.keys() | history.keys():
        path = paths.get(stem, results / f"{stem}.json")
        sources = [path, *history.get(stem, ())]
        observations = [read_receipt(source) for source in sources]
        observation = next((item for item in observations if item), {})
        key = (observation.get("uuid"), observation.get("version"))
        if (key not in queued or observation.get("julia") != julia
                or path.name != f"{key[0]}-{key[1]}.json"):
            build["outside_queue"] += 1
            continue
        scopes = [receipt_scope(item, queued[key], julia, targets.get(key[0])) for item in observations]
        index = scopes.index("exact_tree_matched") if "exact_tree_matched" in scopes else observations.index(observation)
        observation, scope = observations[index], scopes[index]
        build[scope] += 1
        terminal = matching_outcome(path, history, queued[key], julia, production.get(key[0]), registry_set)
        if terminal:
            build["production_classified"] += 1
            build["resolver_rejected"] += terminal == "resolver_rejected"
        if scope == "identity_mismatch":
            continue
        observed = max(observed or 0, sources[index].stat().st_mtime)
        build["observed"] += 1
        build["retry"] += scope != "exact_tree_matched" and terminal != "resolver_rejected"
        for phase in ("install", "precompile", "load", "test"):
            if scope == "exact_tree_matched" and observation.get(phase) is True:
                build[f"{phase}_passed"] += 1
        if error := observation.get("failure_class"):
            build[error] += 1
        if phase := observation.get("failure_phase"):
            build[f"{phase}_failed"] += 1
    build["queued"] = len(queued)
    build["production_eligible"] = len(production)
    build["historical_target_superseded"] = sum(target != production.get(uuid) for uuid, target in targets.items())
    build["production_pending"] = len(production) - build["production_classified"]
    for scope in ("exact_tree_matched", "version_only", "tree_conflict", "incomplete_manifest", "identity_mismatch",
                  "production_classified", "resolver_rejected"):
        build.setdefault(scope, 0)
    build["pending"] = len(queued) - build["exact_tree_matched"]
    return build, production, registry_set, observed


def reviewed_purpose_pairs(package):
    return {(label["category"], label["subcategory"]) for label in package.get("labels", [])
            if label["subcategory"] != "Binary artifacts"
            and label["method"] not in {"declared_purpose_rule", "registry_structure"}}


def label_review_disposition(package, reviewed):
    if reviewed:
        return "with_reviewed_purpose"
    state = (package.get("review") or {}).get("state")
    if state in {"insufficient_evidence", "no_public_description"}:
        return "without_public_description"
    if state == "pending_taxonomy":
        return "pending_taxonomy"
    if state == "pending_source_resolution":
        return "pending_source_resolution"
    if any(label["subcategory"] == "Binary artifacts" and label["method"] != "registry_structure"
           for label in package.get("labels", [])):
        return "with_operational_label_only"
    return "awaiting_label_review"


def label_review_sample(directory=Path(__file__).resolve().parent.parent / "data/label-shards"):
    receipt = directory / "1392/coverage.json"
    if not receipt.is_file():
        return None
    audit = json.loads(receipt.read_text())
    gold = audit["pooled_gold"]
    sample = {"evaluation": "tuning_set", "sampled_uuids": gold["uuids"], **gold["after"]}
    fresh_receipt = directory / "1394/coverage.json"
    if fresh_receipt.is_file():
        fresh = json.loads(fresh_receipt.read_text())
        spot_check = fresh.get("reported_spot_check") or {}
        deployed = fresh.get("deployed_filter")
        same_baseline = deployed == "1392" and fresh.get("catalog_sha256") == audit["catalog_sha256"]
        confirmed_rollout = (fresh.get("deployment_gate") or {}).get("deployed") is True
        if (same_baseline or confirmed_rollout) and deployed and spot_check.get("rule") == deployed:
            audit = fresh
            sample = {"evaluation": "fresh_test", **spot_check}
    fields = ("evaluation", "sampled_uuids", "precision", "recall", "precision_ci95", "recall_ci95", "seed", "rule")
    result = {**{key: sample[key] for key in fields if key in sample},
              "export_counts": {key: audit[key] for key in ("labeled", "no_public_description", "pending_taxonomy")},
              "review_export_catalog_sha256": audit["catalog_sha256"]}
    # Later label batches carry their own spot checks; report each one as measured.
    batches = []
    for path in sorted((directory.parent / "label-evidence").glob("*/merge.json")):
        receipt = json.loads(path.read_text())
        if check := receipt.get("spotcheck"):
            batches.append({"batch": path.parent.name, "labeled": receipt["labeled"], "labels_sha256": receipt["labels_sha256"],
                            **{key: check[key] for key in ("precision", "recall", "precision_ci95", "recall_ci95")}})
    labels = directory.parent / "labels.jsonl"
    if batches and labels.is_file() and sha256(labels.read_bytes()).hexdigest() == batches[-1]["labels_sha256"]:
        rows = [bool(json.loads(line).get("labels")) for line in labels.read_text().splitlines()]
        result["export_counts"] = {**result["export_counts"], "labeled": sum(rows), "no_public_description": rows.count(False)}
    if batches:
        result["batches"] = batches
    return result


def has_catalog_description(package):
    def present(text):
        return (text or "").strip() not in {"", "-", "—"}

    forge = package.get("forge") or {}
    return present((package.get("description_evidence") or {}).get("excerpt")) or (
        not package.get("subdir") and not package.get("stdlib") and not package.get("readme_source_conflict")
        and (package.get("source_authority") or {}).get("status") != "unresolved"
        and forge.get("description_scope") != "repository"
        and present(forge.get("description"))
    )


def bare_mirror_checker():
    """Check each candidate at most once in a coverage measurement."""
    @cache
    def names(directory):
        try:
            return set(os.listdir(directory))
        except FileNotFoundError:
            return set()
        except OSError:
            return None

    @cache
    def verified_bare(path):
        present = names(path.parent)
        return ((present is None or path.name in present)
                and (path / "HEAD").is_file() and (path / "objects").is_dir())

    return verified_bare


SHALLOW = "depth_one_blob_limit_1m"


def mirror_key(url):
    return sha256(url.encode()).hexdigest() + ".git"


def origin_identity(url):
    github = github_repo(url)
    return f"https://github.com/{github}" if github else url.rstrip("/").removesuffix(".git")


def unregistered_attempts(root):
    full = root / "repos-unregistered"
    # Read the active receipt first. The writer archives it before replacing it.
    active = full / "tranche.json"
    latest = active.read_bytes() if active.is_file() else None
    for path in (*sorted((full / "tranches").glob("*.json")), active):
        contents = latest if path == active else path.read_bytes()
        if contents is None:
            continue
        receipt = json.loads(contents)
        digest = sha256(contents).hexdigest()
        source = {"receipt": str(path.relative_to(root)), "sha256": digest,
                  "observed_at": receipt.get("observed_at")}
        if path == active:
            source["archive_on_rotation"] = f"repos-unregistered/tranches/{digest}.json"
        for index, row in enumerate(receipt["results"]):
            yield row, {**source, "result_index": index}


def unregistered_tree_coverage(root, rows, verified_bare=None, *, attempts=None, coordinates=None):
    """Match published project coordinates to retained mirror verification receipts."""
    if verified_bare is None:
        verified_bare = bare_mirror_checker()
    full, shallow = root / "repos-unregistered", root / "repos-unregistered-shallow"
    verified, history_scopes, scope_ranks = {}, {}, {}
    if attempts is None:
        attempts = unregistered_attempts(root)
    for row, source in attempts:
        if row["status"] != "verified" or not (proof := row.get("scope_proof")):
            continue
        url = row["url"]
        history_scope = row.get("history_scope", "whole_history")
        mirror = (shallow if history_scope == SHALLOW else full) / mirror_key(url)
        if not verified_bare(mirror):
            continue
        key = row["uuid"], url.rstrip("/").removesuffix(".git").casefold(), proof.get("subdir"), row["commit"]
        scopes = history_scopes.setdefault(key, {})
        # Archive filenames are receipt hashes, rather than observation dates.
        rank = bool(proof.get("tree")), proof["observed_at"]
        scope_key = key, history_scope
        if rank >= scope_ranks.get(scope_key, (False, "")):
            scope_ranks[scope_key] = rank
            scopes[history_scope] = {**source, "mirror": str(mirror.relative_to(root)),
                                     "origin": url, "tree": proof.get("tree")}
        previous = verified.get(key, {})
        # Keep both scope receipts. Prefer whole-history evidence at an exact tie.
        overall_rank = (*rank, history_scope == "whole_history")
        previous_rank = (bool(previous.get("tree")), previous.get("observed_at", ""),
                         previous.get("history_scope") == "whole_history")
        if overall_rank >= previous_rank:
            verified[key] = {"tree": proof.get("tree"), "observed_at": proof["observed_at"],
                             "history_scope": history_scope}
    by_host = {}
    for uuid, repository, subdir, revision in rows:
        host = urlsplit(repository).hostname
        coverage = by_host.setdefault(host, {"latest": Counter(), "current_by_history_scope": Counter(),
                                            "last_verified_at": None, "trees": {}})
        key = uuid, repository.casefold(), subdir, revision
        if not revision:
            status = "no_pinned_revision"
        elif proof := verified.get(key):
            status = "tree_verified" if proof["tree"] else "commit_verified_tree_unrecorded"
            coverage["current_by_history_scope"].update(history_scopes[key].keys())
            coverage["last_verified_at"] = max(coverage["last_verified_at"] or "", proof["observed_at"])
            if proof["tree"]:
                coverage["trees"][uuid] = {"revision": revision, **proof}
        else:
            status = "awaiting_matching_mirror_receipt"
        coverage["latest"][status] += 1
        if coordinates is not None:
            coordinates[uuid, repository, subdir, revision] = (status, history_scopes.get(key, {}))
    return by_host


def reviewed_mirror_holds(root, registry_generation):
    path = root / "maintenance/mirror-origin-holds.jsonl"
    if not path.is_file():
        return {}
    holds = {}
    for line in path.read_bytes().splitlines():
        row = json.loads(line)
        if row["registry_generation"] != registry_generation:
            continue
        evidence = (root / row["evidence"]).resolve()
        if (not row["reason"].strip() or not evidence.is_relative_to(root.resolve())
                or not evidence.is_file()):
            raise ValueError(f"Incomplete mirror hold evidence in {path}")
        with evidence.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != row["evidence_sha256"]:
                raise ValueError(f"Mirror hold evidence checksum differs in {path}")
        key = row["scope"], row["origin"]
        if key in holds:
            raise ValueError(f"Duplicate mirror hold in {path}: {key}")
        holds[key] = {**row, "decision": str(path.relative_to(root)),
                      "decision_sha256": sha256(line).hexdigest()}
    return holds


def mirror_origin_coverage(root, registered, unregistered, demanded, attempts, coordinates,
                           verified_bare, holds, details=None):
    """Reconcile the published origin denominators against policy and retained custody."""
    aliases = defaultdict(set)
    retries = {}
    current_commits = {(origin_identity(origin), revision)
                       for _, origin, _, revision in coordinates if revision}
    shallow = {}
    for row, source in attempts:
        origin = origin_identity(row["url"])
        aliases[origin].add(row["url"])
        scope = row.get("history_scope", "whole_history")
        key = origin, scope
        stamp = source["observed_at"] or ""
        if key not in retries or stamp > (retries[key]["observed_at"] or ""):
            retries[key] = {**source, "result": row["status"]}
        if (scope == SHALLOW and row["status"] == "verified" and row.get("scope_proof")
                and (origin, row["commit"]) in current_commits):
            mirror = root / "repos-unregistered-shallow" / mirror_key(row["url"])
            if verified_bare(mirror):
                shallow[origin] = {**source, "mirror": str(mirror.relative_to(root)),
                                   "origin": row["url"], "commit": row["commit"]}

    backfill = Counter()
    for (uuid, origin, subdir, revision), (status, scopes) in coordinates.items():
        if status != "tree_verified":
            backfill[status] += 1
            if details is not None:
                details["exact_source_backfill_rows"].append(
                    {"uuid": uuid, "origin": origin, "subdir": subdir, "commit": revision,
                     "reason": status, "evidence": scopes})

    result = {}
    for scope, origins in (
        ("registered", registered),
        ("unregistered_whole_history", (url for url in unregistered if origin_identity(url) in demanded)),
        ("unregistered_label_only", (url for url in unregistered if origin_identity(url) not in demanded)),
    ):
        hosts = defaultdict(Counter)
        for origin in sorted(origins):
            identity = origin_identity(origin)
            label_only = scope == "unregistered_label_only"
            candidates = (origin, *sorted(aliases.get(identity, set()) - {origin}))
            stores = ("repos",) if scope == "registered" else ("repos", "repos-unregistered")
            full = next((path for url in candidates for store in stores
                         if verified_bare(path := root / store / mirror_key(url))
                         and not (path / "shallow").exists()), None)
            if full is not None:
                status, evidence = "verified_whole_history", {"mirror": str(full.relative_to(root))}
            elif label_only and identity in shallow:
                status, evidence = "approved_depth_one", shallow[identity]
            elif (hold := holds.get((scope, origin))) is not None:
                status, evidence = "terminal_hold", hold
            else:
                status = "pending"
                if scope == "registered":
                    receipt = root / "maintenance/registered-mirror-attempts" / mirror_key(origin).replace(".git", ".json")
                    evidence = {**json.loads(receipt.read_bytes()), "receipt": str(receipt.relative_to(root))} if receipt.is_file() else {}
                else:
                    evidence = retries.get((identity, SHALLOW if label_only else "whole_history"), {})
                if evidence.get("result") == "verified":
                    reason = "prior_verification_lacks_current_custody_witness"
                else:
                    reason = evidence.get("result", "awaiting_attempt_receipt")
                evidence = {**evidence, "reason": reason}
            counts = hosts[urlsplit(origin).hostname]
            counts["eligible"] += 1
            counts[status] += 1
            if status in {"verified_whole_history", "approved_depth_one"}:
                counts["completed"] += 1
            if details is not None:
                details["origins"].append({"origin": origin, "scope": scope, "status": status, "evidence": evidence})
        fields = ("eligible", "completed", "verified_whole_history", "approved_depth_one", "terminal_hold", "pending")
        result[scope] = {"counts": {key: sum(host[key] for host in hosts.values()) for key in fields},
                         "by_host": {host: {key: counts[key] for key in fields} for host, counts in sorted(hosts.items())}}
    result["exact_source_backfill"] = dict(backfill)
    return result


def reconciliation_window(registries, partitions, observed_at):
    """Describe the age and outcomes of each authority and terminal partition."""
    cutoff = observed_at.timestamp() - 7 * 86400
    registry = Counter()
    for row in registries.values():
        checked = row.get("checked_at")
        if not checked or datetime.fromisoformat(checked).timestamp() < cutoff:
            registry["due"] += 1
        else:
            registry[row["outcome"]] += 1
    forges = {}
    for source, status, stamp in partitions:
        outcomes = forges.setdefault(source, Counter())
        outcomes["due" if stamp < cutoff else status] += 1
    return {"window_days": 7, "observed_at": observed_at.isoformat(),
            "registries": registry, "forge_partitions": forges}


def summary(snapshot, inventory, queue, julia, registry_generation=None, mirror_details=None):
    root = snapshot.parent
    hosts = {"registered": Counter(), "unregistered": Counter(), "stdlib_only": Counter()}
    coverage = Counter()
    label_review = Counter({key: 0 for key in ("with_reviewed_purpose", "without_public_description",
                                               "pending_taxonomy", "pending_source_resolution",
                                               "with_operational_label_only", "awaiting_label_review")})
    registrations_by_registry = Counter()
    catalog_claims = set()
    revisions = set()
    seen = set()
    upstream = {}
    projected_full = set()
    projected_current_full = {}
    projected_current_tail = {}
    unregistered_origins = set()
    unregistered_rows = []
    demanded = set()
    dependency_index = root / "registry-current" / (registry_generation or "") / "dependencies.tsv"
    dependents = set()
    if registry_generation and dependency_index.is_file():
        with dependency_index.open() as stream:
            dependents = {line.rstrip("\n").split("\t")[1] for line in stream}
    linked_checks, linked_verified = linked_project_checks(root)
    with snapshot.open() as stream:
        for line in stream:
            package = json.loads(line)
            uuid = package["uuid"]
            if uuid in seen:
                raise ValueError(f"Duplicate catalog UUID: {uuid}")
            seen.add(uuid)
            projected_full.update((uuid, row["registry"], row["version"], row["tree"])
                                  for row in package.get("runtime_observations", ())
                                  if row["queue_scope"] == "original_full")
            for row in package.get("runtime_observations", ()):
                if row["queue_scope"] == "current_full" and row["environment_current"]:
                    key = uuid, row["registry"], row["version"], row["tree"]
                    projected_current_full.setdefault(key, row["runtime_status"])
                    if row.get("scheduled_tail"):
                        projected_current_tail.setdefault(key, row["runtime_status"])
            host = urlsplit(package["repository"] or "").hostname or "unknown"
            registrations = package["registrations"]
            stdlib = bool(package.get("stdlib"))
            kind = "registered" if registrations else ("stdlib_only" if stdlib else "unregistered")
            hosts[kind][host] += 1
            unresolved = kind == "unregistered" and (package.get("source_authority") or {}).get("status") == "unresolved"
            coverage["unresolved_source_uuids"] += unresolved
            origin = (package["repository"] or "").rstrip("/").removesuffix(".git")
            for linked_host, linked_repository in linked_verified.pop(uuid, ()):
                outcome = "source_unresolved" if unresolved or not origin else (
                    "same_source" if linked_repository == origin else "cataloged_with_different_source")
                linked_checks[linked_host]["catalog_outcomes"][outcome] += 1
            if (kind == "unregistered" and not unresolved
                    and (origin := public_url(package.get("repository")))):
                origin = origin.rstrip("/").removesuffix(".git")
                unregistered_origins.add(origin)
                if (uuid in dependents or
                        ((package.get("downloads") or {}).get("successful_user_requests") or 0) > 0):
                    demanded.add(origin_identity(origin))
                forge = package.get("forge") or {}
                revision = ((forge.get("defaultBranchRef") or {}).get("target") or {}).get("oid")
                revision = revision or (package.get("project_declarations") or {}).get("revision")
                unregistered_rows.append((uuid, origin, package.get("subdir"), revision))
            topical = [label for label in package.get("labels", []) if label["subcategory"] != "Binary artifacts"]
            coverage["uuids_with_purpose_labels"] += bool(topical)
            reviewed = reviewed_purpose_pairs(package)
            label_review[label_review_disposition(package, reviewed)] += 1
            coverage["uuids_with_first_reviewed_purpose"] += bool(reviewed)
            coverage["uuids_with_multiple_reviewed_purposes"] += len(reviewed) > 1
            coverage["uuids_awaiting_first_reviewed_purpose"] += not reviewed
            coverage["uuids_awaiting_review_with_unresolved_source"] += not reviewed and unresolved
            coverage["uuids_awaiting_review_without_source_dispute"] += not reviewed and not unresolved
            coverage["standard_library"] += stdlib
            coverage["official_package_manuals"] += not stdlib and any(
                link["role"] == "manual" for link in package.get("documentation_evidence", []))
            coverage["stdlib_registered"] += stdlib and bool(registrations)
            coverage["stdlib_official_manual"] += stdlib and package["stdlib"]["documentation"] != package["stdlib"]["source"]
            for registration in registrations:
                registry = registration["registry"]
                registrations_by_registry[registry["uuid"]] += 1
                catalog_claims.add((uuid, registry["uuid"], registry["sha256"]))
                revisions.add((registry["uuid"], registry["archive"], registry["sha256"]))
            coverage[f"{kind}_forge"] += bool(package.get("forge"))
            coverage[f"{kind}_readme"] += bool(package.get("readme"))
            coverage[f"{kind}_pinned_module"] += bool((package.get("project_declarations") or {}).get("module"))
            coverage[f"{kind}_description_evidence"] += bool(package.get("description_evidence"))
            coverage["displayed_catalog_description"] += has_catalog_description(package)
            coverage[f"{kind}_download_windows"] += bool(package.get("downloads"))
            coverage[f"{kind}_upstream_ci_checked"] += bool(package.get("upstream_ci"))
            coverage[f"{kind}_upstream_ci_observed"] += any(
                item["status"] == "observed" for item in package.get("upstream_ci", []))
            version = package.get("latest_version")
            latest = {(row["registry"]["uuid"], version, release["git-tree-sha1"])
                      for row in registrations if (release := row.get("versions", {}).get(version))
                      and release.get("git-tree-sha1") and not release.get("yanked")}
            verified = {(row["registry"], row["version"], row["tree"])
                        for row in package.get("release_observations", []) if row["status"] == "verified_exact_tree"}
            coverage["current_registered_release_claims"] += len(latest)
            coverage["current_registered_release_claims_with_verified_archive"] += len(latest & verified)
            for status in sorted(ARCHIVE_LIMIT_OUTCOMES | {"http_404"}):
                failed = {(row["registry"], row["version"], row["tree"])
                          for row in package.get("release_observations", []) if row["status"] == status}
                coverage[f"current_release_archive_{status}"] += len((latest & failed) - verified)
            coverage["current_license_reference_matches"] += sum(
                "text_match" in file for item in package.get("release_fields", []) for file in item.get("license_files", [])
                if (item["registry"], item["version"], item["tree"]) in latest)
            for field in ("project", "documentation", "citations", "license_files", "test_entry", "ci_configs",
                          "changelogs", "binary_artifacts", "pkg_apps"):
                coverage[f"{kind}_archive_{field}"] += any(
                    field in item and item.get("verification") != "exact_bare_git_tree"
                    and (field != "project" or item[field].get("verification") != "exact_bare_git_tree")
                    and (field != "license_files" or any(file.get("verification") != "exact_bare_git_tree" for file in item[field]))
                    for item in package.get("release_fields", []))
                bare = any(field in item for item in package.get("bare_release_fields", []))
                if field == "project":
                    bare |= any("project" in item and "exact_bare_git_tree" in
                                (item.get("verification"), item["project"].get("verification"))
                                for item in package.get("release_fields", []))
                coverage[f"{kind}_bare_git_{field}"] += bare
            for evidence in (package.get("pkgeval"), *package.get("historical_pkgeval", [])):
                if not evidence:
                    continue
                report = upstream.setdefault(evidence["report_sha256"], {
                    **{key: evidence[key] for key in ("date", "source", "julia_build", "platform", "report_sha256")},
                    "matched_latest": 0, "matched_historical": 0, "publisher_identity_conflicts": 0, "statuses": Counter(),
                })
                if evidence is package.get("pkgeval"):
                    report["matched_latest"] += 1
                    report["statuses"][evidence["status"]] += 1
                else:
                    report["matched_historical"] += 1
                report["publisher_identity_conflicts"] += "publisher_identity_conflict" in evidence

    for origins in linked_verified.values():
        for host, _ in origins:
            linked_checks[host]["catalog_outcomes"]["not_in_catalog"] += 1

    mirror = Counter()
    verified_bare = bare_mirror_checker()
    registered_origins = set(repository_urls(inventory))
    for url in registered_origins:
        host = urlsplit(url).hostname
        path = root / "repos" / (sha256(url.encode()).hexdigest() + ".git")
        mirror[host, "eligible"] += 1
        # The mirror worker publishes this exact directory name only after fsck succeeds.
        mirror[host, "verified_bare"] += int(verified_bare(path))

    results = root / "build-census" / f"julia-{julia}"
    history = receipt_history(results)
    build, production, registry_set, observed = build_summary(inventory, queue, julia, results, history)
    recovered = set()
    recovery_outcomes = Counter()
    for path in (root / "release-trees/receipts").glob("*.json"):
        receipt = json.loads(path.read_text())
        recovery_outcomes[receipt["status"]] += 1
        if receipt["status"] == "verified_exact_tree" and receipt_archive_path(path.parent.parent, receipt):
            recovered.add((receipt["uuid"], receipt["version"], receipt["tree"]))
    discovery = {}
    partition_checks = []
    reconciliation = {row["partition"] for row in json.loads(PRIOR_GITHUB_SHORTFALLS.read_text())}
    for path in (root / "raw/discovery/coverage").glob("*.json"):
        receipt = json.loads(path.read_text())
        partition = receipt["partition"]
        source = "github-code" if partition.startswith("github-code-") else partition.split("-", 1)[0]
        current = discovery.setdefault(source, {"partitions": Counter(), "last_observed_at": 0, "retries": []})
        status = receipt["status"]
        counts = None
        if source == "github-code" and status != "split":
            measured, counts = cached_project_observation(path.parent.parent, partition, receipt["expected_pages"])
            status = "stale" if status == "stale" and measured == "stable" else measured
            totals = current.setdefault("leaf_totals", Counter())
            for key in ("advertised", "received_rows", "unique_locations", "nonpublic_rows_excluded"):
                totals[key] += (counts or {}).get(key, 0)
            totals["leaves_with_exclusion_counts"] += "nonpublic_rows_excluded" in (counts or {})
        if (source == "github" and status in {"pages_observed", "repository_count_mismatch"}
                and (partition in reconciliation or missing_page_numbers(path.parent.parent, partition, receipt["expected_pages"]))):
            _, complete, counts = cached_repository_counts(path.parent.parent, partition, receipt)
            status = "pages_observed" if complete else "repository_count_mismatch"
        if not status.startswith("split"):
            checked_at = receipt["observed_at"]
            weekly_status = status
            if source == "github" and receipt.get("expected_pages"):
                raw = path.parent.parent
                first = raw / f"{partition}-1.json"
                last = raw / f"{partition}-{receipt['expected_pages']}.json"
                checked_at = min((probe.stat().st_mtime if probe.is_file() else 0) for probe in (first, last))
                weekly = root / "maintenance/weekly-github" / path.name
                if (counts or {}).get("missing_page_numbers"):
                    checked_at = 0
                elif weekly.is_file():
                    check = json.loads(weekly.read_bytes())
                    if check["attempted_at"] > checked_at:
                        checked_at, weekly_status = check["attempted_at"], check["status"]
            partition_checks.append((source, weekly_status, checked_at))
        current["partitions"][status] += 1
        current["last_observed_at"] = max(current["last_observed_at"], receipt["observed_at"])
        if status.startswith("http_"):
            current["retries"].append({key: receipt[key] for key in ("partition", "status", "next_page", "retry_after")})
        elif status in {"repository_count_mismatch", "project_count_mismatch", "capped", "incomplete", "stale", "missing_pages"}:
            current.setdefault("reconciliation", []).append({"partition": partition, **(counts or {
                key: receipt.get(key) for key in ("advertised", "unique_repositories", "received_rows")
            }), "retry_after": receipt.get("reconciliation_retry_after")})
    for coverage_row in discovery.values():
        coverage_row["last_observed_at"] = datetime.fromtimestamp(coverage_row["last_observed_at"], timezone.utc).isoformat()
        coverage_row["retries"].sort(key=lambda row: row["partition"])
        if "reconciliation" in coverage_row:
            coverage_row["reconciliation"].sort(key=lambda row: row["partition"])
    tranche_path = results.parent / f"first-tranche-julia-{julia}.json"
    tranche = json.loads(tranche_path.read_text()) if tranche_path.is_file() else None
    queued = {(uuid, version): (name, uuid, version) for name, uuid, version in jobs(queue)}
    smoke = []
    for path in (results.parent / "sandbox-smoke").glob("**/*.json"):
        receipt = read_receipt(path)
        key = (receipt.get("uuid"), receipt.get("version"))
        if key in queued and receipt_scope(receipt, queued[key], julia, production.get(key[0])) == "exact_tree_matched":
            smoke.append(receipt)
    registry_feed = root / "maintenance/general-feed.json"
    refresh = json.loads(registry_feed.read_text()) if registry_feed.is_file() else {}
    pinned_archives = {uuid: archive for uuid, archive, _ in revisions}
    source_checks = {}
    for uuid, archive in pinned_archives.items():
        check = refresh.get("sources", {}).get(uuid, {})
        source_checks[uuid] = {key: check.get(key) for key in ("checked_at", "observed_head", "outcome")}
        source_checks[uuid]["archive"] = archive
        source_checks[uuid]["outcome"] = source_checks[uuid]["outcome"] or "unchecked"
    active = registry_generation or refresh.get("active")
    current = None
    if active and (active_queue := root / "registry-current" / active / "build.tsv").is_file():
        counts, _, fingerprint, _ = build_summary(inventory, active_queue, julia, results, history)
        mirror_path = root / "scheduled-mirror.json"
        scheduled = json.loads(mirror_path.read_text()) if mirror_path.is_file() else {}
        ready = scheduled.get("inventory") == str(active_queue.with_name("registry.jsonl").relative_to(root)) and scheduled.get("state") in {"complete", "partial"}
        admission = "waiting_for_initial_classification" if build["production_pending"] else (
            "waiting_for_verified_offline_inputs" if ready else "waiting_for_generation_mirror")
        current = {"generation": active, "queue": str(active_queue.relative_to(root)), "counts": counts,
                   "registry_set_sha256": fingerprint, "admission": admission}
    tranche_path = root / "repos-unregistered/tranche.json"
    active_inventory = root / "registry-current" / (registry_generation or "") / "registry.jsonl"
    if registry_generation and active_inventory.is_file() and active_inventory != inventory:
        registered_origins = set(repository_urls(active_inventory))
    unregistered_origins.difference_update(url.rstrip("/").removesuffix(".git") for url in registered_origins)
    if not registry_generation or not dependency_index.is_file():
        # Without the pinned dependency index, there is no label-only policy decision.
        demanded.update(map(origin_identity, unregistered_origins))
    unregistered_histories = 0
    for origin in unregistered_origins:
        key = sha256(origin.encode()).hexdigest() + ".git"
        unregistered_histories += any(verified_bare(path)
                                      for path in (root / "repos" / key, tranche_path.parent / key))
    unregistered = {}
    if tranche_path.is_file():
        latest = json.loads(tranche_path.read_text())
        results = latest["results"]
        unregistered = {key: latest[key] for key in ("observed_at", "state", "registered_reserve_bytes", "tranche_bytes")}
        unregistered.update({key: latest[key] for key in ("catalog", "build_source_reserve_bytes", "build_reserve_bytes", "outcomes") if key in latest})
        unregistered.update(selected=len(latest["selected"]), attempted=len(results),
                            verified=sum(row["status"] == "verified" for row in results),
                            allocated_bytes=sum(row["allocated_bytes"] for row in results))
    attempts = list(unregistered_attempts(root))
    coordinates = {}
    unregistered_latest = unregistered_tree_coverage(
        root, (row for row in unregistered_rows if row[1] in unregistered_origins), verified_bare,
        attempts=attempts, coordinates=coordinates)
    reconciliation = mirror_origin_coverage(
        root, registered_origins, unregistered_origins, demanded, attempts, coordinates, verified_bare,
        reviewed_mirror_holds(root, registry_generation) if registry_generation else {},
        details=mirror_details)
    reconciliation["registry_generation"] = registry_generation
    reconciliation["label_only_policy_available"] = bool(registry_generation and dependency_index.is_file())
    plan_path = root / "scheduled-mirror.json"
    plan = json.loads(plan_path.read_text()) if plan_path.is_file() else {}
    measured_plan = {}
    if root / plan.get("inventory", "") == inventory:
        measured_plan = {key: plan[key] for key in ("inventory", "state", "remaining_budget_bytes", "known_pending",
                                                    "unknown_pending", "measured_at") if key in plan}
    offline = root / "build-census/offline-general"
    general = {}
    original = "9356e224e4d8adee451ff4e7cb2bfee75af7792f74aee5b5ae476977d25b083f"
    for scope, pin in (("original", original), ("current", active)):
        if pin and (path := offline / scope / pin / "latest.json").is_file():
            report = json.loads(path.read_text())
            general[scope] = {key: value for key, value in report.items() if key != "receipt"}
    if active and "current" not in general:
        from census_general import observations, plan

        generation_pin, registry, eligible, counts = plan(root, "current", active)
        location = offline / "current" / generation_pin
        historical, _ = observations(offline, eligible, location)
        general["current"] = {
            "pending_after": counts["general"], "targets": counts,
            "registry_generation": generation_pin,
            "registry_set_sha256": registry_fingerprint({GENERAL: registry}),
            "historically_verified_exact_releases": len(historical),
            "historical_environment_counts": Counter(row["registry_set_sha256"] for row in historical.values()),
        }
    if current and (offline_current := general.get("current")):
        outcomes = offline_current.get("latest_outcomes", {})
        current["bootstrap_admission"] = current["admission"]
        current["offline_general_admission"] = (
            "complete" if offline_current["pending_after"] == 0 else
            "observed" if sum(outcomes.values()) else "awaiting_first_attempt"
        )
    alternate = []
    alternate_preflight = {}
    for scope, pin in (("alternate", active), ("original_alternate", original)):
        if not pin:
            continue
        location = offline / scope / pin
        preflight = location / "preflight.json"
        reports = [json.loads(path.read_text()) for path in location.glob("*/latest.json")]
        for report in reports:
            report.pop("receipt", None)
        alternate.extend(reports)
        if preflight.is_file():
            scan = json.loads(preflight.read_text())
            alternate_preflight[scope] = {
                "pin": pin, "counts": scan["counts"],
                "observed_at": datetime.fromtimestamp(preflight.stat().st_mtime, timezone.utc).isoformat(),
                "candidate_registry_sets": len({row["registry"] for row in scan["representative_candidates"]}),
                "observed_registry_sets": len(reports),
                "verified_candidates": sum(report["verified_candidates"] for report in reports),
            }
    full_progress = {}
    if (paths := full_receipt_paths(root)) and (root / READY).is_file():
        ready = {coordinate({**row, "registry_uuid": row["registry"]}) for row in ready_rows(root)}
        outcomes = {}
        for receipt in sorted((json.loads(path.read_text()) for path in paths), key=lambda row: row["observed_at"]):
            for row in receipt["results"]:
                key = coordinate(row["request"])
                status = row["status"]
                if key not in outcomes or status == "verified" or outcomes[key] != "verified":
                    outcomes[key] = status
        ready_attempted = ready & outcomes.keys()
        full_progress = {
            "eligible_original": json.loads(ORIGINAL.read_text())["eligible"],
            "source_ready": len(ready), "source_ready_attempted": len(ready_attempted),
            "source_ready_pending": len(ready - ready_attempted),
            "durable_outcomes": Counter(outcomes.values()), "catalog_exact_coordinates": len(projected_full),
        }
    current_full = {}
    if current_pin := current_admission(active):
        current_full = {
            "registry_generation": active, "registry_set_sha256": current_pin["registry_set_sha256"],
            "eligible_current": current_pin["eligible"], "admitted_cohort": len(current_pin["cohort"]),
            "durable_outcomes": Counter(projected_current_full.values()),
            "catalog_exact_coordinates": len(projected_current_full),
            "scheduled_tail": {"maximum_roots_per_cycle": 4, "cycle_seconds": 600,
                               "admission_window_seconds": 300, "outcomes": Counter(projected_current_tail.values())},
        }
    archived_only = []
    if all(path.is_file() for path in staged_paths(root, "archived_origins")):
        archived_only = [reviewed_archived_origin(row)
                         for uuid, leads in staged_rows(root, "archived_origins").items() if uuid not in seen
                         for row in leads if row["relationship"] == "current_publisher_unavailable"]
    campaign = root / "build-census/campaign-1377zzzs/latest.json"
    census = json.loads(campaign.read_bytes()) if campaign.is_file() else {}
    census.pop("package_shards", None)
    if census.get("registry_generation") != active:
        census = {}
    observed_at = datetime.now(timezone.utc)
    return {
        "observed_at": observed_at.isoformat(),
        "weekly_reconciliation": reconciliation_window(source_checks, partition_checks, observed_at),
        "catalog_uuids": len(seen),
        "archived_only_projects": archived_only,
        "packages_by_host": hosts,
        "registry_identities": len(registrations_by_registry),
        "registry_reconciliation": registry_catalog_reconciliation(
            root / "registry-current" / active / "registry.jsonl", catalog_claims) if active else None,
        "registry_refresh": {"active_generation": active, "sources": source_checks,
                             "outcomes": Counter(row["outcome"] for row in source_checks.values())},
        "registry_revisions": [{"uuid": uuid, "archive": archive, "sha256": checksum,
                                "packages": registrations_by_registry[uuid]}
                               for uuid, archive, checksum in sorted(revisions)],
        "evidence_coverage": coverage,
        "label_review": dict(label_review),
        "label_review_sample": label_review_sample(),
        "discovery": discovery,
        "linked_discovery": linked_discovery(root),
        "linked_project_checks": linked_checks,
        "pkgeval": list(upstream.values()),
        "mirror": {"inventory": inventory.name, "eligible": sum(value for (_, key), value in mirror.items() if key == "eligible"),
                   "verified_bare": sum(value for (_, key), value in mirror.items() if key == "verified_bare"),
                   "verified_releases": len(recovered), "distinct_recovered_trees": len({row[2] for row in recovered}),
                   "release_recovery_outcomes": recovery_outcomes, "unregistered_tranche": unregistered,
                   "registered_plan": measured_plan,
                   "unregistered_eligible": len(unregistered_origins), "unregistered_verified_bare": unregistered_histories,
                   "unregistered_latest_by_host": unregistered_latest,
                   "origin_reconciliation": reconciliation,
                   "sandia_free_bytes": shutil.disk_usage(root).free, "sandia_floor_bytes": FLOOR,
                   "by_host": {host: {key: mirror[host, key] for key in ("eligible", "verified_bare")}
                               for host in sorted({host for host, _ in mirror})}},
        "build": {"queue": queue.name, "julia": julia, "counts": build, "first_tranche": tranche, "census": census,
                  "production_admission": "scoped_general" if general else "waiting_for_verified_offline_inputs",
                  "offline_general": general, "offline_full": full_progress, "offline_current_full": current_full,
                  "alternate_preflight": alternate_preflight,
                  "alternate_admission": sorted(alternate, key=lambda report: report["observed_at"], reverse=True)[:4],
                  "current_generation": current,
                  "registry_set_sha256": registry_set,
                  "sandbox_smoke": sorted(smoke, key=lambda receipt: receipt.get("tested_at") or receipt.get("observed_at", ""),
                                          reverse=True)[:3],
                  "last_receipt_at": datetime.fromtimestamp(observed, timezone.utc).isoformat() if observed else None},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--registry-generation")
    parser.add_argument("--queue", type=Path)
    parser.add_argument("--julia", default="1.13.5")
    parser.add_argument("--mirror-details", action="store_true", help="Include the per-origin and commit backfill ledger.")
    args = parser.parse_args()
    root = args.snapshot.parent
    details = {"origins": [], "exact_source_backfill_rows": []} if args.mirror_details else None
    report = summary(args.snapshot, args.inventory or root / "registry-v3.jsonl",
                     args.queue or root / "build-queue.tsv", args.julia, args.registry_generation, details)
    if details is not None:
        report["mirror"]["origin_reconciliation"].update(details)
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
