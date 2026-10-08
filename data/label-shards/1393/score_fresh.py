#!/usr/bin/env python3
"""Score the frozen development rules against the independent fresh gold."""

import json

import audit

i = audit.integration


def main():
    gold = json.loads((audit.HERE / "gold-001.json").read_bytes())
    cases = gold["comparisons"]
    assert len(cases) == len(set(gold["sample"])) == 200
    assert {case["uuid"] for case in cases} == set(gold["sample"])
    for case in cases:
        votes = audit.Counter(pair for grade in case["judges"].values() for pair in i.pairs(grade["labels"]))
        assert set(map(tuple, case["gold_pairs"])) == {pair for pair, total in votes.items() if total >= 2}

    legacy = i.DATA / "labels.jsonl"
    deployed = i.index(legacy)
    known = i.eligible(legacy)
    updates = {row["uuid"]: row for _, row in i.batches(i.OUTPUT, "batch-taxonomy-*.jsonl")}
    holdout = json.loads((audit.HERE / "frontier.json").read_bytes())
    metrics = {}
    for rule in ("high-or-strongest", *audit.RULES):
        fresh = []
        exact = 0
        for case in cases:
            uuid = case["uuid"]
            raw = (updates.get(uuid) or known[uuid])["labels"]
            base = i.pairs(i.filtered(raw, "high-or-strongest"))
            assert base == i.pairs(deployed[uuid]["labels"])
            pred = base if rule == "high-or-strongest" else i.pairs(audit.tuned(raw, rule))
            ref = set(map(tuple, case["gold_pairs"]))
            fresh.append((len(ref & pred), len(pred - ref), len(ref - pred)))
            exact += pred == ref
        old = holdout[rule]["pooled"]
        combined = i.score([*fresh, (old["matched"], old["extra"], old["missing"])])
        metrics[rule] = dict(fresh=i.with_intervals(fresh), fresh_exact_pair_sets=exact,
                             pooled_held_out_and_fresh=combined)
    (audit.HERE / "fresh-scores.json").write_text(json.dumps(metrics, indent=2) + "\n")
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
