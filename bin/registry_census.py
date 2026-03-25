#!/usr/bin/env python3
"""Read pinned Pkg registry archives without unpacking or executing their contents."""

import argparse
from collections import Counter, defaultdict
from hashlib import file_digest, sha1
from ipaddress import ip_address
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile
import tomllib
from urllib.parse import quote, urlsplit
from uuid import UUID


REGISTRY_FILES = {
    "Registry.toml", "Package.toml", "Versions.toml", "Deps.toml", "Compat.toml",
    "WeakDeps.toml", "WeakCompat.toml",
}
AUTHORITY_INPUT = Path(__file__).resolve().parents[1] / "data/registry-authority.json"
REGISTRY_ORIGIN_REVIEWS = AUTHORITY_INPUT.with_name("registry-origin-reviews.jsonl")


def reviewed_origins():
    return {(row["uuid"], row["registry"]): row for row in map(json.loads, REGISTRY_ORIGIN_REVIEWS.read_text().splitlines())}


def verified_public_origin(registration, reviews):
    row = reviews.get((registration["uuid"], registration["registry"]["uuid"]))
    if not row:
        return None
    if (row["name"], row["source_package_blob"], row["subdir"]) != (
            registration["name"], registration.get("legacy_origin_blob"), registration["subdir"]):
        return None
    if row["module_status"] == "verified" and (public_url(row["repository"]) or "").startswith("https://"):
        return {**row, "scope": "verified_public_head_project_and_module",
                "registry_archive_sha256": registration["registry"]["sha256"]}


def registry_repository(registration, reviews):
    if registration.get("legacy_origin_blob") and (proof := verified_public_origin(registration, reviews)):
        return proof["repository"]
    return registration["repository"]


def fixture_registries():
    return set(json.loads(AUTHORITY_INPUT.read_text())["proved_fixture_registry_uuids"])


def apply_registry_authority(package, excluded):
    claims = package["registrations"]
    historical = [claim for claim in claims if claim["registry"]["uuid"] in excluded]
    if not historical:
        return package
    active = [claim for claim in claims if claim["registry"]["uuid"] not in excluded]
    if active:
        package.update({key: active[0][key] for key in ("name", "repository", "subdir")})
    package["registrations"] = active
    package["historical_registrations"] = historical
    return package


def git_blob(data):
    return sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def read_registry(archive, *, strict=False):
    tables = defaultdict(dict)
    package_blobs = {}
    with tarfile.open(archive, "r|*") as source:
        for member in source:
            path = PurePosixPath(member.name)
            if member.isfile() and path.name in REGISTRY_FILES:
                parent = "/".join(path.parts[1:-1])
                if strict and (path.is_absolute() or ".." in path.parts or path.stem in tables[parent]):
                    raise ValueError(f"{archive.name}: unsafe or duplicate registry table")
                data = source.extractfile(member).read()
                tables[parent][path.stem] = tomllib.loads(data.decode())
                if path.name == "Package.toml":
                    package_blobs[parent] = git_blob(data)
    registry = tables[""]["Registry"]
    if not isinstance(registry["name"], str):
        raise ValueError(f"{archive.name}: invalid registry name")
    UUID(registry["uuid"])
    with archive.open("rb") as source:
        provenance = {
            "name": registry["name"], "uuid": registry["uuid"], "url": public_url(registry.get("repo")),
            "archive": archive.name, "sha256": file_digest(source, "sha256").hexdigest(),
        }
    packages_by_name = defaultdict(list)
    for uuid, entry in registry.get("packages", {}).items():
        packages_by_name[entry["name"]].append(uuid)
    for uuid, entry in sorted(registry.get("packages", {}).items()):
        uuid = str(UUID(uuid))
        tables_for_package = tables[entry["path"]].copy()
        package = tables_for_package.pop("Package")
        if package["uuid"] != uuid or package["name"] != entry["name"]:
            raise ValueError(f"{archive.name}: inconsistent package {uuid}")
        repository = public_url(package.get("repo"))
        versions = tables_for_package.get("Versions", {})
        if strict and (not versions or any(not re.fullmatch(r"[a-f0-9]{40}", value.get("git-tree-sha1", ""))
                                          for value in versions.values())):
            raise ValueError(f"{archive.name}: missing or malformed versions for {uuid}")
        extra = {}
        if package.get("repo") and not (repository or "").startswith("https://"):
            extra["legacy_origin_blob"] = package_blobs[entry["path"]]
        metadata = package.get("metadata")
        deprecated = metadata.get("deprecated") if isinstance(metadata, dict) else None
        if isinstance(deprecated, dict):
            path = f'{entry["path"]}/Package.toml'
            observation = {key: deprecated[key] for key in ("reason", "alternative")
                           if isinstance(deprecated.get(key), str)}
            observation.update(path=path, blob=package_blobs[entry["path"]])
            replacement = observation.get("alternative")
            matches = packages_by_name.get(replacement, [])
            if len(matches) == 1 and matches[0] != uuid:
                observation["replacement"] = {"uuid": matches[0], "name": replacement}
            pin = re.fullmatch(r"([A-Za-z0-9_.-]+)--([A-Za-z0-9_.-]+)-([a-f0-9]{40})\.tar\.gz", archive.name)
            if pin:
                owner, repo, commit = pin.groups()
                origin = (provenance["url"] or "").removesuffix(".git")
                if origin == "https://gitlab.gwdg.de/eDLS/edls-public-registry":
                    observation["source"] = f"{origin}/-/blob/{commit}/{quote(path, safe='/')}"
                else:
                    observation["source"] = f"https://github.com/{owner}/{repo}/blob/{commit}/{quote(path, safe='/')}"
            extra["deprecation"] = observation
        yield {
            "uuid": uuid, "name": package["name"], "repository": repository,
            "subdir": package.get("subdir"), "registry": provenance,
            "versions": versions,
            "dependencies": tables_for_package.get("Deps", {}),
            "compat": tables_for_package.get("Compat", {}),
            "weak_dependencies": tables_for_package.get("WeakDeps", {}),
            "weak_compat": tables_for_package.get("WeakCompat", {}),
            **extra,
        }


def public_url(url):
    parsed = urlsplit(url or "")
    hostname = parsed.hostname
    if parsed.scheme not in {"https", "http", "git"} or not hostname or parsed.username or parsed.query or parsed.fragment:
        return None
    try:
        if not ip_address(hostname).is_global:
            return None
    except ValueError:
        if "." not in hostname or hostname.endswith((".local", ".internal", ".localhost")):
            return None
    return url


def host(repository):
    return urlsplit(repository or "").hostname or "unknown"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--production", action="store_true", help="Separate proved fixture authorities from resolver inputs.")
    parser.add_argument("archives", type=Path, nargs="+")
    args = parser.parse_args()
    packages = {}
    counts = defaultdict(Counter)
    seen_registries = set()
    for archive in args.archives:
        try:
            rows = list(read_registry(archive))
        except (KeyError, TypeError, ValueError, tarfile.TarError) as error:
            print(f"Skipped {archive.name}: {error}", file=sys.stderr)
            continue
        if not rows:
            continue
        registry_uuid = rows[0]["registry"]["uuid"]
        if registry_uuid in seen_registries:
            print(f"Skipped duplicate registry identity: {archive.name}", file=sys.stderr)
            continue
        seen_registries.add(registry_uuid)
        for row in rows:
            registry = row.pop("registry")
            counts[registry["name"]][host(row["repository"])] += 1
            if row["uuid"] not in packages:
                packages[row["uuid"]] = {
                    "uuid": row["uuid"], "name": row["name"], "repository": row["repository"],
                    "subdir": row["subdir"], "registrations": [],
                }
            packages[row["uuid"]]["registrations"].append({"registry": registry, **row})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    partial = args.output.with_suffix(".partial")
    with partial.open("w", encoding="utf-8") as output:
        excluded = fixture_registries() if args.production else set()
        for row in packages.values():
            output.write(json.dumps(apply_registry_authority(row, excluded), separators=(",", ":"), ensure_ascii=False) + "\n")
    partial.replace(args.output)
    print(json.dumps({"packages": len(packages), "registries": counts}, sort_keys=True))


if __name__ == "__main__":
    main()
