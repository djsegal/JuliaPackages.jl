using JuliaPackages
using Pkg

length(ARGS) in (2, 3) || error("Usage: latest_dependency_edges.jl CENSUS EDGES [BUILD_QUEUE]")
input, output = ARGS[1:2]
partial = output * ".partial"
queue = String[]
open(partial, "w") do stream
    for package in catalog(input)
        isempty(package["registrations"]) && continue
        registration = first(package["registrations"])
        versions = [
            VersionNumber(version)
            for (version, attributes) in registration["versions"]
            if !get(attributes, "yanked", false)
        ]
        isempty(versions) && continue
        latest = maximum(versions)
        push!(queue, join((package["name"], package["uuid"], string(latest)), '\t'))
        dependencies = Set{String}()
        for (bounds, entries) in registration["dependencies"]
            if latest in Pkg.Versions.VersionRange(bounds)
                union!(dependencies, values(entries))
            end
        end
        for dependency in sort!(collect(dependencies))
            println(stream, package["uuid"], '\t', dependency)
        end
    end
end
mv(partial, output; force=true)

if length(ARGS) == 3
    target = ARGS[3]
    queue_partial = target * ".partial"
    open(queue_partial, "w") do stream
        foreach(row -> println(stream, row), queue)
    end
    mv(queue_partial, target; force=true)
end
