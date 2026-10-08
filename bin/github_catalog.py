#!/usr/bin/env python3
"""Cache authenticated metadata for public GitHub repositories in a registry census."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from registry_census import registry_repository, reviewed_origins


def github_repo(url):
    parsed = urlsplit(url or "")
    name = parsed.path.strip("/").removesuffix(".git")
    if parsed.hostname == "github.com" and re.fullmatch(r"[\w.-]+/[\w.-]+", name):
        return name.lower()


def repositories(census, *, root_only=False):
    reviews = reviewed_origins()
    with census.open() as source:
        for line in source:
            package = json.loads(line)
            for registration in package["registrations"]:
                if root_only and registration.get("subdir"):
                    continue
                name = github_repo(registry_repository(registration, reviews))
                if name:
                    yield name


def matching_metadata(name, row):
    return (row and row.get("isPrivate") is False and not row.get("mirror_size_observation")
            and github_repo(row.get("url")) == name and row.get("nameWithOwner", "").lower() == name)


def fetch(queries):
    command = ["gh", "api", "graphql", "-f", "query={" + " ".join(queries) + "}"]
    for attempt in range(3):
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=90)
            transient = bool(re.search(r"HTTP 50[234]", result.stderr))
            if not transient and not result.stdout.strip() and "unexpected end of JSON input" in result.stderr:
                # The CLI can exit before it has a GraphQL response. Retry the intact batch.
                time.sleep(2 ** (attempt + 1))
                continue
        except subprocess.TimeoutExpired:
            transient = True
        if not transient:
            break
        if len(queries) > 1:
            midpoint = len(queries) // 2
            time.sleep(2)
            return fetch(queries[:midpoint]) | fetch(queries[midpoint:])
        time.sleep(2 ** (attempt + 1))
    else:
        raise RuntimeError("GitHub GraphQL did not return a response after three attempts")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(result.stderr.strip()) from error
    if not payload.get("data") or any(
        item.get("type") != "NOT_FOUND" for item in payload.get("errors", [])
    ):
        raise RuntimeError(result.stderr.strip() or str(payload.get("errors")))
    return payload["data"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("census", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--changed", type=Path, help="Refresh these known repositories even if cached")
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    observed = set()
    for path in sorted(args.cache.glob("*.json")):
        observed.update(json.loads(path.read_text()))
    known = set(repositories(args.census))
    changed = set(json.loads(args.changed.read_text())) if args.changed else set()
    names = sorted((known - observed) | (known & changed))
    for offset in range(0, len(names), 40):
        batch = names[offset:offset + 40]
        key = hashlib.sha256("\n".join(batch).encode()).hexdigest()
        cache = args.cache / f"registered-{key}.json"
        queries = []
        for index, name in enumerate(batch):
            owner, repo = map(json.dumps, name.split("/"))
            queries.append(f"""r{index}: repository(owner:{owner}, name:{repo}) {{
              nameWithOwner url isPrivate isArchived isFork diskUsage stargazerCount
              forkCount description homepageUrl createdAt pushedAt updatedAt
              licenseInfo {{ spdxId }}
              defaultBranchRef {{ name target {{ oid }} }}
              latestRelease {{ tagName publishedAt url }}
            }}""")
        results = fetch(queries)
        public = {}
        for index, name in enumerate(batch):
            row = results.get(f"r{index}")
            if matching_metadata(name, row):
                public[name] = row
            elif row and row.get("isPrivate") is False and github_repo(row.get("url")) == row.get("nameWithOwner", "").lower():
                public[name] = {"nameWithOwner": row["nameWithOwner"], "diskUsage": row["diskUsage"],
                                "mirror_size_observation": {"repository": row["url"], "scope": "public_origin_redirect"}}
            else:
                public[name] = None
        partial = cache.with_suffix(".partial")
        partial.write_text(json.dumps(public, ensure_ascii=False))
        partial.replace(cache)
        time.sleep(1.0)


if __name__ == "__main__":
    main()
