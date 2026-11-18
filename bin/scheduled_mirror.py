#!/usr/bin/env python3
"""Start a queued mirror when the disk marker and registered size census agree."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

from catalog_summary import bare_mirror_checker
from github_catalog import github_repo, repositories
from mirror_repositories import MIRROR_FLOOR, UNKNOWN_BATCH, UNKNOWN_QUOTA, repository_urls


def save_receipt(receipt, report):
    temporary = receipt.with_suffix(".partial")
    temporary.write_text(json.dumps(report, sort_keys=True) + "\n")
    temporary.replace(receipt)


def pending_inventory(mirror, origins):
    verified = bare_mirror_checker()
    pending, occupied = set(), set()
    for url in origins:
        path = mirror / (sha256(url.encode()).hexdigest() + ".git")
        if verified(path) and not (path / "shallow").exists():
            continue
        pending.add(url)
        if path.exists() or path.is_symlink():
            occupied.add(url)
    return pending, occupied


def pending_budget(pending, observations):
    sizes = {url: row["diskUsage"] * 2048 for url in pending
             if (name := github_repo(url)) and (row := observations.get(name))
             and row["nameWithOwner"].lower() == name and row.get("diskUsage")}
    unknown = len(pending) - len(sizes)
    remaining = sum(sizes.values()) + min(unknown, UNKNOWN_BATCH) * UNKNOWN_QUOTA
    return sizes, {"remaining_budget_bytes": remaining, "known_pending": len(sizes), "unknown_pending": unknown}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    root = args.data_root
    receipt = root / "scheduled-mirror.json"
    prior = json.loads(receipt.read_text()) if receipt.is_file() else {}
    first_pass_finished = prior.get("first_pass_finished", False) or prior.get("state") in {"complete", "partial"}
    census = root / "registry-v3.jsonl"
    feed = root / "maintenance/general-feed.json"
    if first_pass_finished and feed.is_file():
        active = json.loads(feed.read_text()).get("active")
        if active and (generation := root / "registry-current" / active / "registry.jsonl").is_file():
            census = generation
    if receipt.exists():
        same_inventory = prior.get("inventory", "registry-v3.jsonl") == str(census.relative_to(root))
        # The timer fires every ten minutes. Recheck completed inventories daily,
        # and always inspect current files for an explicit check.
        if (same_inventory and not args.check_only and prior.get("state") in {"complete", "partial", "run_paused"}
                and prior.get("attempted_at", prior.get("measured_at", 0)) > time.time() - 86400):
            return

    report = {"state": "waiting_for_space_ready"}
    if (root / "SPACE_READY").is_file():
        wanted = set(repositories(census))
        observations = {}
        for path in (root / "raw/github-registered").glob("*.json"):
            observations.update(json.loads(path.read_text()))
        missing = wanted - observations.keys()
        if missing:
            report = {"state": "waiting_for_size_census", "missing_github_sizes": len(missing)}
        else:
            repos = {row["nameWithOwner"].lower(): row for name, row in observations.items() if name in wanted and row}
            reported = sum((row.get("diskUsage") or 0) * 1024 for row in repos.values())
            mirror = root / "repos"
            origins = set(repository_urls(census))
            pending, occupied = pending_inventory(mirror, origins)
            if first_pass_finished:
                sizes, budget = pending_budget(pending, observations)
                remaining = budget["remaining_budget_bytes"]
            else:
                # The bootstrap inventory still uses the measured whole-mirror allowance.
                allocated = int(subprocess.check_output(
                    ["du", "-sk", "-I", "*.partial.git", str(mirror)]).split()[0]) * 1024 if mirror.is_dir() else 0
                remaining = max(reported * 2 - allocated, 1)
            free = shutil.disk_usage(root).free
            report = {
                "state": "eligible" if remaining <= free - MIRROR_FLOOR else "waiting_for_disk_headroom",
                "reported_github_bytes": reported, "remaining_budget_bytes": remaining, "free_bytes": free,
                "github_origin_count": len(wanted),
                "github_unavailable": sum(observations[name] is None for name in wanted),
                "github_redirect_size_hints": sum(bool(observations[name] and
                    observations[name]["nameWithOwner"].lower() != name) for name in wanted),
            }
            report.update(repositories_remaining=len(pending), incomplete_directories=len(occupied))
            if first_pass_finished:
                report.update(budget)
            if not pending:
                report.update(state="complete", remaining_budget_bytes=0)
            elif pending == occupied:
                report["state"] = "partial"
            if report["state"] == "eligible" and not args.check_only and pending:
                command = [sys.executable, str(Path(__file__).with_name("mirror_repositories.py")),
                           str(root), str(census), "--remaining-bytes", str(remaining)]
                if first_pass_finished:
                    plan = root / "maintenance/registered-mirror-sizes.json"
                    save_receipt(plan, sizes)
                    command.extend(["--pending-sizes", str(plan)])
                report["attempted_at"] = time.time()
                report["inventory"] = str(census.relative_to(root))
                report["first_pass_finished"] = first_pass_finished
                report["state"] = "running"
                save_receipt(receipt, report)
                log_path = root / "tmp" / "scheduled-mirror-run.log"
                with log_path.open("a") as log:
                    result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT)
                pending, occupied = pending_inventory(mirror, origins)
                _, budget = pending_budget(pending, observations)
                report.update(budget, repositories_remaining=len(pending), incomplete_directories=len(occupied))
                report["state"] = ("run_paused" if result.returncode else "partial" if pending else "complete")
                report["exit_code"] = result.returncode
                first_pass_finished = first_pass_finished or result.returncode == 0

    report["inventory"] = str(census.relative_to(root))
    report["measured_at"] = time.time()
    report["first_pass_finished"] = first_pass_finished
    if not args.check_only:
        save_receipt(receipt, report)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
