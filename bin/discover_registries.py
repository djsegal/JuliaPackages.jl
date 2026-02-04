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
CONTEXT = re.compile(r"(?:Pkg\.Registry\.(?:add|RegistrySpec)|\bregistry\s+add\b)", re.I)
DAY = 86400
REVIEWED_LEADS = Path(__file__).resolve().parents[1] / "docs/evidence/1377w/pending-registry-manifests.json"


def github_coordinate(repository):
    return not {".", ".."}.intersection(repository.split("/"))


def scan_readmes(raw, cursor, seen):
    paths = sorted(raw.glob("*.json"))
    batch = [path for path in paths if path.name > cursor][:200] or paths[:200]
    found = {}
    for path in batch:
        if path.stat().st_size > 512_000:
            continue
        row = json.loads(path.read_text())
        text, source, blob = (row.get(key) for key in ("text", "source", "oid"))
        if row.get("status") != "observed" or not text or not source or git_blob(text.encode()) != blob:
            continue
        for line, text_line in enumerate(text.splitlines(), start=1):
            if not CONTEXT.search(text_line):
                continue
            for match in GITHUB.finditer(text_line):
                repository = match[1].removesuffix(".git")
                key = repository.lower()
                if key not in seen and github_coordinate(repository):
                    found.setdefault(key, {"repository": repository, "readme": source, "blob": blob, "line": line})
    return (batch[-1].name if batch else ""), found


def update_registry_leads(root, known, probe):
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
    now = datetime.now(timezone.utc).timestamp()
    due = sorted((key for key, row in leads.items() if row.get("retry_at", 0) <= now),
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
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, URLError) as error:
            status = f"http_{error.code}" if hasattr(error, "code") else type(error).__name__
            row.setdefault("status", "manifest_unverified")
            row["last_error"] = status
        else:
            row.pop("last_error", None)
        row.update(checked_at=now, retry_at=now + DAY)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps({"cursor": cursor, "leads": leads, "found": len(found), "probed": min(2, len(due)),
                                  "observed_at": datetime.now(timezone.utc).isoformat()}, sort_keys=True) + "\n")
    partial.replace(path)
