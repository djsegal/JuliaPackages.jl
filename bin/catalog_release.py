#!/usr/bin/env python3
"""Create a reproducible compressed bulk snapshot and checksum."""
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sys


# Snapshot identity includes compressed bytes. Python changed the gzip default in 3.15.
COMPRESSION_LEVEL = 9


def fixture_history_bytes(tombstones):
    return (json.dumps(tombstones, sort_keys=True) + "\n").encode()


def compress(source, output, *, tombstones=None):
    # The compressed archive identifies the snapshot. Include the exclusion
    # history digest in the gzip filename without changing the JSONL records.
    name = ""
    if tombstones:
        history = hashlib.sha256(fixture_history_bytes(tombstones)).hexdigest()
        name = f"catalog-{history}.jsonl"
    partial = output.with_suffix(".partial")
    with source.open("rb") as stream, partial.open("wb") as target:
        with gzip.GzipFile(filename=name, fileobj=target, mode="wb", mtime=0, compresslevel=COMPRESSION_LEVEL) as compressed:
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
