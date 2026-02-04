"""Read reviewed catalog input from the checksummed Sandia stage."""

from collections import defaultdict
from hashlib import file_digest
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import quote

MANIFEST = Path(__file__).resolve().parents[1] / "docs/evidence/1377x/staged-inputs.json"
RELEASE_MANIFEST = MANIFEST.parents[1] / "1377z/staged-inputs.json"
DISCOVERY_MANIFEST = MANIFEST.parents[1] / "1377za/staged-inputs.json"
SCOPE_MANIFEST = MANIFEST.parents[1] / "1377zb/staged-inputs.json"
ARCHIVE_MANIFEST = MANIFEST.parents[1] / "1377zc/staged-inputs.json"
EDITORIAL_MANIFESTS = [MANIFEST.parents[1] / f"{lane}/staged-inputs.json" for lane in ("1377zd", "1377ze", "1377zf")]
RELEASE_GROUPS = ("licenses", "release_purpose")
DISCOVERY_GROUPS = ("release_descriptions", "legacy_binary", "local_topics")
SCOPE_GROUPS = ("scope_reviews", "release_topics", "release_summaries")
HEX40 = re.compile(r"[a-f0-9]{40}")
GITHUB = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def staged_paths(root, group):
    manifest = (SCOPE_MANIFEST if group in SCOPE_GROUPS else DISCOVERY_MANIFEST if group in DISCOVERY_GROUPS
                else RELEASE_MANIFEST if group in RELEASE_GROUPS else MANIFEST)
    entries = json.loads(manifest.read_text())[group]
    if group in ("release_topics", "release_summaries") and ARCHIVE_MANIFEST.is_file():
        entries.update(json.loads(ARCHIVE_MANIFEST.read_text())[group])
    for editorial in EDITORIAL_MANIFESTS:
        if editorial.is_file():
            entries.update(json.loads(editorial.read_text()).get(group, {}))
    return {root / "maintenance" / name: checksum for name, checksum in entries.items()}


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
            pair = label["category"], label["subcategory"]
            if pair not in pairs and (label["source"], label["revision"]) == (readme.get("source"), readme.get("oid")):
                record.setdefault("labels", []).append(label)
                pairs.add(pair)
