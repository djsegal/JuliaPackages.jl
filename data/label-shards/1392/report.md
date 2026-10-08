# Label integration, December 13, 2026

- Exported exactly one record for each of 44,544 catalog UUIDs.
- Added 177 VERIFIED gap judgments and confirmed that a repeat gap pass found zero gaps.
- Selected `high-or-strongest`. Pooled precision reached 0.840 and recall reached 0.904.
- Added nine taxonomy pairs and re-judged 702 holds. The export has 39,376 labeled records, 4,988 `no_public_description` records, and 180 `pending_taxonomy` records.
- Validated the export and coverage receipt for the private main landing. Lane 1377 owns the catalog refresh and site activation.

## Integration

The prior 1392 audit pinned 44,386 UUIDs. The live catalog at the start of this run and that closing snapshot had identical uncompressed SHA-256 `a33a6e227d8038748d55a5821b58b316b934622c4be57a24d769e0100e59b5fc`. The inputs came from main at `964bf662`. Sandia had 193 GiB free at validation.

The three production shards covered 43,077 distinct catalog UUIDs. The 1391i and 1391l batches had zero overlap. Among production holds, 212 live 1391n package-evidence resolutions took precedence. Legacy human and evidence reviews covered 1,290 UUIDs outside production. The source merge excludes 1391b–g, 1391o, and 1391p records.

The prior coverage stop identified 11 new UUIDs, five automatic-only legacy records, and three methodless legacy holds. Astra judged all 19 from pinned publisher and release evidence, with catalog descriptions included as in production. Seventeen received topical labels and two remained `no_public_description`. The initial reader launch returned HTTP 401 because it defaulted to a signed-out reader home. The installed account picker selected a signed-in home, and the same frozen packet then completed with Astra and zero tool calls. The gap command now resolves the reader home and checkpoints completed groups for later refreshes. [Gap judgments](batch-gap-001.jsonl)

## Filter

The replay used 400 distinct UUIDs across all eight specified VERIFIED gold sets. A pair entered gold when at least two of the three blind judges assigned it. All baseline counts matched the stored receipts. Five folds held out whole gold sets. Each training split chose the eligible filter with the highest F1 at recall of at least 0.90. The final selection used the full pool with the same rule.

| Candidate | Precision | Recall | F1 |
| --- | ---: | ---: | ---: |
| Stored production baseline | 0.801 | 0.929 | 0.861 |
| High confidence only | 0.848 | 0.887 | 0.867 |
| High confidence or strongest pair | 0.840 | 0.904 | 0.871 |
| Distinct sibling citations | 0.804 | 0.914 | 0.855 |

| Scoring run | Matched | Extra | Missing | Precision and 95% CI | Recall and 95% CI |
| --- | ---: | ---: | ---: | ---: | ---: |
| Before filtering | 658 | 163 | 50 | 0.801 [0.776, 0.828] | 0.929 [0.911, 0.947] |
| After filtering | 640 | 122 | 68 | 0.840 [0.815, 0.865] | 0.904 [0.882, 0.924] |
| Out-of-fold selections | 638 | 133 | 70 | 0.827 [0.802, 0.853] | 0.901 [0.880, 0.922] |

The intervals use 10,000 bootstrap resamples over UUIDs with seed 1392. One training split selected distinct sibling citations and four selected high confidence or strongest pair. The deployed rule removed 41 false positives and 18 true positives from the stored gold predictions. Recall met the 0.90 prediction and cleared the 0.88 stop floor. Precision fell 0.010 below the 0.85 prediction. Scoring the export against the original taxonomy reproduced the same 640 matches, 122 extras, and 68 misses. [Fold scores and intervals](coverage.json)

## Taxonomy

| Proposal | Ruling |
| --- | --- |
| Humor and novelty applications | Add. Ten cited UUIDs support gag, joke, or playful text generation as a browsing purpose distinct from games. |
| Input device support | Defer. Five of six proposed examples are binary wrappers and depend on upstream text. One example had eligible package documentation. |
| Scientific instrumentation | Add. Twelve examples had eligible package documentation for operating or reading measurement devices. |
| Embedded hardware interfaces | Add. Four documented proposal members and MatrixCore support register or peripheral interfaces distinct from instrument acquisition. |
| Symbolic music | Add. Six cited packages operate on notes, chords, or performance events. |
| Educational assessment | Add. Exams, Gradebooks, Exam, QuizStudent, and TrainingAssessment document assessment or grading. |
| Topological data analysis | Add. Five cited packages cover persistence computation, diagrams, or persistence-derived features. |
| Sports analytics | Add. BallroomSkatingSystem, seriea_sim, NFLTiebreaking, NFLWinProb, and BBTournamentSim document scoring, rules, or modeling for actual competitions. The draft's 8–f sports proposal maps to the same pair. |
| Statistical data transformations | Add. Five cited packages document power transformations, binning, or feature encoding. |
| Programming puzzle solutions | Add. At least five documented Advent of Code solution packages establish a browsing purpose for fixed contest solutions. |
| 8–f device interfaces | Defer. Three examples and a scope that intersects the instrumentation and embedded interfaces pairs. |
| 8–f process isolation | Defer. Three cited examples fall below the five-package threshold. |

Astra evaluated the 702 pending UUIDs in 15 calls. Each call used the VERIFIED browse-test template with the revised taxonomy, with up to 50 packages. The adjudication used recovered production packets and excluded code-only and upstream-only evidence under the owner ruling. The results were 123 topical dispositions, 402 `no_public_description` dispositions, and 177 remaining taxonomy holds. These calls revisited holds. Some documented examples that justified a new pair already had production labels. The prompt template hash stayed fixed, and the rendered prompt and taxonomy hashes changed. [Taxonomy proposal](../1391n/taxonomy-proposal.md) · [8–f proposals](../1391b/taxonomy-proposals.jsonl) · [Prompt receipt](VERIFIED)

## Export and refresh

While the first export was landing on private main at `4d92b8a9`, the catalog advanced to snapshot `808d1a2c3bc72f2035ff09544b4ef069dc1fc653cc09ed3a342c3efc4f079130`. It added 158 UUIDs and changed two display names. The gap command judged all additions in four Astra calls with the revised taxonomy. Forty-one qualified for topical labels, 114 had no public description, and three remained pending taxonomy after judgment against the current pairs. A repeat gap pass found zero. [Refresh gap judgments](batch-gap-002.jsonl) · [Batch 003](batch-gap-003.jsonl) · [Batch 004](batch-gap-004.jsonl) · [Batch 005](batch-gap-005.jsonl)

The exporter reconciled 44,544 distinct UUIDs and current catalog names, validated taxonomy membership and pair uniqueness, and atomically replaced `data/labels.jsonl`. It retained 105 eligible legacy evidence labels with a null revision and existing provenance. Seven reviewed legacy Binary artifacts assignments survive the merge, including one operational-only record. The coverage dispositions count a record with any retained label as labeled, while the 85,500 pairs and 1.919 pairs per UUID count topical assignments.

The export SHA-256 is `41935c8cc80849e6f32104f966be218317c02bde95185a736baabd2a97d3fae5`. The coverage receipt SHA-256 is `e27088686b12c68a2842eda175c9e3825fafa9bbf8573f00553d91123b69d151`. The current refresh reads `data/labels.jsonl` for composition, and the Rails controller serves coverage from the active snapshot. Lane 1377 owns making the integration coverage receipt available there and activating the refresh. [Coverage receipt](coverage.json)
