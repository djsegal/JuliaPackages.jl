#!/usr/bin/env python3
"""Evaluate a bounded Julia OSV cohort against General versions using Julia ordering."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

from build_census import GENERAL

SOURCE = "https://osv-vulnerabilities.storage.googleapis.com/Julia/all.zip"
COHORT = {"HTTP", "URIs", "Bzip2_jll", "Python_jll"}
MATCHER = r"""
function affected(version, events)
    active = false
    for event in split(events, ",")
        operation, bound = split(event, ":", limit=2)
        if operation == "introduced"
            active = bound == "0" || version >= VersionNumber(bound)
        elseif operation == "last_affected"
            active && version <= VersionNumber(bound) && return true
            active = false
        elseif operation in ("fixed", "limit")
            active && version < VersionNumber(bound) && return true
            active = false
        else
            error("Unsupported advisory event")
        end
    end
    active
end

@assert affected(v"1.0.7-rc1", "introduced:0,fixed:1.0.7+0")
@assert !affected(v"1.0.7+0", "introduced:0,fixed:1.0.7+0")
@assert affected(v"1.0.7+1", "introduced:0,last_affected:1.0.7+1")
@assert !affected(v"1.0.7+2", "introduced:0,last_affected:1.0.7+1")
@assert !affected(v"1.5.0", "introduced:1.0.0,fixed:1.4.0,introduced:2.0.0")
for line in eachline()
    id, version, ranges = split(line, '\t')
    if any(events -> affected(VersionNumber(version), events), split(ranges, ";"))
        println(id, '\t', version)
    end
end
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("registry", type=Path)
    parser.add_argument("observed_at")
    parser.add_argument("--julia", default="julia")
    args = parser.parse_args()
    packages = {}
    with args.registry.open() as stream:
        for package in map(json.loads, stream):
            for entry in package["registrations"]:
                if entry["registry"]["uuid"] == GENERAL and entry["name"] in COHORT:
                    packages[package["uuid"]] = entry
    assert {row["name"] for row in packages.values()} == COHORT

    archive_sha = sha256(args.archive.read_bytes()).hexdigest()
    results = {uuid: {"uuid": uuid, "source": SOURCE, "observed_at": args.observed_at,
                      "feed_sha256": archive_sha, "registry": GENERAL,
                      "advisories": {}, "releases": {
                          version: {"tree": entry["git-tree-sha1"], "advisory_ids": []}
                          for version, entry in package["versions"].items()
                          if entry.get("git-tree-sha1") and not entry.get("yanked")}}
               for uuid, package in packages.items()}
    relationships = []
    queries = []
    with ZipFile(args.archive) as source:
        for file in sorted(source.namelist()):
            if not file.endswith(".json"):
                continue
            advisory = json.loads(source.read(file))
            advisory_id = advisory["id"]
            if not re.fullmatch(r"JLSEC-\d{4}-\d+", advisory_id):
                raise ValueError(f"Unexpected advisory ID: {advisory_id}")
            if advisory.get("withdrawn"):
                continue
            for entry in advisory["affected"]:
                identity = entry["package"]
                name = identity["name"]
                if name not in COHORT:
                    continue
                purl = urlsplit(identity.get("purl", ""))
                uuid, = parse_qs(purl.query)["uuid"]
                assert purl.scheme == "pkg" and purl.path == f"julia/{name}" and identity["ecosystem"] == "Julia"
                assert packages[uuid]["name"] == name
                ranges = entry.get("ranges", [])
                versions = entry.get("versions", [])
                if not all(row["type"] == "SEMVER" and row["events"] for row in ranges):
                    raise ValueError(f"Unsupported range in {advisory_id}")
                if not ranges and not versions:
                    raise ValueError(f"Missing release bounds in {advisory_id}")
                result = results[uuid]
                result["advisories"][advisory_id] = {
                    "source": f"https://github.com/JuliaLang/SecurityAdvisories.jl/blob/generated/osv/{advisory_id.split('-')[1]}/{advisory_id}.json",
                    "modified": advisory["modified"], "ranges": ranges, "versions": versions}
                ordinal = len(relationships)
                relationships.append((uuid, advisory_id))
                events = ";".join(",".join(f"{operation}:{bound}" for event in row["events"]
                                          for operation, bound in event.items()) for row in ranges)
                for version, release in result["releases"].items():
                    if version in versions:
                        release["advisory_ids"].append(advisory_id)
                    elif events:
                        queries.append(f"{ordinal}\t{version}\t{events}")

    matches = subprocess.run([args.julia, "--startup-file=no", "--threads=1", "-e", MATCHER],
                             input="\n".join(queries), text=True, capture_output=True, check=True)
    for line in matches.stdout.splitlines():
        index, version = line.split("\t")
        uuid, advisory_id = relationships[int(index)]
        results[uuid]["releases"][version]["advisory_ids"].append(advisory_id)
    for uuid in sorted(results):
        for release in results[uuid]["releases"].values():
            release["advisory_ids"] = sorted(set(release["advisory_ids"]))
        print(json.dumps(results[uuid], sort_keys=True))


if __name__ == "__main__":
    main()
