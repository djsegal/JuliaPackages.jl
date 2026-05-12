using JuliaPackages

root, work = ARGS
manifest = snapshot_manifest(joinpath(work, "client-manifest.json"))
expected = Dict(row["uuid"] => row for row in catalog(joinpath(work, "descriptions.jsonl")))
merge!(expected, Dict(row["uuid"] => row for row in catalog(joinpath(work, "textable-descriptions.jsonl"))))
projects = Dict(row["uuid"] => row for row in catalog(joinpath(work, "readmes-recover-0-projects.jsonl")))
topics = Dict(row["uuid"] => row["labels"] for row in catalog(joinpath(work, "topics.jsonl")))
seen, confirmed, labeled = Set{String}(), Set{String}(), Set{String}()
let count = 0
    for package in catalog(joinpath(root, "catalog.jsonl"))
        count += 1
        uuid = package["uuid"]
        if haskey(expected, uuid)
            proof = package["description_evidence"]
            @assert all(proof[k] == expected[uuid][k] for k in (k for k in ("blob", "lines", "source", "excerpt") if haskey(expected[uuid], k)))
            push!(seen, uuid)
        end
        if haskey(topics, uuid)
            @assert all(label in package["labels"] for label in topics[uuid])
            push!(labeled, uuid)
        end
        if haskey(projects, uuid)
            proof = package["project_declarations"]
            @assert all(proof[k] == projects[uuid][k] for k in ("revision", "repository", "subdir", "project_blob", "module"))
            push!(confirmed, uuid)
        end
    end
    @assert count == manifest["packages"]
end
@assert seen == Set(keys(expected)) && confirmed == Set(keys(projects)) && labeled == Set(keys(topics))
changes = collect(catalog(stdin))
@assert length(changes) == sum(manifest["delta"]["counts"][op] for op in ("added", "changed", "deleted"))
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read ", manifest["snapshot"], " · ", length(changes),
        " delta rows · ", length(seen), " reviewed descriptions · ",
        length(labeled), " reviewed topics · ", length(confirmed), " exact Project declarations")
