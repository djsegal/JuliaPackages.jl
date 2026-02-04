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

"""
    catalog(source=joinpath(ENV["JULIAPACKAGES_DATA"], "catalog.jsonl"))

Stream JSON Lines from a snapshot path or readable IO. For a compressed
snapshot or delta, pass a decompressed stream. Delta records carry the
published `op` and `uuid` fields, including deletions.
"""
catalog(source=joinpath(ENV["JULIAPACKAGES_DATA"], "catalog.jsonl")) =
    (JSON.parse(line) for line in eachline(source))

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
