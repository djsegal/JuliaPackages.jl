using Pkg, SHA

const REVISION = "f7631d187504626452bee31f4609bbd0ffbcad16"
@assert VERSION == v"1.13.5" && Base.GIT_VERSION_INFO.commit == REVISION
const GENERAL = Base.UUID("23338594-aafe-5451-b93e-139f81909106")
const PLATFORM = Base.BinaryPlatforms.HostPlatform()
phase, registry_path, input = ARGS[1:3]
const PUBLISHER_HOOKS = length(ARGS) == 4 && ARGS[4] == "publisher-hooks"

function registry_instances(paths)
    registries = Pkg.Registry.RegistryInstance.(String.(split(paths, '|')))
    @assert first(registries).uuid == GENERAL
    @assert allunique(registry.uuid for registry in registries)
    return registries
end

function inspect_artifact_file(path, platform, source; selected=nothing)
    declarations = Pkg.TOML.parsefile(path)
    if selected !== nothing
        @assert keys(selected) ⊆ keys(declarations) "artifact selector returned an undeclared name"
    end
    for (name, declared) in declarations
        variants = declared isa Vector ? declared : [declared]
        meta = selected === nothing ? Pkg.Artifacts.artifact_meta(name, path; platform) : get(selected, name, nothing)
        if meta === nothing
            if !isempty(variants) && all(row -> get(row, "lazy", false) === true, variants)
                println("deferred_lazy_artifact\t", basename(source), '\t', name)
                continue
            end
            if selected !== nothing && Pkg.Artifacts.artifact_meta(name, path; platform) !== nothing
                error("artifact selector omitted required artifact: $name")
            end
            error("unsupported artifact platform: $name")
        end
        downloads = get(meta, "download", [])
        isempty(downloads) && error("unsupported artifact without download: $name")
        if selected !== nothing
            declared_download = any(variants) do variant
                get(variant, "git-tree-sha1", nothing) == meta["git-tree-sha1"] &&
                    all(download -> download in get(variant, "download", []), downloads)
            end
            @assert declared_download "artifact selector returned an undeclared tree or download"
        end
        download = first(downloads)
        println("artifact\t", meta["git-tree-sha1"], '\t', download["sha256"], '\t', download["url"])
    end
end

if phase == "resolve"
    # The OS denies network. Pkg's offline resolver would exclude unstaged source.
    Pkg.offline(false)
    checkpoint(stage) = (println("resolver_checkpoint\t", stage, '\t', time()); flush(stdout))
    checkpoint("registry_read")
    registries = registry_instances(registry_path)
    for line in eachline(input)
        checkpoint("request_setup")
        project, request, extras = split(line, '\t'; keepempty=true)
        start = time()
        try
            env = Pkg.Types.EnvCache(joinpath(project, "Project.toml"))
            local context = Pkg.Types.Context(; env, registries)
            specs = Pkg.PackageSpec[]
            requested = Dict{Base.UUID,Tuple{String,String,String}}()
            for row in eachline(request)
                name, uuid, version, tree = split(row, '\t')
                id = Base.UUID(uuid)
                env.project.deps[name] = id
                push!(specs, Pkg.PackageSpec(; name, uuid=id, version=VersionNumber(version)))
                requested[id] = (String(name), String(version), String(tree))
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
            checkpoint("resolution")
            resolved, dependencies = Pkg.Operations._resolve(
                context.io, env, context.registries, specs, Pkg.Types.PRESERVE_NONE, VERSION
            )
            for package in resolved
                if package.tree_hash === nothing && !Pkg.Types.is_stdlib(package.uuid)
                    write(joinpath(project, "unsupported-dependency.txt"), string(package.name, " ", package.uuid))
                    error("unsupported non-registry dependency")
                end
            end
            for (id, (req_name, req_version, tree)) in requested
                chosen = only(filter(pkg -> pkg.uuid == id, resolved))
                if chosen.tree_hash === nothing
                    if Pkg.Types.is_stdlib(id)
                        bundled_version = chosen.version === nothing ? "" : string(chosen.version)
                        open(joinpath(project, "bundled-stdlib.toml"), "w") do io
                            Pkg.TOML.print(io, Dict(
                                "kind" => "bundled_stdlib_runtime",
                                "name" => req_name,
                                "uuid" => string(id),
                                "requested_version" => req_version,
                                "requested_tree" => tree,
                                "bundled_name" => string(chosen.name),
                                "bundled_version" => bundled_version,
                                "bundled_tree_hash_present" => false,
                                "julia_version" => string(VERSION),
                                "julia_revision" => REVISION,
                                "registry_source_proven" => false,
                            ))
                        end
                        error("bundled stdlib runtime cannot prove versioned registry source")
                    end
                    error("resolved package missing tree hash")
                end
                if string(chosen.tree_hash) != tree
                    open(joinpath(project, "resolved-tree-mismatch.toml"), "w") do io
                        Pkg.TOML.print(io, Dict(
                            "kind" => "resolved_tree_mismatch",
                            "name" => req_name,
                            "uuid" => string(id),
                            "requested_version" => req_version,
                            "requested_tree" => tree,
                            "resolved_name" => string(chosen.name),
                            "resolved_version" => chosen.version === nothing ? "" : string(chosen.version),
                            "resolved_tree" => string(chosen.tree_hash),
                            "is_stdlib" => Pkg.Types.is_stdlib(id),
                        ))
                    end
                    @assert string(chosen.tree_hash) == tree "resolved tree mismatch"
                end
            end
            checkpoint("manifest_write")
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
            checkpoint("resolved")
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
        for (_, _, _, source) in rows
            hook_dir = joinpath(source, ".pkg")
            if PUBLISHER_HOOKS && isfile(joinpath(hook_dir, "select_artifacts.jl"))
                for (path, selected) in Pkg.Operations.collect_artifacts(String(source); platform=PLATFORM)
                    inspect_artifact_file(path, PLATFORM, source; selected)
                end
                continue
            end
            platform = PLATFORM
            augmentation = joinpath(hook_dir, "platform_augmentation.jl")
            if PUBLISHER_HOOKS && isfile(augmentation)
                publisher = Module()
                platform = redirect_stdout(devnull) do
                    Base.include(publisher, augmentation)
                    Base.invokelatest(publisher.augment_platform!, deepcopy(PLATFORM))
                end
            end
            for file in ("Artifacts.toml", "JuliaArtifacts.toml")
                path = joinpath(source, file)
                isfile(path) && inspect_artifact_file(path, platform, source)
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
