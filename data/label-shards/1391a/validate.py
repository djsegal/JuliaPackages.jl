#!/usr/bin/env python3
"""Validate all lane A label batches against the catalog and taxonomy."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import tomllib
from uuid import UUID


LANE = Path(__file__).resolve().parent
ROOT = Path("${JULIAPACKAGES_DATA}")
CONFIDENCES = {"high", "medium", "low"}


def rows(path):
    with path.open() as stream:
        yield from map(json.loads, stream)


def validate(catalog, taxonomy, excluded):
    names = {row["uuid"]: row["name"] for row in rows(catalog)}
    seen = set()
    counts = Counter()
    for batch in sorted(LANE.glob("batch-*.jsonl")):
        for line, row in enumerate(rows(batch), 1):
            def require(condition, message):
                if not condition:
                    raise ValueError(f"{batch.name}:{line}: {message}")

            uuid = row.get("uuid", "")
            require(isinstance(uuid, str) and uuid in names and uuid[0] in "01234567"
                    and str(UUID(uuid)) == uuid, "expected a canonical lane A catalog UUID")
            require(uuid not in excluded, "frozen holdout")
            require(uuid not in seen, "duplicate UUID")
            require(row.get("name") == names[uuid], "catalog name mismatch")
            seen.add(uuid)
            labels = row.get("labels")
            require(isinstance(labels, list), "expected a labels array")
            review = row.get("review", {})
            require(isinstance(review, dict), "expected a review object")
            state = review.get("state")
            if not labels:
                require(state in {"insufficient_evidence", "pending_taxonomy", "judge_failed"}, "missing disposition")
                if state == "insufficient_evidence":
                    require(isinstance(review.get("attempts"), dict) and review["attempts"],
                            "missing evidence attempts")
                elif state == "judge_failed":
                    require(review.get("attempts") == 2 and isinstance(review.get("error"), str)
                            and review["error"].strip(), "missing judge failure details")
                else:
                    require(all(isinstance(review.get(key), str) and review[key].strip()
                                for key in ("source", "revision", "rationale")),
                            "missing taxonomy gap evidence")
                counts[state] += 1
                continue
            require(state in {None, "reviewed", "metadata_only"}, "invalid labeled disposition")
            pairs = set()
            for label in labels:
                require(isinstance(label, dict) and all(isinstance(label.get(key), str) and label[key].strip()
                        for key in ("category", "subcategory", "confidence", "method", "source", "revision", "rationale")),
                        "missing label fields")
                pair = label["category"], label["subcategory"]
                confidence = label["confidence"]
                method = label["method"]
                require(pair[1] in taxonomy.get(pair[0], []) and pair[1] != "Binary artifacts",
                        "invalid topical pair")
                require(pair not in pairs, "duplicate topical pair")
                require(confidence in CONFIDENCES, "invalid confidence")
                require(method in {"package_evidence_review", "astra_evidence_review", "metadata_only"}, "invalid review method")
                if method == "metadata_only":
                    require(confidence == "low" and state == "metadata_only" and review.get("attempts"),
                            "metadata-only label needs low confidence and recorded attempts")
                else:
                    require(state != "metadata_only" and re.search(r"#L\d+(?:-L\d+)?$", label["source"]),
                            "reviewed label needs a line locator")
                pairs.add(pair)
                counts[confidence] += 1
            counts["labeled"] += 1
    counts["done"] = len(seen)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    frozen = json.loads((args.root / "maintenance/labeling-1377b/sample-ids.json").read_text())
    excluded = set(frozen if isinstance(frozen, list) else (uuid for group in frozen.values() for uuid in group))
    with (LANE.parent.parent / "taxonomy.toml").open("rb") as stream:
        taxonomy = tomllib.load(stream)["subjects"]
    counts = validate(args.root / "catalog.jsonl", taxonomy, excluded)
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
