using JuliaPackages, SHA

checksum, archive = ARGS
@assert open(io -> bytes2hex(sha256(io)), archive) == checksum
open(`gzip -dc $archive`) do io
    records = count(row -> haskey(row, "uuid"), catalog(io))
    println("Verified native catalog rows: ", records, " at ", checksum)
end
