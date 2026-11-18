# Labeling

The current taxonomy has independent subjects for mathematics, statistics and machine learning, algorithms and data structures, data and I/O, developer tools, visualization, signals and imaging, and web and interoperability. Domain subcategories describe a package's purpose. A package can appear under multiple subjects and multiple subcategories. The current checked-in records cover the labels with direct evidence, and missing records indicate pending review.

`label_review.tsv` records human-readable judgments against package README evidence. The exporter adds the README URL and Git blob hash from the cached host response. A registry record with the JLL package suffix and a dependency on the registered JLLWrappers or LazyJLLWrappers UUID earns a separate operational label. Its evidence records the registry revision and dependency ranges that establish packaging history. Exact release archives can additionally identify the source format, declared platforms, and products shared across platform declarations. The wrapped library's subject requires a separate review.

## Evidence sources

Source code is package-local evidence: module and function docstrings, exported names grouped by purpose, `examples/` and `test/` content, and `docs/src/`. Read files only; never run package code.

## Multi-label rule

A package gets a category/subcategory pair when its own docs, README, exports or exact wrapped product present that capability as something a user would come to the package for. Interface conformance alone (implements Tables.jl, AbstractArray, plotting recipes for its own types) is not a label unless the package documents it as a primary feature. JLL packages take the pairs of the wrapped library's documented capabilities. Dependencies stay context only.

Before assigning pairs, inventory capabilities from the package's documentation index headings and README feature lists. Group exported names by purpose and look up unfamiliar names in the package source. For JLLs, match the exact declared products to the upstream documentation and inventory the capabilities those products provide. Compare each inventory entry with the taxonomy, record every supported pair, and cite the source lines that establish it.

- Trajectories exports `interpolate`, `Linear`, `Left`, and `Right`, so it earns Mathematics / Interpolation. Its README mentions Tables.jl compatibility as conformance for its trajectory type, so the interface mention adds no pair.
- Avro presents its column and row APIs as a feature and documents projection, typed decoding, and bounded-memory streaming. It earns Data and I/O / Tabular interfaces and Data and I/O / Streams, alongside its serialization capability.
- HYPRE_jll ships HYPRE, whose README advertises sparse solvers for massively parallel computers. It earns Developer tools / Parallel computing alongside Mathematics / Numerical linear algebra. The package's MPI dependencies supply context for these claims.

For the source lines and decisions, see the [frozen-sample adjudication](../data/label-shards/1391c/adjudication.jsonl).

Give a pair only if a user browsing that subcategory, looking for a package to use, would be glad to find this one listed there. That means the package's docs or README present the capability as something to use it for. The following do not count by themselves: methods used internally, data structures used internally, file formats touched only in passing, the implementation language, the wrapper mechanism, generic statistics on its own outputs, or the domain of its example data. `Language bindings` applies only when the package's purpose is exposing another language's library. `Examples and tutorials` applies only when the package's purpose is examples. JLLs take the pairs of the wrapped library's documented uses under the same test.

## Historical spot check

Eleven additional names were reviewed against their READMEs before checking the old curated table. Eight had a historical row. Six of eight agreed at the subject level after mapping old API, DevOps, Optimization, and Probability & Statistics headings to the current equivalents. Three of eight agreed at the subcategory level after mapping Python to language bindings, Regression to regression models, and Densities to density estimation. Three packages had no old label to compare. OffsetArrays and CategoricalArrays were broad mathematics matches historically and now describe array representations. The old Integral Equation label for ForwardDiff and the Packaging label for Compat also differ from the current README evidence.

This small, purposeful sample measures consistency with an older snapshot. It does not estimate catalog-wide precision or recall.

## Taxonomy and direct declarations

`data/taxonomy.toml` reserves subjects for scientific domains and application areas. The exporter checks every assigned category and subcategory against that file. A narrow declaration rule records the opening README line number when a package directly names one of the supported purposes. These medium-confidence records remain distinct from human README judgments and from binary packaging evidence. Packages without a supported, attributable claim stay in the review queue.

## December 10, 2026 package judgments

Reviewed 260 records by UUID. The evidence packets combined forge descriptions and documentation pointers, current public README text or an archived README matched by package and repository, and the forward and reverse dependency names. For the 21 sampled records lacking both a description and a README, the fetch pass queried public repository content, then tried the versioned Julia package-server archive where available. It returned text for 17 records. Metadata-only assignments carry low confidence and the fetch outcome. The three records with insufficient evidence have an explicit review state and no topic claim. README identifiers and linked documentation are source locators. A listed documentation URL does not imply a separate reading of the linked website.

High confidence generally indicates a package's own README supports the stated purpose. Medium confidence covers specific descriptions, corroborated metadata, and inferred upstream purpose for autogenerated JLLs. The binary-artifact label continues to use registry evidence when available. Generic JLL README text does not by itself establish the wrapped library's subject. Label assignments use the package's own purpose. Incidental dependencies, including plotting and automatic differentiation used in examples, do not earn labels.

### Taxonomy revisions

- Added Security / Cryptography for cryptographic packages. Added Algorithms and data structures / Hashing for noncryptographic hashing after the held-out comparison classified FNVHash as cryptography.
- Added Text processing, Caching, Data querying, and Filesystems under Data and I/O for Hangul, CacheVariables, Query, and FilePaths.
- Added Parsing and pattern matching, Graphical interfaces, Parallel computing, Command-line tools, Julia language utilities, Logging and observability, Compilers and interpreters, System administration, General utilities, and Formal verification under Developer tools. The sample contained tools implementing each of these functions, including Rematch, ImGuiNodeEditor, CheapThreads, ArgParse, WhereTraits, WandbMacros, JuliaInterpreter, vmtouch, MiscUtils, and NeuralVerification.
- Added Computational meshes, Approximation theory, Numerical arithmetic, Interpolation, Tensor computations, Information theory, Root finding, and Abstract algebra under Mathematics. These describe the primary operations in FinEtoolsTetsFromTris, ApproxFun, ErrorfreeArithmetic, XESMF, NDTensors, HadaMAG, Roots, and Dendriform. NamedDims, ArrayInterface, and ChunkedArrays use Array representations because their scope is array behavior.
- Added Machine learning, Monte Carlo methods, Markov models, Probabilistic programming, and Gaussian processes under Statistics and machine learning for NeuroTreeModels, ParallelTemperingSamplers, ProfileHMMs, AbstractPPL, and Stheno.
- Added Image reconstruction and Video processing to Signals and imaging for MRICompress and GStreamer. Added Web applications under Web and interoperability for sites and web front ends such as DojubogaWeb.
- Added Thermodynamics to Physical sciences for Psychro and ThermoAmounts. Added Neuroscience, Phylogenetics and pedigrees, and Health informatics under Life sciences for BrainWave, PhyloNetworks, and FHIRClientXML.
- Added Weather under Earth and environment for meteorological records and tools such as MetOfficeStationData. Added Psychometrics and Game theory under Economics and society for RIrtWrappers and CorrelatedEquilibria.

### Blind 200-record check and 60-record curated holdout

The random sample was drawn without replacement from sorted catalog UUIDs using Python's seeded sampler with seed 13771377. The curated holdout used seed 1377 after matching historical name and repository owner, excluding the random sample and previously hand-reviewed names. Both sets were judged with the prior labels hidden. The scores below use the frozen judgments before corrections from comparison. Exact agreement requires identical label sets. Historical headings without a meaningful subcategory translation were scored at subject level only. The older curated list is a comparison set and may omit secondary subjects.

| Comparison | Packages | Exact sets | Matched labels | Extra labels | Missing labels |
| --- | ---: | ---: | ---: | ---: | ---: |
| Prior catalog against blind review, subjects | 200 | 8 | 20 | 0 | 301 |
| Prior catalog against blind review, category and subcategory pairs | 200 | 3 | 20 | 0 | 339 |
| Review against old curation, subjects | 60 | 21 | 49 | 44 | 15 |
| Review against old curation, category and subcategory pairs | 50 | 10 | 34 | 54 | 20 |

The prior catalog labeled 20 of the 200 sampled packages. All 20 claims matched the blind grade, and the grades identified 339 missing pairs. Three exact pair sets were empty on both sides. The held-out review recovered 49 of 64 historical subjects and 34 of 54 comparable historical pairs. The biggest recurring discrepancy was that the old headings grouped general array representations and sequence utilities with numerical linear algebra. The reviewed records use their documented operations. Luxor is a drawing package in the current evidence and was historically grouped under computer vision. The original agreement figures are preserved after correcting the noncryptographic FNV hash category.

The frozen sample UUIDs, grades, crosswalk, and score receipt are on Sandia under `data/julia-ecosystem/maintenance/labeling-1377b/`. These results measure the prior checkpoint and the held-out historical comparison. The first 260-record review batch is included in the live labels.

## Second December 10, 2026 batch

Reviewed 200 previously unlabeled packages in order of recent Julia package-server requests. Package evidence includes 12 public README or source responses fetched to resolve sparse descriptions and distinguish packages in monorepos. Some files, such as the CPUSummary README, contain mainly badges. Those judgments relied on package identity and dependency context and carry medium confidence.

- Added Sorting algorithms under Algorithms and data structures for SortingAlgorithms.
- Added Missing values, Compression, Streams, File format interfaces, and Tabular interfaces under Data and I/O. Missings, CodecZlib, TranscodingStreams, FileIO, and Tables demonstrate these distinct purposes.
- Added Configuration, Compilation latency, Memory management, SIMD vectorization, Debugging, and Functional programming under Developer tools. Preferences, PrecompileTools, ManualMemory, LoopVectorization, ExceptionUnwrapping, and CompositionsBase provide direct examples. SIMD and SIMDPirates now use SIMD vectorization.
- Added Numerical differentiation, Polynomials, and Distance metrics under Mathematics for FiniteDiff, Polynomials, and Distances. FiniteDiff computes differences between evaluations. ChainRulesCore concerns derivative propagation and continues to use Automatic differentiation.
- Added Statistical software interfaces and Random number generation under Statistics and machine learning for StatsAPI and StableRNGs. StableRNGs also supports repeatable testing.
- Added Color representation under Signals and imaging for ColorTypes and Colors. Added Transport security under Security for OpenSSL and MbedTLS.

## Third December 10, 2026 batch

Reviewed 200 additional packages in descending request order. Fetched public package-local evidence for sparse records and for packages in shared repositories, using README files, documentation indexes, and module source. The root description of OrdinaryDiffEq or Makie applies to the whole project. For subpackages, their local source and role drove the judgment. For example, CairoMakie produces static graphics, while ComputePipeline evaluates reactive updates. The evidence records preserve source locators, blob revisions when available, descriptions, dependency context, confidence, and the rationale for each assigned pair.

- Added Dates and times under Data and I/O for TimeZones, TZJData, and Durations.
- Added Reactive programming and Version control under Developer tools for Observables, ComputePipeline, and Git.
- Added Image formats under Signals and imaging for packages whose main operation is reading and writing particular formats, including PNGFiles, QOI, and JpegTurbo.
- Added Graphics rendering and Animation under Visualization for rendering backends, compositors, and animation systems, including Cairo, MathTeXEngine, and Animations.
- Added Clustering and Dimensionality reduction under Statistics and machine learning for Clustering and MultivariateStats.

## Fourth December 10, 2026 batch

Reviewed 200 additional packages by UUID in recent request order. Fetched subpackage READMEs for SciML, Lux, and CUDA repositories. For ShowCases the GitLab endpoint returned HTTP 429 and the package-server route returned HTTP 403. Julia's storage host returned the versioned tree with its README and source. That README established its purpose as customized display methods for Julia values.

- Added Benchmarking under Developer tools for tools that measure and track performance, including PkgBenchmark.
- Added Sequence analysis under Life sciences for biological sequence types and operations, including BioSequences and FASTX.
- Added Templating under Web and interoperability for Mustache and HypertextLiteral, whose main purpose is producing text or markup from data.
- Applied the existing Notebooks topic to tooling that expressly supports Pluto's workbook environment.

## Fifth December 10, 2026 batch

Reviewed 200 additional packages with a focus on frequently requested numerical, statistical, and data-processing tools. Public documentation supplied direct claims for Parquet2 and Thrift2 after GitLab returned HTTP 429 and Julia package storage returned HTTP 403. Thrift2 declares schemas in Julia and its documentation explicitly reports that it lacks a Thrift schema parser, so the review assigned serialization and streams.

- Added Dynamical systems under Mathematics for simulation interfaces and steady-state algorithms.
- Added Datasets under Data and I/O for dataset collections, dependency managers, and platform clients whose purpose is data access.
- Added Cloud services under Web and interoperability for AWS service integrations and cloud-backed data access.
- Added Research workflows under Developer tools for reproducible project organization tools such as DrWatson.
- Added Experimental design under Statistics and machine learning for space-filling sampling designs.
- Added Ocean science under Earth and environment for packages dedicated to seawater and ocean processes.

## Sixth December 10, 2026 batch

Reviewed 200 additional packages. Fetched package-local evidence for sparse and shared-repository records. The UnsafeAtomicsLLVM module establishes its LLVM atomic operations role. Zarr's package-local README documents its storage interfaces, including the S3 store. The shared HDF5 repository description applies to the HDF5 package, while HDF5DocURLs maintains identifiers for documentation links.

- Added Logic programming under Developer tools for Prolog-style tools such as Julog.
- Added Automated planning under Algorithms and data structures for planning systems and PDDL tools, including SymbolicPlanners and PDDL.
- Added Wavelet analysis under Signals and imaging for packages implementing wavelet transforms and filtering.
- Added Identity and access management under Security for authorization policy tooling and identity tokens, including OpenPolicyAgent and JWTs.

## Seventh December 10, 2026 batch

Reviewed 200 additional packages. Recovered IntegrationInterface's explicit purpose from its public README. Package-local READMEs separated WebGL rendering, GeoInterface plot recipes, HDF5 filters, and SciML development tooling from each parent project's broader scope.

- Added Bibliography and citations, Editor integration, and License tooling under Developer tools for packages that handle references, editor protocols, and software license identification.
- Added Reinforcement learning under Statistics and machine learning for POMDP, agent, and environment interfaces.
- Added Crystallography and Orbital dynamics under Physical sciences for crystal symmetry and satellite calculations, including Spglib, Bravais, and SatelliteToolbox propagators.

## Eighth December 10, 2026 batch

Reviewed 200 additional packages. Recovered LatticeCore's versioned README from Julia storage after the repository check returned no readable package text. The README describes a shared interface for simulating physical systems on geometric lattices. It supports multiple lattice geometries and does not limit its purpose to crystallography.

- Added Aerodynamics under Engineering for propeller, turbine, and wing analysis tools.
- Added Category theory under Mathematics for compositional and generalized algebraic interfaces such as Catlab and GATlab.
- Added Radiative transfer under Physical sciences for atmospheric radiation and transport solvers such as RRTMGP.
- Added Graph visualization under Visualization for packages whose core work is laying out and drawing graphs.
- Added Natural language processing under Statistics and machine learning for text analysis tools such as WordTokenizers.

## 1377e continuation

Added 162 individually reviewed UUIDs and 254 package-purpose pairs. The work queue ranks pending UUIDs by observed requests and checks cached blobs and selected release trees. JLL packaging records have their own queue mode. For the frozen comparison, source denominators, and repeatable commands, see [checkpoint 1377e](checkpoints/1377e/data.md).

## 1377f continuation

Topical coverage reached 2,065 UUIDs. Individual reviews covered ordinary packages and JLL purpose, with package-local source, commit or release tree, and line locators. A separate reader graded 12 UUIDs and the frozen comparison records omissions, extra labels, and evidence quality. The changed-evidence queue targets comparable README revisions and exact release trees. See [checkpoint 1377f](checkpoints/1377f/data.md).

## Exact README and documentation packets

`bin/label_queue.py --release-packets` checks the selected registry coordinate, the retained archive checksum, and the package-root Project UUID, name, and blob. A packet can include the README, documented indexes, and up to four local getting-started, usage, quick-start, or tutorial files. It records the Project version separately from the registry version. Review each proposed statement against the pinned file and lines. Unclear purpose, missing identity, and conflicting source remain pending. A package-local example can establish documented use without establishing runtime success. [Checkpoint 1377zr](checkpoints/1377zr/data.md)

## Static include entrypoints

Discovery accepts a single literal `Base.include(@__MODULE__, "...")` shim with a package-source-relative Julia file. The pinned target must start with the package's named module declaration after optional line comments and a plain module docstring. Keep the Project, shim, and target coordinates and retain the target's byte digest. This is static source evidence. Runtime evidence requires a separate census receipt.

EconomicToolkit's pinned Project declares 10.0.0, and its module defines an internal version constant of 2.1.0. The Project version identifies the package declaration. The module docstring and exports identify its economic data client role. PararealGPUBenchmarks remains benchmark-environment evidence. Refusr and WCSRO remain unconfirmed in this sample. The GitHub discovery verifier's ASCII name filter is narrower than Julia's package identifier support. No non-ASCII package candidate appeared in the reviewed frontier.

## GNU Fortran wrappers

The GNU Fortran wrapper's exact JLL manifest declares the compiler executable. The LibGFortran wrapper declares the runtime library and linker spec file. Apply Compilers and interpreters to the compiler, and Runtime libraries to the library. Both retain Binary artifacts. The manifest declares platform availability. A build receipt is required to establish a load or execution. [Checkpoint 1377zze](checkpoints/1377zze/jll-replay.json)

## Git dependencies as discovery leads

Sample a fixed cohort of up to 200 known package repositories with local histories at their cataloged commit. Inspect at most four standalone package or benchmark manifests per repository and cap each read at 512 KiB. Parse TOML without evaluating Julia. Record missing commits, missing files, parse limits, explicit public Git claims, already cataloged UUIDs, distinct candidates, and verified additions. Report embedded notebook manifests as a separate sample.

Keep the consumer UUID, commit, file path and blob alongside the dependency UUID, URL, subdirectory, revision, version and tree. Compare the dependency against the active registry and the catalog by UUID and origin. Require the exact dependency tree and its Project identity, then independently verify the current public Project and named module. Record upstream and fork roles when only the fork supplies the UUID. Hold fixture projects, private URLs, ambiguous origins and unproven source relationships. Use the reviewed discovery stage with one row per verified UUID and origin, a tracked input hash, and a before/after UUID comparison. The guarded unregistered mirror accepts explicitly selected catalog UUIDs within its normal size bands. The package page can link a verified benchmark manifest with its own historical version and tree.

## Required recall pass

After assigning the first label set, review each package again. Walk every top-level category in `data/taxonomy.toml` in order and ask which capabilities a user would come to this package for. Use package-local documentation headings, feature lists, public exports, and documentation for the exact products declared by JLL wrappers. When the packet has excerpts, seek the fuller package-local README and documentation index using `bin/fetch_label_evidence.py` within its existing request limits.

Apply the [Multi-label rule](#multi-label-rule) to each candidate. Add every supported pair with its source line, revision, and rationale. Preserve all earlier pairs during this pass. Record source gaps, validate the resulting batch, and freeze its labels before scoring. Give three independent Astra runs the same ruling and evidence inline with the lane labels hidden.

## Consensus continuation gate

On a fresh blind 50, include a package's category/subcategory pair in the consensus gold when at least two of the three Astra grades assign it. Exclude the operational Binary artifacts pair. Compute pair precision and recall across the sample by counting package/pair assignments. Score each judge against a separate majority reference built from the other two Astra grades and the frozen lane labels, then take the mean of those three recall scores.

Continue only if lane pair precision is at least 0.90 against the three-Astra gold and lane recall against that gold is at most 0.05 below mean judge recall. This replaces the earlier 80% single-grade exact subject-set target. Record exact subject-set agreement alongside the pair scores as a diagnostic. See the [seed-1393 calibration](../data/label-shards/1391e/consistency.json).

## Astra package judgments and Fable gate

For lane A beginning with 1391f, Astra grades 1–50 UUIDs per fresh call. Give the judge the taxonomy and package evidence inline, with prior labels hidden. `bin/review_label.py` accepts JSONL packets with a UUID, name, evidence attempts, optional context, and an evidence array of source line locators, revisions, and text. It checks citation IDs against the supplied lines for each UUID and writes `astra_evidence_review` records. Use one Astra call per group of up to 50 UUIDs. Beginning with 1391k, re-judge a UUID with an invalid grade once in isolation. Record `judge_failed` if its grade still fails validation, and commit the other validated records in the batch.

Before the rollout, give Fable the same inline evidence for a fresh seed-1394 sample of 50 pilot UUIDs, excluding earlier samples and hiding the Astra grades. Count topical package/pair assignments across all 50 to measure precision and recall. Record exact subject-set agreement and all disagreements. Both pair scores must reach 0.85 to continue. A score below 0.75 triggers a stop with examples of the disagreement classes. Repeat the check every 5,000 rollout UUIDs.

## Three-family continuation gate

Beginning with 1391g, apply the browse test to every proposed pair, including during the recall pass. Draw 50 pilot UUIDs with seed 1395, excluding earlier samples. Freeze Sol's grades before exposing the other judges' grades. Give Sol, Astra, and Fable identical inline evidence and the same prompt, with tools unused and production labels hidden. A pair enters gold with at least two votes. For each judge's separate comparison, use the pairs both other judges assign.

## Shard 0–7 continuation gate

The owner ruling of December 12, 2026 supersedes the earlier thresholds for shard 0–7. Continue when production pair precision and recall both reach 0.85 (rule a), or when precision reaches 0.80 and recall reaches 0.90 (rule b). The owner accepts rule b because single judges fall below that threshold and an extra sibling subcategory costs a browsing user little.

Use seed 1395 for development only. Verify the frozen prompt and production filter against a fresh seed-1396 sample of 50 UUIDs, excluding earlier samples. Freeze Sol's blind grade before one Fable call and one Astra call. All three judges receive the same inline evidence and prompt and use no tools. The production filter applies only to production records. Record exact subject-set agreement alongside pair scores.

The `high-confidence-siblings-v1` filter keeps the highest-confidence pair per subject, breaking ties in the original response order. Additional pairs in that subject require high confidence. The browse-test prompt stays at its 1391g revision. [Dev scores and pilot replay](../data/label-shards/1391h/dev.json)

Write `VERIFIED` with the prompt SHA-256 and filter ID after a pass. On seed 1396, precision below 0.75 or recall below 0.85 triggers the kill rule. Report the disagreement classes and provide up to five examples of each.

The 1391k continuation ruling sets the periodic stop thresholds at precision below 0.75 or recall below 0.90. Check 50 fresh UUIDs every 5,000 rollout UUIDs using the prompt and filter in `VERIFIED`. Save each check in `1391h/gold-NNN.json` and pool the pair counts from all fresh checks in `1391h/pooled.json`. Tune the deterministic confidence and sibling filter on all gold sets at integration and apply it to stored grades.

Before recording an evidence hold, attempt to fetch the package-local README and documentation index within the source request limits. For a JLL, also seek the wrapped project's README and record the fetch attempts.

## Agreement for source-derived topical labels

Under the December 13, 2026 owner ruling, a topical pair derived only from package code or upstream text requires two independent judgments. For the 1391o recovery cohort, Sol receives the same frozen evidence packet as Astra, including the source-evidence ruling, and applies the verified browse-test prompt with Astra's labels hidden. Freeze Sol's grades before comparing exact category and subcategory pairs. Retain the Astra citation for each shared pair. For a JLL, the topical claim needs documentation for the exact wrapped product. The registry-backed Binary artifacts label follows its existing operational rule.

For former shard 0–7 holds, record `no_public_description` when review yields no retained topical pair. Preserve the source attempts and any previous taxonomy finding. This state can include public material whose proposed topic did not pass review or whose documented purpose has no pair in the current taxonomy. The coverage page should display **No public description** and count distinct UUIDs in this state from the effective review records. Show that state on the package page in place of inferred topics.

Use the 1391o gold sample for development reporting. Draw a fresh 50 from the filtered labeled UUIDs, excluding earlier samples, and send the same blind packet and prompt to Sol, Gemini, and Grok. A pair enters gold with two votes. The prediction is precision of at least 0.75 and recall of at least 0.85. Stop integration if fresh pair precision is below 0.70. Unfiltered source-derived grades are audit evidence. [Verified prompt](../data/label-shards/1391h/VERIFIED)

The 1391p fresh gold scored 0.624 precision and 0.869 recall and triggered the stop rule. Treat the 1391p candidate replacements as audit evidence. Keep both the unfiltered 1391o labels and the filtered 1391p candidates out of site integration. [1391p report](../data/label-shards/1391p/report.md)

## Catalog-wide integration

The 1392 integration combined 1391n package-evidence resolutions, VERIFIED records from 1391a, 1391i, and 1391l, and legacy human or evidence reviews. The 1394 rollout re-judged the full catalog using the [strict Astra rubric](../data/label-shards/1394/judgment-rubric.md) and the frozen high-or-strongest filter. Each catalog UUID has a strict judgment. The 1393 taxonomy rulings supply the exported dispositions for the previous 180 holds.

The December 16 release candidate reads the existing label export and, when present, the saved gap cache. Routine refreshes must leave missing judgments open. Do not start a pilot, relabel packages or rerun a batch without fresh explicit approval from Daniel. Historical rollout instructions and budget estimates do not grant approval.

The following manual command can submit model work. It is excluded from scheduled refreshes in the candidate. A separately approved run requires an explicitly assigned reader home. Do not switch accounts automatically.

```sh
python3 bin/integrate_labels.py "$catalog" --label-gaps --evidence-root "$evidence_root"
```

The gap pass reads pinned package-local documentation and available verified release evidence. For wrapped products it records the upstream documentation attempt. The earlier scheduled workflow used the strict rubric and checkpointed groups of up to 50 UUIDs under the selected rule. Older installed jobs may still invoke it even with `--local-only`. Verify the installed revision before relying on the candidate behavior. The integration uses `no_public_description` for holds without a supported topical purpose and `pending_taxonomy` for documented purposes awaiting a suitable pair. Registry-backed binary packaging remains an operational label in catalog composition.

The 1392 integration filter is `high-or-strongest`. Keep all high-confidence pairs when a package has any. Otherwise keep its strongest pair, breaking confidence ties in stored order. The eight checks used to select the filter gave tuning-set precision of 0.840 and recall of 0.904. The coverage receipt records the candidates, five gold-set folds, and UUID-bootstrap intervals. [1392 tuning receipt](../data/label-shards/1392/coverage.json)

The seed-1393 spot check measured the deployed labels on 200 fresh UUIDs. Pair precision was 0.514 and recall was 0.930, with 198 matches, 187 extras, and 15 misses. Each judge saw up to ten document lines per UUID plus an attributable catalog description where available. [1393 fresh spot check](../data/label-shards/1393/fresh-scores.json)

Regrading the 191 UUIDs with recovered production evidence raised precision from 0.507 to 0.741 and reduced recall from 0.935 to 0.905 on the same packages. Production packets can include code and upstream material beyond the package page. Use the publisher documentation and description excerpts when judging what a visitor can verify from the page. [1394 paired regrade](../data/label-shards/1394/gold-001.json)

The seed-1395 spot check uses 200 fresh UUIDs. The 1392 labels scored precision of 0.544 and recall of 0.893, with 191 matches, 160 extras, and 23 misses. The frozen Astra rule selected on seed 1394 scored precision of 0.813 [0.759, 0.865] and recall of 0.790 [0.736, 0.842], with 169 matches, 39 extras, and 45 misses. These 95% intervals resample UUIDs. The owner approved the stricter rule for deployment on December 13, 2026 after it fell 0.010 below the recall gate and improved F1 from 0.676 to 0.801. [1394 coverage receipt](../data/label-shards/1394/coverage.json)

Those numbers describe the rule's selection run, not the deployed rows. The rollout re-judged the seed-1395 UUIDs on production packets and changed 76 of 200 pair sets. On the same gold, the deployed rows score precision 0.638 and recall 0.808. On fresh seed-1417 gold (200 UUIDs, a blind Fable, Grok and Gemini panel, two of three votes), the deployed labels score precision 0.580 [0.536, 0.626] and recall 0.880 [0.840, 0.919]. These are the current spot-check numbers for the deployed labels. The judges agree with each other at precision 0.71 to 0.75. [label1417 report](checkpoints/label1417/report.md)

The exact-export path validates the integrated rows against catalog names, UUIDs, and `data/taxonomy.toml` before replacing the output. The rollout applied the 1393 taxonomy proposal and exported zero `pending_taxonomy` rows. The coverage receipt counts topical pairs and records catalog and export hashes. [1394 rollout checkpoint](checkpoints/label1394b/report.md)
