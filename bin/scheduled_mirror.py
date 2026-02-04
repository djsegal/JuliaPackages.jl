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

from github_catalog import repositories
from mirror_repositories import repository_urls
from storage_guard import FLOOR


def save_receipt(receipt, report):
    temporary = receipt.with_suffix(".partial")
    temporary.write_text(json.dumps(report, sort_keys=True) + "\n")
    temporary.replace(receipt)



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
        if prior.get("state") == "complete" and same_inventory:
            if args.check_only:
                print(json.dumps({**prior, "remaining_budget_bytes": 0, "free_bytes": shutil.disk_usage(root).free},
                                 sort_keys=True))
            return
        if (same_inventory and prior.get("state") in {"partial", "run_paused"}
                and prior.get("attempted_at", 0) > time.time() - 86400 and not args.check_only):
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
            estimate = max(reported * 2, 1)
            mirror = root / "repos"
            # A clone can rename its partial directory while du walks the mirror.
            # Count finished directories here. Disk free space already includes partial clones.
            allocated = int(subprocess.check_output(["du", "-sk", "-I", "*.partial.git", str(mirror)]).split()[0]) * 1024 if mirror.is_dir() else 0
            remaining = max(estimate - allocated, 1)
            free = shutil.disk_usage(root).free
            report = {
                "state": "eligible" if remaining <= free - FLOOR else "waiting_for_disk_headroom",
                "reported_github_bytes": reported, "remaining_budget_bytes": remaining, "free_bytes": free,
                "github_unavailable": sum(observations[name] is None for name in wanted),
            }
            if report["state"] == "eligible" and not args.check_only:
                command = [sys.executable, str(Path(__file__).with_name("mirror_repositories.py")),
                           str(root), str(census), "--remaining-bytes", str(remaining)]
                report["attempted_at"] = time.time()
                report["inventory"] = str(census.relative_to(root))
                report["first_pass_finished"] = first_pass_finished
                report["state"] = "running"
                save_receipt(receipt, report)
                log_path = root / "tmp" / "scheduled-mirror-run.log"
                with log_path.open("a") as log:
                    result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT)
                remaining_repositories = sum(
                    not (mirror / (sha256(url.encode()).hexdigest() + ".git")).is_dir()
                    for url in set(repository_urls(census))
                )
                report["repositories_remaining"] = remaining_repositories
                report["state"] = ("run_paused" if result.returncode else
                                   "partial" if remaining_repositories else "complete")
                report["exit_code"] = result.returncode
                first_pass_finished = first_pass_finished or result.returncode == 0

    report["inventory"] = str(census.relative_to(root))
    report["first_pass_finished"] = first_pass_finished
    if not args.check_only:
        save_receipt(receipt, report)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
