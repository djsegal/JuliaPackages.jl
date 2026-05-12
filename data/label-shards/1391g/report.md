Pilot — 1,000 validated, 945 labeled, 47 evidence holds, 8 taxonomy holds.
Pilot diff — 635 changed pair sets, 71 added, 1,215 removed.
Seed 1395 — 0.783 precision, 0.957 recall, 33/50 exact subject sets.
Shard 0–7 — stopped below the 0.85 continuation gate, 0 added after the pilot, 20,137 pending.
Last pushed label commit — `bb014e3`.

The browse test and ten owner decisions govern production and blind grades. The pilot reused the earlier source packets across 20 Astra calls. Citation validation checked each pair against the supplied source lines. [Pilot diff](pilot-diff.json)

Seed 1395 drew 50 UUIDs from 800 eligible pilot records after excluding 200 prior samples. Each judge contributed one blind grade from the same inline evidence with zero tool calls. Sol's grades were frozen before the two other calls. Gold requires two votes. The reference for each judge's individual score consists of pairs both peers assigned.

Sol’s reply omitted the JSON key for one taxonomy-hold rationale. Restoring that key preserved all grade values.

## Seed 1395

| Candidate | Matched pairs | Extra | Missing | Precision | Recall | Exact subject sets |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Production Astra | 112 | 31 | 5 | 0.783 | 0.957 | 33/50 |
| Sol | 69 | 43 | 8 | 0.616 | 0.896 | 27/50 |
| Fresh Astra | 69 | 78 | 1 | 0.469 | 0.986 | 21/50 |
| Fable | 69 | 13 | 39 | 0.841 | 0.639 | 27/50 |

[Per-package grades, votes, and disagreements](gold-001.json)

Production and gold shared 112 pairs. Production alone assigned 31, including 20 outside the gold subjects, while gold alone assigned five. Precision fell between the kill and continuation thresholds. The predicted dual pass failed.

### Production-only pairs within a gold subject (11)

- ProbabilityTransports · Statistics and machine learning / Bayesian inference. The model-facing transform supplies a point for the likelihood and a latent log density for posterior sampling.
- ExaModels · Developer tools / Parallel computing. The modeling interface supports parallel evaluation of repetitive nonlinear programs on CPUs and GPUs.
- SparseMatrixDicts · Algorithms and data structures / Data structures. The package supplies a sparse matrix container keyed by row-column index pairs.
- libzip_jll · Data and I/O / File format interfaces. libzip lets applications read, create, and modify ZIP archives.
- DirectedAcyclicGraphs · Algorithms and data structures / Network algorithms. The package traverses DAG nodes in topological or reverse topological order.

### Production-only pairs outside the gold subjects (20)

- boost_jll · Developer tools / General utilities. Boost supplies reusable, portable C++ libraries for a broad range of applications.
- PROJ_jll · Mathematics / Geometry. The geod utility performs geodesic calculations on geographic coordinates.
- Libepoxy_jll · Developer tools / Runtime libraries. Epoxy resolves and initializes OpenGL functions as an application uses them.
- blis_jll · Developer tools / Parallel computing. BLIS exposes multilevel threading support for parallel dense matrix operations.
- SparseMatrixDicts · Mathematics / Numerical linear algebra. Users can assemble sparse matrices incrementally when the nonzero pattern is unknown.

### Gold-only pairs within a production subject (3)

- ActionModels · Economics and society / Psychometrics. Users can estimate parameters of cognitive models from observed behavior and simulate responses.
- DecoratedParticles · Algorithms and data structures / Array representations. Users can represent atomistic systems with either an array of structures or a structure of arrays.
- DecoratedParticles · Physical sciences / Chemistry. The particle containers explicitly support chemical species and charge as point attributes.

### Gold-only pairs outside the production subjects (2)

- PROJ_jll · Visualization / Maps. PROJ provides cartographic projections for converting geographic coordinates into map coordinates.
- DecoratedParticles · Mathematics / Automatic differentiation. Users can differentiate functions of particle states and obtain gradients represented as particle variations.

Sandia had 242 GiB free at close.
