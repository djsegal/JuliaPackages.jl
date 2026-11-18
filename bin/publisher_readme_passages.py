"""Index current README passages from verified local unregistered mirrors."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from hashlib import file_digest, sha256
from itertools import chain, islice
import json
import os
import re
import shutil
import subprocess
from time import monotonic, time

from confirm_project_sources import inspect
from passage_pilot import MARKDOWN, fence_line, prose_units, text_units
from recover_release_trees import git_object
from storage_guard import STOP_AT

EXTRACTOR = "publisher-readme-prose-2"
OID = re.compile(r"[a-f0-9]{40}")
BROWSE_PATHS = (
    (re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"), "/blob/"),
    (re.compile(r"https://gitlab\.com/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+"), "/-/blob/"),
    (re.compile(r"https://codeberg\.org/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+"), "/src/commit/"),
)
CREDENTIAL = re.compile(
    r"(?i:\b(?:api[_ -]?key|client[_ -]?secret|access[_ -]?token)\s*[:=])|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}\b|AIza[\w-]{35}\b|gh[opusr]_[A-Za-z0-9_]{24,}\b|"
    r"github_pat_[A-Za-z0-9_]{40,}\b|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b|"
    r"sk-(?:proj-)?[A-Za-z0-9_-]{30,}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----|xox[baprs]-[A-Za-z0-9-]{15,}\b"
)


def mirror_receipts(root):
    full = root / "repos-unregistered"
    retained = {}
    for path in [*sorted((full / "tranches").glob("*.json")), full / "tranche.json"]:
        if not path.is_file():
            continue
        body = path.read_bytes()
        receipt_hash = sha256(body).hexdigest()
        if re.fullmatch(r"[a-f0-9]{64}", path.stem) and receipt_hash != path.stem:
            raise ValueError(f"Mirror receipt checksum changed: {path.name}")
        for row in json.loads(body)["results"]:
            proof = row.get("scope_proof")
            if row["status"] == "verified" and proof and OID.fullmatch(row.get("commit") or ""):
                origin = (row.get("repository") or "").rstrip("/").removesuffix(".git")
                retained[row["uuid"], origin.casefold(), row["commit"], row.get("subdir")] = (row, receipt_hash)
    return retained


def current_coordinates(package):
    if (package.get("status") != "verified" or any(package.get(key) for key in (
        "registrations", "stdlib", "readme_source_conflict", "source_authority", "fixture_exclusion"
    ))):
        return None
    origin = (package.get("repository") or "").rstrip("/").removesuffix(".git")
    forge, readme = package.get("forge") or {}, package.get("readme") or {}
    commit, blob, path = readme.get("revision") or "", readme.get("oid") or "", readme.get("path") or ""
    subdir = package.get("subdir")
    prefix = f"{subdir}/" if subdir else ""
    if not path:
        path = f"{prefix}README.md"
    if subdir and (not re.fullmatch(r"[\w./-]+", subdir, re.ASCII) or any(
        not part or part in {".", "..", ".git"} or part.lower().startswith(("test", "fixture")) for part in subdir.split("/")
    )):
        return None
    browse = next((suffix for pattern, suffix in BROWSE_PATHS if pattern.fullmatch(origin)), None)
    if (not browse or any(part in {".", ".."} for part in origin.split("/")[3:])
        or forge.get("isPrivate") is not False or forge.get("url") != origin
        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", package["name"])
        or not OID.fullmatch(commit) or not OID.fullmatch(blob)
        or path != prefix + path.rsplit("/", 1)[-1]
        or not re.fullmatch(r"readme\.md", path.rsplit("/", 1)[-1], re.I | re.ASCII)
        or readme.get("source") != f"{origin}{browse}{commit}/{path}"):
        return None
    if browse == "/src/commit/":
        proof = package.get("project_declarations") or {}
        if (subdir or not OID.fullmatch(readme.get("tree") or "")
                or proof.get("verification") != "verified_archive_pinned_blobs_at_live_publisher_head"
                or proof.get("revision") != commit or proof.get("repository") != origin
                or any(proof.get(key) != package.get(key) for key in ("uuid", "name"))):
            return None
    return origin, subdir, commit, blob, path


def readme_units(name, path, text):
    opening = (row for row in prose_units(text) if row[1] <= 30 and row[2] - row[1] <= 5 and not row[5:]
               and 50 <= len(row[3]) <= 500 and not row[3].lstrip().startswith(("[", "!", "<", ">", "|", "http")))
    used = set()
    for kind, first, last, excerpt, *_ in chain(opening, text_units(path, text)):
        key = kind, first, last
        if key in used or CREDENTIAL.search(excerpt):
            continue
        if kind == "heading":
            label = re.sub(r"[^a-z0-9 ]", "", excerpt.casefold()).strip()
            if label in {name.casefold(), name.casefold() + "jl", "installation", "install", "usage", "examples", "license"}:
                continue
        used.add(key)
        yield kind, first, last, excerpt
        if len(used) == 18:
            break


def planning_lines(text):
    """Keep Markdown roadmap sections available for reading without indexing them as features."""
    marker = None
    depth = None
    planned = set()
    for number, line in enumerate(text.splitlines(), start=1):
        if fence := fence_line(line, marker):
            marker = None if marker else fence[0]
        elif not marker and (heading := MARKDOWN.match(line)):
            level = len(heading[1])
            title = heading[2].strip().rstrip(" #:").casefold()
            if depth is not None and level <= depth:
                depth = None
            if depth is None and title in {"roadmap", "todo", "todos", "to do", "to-do", "future work", "planned features"}:
                depth = level
        if depth is not None:
            planned.add(number)
    return planned


def line_fragment(origin, first, last):
    if origin.startswith("https://gitlab.com/"):
        return f"#L{first}" if first == last else f"#L{first}-{last}"
    return f"#L{first}-L{last}"


def extract(root, package, coordinates, receipt):
    origin, subdir, commit, blob, path = coordinates
    proof = receipt["scope_proof"]
    if any(proof.get(key) != package.get(key) or receipt.get(key) != package.get(key)
           for key in ("uuid", "name", "subdir")) or proof.get("revision") != commit:
        raise ValueError("Project identity differs from mirror receipt")
    folder = "repos-unregistered-shallow" if receipt.get("history_scope") == "depth_one_blob_limit_1m" else "repos-unregistered"
    url = receipt.get("url") or origin
    if url.rstrip("/").removesuffix(".git").casefold() != origin.casefold():
        raise ValueError("Mirror origin differs from publisher")
    mirror = root / folder / (sha256(url.encode()).hexdigest() + ".git")
    if (mirror / "objects/info/alternates").exists():
        raise ValueError("Mirror uses external object storage")
    environment = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
                   "GIT_TERMINAL_PROMPT": "0"}

    def git(*args):
        return subprocess.check_output(["git", "--git-dir", mirror, *args], env=environment,
                                       stderr=subprocess.DEVNULL, timeout=5)

    if (git("rev-parse", "--is-bare-repository").strip() != b"true" or
        git("config", "--local", "--get", "remote.origin.url").decode().strip().rstrip("/").removesuffix(".git").casefold() != origin.casefold()):
        raise ValueError("Mirror metadata differs from publisher")
    status, project = inspect(package, mirror, commit, f"{subdir}/" if subdir else "", env=environment)
    if (status != "confirmed" or project["project_blob"] != proof.get("project_blob")
        or project["module"]["blob"] != (proof.get("module") or {}).get("blob")):
        raise ValueError("Project files differ from mirror receipt")
    commit_bytes = git("cat-file", "commit", commit)
    tree = re.match(rb"tree ([a-f0-9]{40})\n", commit_bytes)
    ref = f"{commit}:{path}"
    if not (tree and git_object(b"commit", commit_bytes).hex() == commit
            and git("rev-parse", ref).decode().strip() == blob and 0 < int(git("cat-file", "-s", ref)) <= 96_000):
        raise ValueError("README coordinates differ from the published catalog")
    tree = tree[1].decode()
    readme = package["readme"]
    if readme.get("tree") and readme["tree"] != tree:
        raise ValueError("README tree differs from the published catalog")
    content = git("cat-file", "blob", ref)
    if git_object(b"blob", content).hex() != blob:
        raise ValueError("README blob differs from the published catalog")
    text = content.decode("utf-8-sig")
    planned = planning_lines(text)
    return [dict(uuid=package["uuid"], name=package["name"], repository=origin, commit=commit, tree=tree,
                 project_blob=project["project_blob"], module_blob=project["module"]["blob"], readme_blob=blob, blob=blob,
                 source=readme["source"] + line_fragment(origin, first, last),
                 source_scope="verified_publisher_commit",
                 review_scope="package_readme", path=path, kind=kind, first_line=first, last_line=last,
                 excerpt=excerpt, sha256=sha256(excerpt.encode()).hexdigest(),
                 searchable=planned.isdisjoint(range(first, last + 1)))
            for kind, first, last, excerpt in readme_units(package["name"], path, text)]


def pending_readmes(packages, receipts, previous):
    for package in packages:
        if not (coordinates := current_coordinates(package)):
            continue
        origin, subdir, commit, blob, _ = coordinates
        key = ":".join((package["uuid"], commit, blob, EXTRACTOR))
        prior = previous.get(key, {})
        if prior.get("status") in ("indexed", "empty") or time() - prior.get("checked", 0) < 86400:
            continue
        if saved := receipts.get((package["uuid"], origin.casefold(), commit, subdir)):
            yield key, package, coordinates, saved


def observe_readme(root, candidate):
    key, package, coordinates, (receipt, receipt_hash) = candidate
    try:
        passages = extract(root, package, coordinates, receipt)
        status = "indexed" if passages else "empty"
    except (OSError, ValueError, subprocess.SubprocessError):
        passages, status = [], "local_proof_unavailable"
    return key, status, receipt_hash, passages


def refresh_publisher_readmes(root, catalog, rails, limit=64):
    if shutil.disk_usage(root).free < STOP_AT:
        return {"stage": "disk_reserve"}
    receipts = mirror_receipts(root)
    if not receipts:
        return {"stage": "no_verified_mirrors", "attempts": 0}
    state = root / "maintenance/publisher-readme-refresh.json"
    published = root / "maintenance/publisher-readme-refresh.jsonl"
    output = published.with_suffix(".jsonl.partial")
    previous = json.loads(state.read_text()) if state.is_file() else {}
    updates, counts, started = {}, Counter(), monotonic()
    with catalog.open() as stream, output.open("w") as target, ThreadPoolExecutor(max_workers=2) as workers:
        candidates = islice(pending_readmes(map(json.loads, stream), receipts, previous), limit)
        while group := tuple(islice(candidates, 2)):
            for key, status, receipt_hash, passages in workers.map(partial(observe_readme, root), group):
                for passage in passages:
                    target.write(json.dumps(passage, ensure_ascii=False) + "\n")
                updates[key] = {"status": status, "checked": time(), "receipt_sha256": receipt_hash, "passages": len(passages)}
                counts[status] += 1
            if monotonic() - started >= 40:
                break
    stats = {"stage": "complete", "attempts": len(updates), "outcomes": dict(counts),
             "seconds": round(monotonic() - started, 3)}
    if output.stat().st_size:
        if shutil.disk_usage(root).free < STOP_AT:
            return {**stats, "stage": "disk_reserve"}
        with output.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        result = subprocess.check_output(["/bin/sh", "-c", ". ./bin/dev_env.sh && exec bundle exec rails catalog:passages"],
            env=dict(os.environ, JULIAPACKAGES_PASSAGES=str(output), JULIAPACKAGES_PASSAGE_SHA256=digest,
                     JULIAPACKAGES_PASSAGE_CURRENT_ONLY="1"), cwd=rails, text=True, timeout=90)
        stats.update(shard_sha256=digest, import_receipt=json.loads(result))
        output.replace(published)
    if updates:
        state_temp = state.with_suffix(".partial")
        state_temp.write_text(json.dumps({**previous, **updates}, sort_keys=True) + "\n")
        state_temp.replace(state)
    return stats
