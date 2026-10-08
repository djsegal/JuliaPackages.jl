module JuliaPackages

using CSV
using DataFrames
using JSON

export general_db, decibans_db, packages_db, trending_db, catalog, package_labels, snapshot_manifest

const DATA = joinpath(@__DIR__, "..", "data")
const GENERAL_DEPENDENCIES = (:shallow_depending, :deep_depending, :shallow_dependents, :deep_dependents)

function snapshot(name)
    coalesce.(CSV.read(joinpath(DATA, name * ".csv"), DataFrame), "")
end

function general_snapshot()
    table = snapshot("general")
    for name in GENERAL_DEPENDENCIES
        table[!, name] = map(table[!, name]) do value
            entries = match(r"\[(.*)\]", value)
            entries === nothing ? String[] : split(replace(entries[1], "'" => ""), r"\s*,\s*"; keepempty=false)
        end
    end
    return table
end

const general_db = general_snapshot()
const decibans_db = snapshot("decibans")
const packages_db = snapshot("packages")
const trending_db = snapshot("trending")

struct SnapshotCatalog{Rows}
    rows::Rows
    schema_version::Int
    catalog_revision::String
end

Base.IteratorSize(::Type{<:SnapshotCatalog}) = Base.SizeUnknown()
Base.iterate(catalog::SnapshotCatalog, state...) = iterate(catalog.rows, state...)

"""
    catalog(source=joinpath(ENV["JULIAPACKAGES_DATA"], "catalog.jsonl"); manifest=nothing)

Stream JSON Lines from a snapshot path or readable IO. For a compressed
snapshot or delta, pass a decompressed stream. Delta records carry the
published `op` and `uuid` fields, including deletions.

Pass the matching retained manifest path to expose `schema_version` and
`catalog_revision` on the iterator. The revision is the SHA-256 of the
compressed catalog. Verify the archive checksum before decompressing it.
"""
function catalog(source=joinpath(ENV["JULIAPACKAGES_DATA"], "catalog.jsonl"); manifest=nothing)
    manifest === nothing && return (JSON.parse(line) for line in eachline(source))

    metadata = snapshot_manifest(manifest)
    version, revision = metadata["schema_version"], metadata["snapshot"]
    version isa Int && version > 0 || throw(ArgumentError("Invalid catalog schema version"))
    revision isa String && occursin(r"\A[a-f0-9]{64}\z", revision) || throw(ArgumentError("Invalid catalog snapshot ID"))
    return SnapshotCatalog((JSON.parse(line) for line in eachline(source)), version, revision)
end

"""
    package_labels(path=joinpath(DATA, "labels.jsonl"))

Return a lazy iterator of evidence-backed package label records.
"""
package_labels(path=joinpath(DATA, "labels.jsonl")) = catalog(path)

"""
    snapshot_manifest(path)

Read the schema version, archive checksum, and optional delta provenance for a retained snapshot.
"""
snapshot_manifest(path) = JSON.parsefile(path)

end
