#!/usr/bin/env python3
"""Mirror registered public packages after the measured Sandia disk gate opens."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from urllib.parse import urlsplit

from github_catalog import github_repo
from mirror_activity import observe
from registry_census import public_url, registry_repository, reviewed_origins
from storage_guard import FLOOR, STOP_AT, run_guarded



def repository_urls(census):
    reviews = reviewed_origins()
    with census.open() as stream:
        for line in stream:
            for registration in json.loads(line)["registrations"]:
                url = public_url(registry_repository(registration, reviews))
                source = urlsplit(url or "")
                if source.scheme == "https" and source.hostname and not source.username:
                    yield url.rstrip("/").removesuffix(".git")


def refresh_changed_mirrors(root, census, changed):
    if not changed or not (root / "SPACE_READY").is_file():
        return
    for url in sorted(set(repository_urls(census))):
        if github_repo(url) not in changed or shutil.disk_usage(root).free < STOP_AT:
            continue
        key = hashlib.sha256(url.encode()).hexdigest()
        mirror = root / "repos" / f"{key}.git"
        if not mirror.is_dir():
            continue
        command = ["git", "-c", "credential.helper=", "-c", "protocol.file.allow=never", "-C", str(mirror),
                   "fetch", "--quiet", "--no-auto-maintenance", "--no-write-fetch-head", url,
                   "refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*"]
        result = run_guarded(command, root, 120)
        print(json.dumps({"repository": url, "refresh_result": result}), flush=True)
        if result == "verified":
            destination = root / "repository-activity"
            destination.mkdir(exist_ok=True)
            try:
                observe(mirror, destination)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"{mirror.name} activity: {error}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("census", type=Path)
    parser.add_argument("--remaining-bytes", type=int, required=True,
                        help="Measured mirror plus build footprint still to allocate")
    args = parser.parse_args()
    root = args.data_root.resolve()
    if not (root / "SPACE_READY").is_file():
        parser.exit(2, "Waiting for SPACE_READY\n")
    free = shutil.disk_usage(root).free
    if args.remaining_bytes <= 0 or args.remaining_bytes > free - FLOOR:
        parser.exit(2, "Measured footprint exceeds disk headroom\n")
    dest = root / "repos"
    dest.mkdir(exist_ok=True)
    activity = root / "repository-activity"
    activity.mkdir(exist_ok=True)
    for url in sorted(set(repository_urls(args.census))):
        if shutil.disk_usage(root).free < STOP_AT:
            parser.exit(2, "Reached the mirror disk floor\n")
        key = hashlib.sha256(url.encode()).hexdigest()
        mirror = dest / f"{key}.git"
        partial = dest / f"{key}.partial.git"
        if mirror.exists():
            continue
        if partial.exists():
            print(json.dumps({"repository": url, "result": "partial_exists"}), flush=True)
            continue
        subprocess.run(["df", "-h", str(root)], check=True)
        git = ["git", "-c", "credential.helper=", "-c", "protocol.file.allow=never"]
        status = run_guarded(git + ["clone", "--bare", "--quiet", url, str(partial)], root, 600)
        if status == "disk_floor":
            parser.exit(2, "Reached the mirror disk floor\n")
        if status == "verified":
            status = run_guarded(git + ["-C", str(partial), "fsck", "--no-dangling"], root, 600)
        if status != "verified":
            print(json.dumps({"repository": url, "result": status}), flush=True)
            continue
        partial.rename(mirror)
        print(json.dumps({"repository": url, "result": "verified", "path": str(mirror)}), flush=True)
        try:
            observe(mirror, activity)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"{mirror.name} activity: {error}", flush=True)


if __name__ == "__main__":
    main()
