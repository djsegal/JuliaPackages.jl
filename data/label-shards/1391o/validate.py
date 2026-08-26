#!/usr/bin/env python3
"""Validate the 1391o replacement records and replay the blind score."""

import argparse
from collections import Counter
import json
from pathlib import Path
from random import Random
import re
import tomllib

LANE = Path(__file__).resolve().parent
SOURCE = re.compile(r"#L[1-9]\d*(?:-L[1-9]\d*)?$")
TAXONOMY = tomllib.loads((LANE.parent.parent / "taxonomy.toml").read_text())["subjects"]


def rows(path):
    with path.open() as stream:
        return list(map(json.loads, stream))


def prior_rows():
    records = {row["uuid"]: row
               for batch in sorted((LANE.parent / "1391n").glob("batch-*.jsonl"))
               for row in rows(batch) if row["review"]["state"] == "no_public_evidence"}
    assert len(records) == 2049
    return records


def pairs(record):
    return {(label["category"], label["subcategory"]) for label in record["labels"]}


def validate_record(row, old):
    assert row["name"] == old["name"], row["uuid"]
    review = row["review"]
    assert review["cause"] == old["review"]["cause"]
    assert review["previous_state"] == "no_public_evidence"
    attempts = review["attempts"]
    assert attempts and all(isinstance(result, dict) for result in attempts.values())
    if review["cause"] == "wrapper_only_jll" or row["name"].endswith("_jll"):
        assert {"yggdrasil_recipe", "upstream_docs"} <= attempts.keys()
    elif review["cause"] == "external_docs":
        assert "docs_site" in attempts
    else:
        assert {"release_tree", "origin_mirrors"} <= attempts.keys()
    assert any(attempts.values())

    labels = row["labels"]
    assert len(pairs(row)) == len(labels)
    for label in labels:
        assert label["subcategory"] != "Binary artifacts"
        assert label["subcategory"] in TAXONOMY[label["category"]]
        assert label["method"] == "package_evidence_review"
        assert label["confidence"] in {"high", "medium", "low"}
        assert SOURCE.search(label["source"])
        assert label["revision"].strip() and label["rationale"].strip()
        if "yggdrasil_recipe" in attempts:
            assert SOURCE.search(label["recipe_source"])
            assert label["source"] != label["recipe_source"]
            assert "JuliaPackaging/Yggdrasil/blob/" in label["recipe_source"]

    state = review["state"]
    if state == "reviewed":
        assert labels
    elif state == "pending_taxonomy":
        assert not labels and SOURCE.search(review["source"])
        assert review["revision"].strip() and review["rationale"].strip()
    else:
        assert state == "no_public_evidence" and not labels


def read_batches():
    prior = prior_rows()
    records = {}
    for number, path in enumerate(sorted(LANE.glob("batch-*.jsonl")), 1):
        assert path.name == f"batch-{number:03}.jsonl", path
        batch = rows(path)
        assert 1 <= len(batch) <= 50, path
        for row in batch:
            uuid = row["uuid"]
            assert uuid in prior and uuid not in records, uuid
            validate_record(row, prior[uuid])
            records[uuid] = row
    return records


def score(production, reference):
    counts = dict.fromkeys(("matched", "extra", "missing", "exact_pair_sets", "exact_subject_sets"), 0)
    for predicted, expected in zip(production, reference, strict=True):
        counts["matched"] += len(predicted & expected)
        counts["extra"] += len(predicted - expected)
        counts["missing"] += len(expected - predicted)
        counts["exact_pair_sets"] += predicted == expected
        counts["exact_subject_sets"] += {a[0] for a in predicted} == {b[0] for b in expected}
    matched, extra, missing = (counts[k] for k in ("matched", "extra", "missing"))
    return dict(counts, sample_size=len(production),
                precision=matched / (matched + extra) if matched + extra else None,
                recall=matched / (matched + missing) if matched + missing else None)


def decision(metrics):
    p, r = metrics["precision"], metrics["recall"]
    if p is None or r is None:
        return "undefined"
    if p < .70 or r < .85:
        return "stop"
    return "prediction_met" if p >= .75 and r >= .90 else "above_stop_floor"


def validate_gold(gold, records):
    judges = set(gold["judges"])
    assert len(judges) == 3 and gold["first_grade_frozen_before_other_calls"]
    assert all(v["calls"] == 1 and v["tool_calls"] == 0 for v in gold["judges"].values())
    eligible = sorted(row["uuid"] for row in records.values()
                      if row["labels"] and row["uuid"] not in gold["excluded_earlier"])
    assert len(eligible) == gold["eligible"]
    assert Random(gold["seed"]).sample(eligible, 50) == gold["sample"]
    assert gold["sample"] == [r["uuid"] for r in gold["comparisons"]]
    prod, reference = [], []
    for comparison in gold["comparisons"]:
        uuid = comparison["uuid"]
        assert comparison["production"] == records[uuid]
        grades = comparison["judge_records"]
        assert set(grades) == judges and all(row["uuid"] == uuid for row in grades.values())
        votes = Counter(pair for grade in grades.values() for pair in pairs(grade))
        consensus = {pair for pair, n in votes.items() if n >= 2}
        assert consensus == {tuple(pair) for pair in comparison["gold_pairs"]}
        prod.append(pairs(records[uuid]))
        reference.append(consensus)
    metrics = score(prod, reference)
    assert metrics == gold["production_metrics"]
    assert decision(metrics) == gold["decision"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--complete", action="store_true")
    args = parser.parse_args()
    records = read_batches()
    gold = LANE / "gold-001.json"
    if gold.exists():
        validate_gold(json.loads(gold.read_text()), records)
    elif args.complete:
        parser.error("blind gold receipt missing")
    if args.complete and len(records) != 2049:
        parser.error(f"{2049-len(records)} replacements missing")
    print(json.dumps(dict(Counter(r["review"]["state"] for r in records.values()),
                          replacements=len(records), remaining=2049-len(records), gold=gold.exists()),
                     sort_keys=True))
