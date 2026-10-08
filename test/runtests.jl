using JuliaPackages
using Test

@testset "Read-only package snapshots" begin
    @test !isempty(packages_db)
    @test !isempty(general_db)
    @test first(general_db.shallow_depending) isa AbstractVector
    @test !isempty(decibans_db)
    @test !isempty(trending_db)
    @test only(catalog(IOBuffer("{\"op\":\"deleted\",\"uuid\":\"example\"}\n")))["op"] == "deleted"
    mktemp() do path, io
        write(io, "{\"uuid\":\"example\",\"name\":\"Example\"}\n")
        close(io)
        @test only(catalog(path))["name"] == "Example"
        @test only(package_labels(path))["uuid"] == "example"
    end
end

@testset "Release snapshot provenance" begin
    jsonl = "{\"uuid\":\"example\",\"name\":\"Example\"}\n{\"op\":\"deleted\",\"uuid\":\"retired\"}\n"
    revision = repeat("a", 64)
    mktemp() do manifest, io
        write(io, "{\"schema_version\":2,\"snapshot\":\"$revision\"}")
        close(io)
        rows = catalog(IOBuffer(jsonl); manifest)
        @test rows.schema_version == 2
        @test rows.catalog_revision == revision
        @test collect(rows) == collect(catalog(IOBuffer(jsonl)))
        write(manifest, "{\"schema_version\":2,\"snapshot\":\"invalid\"}")
        @test_throws ArgumentError catalog(IOBuffer(jsonl); manifest)
    end
end
