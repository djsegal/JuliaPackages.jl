#!/usr/bin/env python3
"""Observe public GitHub checks whose tag resolves to the registered package tree."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import shutil
import time

from github_catalog import fetch, github_repo
from recover_release_trees import cohort_candidates
from storage_guard import STOP_AT


COMMIT = """oid committedDate url tree { oid } statusCheckRollup {
  state contexts(first:20) {
    totalCount nodes {
      ... on CheckRun { name status conclusion completedAt detailsUrl }
      ... on StatusContext { context state createdAt targetUrl }
    }
  }
}"""


def query(index, repository, version):
    owner, name = map(json.dumps, repository.split("/"))
    fields = []
    for number, tag in enumerate((f"v{version}", version)):
        ref = f"refs/tags/{tag}"
        fields.append(f"commit{number}:object(expression:{json.dumps(ref + '^{commit}')}) "
                      f"{{ ... on Commit {{ {COMMIT} }} }}")
    return f"r{index}:repository(owner:{owner},name:{name}) {{ isPrivate {' '.join(fields)} }}"


def subtree_query(index, repository, subdir, row):
    owner, name = map(json.dumps, repository.split("/"))
    fields = []
    for number in range(2):
        if commit := (row.get(f"commit{number}") or {}).get("oid"):
            fields.append(f"tree{number}:object(expression:{json.dumps(f'{commit}:{subdir}')}) {{ ... on Tree {{ oid }} }}")
    if fields:
        return f"r{index}:repository(owner:{owner},name:{name}) {{ isPrivate {' '.join(fields)} }}"


def observation(row, tree, subtrees=None):
    if not row or row.get("isPrivate") is not False:
        return {"status": "public_repository_unconfirmed"}
    for number in range(2):
        commit = row.get(f"commit{number}") or {}
        observed_tree = commit.get("tree") if subtrees is None else subtrees.get(f"tree{number}")
        if (observed_tree or {}).get("oid") != tree or not commit.get("oid"):
            continue
        rollup = commit.get("statusCheckRollup")
        return {"status": "observed" if rollup else "no_visible_checks", "commit": commit["oid"],
                "committed_at": commit["committedDate"], "source": commit["url"], "rollup": rollup}
    return {"status": "no_matching_version_tag"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("cohort", type=Path, nargs="?")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    if shutil.disk_usage(args.root).free < STOP_AT:
        return
    cache = args.root / "raw/release-ci"
    cache.mkdir(exist_ok=True)
    with (cache / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pending = []
        for package, registration, url, version, tree, _ in cohort_candidates(args.catalog, args.cohort):
            repository = github_repo(url)
            if not repository or (not args.cohort and (package.get("forge") or {}).get("isPrivate") is not False):
                continue
            uuid, registry = package["uuid"], registration["registry"]["uuid"]
            path = cache / f"{uuid}-{registry}-{tree}.json"
            stamp = path.stat().st_mtime if path.is_file() else 0
            if stamp and time.time() - stamp < 86400:
                continue
            requests = (package.get("downloads") or {}).get("successful_user_requests", 0)
            pending.append((stamp, -requests, repository, registration.get("subdir"), uuid, registry, version, tree, path))
        pending = [row[2:] for row in sorted(pending, key=lambda row: (*row[:3], row[4]))[:args.limit]]
        for start in range(0, len(pending), 5):
            batch = pending[start:start + 5]
            response = fetch([query(i, row[0], row[4]) for i, row in enumerate(batch)])
            subqueries = []
            for index, (repository, subdir, *_) in enumerate(batch):
                row = response.get(f"r{index}") or {}
                if subdir and row.get("isPrivate") is False:
                    if subquery := subtree_query(index, repository, subdir, row):
                        subqueries.append(subquery)
            subtrees = fetch(subqueries) if subqueries else {}
            for index, (_, subdir, uuid, registry, version, tree, path) in enumerate(batch):
                subtree = subtrees.get(f"r{index}") or {}
                result = observation(response.get(f"r{index}"), tree,
                                     (subtree if subtree.get("isPrivate") is False else {}) if subdir else None)
                result.update(uuid=uuid, registry=registry, version=version, tree=tree,
                              observed_at=datetime.now(timezone.utc).isoformat())
                partial = path.with_suffix(".partial")
                partial.write_text(json.dumps(result, sort_keys=True) + "\n")
                partial.replace(path)
                print(json.dumps({key: value for key, value in result.items() if key != "rollup"}), flush=True)
            time.sleep(1)


if __name__ == "__main__":
    main()
