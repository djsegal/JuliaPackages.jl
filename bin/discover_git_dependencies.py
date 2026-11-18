#!/usr/bin/env python3
"""Find explicit Git dependency claims at retained mirror HEADs without running package code."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import time
import tomllib
from urllib.parse import urlsplit
from uuid import UUID

from discover_links import exact_forge_root

MAX_BLOB = 512 * 1024
MIRROR_DIRS = ("repos", "repos-unregistered", "repos-unregistered-shallow")
TOML_FILES = {"Manifest.toml", "JuliaManifest.toml", "Project.toml", "JuliaProject.toml"}


def public_dependency_origin(url):
    if not isinstance(url, str):
        return None
    ssh = re.fullmatch(r"(?:git@|ssh://git@)(github\.com|gitlab\.com|codeberg\.org)[:/]([\w./-]+)", url)
    if ssh:
        url = f"https://{ssh[1]}/{ssh[2]}"
    try:
        return exact_forge_root(url)
    except ValueError:
        return None


def dependency_claims(path, doc):
    name = PurePosixPath(path).name
    if name in {"Project.toml", "JuliaProject.toml"}:
        deps, sources = doc.get("deps", {}), doc.get("sources", {})
        if isinstance(deps, dict) and isinstance(sources, dict):
            for dependency, source in sources.items():
                if isinstance(source, dict) and "url" in source:
                    yield dependency, {"uuid": deps.get(dependency), "repo-url": source["url"],
                                       "repo-rev": source.get("rev"), "repo-subdir": source.get("subdir")}
        return
    tables = doc.get("deps", doc)
    if isinstance(tables, dict):
        for dependency, entries in tables.items():
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and "repo-url" in entry:
                        yield dependency, entry


def git(mirror, *args, data=None):
    return subprocess.check_output(
        ["git", "--no-lazy-fetch", "--git-dir", mirror, *args], input=data, stderr=subprocess.DEVNULL,
        timeout=30, env={"PATH": os.defpath + ":/opt/homebrew/bin", "GIT_CONFIG_GLOBAL": "/dev/null",
                         "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
                         "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"},
    )


def mirror_scan(mirror, known, consumers, revision):
    origin = git(mirror, "config", "--local", "--get", "remote.origin.url").decode().strip()
    paths = {}
    counts = Counter()
    for entry in git(mirror, "ls-tree", "-rz", revision).split(b"\0"):
        if not entry:
            continue
        header, raw_path = entry.split(b"\t", 1)
        mode, _, oid = header.split()
        name = os.fsdecode(raw_path.rsplit(b"/", 1)[-1])
        if name not in TOML_FILES and not re.fullmatch(r"(?:Julia)?Manifest-v\d+\.\d+\.toml", name):
            continue
        counts["files_found"] += 1
        if mode not in {b"100644", b"100755"}:
            counts["non_regular"] += 1
            continue
        paths.setdefault(oid, []).append(os.fsdecode(raw_path))
    leads, holds = [], []
    if not paths:
        return revision, counts, leads, holds, urlsplit(origin).hostname
    bounded = []
    for line in git(mirror, "cat-file", "--batch-check", data=b"\n".join(paths) + b"\n").splitlines():
        oid, kind, *size = line.split()
        if kind != b"blob" or int(size[0]) > MAX_BLOB:
            cause = "oversize_toml" if kind == b"blob" else "missing_mirror_blob"
            counts[cause] += len(paths[oid])
            holds.extend({"path": path, "blob": oid.decode(), "cause": cause} for path in paths[oid])
        else:
            bounded.append(oid)
    # Bound output even for repositories containing many independent environments.
    for offset in range(0, len(bounded), 16):
        batch = bounded[offset:offset + 16]
        result = git(mirror, "cat-file", "--batch", data=b"\n".join(batch) + b"\n")
        cursor = 0
        for expected in batch:
            end = result.index(b"\n", cursor)
            oid, kind, size = result[cursor:end].split()
            if oid != expected or kind != b"blob":
                raise ValueError("unexpected_mirror_blob")
            stop = end + 1 + int(size)
            body = result[end + 1:stop]
            cursor = stop + 1
            try:
                doc = tomllib.loads(body.decode())
            except (UnicodeError, ValueError):
                counts["parse_failed"] += len(paths[oid])
                holds.extend({"path": path, "blob": oid.decode(), "cause": "invalid_toml"} for path in paths[oid])
                continue
            for path in paths[oid]:
                counts["parsed"] += 1
                for name, claim in dependency_claims(path, doc):
                    counts["explicit_git_claims"] += 1
                    try:
                        uuid = str(UUID(claim.get("uuid")))
                    except (ValueError, AttributeError, TypeError):
                        counts["invalid_claim_uuid"] += 1
                        continue
                    if uuid in known:
                        counts["known_uuid"] += 1
                        continue
                    raw_url = claim["repo-url"]
                    remote = public_dependency_origin(raw_url)
                    if not remote:
                        counts["origin_requires_public_review"] += 1
                    source = origin.rstrip("/").removesuffix(".git")
                    leads.append({"name": name, "uuid": uuid, "repository": remote,
                                  "subdir": claim.get("repo-subdir"), "declared_ref": claim.get("repo-rev"),
                                  "declared_tree": claim.get("git-tree-sha1"), "version": claim.get("version"),
                                  "consumer_repository": source if exact_forge_root(source) else None,
                                  "consumer_uuids": consumers.get(sha256(source.encode()).hexdigest(), []),
                                  "consumer_commit": revision, "consumer_path": path, "consumer_blob": oid.decode()})
    return revision, counts, leads, holds, urlsplit(origin).hostname


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--head-receipt", type=Path,
                        help="Scan catalog-pinned commits that differ from the observed mirror HEAD.")
    args = parser.parse_args()
    consumers = defaultdict(list)
    pins = defaultdict(set)
    known = set()
    with args.catalog.open() as stream:
        for row in map(json.loads, stream):
            known.add(row["uuid"])
            if repo := row.get("repository"):
                key = sha256(repo.rstrip("/").removesuffix(".git").encode()).hexdigest()
                consumers[key].append(row["uuid"])
                revision = (((row.get("forge") or {}).get("defaultBranchRef") or {}).get("target") or {}).get("oid")
                if isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{40}", revision):
                    pins[key].add(revision)
    mirrors = sorted(path for dirname in MIRROR_DIRS for path in (args.data_root / dirname).iterdir()
                     if re.fullmatch(r"[a-f0-9]{64}\.git", path.name))
    prior = set()
    if args.receipt.is_file():
        with args.receipt.open() as stream:
            prior.update((row["mirror"], row.get("requested_revision")) for row in map(json.loads, stream)
                         if "cause" not in row)

    def coordinate(mirror):
        return f"{mirror.parent.name}/{mirror.name}"

    heads = {}
    if args.head_receipt:
        with args.head_receipt.open() as stream:
            heads.update((row["mirror"], row.get("revision")) for row in map(json.loads, stream))
        targets = [(mirror, revision) for mirror in mirrors if coordinate(mirror) in heads
                   for revision in sorted(pins[mirror.stem] - {heads[coordinate(mirror)]})]
    else:
        targets = [(mirror, None) for mirror in mirrors]
        inventory = args.receipt.with_suffix(".inventory")
        temporary = inventory.with_suffix(".partial")
        temporary.write_text("".join(coordinate(mirror) + "\n" for mirror in mirrors))
        temporary.replace(inventory)

    def scan(target):
        mirror, pin = target
        while os.getloadavg()[0] >= 35:
            time.sleep(20)
        row = {"mirror": coordinate(mirror), "requested_revision": pin}
        try:
            try:
                revision = git(mirror, "rev-parse", "--verify", f"{pin or 'HEAD'}^{{commit}}").decode().strip()
            except subprocess.CalledProcessError:
                row["cause"] = "catalog_commit_missing_from_local_mirror" if pin else "mirror_has_no_head_commit"
                row["observed_at"] = datetime.now(timezone.utc).isoformat()
                return row
            revision, counts, leads, holds, host = mirror_scan(mirror, known, consumers, revision)
            row.update(revision=revision, counts=counts, leads=leads, holds=holds, host=host)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            row["cause"] = type(error).__name__
        row["observed_at"] = datetime.now(timezone.utc).isoformat()
        return row

    pending = [(mirror, pin) for mirror, pin in targets if (coordinate(mirror), pin) not in prior]
    workers = 2 if args.head_receipt else 6
    with args.receipt.open("a", buffering=1) as stream, ThreadPoolExecutor(max_workers=workers) as pool:
        for offset in range(0, len(pending), 60):
            for row in pool.map(scan, pending[offset:offset + 60]):
                stream.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
