#!/usr/bin/env python3
"""Check replacement batches and replay the former-hold blind score."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
from random import Random
import tomllib

LANE = Path(__file__).resolve().parent
CAUSES = {"no_readme", "empty_readme", "external_docs", "wrapper_only_jll", "dead_origin", "registry_only"}
METHODS = {"package_evidence_review", "metadata_only"}
CONFIDENCES = {"high", "medium", "low"}
SOURCE_LINE = re.compile(r"#L[1-9]\d*(?:-L[1-9]\d*)?$")


def rows(path):
    with path.open() as stream:
        yield from map(json.loads, stream)


def pair_set(row):
    return {(label["category"], label["subcategory"]) for label in row["labels"]}


def prior_holds():
    return {
        r["uuid"]: r for batch in sorted((LANE.parent / "1391a").glob("batch-*.jsonl"))
        for r in rows(batch) if r.get("review", {}).get("state") in {"insufficient_evidence", "pending_taxonomy"}
    }


def validate():
    prior = prior_holds()
    assert Counter(row["review"]["state"] for row in prior.values()) == {
        "insufficient_evidence": 2273, "pending_taxonomy": 263
    }
    taxonomy = tomllib.loads((LANE.parent.parent / "taxonomy.toml").read_text())["subjects"]
    records = {}
    counts = Counter()
    for i, batch in enumerate(sorted(LANE.glob("batch-*.jsonl")), 1):
        assert batch.name == f"batch-{i:03}.jsonl", f"Missing batch before {batch.name}"
        batch_rows = list(rows(batch))
        assert 1 <= len(batch_rows) <= 50, batch.name
        for row in batch_rows:
            uuid = row["uuid"]
            assert uuid in prior and uuid not in records, uuid
            assert row["name"] == prior[uuid]["name"], uuid
            review = row["review"]
            old_state = prior[uuid]["review"]["state"]
            assert review["previous_state"] == old_state and review["attempts"], uuid
            expected_causes = CAUSES if old_state == "insufficient_evidence" else {"taxonomy_gap"}
            assert review["cause"] in expected_causes, uuid
            state = review["state"]
            labels = row["labels"]
            assert isinstance(labels, list) and len(pair_set(row)) == len(labels), uuid
            for label in labels:
                assert label["subcategory"] != "Binary artifacts", uuid
                assert label["subcategory"] in taxonomy[label["category"]], uuid
                assert label["method"] in METHODS and label["confidence"] in CONFIDENCES, uuid
                assert all(isinstance(label[key], str) and label[key].strip()
                           for key in ("source", "revision", "rationale")), uuid
                assert SOURCE_LINE.search(label["source"]), uuid
            if state == "reviewed":
                assert labels and all(label["method"] == "package_evidence_review" for label in labels), uuid
            elif state == "metadata_only":
                assert labels and all(label["method"] == "metadata_only" and label["confidence"] == "low"
                                      for label in labels), uuid
            elif state == "pending_taxonomy":
                assert not labels and SOURCE_LINE.search(review["source"]), uuid
                assert review["revision"].strip() and review["rationale"].strip(), uuid
            else:
                assert state == "no_public_evidence" and not labels, uuid
                assert old_state == "insufficient_evidence", uuid
            records[uuid] = row
            counts[state] += 1
    gold = LANE / "gold-001.json"
    if gold.exists():
        validate_gold(json.loads(gold.read_text()), records, prior)
    registry = LANE / "registry-audit.jsonl"
    if registry.exists():
        audit = list(rows(registry))
        assert len({r["uuid"] for r in audit}) == len(audit) == 508
        assert sum(len(r["attempts"]) for r in audit) == 521
        for row in audit:
            assert row["uuid"] in prior
            assert all(source.endswith("/Package.toml") and result == "no description field"
                       for source, result in row["attempts"].items()), row["uuid"]
    return dict(counts, batch_records=len(records), ungraded=len(prior) - len(records))


def validate_gold(gold, production, prior):
    assert set(gold["judges"]) == {"sol", "fable", "astra"} and gold["sol_frozen_before_other_calls"]
    assert all(v["tool_calls"] == 0 for v in gold["judges"].values())
    eligible = sorted(prior.keys() - set(gold["excluded_earlier"]))
    assert len(eligible) == gold["eligible"]
    assert Random(gold["seed"]).sample(eligible, 50) == gold["sample"]
    assert len(set(gold["sample"])) == len(gold["sample"]) == 50
    assert gold["sample"] == [r["uuid"] for r in gold["comparisons"]]
    counts = Counter()
    for comparison in gold["comparisons"]:
        row = comparison["production"]
        assert row == production[comparison["uuid"]]
        judges = comparison["judge_records"]
        assert set(judges) == set(gold["judges"])
        assert all(r["uuid"] == row["uuid"] for r in judges.values())
        votes = Counter(pair for grade in judges.values() for pair in pair_set(grade))
        consensus = {pair for pair, n in votes.items() if n >= 2}
        assert consensus == {tuple(pair) for pair in comparison["gold_pairs"]}
        predicted = pair_set(row)
        counts["matched"] += len(predicted & consensus)
        counts["extra"] += len(predicted - consensus)
        counts["missing"] += len(consensus - predicted)
        counts["exact_pair_sets"] += predicted == consensus
        counts["exact_subject_sets"] += {p[0] for p in predicted} == {p[0] for p in consensus}
    metrics = gold["production_metrics"]
    assert metrics["sample_size"] == 50
    assert all(metrics[key] == value for key, value in counts.items())
    m, e, n = (counts[k] for k in ("matched", "extra", "missing"))
    precision = m / (m + e) if m + e else None
    recall = m / (m + n) if m + n else None
    assert metrics["precision"] == precision and metrics["recall"] == recall
    if precision is None or recall is None:
        assert gold["decision"] == "undefined"
    elif precision < .70 or recall < .85:
        assert gold["decision"] == "stop"
    else:
        assert gold["decision"] == ("prediction_met" if precision >= .75 and recall >= .90 else "above_stop_floor")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--complete", action="store_true", help="Require every hold resolved and blind gold present")
    args = parser.parse_args()
    result = validate()
    print(json.dumps(result, sort_keys=True))
    if args.complete and (result["ungraded"] or result.get("pending_taxonomy")
                          or not (LANE / "gold-001.json").is_file()):
        raise SystemExit("Some holds remain unresolved or the blind check is missing.")
