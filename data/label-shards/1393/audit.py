#!/usr/bin/env python3
"""Replay 1392 rules and rank the frozen development candidates."""

from collections import Counter
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "bin"))
import integrate_labels as integration

HERE = Path(__file__).resolve().parent
DEV = ("1391h/gold-002.json", "1391h/gold-004.json",
       "1391h/gold-006.json", "1391i/gold-002.json")
HOLDOUT = ("1391h/gold-003.json", "1391h/gold-005.json",
           "1391i/gold-001.json", "1391l/gold-001.json")
SECONDARY = {"Simulation", "Mechanics", "Scientific graphics", "Combinatorial algorithms",
             "Search algorithms", "Network algorithms", "Interpolation", "Numerical linear algebra"}
DOMAINS = {"Life sciences", "Earth and environment", "Statistics and machine learning"}
INCIDENTAL = re.compile(
    r"\b(?:within|postprocess\w*|as part of|can be called|acting in|through the included)\b", re.I)
EXAMPLE = re.compile(r"\b(?:examples?|demonstrat\w*|tutorials?|worked exercises?)\b", re.I)
RULES = ("incidental-only", "incidental-and-cross-domain", "tail-and-cross-domain")


def tuned(labels, rule):
    base = integration.filtered(labels, "high-or-strongest")
    topical = [label for label in labels if label["subcategory"] != "Binary artifacts"]
    primary = next((label for label in base if label in topical), None)
    if primary is None:
        return base
    illustration = primary["subcategory"] == "Examples and tutorials"
    result = []
    for position, label in enumerate(topical):
        sub = label["subcategory"]
        if label not in base:
            if (rule != "incidental-only" and label["confidence"] == "medium"
                    and (position == 0 or label["category"] in DOMAINS)):
                result.append(label)
            continue
        if label is not primary:
            if illustration and EXAMPLE.search(label["rationale"]):
                continue
            if sub in SECONDARY and (INCIDENTAL.search(label["rationale"])
                                     or (rule.startswith("tail-") and position >= 2)):
                continue
        result.append(label)
    return [label for label in labels if label in result or label["subcategory"] == "Binary artifacts"]


def load(paths):
    for path in paths:
        document = json.loads((integration.SHARDS / path).read_bytes())
        assert len(document["sample"]) == len(document["comparisons"]) == 50
        yield path, document["comparisons"]


def evaluate(sets, rule, detail=False):
    by_check, extras, counts = {}, [], []
    for path, cases in sets:
        local = []
        for case in cases:
            labels = case["production"]["labels"]
            prediction = integration.pairs(tuned(labels, rule) if rule in RULES
                                           else integration.filtered(labels, rule))
            gold = set(map(tuple, case["gold_pairs"]))
            local.append((len(prediction & gold), len(prediction - gold), len(gold - prediction)))
            if detail:
                for label in labels:
                    pair = (label["category"], label["subcategory"])
                    if pair in prediction - gold:
                        extras.append(dict(check=path, uuid=case["uuid"], name=case["name"], **label))
        by_check[path] = integration.score(local)
        counts.extend(local)
    report = dict(pooled=integration.score(counts), checks=by_check)
    if detail:
        report["false_positive_counts"] = [
            [*pair, total] for pair, total in Counter(
                (x["category"], x["subcategory"]) for x in extras).most_common()
        ]
        report["false_positives"] = extras
    return report


def main():
    if sys.argv[1:] == ["dev"]:
        sets = list(load(DEV))
        rules = ("baseline", *integration.FILTERS, *RULES)
        metrics = {rule: evaluate(sets, rule) for rule in rules}
        passing = [rule for rule in RULES if metrics[rule]["pooled"]["precision"] >= .85
                   and metrics[rule]["pooled"]["recall"] >= .90]
        winner = max(passing, key=lambda rule: metrics[rule]["pooled"]["f1"], default=None)
        report = dict(development=DEV, held_out=HOLDOUT, selected=winner, metrics=metrics)
        (HERE / "dev.json").write_text(json.dumps(report, indent=2) + "\n")
    elif sys.argv[1:] == ["held-out"]:
        frozen = json.loads((HERE / "dev.json").read_bytes())
        sets = list(load(HOLDOUT))
        rule = frozen["selected"]
        report = {name: evaluate(sets, name) for name in ("high-or-strongest", rule) if name}
        (HERE / "held-out.json").write_text(json.dumps(report, indent=2) + "\n")
        pool = list(load(DEV)) + sets
        diagnostics = {name: evaluate(pool, name, detail=True)
                       for name in ("baseline", *integration.FILTERS, *RULES)}
        (HERE / "false-positives.json").write_text(json.dumps(diagnostics, indent=2) + "\n")
    else:
        raise SystemExit("usage: audit.py {dev|held-out}")
    for rule, metrics in report.get("metrics", report).items():
        print(rule, metrics["pooled"])


if __name__ == "__main__":
    main()
