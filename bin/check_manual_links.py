#!/usr/bin/env python3
"""Measure public manual availability and identity against a pinned catalog."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
import gzip
from hashlib import file_digest, sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

from storage_guard import STOP_AT


LINK = re.compile(r"https://[A-Za-z0-9.-]+\.github\.io/[A-Za-z0-9_.%~/-]+", re.I)
HINT = re.compile(r"\b(documentation|docs?|manual|user guide|tutorial|stable|dev)\b", re.I)
ORIGIN = re.compile(r"https://github\.com/([a-z0-9-]+)/([a-z0-9_.-]+)")
CHANNEL = re.compile(r"stable|latest|dev|master|main|v?\d+\.\d+(?:\.\d+)?")
LEDGER = Path("maintenance/manual-validation.jsonl")


def in_scope(url, host, project):
    parsed = urlsplit(url)
    path = unquote(parsed.path).strip("/").lower()
    parts = path.split("/") if path else []
    return (parsed.scheme == "https" and parsed.netloc.lower() == host
            and not parsed.query and not parsed.fragment
            and (project is None or bool(parts) and parts[0] == project)
            and all(re.fullmatch(r"[a-z0-9_.~-]+", part) and part not in {".", ".."} for part in parts))


def manual_scope(row):
    endpoint = urlsplit(row["url"])
    host = endpoint.hostname
    if row.get("publication_scope") == "observed_upstream_manual" and row.get("response_sha256"):
        # A reviewed project subdomain is dedicated. Shared providers need a project path.
        if host and re.fullmatch(r"[a-z0-9-]+\.readthedocs\.io", host):
            return host, None
        if host == "docs.sciml.ai" or (host and re.fullmatch(r"[a-z0-9-]+\.gitlab\.io", host)):
            project = unquote(endpoint.path).strip("/").lower().split("/")[0]
            if project:
                return host, project
    origin = ORIGIN.fullmatch(row["repository"].lower().rstrip("/").removesuffix(".git"))
    if not origin:
        raise ValueError("outside_package_scope")
    owner, project = origin.groups()
    return owner + ".github.io", project


class ScopedRedirect(HTTPRedirectHandler):
    def __init__(self, host, project):
        self.host = host
        self.project = project

    def redirect_request(self, req, fp, code, msg, headers, new_url):
        if not in_scope(new_url, self.host, self.project):
            raise ValueError(f"redirect_outside_package_scope: {code} {new_url}")
        return super().redirect_request(req, fp, code, msg, headers, new_url)


class Title(HTMLParser):
    def __init__(self, payload):
        super().__init__()
        self.in_title = False
        self.fragments = []
        self.feed(payload.decode("utf-8", errors="replace"))

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.fragments.append(data)


def candidates(row, readmes):
    from compose_catalog import project_location

    if row.get("stdlib") or (row.get("source_authority") or {}).get("status") == "unresolved":
        return
    repository, subdir = project_location(row)
    origin = ORIGIN.fullmatch(repository)
    if subdir or not origin:
        return
    owner, project = origin.groups()
    host = owner + ".github.io"
    readme = row.get("readme") or {}
    source, blob = readme.get("source", ""), readme.get("oid")
    if not re.fullmatch(re.escape(repository) + r"/blob/[a-f0-9]{40}/readme\.md", source.lower()):
        return
    for number, line in enumerate(readmes.get(blob, "").splitlines()[:180], 1):
        for url in LINK.findall(line) if HINT.search(line) else ():
            if not in_scope(url, host, project):
                continue
            path = unquote(urlsplit(url).path).lower().strip("/").split("/")
            channel = path[1] if len(path) > 1 else "root"
            if channel == "root" or CHANNEL.fullmatch(channel):
                yield dict(uuid=row["uuid"], name=row["name"], repository=repository, subdir=None,
                           source=source, revision=blob, attribution_line=number, url=url, channel=channel)


def check(row):
    result = {"observed_at": datetime.now(timezone.utc).isoformat()}
    try:
        host, project = manual_scope(row)
        if not in_scope(row["url"], host, project):
            raise ValueError("outside_package_scope")
        opener = build_opener(ProxyHandler({}), ScopedRedirect(host, project))
        deadline = monotonic() + 15
        with opener.open(Request(row["url"], headers={"User-Agent": "JuliaPackages public manual check"}), timeout=8) as response:
            result.update(http_status=response.status, resolved_url=response.url)
            if response.headers.get_content_type() != "text/html":
                return {**result, "status": "unexpected_content_type"}
            payload = bytearray()
            while monotonic() < deadline and len(payload) <= 260_000:
                part = response.read1(min(16_384, 260_001 - len(payload)))
                if not part:
                    break
                payload.extend(part)
            else:
                return {**result, "status": "response_size_or_time_limit"}
        title = " ".join(" ".join(Title(payload).fragments).split())
        named = re.search(rf"(?<![A-Za-z0-9]){re.escape(row['name'])}(?![A-Za-z0-9])", title, re.I)
        broken = re.search(r"page not found|404|access denied|domain is parked", title, re.I)
        status = "identity_observed" if named and not broken else "needs_identity_review"
        return {**result, "status": status, "title": title, "response_sha256": sha256(payload).hexdigest(),
                "response_bytes": len(payload)}
    except HTTPError as error:
        return {**result, "status": f"http_{error.code}", "http_status": error.code,
                "retry_after": error.headers.get("Retry-After")}
    except ValueError as error:
        return {**result, "status": "redirect_requires_review", "detail": str(error)}
    except (OSError, URLError) as error:
        return {**result, "status": "unavailable", "detail": str(error)}


def observed_manuals(root):
    """Keep the last confirmed entry point at each exact README and URL."""
    entries = {}
    path = root / LEDGER
    if not path.is_file():
        return entries
    with path.open() as stream:
        for line in stream:
            if not line.endswith("\n"):
                break  # The validator may be appending its next receipt.
            row = json.loads(line)
            if row["status"] != "identity_observed" or row.get("http_status") != 200:
                continue
            if not (re.fullmatch(r"[a-f0-9]{64}", row.get("response_sha256", "")) and
                    0 < row.get("response_bytes", 0) <= 260_000 and row.get("title") and
                    row.get("observed_at") and row.get("attribution_line", 0) > 0):
                continue
            original, resolved = row["url"], row["resolved_url"]
            try:
                host, project = manual_scope(row)
                if not all(in_scope(url, host, project) for url in (original, resolved)):
                    continue
            except ValueError:
                continue
            parts = unquote(urlsplit(resolved).path).lower().strip("/").split("/")
            if project is not None:
                parts = parts[1:]
            channel = parts.pop(0) if parts and CHANNEL.fullmatch(parts[0]) else "root"
            if parts not in ([], [""], ["index.html"]):
                continue
            key = row["uuid"], row["source"], row["revision"]
            entries.setdefault(key, {})[original.lower()] = {
                **{field: row[field] for field in ("name", "repository", "subdir", "source", "revision",
                    "attribution_line", "observed_at", "title", "response_sha256", "response_bytes", "catalog_snapshot")},
                "status": row["status"], "url": resolved, "channel": channel, "role": "manual",
                "original_readme_link": original, "publication_scope": "observed_upstream_manual",
                "version_context": f"{channel} documentation channel", "deployed_release": None,
            }
    return {key: sorted(choices.values(), key=lambda row: (
        {"stable": 0, "root": 1, "latest": 2}.get(row["channel"], 3), row["url"], row["observed_at"]))[0]
            for key, choices in entries.items()}


def run(root, limit):
    from label_queue import evidence_index

    maintenance = root / "maintenance"
    if shutil.disk_usage(root).free < STOP_AT:
        return
    with (maintenance / "manual-validation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        revision = (root / "catalog.sha256").read_text().split()[0]
        if not re.fullmatch(r"[a-f0-9]{64}", revision):
            raise ValueError("Invalid catalog checksum")
        archive = root / "snapshots" / revision / "catalog.jsonl.gz"
        with archive.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != revision:
                raise ValueError("Catalog snapshot checksum differs")
        readmes, _ = evidence_index(root / "raw")
        ledger = root / LEDGER
        prior = {}
        host_retries = {}
        if ledger.is_file():
            with ledger.open() as stream:
                for row in map(json.loads, stream):
                    prior[row["uuid"], row["revision"], row["url"].lower()] = row
                    if row["status"] in {"http_429", "http_503"}:
                        host = urlsplit(row["url"]).hostname
                        host_retries[host] = max(host_retries.get(host, 0), row["next_check"])
        now = time()
        queue = {}
        with gzip.open(archive, "rt") as source:
            for package in map(json.loads, source):
                manuals = {row["url"].rstrip("/"): row for row in package.get("documentation_evidence", [])
                           if row["role"] == "manual"}
                reviewed = (dict(row, uuid=package["uuid"], channel=row.get("channel", row["version_context"])) for row in manuals.values()
                            if row.get("publication_scope") == "observed_upstream_manual" and row.get("response_sha256"))
                for candidate in (*reviewed, *candidates(package, readmes)):
                    published = manuals.get(candidate["url"].rstrip("/"))
                    if published and datetime.fromisoformat(published["observed_at"]).timestamp() + 30 * 86400 > now:
                        continue
                    key = candidate["uuid"], candidate["revision"], candidate["url"].lower()
                    observation = prior.get(key, {})
                    if observation.get("next_check", 0) <= now:
                        score = (observation.get("next_check", 0),
                                 -(package.get("downloads") or {}).get("successful_user_requests", 0),
                                 candidate["channel"] != "stable", key)
                        queue.setdefault(key, (score, candidate))
        seen = set()
        outcomes = Counter()
        with ledger.open("a") as out:
            for _, row in sorted(queue.values()):
                host = urlsplit(row["url"]).hostname
                if row["uuid"] in seen or time() < host_retries.get(host, 0):
                    continue
                seen.add(row["uuid"])
                outcome = check(row)
                status = outcome["status"]
                outcomes[status] += 1
                days = 1 if status in {"unavailable", "http_429", "http_503"} else 30
                retry_after = outcome.get("retry_after") or ""
                delay = int(retry_after) if retry_after.isdecimal() and len(retry_after) <= 9 else 0
                next_check = time() + max(days * 86400, delay)
                out.write(json.dumps({**row, **outcome, "catalog_snapshot": revision, "next_check": next_check}) + "\n")
                out.flush()
                if status in {"http_429", "http_503"}:
                    host_retries[host] = next_check
                if len(seen) == limit:
                    break
                sleep(0.65)
        print(json.dumps({"catalog_snapshot": revision, "due_links": len(queue), "outcomes": outcomes}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--limit", default=24, type=int, choices=range(1, 49), metavar="1-48")
    args = parser.parse_args()
    run(args.root, args.limit)
