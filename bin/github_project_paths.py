"""Follow bounded package declarations in an exact public GitHub root environment."""
from collections import Counter
import hashlib
import re
import subprocess
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from confirm_project_sources import (
    inspect_local_sources, inspect_workspace, local_source_projects, pinned_blob_reader, workspace_projects,
)

PATH_LIMIT = 32
PUBLIC_READ_LIMIT = 100


def declared_projects(root, repository, revision, project_path):
    if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", repository) or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Expected an exact public GitHub commit")

    key = hashlib.sha256(repository.encode()).hexdigest() + ".git"
    for directory in ("repos", "repos-unregistered"):
        mirror = root / directory / key
        if not mirror.is_dir():
            continue
        try:
            if subprocess.check_output(["git", "--git-dir", mirror, "config", "remote.origin.url"],
                                       text=True, timeout=5).strip().lower().removesuffix(".git") != repository.lower():
                continue
            workspace = inspect_workspace(mirror, revision, repository, limit=PATH_LIMIT)
            local = inspect_local_sources(mirror, revision, repository, project_path, limit=PATH_LIMIT, exclude_support=True)
        except (ValueError, FileNotFoundError, subprocess.SubprocessError):
            continue
        readmes(workspace, local, pinned_blob_reader(mirror, revision, repository, PATH_LIMIT))
        return workspace, local, 0

    files = {}

    def blob(path):
        if path not in files:
            if len(files) >= PUBLIC_READ_LIMIT:
                raise ValueError("Public file read budget exhausted")
            address = f"https://raw.githubusercontent.com/{repository.removeprefix('https://github.com/')}/{revision}/{quote(path, safe='/')}"
            try:
                request = Request(address, headers={"User-Agent": "JuliaPackages Project confirmation"})
                with urlopen(request, timeout=8) as response:
                    body = response.read(500_001)
            except HTTPError as error:
                if error.code != 404:
                    raise
                files[path] = None
            else:
                files[path] = body
        body = files[path]
        if body is None:
            raise FileNotFoundError(path)
        if not 0 < len(body) <= 500_000:
            raise ValueError("Public Project or module exceeds file limit")
        return hashlib.sha1(f"blob {len(body)}\0".encode() + body).hexdigest(), body

    workspace = workspace_projects(blob, revision, repository, PATH_LIMIT, "verified_public_commit")
    local = local_source_projects(blob, revision, repository, project_path, PATH_LIMIT, "verified_public_commit", exclude_support=True)
    readmes(workspace, local, blob)
    return workspace, local, len(files)


def readmes(workspace, local, blob):
    checked = {}
    for proof in workspace["proofs"] + local["proofs"]:
        if not proof["subdir"]:
            continue
        path = proof["subdir"] + "/README.md"
        if path not in checked:
            try:
                oid, body = blob(path)
                checked[path] = {"oid": oid, "text": body.decode()} if len(body) <= 150_000 else None
            except (FileNotFoundError, UnicodeError, ValueError):
                checked[path] = None
        if checked[path]:
            proof["readme"] = checked[path]


def environment_members(root, observation):
    revision = (observation["forge"].get("defaultBranchRef") or {}).get("target", {}).get("oid") or ""
    repository = observation["repository"]
    workspace, local, reads = declared_projects(root, repository, revision, observation["project_path"])
    members = {}
    counts = Counter(workspace["counts"])
    counts.update(local["counts"])
    for proof in workspace["proofs"] + local["proofs"]:
        subdir = proof["subdir"]
        if not subdir:
            continue
        forge = {key: value for key, value in observation["forge"].items() if key != "readme"}
        if readme := proof.pop("readme", None):
            forge["readme"] = readme
        members.setdefault(subdir, {
            "candidate": observation["candidate"], "status": "verified",
            "registrations": [], "repository": repository, "subdir": subdir,
            "forge": forge,
            "name": proof["name"], "uuid": proof["uuid"], "project_blob": proof["project_blob"],
            "module_oid": proof["module"]["blob"], "project_declarations": proof,
            "project": {key: proof[key] for key in ("name", "uuid", "version", "deps", "weakdeps", "extensions", "compat")
                        if key in proof},
        })
    return members, {"outcomes": counts, "public_file_reads": reads}
