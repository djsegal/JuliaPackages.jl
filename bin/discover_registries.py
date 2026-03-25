"""Record bounded public registry leads from exact cached package READMEs."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from urllib.error import URLError
from urllib.request import build_opener, ProxyHandler
from uuid import UUID
import subprocess
import tomllib

from registry_census import git_blob

GITHUB = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?=[\s\"'`),;]|$)")
CONTEXT = re.compile(r"(?:\bRegistry\s*\.\s*(?:add|RegistrySpec)\s*\(|\bregistry\s+add\b)", re.I)
DAY = 86400
REVIEWED_LEADS = Path(__file__).resolve().parents[1] / "docs/evidence/1377w/pending-registry-manifests.json"


def github_coordinate(repository):
    return not {".", ".."}.intersection(repository.split("/"))


def project_readme(row):
    forge = row.get("forge") or {}
    if row.get("status") != "verified" or forge.get("isPrivate") is not False:
        return None
    origin = (row.get("repository") or "").rstrip("/").removesuffix(".git")
    if (not GITHUB.fullmatch(origin) or not github_coordinate(origin.removeprefix("https://github.com/")) or
            (forge.get("url") or "").rstrip("/").removesuffix(".git").lower() != origin.lower()):
        return None
    revision = ((forge.get("defaultBranchRef") or {}).get("target") or {}).get("oid")
    if not all(re.fullmatch(r"[a-f0-9]{40}", value or "") for value in (revision, row.get("module_oid"))):
        return None
    project = row.get("project") or {}
    if (project.get("name"), project.get("uuid")) != (row.get("name"), row.get("uuid")):
        return None
    subdir = row.get("subdir") or ""
    if subdir and any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part in {".", ".."} for part in subdir.split("/")):
        return None
    raw = forge.get("readme") or {}
    prefix = subdir + "/" if subdir else ""
    return {**raw, "status": "observed", "source": f"{origin}/blob/{revision}/{prefix}README.md",
            "package_uuid": row["uuid"], "package": row["name"]}


def scan_readmes(raw, cursor, seen, *, limit=200, projects=False):
    paths = sorted(raw.glob("*.json"))
    batch = [path for path in paths if path.name > cursor][:limit] or paths[:limit]
    found = {}
    for path in batch:
        if path.stat().st_size > 512_000:
            continue
        row = json.loads(path.read_text())
        if projects:
            row = project_readme(row)
            if not row:
                continue
        text, source, blob = (row.get(key) for key in ("text", "source", "oid"))
        if row.get("status") != "observed" or not isinstance(text, str) or not text or not source or git_blob(text.encode()) != blob:
            continue
        lines = text.splitlines()
        for line, text_line in enumerate(lines, start=1):
            if not CONTEXT.search(text_line):
                continue
            if text_line.rstrip().endswith("(") or ("url" in text_line and "https://" not in text_line):
                text_line += " " + " ".join(lines[line:line + 2])
            for match in GITHUB.finditer(text_line):
                repository = match[1].removesuffix(".git")
                key = repository.lower()
                if key not in seen and github_coordinate(repository):
                    provenance = {name: row[name] for name in ("package_uuid", "package") if name in row}
                    source_key = "documentation" if row.get("source_kind") == "official_documentation" else "readme"
                    found.setdefault(key, {**provenance, "repository": repository, source_key: source, "blob": blob, "line": line})
    return (batch[-1].name if batch else ""), found


def update_registry_leads(root, known, probe, *, active_uuids=()):
    path = root / "maintenance/registry-leads.json"
    state = json.loads(path.read_text()) if path.is_file() else {}
    leads = {key: value for key, value in state.get("leads", {}).items() if key not in known}
    for row in json.loads(REVIEWED_LEADS.read_text()):
        repository = row["repository"].removeprefix("https://github.com/")
        key = repository.lower()
        discovery = row.get("discovery")
        if key not in known and discovery:
            leads.setdefault(key, {"repository": repository, "readme": discovery["readme_source"],
                                   "blob": discovery["readme_blob"], "line": discovery["marker_line"],
                                   "status": "manifest_verified_pending_archive_review",
                                   "uuid": row["uuid"], "source": row["source"],
                                   "manifest_blob": row["git_blob"], "packages": row["manifest_package_entries"]})
    cursor, found = scan_readmes(root / "raw/github-readmes", state.get("cursor", ""), known | leads.keys())
    leads.update(found)
    project_cursors = {}
    for folder in ("github-projects", "github-code-projects"):
        project_cursors[folder], project_leads = scan_readmes(
            root / "raw" / folder, state.get("project_cursors", {}).get(folder, ""), known | leads.keys(),
            limit=100, projects=True)
        found.update(project_leads)
        leads.update(project_leads)
    documentation_cursor, documentation_leads = scan_readmes(
        root / "raw/registry-documentation", state.get("documentation_cursor", ""), known | leads.keys(), limit=40)
    found.update(documentation_leads)
    leads.update(documentation_leads)
    for row in leads.values():
        if row.get("uuid") in active_uuids:
            row["status"] = "active_registry_identity_observed"
    now = datetime.now(timezone.utc).timestamp()
    due = sorted((key for key, row in leads.items()
                  if row.get("uuid") not in active_uuids and row.get("retry_at", 0) <= now),
                 key=lambda key: (leads[key].get("retry_at", 0), key))
    opener = build_opener(ProxyHandler({}))
    for key in due[:2]:
        row = leads[key]
        repository = row["repository"]
        try:
            head = probe(repository)["commit"]
            url = f"https://raw.githubusercontent.com/{repository}/{head}/Registry.toml"
            with opener.open(url, timeout=12) as result:
                if result.url != url:
                    raise ValueError("Registry manifest redirect")
                data = result.read(2_000_001)
            if len(data) > 2_000_000:
                raise ValueError("Registry manifest exceeds byte limit")
            manifest = tomllib.loads(data.decode())
            uuid = str(UUID(manifest["uuid"]))
            if not isinstance(manifest.get("packages"), dict) or not manifest["packages"]:
                raise ValueError("Expected registered packages")
            row.update(status="manifest_verified_pending_archive_review", uuid=uuid, source=url,
                       manifest_blob=git_blob(data), packages=len(manifest["packages"]))
            if uuid in active_uuids:
                row["status"] = "active_registry_identity_observed"
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, URLError) as error:
            status = f"http_{error.code}" if hasattr(error, "code") else type(error).__name__
            row.setdefault("status", "manifest_unverified")
            row["last_error"] = status
        else:
            row.pop("last_error", None)
        row.update(checked_at=now, retry_at=now + DAY)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps({"cursor": cursor, "project_cursors": project_cursors,
                                  "documentation_cursor": documentation_cursor,
                                  "leads": leads, "found": len(found), "probed": min(2, len(due)),
                                  "observed_at": datetime.now(timezone.utc).isoformat()}, sort_keys=True) + "\n")
    partial.replace(path)
