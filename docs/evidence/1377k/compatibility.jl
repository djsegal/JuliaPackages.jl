using JSON, Pkg

@assert VERSION == v"1.13.5"
input, output = ARGS
targets = [v"1.10.0", v"1.10.7", v"1.10.8", v"1.12.0", VERSION]

function compatibility(ranges, release)
    applicable = try
        [value for (range, value) in ranges if release in Pkg.Versions.VersionRange(range)]
    catch err
        err isa InterruptException && rethrow()
        return fill("unparsed", length(targets))
    end
    isempty(applicable) && return fill("unknown", length(targets))
    length(applicable) > 1 && return fill("conflicting", length(targets))
    spec = try
        Pkg.Versions.VersionSpec(only(applicable))
    catch err
        err isa InterruptException && rethrow()
        return fill("unparsed", length(targets))
    end
    [target in spec ? "declared_match" : "declared_mismatch" for target in targets]
end

open(output, "w") do stream
    for line in eachline(input)
        row = JSON.parse(line)
        version = get(row, "latest_version", nothing)
        isnothing(version) && continue
        for registration in row["registrations"]
            release = get(registration["versions"], version, nothing)
            isnothing(release) && continue
            get(release, "yanked", false) && continue
            ranges = Dict(range => fields["julia"] for (range, fields) in
                          get(registration, "compat", Dict()) if haskey(fields, "julia"))
            JSON.print(stream, (; uuid=row["uuid"], name=row["name"], version,
                registry=registration["registry"]["uuid"], tree=release["git-tree-sha1"],
                ranges, targets=string.(targets), states=compatibility(ranges, VersionNumber(version))))
            println(stream)
        end
    end
end
