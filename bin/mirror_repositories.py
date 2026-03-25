#!/usr/bin/env python3
"""Mirror registered public packages after the measured Sandia disk gate opens."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from time import time
import shutil
import subprocess
from urllib.parse import urlsplit

from github_catalog import github_repo
from mirror_activity import observe
from registry_census import public_url, registry_repository, reviewed_origins
from storage_guard import FLOOR, STOP_AT, run_guarded

UNKNOWN_BATCH = 4
UNKNOWN_QUOTA = 128 * 1024**2



def repository_claims(census):
    reviews = reviewed_origins()
    with census.open() as stream:
        for line in stream:
            for registration in json.loads(line)["registrations"]:
                url = public_url(registry_repository(registration, reviews))
                source = urlsplit(url or "")
                if source.scheme == "https" and source.hostname and not source.username:
                    yield url.rstrip("/").removesuffix(".git"), registration


def repository_urls(census):
    return (url for url, _ in repository_claims(census))


def reuse_history(root, url, key, claims, target):
    source = root / "repos-unregistered" / f"{key}.git"
    partial = target.with_name(f"{key}.reuse.partial.git")
    if not source.is_dir() or partial.exists() or (source / "objects/info/alternates").exists():
        return False
    git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    git = ["git", "--no-lazy-fetch", "--no-replace-objects", "--git-dir", str(source)]

    def read(*args):
        result = subprocess.run(git + list(args), capture_output=True, env=git_env, text=True, timeout=10)
        return result.stdout.strip() if result.returncode == 0 else None

    try:
        origin = read("config", "--local", "--get", "remote.origin.url")
        if (not origin or origin.rstrip("/").removesuffix(".git") != url
                or read("rev-parse", "--is-bare-repository", "--is-shallow-repository") != "true\nfalse"
                or any((source / "objects/pack").glob("*.promisor"))):
            return False
        tree = next((release["git-tree-sha1"] for claim in claims for release in claim["versions"].values()
                     if release.get("git-tree-sha1") and read("cat-file", "-t", release["git-tree-sha1"]) == "tree"), None)
        if not tree or run_guarded(["/bin/cp", "-cR", str(source), str(partial)], root, 120) != "verified":
            return False
        if run_guarded(["git", "--no-lazy-fetch", "--no-replace-objects", "--git-dir", str(partial),
                        "fsck", "--no-dangling"], root, 600, env=git_env) != "verified":
            return False
        partial.rename(target)
    except (OSError, subprocess.SubprocessError):
        return False
    print(json.dumps({"repository": url, "result": "verified_reused_history", "tree": tree,
                      "source": str(source), "path": str(target)}), flush=True)
    return True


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
    parser.add_argument("--reuse-only", action="store_true", help="Admit exact existing local histories without cloning.")
    parser.add_argument("--pending-sizes", type=Path, help="Bounded post-bootstrap clone budgets from scheduled mirror.")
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
    claims_by_url = {}
    for url, registration in repository_claims(args.census):
        claims_by_url.setdefault(url, []).append(registration)
    sizes = json.loads(args.pending_sizes.read_text()) if args.pending_sizes else {}
    ledger = root / "maintenance/registered-mirror-attempts"
    unknown_attempts = 0

    def retry_order(url):
        receipt = ledger / (hashlib.sha256(url.encode()).hexdigest() + ".json")
        return url not in sizes, receipt.stat().st_mtime if receipt.exists() else 0, url

    for url in sorted(claims_by_url, key=retry_order):
        claims = claims_by_url[url]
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
        if reuse_history(root, url, key, claims, mirror) or args.reuse_only:
            continue
        receipt = ledger / f"{key}.json"
        limit = None
        if args.pending_sizes:
            if receipt.exists() and time() - receipt.stat().st_mtime < 7 * 86400:
                continue
            limit = sizes.get(url, UNKNOWN_QUOTA)
            if url not in sizes:
                if unknown_attempts == UNKNOWN_BATCH:
                    continue
                unknown_attempts += 1
            if shutil.disk_usage(root).free < STOP_AT + limit:
                continue

        def over_quota():
            if not partial.exists():
                return False
            return int(subprocess.check_output(["du", "-sk", partial], timeout=10).split()[0]) * 1024 > limit

        git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        git = ["git", "-c", "credential.helper=", "-c", "protocol.file.allow=never", "-c", "http.followRedirects=false"]
        # GWDG redirects the web-style path when used as a Git transport.
        clone_url = url + ".git" if urlsplit(url).hostname == "gitlab.gwdg.de" else url
        status = run_guarded(git + ["clone", "--bare", "--quiet", clone_url, str(partial)], root,
                             60 if args.pending_sizes and url not in sizes else 600,
                             env=git_env, quota_check=over_quota if limit else None)
        if status == "disk_floor":
            parser.exit(2, "Reached the mirror disk floor\n")
        if status == "verified":
            status = run_guarded(git + ["-C", str(partial), "fsck", "--no-dangling"], root, 600, env=git_env)
        if args.pending_sizes:
            ledger.mkdir(exist_ok=True)
            partial_receipt = receipt.with_suffix(".partial")
            partial_receipt.write_text(json.dumps({"repository": url, "result": status, "quota_bytes": limit,
                                                   "attempted_at": time()}) + "\n")
            partial_receipt.replace(receipt)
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
