using JuliaPackages

root = only(ARGS)
manifest = snapshot_manifest(joinpath(root, "client-manifest.json"))
expected = Dict(
    "0b7a0440-c633-4ac4-9779-d1266ef64952" => "reviewed_publisher_readme_description",
    "e9b1f2a0-3c4d-4e5f-8a90-1b2c3d4e5f60" => "reviewed_package_module_description",
    "3d6dd4ee-fc54-4eac-8a9e-6d654c2d1544" => "reviewed_package_module_description",
)
seen = Set{String}()
count = 0
for package in catalog(joinpath(root, "client-export.jsonl"))
    global count += 1
    uuid = package["uuid"]
    haskey(expected, uuid) || continue
    proof = package["description_evidence"]
    @assert proof["method"] == expected[uuid]
    @assert isempty(package["registrations"]) && !haskey(package, "publisher_source_tests")
    if proof["method"] == "reviewed_package_module_description"
        @assert package["project_declarations"]["project_blob"] == proof["project_blob"]
    else
        @assert package["readme"]["oid"] == proof["blob"]
    end
    push!(seen, uuid)
end
@assert seen == Set(keys(expected)) && count == manifest["packages"]
changes = collect(catalog(joinpath(root, "client-delta.jsonl")))
@assert length(changes) == sum(manifest["delta"]["counts"][op] for op in ("added", "changed", "deleted"))
@assert all(haskey(row, "uuid") && haskey(row, "op") for row in changes)
println("Julia ", VERSION, " read managed catalog ", manifest["snapshot"], ", ", count,
        " UUIDs, ", length(changes), " delta rows, and three exact publisher reviews.")
