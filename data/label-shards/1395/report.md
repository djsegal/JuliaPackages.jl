- **Keep gpt-6.2-astra.** Test F1 rose from 0.793 to 0.806, a gain of 0.013 against the required 0.030.
- Test precision changed by +0.0002 and recall rose by 0.0234. Both cleared the 0.020 loss limit.
- Dev F1 was 0.831 for 6.2 and 0.829 for 6.3. Both models completed both 200-UUID cohorts.
- On 100 test UUIDs, two 6.3 passes agreed on 89 exact label sets. Pair overlap F1 was 0.920.
- A 50-UUID 6.3 call took a median 69.3 seconds and used the equivalent of 6.77 Codex credits ($0.271 at the Standard USD rate).

## Frozen-rule scores

| Cohort | Model | Precision [95% CI] | Recall [95% CI] | F1 [95% CI] | TP / FP / FN |
| --- | --- | --- | --- | --- | --- |
| Dev 1394 | gpt-6.2-astra | 0.847 [0.795, 0.898] | 0.815 [0.760, 0.869] | 0.831 [0.787, 0.874] | 172 / 31 / 39 |
| Dev 1394 | gpt-6.3-astra | 0.833 [0.779, 0.883] | 0.825 [0.771, 0.876] | 0.829 [0.784, 0.870] | 174 / 35 / 37 |
| Test 1395 | gpt-6.2-astra | 0.827 [0.775, 0.879] | 0.762 [0.707, 0.816] | 0.793 [0.751, 0.834] | 163 / 34 / 51 |
| Test 1395 | gpt-6.3-astra | 0.828 [0.775, 0.881] | 0.785 [0.733, 0.837] | 0.806 [0.764, 0.846] | 168 / 35 / 46 |

| Paired change (6.3 minus 6.2) | Precision [95% CI] | Recall [95% CI] | F1 [95% CI] |
| --- | --- | --- | --- |
| Dev 1394 | −0.0148 [−0.0525, +0.0204] | +0.0095 [−0.0235, +0.0413] | −0.0023 [−0.0333, +0.0269] |
| Test 1395 | +0.0002 [−0.0338, +0.0365] | +0.0234 [−0.0095, +0.0563] | +0.0126 [−0.0145, +0.0398] |

The decision uses test point estimates against the same-session control. 6.3 added five true positives and one false positive, so recall drove the gain. The F1 point estimate fell below the predicted +0.020 to +0.050 range. The earlier 6.2 run scored test F1 0.801, 0.008 above the same-session control. Against that earlier run, 6.3 gained 0.005 F1. [1394 report](../1394/report.md)

Each scoring call reproduced the archived 200-UUID prompt byte for byte, including the verified prompt, taxonomy, strict rubric, and packet order. The packet-file hashes matched the frozen gold receipts. Both models used the same Codex CLI 0.177.4 packet-reader route, medium reasoning, and fresh sessions on December 13, 2026. All 800 grades passed production validation, and no call used tools. The completion receipts record the requested model IDs. The CLI transcript supplies no separate backend model ID. [Dev gold](../1394/development.json) · [Test gold](../1394/test.json) · [Frozen selection](../1394/selection.json) · [Strict rubric](../1394/judgment-rubric.md)

Scoring kept all high-confidence pairs, or the strongest pair when none was high confidence. It micro-averaged topical pairs against the frozen majority gold and used 10,000 percentile bootstrap draws of UUIDs, with seed 1392. Both models used the same UUID draws for paired differences. These intervals reflect variation across UUIDs conditional on the observed model calls. [Filtered predictions and call receipts](results.json)

## 6.3 repeatability and cost

Two fresh passes used the first 100 UUIDs in the frozen test draw, in two identical 50-UUID batches per pass. Exact topical-set agreement was 89/100 [95% CI 0.830, 0.950], including 37 UUIDs with two empty sets. Micro pair F1 between passes was 0.920 [0.869, 0.963].

| Pass / batch | Wall seconds | Uncached input tokens | Cached input tokens | Output tokens | Standard credits | Standard USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 / 1 | 73.4 | 18,920 | 7,424 | 3,408 | 7.27 | $0.291 |
| 1 / 2 | 66.8 | 15,868 | 7,424 | 3,085 | 6.33 | $0.253 |
| 2 / 1 | 71.7 | 18,917 | 7,424 | 3,351 | 7.21 | $0.288 |
| 2 / 2 | 66.6 | 15,867 | 7,424 | 3,091 | 6.34 | $0.254 |
| Median | 69.3 | 17,392.5 | 7,424 | 3,221 | 6.77 | $0.271 |

Wall time covers the packet-reader invocation through CLI completion. Cost applies published Standard Codex rates to measured token counts. The subscription route reports token usage and does not itemize charges or allowance drawdown per call. [OpenAI credit rate card](https://help.openai.com/en/articles/11481834-chatgpt-rate-card-business-enterpriseedu-credit-based-pricing) · [OpenAI USD rate card](https://help.openai.com/en/articles/20001415-chatgpt-rate-card-enterprise-token-based-pricing)
