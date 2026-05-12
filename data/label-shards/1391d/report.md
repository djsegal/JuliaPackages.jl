Labeled — 996 of 1,000 reviewed UUIDs
Insufficient evidence — 0
Pending taxonomy — 4
Fresh blind agreement — 15/50 exact subject sets (30%). Stop.
Last pushed batch commit — `c4eeaaab345cab7662b4b08c404079eb82d434aa`

The recall pass added 237 cited pairs across 197 UUIDs. All 1,671 earlier pairs survived, and the lane validator passed all 1,000 records. The standalone `xkbcomp` command gave one previously held record a topical pair. The existing input-device taxonomy proposal still applies. The required pass is documented in [LABELING.md](../../../docs/LABELING.md#required-recall-pass).

The review walked all 15 subjects with candidate lists from package documentation, public exports, and exact JLL products. The pass checked each addition against its cited lines. Full package-local files came from 692 verified release archives, including documentation for 409 UUIDs. The fetcher recovered a public package-local file for each of the 37 additional fetch targets. Candidate discovery used term matching and retained source excerpts where fuller files were unavailable. That limits the pass's ability to recognize capabilities described in unfamiliar terms. Sandia had 242 GiB free before validation.

The [blind check](spotcheck-003.json) drew 50 labeled UUIDs with Python seed 1393 from 896 eligible UUIDs in ascending UUID order. It excluded both earlier 50s. One tool-free `gpt-6.2-astra` call received the ruling, taxonomy, and package evidence inline. Its packet included source lines from all 13 recall additions sampled. Astra and the lane shared 80 pairs, with 95 Astra-only and 10 lane-only pairs. Precision was 0.889, recall 0.457, and exact pair sets matched for 9 of 50. Scoring the earlier labels against the same grades gives 13/50 exact subject sets, 0.909 precision, and 0.400 recall. Ten of the 13 sampled additions matched Astra.

- Secondary capabilities still went unlabeled. SnpArrays exports PLINK compression and decompression. QUBOTools documents query methods. MakieControlPlots documents saving and reloading plot settings and animating particle systems.
- Reader scope differed for wrapped products and prospective features. Astra assigned Language bindings to RDKit_jll, whose upstream README advertises Python bindings while the packet's exact product declaration names a C FFI library. It assigned Deep learning to Polynomials4ML, whose README presents neural networks as a possible application of its basis layers.
- Adjacent taxonomy pairs still diverged. The lane labeled Data frames for CrystalInfoFramework and TulipaIO, while Astra labeled Tabular interfaces. Both packets describe DataFrame output. The Multi-label rule calls for a documented interface feature before assigning the interface pair.

Data and I/O and Statistics and machine learning each accounted for 19 Astra-only pairs. Mathematics accounted for 14, and Developer tools 11. JLLs accounted for 11 of the 95 Astra-only pairs. The counts measure reader disagreement. The examples above were checked against the packet.

Agreement fell below the 70% stop threshold and the 80% continuation gate. Batches 001–005 cover 1,000 of the frozen shard queue's 21,134 UUIDs. The remaining 20,134 UUIDs are pending.
