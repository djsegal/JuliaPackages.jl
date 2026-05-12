#!/usr/bin/env python3
"""Count unique catalog identities, mirror histories, and matching build observations."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
from urllib.parse import urlsplit

from build_census import (GENERAL, build_targets, jobs, matching_outcome, read_receipt, receipt_history, receipt_scope,
                          registry_fingerprint, registry_snapshot)
from census_full import ORIGINAL, READY, coordinate, current_admission, ready_rows, receipt_paths as full_receipt_paths
from discover import cached_repository_pages, project_page_observation, repository_page_counts
from mirror_repositories import repository_urls
from recover_release_trees import ARCHIVE_LIMIT_OUTCOMES, receipt_archive_path
from registry_census import fixture_registries, public_url
from reviewed_intake import reviewed_archived_origin, staged_paths, staged_rows
from storage_guard import FLOOR

PRIOR_GITHUB_SHORTFALLS = Path(__file__).resolve().parents[1] / "data/github-leaf-reconciliation.json"
LINKED_SOURCE_SCOPES = {
    "discourse": ("Julia Discourse", "First three Package Announcements pages, up to eight topic refreshes"),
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
            if observation["status"] == "observed" and "last_success" not in source:
                source["last_success"] = {"checked_at": checked_at, "repository_link_pairs": observation["links"]}
                if listing_time := observation.get("listing_fetched_at"):
                    source["last_success"]["listing_fetched_at"] = listing_time
        if all("last_success" in sources.get(key, {}) for key in LINKED_SOURCE_SCOPES):
            break
    return sources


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


def summary(snapshot, inventory, queue, julia, registry_generation=None):
    root = snapshot.parent
    hosts = {"registered": Counter(), "unregistered": Counter(), "stdlib_only": Counter()}
    coverage = Counter()
    registrations_by_registry = Counter()
    revisions = set()
    seen = set()
    upstream = {}
    projected_full = set()
    projected_current_full = {}
    projected_current_tail = {}
    unregistered_origins = set()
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
            if (kind == "unregistered" and not unresolved
                    and (origin := public_url(package.get("repository")))):
                unregistered_origins.add(origin.rstrip("/").removesuffix(".git"))
            topical = [label for label in package.get("labels", []) if label["subcategory"] != "Binary artifacts"]
            coverage["uuids_with_purpose_labels"] += bool(topical)
            reviewed = reviewed_purpose_pairs(package)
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

    mirror = Counter()
    registered_origins = set(repository_urls(inventory))
    for url in registered_origins:
        host = urlsplit(url).hostname
        path = root / "repos" / (sha256(url.encode()).hexdigest() + ".git")
        mirror[host, "eligible"] += 1
        # The mirror worker publishes this exact directory name only after fsck succeeds.
        mirror[host, "verified_bare"] += int((path / "HEAD").is_file() and (path / "objects").is_dir())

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
    reconciliation = {row["partition"] for row in json.loads(PRIOR_GITHUB_SHORTFALLS.read_text())}
    for path in (root / "raw/discovery/coverage").glob("*.json"):
        receipt = json.loads(path.read_text())
        partition = receipt["partition"]
        source = "github-code" if partition.startswith("github-code-") else partition.split("-", 1)[0]
        current = discovery.setdefault(source, {"partitions": Counter(), "last_observed_at": 0, "retries": []})
        status = receipt["status"]
        counts = None
        if source == "github-code" and status != "split":
            _, pages = cached_repository_pages(path.parent.parent, partition, receipt["expected_pages"])
            measured, counts = project_page_observation(pages)
            status = "stale" if status == "stale" and measured == "stable" else measured
            totals = current.setdefault("leaf_totals", Counter())
            for key in ("advertised", "received_rows", "unique_locations", "nonpublic_rows_excluded"):
                totals[key] += (counts or {}).get(key, 0)
            totals["leaves_with_exclusion_counts"] += "nonpublic_rows_excluded" in (counts or {})
        if status in {"pages_observed", "repository_count_mismatch"} and partition in reconciliation:
            _, pages = cached_repository_pages(path.parent.parent, partition, receipt["expected_pages"])
            if pages:
                complete, counts = repository_page_counts(pages)
                status = "pages_observed" if complete else "repository_count_mismatch"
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
    unregistered_histories = 0
    for origin in unregistered_origins:
        key = sha256(origin.encode()).hexdigest() + ".git"
        unregistered_histories += any((path / "HEAD").is_file() and (path / "objects").is_dir()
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
    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "catalog_uuids": len(seen),
        "archived_only_projects": archived_only,
        "packages_by_host": hosts,
        "registry_identities": len(registrations_by_registry),
        "registry_refresh": {"active_generation": active, "sources": source_checks,
                             "outcomes": Counter(row["outcome"] for row in source_checks.values())},
        "registry_revisions": [{"uuid": uuid, "archive": archive, "sha256": checksum,
                                "packages": registrations_by_registry[uuid]}
                               for uuid, archive, checksum in sorted(revisions)],
        "evidence_coverage": coverage,
        "discovery": discovery,
        "linked_discovery": linked_discovery(root),
        "pkgeval": list(upstream.values()),
        "mirror": {"inventory": inventory.name, "eligible": sum(value for (_, key), value in mirror.items() if key == "eligible"),
                   "verified_bare": sum(value for (_, key), value in mirror.items() if key == "verified_bare"),
                   "verified_releases": len(recovered), "distinct_recovered_trees": len({row[2] for row in recovered}),
                   "release_recovery_outcomes": recovery_outcomes, "unregistered_tranche": unregistered,
                   "registered_plan": measured_plan,
                   "unregistered_eligible": len(unregistered_origins), "unregistered_verified_bare": unregistered_histories,
                   "sandia_free_bytes": shutil.disk_usage(root).free, "sandia_floor_bytes": FLOOR,
                   "by_host": {host: {key: mirror[host, key] for key in ("eligible", "verified_bare")}
                               for host in sorted({host for host, _ in mirror})}},
        "build": {"queue": queue.name, "julia": julia, "counts": build, "first_tranche": tranche,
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
    args = parser.parse_args()
    root = args.snapshot.parent
    print(json.dumps(summary(args.snapshot, args.inventory or root / "registry-v3.jsonl",
                             args.queue or root / "build-queue.tsv", args.julia, args.registry_generation), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
