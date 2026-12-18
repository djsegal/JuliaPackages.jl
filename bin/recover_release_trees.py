#!/usr/bin/env python3
"""Verify package-server release archives for mirror failures or a frozen UUID cohort."""
import argparse
import bz2
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import fcntl
import gzip
from hashlib import file_digest, sha1, sha256
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from binary_artifacts import WRAPPER, WRAPPERS, source_evidence
from build_census import jobs
from registry_census import public_url, registry_repository, reviewed_origins
from mirror_repositories import MIRROR_FLOOR


COMPRESSED_LIMIT = 16 * 1024**2
REVIEWED_LOCAL_LIMIT = 24 * 1024**2
REVIEWED_LOCAL_CUSTODY = "reviewed_local_bare_mirror_24_mib"
REVIEWED_SERVER_LIMIT = 20_000_000
REVIEWED_SERVER_CUSTODY = "reviewed_package_server_20_mb"
REVIEWED_LARGE_CUSTODY = "reviewed_exact_large_gzip"
REVIEWED_LARGE_WIRE_LIMIT = 768 * 1024**2
REVIEWED_LARGE_TREE_LIMIT = 1024**3
REVIEWED_ARCHIVES = Path(__file__).resolve().parents[1] / "docs/evidence/1377zzc/archive-inputs.json"
PUBLISHER_ARCHIVES = tuple(REVIEWED_ARCHIVES.parents[1] / lane / "publisher-archive-inputs.json"
                           for lane in ("1377zzzh", "1377zzzi", "1377zzzk", "1377zzzl", "1377zzzm",
                                        "1377zzzn", "mirror1393"))
PUBLISHER_FORGE_ARCHIVE = "verified_publisher_forge_archive"
PUBLISHER_GIT_TREE = "verified_publisher_git_tree"
TREE_LIMIT = 128 * 1024**2
JLL_MANIFEST_LIMIT = 16 * 1024**2
ARCHIVE_LIMIT_OUTCOMES = {"compressed_size_limit", "uncompressed_size_limit", "member_limit", "unsupported_member"}
XZ_MAGIC = b"\xfd7zXZ\x00"
XZ_MEMORY_LIMIT = 128 * 1024**2
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def git_object(kind, body):
    return sha1(kind + b" " + str(len(body)).encode() + b"\0" + body).digest()


def archive_path(store, tree, codec=None):
    gzip_path = store / f"{tree}.tar.gz"
    if codec == "gzip" or (codec is None and gzip_path.is_file()):
        return gzip_path
    zstd_path = store / f"{tree}.tar.zst"
    return zstd_path if codec == "zstd" or zstd_path.is_file() else gzip_path


def reviewed_large_size(receipt):
    if (receipt.get("custody_bound") == REVIEWED_LARGE_CUSTODY
            and receipt.get("status") == "verified_exact_tree" and receipt.get("archive_codec") == "gzip"
            and receipt.get("acquisition") in {"verified_public_archive", "verified_large_publisher_archive"}
            and type(receipt.get("archive_bytes")) is int
            and COMPRESSED_LIMIT < receipt["archive_bytes"] <= REVIEWED_LARGE_WIRE_LIMIT):
        return receipt["archive_bytes"]
    return 0


def receipt_limit(receipt):
    if (receipt.get("custody_bound") == REVIEWED_SERVER_CUSTODY
            and receipt.get("acquisition") == "verified_public_archive"
            and receipt.get("status") == "verified_exact_tree"
            and receipt.get("source") == f'https://storage.julialang.net/package/{receipt.get("uuid")}/{receipt.get("tree")}'
            and type(receipt.get("archive_bytes")) is int
            and COMPRESSED_LIMIT < receipt["archive_bytes"] <= REVIEWED_SERVER_LIMIT):
        return REVIEWED_SERVER_LIMIT
    if (receipt.get("custody_bound") == REVIEWED_LOCAL_CUSTODY
            and receipt.get("acquisition") == "verified_bare_mirror"
            and receipt.get("status") == "verified_exact_tree"
            and type(receipt.get("archive_bytes")) is int
            and COMPRESSED_LIMIT < receipt["archive_bytes"] <= REVIEWED_LOCAL_LIMIT):
        return REVIEWED_LOCAL_LIMIT
    return COMPRESSED_LIMIT


def receipt_archive_path(store, receipt):
    tree = receipt.get("tree", "")
    codec = receipt.get("archive_codec", "gzip")
    if not re.fullmatch(r"[a-f0-9]{40}", tree) or codec not in {"gzip", "zstd"}:
        return None
    path = archive_path(store, tree, codec)
    limit = reviewed_large_size(receipt) or receipt_limit(receipt)
    if path.is_file() and path.stat().st_size <= limit:
        if limit == COMPRESSED_LIMIT or path.stat().st_size == receipt["archive_bytes"]:
            return path
    return None


def receipt_archive(store, receipt):
    path = receipt_archive_path(store, receipt)
    if path and not reviewed_large_size(receipt):
        limit = receipt_limit(receipt)
        with path.open("rb") as stream:
            body = stream.read(limit + 1)
        if len(body) <= limit and sha256(body).hexdigest() == receipt.get("archive_sha256"):
            return body


def archive_payload(body, *, artifact_codecs=False):
    """Decode bounded tar bytes from the stored wire representation."""
    buffer = io.BytesIO(body)
    if body.startswith(ZSTD_MAGIC):
        try:
            from compression import zstd
        except ImportError as error:
            raise ValueError("unsupported_archive_codec") from error
        try:
            with zstd.ZstdFile(buffer, "rb", options={zstd.DecompressionParameter.window_log_max: 27}) as compressed:
                data = compressed.read(TREE_LIMIT + 1)
        except zstd.ZstdError as error:
            raise ValueError("invalid_zstd_archive") from error
    elif artifact_codecs and body.startswith(XZ_MAGIC):
        import lzma
        try:
            decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=XZ_MEMORY_LIMIT)
            data = decoder.decompress(body, max_length=TREE_LIMIT + 1)
        except lzma.LZMAError as error:
            raise ValueError("invalid_xz_archive") from error
        if len(data) <= TREE_LIMIT and (not decoder.eof or decoder.unused_data):
            raise ValueError("invalid_xz_archive")
    elif artifact_codecs and body.startswith(b"BZh"):
        try:
            with bz2.BZ2File(buffer) as compressed:
                data = compressed.read(TREE_LIMIT + 1)
        except (OSError, EOFError) as error:
            raise ValueError("invalid_bzip2_archive") from error
    else:
        with gzip.GzipFile(fileobj=buffer) as compressed:
            data = compressed.read(TREE_LIMIT + 1)
    if len(data) > TREE_LIMIT:
        raise ValueError("uncompressed_size_limit")
    return data


def open_archive(body, *, artifact_codecs=False):
    return tarfile.open(fileobj=io.BytesIO(archive_payload(body, artifact_codecs=artifact_codecs)), mode="r:")


def archive_tree(body, *, artifact_codecs=False):
    """Hash Git modes and bytes without extracting or following archive links."""
    return tar_tree(archive_payload(body, artifact_codecs=artifact_codecs))


def tar_tree(data):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        return archive_member_tree(archive)


def archive_member_tree(archive):
    directories = {(): {}}
    count = 0
    for member in archive:
        count += 1
        if count > 100_000:
            raise ValueError("member_limit")
        name = member.name
        while name.startswith("./"):
            name = name[2:]
        if name in {"", "."} and member.isdir():
            continue
        parts = tuple(part.encode("utf-8", "surrogateescape") for part in name.split("/"))
        if any(part in {b"", b".", b"..", b".git"} or b"\0" in part for part in parts):
            raise ValueError("invalid_path")
        for depth, part in enumerate(parts):
            parent = directories.setdefault(parts[:depth], {})
            if depth < len(parts) - 1 or member.isdir():
                if parent.get(part, (b"40000",))[0] != b"40000":
                    raise ValueError("conflicting_paths")
                parent[part] = (b"40000", parts[:depth + 1])
                directories.setdefault(parts[:depth + 1], {})
        if member.isdir():
            continue
        if parts[-1] in parent:
            raise ValueError("conflicting_paths")
        if member.issym():
            mode = b"120000"
            value = git_object(b"blob", member.linkname.encode("utf-8", "surrogateescape"))
        elif member.isfile():
            mode = b"100755" if member.mode & 0o100 else b"100644"
            digest = sha1(f"blob {member.size}\0".encode())
            with archive.extractfile(member) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            value = digest.digest()
        else:
            raise ValueError("unsupported_member")
        parent[parts[-1]] = (mode, value)

    trees = {}
    for path in sorted(directories, key=len, reverse=True):
        entries = directories[path]
        content = bytearray()
        for name, (mode, value) in sorted(entries.items(), key=lambda row: row[0] + (b"/" if row[1][0] == b"40000" else b"")):
            if mode == b"40000":
                if value not in trees:
                    continue
                value = trees[value]
            content.extend(mode + b" " + name + b"\0" + value)
        if content or not path:
            trees[path] = git_object(b"tree", content)
    return trees[()].hex()


class BoundedArchiveReader:
    def __init__(self, stream, limit):
        self.stream = stream
        self.limit = limit
        self.consumed = 0

    def read(self, size):
        block = self.stream.read(min(size, self.limit - self.consumed + 1))
        self.consumed += len(block)
        if self.consumed > self.limit:
            raise ValueError("archive_size_limit")
        return block


def large_gzip_tree(path):
    with gzip.open(path, "rb") as source:
        expanded = BoundedArchiveReader(source, REVIEWED_LARGE_TREE_LIMIT)
        with tarfile.open(fileobj=expanded, mode="r|", bufsize=1024 * 1024) as archive:
            tree = archive_member_tree(archive)
        while expanded.read(1024 * 1024):
            pass
        return tree, expanded.consumed


def failures(log):
    outcomes = {}
    cause = None
    with log.open() as stream:
        for line in stream:
            if line.startswith("error in commit ") and ": badTimezone:" in line:
                cause = "git_fsck_bad_timezone"
            elif line.startswith(("fatal:", "error:")):
                if "could not read Username" in line or "Authentication failed" in line:
                    cause = "anonymous_access_failed"
                elif "Could not resolve host" in line:
                    cause = "dns_failed"
                elif "Failed to connect to" in line or "Couldn't connect to server" in line:
                    cause = "forge_connection_failed"
                elif response := re.search(r"The requested URL returned error: (\d{3})\b", line):
                    code = response[1]
                    cause = "forge_not_found" if code == "404" else f"forge_http_{code}"
                elif "not found" in line:
                    cause = "forge_not_found"
            if line.startswith('{"repository"'):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                result = record["result"]
                outcomes[record["repository"]] = (cause or result) if result == "worker_exit" else result
                cause = None
    return {url: result for url, result in outcomes.items() if result != "verified"}


def candidates(census, queue, missing):
    selected = {uuid: version for _, uuid, version in jobs(queue)}
    origins = reviewed_origins()
    with census.open() as stream:
        for line in stream:
            package = json.loads(line)
            for registration in package["registrations"]:
                repository = normalized_repository(registry_repository(registration, origins))
                if repository not in missing:
                    continue
                version = selected.get(package["uuid"])
                versions = registration.get("versions", {})
                if versions.get(version, {}).get("yanked"):
                    continue
                tree = versions.get(version, {}).get("git-tree-sha1", "")
                if re.fullmatch(r"[a-f0-9]{40}", tree):
                    yield package, registration, repository, version, tree


def fetch(url, expected, target, staged=None, *, staged_limit=COMPRESSED_LIMIT):
    limit = staged_limit if staged else COMPRESSED_LIMIT
    try:
        acquisition = "verified_local_archive"
        if staged:
            path, checksum = staged
            with path.open("rb") as stream:
                body = stream.read(limit + 1)
            if len(body) > limit:
                return {"status": "compressed_size_limit", "retry_after_days": 30}
            if sha256(body).hexdigest() != checksum:
                return {"status": "staged_checksum_mismatch"}
        elif target.is_file():
            with target.open("rb") as stream:
                body = stream.read(COMPRESSED_LIMIT + 1)
        else:
            request = Request(url, headers={"User-Agent": "JuliaPackages release tree verification"})
            with urlopen(request, timeout=25) as response:
                body = response.read(COMPRESSED_LIMIT + 1)
            acquisition = "verified_public_archive"
        if len(body) > limit:
            return {"status": "compressed_size_limit", "retry_after_days": 30}
        payload = archive_payload(body)
        actual = tar_tree(payload)
        expanded_bytes = len(payload)
        del payload
        if actual != expected:
            return {"status": "tree_mismatch", "observed_tree": actual, "retry_after_days": 30}
        existing = target.is_file()
        cached = None
        if staged and existing:
            with target.open("rb") as stream:
                cached = stream.read(limit + 1)
            try:
                if cached != body and len(cached) <= limit and archive_tree(cached) == expected:
                    if len(cached) > COMPRESSED_LIMIT:
                        return {"status": "archive_variant_conflict"}
                    return {"status": "verified_exact_tree", "archive_sha256": sha256(cached).hexdigest(),
                            "archive_bytes": len(cached), **({"archive_codec": "zstd", "archive_tar_bytes": len(archive_payload(cached))}
                                                            if target.name.endswith(".zst") else {})}
            except (OSError, EOFError, tarfile.TarError, ValueError):
                pass
        codec = "zstd" if body.startswith(ZSTD_MAGIC) else "gzip"
        if target.name.endswith(".zst") != (codec == "zstd"):
            return {"status": "archive_codec_mismatch"}
        if not existing or (staged and cached != body):
            partial = target.with_suffix(".partial")
            partial.write_bytes(body)
            partial.replace(target)
        outcome = {"status": "verified_exact_tree", "archive_sha256": sha256(body).hexdigest(), "acquisition": acquisition,
                   "archive_bytes": len(body)}
        if codec == "zstd":
            outcome.update(archive_codec=codec, archive_tar_bytes=expanded_bytes)
        return outcome
    except HTTPError as error:
        retry = error.headers.get("Retry-After", "")
        try:
            delay = int(retry) if retry.isdecimal() else max(0, parsedate_to_datetime(retry).timestamp() - time.time())
        except (ValueError, TypeError):
            delay = 0
        days = 30 if error.code == 404 else 1
        return {"status": f"http_{error.code}", "retry_after_days": days, "retry_after_seconds": delay}
    except (OSError, EOFError, URLError, tarfile.TarError, ValueError) as error:
        if isinstance(error, ValueError) and str(error) in ARCHIVE_LIMIT_OUTCOMES:
            return {"status": str(error), "retry_after_days": 30}
        return {"status": type(error).__name__, "retry_after_days": 1}


def cache_readme(root, receipt):
    if receipt.get("custody_bound") == REVIEWED_LARGE_CUSTODY:
        return "large_archive_readme_deferred"
    """Cache package-local Markdown only from an archive matching its verification receipt."""
    if receipt["status"] != "verified_exact_tree":
        return "unverified"
    uuid = str(UUID(receipt["uuid"]))
    registry = str(UUID(receipt["registry"]))
    tree = receipt["tree"]
    if not re.fullmatch(r"[a-f0-9]{40}", tree):
        return "invalid_tree"
    body = receipt_archive(root / "release-trees", receipt)
    if body is None:
        path = archive_path(root / "release-trees", tree, receipt.get("archive_codec", "gzip"))
        if not path.is_file():
            return "missing_archive"
        if path.stat().st_size > receipt_limit(receipt):
            return "compressed_size_limit"
        return "archive_checksum_mismatch"
    with open_archive(body) as archive:
        member = next((entry for entry in archive if entry.isfile()
                       and entry.name.removeprefix("./").lower() == "readme.md"), None)
        if not member or not 0 < member.size <= 150_000:
            return "no_bounded_markdown_readme"
        content = archive.extractfile(member).read()
    folder = root / "raw/release-readmes"
    folder.mkdir(exist_ok=True)
    target = folder / f"{uuid}-{registry}-{tree}.json"
    row = {
        "uuid": uuid, "registry": registry, "tree": tree, "version": receipt["version"],
        "source": receipt.get("source") or f"https://storage.julialang.net/package/{uuid}/{tree}", "source_kind": "release_tree",
        "path": member.name.removeprefix("./"), "oid": git_object(b"blob", content).hex(),
        "revision": tree, "status": "observed", "text": content.decode("utf-8", errors="replace"),
    }
    if target.is_file() and json.loads(target.read_text()) == row:
        return "unchanged"
    partial = target.with_suffix(".partial")
    partial.write_text(json.dumps(row, ensure_ascii=False) + "\n")
    partial.replace(target)
    return "cached"


def license_declaration(name, content):
    try:
        lines = content.decode("utf-8").splitlines()
    except UnicodeError:
        return None
    header = next((line.strip("#> *\t") for line in lines if line.strip("#> *\t")), "")
    if re.fullmatch(rf'The {re.escape(name)}\.jl (?:Julia )?package is licensed under the MIT "Expat" License:', header):
        return {"declared_identifier": "MIT", "scope": "named_package"}


def cache_release_fields(root, receipt):
    if receipt.get("custody_bound") == REVIEWED_LARGE_CUSTODY:
        return
    if receipt["status"] != "verified_exact_tree":
        return
    uuid = str(UUID(receipt["uuid"]))
    registry = str(UUID(receipt["registry"]))
    tree = receipt["tree"]
    if not re.fullmatch(r"[a-f0-9]{40}", tree):
        return
    body = receipt_archive(root / "release-trees", receipt)
    if body is None:
        return
    exact = {"docs/src/index.md", "docs/index.md",
             "CITATION.cff", "CITATION.bib", "CITATION.md", "CITATION", "test/runtests.jl"}
    row = {key: receipt[key] for key in ("uuid", "registry", "version", "tree", "source")}
    jll_files = {}
    project_paths = ("JuliaProject.toml", "Project.toml")
    projects = {}
    jll_paths = {"Artifacts.toml", "JuliaArtifacts.toml", f'src/{receipt["name"]}.jl'}
    manifest_size = None
    with open_archive(body) as archive:
        for member in archive:
            path = member.name.removeprefix("./")
            if path in project_paths:
                projects[path] = (archive.extractfile(member).read()
                                  if member.isfile() and 0 < member.size <= 150_000 else None)
                continue
            if receipt["name"].endswith("_jll") and member.isfile() and (path in jll_paths or WRAPPER.fullmatch(path)):
                jll_files[path] = archive.extractfile(member).read() if member.size <= 2_000_000 else b""
            if receipt["name"].endswith("_jll") and member.isfile() and path == "JLL.toml":
                manifest_size = member.size
                if 0 < manifest_size <= JLL_MANIFEST_LIMIT:
                    jll_files[path] = archive.extractfile(member).read()
            license_file = path.split(".", 1)[0].upper() in {"LICENSE", "LICENCE", "COPYING"}
            changelog = bool(re.fullmatch(r"(?:CHANGELOG|CHANGES|NEWS|HISTORY)(?:\.(?:md|rst|txt))?", path, re.I))
            ci_config = bool(re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml|\.gitlab-ci\.yml|\.cirrus\.yml", path))
            if not (path in exact or license_file or ci_config or changelog) or not member.isfile() or not 0 < member.size <= 150_000:
                continue
            content = archive.extractfile(member).read()
            locator = {"path": path, "blob": git_object(b"blob", content).hex()}
            if license_file:
                declaration = license_declaration(receipt["name"], content)
                if declaration:
                    locator["declaration"] = declaration
                row.setdefault("license_files", []).append(locator)
            elif changelog:
                row.setdefault("changelogs", []).append(locator)
            elif ci_config:
                row.setdefault("ci_configs", []).append(locator)
            elif path == "test/runtests.jl":
                row["test_entry"] = locator
            elif path.startswith("CITATION"):
                row.setdefault("citations", []).append(locator)
            else:
                row.setdefault("documentation", []).append(locator)
    for path in project_paths:
        if path not in projects:
            continue
        content = projects[path]
        try:
            project = tomllib.loads(content.decode()) if content else {}
        except (UnicodeError, tomllib.TOMLDecodeError):
            break
        declared_uuid, declared_name = project.get("uuid"), project.get("name")
        if isinstance(declared_uuid, str) and re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", declared_uuid):
            declared_uuid = str(UUID(declared_uuid))
            status = ("different_declared_uuid" if declared_uuid != uuid else
                      "matched_project" if declared_name == receipt["name"] else "same_uuid_other_or_missing_name")
            row["project_identity"] = {
                "status": status, "declared_uuid": declared_uuid,
                "declared_name": declared_name if isinstance(declared_name, str) else None,
                "project_path": path, "project_blob": git_object(b"blob", content).hex(),
                "archive_sha256": receipt["archive_sha256"],
            }
        if (declared_uuid, declared_name) == (uuid, receipt["name"]):
            row.update(project_fields(project, path, content))
            proof = receipt.get("publisher_scope") or {}
            if (receipt.get("acquisition") == "verified_bare_mirror"
                    and (proof.get("status"), proof.get("project_path"), proof.get("project_blob"))
                    == ("matched_release_project", path, row["project"]["blob"])):
                row["project"]["verification"] = "exact_bare_git_tree"
        break
    if "project" in row:
        if (row["project"].get("deps", {}).get("LazyJLLWrappers") == WRAPPERS["LazyJLLWrappers"]
                and manifest_size is not None and manifest_size > JLL_MANIFEST_LIMIT):
            row["binary_artifact_observation"] = {
                "status": "jll_manifest_size_limit", "path": "JLL.toml",
                "bytes": manifest_size, "limit": JLL_MANIFEST_LIMIT,
            }
        if artifacts := source_evidence(jll_files, receipt["name"], row["project"]):
            row["binary_artifacts"] = artifacts
    if not any(key in row for key in ("project_identity", "project", "documentation", "citations", "license_files", "test_entry", "ci_configs", "changelogs")):
        return
    write_release_fields(root, row)


def write_release_fields(root, row, *, keep_existing=False):
    folder = root / "raw/release-fields"
    folder.mkdir(exist_ok=True)
    path = folder / f'{row["uuid"]}-{row["registry"]}-{row["tree"]}.json'
    if keep_existing and path.is_file():
        return
    body = json.dumps(row, sort_keys=True) + "\n"
    if path.is_file() and path.read_text() == body:
        return
    partial = path.with_suffix(".partial")
    partial.write_text(body)
    partial.replace(path)


def project_fields(project, path, content):
    blob = git_object(b"blob", content).hex()
    fields = {"project": {"path": path, "blob": blob,
                          **{key: project[key] for key in ("compat", "deps", "weakdeps", "extensions")
                             if isinstance(project.get(key), dict)}}}
    if authors := project_author_names(project.get("authors")):
        fields["project"]["authors"] = authors
    if apps := app_declarations(project.get("apps")):
        fields["pkg_apps"] = {"executables": apps, "path": path, "blob": blob,
                              "julia_compat": fields["project"].get("compat", {}).get("julia")}
    return fields


def project_author_names(entries):
    if not isinstance(entries, list):
        return []
    names = []
    for entry in entries:
        if not isinstance(entry, str):
            continue
        name = re.sub(r"\s*<[^<>]*@[^<>]*>\s*$", "", entry).strip()
        if 0 < len(name) <= 160 and "@" not in name and name.isprintable():
            names.append(name)
    return list(dict.fromkeys(names))


def cache_oversize_app_declarations(root, receipt):
    repository = public_url(receipt["repository"])
    tree = receipt["tree"]
    if not repository or not re.fullmatch(r"[a-f0-9]{40}", tree):
        return
    origin = repository.rstrip("/").removesuffix(".git")
    mirror = root / "repos" / f"{sha256(origin.encode()).hexdigest()}.git"
    if not (mirror / "HEAD").is_file():
        return

    def git(*args):
        return subprocess.check_output(["git", "-C", str(mirror), *args], stderr=subprocess.DEVNULL, timeout=10)

    try:
        if git("cat-file", "-t", tree) != b"tree\n":
            return
        for path in ("JuliaProject.toml", "Project.toml"):
            entry = git("ls-tree", tree, "--", path)
            if not entry:
                continue
            if not entry.startswith((b"100644 blob ", b"100755 blob ")):
                return
            blob = entry.split()[2].decode()
            if not 0 < int(git("cat-file", "-s", blob)) <= 150_000:
                return
            content = git("cat-file", "blob", blob)
            project = tomllib.loads(content.decode())
            if (project.get("uuid"), project.get("name")) != (receipt["uuid"], receipt["name"]):
                return
            fields = project_fields(project, path, content)
            if fields.get("pkg_apps") and fields["project"]["blob"] == blob:
                row = {key: receipt[key] for key in ("uuid", "registry", "version", "tree", "source")}
                write_release_fields(root, {**row, **fields, "verification": "exact_bare_git_tree"},
                                     keep_existing=True)
            return
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError):
        return


def app_declarations(apps):
    if not isinstance(apps, dict):
        return []
    declarations = []
    for executable, info in sorted(apps.items()):
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", executable) or not isinstance(info, dict):
            return []
        submodule = info.get("submodule")
        flags = info.get("julia_flags", [])
        if (submodule is not None and not isinstance(submodule, str)
                or not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags)):
            return []
        declarations.append(dict(executable=executable, **{key: info[key] for key in
                                                           ("submodule", "julia_flags") if key in info}))
    return declarations


def mirror_archive(root, repository, tree, target):
    if not public_url(repository):
        return None
    origin = repository.rstrip("/").removesuffix(".git")
    mirror = root / "repos" / f"{sha256(origin.encode()).hexdigest()}.git"
    if not mirror.is_dir():
        return None
    try:
        with subprocess.Popen(["git", "-C", str(mirror), "archive", "--format=tar.gz", tree],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as git:
            body = git.stdout.read(COMPRESSED_LIMIT + 1)
            if len(body) > COMPRESSED_LIMIT:
                git.terminate()
                return None
            if git.wait() or archive_tree(body) != tree:
                return None
        if target.is_file():
            with target.open("rb") as stream:
                body = stream.read(COMPRESSED_LIMIT + 1)
            if len(body) > COMPRESSED_LIMIT or archive_tree(body) != tree:
                return None
        else:
            partial = target.with_suffix(".partial")
            partial.write_bytes(body)
            partial.replace(target)
    except (OSError, EOFError, ValueError, tarfile.TarError):
        return None
    return {"status": "verified_exact_tree", "archive_sha256": sha256(body).hexdigest(),
            "archive_bytes": len(body), "acquisition": "verified_bare_mirror", "source": repository}


def exact_archive_project(source, tree, limit=COMPRESSED_LIMIT):
    path, checksum = source
    try:
        if path.stat().st_size > limit:
            return None
        with path.open("rb") as stream:
            body = stream.read(limit + 1)
        if len(body) > limit or sha256(body).hexdigest() != checksum or archive_tree(body) != tree:
            return None
        with open_archive(body) as archive:
            projects = {member.name.removeprefix("./"): member for member in archive
                        if member.name.removeprefix("./") in {"JuliaProject.toml", "Project.toml"}}
            project_path = next((key for key in ("JuliaProject.toml", "Project.toml") if key in projects), None)
            member = projects.get(project_path)
            if not member or not member.isfile() or not 0 < member.size <= 150_000:
                return None
            data = archive.extractfile(member).read()
        project = tomllib.loads(data.decode())
    except (OSError, EOFError, ValueError, tarfile.TarError):
        return None
    return {"status": "matched_release_project", "uuid": project.get("uuid"), "name": project.get("name"),
            "project_path": project_path, "project_blob": git_object(b"blob", data).hex(),
            "project_version": project.get("version")}


def reviewed_local_project(root, source, observed, repository, uuid, name, version, tree):
    origin = normalized_repository(repository)
    if (not origin or normalized_repository(observed.get("source")) != origin
            or observed.get("acquisition") != "verified_bare_mirror"):
        return None
    key = f"{sha256(origin.encode()).hexdigest()}.git"
    mirror = next((root / directory / key for directory in ("repos", "repos-unregistered")
                   if (root / directory / key / "HEAD").is_file()), None)
    if not mirror or (mirror / "objects/info/alternates").exists() or any((mirror / "objects/pack").glob("*.promisor")):
        return None
    git = ["git", "--no-replace-objects", "--no-lazy-fetch", "-C", str(mirror)]
    try:
        if source[0].stat().st_size != observed.get("archive_bytes"):
            return None
        if subprocess.check_output(git + ["rev-parse", "--is-bare-repository", "--is-shallow-repository"],
                                   timeout=5, stderr=subprocess.DEVNULL) != b"true\nfalse\n":
            return None
        config = subprocess.check_output(git + ["config", "--local", "--get", "remote.origin.url"],
                                         text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
        if normalized_repository(config) != origin:
            return None
        if subprocess.check_output(git + ["cat-file", "-t", tree], timeout=5, stderr=subprocess.DEVNULL) != b"tree\n":
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    project = exact_archive_project(source, tree, REVIEWED_LOCAL_LIMIT)
    if project and (project["uuid"], project["name"], project["project_version"]) == (uuid, name, version):
        return project


def software_heritage_proof(source, observed, prior, uuid, name, version, tree, server_url):
    directory = f"https://archive.softwareheritage.org/api/1/directory/{tree}/"
    if observed.get("source") != directory or observed.get("package_server_outcome") != "http_404":
        return None
    original = prior.get("package_server_observation", prior)
    if original.get("status") != "http_404" or original.get("source") != server_url:
        return None
    project = exact_archive_project(source, tree)
    if (not project or (project["name"], project["project_version"]) != (name, observed.get("project_version", version))
            or not isinstance(project["uuid"], str)):
        return None
    try:
        declared_uuid = str(UUID(project["uuid"]))
    except ValueError:
        return None
    if declared_uuid != uuid:
        if project["project_version"] != version:
            return None
        project["status"] = "different_declared_uuid"
    return {"acquisition": "verified_software_heritage_directory", "source": directory,
            "swhid": f"swh:1:dir:{tree}", "staged_archive_sha256": source[1],
            "package_server_outcome": "http_404",
            "package_server_observation": {key: original[key] for key in ("status", "source", "observed_at")},
            "publisher_scope": project}


def alternate_bare_proof(source, observed, package, registration, version, tree):
    origin = normalized_repository(observed.get("archive_origin"))
    revision = observed.get("publisher_revision", "")
    if (not origin or origin == normalized_repository(registration["repository"])
            or observed.get("registry_origin") != registration["repository"]
            or not re.fullmatch(r"[a-f0-9]{40}", revision)
            or revision != observed.get("archive_origin_head") or not any(
                row.get("revision") == revision and normalized_repository(row.get("repository")) == origin
                and row.get("subdir") == registration.get("subdir") and row.get("name") == package["name"]
                for row in package.get("publisher_observations", ()))):
        return None
    project = exact_archive_project(source, tree)
    claim = observed.get("archive_project") or {}
    if not project or (project["uuid"], project["name"], project["project_version"], project["project_blob"],
                       project["project_path"]) != (package["uuid"], package["name"], version, claim.get("blob"),
                                                   claim.get("path")):
        return None
    return {"acquisition": "verified_alternate_bare_mirror", "source": origin,
            "staged_archive_sha256": source[1], "publisher_scope": {**project, "revision": revision,
                                                                     "registered_repository": registration["repository"]}}


def publisher_forge_proof(source, observed, prior, package, registration, version, tree, server_url):
    repository = registration["repository"]
    origin = normalized_repository(repository)
    if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", origin):
        return None
    expected = f"https://codeload.github.com/{origin.removeprefix('https://github.com/')}/tar.gz/{tree}"
    original = prior.get("package_server_observation", prior)
    wire_bytes, wire_sha = observed.get("wire_bytes"), observed.get("wire_sha256") or ""
    if (observed.get("source") != expected or observed.get("publisher_repository") != repository
            or observed.get("registry_subdir") != registration.get("subdir")
            or observed.get("package_server_source") != server_url or observed.get("package_server_outcome") != "http_404"
            or original.get("status") != "http_404" or original.get("source") != server_url
            or not original.get("observed_at") or type(wire_bytes) is not int or not 0 < wire_bytes <= 4_000_000
            or not re.fullmatch(r"[a-f0-9]{64}", wire_sha)):
        return None
    project = exact_archive_project(source, tree, 4_000_000)
    if not project or (project["uuid"], project["name"], project["project_blob"], project["project_path"]) != (
            package["uuid"], package["name"], observed.get("project_blob"), observed.get("project_path")):
        return None
    if project["project_version"] != version:
        declared = project["project_version"]
        if (version == package.get("latest_version") or declared != observed.get("project_version")
                or not re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", declared or "")):
            return None
        project.update(status="historical_project_version_discrepancy", registry_version=version)
    return {"acquisition": PUBLISHER_FORGE_ARCHIVE, "source": expected, "staged_archive_sha256": source[1],
            "publisher_scope": {**project, "registered_repository": repository,
                                "registry_subdir": registration.get("subdir"), "wire_bytes": wire_bytes,
                                "wire_sha256": wire_sha}}


def publisher_origins(package, registration):
    publishers = {normalized_repository(registration["repository"]),
                  normalized_repository((registration.get("verified_public_origin") or {}).get("repository"))}
    if (package.get("source_authority") or {}).get("status") != "unresolved":
        publishers.add(normalized_repository(package.get("repository")))
        publishers.update(normalized_repository(row.get("repository")) for row in package.get("publisher_observations", ())
                          if row.get("uuid") == package["uuid"] and row.get("name") == package["name"]
                          and (row.get("forge") or {}).get("isPrivate") is False)
    return publishers


def publisher_git_tree_proof(source, observed, package, registration, version, tree):
    origin = normalized_repository(observed.get("source"))
    if not origin or not origin.startswith("https://") or origin not in publisher_origins(package, registration):
        return None
    proof = exact_archive_project(source, tree)
    if not proof or (proof["uuid"], proof["name"]) != (package["uuid"], package["name"]):
        return None
    if proof["project_version"] != version:
        if proof["project_version"] != version + "-DEV":
            return None
        proof.update(status="project_version_dev_suffix", registry_version=version)
    return {"acquisition": PUBLISHER_GIT_TREE, "source": origin, "publisher_scope": proof,
            "staged_archive_sha256": source[1]}


def install_large_archive(root, source, observed, package, registration, tree, server_url, target):
    path, digest = source
    origin = observed.get("source")
    public_server = origin == server_url
    if not public_server and (not origin or not origin.startswith("https://")
                              or normalized_repository(origin) not in publisher_origins(package, registration)):
        return {"status": "invalid_large_archive_origin"}
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return {"status": "missing_staged_archive"}
    if size != observed.get("archive_bytes") or not COMPRESSED_LIMIT < size <= REVIEWED_LARGE_WIRE_LIMIT:
        return {"status": "invalid_large_archive_size"}
    if shutil.disk_usage(root).free < MIRROR_FLOOR + size:
        return {"status": "disk_floor"}
    if target.is_file():
        with target.open("rb") as stream:
            if target.stat().st_size != size or file_digest(stream, "sha256").hexdigest() != digest:
                return {"status": "archive_variant_conflict"}
    checked = target if target.is_file() else target.with_suffix(".large-partial")
    try:
        if checked != target:
            shutil.copyfile(path, checked)
        with checked.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                return {"status": "staged_checksum_mismatch"}
        actual, expanded = large_gzip_tree(checked)
        if actual != tree:
            return {"status": "tree_mismatch", "observed_tree": actual}
        if checked != target:
            checked.replace(target)
    except (OSError, EOFError, ValueError, tarfile.TarError):
        return {"status": "large_archive_unverified"}
    return {"status": "verified_exact_tree", "archive_sha256": digest, "archive_bytes": size,
            "archive_tar_bytes": expanded, "archive_codec": "gzip", "custody_bound": REVIEWED_LARGE_CUSTODY,
            "source": origin, "acquisition": "verified_public_archive" if public_server else "verified_large_publisher_archive"}


def run(root, selections, limit, staged=None, *, mirror_fallback=False):
    store = root / "release-trees"
    receipts = store / "receipts"
    receipts.mkdir(parents=True, exist_ok=True)
    with (store / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        attempted = 0
        for package, registration, repository, version, tree, reason in selections:
            if attempted >= limit or shutil.disk_usage(root).free < MIRROR_FLOOR:
                break
            uuid = str(UUID(package["uuid"]))
            registry = str(UUID(registration["registry"]["uuid"]))
            path = receipts / f"{uuid}-{registry}-{tree}.json"
            prior = json.loads(path.read_text()) if path.is_file() else {}
            url = f"https://storage.julialang.net/package/{uuid}/{tree}"
            key = (uuid, registry, version, tree)
            source, observed = staged[key] if staged is not None else (None, {})
            publisher = None
            git_tree = None
            if source and observed.get("acquisition") == PUBLISHER_GIT_TREE:
                git_tree = publisher_git_tree_proof(source, observed, package, registration, version, tree)
                if not git_tree:
                    print(json.dumps({"status": "invalid_publisher_git_tree_proof", "claim": key}), flush=True)
                    attempted += 1
                    continue
            if source and observed.get("acquisition") == PUBLISHER_FORGE_ARCHIVE:
                publisher = publisher_forge_proof(source, observed, prior, package, registration, version, tree, url)
                if not publisher:
                    print(json.dumps({"status": "invalid_publisher_forge_proof", "claim": key}), flush=True)
                    attempted += 1
                    continue
                if prior.get("status") == "verified_exact_tree" and receipt_archive(store, prior) is not None:
                    print(json.dumps({**prior, "intake": "already_verified"}), flush=True)
                    attempted += 1
                    continue
            local = server_project = None
            staged_limit = COMPRESSED_LIMIT
            if source and observed.get("reviewed_local_stage"):
                if observed.get("custody_bound") == REVIEWED_SERVER_CUSTODY:
                    if observed.get("source") == url and observed.get("acquisition") == "verified_public_archive":
                        project = exact_archive_project(source, tree, REVIEWED_SERVER_LIMIT)
                        if project and (project["uuid"], project["name"], project["project_version"]) == (
                                uuid, package["name"], version):
                            server_project = project
                            staged_limit = REVIEWED_SERVER_LIMIT
                else:
                    local = reviewed_local_project(root, source, observed, repository,
                                                   uuid, package["name"], version, tree)
                    staged_limit = REVIEWED_LOCAL_LIMIT
                if not (local or server_project):
                    print(json.dumps({"status": "invalid_reviewed_local_archive", "claim": key}), flush=True)
                    attempted += 1
                    continue
            assembled = None
            if source and observed.get("acquisition") == "assembled_public_git_objects":
                origin = normalized_repository(repository)
                expected = (f'https://api.github.com/repos/{origin.removeprefix("https://github.com/")}/git/trees/{tree}'
                            if origin and origin.startswith("https://github.com/") else None)
                project = exact_archive_project(source, tree)
                if (not expected or observed["source"].lower() != expected.lower() or registration.get("subdir")
                        or not project or (project["uuid"], project["name"], project["project_version"])
                        != (uuid, package["name"], version)):
                    print(json.dumps({"status": "invalid_assembled_git_archive", "claim": key}), flush=True)
                    attempted += 1
                    continue
                assembled = {"acquisition": "assembled_public_git_objects", "source": observed["source"],
                             "publisher_scope": project}
                if prior.get("acquisition") == "verified_public_archive" and archive_path(store, tree).is_file():
                    continue
            swh = None
            if source and observed.get("acquisition") == "verified_software_heritage_directory":
                swh = software_heritage_proof(source, observed, prior, uuid, package["name"], version, tree, url)
                if not swh:
                    print(json.dumps({"status": "invalid_software_heritage_proof", "claim": key}), flush=True)
                    attempted += 1
                    continue
            alternate = None
            if source and observed.get("acquisition") == "verified_alternate_bare_mirror":
                alternate = alternate_bare_proof(source, observed, package, registration, version, tree)
                if not alternate:
                    print(json.dumps({"status": "invalid_alternate_bare_proof", "claim": key}), flush=True)
                    attempted += 1
                    continue
                if prior.get("status") == "verified_exact_tree" and archive_path(store, tree).is_file():
                    print(json.dumps({**prior, "intake": "already_verified", "verified_alternate": alternate}), flush=True)
                    attempted += 1
                    continue
            target = archive_path(store, tree)
            if source and observed.get("archive_codec") == "zstd" and not target.is_file():
                target = archive_path(store, tree, "zstd")
            if staged is None:
                if prior.get("status") == "verified_exact_tree" and target.is_file():
                    continue
                if mirror_fallback and prior.get("status") == "compressed_size_limit":
                    cache_oversize_app_declarations(root, prior)
                if (prior.get("retry_exhausted") or prior.get("next_retry_at", 0) > time.time()) and not (
                        mirror_fallback and prior["status"] == "http_404"):
                    continue
            prior_miss = prior.get("status") == "http_404" and (
                prior.get("retry_exhausted") or prior.get("next_retry_at", 0) > time.time())
            staged_status = observed.get("status")
            if staged_status in {"http_404", "compressed_size_limit"}:
                if (prior.get("status") == staged_status
                        and prior.get("source_observed_at") == observed.get("observed_at")):
                    print(json.dumps({**prior, "intake": "already_observed"}), flush=True)
                    attempted += 1
                    continue
                if target.is_file() or prior.get("status") == "verified_exact_tree":
                    print(json.dumps({**observed, "intake": "superseded_by_local_archive"}), flush=True)
                    attempted += 1
                    continue
                outcome = {"status": staged_status, "retry_after_days": 30}
            elif source and observed.get("custody_bound") == REVIEWED_LARGE_CUSTODY:
                outcome = install_large_archive(root, source, observed, package, registration, tree, url, target)
            else:
                outcome = prior if prior_miss and staged is None else fetch(
                    url, tree, target, source, staged_limit=staged_limit)
            if local and outcome.get("archive_sha256") == observed["archive_sha256"]:
                outcome["publisher_scope"] = local
                if outcome["archive_bytes"] > COMPRESSED_LIMIT:
                    outcome["custody_bound"] = REVIEWED_LOCAL_CUSTODY
            if server_project and outcome.get("archive_sha256") == observed["archive_sha256"]:
                outcome["publisher_scope"] = server_project
                if outcome["archive_bytes"] > COMPRESSED_LIMIT:
                    outcome["custody_bound"] = REVIEWED_SERVER_CUSTODY
            if swh and outcome["status"] == "verified_exact_tree":
                outcome.update(swh)
            if alternate and outcome["status"] == "verified_exact_tree":
                outcome.update(alternate)
            if publisher:
                if outcome.get("archive_sha256") != source[1]:
                    print(json.dumps({"status": "publisher_archive_variant_unverified", "claim": key}), flush=True)
                    attempted += 1
                    continue
                outcome.update(publisher)
            if git_tree and outcome["status"] == "verified_exact_tree":
                if outcome["archive_sha256"] != source[1]:
                    print(json.dumps({"status": "publisher_archive_variant_unverified", "claim": key}), flush=True)
                    attempted += 1
                    continue
                outcome.update(git_tree)
            if assembled and outcome.get("archive_sha256") == observed["archive_sha256"]:
                outcome.update(assembled)
            if (source and observed.get("source") == url and observed.get("acquisition") == "verified_public_archive"
                    and outcome.get("archive_sha256") == observed["archive_sha256"]):
                outcome["acquisition"] = "verified_public_archive"
            if (source and outcome.get("archive_codec") == "zstd" and observed.get("source") == url + ".tar.zst"
                    and observed.get("acquisition") == "verified_public_archive"
                    and outcome.get("archive_sha256") == observed["archive_sha256"]):
                outcome.update(acquisition="verified_public_archive", source=observed["source"])
            if (source and observed.get("acquisition") == "verified_bare_mirror"
                    and outcome.get("archive_sha256") == observed["archive_sha256"]):
                outcome.update(acquisition="verified_bare_mirror", source=repository)
            if source and outcome["status"] == "verified_exact_tree":
                original = prior.get("package_server_observation", prior)
                if (original.get("status") in ARCHIVE_LIMIT_OUTCOMES | {"http_403", "http_404", "http_429"}
                        and original.get("source") == url):
                    outcome["package_server_outcome"] = original["status"]
                    outcome["package_server_observation"] = {key: original[key] for key in ("status", "source", "observed_at")}
            if observed.get("observed_at"):
                outcome["source_observed_at"] = observed["observed_at"]
            if mirror_fallback and outcome["status"] == "http_404":
                recovered = mirror_archive(root, repository, tree, target)
                if recovered:
                    original = outcome if "observed_at" in outcome else {
                        "status": "http_404", "source": url, "observed_at": datetime.now(timezone.utc).isoformat()}
                    outcome = {**recovered, "package_server_outcome": "http_404",
                               "package_server_observation": {
                                   key: original[key] for key in ("status", "source", "observed_at")}}
                elif prior_miss:
                    continue
            now = time.time()
            result = {"uuid": uuid, "name": package["name"], "registry": registry,
                      "registry_revision": registration["registry"]["archive"], "version": version,
                      "tree": tree, "repository": repository, **reason,
                      "source": url, "observed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(), **outcome}
            if "retry_after_days" in outcome:
                if outcome["status"] in ARCHIVE_LIMIT_OUTCOMES | {"http_404"}:
                    same_outcome = prior.get("status") == outcome["status"]
                    result["matching_attempts"] = prior.get("matching_attempts", 1) + 1 if same_outcome else 1
                    result["retry_exhausted"] = result["matching_attempts"] >= 2
                if not result.get("retry_exhausted"):
                    result["next_retry_at"] = now + max(outcome["retry_after_days"] * 86400,
                                                       outcome.get("retry_after_seconds", 0))
            if (staged is not None and outcome["status"] == prior.get("status") == "verified_exact_tree"
                    and outcome["archive_sha256"] == prior.get("archive_sha256")
                    and prior.get("version") == version
                    and (outcome.get("acquisition") == prior.get("acquisition")
                         or prior.get("acquisition") == "verified_public_archive"
                         or outcome.get("acquisition") not in {"verified_public_archive", "verified_bare_mirror",
                                                               "verified_software_heritage_directory"})):
                if local:
                    cache_release_fields(root, prior)
                print(json.dumps({**prior, "intake": "already_verified"}, sort_keys=True), flush=True)
                attempted += 1
                continue
            if staged is None or outcome["status"] == "verified_exact_tree" or staged_status in {"http_404", "compressed_size_limit"}:
                if all(proof["publisher_scope"]["status"] == "matched_release_project"
                       for proof in (swh, publisher, git_tree) if proof):
                    cache_readme(root, result)
                cache_release_fields(root, result)
                if mirror_fallback and result["status"] == "compressed_size_limit":
                    cache_oversize_app_declarations(root, result)
                partial = path.with_suffix(".partial")
                partial.write_text(json.dumps(result, sort_keys=True) + "\n")
                partial.replace(path)
            print(json.dumps(result, sort_keys=True), flush=True)
            attempted += 1
            if staged is None:
                time.sleep(0.5)


def staged_candidates(catalog, staged, *, latest_only=False):
    remaining = set(staged)
    with catalog.open() as stream:
        for package in map(json.loads, stream):
            for registration in package["registrations"]:
                registry = registration["registry"]["uuid"]
                for version, release in registration["versions"].items():
                    tree = release.get("git-tree-sha1")
                    key = (package["uuid"], registry, version, tree)
                    if (key in remaining and not release.get("yanked")
                            and (not latest_only or package["latest_version"] == version)):
                        remaining.remove(key)
                        observation = staged[key][1]
                        observed_repository = normalized_repository(observation.get("repository"))
                        registered_repository = registration["repository"]
                        active_repository = normalized_repository(registered_repository)
                        origin = registration.get("verified_public_origin") or {}
                        public_origin = normalized_repository(origin.get("repository"))
                        if observation.get("name", package["name"]) != package["name"] or (
                                observation.get("acquisition") == "verified_bare_mirror"
                                and (not observed_repository or observed_repository not in {active_repository, public_origin})):
                            print(json.dumps({"status": "active_identity_mismatch", "claim": key}), flush=True)
                            continue
                        reason = {"requested_by": "staged_archive"}
                        if "mirror_error" in observation:
                            reason["mirror_error"] = observation["mirror_error"]
                        repository = registered_repository
                        if observation.get("acquisition") == "verified_bare_mirror" and observed_repository != active_repository:
                            repository = public_origin
                            reason["registered_repository"] = registered_repository
                        yield package, registration, repository, version, tree, reason
    for key in sorted(remaining):
        print(json.dumps({"status": "missing_active_registration", "claim": key}), flush=True)


def normalized_repository(repository):
    return (public_url(repository) or "").rstrip("/").removesuffix(".git")


def cohort_candidates(catalog, cohort=None):
    remaining = set(cohort.read_text().split()) if cohort else None
    origins = reviewed_origins()
    with catalog.open() as stream:
        for line in stream:
            package = json.loads(line)
            if remaining is not None and package["uuid"] not in remaining:
                continue
            version = package.get("latest_version")
            for registration in package["registrations"]:
                release = registration.get("versions", {}).get(version, {})
                tree = release.get("git-tree-sha1") or ""
                if not release.get("yanked") and re.fullmatch(r"[a-f0-9]{40}", tree):
                    repository = registry_repository(registration, origins)
                    reason = {"requested_by": "frozen_uuid_cohort"}
                    if repository != registration["repository"]:
                        reason["registered_repository"] = registration["repository"]
                    yield package, registration, repository, version, tree, reason
                    if remaining is not None:
                        remaining.remove(package["uuid"])
                    break
    if remaining:
        print(json.dumps({"no_selected_tree": sorted(remaining)}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--repository", action="append")
    parser.add_argument("--cohort", type=Path)
    parser.add_argument("--mirror-fallback", action="store_true",
                        help="After a package-server 404, verify the release from its existing bare mirror.")
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--backfill-readmes", action="store_true")
    parser.add_argument("--stage-latest-only", action="store_true")
    parser.add_argument("--stage", type=Path, action="append", help="Replay exact archives from a local stage root.")
    args = parser.parse_args()
    root = args.root
    if args.stage:
        staged = {}
        reviewed = json.loads(REVIEWED_ARCHIVES.read_text()) if REVIEWED_ARCHIVES.is_file() else {}
        publisher_inputs = {}
        for manifest in PUBLISHER_ARCHIVES:
            for path, digest in json.loads(manifest.read_text()).items():
                if publisher_inputs.setdefault(path, digest) != digest:
                    parser.error(f"Conflicting publisher stage digests: {path}")
        for checkpoint in ("1377zzd", "1377zzzf", "1377zzzo", "owner-radiative-transfer-808d1a2c",
                           "owner-previously-unobserved-archives"):
            additional = REVIEWED_ARCHIVES.parents[1] / checkpoint / "archive-inputs.json"
            if additional.is_file():
                reviewed.update(json.loads(additional.read_text()))
        for stage in args.stage:
            store = stage / "release-trees"
            manifest = stage / "archive-receipts.jsonl"
            expected = None
            if manifest.exists():
                relative = stage.resolve().relative_to(root.resolve()) if stage.resolve().is_relative_to(root.resolve()) else None
                expected = reviewed.get(str(relative))
                publisher_expected = publisher_inputs.get(str(relative))
                if not (expected or publisher_expected) and not (stage / "summary.json").is_file():
                    parser.error(f"Stage manifest has no completion summary: {stage}")
                payload = manifest.read_bytes()
                if (expected or publisher_expected) and sha256(payload).hexdigest() != (expected or publisher_expected):
                    parser.error("Reviewed local archive manifest checksum changed")
                rows = list(map(json.loads, payload.splitlines()))
            else:
                publisher_expected = None
                rows = [json.loads(path.read_text()) for path in sorted((store / "receipts").glob("*.json"))]
            for row in rows:
                if row.get("acquisition") in {PUBLISHER_FORGE_ARCHIVE, PUBLISHER_GIT_TREE} and not publisher_expected:
                    parser.error("Publisher forge archive requires a reviewed manifest")
                if row.get("custody_bound") == REVIEWED_LARGE_CUSTODY and not publisher_expected:
                    parser.error("Large release archive requires a reviewed manifest")
                row["reviewed_local_stage"] = bool(expected)
                tree = row.get("tree", "")
                if row["status"] == "verified_exact_tree" and re.fullmatch(r"[a-f0-9]{40}", tree):
                    key = (row["uuid"], row["registry"], row["version"], tree)
                    codec = row.get("archive_codec", "gzip")
                    if codec not in {"gzip", "zstd"}:
                        parser.error(f"Unsupported staged archive codec: {codec}")
                    staged[key] = ((archive_path(store, tree, codec), row["archive_sha256"]), row)
                elif (args.stage_latest_only and row["status"] in {"http_404", "compressed_size_limit"}
                      and row.get("source") == f"https://storage.julialang.net/package/{row['uuid']}/{tree}"
                      and re.fullmatch(r"[a-f0-9]{40}", tree)):
                    staged[row["uuid"], row["registry"], row["version"], tree] = (None, row)
        run(root, staged_candidates(args.catalog or root / "catalog.jsonl", staged, latest_only=args.stage_latest_only),
            args.limit, staged)
        return
    if args.backfill_readmes:
        store = root / "release-trees"
        receipts = store / "receipts"
        if args.cohort:
            candidates = cohort_candidates(args.catalog or root / "catalog.jsonl", args.cohort)
            paths = [receipts / f'{package["uuid"]}-{registration["registry"]["uuid"]}-{tree}.json'
                     for package, registration, _, _, tree, _ in candidates]
        else:
            paths = sorted(receipts.glob("*.json"))
        with (store / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for path in paths:
                if not path.is_file():
                    continue
                receipt = json.loads(path.read_text())
                cache_release_fields(root, receipt)
                print(json.dumps({"uuid": receipt["uuid"], "tree": receipt["tree"], "result": cache_readme(root, receipt)}))
        return
    if args.cohort:
        run(root, cohort_candidates(args.catalog or root / "catalog.jsonl", args.cohort), args.limit,
            mirror_fallback=args.mirror_fallback)
        return
    state = json.loads((root / "scheduled-mirror.json").read_text())
    census = root / state.get("inventory", "registry-v3.jsonl")
    queue = census.with_name("build.tsv") if census.parent != root else root / "build-queue.tsv"
    missing = failures(root / "tmp/scheduled-mirror-run.log")
    if args.repository:
        missing = {url: missing[url] for url in args.repository if url in missing}
    selections = ((*row, {"mirror_outcome": missing[row[2]]}) for row in candidates(census, queue, missing))
    run(root, selections, args.limit, mirror_fallback=args.mirror_fallback)


if __name__ == "__main__":
    main()
