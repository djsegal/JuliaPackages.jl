#!/usr/bin/env python3
"""Extract bounded attributed text and symbol passages from local pinned Git trees."""
import argparse
from collections import Counter, defaultdict, deque
import gzip
from hashlib import file_digest, sha256
from itertools import chain, zip_longest
import json
import os
import posixpath
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
from time import monotonic, time
from urllib.parse import quote

from compose_catalog import source_key
from recover_release_trees import (
    BoundedArchiveReader, COMPRESSED_LIMIT, REVIEWED_LARGE_TREE_LIMIT, archive_member_tree, archive_path,
    archive_tree, git_object, open_archive, receipt_archive, receipt_archive_path, reviewed_large_size,
)
from registry_census import public_url
from release_tags import accepted as accepted_release_tag, safe_tags
from storage_guard import STOP_AT


SOURCE_BYTES = 100_000
ARCHIVE_SOURCE_BYTES = 128 * 1024
ARCHIVE_SCAN_BYTES = 8 * 1024**2
ARCHIVE_SCAN_FILES = 192
ARCHIVE_SCAN_SECONDS = 3
REFRESH_SECONDS = 90
DOC_LIMIT = 12
EXTRACTOR_VERSION = "mirror-prose-5"
ARCHIVE_EXTRACTOR_VERSION = "archive-prose-7"
MARKDOWN = re.compile(r"^(#{1,4})\s+(.+)$")
DECLARATION = re.compile(
    r"^\s*(?:(?:mutable )?struct|abstract type|function|macro)\s+([\w.!]+)|^\s*([\w.!]+)\([^=]*\)\s*="
)
DECLARATION_MODIFIERS = re.compile(r"^\s*(?:(?:Base\.)?@(?:inline|noinline|generated)[ \t]+)+")
ANNOTATED_METHOD = re.compile(r"^function\s+([\w.!]+)|^([\w.!]+)\([^=]*\)\s*=(?!=|>)")
JULIA_DELIMITER = re.compile(r'''#=|=#|"""|```|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])'|\\.|["#`]''')
JULIA_BLOCK_COMMENT = re.compile(r"#=|=#")
JULIA_LITERAL_END = {quote: re.compile(r"\\.|" + re.escape(quote)) for quote in ('"', '"""', '`', '```')}
EXPORT_START = re.compile(r"^export(?:\s|$)")
EXPORT_MEMBER = r'(?:@?[^\W\d]\w*[!?]*|[-+*/\\^÷×⋅~<>=&|%:!\u2200-\u22ff]+|var"[^"\r\n]+")'
EXPORT_CONTINUATION = re.compile(rf"{EXPORT_MEMBER}(?:\s*,\s*{EXPORT_MEMBER})*\s*,?")
DOCSTRING_START = re.compile(r'^\s*(?P<named>@doc\s+)?(?:raw)?"""')
DOCSTRING_END = re.compile(r'^\s*"""\s*(?P<target>[@\w.!]+)?\s*(?:#.*)?$')
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
JULIA_FENCE = re.compile(r"^(?:julia|julia-repl|jldoctest|@example|@repl|@eval)(?:$|[\s;])", re.I)


def fence_line(line, marker):
    match = FENCE.match(line)
    if not match:
        return None
    run, info = match.groups()
    if marker:
        return (run, "") if run[0] == marker[0] and len(run) >= len(marker) and not info.strip() else None
    if run[0] == "`" and "`" in info:
        return None
    return run, info.strip()


def docstring_units(lines, first, stop, symbol):
    body = "\n".join(lines[first:stop])
    if 40 <= len(body) <= 800:
        yield "paragraph", first + 1, stop, body, symbol
        children = (unit for unit in text_units("doc.md", body) if unit[0] == "example")
    else:
        children = chain((unit for unit in text_units("doc.md", body) if unit[0] == "example"), prose_units(body))
    for kind, begin, end, excerpt, _, *span in children:
        yield kind, first + begin, first + end, excerpt, symbol, *span


def git(repo, *args):
    result = subprocess.run(["git", "--no-lazy-fetch", "--no-replace-objects", "--git-dir", str(repo), *args],
                            capture_output=True, timeout=10)
    return result.stdout if result.returncode == 0 else b""


def julia_line_starts(lines):
    """Track multiline literal and nested block-comment boundaries."""
    comment_depth = 0
    string = None
    for line in lines:
        yield not (comment_depth or string)
        cursor = 0
        while delimiter := (JULIA_BLOCK_COMMENT if comment_depth else JULIA_LITERAL_END.get(string, JULIA_DELIMITER)).search(line, cursor):
            cursor = delimiter.end()
            token = delimiter[0]
            if comment_depth:
                comment_depth += (token == "#=") - (token == "=#")
            elif string:
                if token == string:
                    string = None
            elif token == "#=":
                comment_depth = 1
            elif token == "#":
                break
            elif token in JULIA_LITERAL_END:
                string = token


def source_lines(text):
    """Match Git file line numbers. Form feeds and Unicode separators stay inside a line."""
    return [line.removesuffix("\r") for line in text.removesuffix("\n").split("\n")] if text else []


def text_units(path, text, *, entrypoint=False):
    lines = source_lines(text)
    if path.endswith(".jl"):
        if entrypoint:
            for n, line in enumerate(lines[:100]):
                if not re.match(r"^\s*(?:baremodule|module)\s+", line) or n == 0 or lines[n - 1].strip() != '\"\"\"':
                    continue
                start = next((i for i in range(n - 2, max(-1, n - 20), -1) if lines[i].strip() == '\"\"\"'), None)
                if start is not None:
                    excerpt = "\n".join(lines[start + 1:n - 1])
                    if 40 <= len(excerpt) <= 800:
                        yield "paragraph", start + 2, n - 1, excerpt, None
                break
        closing_quote = None
        opening_quote = None
        export_pending = False
        for i, (line, code_start) in enumerate(zip(lines, julia_line_starts(lines)), start=1):
            if opening_quote is not None:
                if (closing := DOCSTRING_END.match(line)) or line.rstrip().endswith('"""'):
                    begin, named = opening_quote
                    if named and closing and closing["target"]:
                        yield from docstring_units(lines, begin, i - 1, closing["target"])
                    else:
                        closing_quote = (begin, i, named)
                    opening_quote = None
                continue
            if not code_start:
                closing_quote = None
                export_pending = False
                continue
            if opening := DOCSTRING_START.match(line):
                export_pending = False
                if '"""' not in line[opening.end():]:
                    opening_quote = (i, bool(opening["named"]))
                continue
            modifiers = DECLARATION_MODIFIERS.match(line)
            match = ANNOTATED_METHOD.match(line[modifiers.end():]) if modifiers else DECLARATION.match(line)
            symbol = (match[1] or match[2]) if match else None
            if symbol and line.lstrip().startswith("macro "):
                symbol = "@" + symbol
            if closing_quote and closing_quote[1] == i - 1:
                begin, _, named = closing_quote
                target = symbol or (line.strip() if named and re.fullmatch(r"[@\w.!]+", line.strip()) else None)
                if target:
                    yield from docstring_units(lines, begin, i - (2 if modifiers else 1), target)
            if match and len(line) <= 400:
                yield "declaration", i, i, line.strip(), symbol
            if not entrypoint:
                continue
            exported = line.split("#", 1)[0].strip()
            if EXPORT_START.match(line):
                export_pending = exported == "export" or exported.endswith(",")
                if exported != "export" and len(exported) <= 400:
                    yield "export", i, i, exported, None
            elif export_pending:
                if line.lstrip().startswith("#="):
                    export_pending = False
                elif exported:
                    if len(exported) <= 400 and EXPORT_CONTINUATION.fullmatch(exported):
                        yield "export", i, i, exported, None
                        export_pending = exported.endswith(",")
                    else:
                        export_pending = False
        return

    fence = None
    for i, line in enumerate(lines, start=1):
        if marker := fence_line(line, fence[2] if fence else None):
            if fence:
                begin, language, _ = fence
                if JULIA_FENCE.match(language):
                    for first, last, excerpt in example_units(lines, begin, i - 1):
                        yield "example", first, last, excerpt, None
                    first = max(0, begin - 3)
                    last = min(len(lines), i + 5)
                    if not any(row.startswith("##") for row in lines[first:last]):
                        context = "\n".join(lines[first:last])
                        if 40 <= len(context) <= 800:
                            yield "paragraph", first + 1, last, context, None
                fence = None
            else:
                fence = (i, marker[1], marker[0])
            continue
        if not fence and (heading := MARKDOWN.match(line)):
            excerpt = [heading[2]]
            end = i
            for n, content in enumerate(lines[i:i + 8], start=i + 1):
                if not content.strip() or fence_line(content, None) or content.startswith(("#", "[!", "!", "|", ">")):
                    break
                excerpt.append(content)
                end = n
            joined = " ".join(excerpt)
            if len(joined) <= 800:
                yield "heading", i, end, joined, None
    if fence and JULIA_FENCE.match(fence[1]):
        for first, last, excerpt in example_units(lines, fence[0], len(lines)):
            yield "example", first, last, excerpt, None


def example_units(lines, first, stop):
    while first < stop:
        last = first
        length = 0
        while last < min(stop, first + 16) and length + len(lines[last]) <= 800:
            length += len(lines[last]) + 1
            last += 1
        if last > first:
            yield first + 1, last, "\n".join(lines[first:last])
        if last == stop:
            break
        first = max(first + 1, last - 6)


def prose_units(text):
    """Keep contiguous source lines, including option descriptions outside headings."""
    lines = []
    start = 1
    marker = None
    for number, line in enumerate([*text.split("\n"), ""], start=1):
        line = line.removesuffix("\r")
        fence = fence_line(line, marker)
        if fence:
            marker = None if marker else fence[0]
        eligible = not (marker or fence) and bool(line.strip()) and not line.startswith(("#", "|"))
        long_line = eligible and len(line) > 800
        if lines and (not eligible or sum(map(len, lines)) + len(lines) + len(line) > 800):
            excerpt = "\n".join(lines)
            if len(excerpt) >= 40:
                yield "paragraph", start, start + len(lines) - 1, excerpt, None
            lines = []
        if long_line:
            for first, last in line_spans(line):
                excerpt = line[first:last]
                if len(excerpt) >= 40:
                    yield "paragraph", number, number, excerpt, None, {
                        "start_byte": len(line[:first].encode()), "end_byte": len(line[:last].encode())
                    }
        elif eligible:
            if not lines:
                start = number
            lines.append(line)


def line_spans(line):
    """Keep overlapping word boundaries for byte-locatable slices of a long line."""
    words = list(re.finditer(r"\S+", line))
    start = end = 0
    while start < len(words):
        first = words[start].start()
        end = max(start, end)
        while end < len(words) and words[end].end() - first <= 800:
            end += 1
        if end == start:
            start += 1
            continue
        last = words[end - 1].end()
        yield first, last
        if end == len(words):
            break
        start = next((i for i in range(start + 1, end) if words[i].start() >= last - 400), end)


def extract_archive(root, package, limit=None, *, fallback=None):
    version, registration = selected_release(package)
    if not registration:
        return "no_selected_release", []
    tree = registration["versions"][version].get("git-tree-sha1", "")
    if not re.fullmatch(r"[a-f0-9]{40}", tree):
        return "no_pinned_tree", []
    registry = registration["registry"]["uuid"]
    archive_receipt = root / "release-trees" / "receipts" / f"{package['uuid']}-{registry}-{tree}.json"
    proof = json.loads(archive_receipt.read_text()) if archive_receipt.is_file() else {}
    if proof.get("version") == version and proof.get("status") == "verified_exact_tree":
        if (proof.get("uuid"), proof.get("registry"), proof.get("tree")) != (package["uuid"], registry, tree):
            return "archive_receipt_mismatch", []
        if reviewed_large_size(proof):
            path = receipt_archive_path(root / "release-trees", proof)
            if not path or path.is_symlink():
                return "archive_receipt_mismatch", []
            # Keep large gzip archives out of memory. Verify the same tar we will read.
            scratch = Path(tempfile.gettempdir())
            if scratch.stat().st_dev != root.stat().st_dev:
                scratch = root
            if shutil.disk_usage(scratch).free < STOP_AT:
                return "disk_reserve", []
            with path.open("rb") as wire, tempfile.TemporaryFile(dir=scratch) as spool:
                if file_digest(wire, "sha256").hexdigest() != proof.get("archive_sha256"):
                    return "archive_receipt_mismatch", []
                wire.seek(0)
                with gzip.GzipFile(fileobj=wire) as source:
                    expanded = BoundedArchiveReader(source, REVIEWED_LARGE_TREE_LIMIT)
                    shutil.copyfileobj(expanded, spool, 1024 * 1024)
                if expanded.consumed != proof.get("archive_tar_bytes"):
                    return "archive_receipt_mismatch", []
                spool.seek(0)
                with tarfile.open(fileobj=spool, mode="r:") as archive:
                    if archive_member_tree(archive) != tree:
                        return "tree_mismatch", []
                    return archive_passages(package, registration, proof, archive, True, limit)
        body = receipt_archive(root / "release-trees", proof)
        if body is None:
            return "archive_receipt_mismatch", []
    else:
        path_on_disk = archive_path(root / "release-trees", tree)
        if not path_on_disk.is_file():
            if fallback is None or fallback.is_symlink() or not fallback.is_file():
                return "no_verified_archive", []
            path_on_disk = fallback
            proof = {}
        with path_on_disk.open("rb") as stream:
            body = stream.read(COMPRESSED_LIMIT + 1)
        if len(body) > COMPRESSED_LIMIT:
            return "compressed_size_limit", []
    if archive_tree(body) != tree:
        return "tree_mismatch", []
    retrieved = proof.get("version") == version and proof.get("archive_sha256") == sha256(body).hexdigest()
    with open_archive(body) as archive:
        return archive_passages(package, registration, proof, archive, retrieved, limit)


def archive_passages(package, registration, proof, archive, retrieved, limit):
    version = package["latest_version"]
    registry = registration["registry"]["uuid"]
    tree = registration["versions"][version]["git-tree-sha1"]
    public_archive = f"https://storage.julialang.net/package/{package['uuid']}/{tree}"
    if proof.get("archive_codec") == "zstd":
        public_archive += ".tar.zst"
    archive_scope = "exact_local_archive"
    if retrieved and proof.get("acquisition") == "verified_public_archive" and proof.get("source") == public_archive:
        archive_scope = "verified_public_archive"
    source = next((row["source"] for row in package.get("release_observations", [])
                   if row["registry"] == registry and row["version"] == version and row["tree"] == tree
                   and row.get("acquisition") in {"verified_bare_mirror", "verified_alternate_bare_mirror"}),
                  public_archive)
    directory = f"https://archive.softwareheritage.org/api/1/directory/{tree}/"
    if retrieved and proof.get("acquisition") == "verified_software_heritage_directory" and proof.get("source") == directory:
        source, archive_scope = directory, "verified_software_heritage_directory"
    if retrieved and proof.get("acquisition") == "assembled_public_git_objects":
        source = proof["source"]
    # Keep independently verified archive links. Local-only receipts can also
    # cite a publisher file when the catalog proves this exact package tree.
    tag = accepted_release_tag(package, package.get("registered_release_tag"))
    if (archive_scope != "exact_local_archive" or not tag or tag["registry"] != registry
            or package.get("readme_source_conflict") or (package.get("source_authority") or {}).get("status") == "unresolved"
            or not re.fullmatch(r"https://github.com/[\w.-]+/[\w.-]+", tag["repository"])
            or source_key(bare_origin(registration)) != source_key(tag["repository"])):
        tag = None
    units = []
    seen = set()
    deadline = monotonic() + ARCHIVE_SCAN_SECONDS
    files_read = bytes_read = 0

    def rows(path, content, text):
        blob = git_object(b"blob", content).hex()
        passages = text_units(path, text, entrypoint=path == f'src/{package["name"]}.jl')
        if path.lower().endswith(".md"):
            passages = chain(passages, prose_units(text))
        elif path.startswith("examples/"):
            lines = source_lines(text)
            passages = (("example", first, last, excerpt, None)
                        for first, last, excerpt in example_units(lines, 0, len(lines)))
        for kind, first, last, excerpt, symbol, *span in passages:
            row = {"uuid": package["uuid"], "name": package["name"], "version": version,
                   "registry": registry, "tree": tree, "commit": None, "blob": blob,
                   "path": path, "first_line": first, "last_line": last, "kind": kind, "symbol": symbol,
                   "excerpt": excerpt, "sha256": sha256(excerpt.encode()).hexdigest(), "source": source,
                   "source_scope": archive_scope, **(span[0] if span else {})}
            if tag and not any(part in ("", ".", "..") for part in path.split("/")):
                full_path = "/".join(filter(None, (tag["subdir"], path)))
                link = f'{tag["repository"]}/blob/{tag["commit"]}/{quote(full_path, safe="/")}#L{first}-L{last}'
                row.update(commit=tag["commit"], source=link, archive_source=source,
                           subdir=tag["subdir"] or None, source_scope="exact_release_locator")
            yield row

    def append(row):
        key = (row["kind"], row["sha256"])
        if row["kind"] == "declaration":
            key += (row["path"], row["first_line"], row["last_line"])
        if key not in seen:
            seen.add(key)
            units.append(row)

    def discovery_order(entry):
        path = entry.name.removeprefix("./")
        return (0 if path.lower() == "readme.md" else 1 if path.startswith("docs/src/") else
                2 if path == f'src/{package["name"]}.jl' else 3, path)
    sources = []
    for member in sorted(archive.getmembers(), key=discovery_order):
        path = member.name.removeprefix("./")
        script = path.startswith(("src/", "ext/")) and path.endswith(".jl")
        doc = path.lower() == "readme.md" or path.startswith(("docs/src/", "examples/")) and path.endswith(".md")
        file_max = ARCHIVE_SOURCE_BYTES if limit is not None and script else SOURCE_BYTES
        example = path.startswith("examples/") and path.endswith(".jl")
        if not (doc or script or example) or not member.isfile() or not 0 < member.size <= file_max:
            continue
        if limit is not None:
            if files_read >= ARCHIVE_SCAN_FILES:
                break
            if monotonic() >= deadline:
                # An interrupted scan cannot establish a permanent empty result.
                return ("indexed" if units else "scan_timeout"), units
            if ((doc or example) and len(units) >= limit // 2) or bytes_read + member.size > ARCHIVE_SCAN_BYTES:
                continue
            files_read += 1
            bytes_read += member.size
        content = archive.extractfile(member).read()
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if "\0" in text:
            continue
        passages = rows(path, content, text)
        if limit is not None and script:
            sources.append(passages)
            continue
        first_unit = len(units)
        for row in passages:
            if limit is not None and (len(units) >= limit // 2 or len(units) - first_unit >= limit // 4):
                break
            append(row)
    for round_rows in zip_longest(*sources):
        for row in round_rows:
            if row is not None:
                append(row)
            if len(units) >= limit or monotonic() >= deadline:
                return "indexed", units
    return ("indexed" if units else "no_passages"), units


def selected_release(package):
    version = package.get("latest_version")
    conflicts = {(row["registry"], row["version"], row["tree"])
                 for row in package.get("release_identity_conflicts", ())}
    legacy = (package.get("readme_source_conflict") or {}).get("release_project_conflict")
    if legacy:
        conflicts.add((legacy.get("registry"), legacy.get("release"), legacy.get("tree")))
    for registration in package["registrations"]:
        release = registration.get("versions", {}).get(version)
        if not release or release.get("yanked"):
            continue
        key = registration["registry"]["uuid"], version, release.get("git-tree-sha1")
        if key not in conflicts:
            return version, registration
    return version, None


SIMPLE_INCLUDE = re.compile(r'^\s*include\(\s*"([A-Za-z0-9_./-]+\.jl)"\s*\)\s*(?:#.*)?$', re.M)
JOIN_INCLUDE = re.compile(r'^\s*include\(\s*joinpath\(\s*(?:@__DIR__\s*,\s*)?'
                          r'((?:"[A-Za-z0-9_.-]+"\s*,\s*)*"[A-Za-z0-9_.-]+\.jl")'
                          r'\s*\)\s*\)\s*(?:#.*)?$', re.M)


def include_literals(text):
    joined = ["/".join(re.findall(r'"([^"]+)"', match)) for match in JOIN_INCLUDE.findall(text)]
    return [*SIMPLE_INCLUDE.findall(text), *joined]


def prioritized_docs(docs):
    return sorted(docs, key=lambda path: (not any(word in path.lower() for word in
                                                 ("guide", "tutorial", "example", "api", "manual", "getting")), path))


def bare_origin(registration):
    return public_url((registration.get("verified_public_origin") or {}).get("repository")
                      or registration["repository"])


def local_mirrors(root, url):
    # A newly registered package may still have its exact tree in a prior store.
    key = sha256(url.rstrip("/").removesuffix(".git").encode()).hexdigest() + ".git"
    for store in ("repos", "repos-unregistered", "repos-unregistered-shallow"):
        repo = root / store / key
        if (repo / "HEAD").is_file() and not repo.is_symlink():
            yield repo


def passage_commit(repo, url, name, version, subdir, tree):
    """Link to a commit only when its package directory matches the registered tree."""
    origin = git(repo, "config", "--local", "--get", "remote.origin.url").strip()
    if origin.rstrip(b"/").removesuffix(b".git") != url.encode():
        return None
    tags = list(safe_tags({"name": name, "version": version}))
    if name.endswith("_jll"):
        build = "" if "+" in version else "+0"
        tags.append(f"{name[:-4]}-v{version}{build}")
    refs = [f"refs/tags/{tag}" for tag in tags if re.fullmatch(r"[\w.+/-]+", tag)]
    if not refs:
        return None
    lines = git(repo, "for-each-ref", "--format=%(refname) %(objectname)", *refs)
    commits = set()
    package_commits = set()
    for line in lines.splitlines():
        ref, oid = line.split()
        if ref.decode("utf-8", "replace") not in refs:
            continue
        # Resolve the object once so a moving tag cannot change the linked commit.
        commit = git(repo, "rev-parse", "--verify", oid.decode() + "^{commit}").decode().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            continue
        target = f"{commit}:{subdir}" if subdir else f"{commit}^{{tree}}"
        if git(repo, "rev-parse", "--verify", target).strip() == tree.encode():
            commits.add(commit)
            # A repository-wide release may share a version with a nested package.
            if subdir and ref.decode() not in (f"refs/tags/v{version}", f"refs/tags/{version}"):
                package_commits.add(commit)
    commits = package_commits or commits
    return next(iter(commits)) if len(commits) == 1 else None


def verified_itu_links(package, repo, passages):
    """Prepare the reviewed 0.1.0 import only. Never infer ownership from a moving README."""
    import tomllib

    def require(ok):
        if not ok:
            raise ValueError("unverified ItuRPropagations release or passage")

    origin = "https://github.com/HillaryKchao/ItuRPropagations.jl"
    commit = "4cfe0e025eaffaea8f8999d57196ec94c4e2c30d"
    tree = "eeb9a0866c4bb78123e8ab8e441e8133628f84f7"
    registry = "23338594-aafe-5451-b93e-139f81909106"
    identity = dict(name="ItuRPropagations", uuid="27e0793c-dcf3-4b51-9682-e1c9838db8f8", version="0.1.0")
    version, reg = selected_release(package)
    require(reg and reg["registry"]["uuid"] == registry and not reg.get("subdir")
            and version == identity["version"] and reg["versions"][version]["git-tree-sha1"] == tree
            and reg["repository"].removesuffix(".git") == origin)
    conflict = package.get("readme_source_conflict") or {}
    require(conflict.get("status") == "different_publisher_uuid" and conflict.get("readme_disposition") == "checked_release")
    require(all(package[k] == reg[k] == identity[k] for k in ("name", "uuid")))
    require(git(repo, "config", "--local", "--get", "remote.origin.url").strip().removesuffix(b".git") == origin.encode())
    require(git(repo, "rev-parse", "--verify", commit + "^{tree}").strip() == tree.encode())
    proof = dict(identity, registry=registry, repository=origin, tree=tree, commit=commit,
                 verification="exact_bare_git_tree", source=f"{origin}/tree/{commit}")
    matches = [p for p in package.get("bare_release_fields", ()) if proof.items() <= p.items() and not p.get("subdir")]
    require(len(matches) == 1)
    project = git(repo, "cat-file", "blob", commit + ":Project.toml")
    require(git_object(b"blob", project).hex() == matches[0]["project"]["blob"]
            == conflict.get("release_identity", {}).get("project", {}).get("blob"))
    require(identity.items() <= tomllib.loads(project.decode()).items())

    require(len(passages) == 123)
    checked, seen, result = {}, set(), []
    for row in passages:
        require(dict(identity, tree=tree, registry=registry).items() <= row.items() and not row.get("subdir"))
        path = row["path"]
        require(all(part not in ("", ".", "..") for part in path.split("/")))
        if path not in checked:
            entry = git(repo, "ls-tree", "-z", commit, "--", path)
            body = git(repo, "cat-file", "blob", commit + ":" + path)
            oid = git_object(b"blob", body).hex()
            require(entry in [f"{mode} blob {oid}\t{path}\0".encode() for mode in ("100644", "100755")])
            text = body.decode()
            units = text_units(path, text, entrypoint=path == "src/ItuRPropagations.jl")
            if path.lower().endswith(".md"):
                units = chain(units, prose_units(text))
            checked[path] = oid, list(units)
        oid, units = checked[path]
        a, b = row["first_line"], row["last_line"]
        require(type(a) is int and type(b) is int and 1 <= a <= b)
        require(oid == row["blob"] and sha256(row["excerpt"].encode()).hexdigest() == row["sha256"])
        span = {k: row[k] for k in ("start_byte", "end_byte") if k in row}
        unit = (row["kind"], a, b, row["excerpt"], row["symbol"])
        require(any(tuple(u[:5]) == unit and (u[5] if len(u) > 5 else {}) == span for u in units))
        key = (oid, path, row["kind"], a, b, tuple(span.items()))
        require(key not in seen)
        seen.add(key)
        link = f"{origin}/blob/{commit}/{quote(path, safe='/')}#L{a}-L{b}"
        if row.get("source") or row.get("commit"):
            require(row.get("commit") == commit and row.get("source") == link)
            result.append(row)
        else:
            require(row["source_scope"] == "exact_bare_tree")
            result.append(dict(row, source=link, commit=commit, source_scope="exact_release_locator",
                               source_observation="exact_bare_tree"))
    return result


def extract(root, package, checkout_cache, *, expanded=False):
    version, registration = selected_release(package)
    if not registration:
        return "no_selected_release", []
    tree = registration["versions"][version].get("git-tree-sha1", "")
    if not re.fullmatch(r"[a-f0-9]{40}", tree):
        return "no_pinned_tree", []
    source = bare_origin(registration)
    if not source:
        return "no_repository", []
    url = source.rstrip("/").removesuffix(".git")
    status = "no_verified_mirror"
    for repo in local_mirrors(root, url):
        if git(repo, "cat-file", "-t", tree) == b"tree\n":
            break
        status = "missing_tree_object"
    else:
        return status, []
    subdir = registration.get("subdir")
    commit = passage_commit(repo, url, package["name"], version, subdir, tree)
    units = []
    seen = set()
    files = {}
    for raw in git(repo, "ls-tree", "-lr", "-z", tree).split(b"\0"):
        if not raw:
            continue
        entry, pathname = raw.split(b"\t", 1)
        mode, _, oid, size = entry.decode().split()
        if mode in {"100644", "100755"} and 0 < int(size) <= SOURCE_BYTES:
            try:
                files[pathname.decode("utf-8")] = oid
            except UnicodeDecodeError:
                continue
    entry_path = f'src/{package["name"]}.jl'
    docs = [path for path in files if path.startswith("docs/src/") and path.endswith(".md")]
    primary = [path for path in files if path.lower() == "readme.md" or path == entry_path]
    paths = deque((primary + prioritized_docs(docs))[:DOC_LIMIT + 25] if expanded else
                  [path for path in files if path in primary or path in docs][:DOC_LIMIT])
    visited = set()
    scripts = 0
    while paths:
        path = paths.popleft()
        if path in visited or path not in files or (path.endswith(".jl") and not path.startswith("src/")):
            continue
        visited.add(path)
        oid = files[path]
        entrypoint = expanded and path == entry_path
        lookup = (oid, path.endswith(".jl"), entrypoint, expanded)
        if lookup not in checkout_cache:
            body = git(repo, "cat-file", "blob", oid)
            if git_object(b"blob", body).hex() != oid:
                continue
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                continue
            passages = text_units(path, text, entrypoint=entrypoint)
            if expanded and path.lower().endswith(".md"):
                passages = chain(passages, prose_units(text))
            includes = include_literals(text) if expanded and path.endswith(".jl") else ()
            checkout_cache[lookup] = list(passages), includes
        passages, includes = checkout_cache[lookup]
        if path.endswith(".jl"):
            scripts += 1
            if scripts > 48:
                continue
            paths.extendleft(reversed([posixpath.normpath(posixpath.join(posixpath.dirname(path), value))
                                      for value in includes]))
        for kind, first, last, excerpt, symbol, *span in passages:
            content = sha256(excerpt.encode()).hexdigest()
            key = (kind, content, path, first, last) if kind == "declaration" else (kind, content)
            if key in seen:
                continue
            seen.add(key)
            source_path = quote(f"{subdir}/{path}" if subdir else path, safe="/")
            evidence_url = (f"{url}/blob/{commit}/{source_path}#L{first}-L{last}" if commit and
                            source_key(url).startswith("https://github.com/") else None)
            units.append({"uuid": package["uuid"], "name": package["name"], "version": version,
                          "registry": registration["registry"]["uuid"], "tree": tree, "commit": commit,
                          "blob": oid, "path": path, "first_line": first, "last_line": last, "kind": kind,
                          "symbol": symbol, "excerpt": excerpt, "sha256": content, "source": evidence_url,
                          "source_scope": "exact_bare_tree", "subdir": subdir,
                          **(span[0] if span else {})})
            if len(units) >= 450:
                return "indexed", units
    return ("indexed" if units else "no_passages"), units


def census_archives(root, generation, *, wanted=None):
    """Use recent jobs by default. Explicit catch-up may look deeper for specific trees."""
    if not re.fullmatch(r"[a-f0-9]{64}", generation or "") or (wanted is not None and not wanted):
        return {}
    campaign = root / "build-census/campaign-1377zzzs" / generation
    attempts = campaign / "attempts"
    if campaign.is_symlink() or attempts.is_symlink():
        return {}
    archives = {}
    deadline = monotonic() + 15
    try:
        receipts = sorted(((p.stat().st_mtime_ns, p.parent) for p in attempts.glob("shard-*/receipt.json")
                           if not p.parent.is_symlink() and not p.is_symlink() and p.is_file()), reverse=True)
    except OSError:
        return archives
    for _, job in (receipts[:16] if wanted is None else receipts):
        if wanted is not None and (len(archives) == len(wanted) or monotonic() >= deadline):
            break
        store = job / "acquired"
        if store.is_symlink():
            continue
        try:
            with os.scandir(store) as files:
                for entry in files:
                    tree = entry.name[:40]
                    if tree in archives or (wanted is not None and tree not in wanted):
                        continue
                    if re.fullmatch(r"[a-f0-9]{40}\.tar\.gz", entry.name) and entry.is_file(follow_symlinks=False):
                        archives[tree] = Path(entry.path)
        except OSError:
            continue  # An optional cache can disappear during a refresh.
    return archives


def current_gap_candidates(root, catalog, missing, archives, *, generation=None, catch_up=False):
    candidates = []
    with catalog.open() as stream:
        for package in map(json.loads, stream):
            if package["uuid"] not in missing:
                continue
            for registration in package["registrations"]:
                candidate = {**package, "registrations": [registration]}
                version, selected = selected_release(candidate)
                if not selected:
                    continue
                tree = selected["versions"][version].get("git-tree-sha1", "")
                if re.fullmatch(r"[a-f0-9]{40}", tree):
                    candidates.append((candidate, tree))
    wanted = {tree for _, tree in candidates} if catch_up else None
    archives.update(census_archives(root, generation, wanted=wanted))
    bare = []
    for candidate, tree in candidates:
        if tree in archives or archive_path(root / "release-trees", tree).is_file():
            yield candidate
        elif bare_origin(candidate["registrations"][0]):
            bare.append(candidate)
    yield from bare


def refresh_passages(root, catalog, rails, limit=48, *, missing=None, current_only=False, generation=None):
    state = root / "maintenance/passage-refresh.json"
    published = root / "maintenance/passage-refresh.jsonl"
    output = published.with_suffix(".jsonl.partial")
    previous = json.loads(state.read_text()) if state.is_file() else {}
    now, started = time(), monotonic()
    cache, counts, updates = {}, Counter(), {}
    indexed = {key.split(":", 1)[0] for key, row in previous.items() if row["status"] == "indexed"}
    staged = defaultdict(set)
    archives = {}

    def packages():
        if missing:
            for package in current_gap_candidates(root, catalog, missing, archives, generation=generation,
                                                  catch_up=current_only):
                yield package, True
        if current_only:
            return
        for path in (root / "release-trees/receipts").glob("*.json"):
            row = json.loads(path.read_text())
            if (row.get("requested_by") in {"staged_archive", "registry_rollover"}
                    and row["status"] == "verified_exact_tree" and not row["name"].endswith("_jll")):
                staged[row["uuid"]].add((row["registry"], row["version"], row["tree"]))
        for earlier in (False, True):
            with catalog.open() as stream:
                for package in map(json.loads, stream):
                    if (package["uuid"] in indexed) != earlier:
                        continue
                    for registry, version, tree in sorted(staged.get(package["uuid"], ())):
                        for registration in package["registrations"]:
                            release = registration.get("versions", {}).get(version, {})
                            if (registration["registry"]["uuid"] == registry and release.get("git-tree-sha1") == tree
                                    and not release.get("yanked")):
                                yield {**package, "latest_version": version, "registrations": [registration]}, False
                                break
        for earlier in (True, False):
            with catalog.open() as stream:
                for package in map(json.loads, stream):
                    if (package["uuid"] in indexed) == earlier:
                        yield package, False

    if shutil.disk_usage(root).free < STOP_AT:
        return {"stage": "disk_reserve"}
    covered = set()
    with output.open("w") as target:
        for package, catch_up in packages():
            if catch_up and package["uuid"] in covered:
                continue
            version, registration = selected_release(package)
            if not registration:
                continue
            repo = bare_origin(registration)
            tree = registration["versions"][version].get("git-tree-sha1", "")
            if not re.fullmatch(r"[a-f0-9]{40}", tree):
                continue
            has_mirror = bool(repo and any(local_mirrors(root, repo)))
            fallback = archives.get(tree) if catch_up else None
            has_archive = fallback is not None or archive_path(root / "release-trees", tree).is_file()
            if not (has_mirror or has_archive):
                continue
            extractor = ARCHIVE_EXTRACTOR_VERSION if has_archive else EXTRACTOR_VERSION
            key = ":".join((package["uuid"], registration["registry"]["uuid"], version, tree, extractor))
            prior = previous.get(key, {})
            status = prior.get("status")
            if (key in updates or status == "no_passages" or (status == "indexed" and not catch_up)
                    or (status != "indexed" and now - prior.get("checked", 0) < 86400)):
                continue
            try:
                method = "archive" if has_archive else "mirror"
                if has_archive:
                    status, passages = extract_archive(root, package, limit=400, fallback=fallback)
                if has_mirror and (not has_archive or status not in {"indexed", "no_passages"}):
                    method = "mirror"
                    status, passages = extract(root, package, cache, expanded=True)
            except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError):
                status, passages = "local_read_failed", []
            counts[status] += 1
            updates[key] = {"status": status, "method": method, "checked": now, "passages": len(passages)}
            if catch_up and passages:
                covered.add(package["uuid"])
            for passage in passages:
                target.write(json.dumps(passage, ensure_ascii=False) + "\n")
            if len(updates) == limit or monotonic() - started >= REFRESH_SECONDS:
                break
    stats = {"stage": "complete", "attempts": len(updates), "current_gap_owners_processed": len(covered),
             "extraction_seconds": round(monotonic() - started, 3), "outcomes": dict(counts)}
    if output.stat().st_size:
        if shutil.disk_usage(root).free < STOP_AT:
            return {**stats, "stage": "disk_reserve"}
        digest = sha256()
        with output.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        started = monotonic()
        result = subprocess.check_output(
            ["/bin/sh", "-c", ". ./bin/dev_env.sh && exec bundle exec rails catalog:passages"],
            env=dict(os.environ, JULIAPACKAGES_PASSAGES=str(output), JULIAPACKAGES_PASSAGE_SHA256=digest.hexdigest(),
                     JULIAPACKAGES_PASSAGE_CURRENT_ONLY="1" if current_only else "0"), cwd=rails, text=True)
        stats.update(import_receipt=json.loads(result), import_elapsed_seconds=round(monotonic() - started, 3),
                     shard_sha256=digest.hexdigest())
        output.replace(published)
    partial = state.with_suffix(".partial")
    partial.write_text(json.dumps({**previous, **updates}, sort_keys=True) + "\n")
    partial.replace(state)
    print(json.dumps(stats, sort_keys=True), flush=True)
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--cohort", type=Path, help="Reuse a frozen, newline-delimited UUID cohort.")
    parser.add_argument("--archives", action="store_true", help="Extract verified package-server archives for the supplied cohort.")
    parser.add_argument("--catalog", type=Path, help="Pin the input to an uncompressed catalog snapshot.")
    args = parser.parse_args()
    if args.archives and not args.cohort:
        parser.error("--archives requires --cohort")
    packages = []
    with (args.catalog or args.root / "catalog.jsonl").open() as stream:
        for line in stream:
            package = json.loads(line)
            if package.get("latest_version") and (args.archives or public_url(package.get("repository"))):
                packages.append(package)
    groups = {
        "subpackage": lambda row: bool(row.get("subdir")),
        "binary": lambda row: row["name"].endswith("_jll"),
        "root": lambda row: not row.get("subdir") and not row["name"].endswith("_jll"),
    }
    output_path = args.output.with_suffix(".partial")
    statuses = Counter()
    package_counts = Counter()
    cache = {}
    seen = set()
    with output_path.open("w") as target:
        if args.cohort:
            packages_by_id = {package["uuid"]: package for package in packages}
            for uuid in args.cohort.read_text().splitlines():
                if uuid not in packages_by_id:
                    statuses["frozen", "missing_catalog_record"] += 1
                    continue
                package = packages_by_id[uuid]
                status, passages = extract_archive(args.root, package) if args.archives else extract(args.root, package, cache)
                statuses["frozen", status] += 1
                for passage in passages:
                    target.write(json.dumps(passage, ensure_ascii=False) + "\n")
            target.flush()
            output_path.replace(args.output)
            print(json.dumps({status: count for (_, status), count in statuses.items()}, sort_keys=True))
            return
        for group, accept in groups.items():
            limit = args.limit // 5 if group != "root" else args.limit - sum(package_counts.values())
            for package in sorted(packages, key=lambda row: sha256(row["uuid"].encode()).digest()):
                if package_counts[group] >= limit:
                    break
                if not accept(package) or package["uuid"] in seen:
                    continue
                seen.add(package["uuid"])
                status, passages = extract(args.root, package, cache)
                statuses[group, status] += 1
                if passages:
                    package_counts[group] += 1
                for passage in passages:
                    target.write(json.dumps(passage, ensure_ascii=False) + "\n")
    output_path.replace(args.output)
    print(json.dumps({"packages": package_counts, "outcomes": {f"{g}/{s}": n for (g, s), n in statuses.items()}},
                     sort_keys=True))


if __name__ == "__main__":
    main()
