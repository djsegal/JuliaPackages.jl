using Test, JSON
@testset "GitHub README rendering" begin
    mktempdir() do dir
        text = """<div align="center">

        [![Tests][badge]][results]

        </div>

        [badge]: https://example.invalid/status.svg
        [results]: https://example.invalid/actions

        ## Usage

        `<div>`
        """
        source = "https://github.com/example/demo/blob/" * repeat("a", 40) * "/README.md"
        evidence = Dict("status"=>"observed", "source"=>source, "oid"=>repeat("b", 40), "text"=>text)
        write(joinpath(dir, "test.json"), JSON.json(evidence))
        write(joinpath(dir, "missing.json"), JSON.json(Dict("status"=>"missing")))
        output = joinpath(dir, "rendered.jsonl")
        script = joinpath(@__DIR__, "..", "bin", "render_readmes.jl")
        run(`$(Base.julia_cmd()) --startup-file=no --project=$(dirname(Base.active_project())) $script $dir $output`)
        row = JSON.parse(only(readlines(output)))
        @test row["source_url"] == source
        @test row["revision"] == evidence["oid"]
        @test row["text"] == text
        @test occursin("<div align=", row["html"])
        @test occursin("href=\"https://example.invalid/actions\"", row["html"])
        @test occursin("src=\"https://example.invalid/status.svg\"", row["html"])
        @test occursin("<code>&lt;div&gt;</code>", row["html"])
    end
end
