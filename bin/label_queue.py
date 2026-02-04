#!/usr/bin/env python3
"""Prepare UUID review packets from a pinned catalog and cached package-local evidence."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import unquote

from compose_catalog import GENERAL, RELEASE_PURPOSE_INPUT, by_uuid, matches_release, source_key
from recover_release_trees import COMPRESSED_LIMIT, archive_path, git_object, open_archive


def rows(path):
    with path.open() as stream:
        yield from map(json.loads, stream)


def evidence_index(raw, release_only=False):
    index = {}
    releases = {}
    folders = ("release-readmes",) if release_only else ("github-projects", "github-code-projects", "github-readmes",
                                                        "label-evidence", "release-readmes")
    for folder in folders:
        for path in sorted((raw / folder).glob("*.json")):
            row = json.loads(path.read_text())
            if folder in {"github-projects", "github-code-projects"}:
                row = (row.get("forge") or {}).get("readme") or {}
            elif folder == "label-evidence":
                row = row.get("evidence") or {}
            text = row.get("text")
            if text:
                blob = git_object(b"blob", text.encode()).hex()
                if blob == (row.get("oid") or row.get("git_blob")):
                    index[blob] = text
                    if folder == "release-readmes":
                        releases[row["uuid"], row["registry"], row["tree"]] = row
    return index, releases


def packet(row, index, releases, raw):
    readme = row.get("readme") or {}
    version = row.get("latest_version")
    for registration in row.get("registrations", []):
        release = registration.get("versions", {}).get(version, {})
        key = (row["uuid"], registration["registry"]["uuid"], release.get("git-tree-sha1"))
        if not release.get("yanked") and key in releases:
            readme = releases[key]
            break
    blob = readme.get("oid")
    text = index.get(blob)
    if not text:
        cached = raw / "label-evidence" / f'{row["uuid"]}.json'
        if cached.is_file():
            candidate = json.loads(cached.read_text()).get("evidence") or {}
            source = candidate.get("source", "")
            subdir = row.get("subdir")
            revision = ((row.get("forge") or {}).get("defaultBranchRef") or {}).get("target", {}).get("oid")
            origin, _, path = unquote(source).partition(f"/blob/{revision}/")
            correct_path = path.startswith(f"{subdir}/") if subdir else bool(path)
            matches_forge = revision and source_key(origin) == source_key(row.get("repository")) and correct_path
            matches_archive = candidate.get("source_kind") == "release_tree" and matches_release(row, candidate)
            if matches_forge or matches_archive:
                blob = candidate.get("git_blob")
                text = index.get(blob)
                readme = {**candidate, "path": candidate.get("path") or path}
    return {
        "uuid": row["uuid"], "name": row["name"], "repository": row.get("repository"), "subdir": row.get("subdir"),
        "version": row.get("latest_version"), "prior_labels": row.get("labels", []),
        "source": readme.get("source") if text else None, "revision": blob if text else None,
        "path": readme.get("path"), "source_kind": readme.get("source_kind"),
        "tree": readme.get("tree"), "registry": readme.get("registry"),
        "forge_description": (row.get("forge") or {}).get("description") if not row.get("subdir") else None,
        "text": text[:25000] if text else None,
    }


def changed_review(row, evidence):
    claims = row.get("labels") or []
    readme = evidence.get("source") or ""
    if not readme or not evidence.get("text"):
        return False
    revision = evidence.get("revision")
    tree = evidence.get("tree")
    for claim in claims:
        old_source = claim.get("source") or ""
        if tree and claim.get("tree") and claim.get("tree") != tree:
            return True
        if "/blob/" in readme and "/blob/" in old_source and old_source.split("/blob/")[0] == readme.split("/blob/")[0]:
            old_path = old_source.split("/blob/")[1].partition("/")[2]
            new_path = readme.split("/blob/")[1].partition("/")[2]
            if old_path == new_path and claim.get("revision") != revision:
                return True
    return not claims and (row.get("review") or {}).get("state") == "insufficient_evidence"


def release_packets(catalog, eligible, root, limit, changed=False):
    results = []
    matched = 0
    reviewed = by_uuid(RELEASE_PURPOSE_INPUT)
    for row in eligible:
        version = row.get("latest_version")
        registrations = [entry for entry in row["registrations"]
                         if version in entry["versions"] and not entry["versions"][version].get("yanked")]
        selected = next((entry for entry in registrations if entry["registry"]["uuid"] == GENERAL),
                        next(iter(registrations), None))
        if not selected:
            continue
        registry = selected["registry"]["uuid"]
        tree = selected["versions"][version].get("git-tree-sha1")
        if changed and (not reviewed[row["uuid"]] or any(
                (claim["registry"], claim["version"], claim["tree"]) == (registry, version, tree)
                for claim in reviewed[row["uuid"]])):
            continue
        fields = next((item for item in row.get("release_fields", [])
                       if item["registry"] == registry and item["tree"] == tree and item["version"] == version), None)
        observation = next((item for item in row.get("release_observations", [])
                            if item["registry"] == registry and item["tree"] == tree and item["version"] == version
                            and item["status"] == "verified_exact_tree"), None)
        if not (fields and fields.get("project") and observation):
            continue
        matched += 1
        if len(results) >= limit:
            continue
        archive = archive_path(root / "release-trees", tree, observation.get("archive_codec", "gzip"))
        if not archive.is_file() or archive.stat().st_size > COMPRESSED_LIMIT:
            continue
        body = archive.read_bytes()
        if sha256(body).hexdigest() != observation["archive_sha256"]:
            continue
        files = []
        artifacts = fields.get("binary_artifacts", {})
        products = artifacts.get("common_products", [])
        paths = {item["source"]["path"] for item in products}
        paths.update({f'src/{row["name"]}.jl', *(item["path"] for item in fields.get("documentation", []))})
        with open_archive(body) as source:
            for member in source:
                path = member.name.removeprefix("./")
                if not (member.isfile() and 0 < member.size <= 150_000):
                    continue
                if path not in paths and not re.fullmatch(r"README(?:\.(?:md|rst|txt))?", path, re.I):
                    continue
                content = source.extractfile(member).read()
                try:
                    lines = content.decode("utf-8").splitlines()
                except UnicodeError:
                    continue
                files.append({"path": path, "blob": git_object(b"blob", content).hex(),
                              "text": "\n".join(f"{line}: {text}" for line, text in enumerate(lines[:100], 1))})
        results.append({
            "uuid": row["uuid"], "name": row["name"], "version": version, "registry": registry, "tree": tree,
            "source": observation["source"], "archive_sha256": observation["archive_sha256"],
            "prior_labels": row.get("labels", []), "prior_review": row.get("review"),
            **({"previous_release_reviews": reviewed[row["uuid"]]} if changed else {}),
            "project": fields["project"], "products": products, "packaging": artifacts.get("packaging"),
            "platform_source": artifacts.get("platform_source"),
            "declared_platforms": [{key: entry[key] for key in ("platform", "artifact", "selectors") if key in entry}
                                   for entry in artifacts.get("declared_platforms", [])],
            "citations": fields.get("citations", []), "test_entry": fields.get("test_entry"),
            "files": sorted(files, key=lambda item: item["path"]),
        })
    return results, {"eligible": len(eligible), "indexed_exact_release_candidates": matched,
                     "packets": len(results), "catalog_sha256": sha256(catalog.read_bytes()).hexdigest()}


def correction_packets(catalog, corrections, raw, limit):
    pending = [row for row in rows(corrections) if row.get("review_status") == "pending"]
    uuids = {row["uuid"] for row in pending}
    packages = {row["uuid"]: row for row in rows(catalog) if row["uuid"] in uuids}
    index, releases = evidence_index(raw) if packages else ({}, {})
    print(json.dumps({"pending_corrections": len(pending), "matched_uuids": len(packages),
                      "catalog_sha256": sha256(catalog.read_bytes()).hexdigest()}))
    for correction in pending[:limit]:
        package = packages.get(correction["uuid"])
        if not package:
            state = "identity_unavailable"
        elif not package["repository"] or (source_key(package["repository"]), package["subdir"]) != (
                source_key(correction.get("repository")), correction.get("subdir")):
            state = "source_scope_changed"
        else:
            state = "review_required"
        print(json.dumps({"submission": correction, "state": state,
                          "package_evidence": packet(package, index, releases, raw) if package else None},
                         ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--limit", type=int, default=80)
    parser.add_argument("--cohort", type=Path, help="Limit review packets to a frozen whitespace-separated UUID list.")
    parser.add_argument("--exclude", type=Path, help="JSON with lists of frozen holdout UUIDs")
    parser.add_argument("--low-traffic", action="store_true", help="Review least-requested packages first.")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--exact-release", action="store_true", help="Prioritize packages with verified selected-release README packets.")
    source.add_argument("--release-packets", action="store_true",
                        help="Read verified current archive files, project declarations and binary products.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--packaging-only", action="store_true")
    mode.add_argument("--corrections", type=Path, help="Review pending UUID claims exported by Rails corrections:queue.")
    mode.add_argument("--changed-reviewed", action="store_true",
                      help="Review prior judgments when the same README blob or selected release tree changed")
    args = parser.parse_args()
    if args.corrections:
        correction_packets(args.catalog, args.corrections, args.root / "raw", args.limit)
        return
    excluded = set()
    if args.exclude:
        frozen = json.loads(args.exclude.read_text())
        excluded = set(frozen if isinstance(frozen, list) else (uuid for group in frozen.values() for uuid in group))
    cohort = set(args.cohort.read_text().split()) if args.cohort else None
    eligible = []
    for row in rows(args.catalog):
        labels = row.get("labels") or []
        if row["uuid"] in excluded or row.get("stdlib") or (cohort is not None and row["uuid"] not in cohort):
            continue
        if args.changed_reviewed and args.release_packets:
            pass
        elif args.changed_reviewed:
            if not row.get("review") and not any(label["method"] == "package_evidence_review" for label in labels):
                continue
        elif row.get("review"):
            continue
        elif args.packaging_only:
            if not labels or any(label["method"] != "registry_structure" for label in labels):
                continue
        elif labels:
            continue
        eligible.append(row)
    eligible.sort(key=lambda row: (
        (1 if args.low_traffic else -1) * (row.get("downloads") or {}).get("successful_user_requests", 0), row["uuid"],
    ))
    if args.release_packets:
        packets, receipt = release_packets(args.catalog, eligible, args.root, args.limit, changed=args.changed_reviewed)
        print(json.dumps(receipt))
        for evidence in packets:
            print(json.dumps(evidence, ensure_ascii=False))
        return
    raw = args.root / "raw"
    index, releases = evidence_index(raw, release_only=args.exact_release)
    if args.exact_release:
        exact_uuids = {uuid for uuid, _, _ in releases}
        eligible = [row for row in eligible if row["uuid"] in exact_uuids]
        packets = [packet(row, index, releases, raw) for row in eligible]
        packets = [row for row in packets if row["source_kind"] == "release_tree" and row["text"]]
        if args.changed_reviewed:
            packages = {row["uuid"]: row for row in eligible}
            packets = [row for row in packets if changed_review(packages[row["uuid"]], row)]
        count = len(packets)
    elif args.changed_reviewed:
        packets = [evidence for row in eligible if changed_review(row, evidence := packet(row, index, releases, raw))]
        count = len(packets)
    else:
        packets = [packet(row, index, releases, raw) for row in eligible[:args.limit]]
        count = len(eligible)
    print(json.dumps({"eligible": count, "catalog_sha256": sha256(args.catalog.read_bytes()).hexdigest()}))
    for evidence in packets[:args.limit]:
        print(json.dumps(evidence, ensure_ascii=False))


if __name__ == "__main__":
    main()
