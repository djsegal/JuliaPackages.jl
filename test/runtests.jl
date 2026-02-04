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
