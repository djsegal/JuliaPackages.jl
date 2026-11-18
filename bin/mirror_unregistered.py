#!/usr/bin/env python3
"""Verify a bounded source-history tranche of cataloged unregistered origins."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
import gzip
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from time import monotonic
from urllib.parse import urlsplit

from build_census import allocated_bytes
from census_capsule import JOB_DISK_LIMIT, SOURCE_BUDGET
from confirm_project_sources import inspect
from github_catalog import github_repo
from mirror_repositories import (
    FETCH_DEFERRALS, MIRROR_FLOOR, MIRROR_RESERVE, exceeds_quota, guarded_fetch, repository_urls,
)
from reviewed_intake import UUID
from storage_guard import run_guarded


def alternate_origin(url, *, explicit=False):
    if explicit and re.fullmatch(r"https://codeberg\.org/[A-Za-z0-9_][\w.-]*/[A-Za-z0-9_][\w.-]*", url):
        return "codeberg", url + ".git"
    if re.fullmatch(r"https://gitlab\.com/(?:[A-Za-z0-9_][\w.-]*/)+[A-Za-z0-9_][\w.-]*", url):
        return "gitlab", url + ".git"
    if re.fullmatch(r"https://git\.sr\.ht/~[A-Za-z0-9_][\w.-]*/[A-Za-z0-9_][\w.-]*", url):
        return "sourcehut", url
    return None, None


def pinned_project(row, mirror, commit, *, env):
    env = {**env, "GIT_NO_LAZY_FETCH": "1"}
    prefix = row["subdir"] + "/" if row["subdir"] else ""
    outcome, proof = inspect(row, mirror, commit, prefix, env=env)
    if outcome != "confirmed" or any(row.get(expected) and row[expected] != proof[actual]
                                     for expected, actual in (("project_sha256", "sha256"), ("project_blob", "project_blob"))):
        return None
    ref = f"{commit}:{row['subdir']}" if row["subdir"] else f"{commit}^{{tree}}"
    proof["tree"] = subprocess.check_output(
        ["git", "--no-replace-objects", "-C", str(mirror), "rev-parse", ref],
        env=env, text=True, timeout=10).strip()
    if row["history_scope"] == "depth_one_blob_limit_1m":
        proof["verification"] = "verified_shallow_git_commit"
    return proof


def refresh_mirror(root, row, mirror, git, env, log, reserve):
    """Retain the new catalog commit without replacing a previously verified ref."""
    limited = row["history_scope"] == "depth_one_blob_limit_1m"
    commit = row["commit"]
    verify_env = {**env, "GIT_NO_LAZY_FETCH": "1"}
    local = git + ["--no-replace-objects", "-C", str(mirror)]
    origin = subprocess.check_output(local + ["config", "--local", "--get", "remote.origin.url"],
                                     env=verify_env, text=True, timeout=10).strip()
    if origin.rstrip("/").removesuffix(".git") != row.get("clone_url", row["url"]).rstrip("/").removesuffix(".git"):
        return "mirror_origin_mismatch", None, 0
    present = subprocess.run(local + ["cat-file", "-e", commit + "^{commit}"],
                             stderr=log, env=verify_env, timeout=10).returncode == 0
    if not present and row.get("backfill_tree"):
        return "missing_catalog_commit", None, 0
    ref = f"refs/juliapackages/catalog/{commit}"
    pinned = False
    if row.get("backfill_tree"):
        retained = subprocess.run(local + ["show-ref", "--verify", "--hash", ref], env=verify_env,
                                  text=True, capture_output=True, timeout=10)
        pinned = retained.returncode == 0 and retained.stdout.strip() == commit
    before = None if pinned else allocated_bytes(mirror)
    if not present:
        scope = ["--depth=1", "--filter=blob:limit=1m"] if limited else []
        offset = log.tell()
        clone_url = row.get("clone_url", row["url"])
        status = guarded_fetch(git + ["-C", str(mirror), "fetch", "--quiet", "--no-tags",
                                    "--no-write-fetch-head", "--no-auto-maintenance", *scope,
                                    clone_url, commit],
                               root, row["url"], 90, log=log, env=env, reserve_bytes=reserve,
                               quota_check=lambda: exceeds_quota(mirror, before + row["budget_kib"] * 1024))
        if status != "verified":
            return status, None, max(0, allocated_bytes(mirror) - before)
        if limited:
            with Path(log.name).open("rb") as clone_log:
                clone_log.seek(offset)
                if b"filtering not recognized by server" in clone_log.read():
                    return "shallow_filter_unavailable", None, max(0, allocated_bytes(mirror) - before)
    try:
        proof = pinned_project(row, mirror, commit, env=verify_env)
        if proof and limited:
            proof_count = subprocess.check_output(local + ["rev-list", "--count", commit],
                                                  env=verify_env, text=True, timeout=10).strip()
            if proof_count != "1":
                proof = None
        if proof and not pinned:
            subprocess.run(local + ["update-ref", ref, commit],
                           env=verify_env, stderr=log, timeout=10, check=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        proof = None
    return ("verified" if proof else "pinned_project_proof_mismatch", proof,
            0 if pinned else max(0, allocated_bytes(mirror) - before))


def order_band(rows, *, reserve_local):
    rows.sort(key=lambda row: (row.get("backfill_tree", False),
                               row.get("refresh", False),
                               sha256(row["uuid"].encode()).hexdigest()))
    # Keep one local proof moving even when fresh origins fill every tranche.
    if reserve_local:
        for index, row in enumerate(rows):
            if row.get("backfill_tree"):
                rows.insert(0, rows.pop(index))
                break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--per-band", type=int, default=3, choices=range(1, 21), metavar="1-20")
    parser.add_argument("--large-sample", action="store_true", help="Pick one history above 32 through 128 MiB.")
    parser.add_argument("--uuid", action="append", default=[], help="Admit up to twelve exact catalog UUIDs.")
    args = parser.parse_args()
    if args.uuid and (args.large_sample or len(args.uuid) > 12
                      or any(not UUID.fullmatch(uuid) for uuid in args.uuid)):
        parser.error("Pass up to twelve catalog UUIDs for the normal size bands")
    root = args.root
    build_reserve = SOURCE_BUDGET + JOB_DISK_LIMIT
    revision = (root / "catalog.sha256").read_text().split()[0]
    if not re.fullmatch(r"[a-f0-9]{64}", revision):
        parser.error("Invalid catalog checksum")
    source = root / "snapshots" / revision / "catalog.jsonl.gz"
    with source.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != revision:
            parser.error("Catalog snapshot checksum differs")
    feed = json.loads((root / "maintenance/general-feed.json").read_text())
    generation = root / "registry-current" / feed["active"]
    snapshot_generation = json.loads((source.parent / "manifest.json").read_text())["registry_generation"]
    if snapshot_generation != feed["active"]:
        print(json.dumps({"state": "deferred_registry_advanced", "catalog": revision}))
        return
    census = generation / "registry.jsonl"
    with (generation / "dependencies.tsv").open() as stream:
        has_dependents = {line.rstrip("\n").split("\t")[1] for line in stream}
    registered_urls = set(repository_urls(census))
    registered = {github_repo(url) for url in registered_urls}
    cohorts = {band: [] for band in ((0, 31), (32, 511), (512, 2048), (2049, 8192), (8193, 32768))}
    alternate_cohorts = {"gitlab": [], "sourcehut": [], "codeberg": []}
    large_band = (32769, 131072)
    if args.large_sample:
        cohorts = {large_band: []}
    seen = set()
    eligibility = Counter()
    demanded_origins = set()
    with gzip.open(source, "rt") as catalog:
        for row in map(json.loads, catalog):
            forge = row.get("forge") or {}
            origin = github_repo(row.get("repository"))
            url = forge.get("url") or ""
            commit = ((forge.get("defaultBranchRef") or {}).get("target") or {}).get("oid", "")
            size = forge.get("diskUsage")
            repository = (row.get("repository") or "").rstrip("/").removesuffix(".git")
            provider, clone = alternate_origin(repository, explicit=True)
            if (not row["registrations"] and row.get("status") == "verified"
                    and (((row.get("downloads") or {}).get("successful_user_requests") or 0) > 0
                         or row["uuid"] in has_dependents)):
                demanded_origins.add(origin or repository)
            if args.uuid and row["uuid"] not in args.uuid:
                continue
            project = row.get("project_declarations") or {}
            if (not args.large_sample and provider and not row["registrations"] and row.get("status") == "verified"
                    and not row.get("source_authority") and repository not in registered_urls and repository not in seen):
                if (provider in {"gitlab", "codeberg"} and forge.get("isPrivate") is False
                        and url.removesuffix(".git") == repository and re.fullmatch(r"[a-f0-9]{40}", commit)
                        and (provider != "codeberg" or (project.get("revision") == commit
                             and re.fullmatch(r"[a-f0-9]{40}", project.get("project_blob") or "")
                             and re.fullmatch(r"[a-f0-9]{40}", row.get("module_oid") or "")))
                        or provider == "sourcehut" and re.fullmatch(r"[a-f0-9]{64}", row.get("project_sha256") or "")):
                    seen.add(repository)
                    alternate_cohorts[provider].append({
                        "uuid": row["uuid"], "name": row["name"], "url": repository, "repository": repository,
                        "subdir": row.get("subdir"), "clone_url": clone, "provider": provider,
                        "reported_kib": None, "budget_kib": 65_536, "commit": commit,
                        "module_oid": row.get("module_oid"), "project_sha256": row.get("project_sha256") or project.get("sha256"),
                        "project_blob": row.get("project_blob") or project.get("project_blob"),
                    })
            if not row["registrations"] and row.get("status") == "verified" and origin and origin not in registered:
                if not isinstance(size, int):
                    eligibility["unknown_size_uuid_observations"] += 1
                elif size > 32768:
                    eligibility["large_uuid_observations"] += 1
            exact_sha256 = bool(args.uuid and all(re.fullmatch(r"[a-f0-9]{64}", value or "") for value in (
                commit, row.get("project_blob"), row.get("module_oid"))))
            if (row["registrations"] or row.get("status") != "verified" or not origin or origin in registered
                    or forge.get("isPrivate") is not False or github_repo(url) != origin
                    or not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", url)
                    or not (re.fullmatch(r"[a-f0-9]{40}", commit) or exact_sha256)):
                continue
            if args.large_sample and (row.get("source_authority") or row.get("stdlib") or
                                      not re.fullmatch(r"[a-f0-9]{40}", row.get("module_oid") or "")):
                continue
            shallow_only = not args.large_sample and (size is None or type(size) is int and size > 32768)
            if not shallow_only and (type(size) is not int or size < 0):
                continue
            sibling = origin in seen
            seen.add(origin)
            if shallow_only and not sibling:
                eligibility["out_of_band_pinned_origins"] += 1
            queue_size = 32768 if shallow_only else size
            budget = (8192 if size is None else 65_536) if shallow_only else 2 * size
            for (lower, upper), choices in cohorts.items():
                if lower <= queue_size <= upper:
                    pick = {"uuid": row["uuid"], "url": url, "reported_kib": size, "commit": commit,
                            "budget_kib": max(256, budget)}
                    if sibling:
                        pick["local_sibling"] = True
                    if shallow_only:
                        pick["shallow_only"] = True
                    pick.update(name=row["name"], repository=repository, subdir=row.get("subdir"),
                                module_oid=row.get("module_oid") or (project.get("module") or {}).get("blob"),
                                project_sha256=row.get("project_sha256") or project.get("sha256"),
                                project_blob=row.get("project_blob") or project.get("project_blob"))
                    choices.append(pick)
                    break

    dest = root / "repos-unregistered"
    dest.mkdir(exist_ok=True)
    shallow = root / "repos-unregistered-shallow"
    shallow.mkdir(exist_ok=True)
    receipt = dest / "tranche.json"
    log = receipt.with_suffix(".log")
    git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    git = ["git", "-c", "credential.helper=", "-c", "protocol.file.allow=never",
           "-c", "http.followRedirects=false", "-c", "gc.auto=0"]
    with (dest / "tranche.lock").open("a") as lock, log.open("a") as stream:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Unregistered mirror worker already active")
            return
        history = dest / "tranches"
        history.mkdir(exist_ok=True)
        prior = json.loads(receipt.read_text()) if receipt.is_file() else {}
        if prior:
            key = sha256(receipt.read_bytes()).hexdigest()
            saved = history / f"{key}.json"
            if not saved.exists():
                shutil.copyfile(receipt, saved)
        attempts = {}
        verified = set()
        trees = set()
        finished_projects = set()
        retries = Counter()
        for path in history.glob("*.json"):
            previous = json.loads(path.read_text())
            for result in previous["results"]:
                identity = (result["url"], result.get("queued_commit", result["commit"]),
                            result.get("history_scope", "whole_history"))
                stamp = previous["observed_at"]
                if result["status"] == "verified":
                    verified.add((result["url"], identity[2]))
                    if (result.get("scope_proof") or {}).get("tree"):
                        trees.add(identity)
                if result["status"] in FETCH_DEFERRALS:
                    continue
                if result.get("uuid") and (result["status"] not in {"disk_floor", "verified"}
                                           or (result.get("scope_proof") or {}).get("tree")):
                    finished_projects.add((identity, result["uuid"], result.get("subdir")))
                retries[identity] += result["status"] != "disk_floor"
                if identity not in attempts or attempts[identity][0] < stamp:
                    attempts[identity] = (stamp, result["status"], result.get("budget_kib", 0))

        stores, partial_keys = {}, {}
        for folder in (dest, shallow, root / "repos"):
            stores[folder] = {entry.name for entry in folder.iterdir()} if folder.is_dir() else set()
            partial_keys[folder] = {name[:64] for name in stores[folder] if name.endswith(".partial.git")}

        def available(row):
            full = (github_repo(row["url"]) or row["url"]) in demanded_origins
            if full and row.get("shallow_only"):
                return False
            scope = "whole_history" if full else "depth_one_blob_limit_1m"
            row["history_scope"] = scope
            if not full and not row["commit"]:
                return False
            row["budget_kib"] = max(256, row["budget_kib"])
            key = sha256(row["url"].encode()).hexdigest()
            if f"{key}.git" in stores[root / "repos"]:
                return False
            if (not full and f"{key}.git" in stores[dest]):
                scope = row["history_scope"] = "whole_history"
            folder = dest if scope == "whole_history" else shallow
            if f"{key}.git" in stores[folder]:
                if not row["commit"] or (row["url"], scope) not in verified:
                    return False
                row["refresh"] = True
            identity = (row["url"], row["commit"], scope)
            # A tree recorded for a sibling package proves the shared commit is
            # local. Its Project.toml and subtree do not prove this package.
            if identity in trees and row.get("refresh"):
                if (identity, row["uuid"], row.get("subdir")) in finished_projects:
                    return False
                row["backfill_tree"] = True
                return True
            if row.get("local_sibling"):
                return False
            attempt = attempts.get(identity)
            if attempt:
                stamp, outcome, prior_budget = attempt
                if outcome == "verified" and row.get("refresh") and identity not in trees:
                    row["backfill_tree"] = True
                    return True
                # Recheck a retained failed proof only for an explicitly selected UUID.
                # Never turn proof recovery into a new fetch or an automatic retry loop.
                recheck = args.uuid and outcome == "pinned_project_proof_mismatch" and retries[identity] < 2
                if (outcome == "shallow_filter_unverified" or recheck) and not row.get("refresh") and scope != "whole_history":
                    prior_stamp = datetime.fromisoformat(stamp).isoformat().replace(":", "")
                    previous_partial = f"{key}-{prior_stamp}.partial.git"
                    if previous_partial in stores[shallow] and not (shallow / previous_partial).is_symlink():
                        row["resume_partial"] = previous_partial
                        return True
                if args.uuid and outcome == "job_quota" and prior_budget < row["budget_kib"] and retries[identity] < 2:
                    return True
                age = datetime.now(timezone.utc) - datetime.fromisoformat(stamp)
                due = age.total_seconds() >= 86400 and retries[identity] < 2
                if due and outcome == "job_quota" and scope == "depth_one_blob_limit_1m" and prior_budget < 65_536:
                    row["budget_kib"] = max(row["budget_kib"], min(prior_budget * 2, 65_536))
                    return True
                if due and outcome == "job_quota" and row.get("provider") == "sourcehut":
                    row["budget_kib"] = 262_144
                    return True
                return (outcome == "disk_floor" or
                        outcome in {"timeout", "public_history_unavailable", "worker_exit"} and due)
            return row.get("refresh", False) or key not in partial_keys[folder]

        picks = []
        queues = []
        for choices in cohorts.values():
            eligible = [row for row in choices if available(row)]
            order_band(eligible, reserve_local=not args.uuid and args.per_band > 1 and not args.large_sample)
            queues.append(iter(eligible))
        limit = len(args.uuid) if args.uuid else (1 if args.large_sample else args.per_band * len(queues))
        while queues and len(picks) < limit:
            for queue in queues[:]:
                row = next(queue, None)
                if row is None:
                    queues.remove(queue)
                else:
                    picks.append(row)
                    if len(picks) == limit:
                        break
        for choices in alternate_cohorts.values():
            candidate = next((row for row in choices if available(row)), None)
            if candidate:
                picks.append(candidate)
        guard = subprocess.check_output([sys.executable, str(Path(__file__).with_name("scheduled_mirror.py")),
                                         str(root), "--check-only"], text=True)
        registered = json.loads(guard)
        if "remaining_budget_bytes" not in registered:
            print(f"Unregistered mirror waiting for registered reserve: {registered['state']}")
            return
        registered_reserve = registered["remaining_budget_bytes"]
        # A local tree check can add a retention ref but cannot fetch objects.
        for row in picks:
            if row.get("backfill_tree"):
                row["budget_kib"] = 256
        tranche = sum(row["budget_kib"] for row in picks) * 1024
        free = shutil.disk_usage(root).free
        # Reduce the tranche to available headroom while keeping census and build reserves intact.
        selected_before_disk_gate = len(picks)
        while picks and free < MIRROR_FLOOR + registered_reserve + build_reserve + tranche:
            tranche -= picks.pop()["budget_kib"] * 1024
        if not picks:
            print(json.dumps({"state": "disk_floor" if selected_before_disk_gate or free < MIRROR_FLOOR
                              else "no_eligible_work",
                              "catalog": revision, "free_bytes": free}))
            return
        active_generation = json.loads((root / "maintenance/general-feed.json").read_text())["active"]
        if active_generation != feed["active"]:
            print(json.dumps({"state": "deferred_registry_advanced", "catalog": revision,
                              "selected_generation": feed["active"], "active_generation": active_generation}))
            return
        report = {"catalog": revision, "registry_generation": feed["active"], "registered_reserve_bytes": registered_reserve,
                  "tranche_bytes": tranche, "build_reserve_bytes": build_reserve, "eligible_by_kib_band": {f"{a}-{b}": len(rows) for (a, b), rows in cohorts.items()},
                  "excluded_observations": eligibility, "free_before_bytes": free, "selected": picks,
                  "observed_at": datetime.now(timezone.utc).isoformat(), "results": [], "state": "running"}
        report["eligible_unknown_size_by_provider"] = {name: len(rows) for name, rows in alternate_cohorts.items()}

        def save():
            partial = receipt.with_suffix(".partial")
            partial.write_text(json.dumps(report, sort_keys=True) + "\n")
            partial.replace(receipt)

        save()
        deferred_hosts = {}
        allocated_total = 0
        for row in picks:
            if json.loads((root / "maintenance/general-feed.json").read_text())["active"] != feed["active"]:
                report["deferred_reason"] = "registry_generation_advanced"
                break
            began = monotonic()
            key = sha256(row["url"].encode()).hexdigest()
            stamp = report["observed_at"].replace(":", "")
            limited = row["history_scope"] == "depth_one_blob_limit_1m"
            folder = shallow if limited else dest
            target = folder / f"{key}.git"
            partial = folder / row.get("resume_partial", f"{key}-{stamp}.partial.git")
            reserve = registered_reserve + build_reserve + tranche
            provider = row.get("provider")
            clone_url = row.get("clone_url", row["url"])
            host = urlsplit(clone_url).hostname
            if host in deferred_hosts and not row.get("backfill_tree"):
                continue
            if row.get("refresh"):
                try:
                    status, proof, allocated = refresh_mirror(root, row, target, git, git_env, stream, reserve)
                except (OSError, subprocess.SubprocessError):
                    status, proof, allocated = "worker_exit", None, 0
                report["results"].append({**row, "status": status, "allocated_bytes": allocated,
                                          "scope_proof": proof, "seconds": monotonic() - began})
                allocated_total += allocated
                save()
                if status in FETCH_DEFERRALS - {"forge_busy"}:
                    deferred_hosts[host] = status
                if status == "disk_floor" or allocated_total >= tranche:
                    break
                continue

            def over_budget():
                return exceeds_quota(partial, row["budget_kib"] * 1024)
            scope = ["--depth=1", "--filter=blob:limit=1m", f'--revision={row["commit"]}'] if limited else []
            command = git + ["clone", "--bare", "--quiet", *scope, clone_url, str(partial)]
            if row.get("resume_partial"):
                status = "job_quota" if over_budget() else "verified"
            else:
                offset = stream.tell()
                status = guarded_fetch(command, root, clone_url, 90, log=stream, env=git_env,
                                       reserve_bytes=reserve, quota_check=over_budget)
                if status == "verified" and limited:
                    with log.open("rb") as clone_log:
                        clone_log.seek(offset)
                        if b"filtering not recognized by server" in clone_log.read():
                            status = "shallow_filter_unavailable"
            verify_env = {**git_env, "GIT_NO_LAZY_FETCH": "1"}
            if status == "verified" and limited:
                def query(*args):
                    return subprocess.run(git + ["-C", str(partial), *args], env=verify_env,
                                          capture_output=True, text=True, timeout=10, check=False).stdout.strip()

                try:
                    valid_scope = ((not row.get("resume_partial") or query("config", "--local", "--get", "remote.origin.url") == clone_url)
                                   and query("rev-parse", "HEAD") == row["commit"]
                                   and query("rev-list", "--count", "HEAD") == "1"
                                   and query("config", "--get", "remote.origin.promisor") == "true"
                                   and query("config", "--get", "remote.origin.partialclonefilter")
                                   in {"blob:limit=1m", "blob:limit=1048576"})
                except subprocess.TimeoutExpired:
                    valid_scope = False
                if not valid_scope:
                    status = "shallow_filter_unverified"
            if status == "verified":
                status = run_guarded(git + ["-C", str(partial), "fsck", "--no-dangling"], root, 90,
                                     log=stream, env=verify_env, reserve_bytes=MIRROR_RESERVE + reserve)
            if status == "verified":
                commit = row["commit"]
                if provider == "sourcehut" and not commit:
                    commit = subprocess.check_output(git + ["-C", str(partial), "rev-parse", "HEAD"],
                                                     env=git_env, text=True, timeout=10).strip()
                check = subprocess.run(git + ["-C", str(partial), "cat-file", "-e", commit + "^{commit}"],
                                       stderr=stream, env=git_env, timeout=10)
                status = "verified" if check.returncode == 0 else "missing_catalog_commit"
                if status == "verified":
                    try:
                        proof = pinned_project(row, partial, commit, env=verify_env)
                        if not proof:
                            status = "pinned_project_proof_mismatch"
                    except (OSError, ValueError, subprocess.SubprocessError):
                        status = "pinned_project_proof_mismatch"
                    if status == "verified":
                        row = {**row, "queued_commit": row["commit"], "commit": commit}
                        row["scope_proof"] = proof
            allocated = allocated_bytes(partial) if partial.exists() else 0
            if status == "verified":
                partial.rename(target)
            elif status == "worker_exit":
                status = "public_history_unavailable"
            report["results"].append({**row, "status": status, "allocated_bytes": allocated, "seconds": monotonic() - began})
            allocated_total += allocated
            save()
            if status in FETCH_DEFERRALS - {"forge_busy"}:
                deferred_hosts[host] = status
            if status == "disk_floor" or allocated_total >= tranche:
                break
        report.update(state="finished", deferred=len(picks) - len(report["results"]), free_after_bytes=shutil.disk_usage(root).free,
                      allocated_bytes=allocated_total, deferred_hosts=deferred_hosts,
                      outcomes=dict(Counter(result["status"] for result in report["results"])))
        save()


if __name__ == "__main__":
    main()
