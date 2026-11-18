"""Read reviewed catalog input from the checksummed Sandia stage."""

from collections import defaultdict
from hashlib import file_digest
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import quote, urlsplit

MANIFEST = Path(__file__).resolve().parents[1] / "docs/evidence/1377x/staged-inputs.json"
RELEASE_MANIFEST = MANIFEST.parents[1] / "1377z/staged-inputs.json"
DISCOVERY_MANIFEST = MANIFEST.parents[1] / "1377za/staged-inputs.json"
SCOPE_MANIFEST = MANIFEST.parents[1] / "1377zb/staged-inputs.json"
ARCHIVE_MANIFEST = MANIFEST.parents[1] / "1377zc/staged-inputs.json"
TRACKED_DISCOVERY_MANIFEST = MANIFEST.parents[1] / "discovery1404/staged-inputs.json"
TRACKED_DISCOVERY_ROOT = Path(__file__).resolve().parents[1] / "data/discovery"
EDITORIAL_MANIFESTS = [MANIFEST.parents[1] / f"{lane}/staged-inputs.json"
                       for lane in ("1377zd", "1377ze", "1377zf", "1377zg", "1377zh", "1377zi", "1377zj", "1377zk", "1377zn", "1377zo", "1377zp", "1377zq", "1377zr", "1377zs", "1377zt", "1377zu", "1377zv", "1377zwa", "1377zx", "1377zy", "1377zz")]
IDENTITY_GROUPS = ("release_identity_conflicts", "matched_bare_projects", "publisher_aliases", "discovery_projects",
                   "related_discovery_projects", "archived_origins", "publisher_lineage")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zza/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzb/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzc/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzd/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zze/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzf/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzg/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzh/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzi/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzn/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzo/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzp/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzq/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzr/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzs/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzt/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzu/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzb/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzc/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzd/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzze/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzf/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzg/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzh/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzi/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzj/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzk/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzl/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "1377zzzm/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "publisher-readme-casing/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "owner-publisher-readme-descriptions/staged-inputs.json")
EDITORIAL_MANIFESTS.append(MANIFEST.parents[1] / "owner-cross-forge-readmes/staged-inputs.json")
RELEASE_GROUPS = ("licenses", "release_purpose", "reviewed_readme_locators", "release_source_reviews", "citation_metadata")
DISCOVERY_GROUPS = ("release_descriptions", "legacy_binary", "local_topics", "publisher_readmes")
SCOPE_GROUPS = ("scope_reviews", "release_topics", "release_summaries")
HEX40 = re.compile(r"[a-f0-9]{40}")
HEX64 = re.compile(r"[a-f0-9]{64}")
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
PROJECT_FILES = {"Project.toml", "JuliaProject.toml"}
RELEASE = ("registry", "version", "tree")
GITHUB = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
GITLAB = re.compile(r"https://gitlab\.com/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+")

CODEBERG = re.compile(r"https://codeberg\.org/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")

# Institutional imports are reviewed individually. General forge discovery remains unchanged.
EMSE = re.compile(r"https://gitlab\.emse\.fr/pierrat/[A-Za-z0-9_-]+\.jl")


def staged_paths(root, group):
    manifest = (SCOPE_MANIFEST if group in SCOPE_GROUPS else DISCOVERY_MANIFEST if group in DISCOVERY_GROUPS
                else RELEASE_MANIFEST if group in RELEASE_GROUPS else MANIFEST)
    entries = json.loads(manifest.read_text()).get(group, {})
    if group in ("release_topics", "release_summaries") and ARCHIVE_MANIFEST.is_file():
        entries.update(json.loads(ARCHIVE_MANIFEST.read_text())[group])
    for editorial in EDITORIAL_MANIFESTS:
        if editorial.is_file():
            entries.update(json.loads(editorial.read_text()).get(group, {}))
    paths = {root / "maintenance" / name: checksum for name, checksum in entries.items()}
    if group == "discovery_projects" and TRACKED_DISCOVERY_MANIFEST.is_file():
        tracked = json.loads(TRACKED_DISCOVERY_MANIFEST.read_text())[group]
        paths.update({TRACKED_DISCOVERY_ROOT / name: checksum for name, checksum in tracked.items()})
    return paths


def staged_rows(root, group):
    rows = defaultdict(list)
    for path, digest in staged_paths(root, group).items():
        if not path.is_file():
            raise ValueError(f"Missing reviewed catalog input: {path.name}")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Reviewed catalog input checksum changed: {path.name}")
            stream.seek(0)
            for index, line in enumerate(stream):
                if index >= 12_000 or len(line) > 1_000_000:
                    raise ValueError(f"Reviewed catalog input exceeds bounds: {path.name}")
                row = json.loads(line)
                rows[row["uuid"]].append(row)
    return rows


def release_coordinate(row):
    return tuple(row.get(key) for key in RELEASE)


def wrapped_software_authority(row):
    authority = row["authority"]
    url = urlsplit(authority["source"])
    if not (row["name"].endswith("_jll") and authority["scope"] == "wrapped_upstream_software"
            and url.scheme == "https" and url.hostname and not url.username and not url.password
            and row["path"] == "README.md" and HEX40.fullmatch(row["blob"])
            and authority["basis"] and row["rationale"]):
        raise ValueError("Invalid reviewed wrapped software authority")


def reviewed_readme_locator(row, repository, subdir):
    origin = repository.rstrip("/").removesuffix(".git") if repository else ""
    return (not subdir and GITHUB.fullmatch(origin) and GITHUB.fullmatch(row["repository"])
            and row["repository"].lower().removesuffix(".git") == origin.lower()
            and HEX40.fullmatch(row["commit"]) and HEX40.fullmatch(row["blob"])
            and row["path"] == "README.md" and row["verification_status"] == "public_file_matches"
            and row["source"] == f'{row["repository"]}/blob/{row["commit"]}/README.md')


def reviewed_source_scope(row, repository, subdir):
    if row["status"] in {"module_stub", "dynamic_only", "no_readable_static_source"}:
        return HEX64.fullmatch(row["archive_sha256"]) and HEX40.fullmatch(row["project_blob"])
    origin = (repository or "").rstrip("/").removesuffix(".git")
    if row["status"] != "verified_sparse_git_objects" or subdir or not GITHUB.fullmatch(origin):
        return False
    base = origin.replace("https://github.com/", "https://api.github.com/repos/", 1)
    return HEX40.fullmatch(row["project_blob"]) and row["files"] and all(
        file["source_scope"] == "verified_public_git_tree_blob"
        and HEX40.fullmatch(file["blob"]) and file["observed_bytes"] > 0
        and file["source"].lower() == f'{base}/git/blobs/{file["blob"]}'.lower()
        for file in row["files"])


def reviewed_project_conflict(row):
    if not (row["status"] == "different_declared_uuid"
            and all(UUID.fullmatch(row[key]) for key in ("uuid", "registry", "declared_uuid"))
            and row["uuid"] != row["declared_uuid"]
            and re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", row["version"])
            and HEX40.fullmatch(row["tree"]) and HEX40.fullmatch(row["project_blob"])
            and HEX64.fullmatch(row["archive_sha256"]) and row["project_path"] in PROJECT_FILES):
        raise ValueError("Invalid reviewed archive Project identity conflict")
    return {key: row[key] for key in (*RELEASE, "uuid", "archive_sha256", "declared_uuid",
                                     "declared_name", "project_path", "project_blob", "status")}


def reviewed_bare_project(row):
    project = row["project"]
    if not (row["verification"] == "exact_bare_git_tree" and UUID.fullmatch(row["uuid"])
            and UUID.fullmatch(row["registry"]) and HEX40.fullmatch(row["tree"])
            and re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", row["version"])
            and (GITHUB.fullmatch(row["source"]) or GITLAB.fullmatch(row["source"])) and project["path"] in PROJECT_FILES
            and HEX40.fullmatch(project["blob"])
            and all(isinstance(project[key], dict) for key in ("compat", "deps", "weakdeps", "extensions") if key in project)):
        raise ValueError("Invalid reviewed bare Project fields")
    return row


def reviewed_discovery(row):
    forge = row["forge"]
    project = row["project"]
    repository = row["repository"]
    cross_forge = CODEBERG.fullmatch(repository) or GITLAB.fullmatch(repository)
    if not (row["status"] == "verified" and row["registrations"] == [] and forge["isPrivate"] is False
            and (GITHUB.fullmatch(repository) or EMSE.fullmatch(repository) or cross_forge)
            and UUID.fullmatch(row["uuid"])
            and (project["uuid"], project["name"]) == (row["uuid"], row["name"])
            and all(HEX40.fullmatch(blob) for blob in (row["project_blob"], row["module_oid"],
                    forge["defaultBranchRef"]["target"]["oid"]))):
        raise ValueError("Invalid reviewed discovery Project identity")
    if "discovery1404" in row:
        proof = row["project_declarations"]
        revision = forge["defaultBranchRef"]["target"]["oid"]
        directory = PurePosixPath(row["subdir"] or ".")
        prefix = f"{directory}/" if row["subdir"] else ""
        if not (re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", row["name"])
                and row["uuid"] != "00000000-0000-0000-0000-000000000000"
                and not directory.is_absolute() and ".." not in directory.parts
                and forge["url"] == repository
                and (proof["uuid"], proof["name"], proof["repository"], proof["subdir"], proof["revision"])
                == (row["uuid"], row["name"], repository, row["subdir"], revision)
                and proof["scope"] == "verified_repository_commit"
                and proof["project_blob"] == row["project_blob"] and HEX64.fullmatch(proof["sha256"])
                and proof["path"] in {prefix + filename for filename in PROJECT_FILES}
                and proof["module"]["path"] == f'{prefix}src/{row["name"]}.jl'
                and proof["module"]["blob"] == row["module_oid"]):
            raise ValueError("Reviewed discovery lacks matching pinned Project and module evidence")
        provenance = row["discovery1404"]
        if provenance["source"] == "git_dependency":
            lead, historical = provenance["lead"], provenance["historical_proof"]
            if not (lead["uuid"] == row["uuid"] and lead["name"] == row["name"]
                    and (lead.get("resolved_repository") or lead["repository"]) == repository
                    and lead["subdir"] == row["subdir"]
                    and (lead["declared_tree"], lead["declared_ref"])
                    == (historical["declared_tree"], historical["declared_ref"])
                    and (not lead["version"] or lead["version"] == historical["used_version"])
                    and all(HEX40.fullmatch(value) for value in (historical["used_commit"], historical["declared_tree"],
                            historical["used_project_blob"], historical["used_module"]["blob"],
                            lead["consumer_commit"], lead["consumer_blob"]))
                    and historical["used_module"]["path"] == proof["module"]["path"]):
                raise ValueError("Reviewed Git dependency lacks exact consumer and package tree evidence")
    if cross_forge:
        revision = forge["defaultBranchRef"]["target"]["oid"]
        declaration = row["project_declarations"]
        browse = "/src/commit/" if CODEBERG.fullmatch(repository) else "/-/blob/"
        method = ("verified_archive_pinned_blobs_at_live_publisher_head" if CODEBERG.fullmatch(repository)
                  else "verified_exact_shallow_current_publisher_tree")
        pinned_api = ("discovery1404" in row and GITLAB.fullmatch(repository)
                      and declaration["verification"] == "verified_pinned_forge_blobs")
        if not (re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", row["name"])
                and all(part not in {".", ".."} for part in repository.split("/")[3:])
                and row["subdir"] is None and forge["url"] == repository
                and row["revision"] == revision == declaration["revision"]
                and (pinned_api or HEX40.fullmatch(row.get("tree", ""))) and HEX64.fullmatch(declaration["sha256"])
                and (declaration["uuid"], declaration["name"], declaration["repository"], declaration["subdir"])
                == (row["uuid"], row["name"], repository, None)
                and declaration["scope"] == "verified_repository_commit"
                and (pinned_api or declaration["verification"] == method)
                and declaration["project_blob"] == row["project_blob"]
                and declaration["path"] in PROJECT_FILES
                and declaration["module"]["blob"] == row["module_oid"]
                and declaration["module"]["path"] == f'src/{row["name"]}.jl'
                and declaration["source"] == f'{repository}{browse}{revision}/{declaration["path"]}'):
            raise ValueError("Invalid reviewed cross-forge source")
    if EMSE.fullmatch(row["repository"]):
        revision = forge["defaultBranchRef"]["target"]["oid"]
        declaration = row["project_declarations"]
        if not (row["subdir"] is None and forge["url"] == row["repository"]
                and declaration["revision"] == revision and declaration["project_blob"] == row["project_blob"]
                and declaration["module"]["blob"] == row["module_oid"]
                and declaration["source"] == f'{row["repository"]}/-/blob/{revision}/Project.toml'
                and declaration["module"]["path"] == f'src/{row["name"]}.jl'):
            raise ValueError("Invalid reviewed institutional GitLab source")
    return row


def reviewed_archived_origin(row):
    if not (UUID.fullmatch(row["uuid"]) and CODEBERG.fullmatch(row["repository"])
            and all(part not in {".", ".."} for part in row["repository"].split("/")[3:])
            and all(HEX40.fullmatch(row[key]) for key in ("snapshot", "revision", "tree", "project_blob", "module_oid"))
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.+-]+Z?", row["observed_visit_at"])
            and row["relationship"] in {"same_observed_publisher_head", "shared_registered_publisher_history",
                                         "current_publisher_unavailable"}
            and (row["primary_repository"] == row["repository"] if row["relationship"] != "shared_registered_publisher_history"
                 else bool(GITHUB.fullmatch(row["primary_repository"])))):
        raise ValueError("Invalid archived origin observation")
    return row


def bare_fields(row):
    """Normalize publisher file URLs from already verified Git coordinates."""
    repository, commit = row["repository"], row["commit"]
    if not GITHUB.fullmatch(repository) or not HEX40.fullmatch(commit) or not HEX40.fullmatch(row["tree"]):
        raise ValueError("Invalid reviewed Git release coordinate")
    prefix = f"{row['subdir']}/" if row["subdir"] else ""
    source = f"{repository}/tree/{commit}"
    normalized = {**row, "source": f"{source}/{quote(row['subdir'], safe='/')}" if prefix else source}
    for key in ("project", "test_entry", "license_files", "ci_configs", "documentation", "citations", "changelogs"):
        field = row.get(key)
        if not field:
            continue
        files = field if isinstance(field, list) else [field]
        verified = []
        for file in files:
            path = prefix + file["path"]
            if (path.startswith("/") or ".." in PurePosixPath(path).parts
                    or not HEX40.fullmatch(file["blob"])):
                raise ValueError("Invalid reviewed Git file coordinate")
            verified.append({**file, "source": f"{repository}/blob/{commit}/{quote(path, safe='/')}"})
        normalized[key] = verified if isinstance(field, list) else verified[0]
    return normalized


def merge_bare_files(existing, proof):
    """Keep prior observations and fill missing file locators from an exact tree."""
    for key in ("project", "test_entry"):
        if not existing.get(key) and proof.get(key):
            existing[key] = proof[key]
    for key in ("license_files", "ci_configs", "documentation", "citations", "changelogs"):
        if not proof.get(key):
            continue
        files = existing.setdefault(key, [])
        by_blob = {(file["path"], file["blob"]): file for file in files}
        for file in proof[key]:
            identity = file["path"], file["blob"]
            if identity not in by_blob:
                files.append(file)
                by_blob[identity] = file
            elif not by_blob[identity].get("source"):
                by_blob[identity]["source"] = file["source"]


def match_license_files(bare, fields, observations):
    """Keep the text observation on its exact release and immutable file."""
    identifiers = {"MIT", "ISC", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause"}
    coordinate = ("registry", "version", "tree")
    keys = ("path", "blob", "source")
    by_file = {
        tuple(row[key] for key in (*coordinate, "commit", *keys)): row
        for row in observations
        if row["matched_identifier"] in identifiers
        and row["spdx_source"] == f"https://spdx.org/licenses/{row['matched_identifier']}.json"
        and re.fullmatch(r"[a-f0-9]{64}", row["reference_digest"])
        and row["source_scope"] == "exact_release_license_file_text"
        and row["method"] == "normalized_reference_license_text"
    }
    count = 0
    for row in bare:
        release = tuple(row[key] for key in coordinate)
        published = next(field for field in fields if tuple(field[key] for key in coordinate) == release)
        for file in row.get("license_files", []):
            proof = by_file.get((*release, row["commit"], *(file[key] for key in keys)))
            if not proof or proof["name"] != row["name"] or "/" in file["path"]:
                continue
            file["text_match"] = {key: proof[key] for key in (
                "matched_identifier", "spdx_source", "reference_digest", "source_scope", "method")}
            if published is not row:
                files = published.setdefault("license_files", [])
                match = next((entry for entry in files if (entry["path"], entry["blob"])
                              == (file["path"], file["blob"])), None)
                if match is None:
                    files.append({**file, "verification": "exact_bare_git_tree"})
                else:
                    match.update(source=file["source"], text_match=file["text_match"])
            count += 1
    return count


def reviewed_current_readme(record, evidence):
    readme = record.get("readme") or {}
    original, current = evidence.get("source"), readme.get("source")
    blob = readme.get("oid")
    if not original or not current or evidence.get("revision") != blob:
        return None
    if original == current:
        return evidence
    publisher = record.get("repository") or ""
    subdir = record.get("subdir") or ""
    if (record.get("status") != "verified" or any(record.get(field) for field in (
            "registrations", "stdlib", "readme_source_conflict", "source_authority"))
            or not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", publisher)
            or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", blob or "")
            or any(part in {".", "..", ".git"} for part in subdir.split("/"))):
        return None
    path = (quote(subdir, safe="/") + "/" if subdir else "") + "README.md"
    prefix = f"{publisher}/blob/"
    old = re.fullmatch(re.escape(prefix)+r"([a-f0-9]{%d})/" % len(blob)+re.escape(path), original)
    commit = readme.get("revision") or ""
    if (old and re.fullmatch(r"[a-f0-9]{%d}" % len(blob), commit)
            and current == f"{prefix}{commit}/{path}"
            and ((record.get("forge") or {}).get("defaultBranchRef") or {}).get("target", {}).get("oid") == commit):
        return {**evidence, "source": current, "reviewed_source": original}


def add_topics(record, reviewed):
    readme = record.get("readme") or {}
    pairs = {(label["category"], label["subcategory"]) for label in record.get("labels", [])
             if label.get("method") != "declared_purpose_rule"}
    for row in reviewed:
        if row["name"] != record["name"]:
            continue
        if row.get("module") and (record["registrations"] or record.get("stdlib") or
                (record["repository"], record["subdir"]) != (row["repository"], row["subdir"])):
            continue
        for label in row["labels"]:
            if label["method"] == "reviewed_exact_source_only_publisher_readme":
                declarations = record.get("project_declarations") or {}
                if (record.get("status") != "verified" or any(record.get(key) for key in (
                        "registrations", "stdlib", "subdir", "source_authority", "readme_source_conflict"))
                        or record["repository"] != row["repository"] or readme.get("revision") != row["commit"]
                        or (record.get("project_blob") or declarations.get("project_blob")) != row["project_blob"]
                        or (record.get("module_oid") or (declarations.get("module") or {}).get("blob")) != row["module_oid"]):
                    continue
            if label["method"] == "reviewed_package_purpose_1377_discovery":
                label = reviewed_current_readme(record, label) or label
            pair = label["category"], label["subcategory"]
            source = label["source"], label["revision"]
            description = record.get("description_evidence") or {}
            checked_docs = label["method"] in {"reviewed_package_documentation", "reviewed_package_module_description"} and (
                label["method"] == description.get("method") and
                source == (description.get("source"), description.get("blob")))
            if pair not in pairs and (source == (readme.get("source"), readme.get("oid")) or checked_docs):
                record.setdefault("labels", []).append(label)
                pairs.add(pair)
