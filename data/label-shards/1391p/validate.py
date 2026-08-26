#!/usr/bin/env python3
"""Replay the 1391p intersection, terminal states, and gold scores."""

import argparse
from collections import Counter
import json
from hashlib import sha256
from pathlib import Path
from random import Random
import sys

LANE = Path(__file__).resolve().parent
sys.path.insert(0, str(LANE.parent / "1391o"))
from validate import SOURCE, TAXONOMY, pairs, read_batches, rows, score

SEED = 1403
DEV_GOLD = LANE.parent / "1391o/gold-001.json"
STATE = "no_public_description"
SOL = "gpt-6.2-sol"
MODELS = {"sol": SOL, "gemini": "gemini-4-neon-medium", "grok": "grok-4.7"}


def prior_records():
    prior_n = {row["uuid"]: row
               for batch in sorted((LANE.parent / "1391n").glob("batch-*.jsonl"))
               for row in rows(batch)}
    prior_o = read_batches()
    assert len(prior_n) == 2536 and len(prior_o) == 2049
    assert prior_o.keys() == {uid for uid, row in prior_n.items()
                             if row["review"]["state"] == "no_public_evidence"}
    return prior_n, prior_o


def eligible_for_sol(grade, astra):
    # A JLL topical pair needs product documentation, as required by the prompt.
    if "yggdrasil_recipe" not in astra["review"]["attempts"]:
        return pairs(grade)
    return pairs({"labels": [label for label in grade["labels"]
                             if label["revision"].startswith("sha256:")]})


def replacements(prior_n, prior_o, sol):
    assert set(sol) == {uid for uid, row in prior_o.items() if row["labels"]}
    for uid, first in sorted(prior_n.items()):
        old = prior_o.get(uid, first)
        assert old["name"] == first["name"]
        if uid not in prior_o and old["labels"]:
            continue
        review = dict(old["review"])
        labels = []
        if uid in sol:
            agreed = eligible_for_sol(sol[uid], old)
            labels = [label for label in old["labels"]
                      if (label["category"], label["subcategory"]) in agreed]
        previous_state = review.pop("state")
        previous_meaning = review.pop("meaning", None)
        if previous_meaning:
            review["previous_meaning"] = previous_meaning
        review["previous_state"] = previous_state
        review["previous_shard"] = "1391o" if uid in prior_o else "1391n"
        review["state"] = "reviewed" if labels else STATE
        if uid in prior_o:
            review["attempts"] = {"1391n": first["review"]["attempts"],
                                  "1391o": review["attempts"]}
        if uid in sol:
            review["agreement"] = {
                "judge": SOL,
                "astra_pairs": len(old["labels"]),
                "sol_pairs": len(sol[uid]["labels"]),
                "kept_pairs": len(labels),
            }
        yield dict(uuid=uid, name=old["name"], labels=labels, review=review)


def validate_grade(grade, row):
    assert grade["uuid"] == row["uuid"] and grade["name"] == row["name"]
    assert len(pairs(grade)) == len(grade["labels"])
    for label in grade["labels"]:
        assert label["subcategory"] != "Binary artifacts"
        assert label["subcategory"] in TAXONOMY[label["category"]]
        assert label["confidence"] in {"high", "medium", "low"}
        assert SOURCE.search(label["source"])
        assert label["revision"].strip() and label["rationale"].strip()
    if not grade["labels"]:
        assert grade["review"]["state"] in {"insufficient_evidence", "pending_taxonomy"}


def dev_metrics(candidate):
    dev = json.loads(DEV_GOLD.read_text())
    return score([pairs(candidate[uid]) for uid in dev["sample"]],
                 [{tuple(pair) for pair in item["gold_pairs"]} for item in dev["comparisons"]])


def fresh_population(candidate):
    dev = json.loads(DEV_GOLD.read_text())
    seen = set(dev["sample"]) | set(dev["excluded_earlier"])
    labeled = {uid for uid, row in candidate.items() if row["labels"]}
    return sorted(labeled - seen), sorted(labeled & seen)


def decision(metrics):
    precision, recall = metrics["precision"], metrics["recall"]
    if precision is None or precision < .70:
        return "stop"
    if precision >= .75 and recall is not None and recall >= .85:
        return "prediction_met"
    return "above_stop_floor"


def validate_gold(gold, candidate):
    assert gold["seed"] == SEED and gold["first_grade_frozen_before_other_calls"]
    assert set(gold["judges"]) == set(MODELS)
    for seat, model in MODELS.items():
        receipt = gold["judges"][seat]
        assert receipt["requested_model"] == model
        assert receipt["tool_calls"] == 0 and receipt["calls"] == 1
        served = {"sol": [SOL], "gemini": [model], "grok": [model, model + "-build"]}[seat]
        actual_models = receipt.get("served_models", [receipt.get("route_model")])
        assert actual_models and set(actual_models) <= set(served)
    eligible, excluded = fresh_population(candidate)
    assert gold["excluded_earlier"] == excluded and gold["eligible"] == len(eligible)
    assert gold["sample"] == Random(SEED).sample(eligible, 50)
    assert gold["sample"] == [item["uuid"] for item in gold["comparisons"]]
    prod, reference = [], []
    for item in gold["comparisons"]:
        row = candidate[item["uuid"]]
        assert item["production"] == row
        grades = item["judge_records"]
        assert set(grades) == set(MODELS)
        for grade in grades.values():
            validate_grade(grade, row)
        votes = Counter(pair for grade in grades.values() for pair in pairs(grade))
        consensus = {pair for pair, n in votes.items() if n >= 2}
        pred = pairs(row)
        assert item["gold_pairs"] == sorted(map(list, consensus))
        assert item["extra"] == sorted(map(list, pred - consensus))
        assert item["missing"] == sorted(map(list, consensus - pred))
        prod.append(pred)
        reference.append(consensus)
    metrics = score(prod, reference)
    assert metrics == gold["production_metrics"] and decision(metrics) == gold["decision"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batches", type=Path, default=LANE)
    args = parser.parse_args()
    prior_n, prior_o = prior_records()
    proof = (LANE / "reviewer-b-judgments.jsonl").read_bytes()
    receipt = json.loads((LANE / "agreement.json").read_text())
    assert sha256(proof).hexdigest() == receipt["sol_judgments_sha256"]
    verified = dict(line.split() for line in (LANE.parent / "1391h/VERIFIED").read_text().splitlines())
    assert receipt["verified_prompt_sha256"] == verified["prompt_sha256"]
    sol = {}
    for line in proof.splitlines():
        grade = json.loads(line)
        uid = grade["uuid"]
        assert uid not in sol
        validate_grade(grade, prior_o[uid])
        sol[uid] = grade
    group_ids = [uid for batch in receipt["batches"] for uid in batch["uuids"]]
    assert len(group_ids) == len(set(group_ids)) and set(group_ids) == set(sol)
    for batch in receipt["batches"]:
        for call in batch["calls"]:
            assert call["route_model"] == SOL and call["calls"] == 1 and call["tool_calls"] == 0
    candidate = {row["uuid"]: row for row in replacements(prior_n, prior_o, sol)}
    assert len(candidate) == 2324
    assert receipt["dev_metrics"] == dev_metrics(candidate)
    gold = json.loads((LANE / "gold-001.json").read_text())
    validate_gold(gold, candidate)
    batches = sorted(args.batches.glob("batch-*.jsonl"))
    actual = []
    for number, path in enumerate(batches, 1):
        batch = rows(path)
        assert path.name == f"batch-{number:03}.jsonl" and 1 <= len(batch) <= 50
        actual.extend(batch)
    assert actual == list(candidate.values())
    effective = prior_n | candidate
    counts = Counter(row["review"]["state"] for row in effective.values())
    assert sum(counts.values()) == 2536 and set(counts) == {"reviewed", STATE}
    print(json.dumps(dict(counts, replacements=len(candidate), batches=len(batches),
                          dev=receipt["dev_metrics"], fresh=gold["production_metrics"],
                          decision=gold["decision"]), sort_keys=True))


if __name__ == "__main__":
    main()
