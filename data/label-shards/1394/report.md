- On 191 matched UUIDs, production evidence raised P from 0.507 to 0.741 and lowered R from 0.935 to 0.905.
- The 200-UUID regrade with nine original-packet fallbacks scored P 0.740 and R 0.893. The measurement gain was substantial, but matched precision missed the 0.75 threshold.
- Development on seed 1394 selected the stricter Astra judgment with high-or-strongest filtering at P 0.850 and R 0.834.
- Fresh test on seed 1395 scored the frozen rule at P 0.813 and R 0.790, versus deployed 1392 at P 0.544 and R 0.893.
- The rule missed the 0.800 recall deployment gate and cleared the lower kill floor. The owner approved the strict replay for all 44,544 UUIDs.

## Evidence comparison

| Evidence and cohort | UUIDs | Precision | Recall | TP / FP / FN |
| --- | ---: | ---: | ---: | ---: |
| 1393 excerpts | 200 | 0.514 | 0.930 | 198 / 187 / 15 |
| Regrade with nine original-packet fallbacks | 200 | 0.740 | 0.893 | 285 / 100 / 34 |
| 1393 excerpts, matched cohort | 191 | 0.507 | 0.935 | 188 / 183 / 13 |
| Production evidence, matched cohort | 191 | 0.741 | 0.905 | 275 / 96 / 29 |
| Reused 1392 tuning checks | 400 | 0.840 | 0.904 | 640 / 122 / 68 |

Sol froze first. Fable's first route refused before inference with zero tokens used. One Fable grade completed on the alternate route, followed by one Astra grade. All judges received the same blind inline prompt and the same taxonomy as 1393. Each supplied 200 validated grades. Gold retains each pair with at least two votes. The audit records evidence lineage, packet hashes, pair votes, and counts by UUID. [Paired gold](gold-001.json)

The 191 matches cover 77 UUIDs from 1391a, 57 from 1391i, 46 from 1391l, six from 1391n, and five from 1392. Three early 1391a manual reviews and six legacy reviews lacked a recoverable original packet. Those nine rows reused their 1393 evidence for the 200-row regrade. They account for 14 deployed pairs. Across the full sample, exact-production precision could range from 0.714 to 0.751. It could exceed 0.75 only if all 14 pairs were confirmed.

The matched precision gain was 0.235, with a paired UUID-bootstrap 95% interval of [0.193, 0.278]. The richer packets confirmed 90 previously rejected deployed pairs and dropped three previously confirmed pairs. They restored evidence for 23 of the 32 originally empty packets and confirmed 15 of those packages’ 24 deployed pairs. Packet thickness accounts for a large share of the original gap. The point estimate missed the 0.75 measurement-dominance threshold, and the 96 remaining extras include 12 Simulation, six Data structures, and three Scientific graphics pairs. The 1392 tuning-set score also reflects a different cohort, so the remaining gap cannot be attributed entirely to tuning reuse.

The 1393 excerpts are the closer proxy for evidence a visitor can verify from the package page. They emphasize package documentation and attributable descriptions. The production packets include source-code excerpts for 143 of the matched UUIDs and can contain release or upstream evidence beyond the page. A visitor can also read past the ten-line cap in a rendered README or follow publisher links, so the 1393 score measures verification from excerpts.

## Fresh development and test

Seeds 1394 and 1395 drew 200 UUIDs each from sorted IDs in the pinned catalog. The draws were disjoint from each other, 23 earlier evaluation or adjudication receipts, and eight 1377b sample files. Both used the same evidence recipe as the seed-1393 spot check. The Sol, Gemini, and Grok panel followed the 1391p precedent, with production predictions hidden and Sol frozen first. Astra supplied separate candidate predictions without seeing the gold votes. Grok's initial 200-row dev call timed out. Its replacement and its test grade used four 50-row reads each. [Samples](samples.json) · [Development gold](development.json) · [Fresh test gold](test.json)

| Development rule | Precision | Recall | F1 |
| --- | ---: | ---: | ---: |
| 1392 deployed | 0.534 | 0.905 | 0.671 |
| Cap at one pair | 0.743 | 0.630 | 0.682 |
| Cap at two pairs | 0.628 | 0.801 | 0.704 |
| Cap at three pairs | 0.577 | 0.848 | 0.687 |
| Require documentation and cap at two | 0.711 | 0.791 | 0.749 |
| Require documentation, cap at three, and keep broad pairs only when first | 0.653 | 0.820 | 0.727 |
| Stricter Astra judgment | 0.802 | 0.882 | 0.840 |
| Stricter Astra judgment with high-or-strongest | 0.850 | 0.834 | 0.842 |
| Stricter Astra judgment capped at three | 0.804 | 0.853 | 0.828 |
| Stricter Astra judgment capped at three with documentation required | 0.808 | 0.839 | 0.823 |
| Stricter Astra judgment on broad or dense assignments | 0.738 | 0.829 | 0.781 |

The selected rule requires the cited passage to describe a user capability and raises the evidence bar for Simulation, Scientific graphics, and Data structures. It retains all high-confidence pairs, or the strongest pair when none is high confidence. It had the highest F1 among the dev candidates clearing both 0.80 thresholds. The selection, rubric, and scoring code were frozen before the test was graded. Only the deployed rule and the frozen candidate were scored on test. [Rubric](judgment-rubric.md) · [Frozen selection](selection.json)

| Rule on fresh test | Precision | Recall | TP / FP / FN | F1 |
| --- | ---: | ---: | ---: | ---: |
| 1392 deployed | 0.544 | 0.893 | 191 / 160 / 23 | 0.676 |
| Stricter Astra judgment with high-or-strongest | 0.813 | 0.790 | 169 / 39 / 45 | 0.801 |

The candidate eliminated 121 false positives and lost 22 true positives relative to 1392. It cleared the precision gate and the lower 0.750 recall kill floor. It fell three matches short of the 0.800 recall deployment gate, so the kill fallback does not apply. The selection stayed frozen after scoring.

## Coverage and landing

The reported spot check is the frozen seed-1395 strict-rule test, with precision 0.813 [0.759, 0.865] and recall 0.790 [0.736, 0.842] on 200 fresh UUIDs. The eight reused 1392 checks remain tuning results. Before the strict rollout, the exact exporter reproduced the 1392 file byte for byte with 39,376 labeled, 4,988 `no_public_description`, and 180 `pending_taxonomy` records. The taxonomy-only trial verified 39,388 labeled, 5,156 `no_public_description`, and zero pending on the same 44,544 UUIDs. The final strict export and the owner ruling are recorded in the rollout checkpoint. [Coverage receipt](coverage.json) · [Rollout checkpoint](../../docs/evidence/label1394b/report.md)
