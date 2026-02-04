#!/usr/bin/env python3
"""Create a reproducible compressed bulk snapshot and checksum."""
import gzip
import hashlib
from pathlib import Path
import shutil
import sys


def compress(source, output):
    partial = output.with_suffix(".partial")
    with source.open("rb") as stream, partial.open("wb") as target:
        with gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0) as compressed:
            shutil.copyfileobj(stream, compressed)
    with partial.open("rb") as handle:
        checksum = hashlib.file_digest(handle, "sha256").hexdigest()
    partial.replace(output)
    return checksum


def write_checksum(checkfile, checksum, archive_name):
    partial = checkfile.with_suffix(".partial")
    partial.write_text(f"{checksum}  {archive_name}\n")
    partial.replace(checkfile)


if __name__ == "__main__":
    source = Path(sys.argv[1])
    output = source.with_suffix(source.suffix + ".gz")
    write_checksum(source.with_suffix(".sha256"), compress(source, output), output.name)
