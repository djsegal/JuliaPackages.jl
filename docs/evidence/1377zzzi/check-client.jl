using JuliaPackages
using Downloads

root, work = ARGS
manifest = snapshot_manifest(joinpath(work, "client-manifest.json"))
descriptions = Dict(row["uuid"] => row for row in catalog(joinpath(work, "checked-descriptions.jsonl")))
merge!(descriptions, Dict(row["uuid"] => row for row in catalog(joinpath(work, "checked-roles.jsonl"))))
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

function local_json(path)
    body = IOBuffer()
    result = Downloads.request("http://127.0.0.1:3777" * path; output=body, timeout=30)
    @assert result.status == 200
    JuliaPackages.JSON.parse(String(take!(body)))
end

png = local_json("/api/v1/evidence?scope=documentation&search=how%20do%20I%20decode%20a%20PNG%20into%20a%20pixel%20array%20in%20Julia%3F")
@assert png["catalog_revision"] == manifest["snapshot"] && png["documentation_status"] == "reviewed_task_evidence"
@assert any(row["blob"] == "cda8365960fe7ac579caa2b02c732083cba0fdd2" && row["version"] == "0.4.5"
            for row in png["passages"])
readmes = JuliaPackages.JSON.parsefile(joinpath(@__DIR__, "../../../../julia_packages/docs/evidence/1377zzzi/readme-controls.json"))
for row in values(readmes)
    query = replace(row["query"], " " => "%20")
    packet = local_json("/api/v1/evidence?scope=documentation&package=" * row["uuid"] * "&search=" * query)
    @assert packet["catalog_revision"] == manifest["snapshot"]
    @assert any(all(hit[field] == row[field] for field in ("blob", "source", "excerpt")) for hit in packet["passages"])
end
println("Exact PNG documentation and both current publisher README lookups matched HTTP.")
