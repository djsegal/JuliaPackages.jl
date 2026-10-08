"""Select candidates on development gold and evaluate the frozen winner once."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys

import integrate_labels as i

BROAD = {'Simulation', 'Scientific graphics', 'Data structures'}
RULES = ('1392', 'cap-one', 'cap-two', 'cap-three', 'documented-cap-two', 'broad-guard',
         'astra', 'astra-high-or-strongest', 'astra-cap-three', 'astra-cap-three-document', 'astra-affected')


def predict(rule, deployed, strict, evidence):
    topical = [label for label in deployed if label['subcategory'] != 'Binary artifacts']
    documented = any(not item['text'].startswith('Catalog description: ') for item in evidence)
    if rule == '1392':
        return topical
    if rule.startswith('cap-'):
        return topical[:{'cap-one': 1, 'cap-two': 2, 'cap-three': 3}[rule]]
    if rule == 'documented-cap-two':
        return topical[:2] if documented else []
    if rule == 'broad-guard':
        return [label for position, label in enumerate(topical[:3])
                if documented and (label['subcategory'] not in BROAD or position == 0)]
    if rule == 'astra':
        return strict
    if rule == 'astra-high-or-strongest':
        return i.filtered(strict, 'high-or-strongest')
    if rule == 'astra-cap-three':
        return strict[:3]
    if rule == 'astra-cap-three-document':
        return strict[:3] if documented else []
    if rule == 'astra-affected':
        if len(topical) >= 3 or any(label['subcategory'] in BROAD for label in topical):
            return strict[:3]
        return topical if documented else []
    raise ValueError(f'Unknown rule {rule}')


def counts(gold, pred):
    return len(gold & pred), len(pred - gold), len(gold - pred)


def write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def main(folder):
    selection = folder.parent / 'selected.json'
    test = folder.name == 'test'
    if test:
        selected = json.loads(selection.read_bytes())['selected']
        rules = ['1392', selected] if selected != '1392' else ['1392']
    else:
        rules = RULES
    split = json.loads((folder.parent / 'split.json').read_bytes())
    packets = i.index(folder / 'matched-packets.jsonl')
    paths = {seat: folder / f'{seat}-validated.jsonl' for seat in ('sol', 'gemini', 'grok')}
    judges = {seat: i.index(path) for seat, path in paths.items()}
    strict_path = folder / 'strict-validated.jsonl'
    strict = i.index(strict_path) if any(rule.startswith('astra') for rule in rules) else {}
    prior = i.index(i.DATA / 'labels.jsonl')
    sample = split[folder.name]['sample']
    assert len(sample) == 200 and set(sample) == packets.keys()
    assert all(packets.keys() == records.keys() for records in judges.values())
    assert not strict or strict.keys() == packets.keys()
    observations = []
    results = {rule: [] for rule in rules}
    for uuid in sample:
        judge_pairs = {seat: sorted(i.pairs(rows[uuid]['labels'])) for seat, rows in judges.items()}
        votes = Counter(pair for pairs in judge_pairs.values() for pair in pairs)
        gold = {pair for pair, vote in votes.items() if vote >= 2}
        preds = {}
        for rule in rules:
            pairs = i.pairs(predict(rule, prior[uuid]['labels'], strict.get(uuid, {}).get('labels', []),
                                    packets[uuid]['evidence']))
            results[rule].append(counts(gold, pairs))
            preds[rule] = sorted(pairs)
        observations.append(dict(uuid=uuid, name=packets[uuid]['name'], judges=judge_pairs, gold=sorted(gold),
                                 predictions=preds, evidence_lines=len(packets[uuid]['evidence'])))
    metrics = {rule: i.with_intervals(values) for rule, values in results.items()}
    hashes = {seat: sha256(path.read_bytes()).hexdigest() for seat, path in paths.items()}
    info = dict(seed=split[folder.name]['seed'], sample=sample, metrics=metrics, observations=observations,
                packet_sha256=sha256((folder / 'matched-packets.jsonl').read_bytes()).hexdigest(),
                gold_prompt_sha256=sha256((folder / 'inline.md').read_bytes()).hexdigest(),
                gold_grade_sha256=hashes)
    if strict:
        info['prediction_sha256'] = sha256(strict_path.read_bytes()).hexdigest()
    if test:
        info['frozen_selection_sha256'] = sha256(selection.read_bytes()).hexdigest()
        info['selected'] = selected
    else:
        candidates = [rule for rule in RULES if rule != '1392']
        selected = max(candidates, key=lambda rule: (
            metrics[rule]['precision'] >= 0.80 and metrics[rule]['recall'] >= 0.80,
            metrics[rule]['precision'] >= 0.80 and metrics[rule]['recall'] >= 0.75,
            metrics[rule]['f1'],
        ))
        write(selection, dict(selected=selected, metrics=metrics,
                              scoring_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                              ruling_sha256=sha256((folder.parent / 'strict-reader.md').read_bytes()).hexdigest()))
    write(folder / 'gold.json', info)
    print(json.dumps(dict(selected=selected, metrics=metrics), indent=2))


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
