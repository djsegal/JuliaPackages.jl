#!/usr/bin/env python3
"""Verify discovered repositories contain Julia package projects."""
import argparse
import csv
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import time
import tomllib
from uuid import UUID
from urllib.error import URLError

from confirm_project_sources import STATIC_INCLUDE, inspect_github
from github_catalog import fetch, github_repo, repositories
from discover import project_identity, public_project_location
from github_project_paths import environment_members

NEGATIVE_RECHECKS = 12
ENVIRONMENT_CHECKS = 4


def candidates(discovery):
    page_limits = {}
    for path in sorted(discovery.glob("github-*.json")):
        if path.name.startswith("github-code-"):
            continue
        partition, _, page = path.stem.rpartition("-")
        if page.isdecimal():
            if partition not in page_limits:
                try:
                    receipt = json.loads((discovery / "coverage" / f"{partition}.json").read_text())
                except FileNotFoundError:
                    receipt = {}
                expected = receipt.get("expected_pages")
                page_limits[partition] = (
                    expected if receipt.get("status") == "pages_observed"
                    and type(expected) is int and expected > 0 else None
                )
            limit = page_limits[partition]
            # Pages from a larger earlier result remain on disk as evidence.
            if limit is not None and int(page) > limit:
                continue
        for repo in json.loads(path.read_text())["items"]:
            name = repo["full_name"]
            description = repo.get("description") or ""
            looks_like_package = name.lower().endswith(".jl") or re.search(r"\bjulia (?:package|library|wrapper)\b", description, re.I)
            if looks_like_package and re.fullmatch(r"[\w.-]+/[\w.-]+", name) and not repo["private"]:
                yield name.lower(), repo.get("pushed_at") or ""



def code_candidates(discovery):
    seen = set()
    def newest(folder):
        return sorted(folder.glob("github-code-*.json"),
                      key=lambda file: (file.stat().st_mtime_ns, file.name), reverse=True)

    for path in newest(discovery) + newest(discovery / "incomplete-project-leads"):
        for item in json.loads(path.read_text())["items"]:
            location = public_project_location(item)
            if location and (identity := project_identity(item)) not in seen:
                seen.add(identity)
                yield location


def verify_modules(observations, blob_cache):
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
        module, project, alternate, readme = map(json.dumps, (f'{revision}:{prefix}src/{result["name"]}.jl',
                                                               f"{revision}:{prefix}Project.toml",
                                                               f"{revision}:{prefix}JuliaProject.toml",
                                                               f"{revision}:{prefix}README.md"))
        lowercase_readme = json.dumps(f"{revision}:{prefix}readme.md")
        titlecase_readme = json.dumps(f"{revision}:{prefix}Readme.md")
        queries.append(f"""r{index}: repository(owner:{owner}, name:{repo}) {{
          isPrivate source: object(expression:{module}) {{ ... on Blob {{ oid text }} }}
          project: object(expression:{project}) {{ ... on Blob {{ oid text }} }}
          alternate: object(expression:{alternate}) {{ ... on Blob {{ oid text }} }}
          readme: object(expression:{readme}) {{ ... on Blob {{ oid text }} }}
          lowercaseReadme: object(expression:{lowercase_readme}) {{ ... on Blob {{ oid text }} }}
          titlecaseReadme: object(expression:{titlecase_readme}) {{ ... on Blob {{ oid text }} }}
        }}""")
    if queries:
        sources = fetch(queries)
        for index, result in enumerate(observations):
            if result["status"] == "verified":
                repo = sources.get(f"r{index}") or {}
                source = repo.get("source") or {}
                project = repo.get("alternate") or repo.get("project") or {}
                readme = repo.get("readme")
                if not readme or readme.get("text") is None:
                    for field, path in (("lowercaseReadme", "readme.md"), ("titlecaseReadme", "Readme.md")):
                        if (fallback := repo.get(field)) and fallback.get("text") is not None:
                            readme = {**fallback, "path": path}
                            break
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
                    if STATIC_INCLUDE.fullmatch((source.get("text") or "").encode()):
                        revision = result["forge"]["defaultBranchRef"]["target"]["oid"]
                        prefix = f'{result["subdir"]}/' if result["subdir"] else ""
                        try:
                            _, proof = inspect_github({**result, "module_oid": source["oid"]}, blob_cache, revision, prefix)
                        except (OSError, ValueError):
                            continue
                        if proof and proof["project_blob"] == project["oid"] and proof["module"].get("static_include"):
                            result.update(status="verified", module_oid=source["oid"], project_blob=project["oid"],
                                          project_declarations=proof)
                            result["forge"]["readme"] = readme
                else:
                    result["module_oid"] = source["oid"]
                    result["project_blob"] = project["oid"]
                    result["forge"]["readme"] = readme


def cache_path(cache, name, subdir):
    location = f"{name}/{subdir}" if subdir else name
    return cache / (hashlib.sha256(location.encode()).hexdigest() + ".json")


def confirmation_queue(locations, cache, pushes, now, retry=True):
    unseen, stale = [], []
    for name, subdir in sorted(locations):
        path = cache_path(cache, name, subdir)
        if not path.exists():
            unseen.append((name, subdir, path, None))
            continue
        if not retry:
            continue
        stamp = path.stat().st_mtime
        age = now - stamp
        observed = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        changed = pushes.get(name, "") > observed
        if age < 86400 or (not changed and age < 7 * 86400):
            continue
        previous = json.loads(path.read_text())
        if previous["status"] != "verified":
            stale.append((not changed, stamp, (name, subdir, path, previous)))
    return unseen, [row for _, _, row in sorted(stale)[:NEGATIVE_RECHECKS]]


def save_result(path, result, previous=None):
    if previous:
        # Keep each prior observation outside the directories the catalog scans.
        history = path.parent / "history"
        history.mkdir(exist_ok=True)
        archived = history / f"{path.stem}-{path.stat().st_mtime_ns}.json"
        if not archived.exists():
            archived.write_bytes(path.read_bytes())
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(result, default=str) + "\n")
    partial.replace(path)


def project_observation(name, subdir, row):
    result = {"candidate": name, "status": "unavailable"}
    if not row or row.get("isPrivate") is not False or not github_repo(row.get("url")):
        return result
    alternate, project = row.pop("alternate"), row.pop("project")
    data = alternate or project
    if not data:
        return {**result, "status": "missing_project"}
    try:
        project = tomllib.loads(data["text"])
    except (TypeError, KeyError, ValueError):
        return {**result, "status": "invalid_project"}
    package_name = project.get("name")
    result.update(repository=row["url"], subdir=subdir or None, project=project, forge=row,
                  project_path="JuliaProject.toml" if alternate else "Project.toml")
    try:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", package_name):
            raise ValueError("Invalid package name")
        uuid = UUID(project.get("uuid"))
        if not uuid.int:
            raise ValueError("Nil UUID")
    except (AttributeError, TypeError, ValueError):
        environment = not subdir and (package_name is None or project.get("uuid") is None)
        return {**result, "status": "root_environment" if environment else "invalid_project"}
    return {**result, "status": "verified", "uuid": str(uuid), "name": package_name, "registrations": []}


def has_paths(project):
    workspace = project.get("workspace")
    sources = project.get("sources")
    return ((isinstance(workspace, dict) and isinstance(workspace.get("projects"), list) and bool(workspace["projects"]))
            or (isinstance(sources, dict) and any(isinstance(source, dict) and "path" in source
                                                   for source in sources.values())))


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
    pushes = {}
    if not args.linked_only:
        for name, pushed in candidates(args.discovery):
            pushes[name] = max(pushes.get(name, ""), pushed)
    names = set() if args.code_paths or args.linked_only else set(pushes)
    if args.legacy:
        with args.legacy.open() as stream:
            names.update(name for row in csv.DictReader(stream) if (name := github_repo(row["github_url"])))
    links_path = args.discovery / "linked-repositories.json"
    if not args.code_paths and links_path.is_file():
        names.update(name for url in json.loads(links_path.read_text()) if (name := github_repo(url)))
    locations = (set(code_candidates(args.discovery)) if args.code_paths
                 else {(name, "") for name in names - set(repositories(args.registry, root_only=True))})
    unseen, stale = confirmation_queue(locations, args.cache, pushes, time.time(), retry=not args.linked_only)
    queue = stale + unseen
    counters = Counter(stale_negatives=len(stale), uncached=len(unseen))
    new_members = set()
    for offset in range(0, len(queue), 25):
        batch = queue[offset:offset + 25]
        queries = []
        for index, (name, subdir, _, _) in enumerate(batch):
            owner, repo = map(json.dumps, name.split("/"))
            prefix = f"HEAD:{subdir}/" if subdir else "HEAD:"
            project, alternate = map(json.dumps, (prefix + "Project.toml", prefix + "JuliaProject.toml"))
            queries.append(f"""r{index}: repository(owner:{owner}, name:{repo}) {{
              isPrivate nameWithOwner url isArchived diskUsage description homepageUrl
              stargazerCount createdAt pushedAt updatedAt licenseInfo {{ spdxId }}
              defaultBranchRef {{ name target {{ oid }} }}
              project: object(expression:{project}) {{ ... on Blob {{ text }} }}
              alternate: object(expression:{alternate}) {{ ... on Blob {{ text }} }}
            }}""")
        results = fetch(queries)
        observations = [project_observation(name, subdir, results.get(f"r{index}"))
                        for index, (name, subdir, _, _) in enumerate(batch)]
        blob_cache = args.cache.parent.parent / "cache/pinned-project-blobs"
        blob_cache.mkdir(parents=True, exist_ok=True)
        verify_modules(observations, blob_cache)
        for (name, subdir, path, previous), result in zip(batch, observations, strict=True):
            # A sibling environment may have verified this entry earlier in the batch.
            if path.exists() and json.loads(path.read_text())["status"] == "verified":
                continue
            if (not args.linked_only and not subdir and result["status"] == "root_environment"
                    and has_paths(result["project"]) and counters["root_environments_checked"] < ENVIRONMENT_CHECKS):
                counters["root_environments_checked"] += 1
                try:
                    members, measured = environment_members(args.cache.parent.parent, result)
                except (OSError, ValueError) as error:
                    counters["environment_read_errors"] += 1
                    print(f"{name}: {type(error).__name__}", flush=True)
                    if isinstance(error, URLError) and getattr(error, "code", None) in (403, 429):
                        raise
                else:
                    counters["public_file_reads"] += measured["public_file_reads"]
                    counters.update({f"path_{key}": count for key, count in measured["outcomes"].items()})
                    member_cache = args.cache.parent / "github-code-projects"
                    member_cache.mkdir(exist_ok=True)
                    for member, proof in members.items():
                        member_path = cache_path(member_cache, name, member)
                        cached = json.loads(member_path.read_text()) if member_path.exists() else None
                        if cached and cached["status"] == "verified":
                            continue
                        save_result(member_path, proof, cached)
                        new_members.add(proof["uuid"])
            if result["status"] != "verified":
                result = {"candidate": name, "subdir": subdir or None, "status": result["status"]}
            counters[result["status"]] += 1
            save_result(path, result, previous)
        time.sleep(1)
    print(json.dumps({**counters, "verified_member_uuids_written": len(new_members)}, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
