#!/usr/bin/env python3
"""Check lane 1391b batch records against the catalog and taxonomy."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import tomllib
from collections import Counter

SHARD = Path(__file__).resolve().parent
DATA = SHARD.parents[1]
ROOT = Path("${JULIAPACKAGES_DATA}")
PACKAGING = ("Developer tools", "Binary artifacts")
CONFIDENCES = {"high", "medium", "low"}
LABEL_FIELDS = {"category", "subcategory", "confidence", "method", "source", "revision", "rationale"}


def rows(path):
    with path.open() as stream:
        yield from map(json.loads, stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=ROOT / "catalog.jsonl")
    parser.add_argument("--exclude", type=Path, default=ROOT / "maintenance/labeling-1377b/sample-ids.json")
    args = parser.parse_args()
    taxonomy = tomllib.loads((DATA / "taxonomy.toml").read_text())["subjects"]
    frozen = json.loads(args.exclude.read_text())
    excluded = set(frozen if isinstance(frozen, list) else (
        uuid for group in frozen.values() for uuid in group
    ))
    existing = {row["uuid"] for row in rows(DATA / "labels.jsonl")
                if any((label["category"], label["subcategory"]) != PACKAGING for label in row["labels"])}
    catalog = {row["uuid"]: row["name"] for row in rows(args.catalog)}
    seen = set()
    counts = Counter()
    confidence = Counter()

    def require(condition, message):
        if not condition:
            raise SystemExit(f"{path.name}:{line_number}: {message}")

    checkout = DATA.parent
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--", str(SHARD.relative_to(checkout))], cwd=checkout, text=True
    ).split("\0")
    batches = set(SHARD.glob("batch-*.jsonl"))
    batches.update(checkout / name for name in tracked if Path(name).match("batch-*.jsonl"))
    for path in sorted(batches):
        if not path.is_file() or path.stat().st_size == 0:
            raise SystemExit(f"{path.name}: batch is missing or empty")
        for line_number, row in enumerate(rows(path), 1):
            require(isinstance(row, dict), "expected an object")
            uuid = row.get("uuid", "")
            require(isinstance(uuid, str) and re.fullmatch(r"[89a-f][0-9a-f]{7}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", uuid),
                    "invalid lane b UUID")
            require(uuid in catalog and row.get("name") == catalog[uuid], "catalog identity mismatch")
            require(uuid not in excluded and uuid not in existing, "UUID is held out or has a prior topical label")
            require(uuid not in seen, "duplicate batch UUID")
            seen.add(uuid)
            labels = row.get("labels")
            review = row.get("review", {})
            require(isinstance(labels, list) and isinstance(review, dict), "invalid labels or review")
            state = review.get("state")
            require(state in {None, "metadata_only", "insufficient_evidence", "pending_taxonomy"}, "unknown review state")
            if state in {"insufficient_evidence", "pending_taxonomy"}:
                require(not labels and bool(review.get("attempts") if state == "insufficient_evidence"
                                            else review.get("rationale")), "incomplete empty-label disposition")
            else:
                require(bool(labels), "missing labels or disposition")
            pairs = set()
            for label in labels:
                require(isinstance(label, dict) and LABEL_FIELDS <= label.keys()
                        and all(isinstance(label[key], str) and label[key].strip() for key in LABEL_FIELDS),
                        "incomplete label")
                pair = label["category"], label["subcategory"]
                require(pair[1] in taxonomy.get(pair[0], ()) and pair not in pairs, "invalid or duplicate pair")
                pairs.add(pair)
                level = label["confidence"]
                require(level in CONFIDENCES, "invalid confidence")
                require((label["method"] == "metadata_only" and level == "low") if state == "metadata_only"
                        else label["method"] == "package_evidence_review", "invalid review method or confidence")
                confidence[level] += 1
            require(not labels or bool(pairs - {PACKAGING}), "packaging alone is not a topical review")
            counts[state or "labeled"] += 1
    print(json.dumps({"records": len(seen), "states": counts, "confidence": confidence}, sort_keys=True))


if __name__ == "__main__":
    main()
