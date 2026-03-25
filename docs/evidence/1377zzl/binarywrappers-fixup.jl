using Pkg

@assert VERSION == v"1.13.5"
@assert Base.GIT_VERSION_INFO.commit == "f7631d187504626452bee31f4609bbd0ffbcad16"
Pkg.offline(true)
registries = Pkg.Registry.RegistryInstance.(String.(split(ARGS[1], '|')))
for line in eachline(ARGS[2])
    name, uuid, tree, source = split(line, '\t')
    id = Base.PkgId(Base.UUID(uuid), name)
    @assert realpath(Base.locate_package(id)) == joinpath(source, "src", name * ".jl")
    @assert bytes2hex(Pkg.GitTools.tree_hash(source)) == tree
end
context = Pkg.Types.Context(; registries)
Pkg.Operations.fixups_from_projectfile!(context)
Pkg.Types.write_env(context.env; update_undo=false)
println("source_fixup_verified")
