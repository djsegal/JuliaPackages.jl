using JuliaPackages
using Downloads

root, work = ARGS
manifest = snapshot_manifest(joinpath(work, "client-manifest.json"))
receipts = Dict{String,Vector{Any}}()
for row in catalog(joinpath(work, "suite-verified.jsonl"))
    push!(get!(receipts, row["uuid"], []), row)
end
matched = 0
count = 0
for package in catalog(joinpath(root, "catalog.jsonl"))
    global count += 1
    for expected in get(receipts, package["uuid"], [])
        fields = ("registry", "version", "tree", "source", "archive_sha256", "acquisition", "publisher_scope")
        @assert any(all(get(source, key, nothing) == get(expected, key, nothing) for key in fields)
                    for source in package["release_observations"])
        global matched += 1
    end
end
@assert count == manifest["packages"] && matched == 62
changes = collect(catalog(stdin))
@assert length(changes) == sum(manifest["delta"]["counts"][op] for op in ("added", "changed", "deleted"))
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read ", manifest["snapshot"], " · ", length(changes),
        " delta rows · ", matched, " exact release archive coordinates")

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

readmes = JuliaPackages.JSON.parsefile(joinpath(work, "client-readme-controls.json"))
for row in readmes
    query = encode(row["query"])
    packet = local_json("/api/v1/evidence?scope=documentation&package=" * row["uuid"] * "&search=" * query)
    @assert packet["catalog_revision"] == manifest["snapshot"]
    @assert any(all(hit[field] == row[field] for field in ("blob", "source")) for hit in packet["passages"])
end
println(length(tasks["queries"]), " exact PNG queries, ", length(tasks["adverse"]),
        " unsupported intents, and ", length(readmes), " publisher README lookups matched HTTP.")
