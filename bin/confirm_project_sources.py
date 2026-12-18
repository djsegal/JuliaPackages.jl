#!/usr/bin/env python3
"""Check bounded unregistered source claims against immutable local mirror objects."""
import argparse
from collections import Counter, deque
from datetime import datetime, timezone
from codecs import BOM_UTF8
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import tomllib
from urllib.parse import quote
from uuid import UUID
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from compose_catalog import project_revision
from registry_census import public_url
from reviewed_intake import CODEBERG, EMSE

HASH = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
LINE_TRIVIA = rb"(?:[ \t]*(?:\#(?!\=)[^\r\n]*)?\r?\n)*"
STATIC_INCLUDE = re.compile(
    LINE_TRIVIA + rb'[ \t]*Base\.include\(@__MODULE__,[ \t]*'
    rb'(?:"([A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*\.jl)"|'
    rb'joinpath\(@__DIR__,[ \t]*"\.\.",[ \t]*"([A-Za-z0-9_-]+\.jl)"\))\)[ \t]*'
    + rb"(?:\r?\n" + LINE_TRIVIA + rb")?"
)


def static_module_target(body, module_path, name, blob):
    """Verify one literal source-relative shim without evaluating Julia."""
    shim = STATIC_INCLUDE.fullmatch(body.removeprefix(BOM_UTF8))
    if not shim:
        return None
    directory = posixpath.dirname(module_path)
    if shim[2]:
        # One parent from the conventional src entry stays inside the package.
        if posixpath.basename(directory) != "src" or posixpath.basename(module_path) != name + ".jl":
            return None
        target = posixpath.join(posixpath.dirname(directory), shim[2].decode())
    else:
        target = posixpath.join(directory, shim[1].decode())
    try:
        oid, source = blob(target)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    # Accept a leading module docstring, with no interpolation or escaped delimiters.
    prefix = LINE_TRIVIA + rb'(?:[ \t]*"""(?:(?!""")[^$\\])*"""[ \t]*\r?\n' + LINE_TRIVIA + rb")?"
    if not re.match(prefix + rb"[ \t]*(?:baremodule|module)[ \t]+" + re.escape(name.encode()) + rb"(?=[ \t]*(?:\r?\n|\#|$))",
                    source.removeprefix(BOM_UTF8)):
        return None
    return {"path": target, "blob": oid, "sha256": sha256(source).hexdigest()}


class NonRegularFile(ValueError):
    pass


def git_blob_reader(git, revision, max_bytes):
    def blob(path):
        entry = git("ls-tree", "-z", revision, "--", path)
        if not entry:
            raise FileNotFoundError(path)
        header, _, found = entry.rstrip(b"\0").partition(b"\t")
        if found != path.encode() or not header.startswith((b"100644 blob ", b"100755 blob ")):
            raise NonRegularFile(path)
        oid = header.split()[2].decode()
        if not 0 < int(git("cat-file", "-s", oid)) <= max_bytes:
            raise ValueError("blob_size")
        return oid, git("cat-file", "blob", oid)

    return blob


def inspect(row, mirror, revision, prefix, *, env=None):
    def git(*args):
        return subprocess.check_output(["git", "--git-dir", mirror, *args], stderr=subprocess.DEVNULL, timeout=10, env=env)

    blob = git_blob_reader(git, revision, 250_000)
    try:
        if git("cat-file", "-t", revision) != b"commit\n":
            return "missing_commit", None
    except subprocess.CalledProcessError:
        return "missing_commit", None
    for filename in ("JuliaProject.toml", "Project.toml"):
        path = prefix + filename
        try:
            project_blob, body = blob(path)
            break
        except FileNotFoundError:
            continue
        except NonRegularFile:
            return "non_regular_project", None
    else:
        return "missing_project", None
    try:
        return confirm(row, revision, prefix, path, project_blob, body, blob, "verified_bare_mirror")
    except NonRegularFile:
        return "non_regular_module", None


def confirm(row, revision, prefix, path, project_blob, body, blob, method):
    fields = tomllib.loads(body.decode())
    declared = fields.get("uuid")
    if fields.get("name") != row["name"] or not isinstance(declared, str) or declared.lower() != row["uuid"].lower():
        return "project_identity_mismatch", None
    module_path = f'{prefix}src/{row["name"]}.jl'
    try:
        module_blob, module = blob(module_path)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "missing_module", None
    if row.get("module_oid") and row["module_oid"] != module_blob:
        return "module_blob_mismatch", None
    module_evidence = {"blob": module_blob, "path": module_path}
    if not re.search(rb"^\s*(?:baremodule|module)\s+" + re.escape(row["name"].encode()) + rb"\b",
                     module.removeprefix(BOM_UTF8), re.M):
        target = static_module_target(module, module_path, row["name"], blob)
        if not target:
            return "module_declaration_mismatch", None
        module_evidence["static_include"] = target
    repository = row["repository"]
    browse = "/blob/"
    if repository.startswith("https://gitlab.com/") or EMSE.fullmatch(repository):
        browse = "/-/blob/"
    elif CODEBERG.fullmatch(repository.removesuffix(".git")):
        browse = "/src/commit/"
    return "confirmed", {
        **{key: fields[key] for key in ("version", "deps", "weakdeps", "extensions", "compat") if key in fields},
        "uuid": row["uuid"], "name": row["name"], "repository": repository, "subdir": row.get("subdir"),
        "revision": revision, "scope": "verified_repository_commit", "verification": method,
        "path": path, "project_blob": project_blob, "sha256": sha256(body).hexdigest(),
        "source": repository.removesuffix(".git") + browse + revision + "/" + quote(path),
        "module": module_evidence,
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }


WORKSPACE_SUPPORT = frozenset("test tests docs doc bench benchmark benchmarks fixture fixtures example examples".split())


def pinned_blob_reader(mirror, revision, repository, limit):
    if not HASH.fullmatch(revision) or not public_url(repository):
        raise ValueError("Expected a pinned public repository")
    if not 1 <= limit <= 500:
        raise ValueError("Project limit must be between 1 and 500")

    def git(*args):
        return subprocess.check_output(["git", "--git-dir", mirror, *args], stderr=subprocess.DEVNULL, timeout=10)

    if git("cat-file", "-t", revision) != b"commit\n":
        raise ValueError("Expected a Git commit")
    return git_blob_reader(git, revision, 500_000)


def repository_path(base, declared):
    if not isinstance(declared, str) or not re.fullmatch(r"[A-Za-z0-9_. /-]+", declared):
        return None
    parts = base.split("/") if base else []
    for part in declared.split("/"):
        if part.casefold() == ".git" or not part:
            return None
        if part == "..":
            if not parts:
                return None
            parts.pop()
        elif part != ".":
            parts.append(part)
    return "/".join(parts)


def inspect_local_sources(mirror, revision, repository, project_path, limit=80, *, exclude_support=False):
    """Prove same-commit path targets and leave reusable-package review to intake."""
    if (repository_path("", project_path) != project_path
            or posixpath.basename(project_path) not in {"Project.toml", "JuliaProject.toml"}):
        raise ValueError("Expected a package-local project path")
    blob = pinned_blob_reader(mirror, revision, repository, limit)
    return local_source_projects(blob, revision, repository, project_path, limit, "verified_bare_mirror", exclude_support=exclude_support)


def local_source_projects(blob, revision, repository, project_path, limit, method, *, exclude_support=False):
    project_oid, body = blob(project_path)
    project = tomllib.loads(body.decode("utf-8-sig"))
    dependencies = {key: value for group in ("weakdeps", "deps")
                    if isinstance(project.get(group), dict) for key, value in project[group].items()}
    sources = project.get("sources", {})
    if not isinstance(sources, dict):
        return {"counts": Counter(), "proofs": []}
    outcomes = Counter()
    proofs = []
    declarations = [(name, source["path"]) for name, source in sources.items()
                    if isinstance(source, dict) and "path" in source]
    outcomes["over_limit"] = max(0, len(declarations) - limit)
    for name, declared in sorted(declarations)[:limit]:
        target = repository_path(posixpath.dirname(project_path), declared)
        if target is None:
            outcomes["unsafe_path"] += 1
            continue
        if exclude_support and any(part.casefold() in WORKSPACE_SUPPORT for part in target.split("/")):
            outcomes["excluded_support_project"] += 1
            continue
        uuid = dependencies.get(name)
        try:
            valid = re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) and UUID(uuid).int
        except (AttributeError, TypeError, ValueError):
            valid = False
        if not valid:
            outcomes["invalid_dependency"] += 1
            continue
        prefix = target + "/" if target else ""
        for filename in ("JuliaProject.toml", "Project.toml"):
            path = prefix + filename
            try:
                oid, contents = blob(path)
                break
            except FileNotFoundError:
                continue
            except ValueError:
                contents = None
                break
        else:
            outcomes["missing_project"] += 1
            continue
        if contents is None:
            outcomes["invalid_target"] += 1
            continue
        row = dict(uuid=uuid, name=name, repository=repository, subdir=target or None)
        try:
            status, evidence = confirm(row, revision, prefix, path, oid, contents, blob, method)
        except (UnicodeError, ValueError):
            outcomes["invalid_target"] += 1
            continue
        outcomes[status] += 1
        if evidence:
            evidence.update(scope="verified_local_dependency_commit", declared_path=declared,
                            owner_path=project_path, owner_blob=project_oid, owner_uuid=project.get("uuid"))
            proofs.append(evidence)
    return {"counts": outcomes, "proofs": proofs}


def inspect_workspace(mirror, revision, repository, limit=80):
    """Follow explicit workspace members in one Git tree, with a fixed global visit limit."""
    blob = pinned_blob_reader(mirror, revision, repository, limit)
    return workspace_projects(blob, revision, repository, limit, "verified_bare_mirror")


def workspace_projects(blob, revision, repository, limit, method):
    queue = deque([("", None)])
    visited = {""}
    proofs = []
    outcomes = Counter()
    while queue:
        subdir, parent = queue.popleft()
        prefix = subdir + "/" if subdir else ""
        for filename in ("JuliaProject.toml", "Project.toml"):
            path = prefix + filename
            try:
                oid, body = blob(path)
                break
            except FileNotFoundError:
                continue
            except ValueError:
                body = b""
                break
        else:
            outcomes["missing_project"] += 1
            continue
        if not body:
            outcomes["invalid_project"] += 1
            continue

        try:
            project = tomllib.loads(body.decode())
        except (UnicodeError, ValueError):
            outcomes["invalid_project"] += 1
            continue
        workspace = project.get("workspace")
        children = workspace.get("projects") if isinstance(workspace, dict) else None
        if isinstance(children, list):
            for child in children:
                if not isinstance(child, str) or not re.fullmatch(r"[A-Za-z0-9_. /-]+", child):
                    outcomes["unsafe_path"] += 1
                    continue
                parts = child.split("/")
                if any(part.casefold() in {"", ".", "..", ".git"} for part in parts):
                    outcomes["unsafe_path"] += 1
                    continue
                if any(part.casefold() in WORKSPACE_SUPPORT for part in parts):
                    outcomes["excluded_support_project"] += 1
                    continue
                member = prefix + child
                if member in visited:
                    continue
                if len(visited) >= limit:
                    outcomes["visit_limit"] += 1
                    continue
                visited.add(member)
                queue.append((member, path))
        if not parent:
            continue
        name, uuid = project.get("name"), project.get("uuid")
        try:
            valid = isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) and UUID(uuid).int
        except (AttributeError, TypeError, ValueError):
            valid = False
        if not valid:
            outcomes["workspace_environment"] += 1
            continue
        row = dict(name=name, uuid=uuid, repository=repository, subdir=subdir)
        try:
            status, evidence = confirm(row, revision, prefix, path, oid, body, blob, method)
        except (UnicodeError, ValueError):
            outcomes["invalid_target"] += 1
            continue
        outcomes[status] += 1
        if evidence:
            evidence.update(scope="verified_workspace_commit", workspace_parent=parent)
            proofs.append(evidence)
    return {"counts": outcomes, "proofs": proofs}


def inspect_github(row, cache, revision, prefix):
    repository = row["repository"].removesuffix(".git")
    origin = repository.removeprefix("https://github.com/")
    base = f"https://raw.githubusercontent.com/{origin}/{revision}/"

    def blob(path):
        url = base + quote(path)
        target = cache / sha256(url.encode()).hexdigest()
        if target.is_file():
            data = target.read_bytes()
        else:
            try:
                with urlopen(Request(url, headers={"User-Agent": "JuliaPackages source verification"}), timeout=15) as response:
                    data = response.read(250_001)
            except HTTPError as error:
                if error.code == 404:
                    raise FileNotFoundError(path) from error
                raise
            if not 0 < len(data) <= 250_000:
                raise ValueError("blob_size")
            partial = target.with_suffix(".partial")
            partial.write_bytes(data)
            partial.replace(target)
        return sha1(f"blob {len(data)}\0".encode() + data).hexdigest(), data

    for filename in ("JuliaProject.toml", "Project.toml"):
        path = prefix + filename
        try:
            project_blob, body = blob(path)
        except FileNotFoundError:
            continue
        return confirm(row, revision, prefix, path, project_blob, body, blob, "verified_pinned_forge_blobs")
    return "missing_project", None


def main(root, limit, github_limit=0, pinned_sample=None, manifest_only=False):
    counts = Counter()
    candidates = []
    github_candidates = []
    sample = {row["uuid"]: row for row in pinned_sample["rows"]} if pinned_sample else {}
    with (root / "catalog.jsonl").open() as source:
        for row in map(json.loads, source):
            repo = row.get("repository")
            revision = project_revision(row)
            path = row.get("subdir") or ""
            if pinned_sample:
                hint = sample.get(row["uuid"])
                if not hint:
                    continue
                if path or (row["name"], repo, revision) != (hint["name"], hint["repository"], hint["commit"]):
                    counts["sample_scope_changed"] += 1
                    continue
                row["module_oid"] = hint["module_blob"]
            if row["registrations"] or row.get("stdlib"):
                counts["registered_or_stdlib"] += 1
            elif (row.get("source_authority") or {}).get("status") == "unresolved":
                counts["unresolved_origin"] += 1
            elif row.get("project_declarations"):
                counts["cached_confirmation"] += 1
            elif manifest_only and row.get("module_oid"):
                counts["cached_module"] += 1
            elif not repo or not repo.startswith("https://") or not public_url(repo):
                counts["unsupported_origin"] += 1
            elif not revision or not HASH.fullmatch(revision):
                counts["missing_commit_pointer"] += 1
            elif not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", row["name"]):
                counts["invalid_name"] += 1
            elif path and (not re.fullmatch(r"[A-Za-z0-9_. /-]+", path) or any(
                    part.casefold() in {"", ".", "..", ".git"} or part.casefold().startswith(("test", "fixture"))
                    for part in path.split("/"))):
                counts["path_review_required"] += 1
            else:
                key = sha256(repo.rstrip("/").removesuffix(".git").encode()).hexdigest()
                stores = ("repos", "repos-unregistered", "repos-unregistered-shallow")
                paths = (root / store / f"{key}.git" for store in stores)
                mirrors = [p for p in paths if not p.is_symlink() and (p / "HEAD").is_file()]
                if not mirrors:
                    counts["no_local_mirror"] += 1
                    if (manifest_only or HASH.fullmatch(row.get("module_oid") or "")) and re.fullmatch(
                            r"https://github\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo):
                        github_candidates.append((row, revision, path + "/" if path else ""))
                else:
                    candidates.append((row, mirrors, revision, path + "/" if path else ""))
    candidates.sort(key=lambda item: item[0]["uuid"])
    counts["over_limit"] = max(0, len(candidates) - limit)
    proofs = []
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="")
    for row, mirrors, revision, prefix in candidates[:limit]:
        status, proof = "origin_mismatch", None
        for mirror in mirrors:
            try:
                origin = subprocess.check_output(
                    ["git", "--git-dir", mirror, "config", "--local", "--get", "remote.origin.url"],
                    env=env, text=True, timeout=10).strip()
                if origin.rstrip("/").removesuffix(".git") != row["repository"].rstrip("/").removesuffix(".git"):
                    continue
                status, proof = inspect(row, mirror, revision, prefix, env=env)
            except (OSError, UnicodeError, ValueError, subprocess.SubprocessError) as error:
                status, proof = type(error).__name__, None
                continue
            if status == "missing_commit":
                continue
            if proof and row.get("project_blob") and proof["project_blob"] != row["project_blob"]:
                status, proof = "project_blob_mismatch", None
            if proof and mirror.parent.name == "repos-unregistered-shallow":
                proof["verification"] = "verified_shallow_git_commit"
            break
        counts[status] += 1
        if proof:
            proofs.append(proof)
    github_counts = Counter(eligible=len(github_candidates), over_limit=max(0, len(github_candidates) - github_limit))
    if github_limit:
        cache = root / "cache/pinned-project-blobs"
        cache.mkdir(parents=True, exist_ok=True)
        for row, revision, prefix in sorted(github_candidates, key=lambda item: item[0]["uuid"])[:github_limit]:
            try:
                status, proof = inspect_github(row, cache, revision, prefix)
            except (HTTPError, OSError, UnicodeError, ValueError) as error:
                status = f"http_{error.code}" if isinstance(error, HTTPError) else type(error).__name__
                proof = None
            github_counts[status] += 1
            if proof:
                proofs.append(proof)
    return {"counts": counts, "github_fallback": github_counts, "proofs": proofs}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--limit", type=int, default=48)
    parser.add_argument("--github-limit", type=int, default=0, help="Use pinned public GitHub blobs for a bounded additional cohort.")
    parser.add_argument("--pinned-sample", type=Path, help="Check exactly the surviving scope of a reviewed root-module cohort.")
    parser.add_argument("--manifest-only", action="store_true", help="Backfill module proof for manifest-only records.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--workspace", nargs=3, metavar=("MIRROR", "REVISION", "REPOSITORY"))
    mode.add_argument("--local-paths", nargs=4, metavar=("MIRROR", "REVISION", "REPOSITORY", "PROJECT"))
    args = parser.parse_args()
    if args.limit < 1 or args.github_limit < 0:
        parser.error("--limit must be positive and --github-limit must be nonnegative")
    if args.workspace:
        print(json.dumps(inspect_workspace(*args.workspace, limit=args.limit), indent=2))
        parser.exit()
    if args.local_paths:
        print(json.dumps(inspect_local_sources(*args.local_paths, limit=args.limit), indent=2))
        parser.exit()
    sample = json.loads(args.pinned_sample.read_text()) if args.pinned_sample else None
    print(json.dumps(main(args.root, args.limit, args.github_limit, sample, args.manifest_only), indent=2))
