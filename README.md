# JuliaPackages.jl

JuliaPackages.jl provides structured data for discovering Julia packages and powers the JuliaPackages catalog. Start Julia 1.12 or later in this project, instantiate the environment, and load the package.

```julia
using JuliaPackages

package = first(catalog("/path/to/catalog.jsonl"))
labels = collect(package_labels())
```

The `catalog` iterator reads one JSON record per line. Each registered record carries a Julia UUID, repository and subdirectory, and registry observations with source hashes, versions, dependency ranges, and compatibility ranges. Verified unregistered projects carry Project.toml identity and a separate forge observation. The `package_labels` iterator includes reviewed and mechanically verifiable labels with evidence.

The four legacy exports `general_db`, `decibans_db`, `packages_db`, and `trending_db` read the checked-in historical CSV snapshots. Loading the module performs no network requests and writes no data.

## Refreshing the catalog

Run the scripts in `bin/` with the development environment sourced. Python 3.11 or later and authenticated GitHub CLI access are required. The discovery and metadata scripts cache observations. Finish a source pass before publishing a snapshot.

1. Run `discover.py` for public registries and each forge of interest.
2. Run `registry_census.py` with pinned registry archives. List General first.
3. Run `github_catalog.py` and `confirm_github.py` to enrich registry metadata and verify discovered projects.
4. Run `compose_catalog.py` to combine the registered snapshot and verified project cache into `catalog.jsonl`.
5. Run `latest_dependency_edges.jl` for latest non-yanked registry dependency edges, `export_labels.py` for label evidence, and `catalog_release.py` for the compressed snapshot and checksum.

Run `julia --project test/runtests.jl` from the checkout after instantiation.

Run `github_readmes.py` to cache revision-pinned public README evidence. The `render_readmes.jl` script requires Pandoc with sandbox support on PATH. It reads GitHub Flavored Markdown from standard input so reference links and embedded HTML survive the import. Treat the generated HTML as untrusted. Always use the Rails README sanitizer before display.

## Build and mirror measurements

`mirror_capacity.py` measures observed GitHub storage and can compare a bounded bare-clone sample. `mirror_repositories.py` requires Sandia's `SPACE_READY` file and a measured remaining disk budget before it writes a bulk mirror. A failed transfer leaves its partial copy for inspection.

Pass a third output path to `latest_dependency_edges.jl` to generate the version-pinned build queue. `build_probe.jl` measures installation, strict precompilation, and initial load for one package in a fresh environment. Run `build_census.py` with that queue on a worker isolated from personal credentials and private mounts. The build driver checks the Julia process count and disk headroom before launching each probe.
