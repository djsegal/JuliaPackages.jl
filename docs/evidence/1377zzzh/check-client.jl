using JuliaPackages

root, work = ARGS
manifest = snapshot_manifest(joinpath(work, "client-manifest.json"))
descriptions = Dict(row["uuid"] => row for row in catalog(joinpath(work, "checked-descriptions.jsonl")))
topics = Dict(row["uuid"] => row["labels"] for row in catalog(joinpath(work, "checked-topics.jsonl")))
receipts = collect(catalog(joinpath(@__DIR__, "publisher-intake.jsonl")))
seen, labeled, recovered = Set{String}(), Set{String}(), Set{String}()
let count = 0
    for package in catalog(joinpath(root, "catalog.jsonl"))
        count += 1
        uuid = package["uuid"]
        if haskey(descriptions, uuid)
            @assert package["description_evidence"] == descriptions[uuid]
            push!(seen, uuid)
        end
        if haskey(topics, uuid)
            @assert all(label in package["labels"] for label in topics[uuid])
            push!(labeled, uuid)
        end
        for expected in receipts
            uuid == expected["uuid"] || continue
            keys_to_check = ("registry", "version", "tree", "source", "archive_sha256", "acquisition",
                             "package_server_observation", "publisher_scope")
            @assert any(all(source[k] == expected[k] for k in keys_to_check)
                        for source in package["release_observations"] if source["tree"] == expected["tree"])
            push!(recovered, uuid)
        end
    end
    @assert count == manifest["packages"]
end
@assert seen == Set(keys(descriptions)) && labeled == Set(keys(topics))
@assert recovered == Set(row["uuid"] for row in receipts)
changes = collect(catalog(stdin))
@assert length(changes) == sum(manifest["delta"]["counts"][op] for op in ("added", "changed", "deleted"))
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read ", manifest["snapshot"], " · ", length(changes),
        " delta rows · ", length(seen), " reviewed descriptions · ",
        length(labeled), " reviewed topic records · ", length(recovered), " exact publisher archives")
