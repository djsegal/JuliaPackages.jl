using JuliaPackages

root = only(ARGS)
manifest = snapshot_manifest(joinpath(root, "client-manifest.json"))
uuid = "357bc9ad-624a-42cc-9d6f-9de79f1717da"
count = 0
seen = false
for package in catalog(joinpath(root, "client-export.jsonl"))
    global count += 1
    package["uuid"] == uuid || continue
    proof = package["publisher_source_tests"]
    @assert proof["tree"] == "34512ca9e6ba64049a9742dd100a4c7be29427c5"
    @assert all(runtime["publisher_assertions_passed"] == 2 for runtime in values(proof["runtimes"]))
    global seen = true
end
@assert seen && count == manifest["packages"]
changes = collect(catalog(joinpath(root, "client-delta.jsonl")))
@assert length(changes) == manifest["delta"]["counts"]["changed"]
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read managed catalog ", manifest["snapshot"], ", ", count, " UUIDs, ", length(changes),
        " delta rows, and both exact TruncateSingularValues source receipts.")
