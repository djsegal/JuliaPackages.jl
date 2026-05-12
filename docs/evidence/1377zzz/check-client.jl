using JuliaPackages

root = only(ARGS)
manifest = snapshot_manifest(joinpath(root, "client-manifest.json"))
uuid = "3d6dd4ee-fc54-4eac-8a9e-6d654c2d1544"
count = 0
seen = false
for package in catalog(joinpath(root, "client-export.jsonl"))
    global count += 1
    package["uuid"] == uuid || continue
    proof = package["description_evidence"]
    @assert proof["method"] == "reviewed_package_module_description"
    @assert proof["commit"] == "1f3c34fb8c4b7906f543596d3f024bd92a08c424"
    @assert isempty(package["registrations"]) && !haskey(package, "publisher_source_tests")
    global seen = true
end
@assert seen && count == manifest["packages"]
changes = collect(catalog(joinpath(root, "client-delta.jsonl")))
@assert length(changes) == manifest["delta"]["counts"]["changed"]
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read managed catalog ", manifest["snapshot"], ", ", count,
        " UUIDs, ", length(changes), " delta rows, and RLReps exact publisher source.")
