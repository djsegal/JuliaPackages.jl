#!/usr/bin/env python3
"""Score the paired seed-1393 evidence comparison against frozen labels."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import random
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "bin"))
import integrate_labels as integration


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def counts(gold, deployed):
    return len(gold & deployed), len(deployed - gold), len(gold - deployed)


def paired_deltas(thin, production):
    rng = random.Random(1394)
    width = len(thin)
    draws = {"precision": [], "recall": []}
    for _ in range(10_000):
        indices = rng.choices(range(width), k=width)
        old = integration.score([thin[index] for index in indices])
        new = integration.score([production[index] for index in indices])
        for key in draws:
            draws[key].append(new[key] - old[key])
    return {key: [sorted(values)[249], sorted(values)[9749]] for key, values in draws.items()}


def main(run):
    prior_path = HERE.parent / "1393/gold-001.json"
    prior = json.loads(prior_path.read_bytes())
    provenance = json.loads((run / "packet-provenance.json").read_bytes())
    paths = {judge: run / f"matched-{judge}-validated.jsonl" for judge in ("sol", "fable", "astra")}
    grades = {judge: integration.index(path) for judge, path in paths.items()}
    models = {"sol": "gpt-6.2-sol", "fable": "claude-fable-5-2", "astra": integration.astra.MODEL}
    for judge in ("sol", "astra"):
        receipt = json.loads((run / f"matched-{judge}/reply.json.completion.json").read_bytes())
        assert receipt["model"] == models[judge] and receipt["exit_code"] == 0
        integration.astra.read_astra_reply(run / f"matched-{judge}")
    fable_events = list(integration.rows(run / "matched-fable-stream.jsonl"))
    assert {event.get("model") for event in fable_events if event.get("subtype") == "init"} == {models["fable"]}
    assert not any(block.get("type") == "tool_use" for event in fable_events
                   for block in (event.get("message") or {}).get("content", []))
    deployed_path = integration.DATA / "labels.jsonl"
    deployed = integration.index(deployed_path)
    sample = set(prior["sample"])
    assert len(sample) == len(prior["comparisons"]) == 200
    assert sample == provenance.keys()
    assert all(sample == records.keys() for records in grades.values())

    cases = []
    for old in prior["comparisons"]:
        uuid = old["uuid"]
        predicted = integration.pairs(deployed[uuid]["labels"])
        assert predicted == set(map(tuple, old["deployed"]))
        thin = set(map(tuple, old["gold_pairs"]))
        judge_pairs = {judge: sorted(integration.pairs(records[uuid]["labels"]))
                       for judge, records in grades.items()}
        votes = Counter(pair for pairs in judge_pairs.values() for pair in pairs)
        gold = {pair for pair, vote in votes.items() if vote >= 2}
        cases.append(dict(uuid=uuid, packet=provenance[uuid], judges=judge_pairs,
                          deployed=sorted(predicted), thin_gold=sorted(thin), production_gold=sorted(gold),
                          thin_counts=counts(thin, predicted), production_counts=counts(gold, predicted)))

    metrics = {}
    for label, cohort in (("all_200_with_fallback", cases),
                          ("matched_only", [case for case in cases if case["packet"]["archived_packet"]])):
        thin = [case["thin_counts"] for case in cohort]
        production = [case["production_counts"] for case in cohort]
        extras = Counter(pair[1] for case in cohort
                         for pair in set(case["deployed"]) - set(case["production_gold"]))
        metrics[label] = dict(uuids=len(cohort), thin=integration.with_intervals(thin),
                              production=integration.with_intervals(production),
                              paired_delta_ci95=paired_deltas(thin, production),
                              false_positives_by_subcategory=dict(extras.most_common()))
    matched = metrics["matched_only"]["production"]
    all_predictions = sum(len(case["deployed"]) for case in cases)
    missing_predictions = sum(len(case["deployed"]) for case in cases if not case["packet"]["archived_packet"])
    metrics["full_sample_precision_bounds"] = [matched["matched"] / all_predictions,
                                                  (matched["matched"] + missing_predictions) / all_predictions]
    result = dict(
        prior_gold_sha256=digest(prior_path), labels_sha256=digest(deployed_path),
        inline_prompt_sha256=digest(run / "matched-prompt.md"),
        judge_models=models,
        validated_grade_sha256={judge: digest(path) for judge, path in paths.items()},
        fable_pre_inference_refusals=len(list(run.glob("matched-fable-admission-refused-*.jsonl"))),
        metrics=metrics, comparisons=cases,
    )
    output = HERE / "gold-001.json"
    output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
