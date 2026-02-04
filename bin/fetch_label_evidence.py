#!/usr/bin/env python3
"""Recover attributable package text when collected labeling evidence is empty."""
import argparse
from hashlib import sha256
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import time
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import UUID

from github_catalog import fetch, github_repo
from recover_release_trees import archive_tree, git_object
from storage_guard import STOP_AT

TEXT_LIMIT = 25_000
ARCHIVE_LIMIT = 8_000_000


def sources(record, subdir=True):
    root = record.get("subdir") if subdir else None
    names = ("README.md", "README.rst", "docs/src/index.md", f'src/{record["name"]}.jl')
    return [f"{root}/{name}" if root else name for name in names]


def github_text(batch):
    queries = []
    for index, record in enumerate(batch):
        owner, repo = map(json.dumps, github_repo(record["repository"]).split("/"))
        fields = " ".join(
            f'b{j}: object(expression:{json.dumps("HEAD:" + path)}) {{ ... on Blob {{ oid text }} }}'
            for j, path in enumerate(sources(record))
        )
        queries.append(f"r{index}: repository(owner:{owner}, name:{repo}) {{ isPrivate url defaultBranchRef {{ target {{ oid }} }} {fields} }}")
    response = fetch(queries)
    for index, record in enumerate(batch):
        repository = response.get(f"r{index}") or {}
        revision = (repository.get("defaultBranchRef") or {}).get("target", {}).get("oid")
        if repository.get("isPrivate") is not False or not revision:
            yield record, None
            continue
        evidence = None
        for j, path in enumerate(sources(record)):
            blob = repository.get(f"b{j}") or {}
            text = blob.get("text") or ""
            if 25 < len(text.strip()) and len(text) <= TEXT_LIMIT:
                evidence = {"source": f'{repository["url"]}/blob/{revision}/{quote(path, safe="/")}',
                            "git_blob": blob["oid"], "path": path, "revision": revision, "text": text}
                break
        yield record, evidence


def package_storage(record):
    version = record.get("latest_version")
    registration = next((row for row in record["registrations"]
                         if version in row.get("versions", {}) and not row["versions"][version].get("yanked")), {})
    archive_record = registration.get("versions", {}).get(version)
    tree = (archive_record or {}).get("git-tree-sha1") or ""
    if not re.fullmatch(r"[a-f0-9]{40}", tree):
        return "no pinned package tree", None
    url = f'https://storage.julialang.net/package/{UUID(record["uuid"])}/{tree}'
    try:
        time.sleep(0.5)
        with urlopen(Request(url, headers={"User-Agent": "JuliaPackages catalog evidence"}), timeout=15) as result:
            body = result.read(ARCHIVE_LIMIT + 1)
        if len(body) > ARCHIVE_LIMIT:
            return "package tree exceeded the archive size limit", None
        if archive_tree(body) != tree:
            return "package tree hash mismatch", None
        names = sources(record, subdir=False)
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as archive:
            members = {str(PurePosixPath(member.name)): member for member in archive
                       if member.isfile() and member.size <= 500_000}
            for name in names:
                if name in members:
                    raw = archive.extractfile(members[name]).read()
                    text = raw.decode()
                    if 25 < len(text.strip()) and len(text) <= TEXT_LIMIT:
                        return "retrieved", {"source": url, "path": name, "sha256": sha256(raw).hexdigest(),
                                             "git_blob": git_object(b"blob", raw).hex(), "source_kind": "release_tree",
                                             "version": version, "tree": tree, "registry": registration["registry"]["uuid"],
                                             "text": text}
        return "no public README, documentation index, or module in the package tree", None
    except (OSError, EOFError, URLError, tarfile.TarError, ValueError) as error:
        return type(error).__name__, None


def save(destination, record, attempts, evidence):
    path = destination / f'{UUID(record["uuid"])}.json'
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps({"uuid": record["uuid"], "attempts": attempts, "evidence": evidence},
                                  ensure_ascii=False))
    partial.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--cohort", type=Path, help="Attempt package-local evidence for these UUIDs")
    args = parser.parse_args()
    root = args.data_root
    if shutil.disk_usage(root).free < STOP_AT:
        return
    destination = root / "raw/label-evidence"
    destination.mkdir(parents=True, exist_ok=True)
    cohort = set(args.cohort.read_text().split()) if args.cohort else set()
    with (root / "catalog.jsonl").open() as stream:
        wanted = [row for line in stream if (row := json.loads(line))
                  and not row.get("stdlib") and (
                      row["uuid"] in cohort if cohort else
                      not ((row.get("forge") or {}).get("description") or row.get("readme"))
                  ) and not (destination / f'{row["uuid"]}.json').is_file()]
    wanted = wanted[:args.limit]
    github = [record for record in wanted if github_repo(record.get("repository"))]
    for offset in range(0, len(github), 20):
        if shutil.disk_usage(root).free < STOP_AT:
            return
        for record, evidence in github_text(github[offset:offset + 20]):
            if evidence:
                save(destination, record, {"github": "retrieved"}, evidence)
        time.sleep(1)
    for record in wanted:
        if shutil.disk_usage(root).free < STOP_AT:
            return
        if (destination / f'{record["uuid"]}.json').is_file():
            continue
        status, evidence = package_storage(record)
        attempts = {"julia_storage": status}
        if github_repo(record.get("repository")):
            attempts["github"] = "no public text at expected package paths"
        save(destination, record, attempts, evidence)
    print(f"Evidence fetch attempted for {len(wanted)} catalog records.", flush=True)


if __name__ == "__main__":
    main()
