using SHA, Tar

@assert VERSION == v"1.13.5"
@assert Base.GIT_VERSION_INFO.commit == "f7631d187504626452bee31f4609bbd0ffbcad16"
work = only(ARGS)
input = joinpath(work,"input")
output = joinpath(work,"output")
archive = joinpath(work,"source.tar.gz")
mkpath(joinpath(input,"nested"))
mkpath(output)
write(joinpath(input,"hello.txt"),"Julia package evidence\n")
write(joinpath(input,"nested","data.bin"),UInt8[0, 1, 2, 255])
open(pipeline(`/usr/bin/gzip -n -c`, stdout=archive),"w") do gzip
    Tar.create(input,gzip)
end
open(`/usr/bin/gzip -dc $archive`,"r") do tar
    Tar.extract(tar,output)
end
@assert readdir(input)==readdir(output)
@assert readdir(joinpath(input,"nested"))==readdir(joinpath(output,"nested"))
for path in ("hello.txt", "nested/data.bin")
    @assert read(joinpath(input,path))==read(joinpath(output,path))
end
println("julia=",VERSION)
println("tar=",pkgversion(Tar))
println("platform=",Sys.MACHINE)
println("archive_sha256=",bytes2hex(open(sha256,archive)))
println("archive_bytes=",filesize(archive))
