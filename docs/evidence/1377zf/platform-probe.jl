using Base.BinaryPlatforms

for (artifact, host) in (
    ("x86_64-linux-gnu-cxx11", "x86_64-linux-gnu-cxx11"),
    ("x86_64-linux-gnu-cxx11", "x86_64-linux-gnu-cxx11-julia_version+1.13.5"),
    ("x86_64-linux-gnu-cxx11", "x86_64-linux-gnu-libgfortran5-cxx11"),
    ("x86_64-linux-gnu-cxx11", "x86_64-linux-gnu-cxx03-julia_version+1.13.5"),
    ("x86_64-linux-gnu-cxx11", "x86_64-linux-musl-cxx11-julia_version+1.13.5"),
    ("x86_64-linux-gnu-cxx11", "x86_64-linux"),
    ("aarch64-apple-darwin20", "aarch64-apple-darwin21"),
    ("aarch64-apple-darwin20", "aarch64-apple-darwin19"),
    ("aarch64-apple-darwin20", "aarch64-apple-darwin20-libgfortran5"),
    ("aarch64-apple-darwin20", "aarch64-apple-darwin20-julia_version+1.13.5"),
)
    observed = try
        platforms_match(parse(Platform, artifact), HostPlatform(parse(Platform, host)))
    catch error
        error isa ArgumentError || rethrow()
        "invalid"
    end
    println(artifact, '\t', host, '\t', observed)
end
