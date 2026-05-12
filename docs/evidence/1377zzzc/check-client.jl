using JuliaPackages

root, work = ARGS
manifest = snapshot_manifest(joinpath(work, "client-manifest.json"))
expected = Dict(
    (row["uuid"], row["registry"], row["version"], row["tree"]) => row["project"]["blob"]
    for row in catalog(joinpath(work, "fields.jsonl"))
)
descriptions = Dict(row["uuid"] => row for row in catalog(joinpath(work, "descriptions.jsonl")))
observed = Dict{Tuple{String,String,String,String},String}()
seen = Set{String}()
let count = 0
    for package in catalog(joinpath(root, "catalog.jsonl"))
        count += 1
        for row in get(package, "bare_release_fields", [])
            key = (package["uuid"], row["registry"], row["version"], row["tree"])
            if haskey(expected, key)
                @assert !haskey(observed, key)
                observed[key] = row["project"]["blob"]
            end
        end
        uuid = package["uuid"]
        if haskey(descriptions, uuid)
            proof = package["description_evidence"]
            @assert all(proof[k] == descriptions[uuid][k] for k in ("blob", "lines", "source", "excerpt"))
            push!(seen, uuid)
        end
    end
    @assert count == manifest["packages"]
end
@assert observed == expected && seen == Set(keys(descriptions))
changes = collect(catalog(stdin))
@assert length(changes) == sum(manifest["delta"]["counts"][op] for op in ("added", "changed", "deleted"))
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read ", manifest["snapshot"], " · ", length(changes),
        " delta rows · ", length(seen), " reviewed descriptions · ", length(observed), " unique original-mirror claims")
