Shard 0–7 — 2,536/2,536 former holds reviewed and validated in 51 batches.
Evidence holds labeled — 183/2,273 (8.1%), including 0 metadata-only.
Dispositions — 2,261 terminal, 275 pending taxonomy.
Blind gold — precision 0.833, recall 1.000 over 50 UUIDs and 5 consensus pairs.
Taxonomy proposal — 10 candidate subcategories.

## Outcomes

| Former hold | Package evidence | Metadata only | No public evidence for an existing pair | Pending taxonomy |
| --- | ---: | ---: | ---: | ---: |
| Evidence | 183 | 0 | 2,049 | 41 |
| Taxonomy | 29 | 0 | 0 | 234 |

The 70% evidence-label prediction missed. Missing, non-descriptive, or unattributable sources account for many of the remaining holds. Some public material consists of scaffolding, generic wrapper documentation, or files with no usable package-purpose claim. Metadata-only labels require a specific supported use, low confidence, and a source record. Project dependencies were context.

The taxonomy draft gives definitions, member UUIDs, and nearest existing pairs. 275 packages still have a cited purpose with no supported pair in the frozen taxonomy. Their batch records preserve the taxonomy hold. Full terminal acceptance therefore remains open. [Taxonomy proposal](taxonomy-proposal.md)

## Evidence causes

| Observed cause | Evidence holds |
| --- | ---: |
| No README found | 555 |
| Empty or non-descriptive README | 602 |
| Documentation on an external site | 250 |
| Wrapper-only JLL | 369 |
| Origin unavailable | 29 |
| Registry or catalog only | 468 |

Registry or catalog only covers records with no attributable origin, including unresolved origins. Where candidate origins agreed on a verified module or README blob, shared text could support purpose without choosing a publisher. The follow-up pass added shared text for 55 unresolved-origin packages and upstream text for 12 JLLs. The README category includes files with only badges, a title, placeholder text, or no usable purpose. Git reads used pinned files or trees and no Julia processes. Sandia had 220 GiB free at close.

HTTP and file attempts are in the batch records. A separate static audit verified 521 registry entries across 508 UUIDs. None declared a package description. [Registry file attempts](registry-audit.jsonl)

## Blind check

Seed 1401 selected a fresh 50 from sorted former-hold UUIDs before production grading. Sol froze first. Fable and Astra independently read the same inline packet with the production labels hidden. Each judge made one call and used zero tools. The sample predates the separate shared-blob and wrapped-source recovery on later batches.

The two-vote gold contains 5 package/pair assignments. Production matched 5, added 1, and missed 0. Exact pair sets match 49 of 50 UUIDs, and exact subject sets match 49 of 50. Precision and recall clear both predictions and the stop floors. The five-pair denominator limits the precision and recall estimates. [Gold receipt](gold-001.json)

Production used the verified prompt and sibling filter, with 51 batch calls and 0 solo validation retries. [Verified prompt and filter](../1391h/VERIFIED)
