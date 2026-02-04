#!/usr/bin/env python3
"""Measure observed GitHub repository storage and generate a bounded mirror sample."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--sample-dir", type=Path)
    args = parser.parse_args()
    observed = {}
    for page in sorted(args.cache.glob("*.json")):
        observed.update(json.loads(page.read_text()))
    canonical = {row["nameWithOwner"].lower(): row for row in observed.values() if row and row["diskUsage"] is not None}
    sized = sorted(canonical.values(), key=lambda row: row["diskUsage"])
    stats = {
        "requested": len(observed),
        "with_size": len(sized),
        "unavailable": sum(row is None for row in observed.values()),
        "reported_bytes": sum(row["diskUsage"] for row in sized) * 1024,
        "sample": [],
    }
    if args.sample_dir and sized:
        args.sample_dir.mkdir(parents=True, exist_ok=True)
        for q in (0.25, 0.5, 0.75, 0.9):
            row = sized[int(q * (len(sized) - 1))]
            if shutil.disk_usage(args.sample_dir).free < 50_000_000_000 + row["diskUsage"] * 4096:
                break
            dest = args.sample_dir / (row["nameWithOwner"].replace("/", "--") + ".git")
            if not dest.exists():
                subprocess.run(["git", "clone", "--bare", "--quiet", row["url"], str(dest)],
                               check=True, timeout=90)
            subprocess.run(["git", "-C", str(dest), "fsck", "--no-dangling"], check=True, timeout=90)
            stats["sample"].append({
                "quantile": q, "repository": row["url"], "reported_bytes": row["diskUsage"] * 1024,
                "allocated_bytes": int(subprocess.check_output(["du", "-sk", str(dest)]).split()[0]) * 1024,
            })
    print(json.dumps(stats, sort_keys=True))


if __name__ == "__main__":
    main()
