#!/usr/bin/env python3
"""Measure package-local review evidence and freeze random and difficult samples."""
import argparse
from collections import Counter, defaultdict
from hashlib import file_digest
import json
from pathlib import Path
import random
from time import perf_counter

from export_labels import declared_labels
from label_queue import evidence_index, packet, rows


def review_group(row):
    labels = row.get("labels") or []
    if row.get("stdlib") or row.get("review"):
        return None
    if row["name"].endswith("_jll"):
        return "jll_packaging" if not labels or all(label["method"] == "registry_structure" for label in labels) else None
    if labels:
        return None
    if row.get("subdir"):
        return "monorepo"
    if not row.get("readme"):
        return "no_readme_pointer"
    return "registered_root" if row["registrations"] else "unregistered_root"


def route(evidence):
    if not evidence["text"]:
        return "unavailable"
    if evidence["tree"]:
        return "release_tree"
    if evidence["path"]:
        return "package_local_fallback"
    return "pinned_forge_readme"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("--protected", type=Path, required=True)
    args = parser.parse_args()
    args.work.mkdir(exist_ok=True, parents=True)
    with args.catalog.open("rb") as stream:
        snapshot = file_digest(stream, "sha256").hexdigest()
    excluded = {entry["uuid"] for entry in json.loads(args.protected.read_text())["rows"]}
    eligibility = {row["uuid"]: group for row in rows(args.catalog) if (group := review_group(row))}
    rng = random.Random(1377_20261210)
    path = args.work / "cohort.json"
    if not path.exists():
        random_ids = rng.sample(sorted(eligibility.keys() - excluded), 12)
        difficult = {}
        for group in ("jll_packaging", "monorepo", "no_readme_pointer", "unregistered_root"):
            eligible = sorted(uuid for uuid, kind in eligibility.items()
                              if kind == group and uuid not in excluded and uuid not in random_ids)
            difficult[group] = rng.sample(eligible, min(5, len(eligible)))
        with path.open("x") as stream:
            json.dump({"catalog_sha256": snapshot, "random": random_ids, "difficult": difficult}, stream, indent=2)
            stream.write("\n")
    cohort = json.loads(path.read_text())
    if cohort["catalog_sha256"] != snapshot:
        raise ValueError("The frozen cohort requires its original catalog input")
    sample = set(cohort["random"]) | {uuid for group in cohort["difficult"].values() for uuid in group}
    assert not sample & excluded

    started = perf_counter()
    raw = args.root / "raw"
    index, releases = evidence_index(raw)
    cache_seconds = perf_counter() - started
    started = perf_counter()
    coverage = defaultdict(Counter)
    with (args.work / "packets.jsonl").open("w") as packets, (args.work / "proposals.jsonl").open("w") as proposals:
        for record in rows(args.catalog):
            uuid = record["uuid"]
            if uuid in excluded or uuid not in eligibility:
                continue
            group = eligibility[uuid]
            counts = coverage[group]
            counts["eligible"] += 1
            evidence = packet(record, index, releases, raw)
            source = route(evidence)
            counts[source] += 1
            if evidence["forge_description"] and not record.get("subdir"):
                counts["package_root_description"] += 1
                counts["description_without_verified_text"] += source == "unavailable"
            if uuid in sample:
                packet_row = dict(evidence, cohort=group, evidence_route=source)
                packets.write(json.dumps(packet_row, ensure_ascii=False) + "\n")
            claims = []
            if source in {"release_tree", "pinned_forge_readme"} and group != "jll_packaging":
                claims = declared_labels({**evidence, "oid": evidence["revision"]})
            counts["proposal_pairs"] += len(claims)
            counts["abstained"] += not claims
            if claims:
                proposals.write(json.dumps({"uuid": uuid, "labels": claims}, ensure_ascii=False) + "\n")
    print(json.dumps({"catalog_sha256": snapshot, "cache_index_seconds": round(cache_seconds, 2),
                      "packet_scan_seconds": round(perf_counter() - started, 2), "cached_blobs": len(index),
                      "protected_holdout": len(excluded), "coverage": coverage}, indent=2))


if __name__ == "__main__":
    main()
