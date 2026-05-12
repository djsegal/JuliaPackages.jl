#!/usr/bin/env python3
"""Validate the ordered shard 8-f batches and their progress receipt."""

import argparse
from collections import Counter
from hashlib import file_digest
import json
from pathlib import Path
import re
import tomllib
from uuid import UUID

LANE = Path(__file__).resolve().parent
DATA = LANE.parents[1]
SANDIA = Path("${JULIAPACKAGES_DATA}")
LABEL_FIELDS = {"category", "subcategory", "confidence", "method", "source", "revision", "rationale"}
CONFIDENCES = {"high", "medium", "low"}
SOURCE_LINE = re.compile(r"#L[1-9]\d*(?:-L[1-9]\d*)?$")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_text())


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def scope(catalog, downloads, holdouts):
    frozen = read_json(holdouts)
    excluded = set(frozen if isinstance(frozen, list) else (
        uuid for group in frozen.values() for uuid in group
    ))
    requests = read_json(downloads)["counts"]
    inventory = []
    excluded_here = []
    with catalog.open() as stream:
        for line in stream:
            row = json.loads(line)
            uuid = row["uuid"]
            if uuid[0] in "89abcdef":
                if uuid in excluded:
                    excluded_here.append(uuid)
                else:
                    inventory.append([uuid, row["name"]])
    inventory.sort(key=lambda pair: (-requests.get(pair[0], 0), pair[1].casefold(), pair[0]))
    require(len({uuid for uuid, _ in inventory}) == len(inventory), "duplicate catalog UUID")
    return dict(catalog_sha256=digest(catalog), downloads_sha256=digest(downloads),
                holdouts_sha256=digest(holdouts), excluded=sorted(excluded_here), ordered=inventory)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_record(row, taxonomy):
    uuid = row["uuid"]
    require(str(UUID(uuid)) == uuid and uuid[0] in "89abcdef", "invalid shard UUID")
    labels = row.get("labels")
    require(isinstance(labels, list), "invalid labels")
    if not labels:
        review = row.get("review")
        require(isinstance(review, dict), "missing hold")
        state = review.get("state")
        if state == "insufficient_evidence":
            require(isinstance(review.get("attempts"), dict) and bool(review["attempts"]), "missing evidence attempts")
        elif state == "judge_failed":
            require(all(nonempty(review.get(field)) for field in ("initial_error", "retry_error")),
                    "failed judgment lacks both parse errors")
        else:
            require(state == "pending_taxonomy", "invalid hold state")
            require(all(nonempty(review.get(field)) for field in ("source", "revision", "rationale"))
                    and SOURCE_LINE.search(review["source"]), "taxonomy hold lacks a cited rationale")
        return state
    require("review" not in row, "labeled record has a hold")
    pairs = set()
    nonhigh = Counter()
    for label in labels:
        require(isinstance(label, dict) and all(nonempty(label.get(field)) for field in LABEL_FIELDS), "incomplete label")
        pair = label["category"], label["subcategory"]
        require(pair[1] in taxonomy.get(pair[0], ()) and pair[1] != "Binary artifacts" and pair not in pairs,
                "invalid or duplicate topical pair")
        pairs.add(pair)
        level = label["confidence"]
        require(level in CONFIDENCES and label["method"] == "astra_evidence_review"
                and SOURCE_LINE.search(label["source"]), "invalid label confidence, method, or citation")
        if level != "high":
            nonhigh[pair[0]] += 1
    subjects = Counter(subject for subject, _ in pairs)
    require(all(subjects[subject] == 1 for subject in nonhigh), "extra sibling lacks high confidence")
    return "labeled"


def validate(plan, batches=None):
    taxonomy = tomllib.loads((DATA / "taxonomy.toml").read_text())["subjects"]
    ordered = plan["ordered"]
    paths = sorted(LANE.glob("batch-*.jsonl")) if batches is None else batches
    states, confidence = Counter(), Counter()
    for number, path in enumerate(paths, 1):
        expected = ordered[(number - 1) * 50:number * 50]
        require(path.name == f"batch-{number:03}.jsonl" and bool(expected), f"unexpected batch {path.name}")
        records = [json.loads(line) for line in path.read_text().splitlines()]
        require([[row["uuid"], row["name"]] for row in records] == expected, f"wrong cohort in {path.name}")
        for line, row in enumerate(records, 1):
            try:
                states[validate_record(row, taxonomy)] += 1
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"{path.name}:{line}: {error}") from error
            confidence.update(label["confidence"] for label in row["labels"])
    processed = sum(states.values())
    receipt = dict(catalog_sha256=plan["catalog_sha256"], downloads_sha256=plan["downloads_sha256"],
                holdouts_sha256=plan["holdouts_sha256"], catalog_shard=len(ordered) + len(plan["excluded"]),
                holdouts=len(plan["excluded"]), batches=len(paths), processed=processed,
                pending=len(ordered) - processed, done=states["labeled"], insufficient=states["insufficient_evidence"],
                pending_taxonomy=states["pending_taxonomy"], confidence=dict(sorted(confidence.items())))
    if states["judge_failed"]:
        receipt["judge_failed"] = states["judge_failed"]
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=SANDIA / "catalog.jsonl")
    parser.add_argument("--downloads", type=Path, default=SANDIA / "downloads.json")
    parser.add_argument("--holdouts", type=Path, default=SANDIA / "maintenance/labeling-1377b/sample-ids.json")
    parser.add_argument("--complete", action="store_true")
    args = parser.parse_args()
    plan = scope(args.catalog, args.downloads, args.holdouts)
    expected = validate(plan)
    require(expected == read_json(LANE / "progress.json"), "progress receipt does not match the batches")
    if args.complete:
        require(expected["pending"] == 0, "shard still has pending UUIDs")
        require(len(list(LANE.glob("gold-*.json"))) == expected["processed"] // 5000, "missing periodic gold receipt")
    print(json.dumps(expected, sort_keys=True))


if __name__ == "__main__":
    main()
