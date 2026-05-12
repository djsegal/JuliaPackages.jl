using JuliaPackages
using Downloads

root, work = ARGS
manifest = snapshot_manifest(joinpath(work, "client-manifest.json"))
descriptions = Dict(row["uuid"] => row for row in catalog(joinpath(work, "checked-descriptions.jsonl")))
topics = Dict(row["uuid"] => row["labels"] for row in catalog(joinpath(work, "checked-topics.jsonl")))
receipts = vcat(
    collect(catalog(joinpath(@__DIR__, "bare-release-intake.jsonl"))),
    collect(catalog(joinpath(@__DIR__, "advanced-release-intake.jsonl"))),
    collect(catalog(joinpath(@__DIR__, "..", "1377zzzi", "publisher-intake.jsonl"))),
)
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
            @assert any(all(get(source, k, nothing) == get(expected, k, nothing) for k in keys_to_check)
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
        length(labeled), " reviewed topic records · ", length(recovered), " exact release archives")

function local_json(path)
    body = IOBuffer()
    result = Downloads.request("http://127.0.0.1:3777" * path; output=body, timeout=30)
    @assert result.status == 200
    JuliaPackages.JSON.parse(String(take!(body)))
end

encode(query) = join("%" * uppercase(string(byte; base=16, pad=2)) for byte in codeunits(query))

checks = joinpath(@__DIR__, "../../../../julia_packages/docs/evidence/1377zzzj")
tasks = JuliaPackages.JSON.parsefile(joinpath(checks, "task-controls.json"))
expected = tasks["expected"]
function exact_png(row)
    all(get(row, field, nothing) == expected[field] for field in ("blob", "source", "version"))
end
for query in tasks["queries"]
    encoded = encode(query)
    packages = local_json("/api/v1/search?search=" * encoded)
    @assert packages["catalog_revision"] == manifest["snapshot"] && first(packages["packages"])["uuid"] == expected["uuid"]
    packet = local_json("/api/v1/evidence?scope=documentation&search=" * encoded)
    @assert packet["catalog_revision"] == manifest["snapshot"] && packet["documentation_status"] == "reviewed_task_evidence"
    @assert any(exact_png, packet["passages"])
end
for query in tasks["adverse"]
    packet = local_json("/api/v1/evidence?scope=documentation&search=" * encode(query))
    @assert packet["catalog_revision"] == manifest["snapshot"] && packet["documentation_status"] != "reviewed_task_evidence"
    @assert !any(exact_png, packet["passages"])
end

readmes = JuliaPackages.JSON.parsefile(joinpath(checks, "readme-controls.json"))
for row in values(readmes)
    query = encode(row["query"])
    packet = local_json("/api/v1/evidence?scope=documentation&package=" * row["uuid"] * "&search=" * query)
    @assert packet["catalog_revision"] == manifest["snapshot"]
    @assert any(all(hit[field] == row[field] for field in ("blob", "source", "excerpt")) for hit in packet["passages"])
end
println(length(tasks["queries"]), " exact PNG queries, ", length(tasks["adverse"]),
        " unsupported intents, and ", length(readmes), " publisher README lookups matched HTTP.")
