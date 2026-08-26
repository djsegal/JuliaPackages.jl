Re-attempted all 2,049 evidence holds and validated and pushed 41 replacement batches.
New topical labels cover 428/2,049 UUIDs (20.9%) and 889 package/pair assignments. The 60% prediction missed.
Remaining dispositions include 1,591 evidence holds and 30 taxonomy holds.
Blind gold on 50 newly labeled UUIDs scored precision 0.537 and recall 0.879.
Stop rule triggered. The stop floors were precision 0.70 and recall 0.85.

# 1391o Source evidence recovery

The 2,049 UUIDs came from the no-public-evidence rows in the 1391n batches. The six counts in the earlier report sum to the 2,273 initial evidence holds. The table uses the cause on each of the 2,049 actual replacements.

| Prior cause | Re-attempted | Labeled | Evidence hold | Taxonomy hold |
| --- | ---: | ---: | ---: | ---: |
| No README | 538 | 125 | 401 | 12 |
| Empty or non-descriptive README | 556 | 174 | 370 | 12 |
| External docs | 209 | 16 | 191 | 2 |
| Wrapper-only JLL | 283 | 111 | 169 | 3 |
| Registry or catalog only | 434 | 0 | 433 | 1 |
| Origin unavailable | 29 | 2 | 27 | 0 |

## Evidence

Static packets cover module and public API docstrings, declaration groups, source paths, and opening excerpts from the docs index, up to five example files, and up to four test files. The docstring budget was 40 lines each and 400 per package. Files were read at a pinned release tree or Git commit. Local Project UUID and name matched when attributing source. Where local copies were unavailable for the README causes, the pass also tried pinned public source, including read-only archive responses. Label citations give the file, line, and revision.

Registry-only and unavailable-origin recovery checked the current registry coordinates, nominated release archives, mirror paths, and the on-disk verified tranche ledger. The follow-up found 20 additional packets with source text.

The Yggdrasil pass checked all 283 JLLs and read 233 attributable recipes. 201 UUIDs had an HTTP 200 on an upstream candidate. This count includes pages that did not establish product use. JLL labels cite both the originating source declaration or product recipe and the upstream text used for judgment.

Citation replay matched all 889 topical citations and 242 JLL recipe citations to the source packets.

The docs pass recorded a successful HTTP response for 53 of 209 UUIDs, including 6 with two or more successful pages. It tried the docs index and up to five same-site top-level links with excerpts grounded in response lines and SHA-256 body hashes. A successful response could still contain a login screen, an index shell, or insufficient scope.

Sandia retained 196.6 GiB free at close. The lane ran static reads with no Julia processes or package execution. Mirror and census reads were read-only.

## Blind gold

Seed 1402 sampled 50 from 414 eligible UUIDs with new topical labels. It excluded 14 UUIDs seen in prior gold samples. Sol, Gemini, and Grok each graded the same inline packet in a fresh call with production labels hidden. Sol froze first, and a pair needed two votes. Gemini and Grok supplied the other two families.

Production matched 51 pair assignments, added 44, and missed 7. Exact pair sets matched 19/50 and exact subject sets matched 23/50.

The compacted evidence packet and the owner source-evidence ruling were identical across seats. Production used the verified prompt with that ruling and the verified high-confidence sibling filter. The independent grades were scored without the production filter.

Replay records and scoring with python3 data/label-shards/1391o/validate.py --complete. The receipt preserves the frozen sample, dispositions, and disagreements. [Gold receipt](gold-001.json)

The scorer corrected 1 one-character UUID transcription error with all 49 other rows in order. The gold receipt records the returned UUID, supplied UUID, and row position.

## Gold disagreements

Extra production pairs include AirChem (Data and I/O / Scientific file formats), AirChem (Earth and environment / Weather), FastFibration (Algorithms and data structures / Network algorithms), Meris (Data and I/O / Datasets), Experiments (Statistics and machine learning / Probability distributions).

Pairs production missed include FunctionalScenes (Statistics and machine learning / Bayesian inference), Solutions (Education and applications / Examples and tutorials), DashObservable (Web and interoperability / Web applications), VPECore (Visualization / Graphics rendering), SProcess (Economics and society / Operations research).
