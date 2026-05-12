Labeled — 995
Insufficient evidence — 0
Pending taxonomy — 5
Fresh blind agreement — 28/50 exact subject sets (56%). Stop.
Last pushed batch commit — `0efb5fb273fe9af01060ba78a3bcce591f3f7849`

The 56% result fell below the 70% stop line and the 80% continuation gate. Batches 001–005 cover 1,000 of 21,134 queued UUIDs. The other 20,134 remain pending. The validator passed all five batches, and Sandia had 243 GiB free at validation.

The owner’s ruling and evidence-first procedure are in [LABELING.md](../../../docs/LABELING.md). The [frozen adjudication](adjudication.jsonl) resolves all 70 disputed pairs across 32 of 50 packages. Of 66 Astra-only pairs, 59 were lane omissions and 7 were Astra over-labels. All 4 lane-only pairs were over-labels. The re-review inventoried evidence for all 1,000 UUIDs from retained README and documentation passages, module exports, and wrapped-product records. It added 202 pairs and removed 4 across 127 UUIDs. The five taxonomy holds cover input-device support. The retained packets contain excerpts, so the inventory reflects the available source coverage.

The [fresh check](spotcheck-002.json) sampled 50 from 945 eligible labeled UUIDs in ascending UUID order with Python seed 1392. It excluded all 50 frozen UUIDs. Astra received the ruling, taxonomy, and source evidence without lane grades. The first call produced no grades because its packet reader required interactive approval. A fresh call graded identical evidence delivered inline. Two Astra calls were used.

The fresh check matched 15/50 exact pair sets. There were 77 shared pairs, 66 Astra-only pairs, and 5 lane-only pairs. Pair precision was 0.939 and recall was 0.538 against the blind grade. Replaying the pre-repair labels against this same grade yields 26/50 exact subject sets and 14/50 exact pair sets. The repair moved those scores to 28/50 and 15/50.

The 66 Astra-only pairs included 17 for JLL packages and 49 for other packages. Developer tools accounted for 16, Mathematics for 11, and Data and I/O for 10. Forty-six Astra-only pairs fell on packages with a subject-set mismatch. The disagreements include these classes.

- Wrapped products with distinct capabilities. The exact LLVM utilities wrapper declares standalone profiling, coverage, and debugging tools. Clp provides a standalone command as well as a library.
- Secondary public APIs. CryptoMarketData documents candle streaming and DataFrame output. UnROOT documents a unified table and iteration interface for LazyTree.
- Adjacent taxonomy pairs and scope boundaries. OpenJPEG documents JPEG 2000 compression, which overlaps its Image formats label. ColorQuantization documents K-means as a palette extraction method. AbstractStorage documents one abstraction across disk and cloud backends. These cases expose where readers assign a method, format, or backend its own subject.

The fresh counts measure reader disagreement. Only the frozen pairs were adjudicated. The next distinguishing check is to resolve the fresh scope disagreements against source lines, then test the resulting taxonomy guidance on a new sample. The pending queue matches the original shard population after removing the 1,000 recorded UUIDs.
