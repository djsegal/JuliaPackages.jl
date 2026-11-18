#!/usr/bin/env python3
"""Verify bounded cached public forge leads at one immutable commit."""
import argparse
from base64 import b64decode
from collections import Counter
from email.utils import parsedate_to_datetime
from hashlib import sha1, sha256
import json
from pathlib import Path
import re
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
from uuid import UUID

from confirm_project_sources import confirm
from discover_links import exact_forge_root, forge_url

HOSTS = {"gitlab": "gitlab.com", "codeberg": "codeberg.org"}
RECHECK = 7 * 86400


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


OPENER = build_opener(ProxyHandler({}), NoRedirect())


def save(path, payload):
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(payload, sort_keys=True) + "\n")
    partial.replace(path)


def retry_at(error, now):
    delay = error.headers.get("Retry-After", "")
    try:
        retry = now + int(delay) if delay.isdecimal() else parsedate_to_datetime(delay).timestamp()
    except (ValueError, OverflowError):
        retry = 0
    reset = error.headers.get("RateLimit-Reset", "")
    window = max(retry, int(reset) if reset.isdecimal() else 0)
    return max(now + 2, window or now + 1800)


def request_json(url, limit=1_000_000):
    time.sleep(2)
    with OPENER.open(Request(url, headers={"User-Agent": "JuliaPackages catalog discovery"}), timeout=15) as result:
        body = result.read(limit + 1)
        if len(body) > limit:
            raise ValueError("response_size_limit")
        return json.loads(body), result.headers


def conditional_page(url, path, limit=4_000_000):
    """Revalidate only a retained payload from the same URL."""
    metadata = path.with_suffix(".http")
    previous = json.loads(metadata.read_text()) if path.is_file() and metadata.is_file() else {}
    headers = {"User-Agent": "JuliaPackages catalog discovery"}
    retained = path.read_bytes() if previous.get("url") == url else None
    if retained is not None and sha256(retained).hexdigest() == previous.get("payload_sha256"):
        for validator, condition in (("ETag", "If-None-Match"), ("Last-Modified", "If-Modified-Since")):
            if value := previous["headers"].get(validator):
                headers[condition] = value
    time.sleep(2)
    try:
        with OPENER.open(Request(url, headers=headers), timeout=20) as response:
            body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError("response_size_limit")
            return json.loads(body), {key: response.headers[key] for key in ("ETag", "Last-Modified", "Link")
                                      if response.headers.get(key)}
    except HTTPError as error:
        if error.code != 304 or len(headers) == 1:
            raise
        return json.loads(retained), previous["headers"]


def save_page(path, payload, url, headers):
    save(path, payload)
    save(path.with_suffix(".http"), {"url": url, "headers": headers,
                                    "payload_sha256": sha256(path.read_bytes()).hexdigest()})


GITLAB_PROJECTS = "https://gitlab.com/api/v4/projects"
LANGUAGE_QUERY = {"visibility": "public", "with_programming_language": "Julia",
                  "pagination": "keyset", "order_by": "id", "sort": "asc", "per_page": "50"}


def next_cursor(url, last_id):
    parts = urlsplit(url)
    query = parse_qs(parts.query, strict_parsing=True)
    expected = {key: [value] for key, value in LANGUAGE_QUERY.items()}
    server_defaults = {"imported", "include_hidden", "membership", "owned", "repository_checksum_failed",
                       "simple", "starred", "statistics", "wiki_checksum_failed", "with_custom_attributes",
                       "with_issues_enabled", "with_merge_requests_enabled"}
    for key in server_defaults:
        if query.get(key) == ["false"]:
            query.pop(key)
    if query.get("page") == ["1"]:
        query.pop("page")
    if url.split("?", 1)[0] != GITLAB_PROJECTS or parts.fragment or query != {**expected, "id_after": [str(last_id)]}:
        raise ValueError("GitLab keyset cursor changed query or did not match the final project ID")
    return last_id


def gitlab_language(discovery, pages=2):
    state_path = discovery / "gitlab.language-state"
    transport_retry = discovery / "gitlab.language-retry"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    now = time.time()
    for path in (discovery / "gitlab.retry", discovery / "gitlab.verify-retry", transport_retry):
        if path.exists() and float(path.read_text()) > now:
            return {"status": "backoff", "retry_at": float(path.read_text()), **state}
    after = state.get("after", 0)
    if state.get("caught_up_at") and now - state.get("scan_started_at", 0) >= RECHECK:
        after = 0
    start = state.get("scan_started_at", now) if after else now
    next_link = state.get("next_url") if after else None
    if next_link:
        next_cursor(next_link, after)
    for _ in range(pages):
        cursor = {"id_after": after} if after else {}
        try:
            url = next_link or GITLAB_PROJECTS + "?" + urlencode({**LANGUAGE_QUERY, **cursor})
            page = discovery / f"gitlab-cursor-{after}.cache"
            rows, headers = conditional_page(url, page)
        except HTTPError as error:
            if error.code == 429:
                retry = retry_at(error, time.time())
                save(discovery / "gitlab.retry", retry)
                return {"status": "http_429", "retry_at": retry, **state}
            raise
        except (URLError, TimeoutError) as error:
            retry = time.time() + 1800
            save(transport_retry, retry)
            return {"status": "transport_retry", "error": type(error).__name__, "retry_at": retry, **state}
        ids = [row["id"] for row in rows]
        if any(type(value) is not int or value <= after for value in ids) or ids != sorted(set(ids)):
            raise ValueError("Non-increasing GitLab language page")
        links = re.findall(r'<([^>]+)>;\s*rel="next"', headers.get("Link", ""))
        if len(links) > 1 or links and not ids:
            raise ValueError("Invalid next link on GitLab language page")
        if links:
            next_cursor(links[0], ids[-1])
        elif len(ids) >= int(LANGUAGE_QUERY["per_page"]):
            raise ValueError("Full GitLab language page without a verified next cursor")
        if ids:
            save(discovery / f"gitlab-language-{ids[0]}-{ids[-1]}.json", rows)
            after = ids[-1]
        save_page(page, rows, url, headers)
        next_link = links[0] if links else None
        state = {"after": after, "scan_started_at": start, "last_success_at": time.time(),
                 "caught_up_at": None if links else time.time(),
                 "next_url": next_link}
        save(state_path, state)
        if not links:
            break
    return {"status": "caught_up" if state["caught_up_at"] else "page_budget", **state}



def archive_origins(discovery):
    """Refresh one language-filtered page per host daily. Each URL remains a lead."""
    discovery.mkdir(parents=True, exist_ok=True)
    now = time.time()
    retry = discovery / "swh-origins.retry"
    if retry.is_file() and float(retry.read_text()) > now:
        return
    for forge, host in HOSTS.items():
        path = discovery / f"swh-origins-{forge}.json"
        if path.is_file() and now - path.stat().st_mtime < 86400:
            continue
        query = f'origin : "{host}" and language in [Julia] and visited = true and visit_type = [git] and limit = 30'
        endpoint = "https://archive.softwareheritage.org/api/1/origin/search/"
        try:
            rows, headers = request_json(endpoint + quote(query, safe="") + "/?use_ql=true", 384_000)
            if not isinstance(rows, list) or len(rows) > 30:
                raise ValueError("archive_page_limit")
            leads = {}
            counts = Counter(raw_rows=len(rows))
            for row in rows:
                url = row["url"]
                origin = exact_forge_root(url)
                if (not origin or urlsplit(origin).hostname != host or row.get("has_visits") is not True
                        or not re.fullmatch(r"[a-f0-9]{40}", row.get("snapshot_id") or "")):
                    counts["different_host_or_unverified_origin"] += 1
                    continue
                leads[origin] = {key: row.get(key) for key in ("url", "snapshot_id", "last_visit_date")}
            counts["distinct_origins"] = len(leads)
            save(path, {"counts": counts, "leads": leads, "provider_total": headers.get("X-Total-Count"),
                        "provider_has_next_page": bool(headers.get("Link")), "observed_at": now})
        except (HTTPError, URLError, TimeoutError, ValueError, TypeError, KeyError) as error:
            status = getattr(error, "code", type(error).__name__)
            delay = (retry_at(error, now) if status == 429 else now + (86400 if status in {401, 403} else 1800))
            save(retry, delay)
            save(discovery / "swh-origins-failure.json", {"status": status, "retry_at": delay, "observed_at": now})
            break

def candidate_rows(forge, discovery):
    host = HOSTS[forge]
    candidates = {}
    for path in sorted(discovery.glob(f"{forge}-*.json"), key=lambda path: path.stat().st_mtime_ns):
        payload = json.loads(path.read_text())
        rows = payload if forge == "gitlab" else payload["data"]
        for row in rows:
            origin = forge_url(row.get("web_url") or row["html_url"])
            if origin and urlsplit(origin).hostname == host:
                candidates[origin] = {**row, "observed_via": path.stem}
    links = discovery / "linked-repositories.json"
    if links.is_file():
        for origin, sources in json.loads(links.read_text()).items():
            if forge_url(origin) == origin and urlsplit(origin).hostname == host:
                candidates.setdefault(origin, {})["linked_sources"] = sources
    archive = discovery / f"swh-origins-{forge}.json"
    if archive.is_file():
        for origin, observation in json.loads(archive.read_text())["leads"].items():
            if exact_forge_root(origin) == origin and urlsplit(origin).hostname == host:
                candidates.setdefault(origin, {"archive_origin_lead": observation})
    return candidates


def gitlab_pinned_blobs(slug, revision, paths):
    query = '{project(fullPath:%s){repository{blobs(paths:%s,ref:%s){nodes{path oid size rawBlob permalinkPath}}}}}' % (
        json.dumps(slug), json.dumps(paths), json.dumps(revision))
    payload, _ = request_json("https://gitlab.com/api/graphql?" + urlencode({"query": query}))
    if payload.get("errors"):
        raise ValueError("graphql_errors")
    nodes = payload["data"]["project"]["repository"]["blobs"]["nodes"]
    if sorted(row["path"] for row in nodes) != sorted(paths):
        raise ValueError("graphql_missing_blobs")
    blobs = {}
    for row in nodes:
        path = row["path"]
        body = row["rawBlob"].encode()
        oid = sha1(f"blob {len(body)}\0".encode() + body).hexdigest()
        if (not 0 < len(body) == int(row["size"]) <= 500_000 or oid != row["oid"]
                or row["permalinkPath"] != f"/{slug}/-/blob/{revision}/{path}"):
            raise ValueError("graphql_blob_proof_mismatch")
        blobs[path] = oid, body
    return blobs


def repository_endpoint(forge, repository):
    slug = urlsplit(repository).path[1:]
    if forge == "gitlab":
        return f"https://gitlab.com/api/v4/projects/{quote(slug, safe='')}/repository"
    return f"https://codeberg.org/api/v1/repos/{quote(slug, safe='/')}"


def publisher_head(forge, endpoint):
    if forge == "gitlab":
        head, _ = request_json(endpoint + "/commits/HEAD")
        revision = head["id"]
    else:
        heads, _ = request_json(endpoint + "/commits?limit=1")
        revision = heads[0]["sha"]
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("invalid_commit")
    return revision


def public_project(forge, repository, endpoint):
    project_url = endpoint.removesuffix("/repository") if forge == "gitlab" else endpoint
    remote, _ = request_json(project_url)
    if forge_url(remote.get("web_url") or remote["html_url"]) == repository and (
        remote.get("visibility") == "public" if forge == "gitlab" else remote.get("private") is False
    ):
        return remote


def build_record(forge, repository, remote, known_paths=None, *, revision=None):
    slug = urlsplit(repository).path[1:]
    endpoint = repository_endpoint(forge, repository)
    archive = remote.get("archive_origin_lead")
    if archive:
        remote = public_project(forge, repository, endpoint)
        if not remote:
            return {"candidate": repository, "status": "archive_origin_not_public"}
    revision = revision or publisher_head(forge, endpoint)
    result = {"candidate": repository, "revision": revision}
    project_paths = ("JuliaProject.toml", "Project.toml")
    pinned_blobs = {}
    if forge == "gitlab" and known_paths:
        if known_paths["revision"] == revision and known_paths["path"] in project_paths:
            path = known_paths["path"]
            try:
                pinned_blobs = gitlab_pinned_blobs(slug, revision, [path, known_paths["module"]["path"]])
            except HTTPError as error:
                if error.code in {401, 403, 429}:
                    raise
                result["graphql"] = f"http_{error.code}_rest_fallback"
            except (URLError, OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                result["graphql"] = f"{type(error).__name__}_rest_fallback"
            else:
                project_paths = (path,)
                result["graphql"] = "verified_pinned_blobs"
        else:
            result["graphql"] = "pinned_paths_unavailable"

    def blob(path):
        if path in pinned_blobs:
            return pinned_blobs[path]
        url = (f"{endpoint}/files/{quote(path, safe='')}?ref={revision}" if forge == "gitlab"
               else f"{endpoint}/contents/{quote(path, safe='/')}?ref={revision}")
        try:
            payload, _ = request_json(url)
        except HTTPError as error:
            if error.code == 404:
                raise FileNotFoundError(path) from error
            raise
        body = b64decode("".join(payload["content"].split()), validate=True)
        oid = sha1(f"blob {len(body)}\0".encode() + body).hexdigest()
        if not 0 < len(body) <= 500_000 or oid != payload["blob_id" if forge == "gitlab" else "sha"]:
            raise ValueError("blob_proof_mismatch")
        if forge == "gitlab" and payload["commit_id"] != revision:
            raise ValueError("commit_proof_mismatch")
        return oid, body

    for path in project_paths:
        try:
            project_blob, body = blob(path)
            break
        except FileNotFoundError:
            continue
    else:
        return dict(result, status="missing_root_project")
    fields = tomllib.loads(body.decode())
    name = fields.get("name")
    raw_uuid = fields.get("uuid")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) or not isinstance(raw_uuid, str):
        workspace = fields.get("workspace")
        members = workspace.get("projects") if isinstance(workspace, dict) else None
        if isinstance(members, list) and members:
            return dict(result, status="workspace_pending", project_path=path, project_blob=project_blob,
                        declared_workspace_members=members[:20])
        return dict(result, status="invalid_package_identity")
    if not UUID(raw_uuid).int or str(UUID(raw_uuid)) != raw_uuid:
        return dict(result, status="invalid_package_identity")
    record = dict(result, uuid=fields["uuid"], name=name, repository=repository, subdir=None)
    status, proof = confirm(record, revision, "", path, project_blob, body, blob, "verified_pinned_forge_blobs")
    if not proof:
        return dict(result, status=status)
    if archive:
        record["archive_origin_lead"] = archive
    return dict(record, status="verified", project=fields, registrations=[], project_declarations=proof,
                module_oid=proof["module"]["blob"], discovery_sources=remote.get("linked_sources", []),
                forge={"url": repository, "nameWithOwner": slug, "description": remote.get("description"),
                       "isPrivate": False, "isArchived": remote.get("archived"), "createdAt": remote.get("created_at"),
                       "updatedAt": remote.get("last_activity_at", remote.get("updated_at")),
                       "defaultBranchRef": {"target": {"oid": revision}}})


def recheck_publishers(forge, discovery, cache, catalog_candidates, now, limit=2):
    ledger = discovery / f"{forge}.publisher-checks.json"
    previous = json.loads(ledger.read_text()) if ledger.is_file() else {}
    due = []
    for package in catalog_candidates:
        origin = package["repository"]
        target = cache / f'{sha256(origin.encode()).hexdigest()}.json'
        if not target.is_file():
            continue
        stored = json.loads(target.read_text())
        if (stored.get("status"), stored.get("uuid"), stored.get("name"), stored.get("revision")) != (
                "verified", package["uuid"], package["name"], package["project_declarations"]["revision"]):
            continue
        checked = max(previous.get(origin, {}).get("checked", 0), target.stat().st_mtime)
        if now - checked >= 86400:
            due.append((checked, origin, target, stored))
    if not due:
        return {}, 0

    counts = Counter()
    retry = 0
    for _, origin, target, stored in sorted(due, key=lambda item: item[:2])[:limit]:
        endpoint = repository_endpoint(forge, origin)
        try:
            revision = publisher_head(forge, endpoint)
            status = "unchanged"
            if revision != stored["revision"]:
                remote = public_project(forge, origin, endpoint)
                status = "origin_unavailable"
                if remote:
                    remote["linked_sources"] = stored.get("discovery_sources", [])
                    updated = build_record(forge, origin, remote, revision=revision)
                    status = updated["status"]
                    if status == "verified":
                        if (updated["uuid"], updated["name"]) == (stored["uuid"], stored["name"]):
                            updated["publisher_head_rechecked"] = True
                            save(target, updated)
                            status = "updated"
                        else:
                            status = "identity_changed"
        except HTTPError as error:
            status = f"http_{error.code}"
            if error.code == 429:
                retry = retry_at(error, time.time())
            elif error.code in {401, 403}:
                retry = time.time() + 86400
        except (URLError, OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
            status = type(error).__name__
        previous[origin] = {"status": status, "checked": time.time()}
        counts[status] += 1
        if retry:
            break
    save(ledger, previous)
    return dict(counts), retry


def run(forge, discovery, cache, catalog, limit):
    cache.mkdir(parents=True, exist_ok=True)
    state_path = discovery / f"{forge}.verify-retry"
    now = time.time()
    retry = float(state_path.read_text()) if state_path.exists() else 0
    known_origins, known_uuids = set(), set()
    recheck = []
    with catalog.open() as stream:
        for record in map(json.loads, stream):
            known_uuids.add(record["uuid"])
            if repository := record.get("repository"):
                if not record.get("subdir"):
                    known_origins.add(repository.rstrip("/").removesuffix(".git").casefold())
                declaration = record.get("project_declarations") or {}
                if (record.get("status") == "verified" and not record.get("registrations") and not record.get("subdir")
                        and not record.get("source_authority") and exact_forge_root(repository) == repository
                        and urlsplit(repository).hostname == HOSTS[forge] and declaration.get("verification") in {
                            "verified_pinned_forge_blobs", "verified_archive_pinned_blobs_at_live_publisher_head"}):
                    recheck.append(record)
    archive_cooldowns = [discovery / f"{forge}.retry", discovery / f"{forge}.language-retry"]
    host_retry = max((float(path.read_text()) for path in archive_cooldowns if path.is_file()), default=0)
    archive_allowed = host_retry <= now
    refreshed = {}
    if archive_allowed and now >= retry:
        refreshed, delay = recheck_publishers(forge, discovery, cache, recheck, now)
        if delay:
            retry = delay
            save(state_path, retry)
    counts = Counter()
    queue = []
    for origin, row in candidate_rows(forge, discovery).items():
        counts["candidate"] += 1
        if row.get("archive_origin_lead"):
            counts["archive_origin_lead"] += 1
            if not archive_allowed:
                counts["archive_origin_backoff"] += 1
                continue
        if origin.casefold() in known_origins or origin.casefold().startswith("https://gitlab.com/unofficialjuliamirror/"):
            counts["duplicate_origin_or_replica"] += 1
            continue
        target = cache / f'{sha256(origin.encode()).hexdigest()}.json'
        if target.is_file():
            last = json.loads(target.read_text())
            counts[last["status"]] += 1
            if last["status"] in {"verified", "duplicate_uuid"} or now - target.stat().st_mtime < RECHECK:
                continue
        queue.append((target.stat().st_mtime if target.exists() else 0, origin, row, target))
    queue.sort(key=lambda item: (item[0], not item[2].get("linked_sources"),
                                 not item[1].lower().endswith(".jl"), item[1].casefold()))
    attempted = 0
    small_names = [entry for entry in queue if entry[2].get("linked_sources") or entry[1].lower().endswith(".jl")]
    other_names = [entry for entry in queue if not entry[2].get("linked_sources") and not entry[1].lower().endswith(".jl")]
    priority = small_names[:limit - limit // 4]
    secondary = other_names[:limit - len(priority)]
    batch = priority + secondary + small_names[len(priority):limit - len(secondary)]
    if archive_allowed and now >= retry:
        archive_attempts = 0
        for _, origin, row, target in batch:
            if row.get("archive_origin_lead"):
                if archive_attempts >= 2:
                    continue
                archive_attempts += 1
                counts["archive_origin_attempts"] += 1
            if time.time() - now >= 120:
                break
            try:
                record = build_record(forge, origin, row)
            except HTTPError as error:
                if error.code == 429:
                    retry = retry_at(error, time.time())
                    save(state_path, retry)
                    counts["http_429"] += 1
                    break
                record = {"candidate": origin, "status": f"http_{error.code}"}
                if error.code in {401, 403}:
                    retry = time.time() + 86400
                    save(state_path, retry)
                    counts[record["status"]] += 1
                    break
            except (URLError, OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
                record = {"candidate": origin, "status": "unavailable", "reason": type(error).__name__}
            if record["status"] == "verified":
                if record["uuid"] in known_uuids:
                    record["status"] = "duplicate_uuid"
                else:
                    known_uuids.add(record["uuid"])
            if row.get("archive_origin_lead"):
                counts["archive_origin_" + record["status"]] += 1
            if target.is_file():
                counts[json.loads(target.read_text())["status"]] -= 1
            counts[record["status"]] += 1
            save(target, record)
            attempted += 1
    counts["pending"] = len(queue) - attempted
    retry = max(retry, host_retry)
    return {"counts": dict(counts), "attempted": attempted, "known_publishers": refreshed,
            "retry_at": retry if retry > now else None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("forge", choices=HOSTS)
    parser.add_argument("discovery", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--limit", type=int, default=8, choices=range(1, 21), metavar="1-20")
    args = parser.parse_args()
    print(json.dumps(run(args.forge, args.discovery, args.cache, args.catalog, args.limit), sort_keys=True))
