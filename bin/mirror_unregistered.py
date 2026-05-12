#!/usr/bin/env python3
"""Verify a bounded bare-history tranche of sized, cataloged unregistered origins."""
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

from build_census import allocated_bytes
from census_capsule import JOB_DISK_LIMIT, SOURCE_BUDGET
from confirm_project_sources import inspect
from github_catalog import github_repo
from mirror_repositories import repository_urls
from reviewed_intake import UUID
from storage_guard import STOP_AT, run_guarded


def alternate_origin(url, *, explicit=False):
    if explicit and re.fullmatch(r"https://codeberg\.org/[A-Za-z0-9_][\w.-]*/[A-Za-z0-9_][\w.-]*", url):
        return "codeberg", url + ".git"
    if re.fullmatch(r"https://gitlab\.com/(?:[A-Za-z0-9_][\w.-]*/)+[A-Za-z0-9_][\w.-]*", url):
        return "gitlab", url + ".git"
    if re.fullmatch(r"https://git\.sr\.ht/~[A-Za-z0-9_][\w.-]*/[A-Za-z0-9_][\w.-]*", url):
        return "sourcehut", url
    return None, None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--per-band", type=int, default=3, choices=range(1, 13), metavar="1-12")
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
    census = root / "registry-current" / feed["active"] / "registry.jsonl"
    registered_urls = set(repository_urls(census))
    registered = {github_repo(url) for url in registered_urls}
    cohorts = {band: [] for band in ((0, 31), (32, 511), (512, 2048), (2049, 8192), (8193, 32768))}
    alternate_cohorts = {"gitlab": [], "sourcehut": [], "codeberg": []}
    large_band = (32769, 131072)
    if args.large_sample:
        cohorts = {large_band: []}
    seen = set()
    eligibility = Counter()
    with gzip.open(source, "rt") as catalog:
        for row in map(json.loads, catalog):
            if args.uuid and row["uuid"] not in args.uuid:
                continue
            forge = row.get("forge") or {}
            origin = github_repo(row.get("repository"))
            url = forge.get("url") or ""
            commit = ((forge.get("defaultBranchRef") or {}).get("target") or {}).get("oid", "")
            size = forge.get("diskUsage")
            repository = (row.get("repository") or "").rstrip("/").removesuffix(".git")
            provider, clone = alternate_origin(repository, explicit=bool(args.uuid))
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
            if (row["registrations"] or row.get("status") != "verified" or not origin or origin in registered or origin in seen
                    or forge.get("isPrivate") is not False or github_repo(url) != origin
                    or not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", url)
                    or not (re.fullmatch(r"[a-f0-9]{40}", commit) or exact_sha256) or type(size) is not int or size < 0):
                continue
            if args.large_sample and (row.get("source_authority") or row.get("stdlib") or
                                      not re.fullmatch(r"[a-f0-9]{40}", row.get("module_oid") or "")):
                continue
            seen.add(origin)
            for (lower, upper), choices in cohorts.items():
                if lower <= size <= upper:
                    pick = {"uuid": row["uuid"], "url": url, "reported_kib": size, "commit": commit,
                            "budget_kib": max(256 if args.uuid else 128, 2 * size)}
                    if args.large_sample or args.uuid:
                        pick.update(name=row["name"], repository=repository, subdir=row.get("subdir"),
                                    module_oid=row.get("module_oid") or (project.get("module") or {}).get("blob"),
                                    project_sha256=row.get("project_sha256") or project.get("sha256"),
                                    project_blob=row.get("project_blob") or project.get("project_blob"))
                    choices.append(pick)
                    break

    dest = root / "repos-unregistered"
    dest.mkdir(exist_ok=True)
    receipt = dest / "tranche.json"
    log = receipt.with_suffix(".log")
    git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    git = ["git", "-c", "credential.helper=", "-c", "http.followRedirects=false", "-c", "gc.auto=0"]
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
        retries = Counter()
        for path in history.glob("*.json"):
            previous = json.loads(path.read_text())
            for result in previous["results"]:
                identity = (result["url"], result.get("queued_commit", result["commit"]))
                stamp = previous["observed_at"]
                retries[identity] += result["status"] in {"timeout", "job_quota"}
                if identity not in attempts or attempts[identity][0] < stamp:
                    attempts[identity] = (stamp, result["status"], result.get("budget_kib", 0))

        with os.scandir(dest) as entries:
            partial_keys = {entry.name[:64] for entry in entries if entry.name.endswith(".partial.git")}

        def available(row):
            key = sha256(row["url"].encode()).hexdigest()
            if (dest / f"{key}.git").is_dir():
                return False
            attempt = attempts.get((row["url"], row["commit"]))
            if attempt:
                stamp, outcome, prior_budget = attempt
                if args.uuid and outcome == "job_quota" and prior_budget < row["budget_kib"] and retries[row["url"], row["commit"]] < 2:
                    return True
                age = datetime.now(timezone.utc) - datetime.fromisoformat(stamp)
                due = age.total_seconds() >= 86400 and retries[row["url"], row["commit"]] < 2
                if due and outcome == "job_quota" and row.get("provider") == "sourcehut":
                    row["budget_kib"] = 262_144
                    return True
                return (outcome == "disk_floor" or
                        outcome == "timeout" and due)
            return key not in partial_keys

        picks = []
        queues = []
        for choices in cohorts.values():
            ordered = sorted(choices, key=lambda row: sha256(row["uuid"].encode()).hexdigest())
            queues.append(iter(row for row in ordered if available(row)))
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
        tranche = sum(row["budget_kib"] for row in picks) * 1024
        free = shutil.disk_usage(root).free
        if free < STOP_AT + registered_reserve + build_reserve + tranche:
            raise RuntimeError("The registered reserve and tranche exceed Sandia headroom")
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
        for row in picks:
            if json.loads((root / "maintenance/general-feed.json").read_text())["active"] != feed["active"]:
                report["deferred_reason"] = "registry_generation_advanced"
                break
            began = monotonic()
            key = sha256(row["url"].encode()).hexdigest()
            stamp = report["observed_at"].replace(":", "")
            target, partial = dest / f"{key}.git", dest / f"{key}-{stamp}.partial.git"
            reserve = registered_reserve + build_reserve + tranche
            provider = row.get("provider")
            def over_budget():
                return partial.exists() and allocated_bytes(partial) > row["budget_kib"] * 1024
            status = run_guarded(git + ["clone", "--bare", "--quiet", row.get("clone_url", row["url"]), str(partial)],
                                 root, 90, log=stream, env=git_env, reserve_bytes=reserve,
                                 quota_check=over_budget if provider or args.large_sample or args.uuid else None)
            if status == "verified":
                status = run_guarded(git + ["-C", str(partial), "fsck", "--no-dangling"], root, 90,
                                     log=stream, env=git_env, reserve_bytes=reserve)
            if status == "verified":
                commit = row["commit"]
                if provider == "sourcehut" and not commit:
                    commit = subprocess.check_output(git + ["-C", str(partial), "rev-parse", "HEAD"],
                                                     env=git_env, text=True, timeout=10).strip()
                check = subprocess.run(git + ["-C", str(partial), "cat-file", "-e", commit + "^{commit}"],
                                       stderr=stream, env=git_env, timeout=10)
                status = "verified" if check.returncode == 0 else "missing_catalog_commit"
                if status == "verified" and (provider or args.large_sample or args.uuid):
                    try:
                        prefix = row["subdir"] + "/" if row["subdir"] else ""
                        outcome, proof = inspect(row, partial, commit, prefix)
                        if outcome != "confirmed" or any(row.get(expected) and row[expected] != proof[actual]
                                                        for expected, actual in (("project_sha256", "sha256"), ("project_blob", "project_blob"))):
                            status = "pinned_project_proof_mismatch"
                    except (OSError, ValueError, subprocess.SubprocessError):
                        status = "pinned_project_proof_mismatch"
                    if status == "verified":
                        row = {**row, "queued_commit": row["commit"], "commit": commit}
                        if args.large_sample or args.uuid:
                            row["scope_proof"] = proof
            allocated = int(subprocess.check_output(["du", "-sk", str(partial)]).split()[0]) * 1024 if partial.exists() else 0
            if status == "verified":
                partial.rename(target)
            elif status == "worker_exit":
                status = "public_history_unavailable"
            report["results"].append({**row, "status": status, "allocated_bytes": allocated, "seconds": monotonic() - began})
            save()
            if status == "disk_floor" or sum(r["allocated_bytes"] for r in report["results"]) >= tranche:
                break
        report.update(state="finished", deferred=len(picks) - len(report["results"]), free_after_bytes=shutil.disk_usage(root).free,
                      allocated_bytes=sum(result["allocated_bytes"] for result in report["results"]),
                      outcomes=dict(Counter(result["status"] for result in report["results"])))
        save()


if __name__ == "__main__":
    main()
