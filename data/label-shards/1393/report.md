- Stop rule triggered. Best candidate pooled P 0.697 and R 0.906 across the historical holdout and fresh gold.
- That candidate scored held-out P 0.853 and R 0.901, then fresh P 0.533 and R 0.915 on 200 UUIDs.
- Ruled all 180 taxonomy cases. Seven map to a proposed new subcategory, five to existing pairs, and 168 have no fit.
- The trial taxonomy export reached zero pending. The deployed export retains 180 pending and validates at exactly 44,544 UUIDs.
- Production labels and taxonomy stayed at the 1392 integration. This checkpoint carries the audit, taxonomy rulings, and fresh gold.

## Filter audit

The replay matched 1392's 640 true positives, 122 false positives, and 68 false negatives across eight checks. High-confidence retention produced 113 false positives. The strongest-pair fallback produced nine. Simulation accounted for 20 of the 122 false positives, followed by Scientific graphics at seven. Data structures, Biological data analysis, Dynamical systems, and File format interfaces each contributed four. False-positive records include the UUID, pair, source, rationale, and filter rule. [Pair audit](false-positives.json)

Four whole checks (200 UUIDs) formed development and four formed the historical holdout. The checks were already used in 1392, so the historical split validates only this round's tuning. The fresh sample comes from the full pinned catalog. [Input hashes](inputs.json) · [Frozen rules and split](dev.json)

| Rule | Dev P / R | Held-out P / R | Held-out TP / FP / FN |
| --- | ---: | ---: | ---: |
| 1392 high or strongest | 0.840 / 0.893 | 0.840 / 0.914 | 331 / 63 / 31 |
| Incidental-use guard | 0.860 / 0.890 | 0.842 / 0.914 | 331 / 62 / 31 |
| Incidental-use guard plus medium-confidence recovery | 0.855 / 0.905 | 0.828 / 0.917 | 332 / 69 / 30 |
| Third-or-later broad-pair guard plus medium-confidence recovery | 0.883 / 0.890 | 0.853 / 0.901 | 326 / 56 / 36 |

The development winner restored useful medium-confidence pairs but added six net false positives on the historical holdout. The third frozen rule cleared both held-out thresholds and all four single-check floors. Its replay would change 4,827 catalog UUIDs, removing 3,977 pairs and adding 1,515. [Held-out frontier](frontier.json) · [Affected pairs](affected.json)

## Taxonomy

Astra judged all 180 holds in four VERIFIED batches with the proposed taxonomy. The review rejected ten assignments whose cited use did not meet the browse test, including artifact installation, single-issue reproduction, and an event-driven chatbot with no AI capability in the packet. The judgment ledger preserves those Astra assignments and the reason each was rejected. [Judgments](taxonomy-judgments.jsonl)

The proposed **Developer tools / AI assistants and agents** pair covers building, running, or integrating interactive AI assistants and agent runtimes. Seven UUIDs qualify. Five UUIDs map to existing pairs and 168 have a documented no-fit ruling. An exact taxonomy-only trial export validated all 44,544 UUIDs with 39,388 labeled, 5,156 `no_public_description`, and zero `pending_taxonomy`. The catalog pin is `808d1a2c3bc72f2035ff09544b4ef069dc1fc653cc09ed3a342c3efc4f079130`. [Proposed taxonomy](taxonomy-proposal.toml) · [Trial coverage](taxonomy-coverage.json)

## Fresh gold and deployment decision

The seed-1393 sample contains 200 UUIDs and has zero overlap with earlier gold, spot checks, or the 1377b held-out list. Sol froze all 200 grades first. Fable's initial account refused before inference with zero tokens used. One Fable grade completed on the alternate route, followed by one Astra grade. All three used the same tool-free inline prompt and supplied 200 validated grades. Gold contains each pair with at least two votes. [Fresh gold](gold-001.json) · [Grade hashes](inputs.json)

| Rule | Fresh P / R | Fresh TP / FP / FN | Pooled held-out and fresh P / R |
| --- | ---: | ---: | ---: |
| 1392 high or strongest | 0.514 / 0.930 | 198 / 187 / 15 | 0.679 / 0.920 |
| Incidental-use guard | 0.520 / 0.930 | 198 / 183 / 15 | 0.683 / 0.920 |
| Incidental-use guard plus medium-confidence recovery | 0.509 / 0.934 | 199 / 192 / 14 | 0.670 / 0.923 |
| Third-or-later broad-pair guard plus medium-confidence recovery | 0.533 / 0.915 | 195 / 171 / 18 | 0.697 / 0.906 |

The fresh packets used up to ten document lines per UUID plus an attributable catalog description where available. Thirty-two UUIDs had no supplied lines. They contributed 24 of the deployed rule's 187 extras. On the 168 UUIDs with evidence, deployed precision was 0.548. Simulation remained the largest false-positive subcategory with 23 extras, followed by Scientific graphics with nine and Data structures with eight. [Fresh scores and bootstrap intervals](fresh-scores.json)

All three candidates fell below the 0.70 single-check precision floor. The production integration stays at 1392, and the proposed taxonomy and adjudications remain audit artifacts. The exact exporter reproduced the stored 44,544 UUID records against the pinned catalog. The current label export SHA-256 is `41935c8cc80849e6f32104f966be218317c02bde95185a736baabd2a97d3fae5`.
