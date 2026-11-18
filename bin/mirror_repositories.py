#!/usr/bin/env python3
"""Mirror registered public packages after the measured Sandia disk gate opens."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from time import time
import shutil
import subprocess
from urllib.parse import urlsplit

from github_catalog import github_repo
from mirror_activity import observe
from registry_census import public_url, registry_repository, reviewed_origins
from storage_guard import STOP_AT, run_guarded

UNKNOWN_BATCH = 4
UNKNOWN_QUOTA = 128 * 1024**2
MIRROR_FLOOR = 60_000_000_000
MIRROR_RESERVE = MIRROR_FLOOR - STOP_AT
FETCH_DEFERRALS = {"forge_busy", "forge_cooldown", "forge_rate_limited"}


def guarded_fetch(command, root, url, timeout, *, log=None, reserve_bytes=0, **kwargs):
    """Share a public fetch slot and rate-limit cooldown across mirror workers."""
    host = urlsplit(url).hostname
    directory = root / "maintenance/mirror-hosts"
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(host.encode()).hexdigest()
    cooldown = directory / (key + ".json")
    with (directory / (key + ".lock")).open("a") as lock, tempfile.TemporaryFile() as output:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "forge_busy"
        prior = json.loads(cooldown.read_text()) if cooldown.is_file() else {}
        if time() < prior.get("retry_at", 0):
            return "forge_cooldown"
        status = run_guarded(command, root, timeout, log=output,
                             reserve_bytes=MIRROR_RESERVE + reserve_bytes, **kwargs)
        output.seek(0)
        message = output.read().decode(errors="replace")
        if log is not None:
            log.write(message)
            log.flush()
        elif message:
            print(message, end="", flush=True)
        if status == "worker_exit" and re.search(
                r"returned error: 429\b|too many requests|rate[- ]limit", message, re.IGNORECASE):
            now = time()
            delay = 7200 if now - prior.get("retry_at", 0) < 86400 else 3600
            staged = cooldown.with_suffix(".partial")
            staged.write_text(json.dumps({"host": host, "retry_at": now + delay, "backoff_seconds": delay,
                                          "rate_limit_after_backoff": delay == 7200}) + "\n")
            staged.replace(cooldown)
            return "forge_rate_limited"
        return status


def exceeds_quota(path, limit):
    """Retry a disk measurement that overlaps Git renaming a temporary pack."""
    if not path.exists():
        return False
    for _ in range(2):
        result = subprocess.run(["du", "-sk", path], capture_output=True, timeout=10)
        if result.returncode == 0:
            return int(result.stdout.split()[0]) * 1024 > limit
        if not path.exists():
            return False
    return True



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


def registered_clone_url(url):
    # These GitLab servers redirect web-style paths at the Git transport endpoint.
    return url + ".git" if urlsplit(url).hostname in {"gitlab.com", "gitlab.gwdg.de"} else url


def reuse_history(root, url, key, claims, target):
    source = root / "repos-unregistered" / f"{key}.git"
    partial = target.with_name(f"{key}.reuse.partial.git")
    if not source.is_dir() or partial.exists() or (source / "objects/info/alternates").exists():
        return False
    git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    git = ["git", "--no-replace-objects", "--git-dir", str(source)]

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
        if not tree or run_guarded(["/bin/cp", "-cR", str(source), str(partial)], root, 120,
                                   reserve_bytes=MIRROR_RESERVE) != "verified":
            return False
        if run_guarded(["git", "--no-replace-objects", "--git-dir", str(partial),
                        "fsck", "--no-dangling"], root, 600, env=git_env, reserve_bytes=MIRROR_RESERVE) != "verified":
            return False
        partial.rename(target)
    except (OSError, subprocess.SubprocessError):
        return False
    print(json.dumps({"repository": url, "result": "verified_reused_history", "tree": tree,
                      "source": str(source), "path": str(target)}), flush=True)
    return True


def recover_quota_partial(root, url, claims, partial, target, receipt, limit):
    """Admit a finished clone only under an explicit local reuse budget."""
    if (not receipt.is_file() or partial.is_symlink() or target.exists() or target.is_symlink()
            or (partial / "objects/info/alternates").exists()
            or any((partial / "objects/pack").glob("*.promisor"))):
        return False
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    git = ["git", "--no-replace-objects", "--git-dir", str(partial)]

    def read(*args):
        return subprocess.check_output(git + list(args), env=env, text=True, timeout=10).strip()

    try:
        prior = json.loads(receipt.read_bytes())
        if (not isinstance(prior, dict) or prior.get("repository") != url or prior.get("result") != "job_quota"
                or exceeds_quota(partial, limit)):
            return False
        if (read("config", "--local", "--get", "remote.origin.url").rstrip("/").removesuffix(".git") != url
                or read("rev-parse", "--is-bare-repository", "--is-shallow-repository") != "true\nfalse"):
            return False
        read("rev-parse", "--verify", "HEAD^{commit}")
        trees = {release["git-tree-sha1"] for claim in claims for release in claim["versions"].values()
                 if release.get("git-tree-sha1")}
        # A detached object in an interrupted pack does not prove reachable history.
        if not trees or not trees.issubset(read("log", "--all", "-n", "10000", "--format=%T").splitlines()):
            return False
        if run_guarded(git + ["fsck", "--full", "--no-dangling"], root, 600, env=env,
                       reserve_bytes=MIRROR_RESERVE, quota_check=lambda: exceeds_quota(partial, limit)) != "verified":
            return False
        if target.exists() or target.is_symlink():
            return False
        partial.rename(target)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    print(json.dumps({"repository": url, "result": "verified_recovered_history", "trees": sorted(trees),
                      "quota_bytes": limit, "path": str(target)}), flush=True)
    return True


def refresh_changed_mirrors(root, census, changed):
    if not (root / "SPACE_READY").is_file():
        return
    receipt = root / "maintenance/registered-mirror-refresh.json"
    attempts = json.loads(receipt.read_text()) if receipt.is_file() else {}
    if not changed and not any("next_retry_at" in row for row in attempts.values()):
        return
    urls = set(repository_urls(census))
    attempts = {url: row for url, row in attempts.items() if url in urls}
    now = time()
    for url in urls:
        if github_repo(url) in changed:
            attempts[url] = {"result": "pending", "next_retry_at": now}

    def save():
        staged = receipt.with_suffix(".partial")
        staged.write_text(json.dumps(attempts, sort_keys=True) + "\n")
        staged.replace(receipt)

    save()
    due = sorted((row["next_retry_at"], url) for url, row in attempts.items()
                 if row.get("next_retry_at", float("inf")) <= now)
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    for _, url in due[:24]:
        if shutil.disk_usage(root).free < MIRROR_FLOOR:
            break
        key = hashlib.sha256(url.encode()).hexdigest()
        mirror = root / "repos" / f"{key}.git"
        if not mirror.is_dir():
            attempts[url] = {"result": "waiting_for_initial_mirror", "attempted_at": time(),
                             "next_retry_at": time() + 86400}
            continue
        command = ["git", "-c", "credential.helper=", "-c", "protocol.file.allow=never",
                   "-c", "http.followRedirects=false", "-C", str(mirror),
                   "fetch", "--quiet", "--atomic", "--no-auto-maintenance", "--no-write-fetch-head",
                   registered_clone_url(url),
                   "refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*"]
        result = guarded_fetch(command, root, url, 120, env=env)
        attempts[url] = {"result": result, "attempted_at": time()}
        if result != "verified":
            attempts[url]["next_retry_at"] = time() + (600 if result in FETCH_DEFERRALS else 86400)
        save()
        print(json.dumps({"repository": url, "refresh_result": result}), flush=True)
        if result == "verified":
            destination = root / "repository-activity"
            destination.mkdir(exist_ok=True)
            try:
                observe(mirror, destination)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"{mirror.name} activity: {error}", flush=True)
    save()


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
    if args.remaining_bytes <= 0 or args.remaining_bytes > free - MIRROR_FLOOR:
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
    recovery_budget = args.remaining_bytes

    # Give each host a turn before spending a second unknown-size slot on one host.
    # Preserve oldest-first order within each round and keep local reuse eligible.
    ready = []
    for url in claims_by_url:
        key = hashlib.sha256(url.encode()).hexdigest()
        if (dest / f"{key}.git").exists():
            continue
        receipt = ledger / f"{key}.json"
        stamp = receipt.stat().st_mtime if receipt.exists() else 0
        local_only = (args.reuse_only or not args.pending_sizes or time() - stamp < 7 * 86400
                      or (dest / f"{key}.partial.git").exists())
        ready.append((url not in sizes, stamp, url, local_only))
    rounds = {}
    queue = []
    for unknown, stamp, url, local_only in sorted(ready):
        turn = 0
        if unknown and not local_only:
            host = urlsplit(url).hostname
            turn = rounds.get(host, 0)
            rounds[host] = turn + 1
        queue.append((unknown, turn, stamp, url))

    deferred_hosts = set()
    for _, _, _, url in sorted(queue):
        claims = claims_by_url[url]
        if shutil.disk_usage(root).free < MIRROR_FLOOR:
            parser.exit(2, "Reached the mirror disk floor\n")
        key = hashlib.sha256(url.encode()).hexdigest()
        mirror = dest / f"{key}.git"
        partial = dest / f"{key}.partial.git"
        if mirror.exists():
            continue
        if partial.exists():
            if (args.reuse_only and type(sizes.get(url)) is int and 0 < sizes[url] <= recovery_budget
                    and recover_quota_partial(root, url, claims, partial, mirror, ledger / f"{key}.json", sizes[url])):
                recovery_budget -= sizes[url]
                continue
            print(json.dumps({"repository": url, "result": "partial_exists"}), flush=True)
            continue
        if reuse_history(root, url, key, claims, mirror) or args.reuse_only:
            continue
        receipt = ledger / f"{key}.json"
        limit = None
        if args.pending_sizes:
            if receipt.exists() and time() - receipt.stat().st_mtime < 7 * 86400:
                continue
            host = urlsplit(url).hostname
            if host in deferred_hosts or (url not in sizes and unknown_attempts >= UNKNOWN_BATCH):
                continue
            limit = sizes.get(url, UNKNOWN_QUOTA)
            if shutil.disk_usage(root).free < MIRROR_FLOOR + limit:
                continue

        def over_quota():
            return exceeds_quota(partial, limit)

        git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        git = ["git", "-c", "credential.helper=", "-c", "protocol.file.allow=never", "-c", "http.followRedirects=false"]
        clone_url = registered_clone_url(url)
        status = guarded_fetch(git + ["clone", "--bare", "--quiet", clone_url, str(partial)], root, clone_url,
                             60 if args.pending_sizes and url not in sizes else 600,
                             env=git_env, quota_check=over_quota if limit else None)
        if args.pending_sizes:
            if status in FETCH_DEFERRALS:
                deferred_hosts.add(host)
            # A rate-limit response used a request. A busy slot or cooldown did not.
            if url not in sizes and status not in {"forge_busy", "forge_cooldown"}:
                unknown_attempts += 1
        if status == "disk_floor":
            parser.exit(2, "Reached the mirror disk floor\n")
        if status == "verified":
            status = run_guarded(git + ["-C", str(partial), "fsck", "--no-dangling"], root, 600,
                                 env=git_env, reserve_bytes=MIRROR_RESERVE)
        if args.pending_sizes and status not in FETCH_DEFERRALS:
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
