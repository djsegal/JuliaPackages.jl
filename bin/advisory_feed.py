"""Refresh the official Julia OSV feed and match dated General release trees."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import shutil
from pathlib import Path, PurePosixPath
import re
import tarfile
import tempfile
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from build_census import GENERAL, julia_count
from storage_guard import STOP_AT, run_guarded

ORIGIN = "https://github.com/JuliaLang/SecurityAdvisories.jl"
HEAD = "https://api.github.com/repos/JuliaLang/SecurityAdvisories.jl/git/ref/heads/generated/osv"
COMMIT = re.compile(r"[a-f0-9]{40}")
ADVISORY = re.compile(r"JLSEC-(\d{4})-[0-9]+")
VERSION = re.compile(r"[0-9][A-Za-z0-9.+-]{0,62}")
MAX_ARCHIVE = 12_000_000
MATCH_SCHEMA = 2


def download(url, limit):
    with urlopen(Request(url, headers={"User-Agent": "JuliaPackages catalog"}), timeout=20) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Exceeded official advisory transfer limit")
    return data


def write_json(path, data):
    stage = path.with_suffix(".partial")
    stage.write_text(json.dumps(data, sort_keys=True) + "\n")
    stage.replace(path)


def records(archive, revision):
    seen = set()
    expanded = 0
    with tarfile.open(archive, "r|gz") as source:
        for index, member in enumerate(source):
            path = PurePosixPath(member.name)
            expanded += member.size
            if index >= 20_000 or expanded > 100_000_000:
                raise ValueError("Exceeded official advisory archive bounds")
            if not member.isfile() or path.suffix != ".json":
                continue
            if len(path.parts) != 3 or not path.parts[0].endswith("-" + revision) or member.size > 200_000:
                raise ValueError("Unexpected official advisory path")
            row = json.loads(source.extractfile(member).read())
            identifier = ADVISORY.fullmatch(row["id"])
            if not identifier or identifier[1] != path.parts[1] or path.stem != row["id"] or row["id"] in seen:
                raise ValueError("Advisory path and identifier differ")
            seen.add(row["id"])
            yield row, f"{ORIGIN}/blob/{revision}/{path.parts[1]}/{path.name}"
    if not seen:
        raise ValueError("Empty official advisory archive")


def bounds(entry):
    ranges, versions = entry.get("ranges", []), entry.get("versions", [])
    if not (ranges or versions) or not all(VERSION.fullmatch(bound) for bound in versions):
        raise ValueError("Unsupported explicit version scope")
    result = []
    for group in ranges:
        if group["type"] != "SEMVER" or not group.get("events"):
            raise ValueError("Unsupported advisory range type")
        span = []
        for index, event in enumerate(group["events"]):
            if len(event) != 1:
                raise ValueError("Ambiguous advisory event")
            kind, value = next(iter(event.items()))
            allowed = {"fixed", "last_affected", "limit"} if index % 2 else {"introduced"}
            if kind not in allowed or not VERSION.fullmatch(value):
                raise ValueError("Unsupported advisory event")
            span.append(f"{kind}:{value}")
        result.append(",".join(span))
    return ";".join(result), versions


def package_index(census):
    packages = {}
    with census.open() as stream:
        for raw in stream:
            package = json.loads(raw)
            for entry in package["registrations"]:
                if entry["registry"]["uuid"] == GENERAL:
                    packages[package["uuid"]] = entry
    return packages


def prepare(archive, revision, census, query_path):
    packages = package_index(census)
    names = defaultdict(list)
    for uuid, registry in packages.items():
        names[registry["name"]].append(uuid)
    rows, relationships = {}, []
    counts = Counter()

    def package_row(uuid):
        registry = packages[uuid]
        if uuid not in rows:
            rows[uuid] = dict(name=registry["name"], registry=GENERAL, advisories={}, withdrawn={},
                              unclassified={}, identity_review={},
                              releases={version: {"tree": value["git-tree-sha1"], "advisory_ids": []}
                                        for version, value in registry["versions"].items()
                                        if VERSION.fullmatch(version) and COMMIT.fullmatch(value.get("git-tree-sha1", ""))})
        return rows[uuid]

    with query_path.open("w") as query_file:
        for advisory, source in records(archive, revision):
            counts["feed_records"] += 1
            counts["withdrawn_records"] += bool(advisory.get("withdrawn"))
            for entry in advisory.get("affected", []):
                identity = entry["package"]
                name = identity["name"]
                purl = urlsplit(identity.get("purl", ""))
                uuids = parse_qs(purl.query).get("uuid", [])
                uuid = uuids[0] if len(uuids) == 1 else None
                registry = packages.get(uuid)
                if (identity["ecosystem"] != "Julia" or purl.scheme != "pkg"
                        or purl.path != f"julia/{name}" or not registry or registry["name"] != name):
                    counts["unmatched_identity"] += 1
                    if identity["ecosystem"] == "Julia" and not advisory.get("withdrawn"):
                        candidates = set(names[name]) | (set(uuids) & packages.keys())
                        for candidate in sorted(candidates):
                            package_row(candidate)["identity_review"][advisory["id"]] = {
                                "source": source, "claimed_name": name, "claimed_uuids": uuids,
                                "reason": "Julia advisory name and UUID could not both be confirmed",
                            }
                            counts["identity_review_candidates"] += 1
                    continue
                row = package_row(uuid)
                identifier = advisory["id"]
                if advisory.get("withdrawn"):
                    row["withdrawn"][identifier] = {"source": source, "withdrawn": advisory["withdrawn"]}
                    continue
                try:
                    query, versions = bounds(entry)
                except (KeyError, TypeError, ValueError):
                    counts["unsupported_ranges"] += 1
                    row["unclassified"][identifier] = {"source": source}
                    continue
                counts["supported_relationships"] += 1
                row["advisories"][identifier] = {"source": source, "modified": advisory["modified"]}
                ordinal = len(relationships)
                relationships.append((uuid, identifier))
                for version, release in row["releases"].items():
                    if version in versions:
                        release["advisory_ids"].append(identifier)
                    elif query:
                        counts["version_checks"] += 1
                        if counts["version_checks"] > 400_000:
                            raise ValueError("Exceeded exact advisory version-check budget")
                        query_file.write(f"{ordinal}\t{version}\t{query}\n")
    return rows, relationships, counts


def match(root, job, query, output):
    from advisory_pilot import MATCHER

    julia_root = root / "toolchains/julia-1.13.5"
    profile = Path(__file__).with_name("sandia-census-offline.sb").resolve()
    script = job / "match.jl"
    script.write_text(MATCHER.replace("for line in eachline()", "for line in eachline(ARGS[1])"))
    (job / "depot").mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(job), "TMPDIR": str(job), "JULIA_LOAD_PATH": "@stdlib",
           "JULIA_DEPOT_PATH": f"{job}/depot:{julia_root}/share/julia", "JULIA_PKG_SERVER": "",
           "JULIA_NUM_THREADS": "1", "JULIA_NUM_PRECOMPILE_TASKS": "1", "JULIA_PKG_PRECOMPILE_AUTO": "0",
           "JULIA_PKG_GC_AUTO": "false"}
    command = ["/usr/bin/sandbox-exec", "-D", f"JOB_DIR={job}", "-D", f"SOURCE_DIR={job}",
               "-D", f"JULIA_ROOT={julia_root}", "-f", str(profile), str(julia_root / "bin/julia"),
               "--startup-file=no", "--compiled-modules=existing", "--pkgimages=existing", str(script), str(query)]
    with (root / "build-census/census.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if julia_count():
            return False
        with output.open("x") as stream:
            return run_guarded(command, root, 30, log=stream, julia_count=julia_count, cwd=job, env=env) == "verified"


def refresh(root, generation, census, *, local_archive=None, revision=None):
    if not generation or shutil.disk_usage(root).free < STOP_AT + MAX_ARCHIVE:
        return
    folder = root / "raw/julia-advisories"
    folder.mkdir(exist_ok=True)
    pointer = folder / "current.json"
    prior = json.loads(pointer.read_text()) if pointer.is_file() else {}
    now = datetime.now(timezone.utc)
    last = datetime.fromisoformat(prior.get("checked_at", prior["observed_at"])) if prior else None
    checked = local_archive is None and (not last or (now - last).total_seconds() >= 86400)
    if checked:
        revision = json.loads(download(HEAD, 128_000))["object"]["sha"]
    revision = revision or prior["source_revision"]
    if not COMMIT.fullmatch(revision):
        raise ValueError("Expected an immutable official advisory revision")
    if (prior.get("source_revision") == revision and prior.get("registry_generation") == generation
            and prior.get("match_schema") == MATCH_SCHEMA):
        if checked:
            write_json(pointer, {**prior, "checked_at": now.isoformat()})
        return prior
    job = Path(tempfile.mkdtemp(prefix="match-", dir=folder))
    retained = folder / f"{revision}.tar.gz"
    archive = retained
    if not retained.is_file():
        body = local_archive.read_bytes() if local_archive else download(
            f"https://codeload.github.com/JuliaLang/SecurityAdvisories.jl/tar.gz/{revision}", MAX_ARCHIVE)
        if len(body) > MAX_ARCHIVE:
            raise ValueError("Exceeded official advisory archive limit")
        archive = job / retained.name
        archive.write_bytes(body)
    if archive.stat().st_size > MAX_ARCHIVE:
        raise ValueError("Exceeded official advisory archive limit")
    digest = sha256(archive.read_bytes()).hexdigest()
    if prior.get("source_revision") == revision and prior["feed_sha256"] != digest:
        raise ValueError("Immutable advisory archive changed")
    query, result = job / "query.tsv", job / "matches.tsv"
    rows, links, counts = prepare(archive, revision, census, query)
    start = monotonic()
    if not match(root, job, query, result):
        return
    for line in result.read_text().splitlines():
        index, version = line.split("\t")
        uuid, identifier = links[int(index)]
        rows[uuid]["releases"][version]["advisory_ids"].append(identifier)
    for row in rows.values():
        for release in row["releases"].values():
            release["advisory_ids"] = sorted(set(release["advisory_ids"]))
    projection = folder / f"{revision}-{generation}.json"
    if projection.is_file():
        projection = folder / f"{revision}-{generation}-v{MATCH_SCHEMA}.json"
    observed_at = now.isoformat()
    metadata = dict(source=f"{ORIGIN}/tree/{revision}", source_revision=revision, feed_sha256=digest,
                    registry_generation=generation, observed_at=observed_at,
                    counts=dict(counts), package_count=len(rows), match_seconds=round(monotonic() - start, 3),
                    match_schema=MATCH_SCHEMA)
    if archive != retained:
        archive.replace(retained)
    write_json(projection, {**metadata, "packages": rows})
    write_json(pointer, {**metadata, "projection": projection.name, "checked_at": now.isoformat() if checked else prior.get("checked_at", observed_at)})
    return metadata


def projection_path(root):
    pointer = root / "raw/julia-advisories/current.json"
    if pointer.is_file():
        name = json.loads(pointer.read_text())["projection"]
        if re.fullmatch(r"[a-f0-9]{40}-[a-f0-9]{64}(?:-v[0-9]+)?\.json", name):
            return pointer.parent / name
