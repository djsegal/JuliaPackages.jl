Pilot — 1,000 validated and pushed. Astra labeled 974, recorded 21 evidence holds and five taxonomy holds, and had zero judge failures.
Fable — 0.465 pair precision, 0.989 pair recall, 13/50 exact subject sets.
Gate — stopped. Precision fell below 0.75.
Shard 0–7 — 20,137 UUIDs remain after the pilot.
Last pushed label batch commit — `825ca5a`.

Twenty tool-free Astra calls graded 50 UUIDs each. The pilot reused retained source excerpts, with up to 92 passages per package, plus available Project metadata and descriptions. The 1391e judgment rules were preserved and the Astra output schema added citation IDs, rationales, and confidence. Every accepted citation resolves to a source line or passage supplied for that package. Relative to the prior labels, 827 packages changed pair sets, with 2,051 pairs added and 136 removed. [Pilot diff](pilot-diff.json).

One tool-free `claude-fable-5-2` call graded the seed-1394 sample blind from the same package evidence. The 50 were drawn from 850 eligible pilot UUIDs after excluding 150 previously sampled UUIDs. The judges shared 87 pairs, with 100 Astra-only and one Fable-only. Exact pair sets matched for 6 of 50. The judgments differed on 44 packages. [Fable receipt](crosscheck-001.json).

- **Astra-only pairs in subjects both judges assigned (41).** OptimizationNLPModels added Automatic differentiation for its selectable backend. SparseIR added Integral transforms for its spectral basis map. SlidingDistancesBase added Dimensionality reduction for sliding PCA. ImageEdgeDetection added Computer vision for subpixel edges and orientations. PlyIO added Streams for its Julia IO read/write methods.
- **Astra-only pairs in subjects Fable omitted (59).** DSSP_jll added Command-line tools for its `mkdssp` executable. OpenBLASConsistentFPCSR_jll added SIMD vectorization for its AVX-512 kernels. DePPA added Language bindings for documented Python integration. DiffEqParamEstim added Statistical inference for parameter estimation from observations. SVR added Serialization for saving trained models.
- **Fable-only pair (1).** BBI gained Biological data analysis alongside Scientific file formats. Its packet describes shared code for bigWig and bigBed.

The disagreements include differences over whether implementation methods, interfaces, and wrapped-product features qualify as distinct package purposes. The pair counts measure agreement with Fable. The gate ends this run after the pilot.
