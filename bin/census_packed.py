"""Pack exact registry snapshots and stage them for a single census shard."""

from copy import copy
from hashlib import file_digest, sha256
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
from time import time
import tomllib

from build_census import allocated_bytes
from recover_release_trees import archive_tree
from registry_census import REGISTRY_FILES
from storage_guard import STOP_AT


LAPTOP_FLOOR = 15_000_000_000
LAPTOP_RESUME = 18_000_000_000
SCRATCH_LIMIT = 8_000_000_000
SCRATCH_SHARDS = 2
SCRATCH_ROOT = Path.home() / ".codex-lanes/scratch/juliapackages-build"


class BuildStorageLimit(Exception):
    """Stop admitting work when a volume or the scratch tree hits its limit."""


class BuildPaused(BuildStorageLimit):
    """Wait for sustained laptop free space before admitting another shard."""


def laptop_ready(root, scratch=SCRATCH_ROOT):
    return laptop_sample(root, scratch) >= LAPTOP_FLOOR and not pause_active(root)


def pause_active(root):
    state = root / "build-census/laptop-pause.json"
    return state.is_file() and json.loads(state.read_bytes())["paused"]


def laptop_sample(root, scratch):
    free = shutil.disk_usage(scratch if scratch.exists() else Path.home()).free
    state = root / "build-census/laptop-pause.json"
    prior = json.loads(state.read_bytes()) if state.is_file() else {}
    if free < LAPTOP_FLOOR or prior.get("paused"):
        now = time()
        since = None
        if free >= LAPTOP_RESUME:
            since = prior.get("healthy_since") if 0 <= now - prior.get("observed_at", 0) <= 15 else None
            since = since or now
        updated = {"paused": since is None or now - since < 300,
                   "healthy_since": since, "observed_at": now, "free_bytes": free}
        partial = state.with_suffix(".partial")
        partial.write_text(json.dumps(updated))
        partial.replace(state)
    return free


def checksum(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def scratch_usage(root, scratch, *, before_shard=False):
    if shutil.disk_usage(root).free < STOP_AT:
        raise BuildStorageLimit("Sandia crossed the census free-space floor")
    free = laptop_sample(root, scratch)
    if before_shard and (free < LAPTOP_FLOOR or pause_active(root)):
        raise BuildPaused("Census admission paused for laptop free space")
    used = allocated_bytes(scratch)
    if used > SCRATCH_LIMIT // SCRATCH_SHARDS:
        raise BuildPaused("Census shard exceeded its laptop scratch allocation")
    return {"laptop_available_bytes": free, "scratch_allocated_bytes": used}


def write_packed(raw, target):
    """Strip the provider's outer directory and preserve only Pkg's registry tables."""
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r|*") as archive, tarfile.open(target, "w:gz", compresslevel=3) as output:
        paths = set()
        for row in archive:
            path = PurePosixPath(row.name)
            if not row.isfile() or path.name not in REGISTRY_FILES:
                continue
            relative = PurePosixPath(*path.parts[1:])
            if path.is_absolute() or ".." in path.parts or relative == PurePosixPath(".") or relative in paths:
                raise ValueError(f"Unsafe or duplicate registry table: {path}")
            paths.add(relative)
            member = copy(row)
            member.name = str(relative)
            member.pax_headers = {}
            with archive.extractfile(row) as content:
                output.addfile(member, content)


def packed_registry(root, staging, entry):
    uuid, pin = entry["uuid"], entry["sha256"]
    store = root / "build-census/packed-registries"
    index = store / "by-archive" / f"{pin}.json"
    filename = f"{uuid}.tar.gz"
    packed = staging / filename
    descriptor = packed.with_suffix("").with_suffix(".toml")
    if index.is_file():
        provenance = json.loads(index.read_bytes())
        tree = provenance["tree"]
        if not re.fullmatch(r"[a-f0-9]{40}", tree) or provenance["uuid"] != uuid:
            raise ValueError("Packed registry index identity mismatch")
        archived = store / tree
        shutil.copyfile(archived / filename, packed)
        if checksum(packed) != provenance["packed_sha256"]:
            raise ValueError("Packed registry archive checksum mismatch")
        shutil.copyfile(archived / descriptor.name, descriptor)
        if tomllib.loads(descriptor.read_text()) != descriptor_fields(uuid, tree, filename):
            raise ValueError("Packed registry descriptor identity mismatch")
    else:
        raw = (root / "raw/registries" / Path(entry["archive"]).name).read_bytes()
        if sha256(raw).hexdigest() != pin:
            raise ValueError("Registry archive checksum mismatch")
        write_packed(raw, packed)
        tree = archive_tree(packed.read_bytes())
        with tarfile.open(packed, "r:gz") as archive:
            if tomllib.loads(archive.extractfile("Registry.toml").read().decode())["uuid"] != uuid:
                raise ValueError("Registry archive UUID mismatch")
        descriptor.write_text("".join(f"{key} = {json.dumps(value)}\n" for key, value in
                                      descriptor_fields(uuid, tree, filename).items()))
        archived = store / tree
        if not archived.is_dir():
            index.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".pack-", dir=store) as temporary:
                fresh = Path(temporary) / tree
                fresh.mkdir()
                shutil.copyfile(packed, fresh / filename)
                shutil.copyfile(descriptor, fresh / descriptor.name)
                fresh.rename(archived)
        else:
            # Git identifies content independent of the provider's tar and gzip metadata.
            shutil.copyfile(archived / filename, packed)
            if archive_tree(packed.read_bytes()) != tree or (archived / descriptor.name).read_bytes() != descriptor.read_bytes():
                raise ValueError("Packed registry tree or descriptor mismatch")
        provenance = {"uuid": uuid, "tree": tree, "packed_sha256": checksum(packed)}
        partial = index.with_suffix(".partial")
        partial.write_text(json.dumps(provenance) + "\n")
        partial.replace(index)
    return descriptor, provenance


def descriptor_fields(uuid, tree, filename):
    return {"uuid": uuid, "git-tree-sha1": tree, "path": filename}


def authority_tables(descriptor):
    with tarfile.open(descriptor.with_suffix(".tar.gz"), "r|gz") as archive:
        return {member.name: archive.extractfile(member).read().decode() for member in archive
                if Path(member.name).name in {"Registry.toml", "Package.toml", "Versions.toml"}}
