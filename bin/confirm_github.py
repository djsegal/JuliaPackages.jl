#!/usr/bin/env python3
"""Verify discovered repositories contain Julia package projects."""
import argparse
import csv
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import time
import tomllib
from uuid import UUID

from github_catalog import fetch, github_repo, repositories
from discover import project_identity


def candidates(discovery):
    for path in sorted(discovery.glob("github-*.json")):
        if path.name.startswith("github-code-"):
            continue
        for repo in json.loads(path.read_text())["items"]:
            name = repo["full_name"]
            description = repo.get("description") or ""
            looks_like_package = name.lower().endswith(".jl") or re.search(r"\bjulia (?:package|library|wrapper)\b", description, re.I)
            if looks_like_package and re.fullmatch(r"[\w.-]+/[\w.-]+", name) and not repo["private"]:
                yield name.lower()



def code_candidates(discovery):
    seen = set()
    for path in sorted(discovery.glob("github-code-*.json"), key=lambda file: (file.stat().st_mtime_ns, file.name), reverse=True):
        for item in json.loads(path.read_text())["items"]:
            project = PurePosixPath(item["path"])
            repo = item["repository"]
            identity = project_identity(item)
            if (not project.is_absolute() and ".." not in project.parts
                    and project.name in {"Project.toml", "JuliaProject.toml"}
                    and repo.get("private") is False
                    and identity and identity not in seen and re.fullmatch(r"[\w.-]+/[\w.-]+", repo["full_name"])):
                seen.add(identity)
                yield repo["full_name"].lower(), "" if project.parent == PurePosixPath(".") else str(project.parent)


def verify_modules(observations):
    queries = []
    for index, result in enumerate(observations):
        if result["status"] != "verified":
            continue
        owner, repo = map(json.dumps, result["candidate"].split("/"))
        prefix = f'{result["subdir"]}/' if result["subdir"] else ""
        revision = (result["forge"].get("defaultBranchRef") or {}).get("target", {}).get("oid")
        if not revision:
            result["status"] = "missing_module"
            continue
        module, project, alternate = map(json.dumps, (f'{revision}:{prefix}src/{result["name"]}.jl',
                                                        f"{revision}:{prefix}Project.toml", f"{revision}:{prefix}JuliaProject.toml"))
        queries.append(f"""r{index}: repository(owner:{owner}, name:{repo}) {{
          isPrivate source: object(expression:{module}) {{ ... on Blob {{ oid text }} }}
          project: object(expression:{project}) {{ ... on Blob {{ oid text }} }}
          alternate: object(expression:{alternate}) {{ ... on Blob {{ oid text }} }}
        }}""")
    if queries:
        sources = fetch(queries)
        for index, result in enumerate(observations):
            if result["status"] == "verified":
                repo = sources.get(f"r{index}") or {}
                source = repo.get("source") or {}
                project = repo.get("alternate") or repo.get("project") or {}
                if repo.get("isPrivate") is not False or not source.get("oid"):
                    result["status"] = "missing_module"
                    continue
                try:
                    same = tomllib.loads(project.get("text") or "") == result["project"]
                except ValueError:
                    same = False
                if not same:
                    result["status"] = "project_changed_during_confirmation"
                elif not re.search(r"^\s*(?:baremodule|module)\s+" + re.escape(result["name"]) + r"\b", source.get("text") or "", re.M):
                    result["status"] = "module_declaration_mismatch"
                else:
                    result["module_oid"] = source["oid"]
                    result["project_blob"] = project["oid"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("discovery", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--legacy", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--code-paths", action="store_true", help="Verify package-local projects and module source from code search")
    mode.add_argument("--linked-only", action="store_true", help="Verify GitHub candidates from publication links")
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    names = set() if args.code_paths or args.linked_only else set(candidates(args.discovery))
    if args.legacy:
        with args.legacy.open() as stream:
            names.update(name for row in csv.DictReader(stream) if (name := github_repo(row["github_url"])))
    links_path = args.discovery / "linked-repositories.json"
    if not args.code_paths and links_path.is_file():
        names.update(name for url in json.loads(links_path.read_text()) if (name := github_repo(url)))
    locations = (set(code_candidates(args.discovery)) if args.code_paths
                 else {(name, "") for name in names - set(repositories(args.registry))})
    uncached = []
    for name, subdir in sorted(locations):
        location = f"{name}/{subdir}" if subdir else name
        cache_path = args.cache / (hashlib.sha256(location.encode()).hexdigest() + ".json")
        if not cache_path.exists():
            uncached.append((name, subdir, cache_path))
    for offset in range(0, len(uncached), 25):
        batch = uncached[offset:offset + 25]
        queries = []
        for index, (name, subdir, _) in enumerate(batch):
            owner, repo = map(json.dumps, name.split("/"))
            prefix = f"HEAD:{subdir}/" if subdir else "HEAD:"
            project, alternate, readme = map(json.dumps, (prefix + "Project.toml", prefix + "JuliaProject.toml", prefix + "README.md"))
            queries.append(f"""r{index}: repository(owner:{owner}, name:{repo}) {{
              isPrivate nameWithOwner url isArchived diskUsage description homepageUrl
              stargazerCount createdAt pushedAt updatedAt licenseInfo {{ spdxId }}
              defaultBranchRef {{ name target {{ oid }} }}
              project: object(expression:{project}) {{ ... on Blob {{ text }} }}
              alternate: object(expression:{alternate}) {{ ... on Blob {{ text }} }}
              readme: object(expression:{readme}) {{ ... on Blob {{ oid text }} }}
            }}""")
        results = fetch(queries)
        observations = []
        for index, (name, subdir, _) in enumerate(batch):
            row = results.get(f"r{index}")
            result = {"candidate": name, "status": "unavailable"}
            if row and row["isPrivate"] is False and github_repo(row["url"]):
                project = row.pop("alternate") or row["project"]
                row.pop("project")
                result["status"] = "missing_project"
                if project:
                    try:
                        data = tomllib.loads(project["text"])
                        package_name = data["name"]
                        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", package_name):
                            raise ValueError("invalid package name")
                        uuid = UUID(data["uuid"])
                        if not uuid.int:
                            raise ValueError("the nil UUID is not a package identity")
                        result.update(status="verified", uuid=str(uuid),
                                      name=package_name, repository=row["url"], subdir=subdir or None,
                                      registrations=[], project=data, forge=row)
                    except (TypeError, KeyError, ValueError):
                        result["status"] = "invalid_project"
            observations.append(result)
        if args.code_paths or args.linked_only:
            verify_modules(observations)
        for (_, _, path), result in zip(batch, observations, strict=True):
            partial = path.with_suffix(".partial")
            partial.write_text(json.dumps(result, default=str) + "\n")
            partial.replace(path)
        time.sleep(1)


if __name__ == "__main__":
    main()
