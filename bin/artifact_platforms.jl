using Base.BinaryPlatforms: Platform, tags, triplet

# Input contains unique declarations only. Use tabs so no package dependencies are loaded.
for line in eachline(stdin)
    kind, parts... = split(line, '\t')
    try
        platform = if kind == "triplet"
            parse(Platform, only(parts); validate_strict=true)
        else
            fields = Dict{String,String}(split(part, '='; limit=2) |> Tuple for part in parts)
            arch = pop!(fields, "arch")
            os = pop!(fields, "os")
            Platform(arch, os, fields; validate_strict=true)
        end
        println(join([triplet(platform); [key * "=" * value for (key, value) in sort!(collect(tags(platform)); by=first)]], '\t'))
    catch error
        error isa Union{ArgumentError,KeyError,OverflowError} || rethrow()
        println()
    end
end
