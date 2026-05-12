Astra exact subject-set agreement — 94%, 96%, 94%.
Consensus gold — 173 pairs across the seed-1393 sample of 50.
Current lane — 16/50 exact subject sets, 0.889 precision, 0.462 recall.
Reading pass — 31/50 exact subject sets, 0.911 precision, 0.769 recall.
Stop — recall trailed mean judge recall by 0.199. Rollout and seed-1394 verification were conditional on passing.

| Candidate | Reference | Exact subject sets | Pair precision | Pair recall |
| --- | --- | ---: | ---: | ---: |
| Astra 1 | Astra 2 | 47/50 | 0.943 | 0.988 |
| Astra 1 | Astra 3 | 48/50 | 0.954 | 0.960 |
| Astra 2 | Astra 3 | 47/50 | 0.976 | 0.937 |
| Current lane | Three-Astra gold | 16/50 | 0.889 | 0.462 |
| Reading pass | Three-Astra gold | 31/50 | 0.911 | 0.769 |
| Astra 1 | Astra 2 + Astra 3 + current lane | 47/50 | 0.920 | 0.976 |
| Astra 2 | Astra 1 + Astra 3 + current lane | 48/50 | 0.964 | 0.953 |
| Astra 3 | Astra 1 + Astra 2 + current lane | 47/50 | 0.925 | 0.976 |

The two fresh Astra runs used the original inline brief and evidence byte for byte. The reader wrapper supplied the packet directory in its preamble. Both completed in separate ephemeral contexts with zero tool calls. The wrapper recorded the requested model as `gpt-6.2-astra` at medium effort. The result uses pair counts pooled across packages and a two-vote majority for each reference with three inputs. [Per-package grades, references, and hashes](consistency.json).

The reading pass started from the current lane labels. It reviewed the packet for each package by taxonomy subject, using the retained fuller source where available. It froze 56 cited additions across 30 packages before scoring. The gold included 53 additions. Forty gold pairs remained absent, including editor and source-analysis uses of the PTX grammar and the documented Gaussian process interfaces in MLJScikitLearnInterface. Other disagreements still require adjudication. For example, the Polynomials4ML packet frames equivariant neural networks as a possible application, and the CrystalInfoFramework packet describes DataFrame output from a CIF loop. [Frozen reading decisions](reading-1393.jsonl).

Mean judge recall against the separate majority references was 0.968, which set the recall floor at 0.918. The reading pass cleared 0.90 precision. Its 0.199 recall deficit exceeded the 0.10 stop line. Against the shared three-Astra gold, mean single-judge recall was 0.977. The prediction of below-70% judge agreement failed on this packet. The prediction of judge-level reading recall also failed. [Continuation gate](../../../docs/LABELING.md#consensus-continuation-gate).

The lane validator passed all 1,000 records, including 996 labeled records and four taxonomy holds. Sandia had 243 GiB free. Queue work stopped at the seed-1393 result.
