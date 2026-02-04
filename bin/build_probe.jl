using Dates
using JSON
using Pkg
using SHA
using UUIDs

length(ARGS) == 5 || error("Usage: build_probe.jl NAME UUID VERSION ENVIRONMENT RESULT")
name, uuid_string, version, environment, output = ARGS
uuid = UUID(uuid_string)

ENV["JULIA_PKG_PRECOMPILE_AUTO"] = "0"
ENV["JULIA_NUM_PRECOMPILE_TASKS"] = "1"
Pkg.activate(environment)
context = if get(ENV, "JULIAPACKAGES_PIN_REGISTRIES", "") == "1"
    Pkg.UPDATED_REGISTRY_THIS_SESSION[] = true
    Pkg.Types.Context(; registries=Pkg.Registry.reachable_registries(; depots=first(DEPOT_PATH)))
else
    Pkg.Types.Context()
end

result = Dict{String,Any}(
    "name" => name, "uuid" => uuid_string, "version" => version,
    "julia" => string(VERSION), "platform" => string(Sys.MACHINE), "cache_mode" => get(ENV, "JULIAPACKAGES_BUILD_CACHE_MODE", "shared_depot"),
    "install" => false, "precompile" => false, "load" => false,
)
function file_digest(path)
    isfile(path) ? bytes2hex(open(sha256, path)) : nothing
end

let phase = "install"
    try
        result["install_seconds"] = @elapsed Pkg.add(context, [PackageSpec(; name, uuid, version=VersionNumber(version))])
        result["install"] = true
        dependency = get(Pkg.dependencies(), uuid, nothing)
        if dependency !== nothing
            result["resolved_version"] = string(dependency.version)
            result["source_tree"] = dependency.tree_hash
        end
        phase = "precompile"
        result["precompile_seconds"] = @elapsed Pkg.precompile(; strict=true)
        result["precompile"] = true
        phase = "load"
        result["load_seconds"] = @elapsed Base.require(Base.PkgId(uuid, name))
        result["load"] = true
    catch error
        result["failure_phase"] = phase
        message = lowercase(sprint(showerror, error))
        result["failure_class"] = if occursin("unsatisfiable requirements", message)
            "dependency_resolution"
        elseif occursin("unable to automatically download/install artifact", message)
            "artifact_unavailable"
        elseif occursin("expected package", message) && occursin("to be registered", message)
            "registry_lookup"
        else
            phase * "_" * string(nameof(typeof(error)))
        end
        @error "Package build probe failed" package=name phase exception=(error, catch_backtrace())
    finally
        result["observed_at"] = string(now(UTC)) * "Z"
        result["project_sha256"] = file_digest(context.env.project_file)
        result["manifest_sha256"] = file_digest(context.env.manifest_file)
        partial = output * ".partial"
        open(partial, "w") do stream
            JSON.print(stream, result)
            println(stream)
        end
        mv(partial, output; force=true)
    end
    exit(result["load"] ? 0 : 1)
end
