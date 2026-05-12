using JuliaPackages

client, publisher_path, bare_path, extended_path = ARGS
manifest = snapshot_manifest(joinpath(client, "client-manifest.json"))
publishers = Dict(package["uuid"] => package for package in catalog(publisher_path))
bare = Dict((row["uuid"], row["registry"], row["version"], row["tree"]) => row
            for path in (bare_path, extended_path) for row in catalog(path))
published = Set{String}()
checked_bare = Set{Tuple{String,String,String,String}}()
let count = 0
    for package in catalog(joinpath(client, "client-export.jsonl"))
        count += 1
        uuid = package["uuid"]
        if haskey(publishers, uuid)
            expected = publishers[uuid]
            proof = package["description_evidence"]
            @assert isempty(package["registrations"])
            @assert all(proof[k] == expected[k] for k in ("commit", "blob", "excerpt", "source"))
            push!(published, uuid)
        end
        for row in get(package, "bare_release_fields", [])
            key = (uuid, row["registry"], row["version"], row["tree"])
            if haskey(bare, key)
                @assert row["project"]["blob"] == bare[key]["project"]["blob"]
                @assert row["commit"] == bare[key]["commit"]
                push!(checked_bare, key)
            end
        end
    end
    @assert count == manifest["packages"]
end
@assert published == Set(keys(publishers)) && checked_bare == Set(keys(bare))
changes = collect(catalog(joinpath(client, "client-delta.jsonl")))
@assert length(changes) == sum(manifest["delta"]["counts"][op] for op in ("added", "changed", "deleted"))
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read ", manifest["snapshot"], " · ", length(changes), " delta rows · ",
        length(published), " publisher descriptions · ", length(checked_bare), " exact original-mirror claims")
