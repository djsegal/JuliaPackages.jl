using JuliaPackages

root, work = ARGS
manifest = snapshot_manifest(joinpath(work, "client-manifest.json"))
expected = Dict(row["uuid"] => row for file in ("descriptions.jsonl", "supplement-release_descriptions.jsonl")
                for row in catalog(joinpath(work, file)))
citations = Dict(row["uuid"] => row for row in catalog(joinpath(work, "citation_metadata.jsonl")))
seen = Set{String}()
cited = Set{String}()
let count = 0
    for package in catalog(joinpath(root, "catalog.jsonl"))
        count += 1
        uuid = package["uuid"]
        if haskey(expected, uuid)
            proof = package["description_evidence"]
            @assert all(proof[k] == expected[uuid][k] for k in ("blob", "lines", "source", "excerpt"))
            push!(seen, uuid)
        end
        if haskey(citations, uuid)
            @assert citations[uuid] in package["citation_metadata"]
            push!(cited, uuid)
        end
    end
    @assert count == manifest["packages"]
end
@assert seen == Set(keys(expected)) && cited == Set(keys(citations))
changes = collect(catalog(stdin))
@assert length(changes) == sum(manifest["delta"]["counts"][op] for op in ("added", "changed", "deleted"))
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read ", manifest["snapshot"], " · ", length(changes),
        " delta rows · ", length(seen), " reviewed descriptions · ", length(cited), " scoped citations")
