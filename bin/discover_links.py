#!/usr/bin/env python3
"""Find public Julia package candidates through SourceHut and publication links."""
import argparse
from datetime import datetime, timezone
from hashlib import sha1, sha256
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import time
import tomllib
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

from discover import cache_json
from github_catalog import github_repo

USER_AGENT = "JuliaPackages catalog discovery"
FORGES = {"github.com", "gitlab.com", "codeberg.org", "bitbucket.org", "git.sr.ht"}
DAY = 86400
PUBLICATION_FRESHNESS = 7 * DAY
DISCOURSE_LIST_FRESHNESS = 23 * 3600
DISCOURSE_POST_FRESHNESS = 30 * DAY
DISCOURSE_BASE = "https://discourse.julialang.org"
DISCOURSE_ROUTE = "/c/package-announcements/60"
DISCOURSE_RECENT_PAGES = 3
DISCOURSE_ARCHIVE_TOPIC_LIMIT = 4



class Links(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.urls = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (url := dict(attrs).get("href")):
            self.urls.append(url)


def fetch(url, limit=8_000_000):
    time.sleep(1)
    with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=30) as response:
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError(f"{urlsplit(url).hostname}: response exceeds discovery limit")
        return body.decode()


def forge_url(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in FORGES or parsed.username or parsed.port:
        return None
    if parsed.hostname == "gitlab.com":
        parts = parsed.path.partition("/-/")[0].strip("/").split("/")
    else:
        parts = parsed.path.strip("/").split("/")[:2]
    if len(parts) < 2:
        return None
    parts[-1] = parts[-1].removesuffix(".git")
    if all(re.fullmatch(r"~?[\w.-]+", part) and part not in {".", ".."} for part in parts):
        return f"https://{parsed.hostname}/{'/'.join(parts)}"


def general_registration_requests(cache, refresh=False):
    api = "https://api.github.com/repos/JuliaRegistries/General/issues"
    query = urlencode({"labels": "new package", "state": "open", "sort": "created",
                       "direction": "desc", "per_page": 20})
    def collect():
        leads = []
        for issue in json.loads(fetch(f"{api}?{query}", limit=350_000)):
            source = issue.get("html_url") or ""
            if not issue.get("pull_request") or not re.fullmatch(r"https://github\.com/JuliaRegistries/General/pull/[0-9]+", source):
                continue
            repository = re.search(r"^\s*(?:[-*]\s*)?repo(?:sitory)?:\s*`?(https://[\w./-]+)",
                                   issue.get("body") or "", re.IGNORECASE | re.MULTILINE)
            if repository and (repo := exact_forge_root(repository[1])):
                leads.append([repo, source])
        return leads

    for repo, source in cache_json(cache / "general-registration-requests.json", collect,
                                   max_age=DISCOURSE_LIST_FRESHNESS if refresh else None):
        yield repo, source


def joss(cache, refresh=False):
    seen = set()
    for page in range(1, 3 if refresh else 101):
        url = f"https://joss.theoj.org/papers/in/Julia.json?page={page}"
        payload = cache_json(cache / f"joss-julia-{page}.json", lambda: json.loads(fetch(url)),
                             max_age=PUBLICATION_FRESHNESS if refresh else None)
        for item in payload:
            doi = item.get("doi") or ""
            if doi in seen:
                continue
            seen.add(doi)
            repo = forge_url(item.get("software_repository") or "")
            if repo and re.fullmatch(r"10\.21105/joss\.\d{5}R?", doi):
                yield repo, f"https://doi.org/{doi}"
        if len(payload) < 10:
            break
    else:
        if not refresh:
            print("JOSS result window exceeded 100 pages.")


def exact_forge_root(url):
    repo = forge_url(url)
    if repo and url.rstrip("/").removesuffix(".git").casefold() == repo.casefold():
        return repo


def juliacon_proceedings(cache, refresh=False):
    for page in range(1, 13):
        url = f"https://proceedings.juliacon.org/papers/published.json?page={page}"
        payload = cache_json(cache / f"jcon-published-{page}.json", lambda: json.loads(fetch(url)),
                             max_age=PUBLICATION_FRESHNESS if refresh else None)
        for item in payload:
            doi = item.get("doi") or ""
            if item.get("published_at") and re.fullmatch(r"10\.21105/jcon\.\d{5}", doi):
                if repo := exact_forge_root(item.get("software_repository") or ""):
                    yield repo, f"https://doi.org/{doi}"
        if len(payload) < 10:
            return
    print("JuliaCon Proceedings result window exceeded 12 pages.")


def juliacon_schedule(cache, refresh=False):
    for event in ("juliacon2024", "juliacon-2025", "juliacon-2026"):
        base = f"https://pretalx.com/{event}/"
        url = base + "schedule/export/schedule.json"
        payload = cache_json(cache / f"{event}-schedule.json", lambda: json.loads(fetch(url)),
                             max_age=PUBLICATION_FRESHNESS if refresh else None)
        for day in payload["schedule"]["conference"]["days"]:
            for room in day["rooms"].values():
                for talk in room:
                    if not (locator := talk.get("url", "")).startswith(base + "talk/"):
                        continue
                    links = [item["url"] for item in talk.get("links", []) if item.get("url")]
                    text = "\n".join(talk.get(field) or "" for field in ("description", "abstract"))
                    links.extend(re.findall(r'https://[^\s<>()\[\]"`]+', text))
                    for link in links:
                        if repo := exact_forge_root(link.rstrip(".,;:")):
                            yield repo, locator


def zenodo(cache, refresh=False):
    query = '(keywords:julia OR keywords:"Julia language") AND resource_type.type:software'
    parameters = {"q": query, "size": 25}
    prefix = "zenodo-julia-newest" if refresh else "zenodo-julia"
    if refresh:
        parameters["sort"] = "newest"
    url = "https://zenodo.org/api/records?" + urlencode(parameters)
    for page in range(1, 3 if refresh else 41):
        payload = cache_json(cache / f"{prefix}-{page}.json", lambda: json.loads(fetch(url)),
                             max_age=PUBLICATION_FRESHNESS if refresh else None)
        for item in payload["hits"]["hits"]:
            metadata = item["metadata"]
            links = Links(metadata.get("description", "")).urls
            links.extend(row["identifier"] for row in metadata.get("related_identifiers", []))
            for url in links:
                try:
                    repo = forge_url(url)
                except ValueError:
                    continue
                if repo:
                    yield repo, f'https://zenodo.org/records/{item["id"]}'
        url = payload["links"].get("next")
        if not url or urlsplit(url).hostname != "zenodo.org":
            break
    else:
        if not refresh:
            print("Zenodo result window is capped at 1,000 software records.")


def sourcehut(cache, refresh=False):
    for index, keyword in enumerate(("Julia", ".jl")):
        url = "https://sr.ht/projects?" + urlencode({"search": keyword})
        seen = set()
        while url and url not in seen and (not refresh or len(seen) < 2):
            seen.add(url)
            key = sha256(url.encode()).hexdigest()[:16]
            html = cache_json(cache / f"sourcehut-{index}-{key}.json", lambda: fetch(url),
                              max_age=PUBLICATION_FRESHNESS if refresh else None)
            next_page = None
            for link in Links(html).urls:
                if re.fullmatch(r"/~[\w.-]+/[\w.-]+/", link):
                    yield "https://git.sr.ht" + link.rstrip("/"), url
                elif link.startswith("/projects?") and ("page=" in link or "cursor=" in link):
                    candidate = urljoin(url, link)
                    if candidate not in seen:
                        next_page = candidate
            url = next_page


def verify_project(repo, sources, base, forge, revision):
    record = {"candidate": repo, "status": "missing_project", "discovery_sources": sorted(sources)}
    for filename in ("JuliaProject.toml", "Project.toml"):
        try:
            text = fetch(f"{base}/{filename}", 200_000)
        except HTTPError as error:
            if error.code == 404:
                continue
            raise
        try:
            project = tomllib.loads(text)
            name, uuid = project["name"], UUID(project["uuid"])
            if not uuid.int or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
                raise ValueError("Invalid Julia package identity")
        except (KeyError, TypeError, ValueError):
            record["status"] = "invalid_project"
            return record
        try:
            module = fetch(f"{base}/src/{quote(name)}.jl", 500_000)
        except HTTPError as error:
            if error.code == 404:
                record["status"] = "missing_module"
                return record
            raise
        if not re.search(rf"\b(?:baremodule|module)\s+{name}\b", module):
            record["status"] = "missing_module"
            return record
        record.update(status="verified", uuid=str(uuid), name=name, project=project,
                      repository=repo, subdir=None, registrations=[], forge=forge,
                      project_source=f"{base}/{filename}",
                      project_sha256=sha256(text.encode()).hexdigest())
        forge["defaultBranchRef"] = {"target": {"oid": revision}}
        project_blob, module_blob = (sha1(f"blob {len(body)}\0".encode() + body).hexdigest()
                                     for body in (text.encode(), module.encode()))
        record["module_oid"] = module_blob
        record["project_declarations"] = {
            **{key: project[key] for key in ("version", "deps", "weakdeps", "extensions", "compat") if key in project},
            "uuid": str(uuid), "name": name, "repository": repo, "subdir": None, "revision": revision,
            "scope": "verified_repository_commit", "verification": "verified_pinned_forge_blobs",
            "path": filename, "source": record["project_source"], "project_blob": project_blob,
            "sha256": record["project_sha256"], "module": {"blob": module_blob, "path": f"src/{name}.jl"},
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
        break
    return record


def verify_bitbucket(repo, sources):
    api = f'https://api.bitbucket.org/2.0/repositories{urlsplit(repo).path}'
    remote = json.loads(fetch(api))
    branch = (remote.get("mainbranch") or {}).get("name")
    if remote.get("is_private") is not False or not branch:
        return {"candidate": repo, "status": "unavailable"}
    ref = json.loads(fetch(f"{api}/refs/branches/{quote(branch, safe='')}"))
    revision = ref["target"]["hash"]
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError(f"{repo}: invalid Bitbucket commit hash")
    forge = {"url": repo, "description": remote.get("description"),
             "nameWithOwner": remote.get("full_name"), "updatedAt": remote.get("updated_on")}
    return verify_project(repo, sources, f"{api}/src/{revision}", forge, revision)


def verify_sourcehut(repo, sources):
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0"}
    head = subprocess.run(["git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
                           "ls-remote", "--exit-code", repo, "HEAD"],
                          env=env, capture_output=True, text=True, timeout=20)
    revision = head.stdout.split("\t", 1)[0].strip()
    if head.returncode or not re.fullmatch(r"[a-f0-9]{40}", revision):
        return {"candidate": repo, "status": "missing_public_head"}
    return verify_project(repo, sources, f"{repo}/blob/{revision}", {"url": repo}, revision)


def discourse_repositories(cache, topic, *, max_age=None):
    url = f"{DISCOURSE_BASE}/t/{topic}"
    posts = cache_json(cache / f"discourse-topic-{topic}.json", lambda: json.loads(fetch(url + ".json")),
                       max_age=max_age)
    for link in Links(posts["post_stream"]["posts"][0]["cooked"]).urls:
        if repo := forge_url(link):
            yield repo, url


def discourse_listing(cache, page, *, max_age=None):
    path = cache / f"discourse-announcement-page-{page}.json"
    url = f"{DISCOURSE_BASE}{DISCOURSE_ROUTE}.json?page={page}"
    return cache_json(path, lambda: json.loads(fetch(url)), max_age=max_age)["topic_list"]


def discourse(cache, refresh=False):
    seen = set()
    remaining = 8
    for page in range(DISCOURSE_RECENT_PAGES if refresh else 1):
        listing = discourse_listing(cache, page, max_age=DISCOURSE_LIST_FRESHNESS if refresh else None)
        for item in listing["topics"]:
            topic = item["id"]
            if not isinstance(topic, int) or item.get("pinned") or topic in seen:
                continue
            seen.add(topic)
            topic_path = cache / f"discourse-topic-{topic}.json"
            if refresh:
                due = not topic_path.is_file() or time.time() - topic_path.stat().st_mtime >= DISCOURSE_POST_FRESHNESS
                if due:
                    if not remaining:
                        continue
                    remaining -= 1
            yield from discourse_repositories(cache, topic, max_age=DISCOURSE_POST_FRESHNESS if refresh else None)
            if not refresh and len(seen) == 8:
                return
        if not listing.get("more_topics_url"):
            break


def discourse_archive(cache, progress):
    cursor = cache / "discourse-announcement-archive.json"
    state = json.loads(cursor.read_text()) if cursor.is_file() else {}
    page = state.get("next_page", DISCOURSE_RECENT_PAGES)
    if type(page) is not int or page < DISCOURSE_RECENT_PAGES:
        raise ValueError("Invalid Discourse archive page")
    listing = discourse_listing(cache, page, max_age=DISCOURSE_LIST_FRESHNESS)
    topics = dict.fromkeys(item["id"] for item in listing["topics"]
                           if type(item.get("id")) is int and item["id"] > 0 and not item.get("pinned"))
    unavailable = state.get("unavailable", {})
    remaining = DISCOURSE_ARCHIVE_TOPIC_LIMIT
    deferred = observed = unavailable_here = 0
    now = time.time()
    unavailable = {topic: until for topic, until in unavailable.items() if until > now}
    for topic in topics:
        if str(topic) in unavailable:
            unavailable_here += 1
            continue
        if not (cache / f"discourse-topic-{topic}.json").is_file():
            if not remaining:
                deferred += 1
                continue
            remaining -= 1
        try:
            yield from discourse_repositories(cache, topic)
        except HTTPError as error:
            if error.code not in {404, 410}:
                raise
            unavailable[str(topic)] = now + DISCOURSE_POST_FRESHNESS
            unavailable_here += 1
        else:
            observed += 1
    passes = state.get("completed_passes", 0)
    next_page = page
    if not deferred:
        if listing.get("more_topics_url"):
            next_page += 1
        else:
            next_page = DISCOURSE_RECENT_PAGES
            passes += 1
    progress.update(page=page, next_page=next_page, attempts=DISCOURSE_ARCHIVE_TOPIC_LIMIT - remaining,
                    observed_topics=observed, unavailable_topics=unavailable_here, deferred_topics=deferred,
                    completed_passes=passes)
    partial = cursor.with_suffix(".partial")
    partial.write_text(json.dumps({"next_page": next_page, "completed_passes": passes, "unavailable": unavailable}, sort_keys=True) + "\n")
    partial.replace(cursor)


def main(root, refresh=False, archive_batches=1):
    cache = root / "raw/discovery"
    cache.mkdir(parents=True, exist_ok=True)
    links = cache / "linked-repositories.json"
    previous = json.loads(links.read_text()) if links.is_file() else {}
    sources = {repo: set(locators) for repo, locators in previous.items()}
    status = {}
    zenodo_clock = "zenodo-julia-newest-1.json" if refresh else "zenodo-julia-1.json"
    source_clocks = {sourcehut: "sourcehut-*-*.json", zenodo: zenodo_clock, joss: "joss-julia-1.json",
                     discourse: "discourse-announcement-page-0.json",
                     juliacon_proceedings: "jcon-published-1.json", juliacon_schedule: "juliacon*-schedule.json",
                     general_registration_requests: "general-registration-requests.json"}
    for collect in source_clocks:
        seen = set()
        archive = {}
        try:
            for repo, source in collect(cache, refresh):
                sources.setdefault(repo, set()).add(source)
                seen.add((repo, source))
            if collect is discourse and refresh:
                attempts = 0
                for batch in range(archive_batches):
                    for repo, source in discourse_archive(cache, archive):
                        sources.setdefault(repo, set()).add(source)
                        seen.add((repo, source))
                    attempts += archive["attempts"]
                    archive.update(batches=batch + 1, total_attempts=attempts)
                    if archive["next_page"] == DISCOURSE_RECENT_PAGES and not archive["deferred_topics"]:
                        break
        except (OSError, ValueError, KeyError, IndexError) as error:
            print(f"{collect.__name__}: {error}")
            outcome = f"http_{error.code}" if isinstance(error, HTTPError) else type(error).__name__
        else:
            outcome = "observed"
        status[collect.__name__] = {"status": outcome, "links": len(seen),
                                    "new_links": sum(link not in previous.get(repo, []) for repo, link in seen)}
        if archive:
            status[collect.__name__]["archive"] = archive
        if collect is zenodo and refresh:
            status[collect.__name__]["ordering"] = "newest"
        fetched = max((path.stat().st_mtime for path in cache.glob(source_clocks[collect])), default=None)
        if fetched is not None:
            status[collect.__name__]["listing_fetched_at"] = datetime.fromtimestamp(fetched, timezone.utc).isoformat()
    updated = {repo: sorted(locators) for repo, locators in sources.items()}
    if updated != previous or not links.is_file():
        partial = links.with_suffix(".partial")
        partial.write_text(json.dumps(updated, sort_keys=True))
        partial.replace(links)
    candidates = sorted(sources)
    if refresh:
        candidates = [repo for repo in candidates if urlsplit(repo).hostname in {"git.sr.ht", "bitbucket.org"} and
                      not (root / "raw" / ("bitbucket-projects" if urlsplit(repo).hostname == "bitbucket.org"
                                           else "sourcehut-projects") / (sha256(repo.encode()).hexdigest() + ".json")).exists()][:8]
    novel = set()
    for repo in candidates:
        host = urlsplit(repo).hostname
        if host not in {"git.sr.ht", "bitbucket.org"}:
            continue
        directory = "bitbucket-projects" if host == "bitbucket.org" else "sourcehut-projects"
        outputs = root / "raw" / directory
        outputs.mkdir(exist_ok=True)
        retry = cache / f"{directory}.retry"
        if retry.is_file() and float(retry.read_text()) > time.time():
            continue
        try:
            path = outputs / (sha256(repo.encode()).hexdigest() + ".json")
            if host == "bitbucket.org":
                result = cache_json(path, lambda: verify_bitbucket(repo, sources[repo]))
            else:
                result = cache_json(path, lambda: verify_sourcehut(repo, sources[repo]))
            if refresh and result["status"] == "verified":
                novel.add(result["uuid"])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            if isinstance(error, HTTPError) and error.code == 429:
                from confirm_forges import retry_at, save
                save(retry, retry_at(error, time.time()))
            print(f"{repo}: {error}")
    github = sum(bool(github_repo(repo)) for repo in sources)
    if refresh:
        snapshot = root / "catalog.jsonl"
        if novel and snapshot.is_file():
            with snapshot.open() as stream:
                novel.difference_update(row["uuid"] for row in map(json.loads, stream))
        observed_at = datetime.now(timezone.utc).isoformat()
        receipt = root / "maintenance" / f"linked-discovery-{observed_at}.json"
        receipt.write_text(json.dumps({"observed_at": observed_at, "sources": status,
                                       "new_repositories": len(sources) - len(previous),
                                       "verified_new_non_github_uuids": sorted(novel)}, sort_keys=True) + "\n")
    print(f"{len(sources)} linked repositories, including {github} on GitHub")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    parser.add_argument("--refresh", action="store_true", help="Refresh a bounded recent window and retain prior links.")
    parser.add_argument("--archive-batches", type=int, default=1, help="Advance this many bounded Discourse archive batches during refresh.")
    args = parser.parse_args()
    if args.archive_batches < 1:
        parser.error("Expected at least one archive batch")
    main(args.data_root, args.refresh, args.archive_batches)
