using Pkg, TOML
@assert VERSION == v"1.13.5"
registries = Pkg.Registry.RegistryInstance.(String.(split(first(ARGS), '|')))
for job in ARGS[2:end]
    path = joinpath(job, "Manifest.toml")
    isfile(path) || continue
    manifest = Pkg.Types.read_manifest(path)
    @assert manifest.manifest_format == v"2.1.0"
    rules = Dict{String,Any}()
    for (uuid, entry) in manifest.deps
        entry.tree_hash === nothing && continue
        declarations = Dict{String,Any}()
        for registry in registries
            package = get(registry, uuid, nothing)
            package === nothing && continue
            info = Pkg.Registry.registry_info(registry, package)
            release = get(info.version_info, entry.version, nothing)
            release === nothing && continue
            bounds = Pkg.Registry.query_compat_for_version(info, entry.version)
            declarations[string(registry.uuid)] = Dict(
                "name" => registry.name, "url" => registry.repo,
                "tree" => string(release.git_tree_sha1), "yanked" => release.yanked,
                "bounds" => Dict(string(id) => string(bound) for (id, bound) in bounds),
                "strong" => sort!(collect(Set(string(id) for (range, ids) in info.deps if entry.version in range for id in ids))),
                "weak" => sort!(collect(Set(string(id) for (range, ids) in info.weak_deps if entry.version in range for id in ids))),
            )
        end
        rules[string(uuid)] = declarations
    end
    open(joinpath(job, "registry-rules.toml"), "w") do io
        TOML.print(io, rules; sorted=true)
    end
end
