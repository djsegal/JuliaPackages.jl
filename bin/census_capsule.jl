using Pkg, SHA

const REVISION = "f7631d187504626452bee31f4609bbd0ffbcad16"
@assert VERSION == v"1.13.5" && Base.GIT_VERSION_INFO.commit == REVISION
const GENERAL = Base.UUID("23338594-aafe-5451-b93e-139f81909106")
const PLATFORM = Base.BinaryPlatforms.HostPlatform()
phase, registry_path, input = ARGS

function registry_instances(paths)
    registries = Pkg.Registry.RegistryInstance.(String.(split(paths, '|')))
    @assert first(registries).uuid == GENERAL
    @assert allunique(registry.uuid for registry in registries)
    return registries
end

if phase == "resolve"
    # The OS denies network. Pkg's offline resolver would exclude unstaged source.
    Pkg.offline(false)
    registries = registry_instances(registry_path)
    for line in eachline(input)
        project, request, extras = split(line, '\t'; keepempty=true)
        start = time()
        try
            env = Pkg.Types.EnvCache(joinpath(project, "Project.toml"))
            local context = Pkg.Types.Context(; env, registries)
            specs = Pkg.PackageSpec[]
            trees = Dict{Base.UUID,String}()
            for row in eachline(request)
                name, uuid, version, tree = split(row, '\t')
                id = Base.UUID(uuid)
                env.project.deps[name] = id
                push!(specs, Pkg.PackageSpec(; name, uuid=id, version=VersionNumber(version)))
                trees[id] = tree
            end
            if !isempty(extras)
                if basename(dirname(extras)) == "test"
                    test_project = Pkg.Types.read_project(String(extras))
                    @assert !haskey(test_project.compat, "julia") || VERSION in test_project.compat["julia"].val
                    merge!(env.project.compat, test_project.compat)
                    dependencies = test_project.deps
                else
                    package = Pkg.TOML.parsefile(extras)
                    dependencies = [(name, Base.UUID(package["extras"][name]))
                                    for name in get(get(package, "targets", Dict()), "test", [])]
                end
                for (name, uuid) in dependencies
                    if haskey(env.project.deps, name)
                        @assert env.project.deps[name] == uuid "conflicting test dependency UUID"
                        continue
                    end
                    env.project.deps[name] = uuid
                    push!(specs, Pkg.PackageSpec(; name, uuid))
                end
            end
            resolved, dependencies = Pkg.Operations._resolve(
                context.io, env, context.registries, specs, Pkg.Types.PRESERVE_NONE, VERSION
            )
            for package in resolved
                if package.tree_hash === nothing && !Pkg.Types.is_stdlib(package.uuid)
                    write(joinpath(project, "unsupported-dependency.txt"), string(package.name, " ", package.uuid))
                    error("unsupported non-registry dependency")
                end
            end
            for (id, tree) in trees
                chosen = only(filter(pkg -> pkg.uuid == id, resolved))
                @assert string(chosen.tree_hash) == tree "resolved tree mismatch"
            end
            Pkg.Operations.update_manifest!(env, resolved, dependencies, VERSION, context.registries)
            Pkg.Operations.record_project_hash(env, VERSION)
            Pkg.Types.write_env(env; update_undo=false)
            open(joinpath(project, "slugs.tsv"), "w") do output
                for pkg in resolved
                    pkg.tree_hash === nothing && continue
                    println(output, pkg.uuid, '\t', Base.version_slug(pkg.uuid, pkg.tree_hash))
                end
            end
            write(joinpath(project, "resolved.txt"), string(time() - start))
        catch err
            open(io -> showerror(io, err, catch_backtrace()), joinpath(project, "resolve-error.log"), "w")
            if err isa Pkg.Resolve.ResolverError
                write(joinpath(project, "resolver-rejection.txt"), sprint(showerror, err))
            end
        end
    end
else
    Pkg.offline(true)
    rows = [split(line, '\t') for line in eachline(input)]
    root_name, root_uuid, _, root_source = first(rows)
    root = Base.PkgId(Base.UUID(root_uuid), root_name)
    for (name, uuid, tree, source) in rows
        id = Base.PkgId(Base.UUID(uuid), name)
        @assert realpath(Base.locate_package(id)) == joinpath(source, "src", "$(name).jl")
        @assert bytes2hex(Pkg.GitTools.tree_hash(source)) == tree
    end
    if phase != "artifacts"
        for line in eachline(joinpath(dirname(input), "artifacts.tsv"))
            tree, artifact = split(line, '\t')
            @assert Pkg.Artifacts.artifact_exists(Base.SHA1(hex2bytes(tree)))
            @assert bytes2hex(Pkg.GitTools.tree_hash(artifact)) == tree
        end
    end
    if phase == "artifacts"
        for (_, _, _, source) in rows, file in ("Artifacts.toml", "JuliaArtifacts.toml")
            path = joinpath(source, file)
            isfile(path) || continue
            for (name, declared) in Pkg.TOML.parsefile(path)
                meta = Pkg.Artifacts.artifact_meta(name, path; platform=PLATFORM)
                if meta === nothing
                    variants = declared isa Vector ? declared : [declared]
                    if !isempty(variants) && all(row -> get(row, "lazy", false) === true, variants)
                        println("deferred_lazy_artifact\t", basename(source), '\t', name)
                        continue
                    end
                    error("unsupported artifact platform: $name")
                end
                download = first(get(meta, "download", []), 1)
                isempty(download) && error("unsupported artifact without download: $name")
                println("artifact\t", meta["git-tree-sha1"], '\t', only(download)["sha256"], '\t', only(download)["url"])
            end
        end
    elseif phase == "install"
        println("platform=", Base.BinaryPlatforms.triplet(PLATFORM))
        context = Pkg.Types.Context(; registries=registry_instances(registry_path))
        Pkg.Operations.fixups_from_projectfile!(context)
        Pkg.Types.write_env(context.env; update_undo=false)
        Pkg.instantiate(context; manifest=true, update_registry=false, allow_build=false, allow_autoprecomp=false)
    elseif phase == "precompile"
        Pkg.precompile([Pkg.PackageSpec(; name=root.name, uuid=root.uuid)];
                       strict=true, already_instantiated=true, warn_loaded=false)
    elseif phase == "load"
        Base.require(root)
    elseif phase == "test"
        empty!(ARGS)
        include(joinpath(root_source, "test", "runtests.jl"))
    else
        error("unknown phase")
    end
end
