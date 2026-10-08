#!/usr/bin/env python3
"""List candidate description excerpts from checked, locally cached release READMEs."""

import argparse
import gzip
import json
from pathlib import Path
import re

from catalog_summary import has_catalog_description
from compose_catalog import attributable_release
from publisher_readme_passages import readme_units
from recover_release_trees import git_object


def current_readme(package):
    readme = package.get("readme") or {}
    if (not package["registrations"] or has_catalog_description(package)
            or readme.get("source_kind") != "release_tree" or not attributable_release(package, readme)):
        return None
    if not any(row["status"] == "verified_exact_tree" and
               all(row[key] == readme[key] for key in ("registry", "version", "tree"))
               for row in package.get("release_observations", ())):
        return None
    return readme


def cached_excerpts(root, package, readme):
    filename = f'{package["uuid"]}-{readme["registry"]}-{readme["tree"]}.json'
    for directory in ("reviewed-release-readmes", "release-readmes"):
        path = root / "raw" / directory / filename
        try:
            row = json.loads(path.read_text())
            body = row.get("text") if isinstance(row, dict) else None
            matches = isinstance(body, str) and git_object(b"blob", body.encode()).hex() == readme["oid"]
        except (OSError, ValueError):
            continue
        if matches:
            return [{"lines": [first, last], "excerpt": excerpt} for kind, first, last, excerpt in
                    readme_units(package["name"], readme["path"], body) if kind == "paragraph" and first <= 40][:3]
    return []


def candidates(root, limit):
    snapshot = (root / "catalog.sha256").read_text().split()[0]
    if not re.fullmatch(r"[a-f0-9]{64}", snapshot):
        raise ValueError("Invalid catalog revision")
    pending = []
    with gzip.open(root / "snapshots" / snapshot / "catalog.jsonl.gz", "rt") as stream:
        for package in map(json.loads, stream):
            if readme := current_readme(package):
                requests = (package.get("downloads") or {}).get("successful_user_requests") or 0
                pending.append((requests, package["uuid"], package, readme))
    count = 0
    for requests, uuid, package, readme in sorted(pending, key=lambda row: (-row[0], row[1])):
        excerpts = cached_excerpts(root, package, readme)
        if not excerpts:
            continue
        yield {"catalog_revision": snapshot, "uuid": uuid, "name": package["name"], "successful_user_requests": requests,
               "readme": {key: readme[key] for key in ("registry", "version", "tree", "source", "path", "oid")},
               "excerpts": excerpts}
        count += 1
        if count == limit:
            return


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--limit", type=int, default=40, choices=range(1, 201), metavar="1-200")
    args = parser.parse_args()
    for candidate in candidates(args.root, args.limit):
        print(json.dumps(candidate, ensure_ascii=False))
