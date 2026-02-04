using JSON, Pkg

@assert VERSION == v"1.13.5"
input, output = ARGS
fixed = [v"0.0.0", v"0.7.0", v"1.0.0", v"1.6.7", v"1.10.7", v"1.10.8", VERSION, v"2.0.0"]

function edge_targets(ranges)
    targets = Set(fixed)
    for declaration in values(ranges), spec in (declaration isa AbstractVector ? declaration : [declaration])
        range = try
            Pkg.Versions.VersionRange(spec)
        catch err
            err isa InterruptException && rethrow()
            continue
        end
        for bound in (range.lower, range.upper)
            bound.n == 0 && continue
            major, minor, patch = Int.(bound.t)
            push!(targets, VersionNumber(major, minor, patch), VersionNumber(major, minor, patch + 1))
            patch > 0 && push!(targets, VersionNumber(major, minor, patch - 1))
            minor > 0 && push!(targets, VersionNumber(major, minor - 1, 0))
        end
    end
    sort!(collect(targets))
end

function compatibility(ranges, release, targets)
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
            targets = edge_targets(ranges)
            JSON.print(stream, (; uuid=row["uuid"], name=row["name"], version,
                registry=registration["registry"]["uuid"], archive=registration["registry"]["archive"],
                registry_sha256=registration["registry"]["sha256"], tree=release["git-tree-sha1"],
                ranges, targets=string.(targets), states=compatibility(ranges, VersionNumber(version), targets)))
            println(stream)
        end
    end
end
