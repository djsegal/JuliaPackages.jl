Sol independently graded all 428 frozen Astra packets.
Agreement kept 680 of 889 pairs across 376 UUIDs.
Dev 50 scored precision 0.649 and recall 0.828.
Fresh gold 50 scored precision 0.624 and recall 0.869.
Precision triggered the stop rule. The 2,324 validated candidate replacements are audit evidence only.

# 1391p Two-judge agreement

The filter intersected Astra's 1391o assignments with Sol's frozen judgments. Sol saw each original package packet, including the 1391o corrections, with the verified browse-test prompt and the same owner evidence ruling. The agreement receipt records 13 tool-free Sol calls. The default route returned an authentication error before producing any grade. The approved project route supplied the frozen judgments. [Agreement receipt](agreement.json)

Each retained pair keeps the Astra citation. Sol-only pairs stay in the audit evidence. A JLL topical pair requires wrapped-product documentation, so a recipe-only citation supplies attribution without a topical vote. The independent Sol grades received no additional confidence or sibling filter. [Sol judgments](reviewer-b-judgments.jsonl)

The 2,324 replacement records cover 2,049 evidence cases re-attempted in 1391o plus 275 remaining 1391n taxonomy holds. The other 212 former holds already had 1391n labels. The resulting dispositions are 588 labeled and 1,948 `no_public_description`. The latter records preserve source attempts and prior taxonomy findings where available.

## Gold

| Sample | UUIDs | Matched pairs | Extra pairs | Missing pairs | Precision | Recall | Exact pair sets | Exact subject sets |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1391o dev | 50 | 48 | 26 | 10 | 0.649 | 0.828 | 26 | 30 |
| 1391p fresh | 50 | 53 | 32 | 8 | 0.624 | 0.869 | 22 | 32 |

Seed 1403 sampled 50 from 321 eligible filtered UUIDs after excluding earlier gold samples. Sol froze first. Gemini and Grok judged the same inline evidence with all production labels hidden. Each topical gold pair needed two of three votes. The receipt records prompt and packet hashes, any excerpt compaction, any output normalization, and each disagreement. [Fresh gold](gold-001.json)

The fresh result missed the precision 0.75 and recall 0.85 prediction. It fell below the precision 0.70 integration floor.

Extra pairs include U1Series (Statistics and machine learning / Monte Carlo methods), U1Series (Statistics and machine learning / Regression models), ACEfrictionCore (Mathematics / Polynomials), Infernal_jll (Life sciences / Biological data analysis), CUDA_full_jll (Developer tools / Build and deployment).
Missing pairs include Jacket (Developer tools / Parsing and pattern matching), capnproto_jll (Web and interoperability / Networking), IMLikelihood (Life sciences / Phylogenetics and pedigrees), IMLikelihood (Life sciences / Population biology), CausalModelsExercise (Statistics and machine learning / Statistical inference).

Replay the validation and scores with `python3 -B data/label-shards/1391p/validate.py`. The coverage page behavior is specified in the labeling guide. This lane changed the review data and guide within the assigned paths. [Labeling guide](../../../docs/LABELING.md#agreement-for-source-derived-topical-labels)
