#!/usr/bin/env python3
"""Prepare current production registry inputs without changing the pinned build queue."""
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest, sha256
import json
import os
import fcntl
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from build_census import julia_count
from discover_registries import update_registry_leads
from registry_census import AUTHORITY_INPUT, fixture_registries, read_registry
from storage_guard import STOP_AT

SCRIPTS = Path(__file__).resolve().parent
GENERAL_UUID = "23338594-aafe-5451-b93e-139f81909106"
SOURCES = {
    GENERAL_UUID: "JuliaRegistries/General",
    "c4d53e37-7e0e-4be9-ba6f-c27e01f48020": "ITensor/ITensorRegistry",
    "2efecdb0-7a2e-456a-9eaf-01cb596ca5a1": "ProjectTorreyPines/FuseRegistry.jl",
    "c72e0888-c1c3-11e8-0741-c1bd6f46e678": "HolyLab/HolyLabRegistry",
}
REFRESH_ALIASES = {
    ("1ab601d2-6f50-40ed-b955-b60aa8b1c9f1", "semiotic-ai/SemioticJLRegistry"): "ericphanson/SemioticJLRegistry",
    ("b7e9bab0-e757-11e9-222c-cd383ab81b13", "skleinbo/JuliaRegistry"): "skleinbo/JuliaRegistry.jl",
}
GWDG_REGISTRY = "https://gitlab.gwdg.de/eDLS/edls-public-registry"
GWDG_PROJECT_API = "https://gitlab.gwdg.de/api/v4/projects/41931"
REVISION = re.compile(r"([a-f0-9]{40})\.tar\.gz\Z")
ARCHIVE_LIMIT = 128 * 1024**2
PROBE_BATCH = 12
INTAKE = SCRIPTS.parent / "data/registry-intake.jsonl"
REGISTRY_FORMAT = b"registry-v2:deprecation-and-legacy-origin"


def poll_commit(repository, state):
    headers = {"User-Agent": "JuliaPackages catalog refresh", "Accept": "application/vnd.github+json"}
    if state.get("etag"):
        headers["If-None-Match"] = state["etag"]
    try:
        ref = "master" if repository == SOURCES[GENERAL_UUID] else "HEAD"
        with urlopen(Request(f"https://api.github.com/repos/{repository}/commits/{ref}", headers=headers), timeout=30) as response:
            commit = json.load(response)["sha"]
            if not re.fullmatch(r"[a-f0-9]{40}", commit):
                raise ValueError("Invalid registry commit hash")
            return {"commit": commit, "etag": response.headers.get("ETag")}
    except HTTPError as error:
        if error.code == 304 and state.get("commit"):
            return {key: state.get(key) for key in ("commit", "etag")}
        raise


def inventory_sources(census, *, historical=False):
    sources = {}
    with census.open() as stream:
        for line in stream:
            record = json.loads(line)
            rows = record["registrations"]
            if historical:
                rows = rows + record.get("historical_registrations", [])
            for row in rows:
                registry = row["registry"]
                sources.setdefault(registry["uuid"], registry)
    return sources


def inventory_archives(census):
    return {uuid: row["archive"] for uuid, row in inventory_sources(census, historical=True).items()}


def public_repository(uuid, row):
    if uuid in SOURCES:
        return SOURCES[uuid]
    source = urlsplit(row.get("url") or "")
    if source.geturl().removesuffix(".git") == GWDG_REGISTRY:
        return GWDG_REGISTRY
    repository = source.path.strip("/").removesuffix(".git") if source.hostname == "github.com" else ""
    alias = REFRESH_ALIASES.get((uuid, repository))
    if alias and row["archive"].startswith(alias.replace("/", "--") + "-"):
        return alias
    if not repository and (pin := REVISION.search(row["archive"])):
        repository = row["archive"][:pin.start() - 1].replace("--", "/", 1)
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) and not {".", ".."}.intersection(repository.split("/")):
        return repository


def probe_head(repository):
    if repository == GWDG_REGISTRY:
        url = f"{GWDG_PROJECT_API}/repository/commits/HEAD"
        with urlopen(url, timeout=12) as result:
            if result.url != url:
                raise ValueError("Public registry commit redirected")
            commit = json.load(result)["id"]
        if not re.fullmatch(r"[a-f0-9]{40}", commit):
            raise ValueError("Invalid public registry HEAD")
        return {"commit": commit}
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(["git", "-c", "credential.helper=", "-c", "http.followRedirects=false", "ls-remote",
                             f"https://github.com/{repository}.git", "HEAD"],
                            cwd="/", env=env, capture_output=True, text=True, timeout=12, check=True)
    commit, _, ref = result.stdout.strip().partition("\t")
    if ref != "HEAD" or not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Invalid public registry HEAD")
    return {"commit": commit}


def verified_archive(raw, uuid, repository, commit, replay=None, *, strict=False):
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Invalid registry commit hash")
    gitlab = repository == GWDG_REGISTRY
    name = urlsplit(repository).path.strip("/") if gitlab else repository
    archive = raw / f'{name.replace("/", "--")}-{commit}.tar.gz'
    if archive.is_file():
        candidate = archive
        if replay:
            with archive.open("rb") as cached, replay.open("rb") as reviewed:
                if file_digest(cached, "sha256").digest() != file_digest(reviewed, "sha256").digest():
                    raise ValueError("Cached registry archive differs from reviewed replay")
    else:
        candidate = archive.with_suffix(".partial")
        if replay:
            shutil.copyfile(replay, candidate)
        else:
            url = (f"{GWDG_PROJECT_API}/repository/archive.tar.gz?sha={commit}" if gitlab
                   else f"https://codeload.github.com/{repository}/tar.gz/{commit}")
            with urlopen(url, timeout=60) as response:
                if gitlab and response.url != url:
                    raise ValueError("Public registry archive redirected")
                with candidate.open("wb") as target:
                    remaining = ARCHIVE_LIMIT
                    while chunk := response.read(1024 * 1024):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("Registry archive exceeds byte limit")
                        target.write(chunk)
    rows = list(read_registry(candidate, strict=strict))
    if not rows or rows[0]["registry"]["uuid"] != uuid:
        raise ValueError("Registry archive does not match expected UUID")
    if gitlab and (rows[0]["registry"]["url"] or "").removesuffix(".git") != repository:
        raise ValueError("Registry archive does not match the reviewed GitLab origin")
    if candidate != archive:
        candidate.replace(archive)
    return archive.name


def refresh_general(root, *, replay=None, probe_only=False):
    receipt = root / "maintenance/general-feed.json"
    prior = json.loads(receipt.read_text()) if receipt.is_file() else {}
    active = prior.get("active")
    current = root / "registry-current" / active if active else None
    baseline = root / "registry-v3.jsonl"
    census = current / "registry.jsonl" if current else baseline
    active_sources = inventory_sources(census)
    prior_archives = inventory_archives(census)
    # Keep baseline registry priority stable even when a new release changes inventory order.
    archives = {uuid: prior_archives[uuid] for uuid in inventory_archives(baseline) if uuid in prior_archives}
    archives.update(prior_archives)
    raw = root / "raw/registries"
    states = dict(prior.get("sources", {}))
    excluded = fixture_registries()
    intake = {row["uuid"]: row for row in map(json.loads, INTAKE.read_text().splitlines())
              if row["uuid"] not in excluded}
    for uuid, state in states.items():
        if (archive := state.get("archive")) and (raw / archive).is_file():
            archives[uuid] = archive
    observed = datetime.now(timezone.utc).isoformat()
    sources = {uuid: public_repository(uuid, row) for uuid, row in active_sources.items()}
    for uuid, row in intake.items():
        repository = urlsplit(row["repository"])
        if row["repository"] == GWDG_REGISTRY:
            sources[uuid] = GWDG_REGISTRY
            continue
        if (repository.scheme != "https" or repository.netloc != "github.com"
                or repository.query or repository.fragment
                or not re.fullmatch(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository.path)
                or {".", ".."}.intersection(repository.path.split("/"))):
            raise ValueError("Invalid reviewed public registry destination")
        if uuid not in sources:
            sources[uuid] = repository.path[1:]
    if not replay:
        update_registry_leads(root, {repository.lower() for repository in sources.values() if repository}, probe_head,
                              active_uuids=active_sources.keys() - excluded)
    if replay:
        replays = {uuid: (commit, archive) for uuid, commit, archive in replay}
        if any(not sources.get(uuid) for uuid in replays):
            raise ValueError("Replay requires an active checkable registry authority")
        sources = {uuid: sources[uuid] for uuid in replays}
        heads = {uuid: {"commit": commit} for uuid, (commit, _) in replays.items()}
    else:
        for uuid, repository in sources.items():
            if not repository:
                states[uuid] = {"outcome": "no_public_checkable_origin", "checked_at": observed}
        alternates = sorted((uuid for uuid, repo in sources.items() if repo and uuid != GENERAL_UUID),
                            key=lambda uuid: (states.get(uuid, {}).get("checked_at", ""), uuid))
        reviewed = [uuid for uuid in alternates if uuid in intake][:2]
        rotating = [uuid for uuid in alternates if uuid not in reviewed][:PROBE_BATCH - len(reviewed)]
        sources = {uuid: sources[uuid] for uuid in [GENERAL_UUID, *reviewed, *rotating] if sources.get(uuid)}

        def check(uuid):
            try:
                if uuid == GENERAL_UUID and not probe_only:
                    return poll_commit(sources[uuid], states.get(uuid, {}))
                return probe_head(sources[uuid])
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                return error

        with ThreadPoolExecutor(max_workers=4) as pool:
            heads = dict(zip(sources, pool.map(check, sources)))
    for uuid, repository in sources.items():
        previous = states.get(uuid, {})
        head = heads[uuid]
        try:
            if isinstance(head, Exception):
                raise head
            existing = REVISION.search(archives.get(uuid, ""))
            state = "unchanged"
            if not existing or existing[1] != head["commit"]:
                if probe_only:
                    states[uuid] = {**previous, "observed_head": head["commit"], "repository": repository,
                                    "outcome": "changed_pending_archive", "checked_at": observed}
                    continue
                if shutil.disk_usage(root).free < STOP_AT:
                    raise OSError("Registry archive deferred at storage floor")
                candidate = replays[uuid][1] if replay else None
                if uuid not in archives and uuid in intake:
                    review = intake[uuid]
                    if candidate and head["commit"] != review["commit"]:
                        raise ValueError("New registry replay requires the reviewed commit")
                    if head["commit"] == review["commit"]:
                        candidate = candidate or raw / review["archive"]
                        if candidate.is_file():
                            with candidate.open("rb") as source:
                                if file_digest(source, "sha256").hexdigest() != review["sha256"]:
                                    raise ValueError("Reviewed archive digest differs")
                        else:
                            candidate = None
                name = verified_archive(raw, uuid, repository, head["commit"], candidate, strict=uuid in intake)
                if uuid in intake and head["commit"] == intake[uuid]["commit"]:
                    with (raw / name).open("rb") as source:
                        if file_digest(source, "sha256").hexdigest() != intake[uuid]["sha256"]:
                            raise ValueError("Reviewed registry checksum differs")
                archives[uuid] = name
                state = "verified_archive"
            states[uuid] = {**head, "observed_head": head["commit"], "repository": repository,
                            "archive": archives[uuid], "outcome": state, "checked_at": observed}
        except (OSError, KeyError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
            outcome = f"http_{error.code}" if isinstance(error, HTTPError) else type(error).__name__
            if isinstance(head, subprocess.CalledProcessError):
                outcome = "head_unavailable"
            elif isinstance(head, subprocess.TimeoutExpired):
                outcome = "head_timeout"
            states[uuid] = {**previous, "repository": repository, "outcome": outcome, "checked_at": observed}
            if isinstance(head, dict) and head.get("commit"):
                states[uuid]["observed_head"] = head["commit"]
            if replay:
                raise

    fingerprint = sha256(json.dumps(list(archives.items())).encode() + AUTHORITY_INPUT.read_bytes() + REGISTRY_FORMAT).hexdigest()
    def save():
        temporary = receipt.with_suffix(".partial")
        temporary.write_text(json.dumps({"sources": states, "active": active, "desired_generation": fingerprint}, sort_keys=True) + "\n")
        temporary.replace(receipt)

    save()
    generation = root / "registry-current" / fingerprint
    if probe_only:
        return current
    if generation.joinpath("ready").is_file():
        active = fingerprint
    elif shutil.disk_usage(root).free >= STOP_AT and all((raw / name).is_file() for name in archives.values()):
        generation.mkdir(parents=True, exist_ok=True)
        census = generation / "registry.jsonl"
        inventory_ready = generation / "inventory-ready"
        if not (census.is_file() and inventory_ready.is_file()):
            staged = generation / "registry-staged.jsonl"
            general_archive = archives[GENERAL_UUID]
            subprocess.run([sys.executable, SCRIPTS / "registry_census.py", "--production", "--output", staged,
                            raw / general_archive, *(raw / name for uuid, name in archives.items() if uuid != GENERAL_UUID)],
                           check=True)
            if inventory_archives(staged) != archives:
                raise ValueError("Prepared generation has missing or unexpected registry archives")
            staged.replace(census)
            inventory_ready.touch()
        environment = dict(os.environ, JULIA_DEPOT_PATH=str(root / "depot"), JULIA_NUM_PRECOMPILE_TASKS="1",
                           JULIA_PKG_GC_AUTO="false")
        with (root / "build-census/census.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if replay else fcntl.LOCK_NB))
            except BlockingIOError:
                return current
            # Reserve a Julia slot under the shared census lock before promoting the queue.
            if julia_count() < 2:
                subprocess.run([root / "toolchains/julia-1.13.5/bin/julia", f"--project={SCRIPTS.parent}", "--threads=1",
                                "--startup-file=no", "--compiled-modules=existing", SCRIPTS / "latest_dependency_edges.jl",
                                census, generation / "dependencies.tsv", generation / "build.tsv"], env=environment,
                               timeout=300, check=True)
                generation.joinpath("ready").touch()
                active = fingerprint
    save()
    return root / "registry-current" / active if active else None
