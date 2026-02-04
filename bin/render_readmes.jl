using JSON
using Markdown

length(ARGS) == 2 || error("Usage: render_readmes.jl CACHE OUTPUT")
cache, output = ARGS
partial = output * ".partial"
open(partial, "w") do stream
    for path in readdir(cache; join=true)
        endswith(path, ".json") || continue
        evidence = JSON.parse(read(path, String))
        get(evidence, "status", "") == "observed" || continue
        endswith(evidence["source"], "/README.md") || continue
        text = evidence["text"]
        repository = first(split(evidence["source"], "/blob/"; limit=2))
        html = sprint(show, MIME("text/html"), Markdown.parse(text))
        JSON.print(stream, Dict("repository" => repository, "source_url" => evidence["source"],
                                "revision" => evidence["oid"], "html" => html, "text" => text))
        println(stream)
    end
end
mv(partial, output; force=true)
