#!/usr/bin/env python3
"""Measure and enrich the frozen thin labeling cohort using public documentation."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
from hashlib import file_digest, sha256
from html.parser import HTMLParser
from ipaddress import ip_address
import json
from pathlib import Path
import random
import re
import socket
import subprocess
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from github_catalog import github_repo
from registry_census import public_url

AGENT = "JuliaPackagesEvidence"
LIMIT = 20
MAX_BODY = 2_000_000
POOL = 24
UUID_PATTERN = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
INDEX = re.compile(r"(?:^|[/?=])docs/(?:[^?#]*/)?(?:index|readme)\.(?:md|rst|html)(?:\?|#|$)", re.I)
MARKDOWN_LINK = re.compile(r"\]\((https?://[^\s)]+)\)")
DOC_LINK = re.compile(r"\b(?:docs?|documentation|manual|guide|api|reference|stable)\b", re.I)
WRAPPED_SOURCE = re.compile(
    r"(?:git repository: |compressed archive: )(https?://github\.com/[\w.-]+/[\w.-]+)"
    r"(?=[ /\n])", re.I
)
SAMPLES = re.compile(
    r"/(?:gold|spotcheck|pilot-diff|crosscheck|consistency|taxonomy-judgments|samples|dev\.|development\.|"
    r"test\.|.*held-out|.*fresh-scores|affected\.|adjudication\.|false-positives|results\.|reading-1393\.)"
)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def jsonl(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        yield from map(json.loads, stream)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(encode(value) + "\n", encoding="utf-8")
    partial.replace(path)


def load(path):
    return json.loads(path.read_bytes())


LOAD_LIMIT = 25
LOAD_LOCK = Lock()
load_checked_at = float("-inf")
one_minute_load = 0


def wait_for_load():
    global load_checked_at, one_minute_load
    while True:
        with LOAD_LOCK:
            now = time.monotonic()
            if now - load_checked_at >= 1:
                output = subprocess.check_output(["uptime"], text=True)
                one_minute_load = float(output.split("load averages:")[-1].split()[0].rstrip(","))
                load_checked_at = now
            if one_minute_load < LOAD_LIMIT:
                return
        time.sleep(30)


def normalized(url):
    try:
        url = urldefrag(url)[0]
        parsed = urlsplit(url)
        if (len(url) <= 1600 and all(ord(c) > 32 for c in url) and public_url(url)
                and parsed.scheme in {"http", "https"} and parsed.port in {None, 80, 443}):
            return url
    except ValueError:
        pass
    return None


def require_public(url):
    if not normalized(url):
        raise ValueError("refused invalid or nonpublic URL")
    addresses = socket.getaddrinfo(urlsplit(url).hostname, None, type=socket.SOCK_STREAM)
    if not addresses or any(not ip_address(address[4][0]).is_global for address in addresses):
        raise ValueError("refused nonpublic DNS address")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Page(HTMLParser):
    """Read headings and the opening paragraph of each section from page content."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.documenter = False
        self.content = False
        self.stack = []
        self.links = []
        self.lines = []
        self.capture = None
        self.paragraph = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        ident = attrs.get("id") or ""
        self.documenter |= ident == "documenter" or "documenter" in (attrs.get("name") or "").lower()
        region = ident == "documenter-page" or tag in {"main", "article"}
        self.content |= region
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                       "source", "track", "wbr"}:
            self.stack.append((tag, region, tag in {"aside", "footer", "header", "nav", "script", "style", "pre"}))
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if any(ignored for _, _, ignored in self.stack):
            return
        heading = re.fullmatch(r"h[1-6]", tag)
        if heading:
            self.paragraph = False
        if heading or (tag == "p" and not self.paragraph):
            inside = any(active for _, active, _ in self.stack)
            self.capture = (tag, self.getpos()[0], inside, [])

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.capture and self.capture[0] == tag:
            _, line, inside, pieces = self.capture
            self.capture = None
            value = " ".join("".join(pieces).split())
            if value and (tag != "p" or len(value) >= 30):
                self.lines.append((line, inside, value[:600]))
                self.paragraph = tag == "p"
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if self.capture and not any(ignored for _, _, ignored in self.stack):
            self.capture[3].append(data)

    def excerpts(self, url, revision, fetched):
        return [
            dict(source=f"{url}#L{line}", revision=revision, text=value, fetched_at=fetched)
            for line, inside, value in self.lines if inside or not self.content
        ][:24]


def stable_pointer(url):
    parts = urlsplit(url)
    path = re.sub(r"/(?:dev|latest|v?\d+(?:\.\d+){0,2})(?=/|$)", "/stable", parts.path, count=1)
    if path == parts.path and not re.search(r"/stable(?:/|$)", path) and (
            parts.hostname.endswith(".github.io") or parts.hostname.endswith(".juliadocs.org")):
        path = path.removesuffix("/index.html").rstrip("/") + "/stable/"
    return urlunsplit(parts._replace(path=path))


def site_scope(url):
    parts = urlsplit(url)
    match = re.search(r"/(?:stable|v?\d+(?:\.\d+){0,2})(?:/|$)", parts.path)
    if match:
        base = parts.path[:match.end()].rstrip("/") + "/"
    else:
        base = parts.path.removesuffix("/index.html").rstrip("/") + "/"
    return parts.netloc.lower(), base


def linked_pages(page, url, scope):
    host, base = scope
    result = []
    for link in page.links:
        target = normalized(urljoin(url, link))
        if not target:
            continue
        parts = urlsplit(target)
        path = parts.path
        if (parts.netloc.lower() == host and path.startswith(base)
                and not re.search(r"/(?:dev|latest|search)(?:/|\.|$)", path[len(base) - 1:])
                and (path.endswith(("/", ".html", ".htm")) or "." not in path.rsplit("/", 1)[-1])):
            result.append(target)
    return list(dict.fromkeys(result))


class Fetches:
    def __init__(self, root):
        self.root = root
        self.opener = build_opener(ProxyHandler({}), NoRedirect)
        self.lock = Lock()
        self.locks = {}
        self.next = {}
        self.robots = {}
        self.global_next = 0

    def pace(self, host, delay):
        with self.key_lock(("pace", host)):
            while True:
                wait_for_load()
                with self.lock:
                    now = time.monotonic()
                    ready = max(self.next.get(host, 0), self.global_next)
                    if now >= ready:
                        self.next[host] = now + delay
                        self.global_next = now + 0.125
                        return
                time.sleep(min(ready - now, 5))

    def key_lock(self, key):
        with self.lock:
            return self.locks.setdefault(key, Lock())

    def robot(self, url, attempts):
        parts = urlsplit(url)
        source = f"{parts.scheme}://{parts.netloc}/robots.txt"
        with self.key_lock(("robots", source)):
            if source not in self.robots:
                record, body = self.fetch(source, robots=False)
                parser = RobotFileParser(source)
                status = record["outcome"]
                if status == "retrieved":
                    parser.parse(body.decode("utf-8", errors="replace").splitlines())
                elif status in {"HTTP 404", "HTTP 410"}:
                    parser.allow_all = True
                self.robots[source] = parser, record
            parser, record = self.robots[source]
        attempts.append(dict(url=source, fetched_at=record["fetched_at"], outcome=record["outcome"], kind="robots"))
        return parser.can_fetch(AGENT, url), max(1, parser.crawl_delay(AGENT) or 0)

    def fetch(self, url, *, robots=True):
        key = sha256(f"{robots}:{url}".encode()).hexdigest()
        path = self.root / key[:2] / f"{key}.json"
        with self.key_lock(("fetch", key)):
            if path.exists():
                entry = load(path)
                return entry["receipt"], entry["body"].encode("utf-8")
            receipt = dict(url=url, fetched_at=stamp(), hops=[])
            current = url
            body = ""
            try:
                for _ in range(6):
                    require_public(current)
                    allowed, delay = self.robot(current, receipt["hops"]) if robots else (True, 1)
                    if not allowed:
                        receipt["outcome"] = "robots refusal"
                        break
                    host = urlsplit(current).hostname
                    self.pace(host, delay)
                    hop = dict(url=current, fetched_at=stamp())
                    receipt["hops"].append(hop)
                    try:
                        request = Request(current, headers={"User-Agent": AGENT, "Accept": "text/html,text/plain"})
                        with self.opener.open(request, timeout=7) as reply:
                            hop["status"] = reply.status
                            content_type = reply.headers.get_content_type()
                            if content_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
                                receipt["outcome"] = f"unsupported content type {content_type}"
                                break
                            raw = reply.read(MAX_BODY + 1)
                            if len(raw) > MAX_BODY:
                                receipt["outcome"] = "size limit"
                                break
                            body = raw.decode(reply.headers.get_content_charset() or "utf-8", errors="replace")
                            receipt.update(outcome="retrieved", final_url=current, fetched_at=hop["fetched_at"],
                                           sha256=sha256(raw).hexdigest())
                            break
                    except HTTPError as error:
                        hop["status"] = error.code
                        location = error.headers.get("Location")
                        retry = error.headers.get("Retry-After")
                        if error.code == 429 or retry:
                            with self.lock:
                                self.next[host] = max(self.next[host], time.monotonic() +
                                                      (int(retry) if retry and retry.isdecimal() else 60))
                        error.close()
                        if error.code in {301, 302, 303, 307, 308} and location:
                            current = urljoin(current, location)
                            if not normalized(current):
                                receipt["outcome"] = "refused redirect target"
                                break
                            continue
                        receipt["outcome"] = f"HTTP {error.code}"
                        break
                else:
                    receipt["outcome"] = "redirect limit"
            except (OSError, ValueError, LookupError, URLError) as error:
                receipt["outcome"] = str(error) if isinstance(error, ValueError) else type(error).__name__
            save(path, {"receipt": receipt, "body": body})
            return receipt, body.encode("utf-8")


def fetch_site(fetches, pointer, attempts, *, wrapped=False):
    candidates = [pointer] if wrapped else list(dict.fromkeys([stable_pointer(pointer), pointer]))
    for candidate in candidates:
        receipt, body = fetches.fetch(candidate)
        attempt = dict(receipt, kind="wrapped_docs" if wrapped else "documenter")
        attempts.append(attempt)
        if not body:
            continue
        page = Page()
        page.feed(body.decode("utf-8"))
        final = receipt["final_url"]
        if not wrapped and (not page.documenter or re.search(r"/(?:dev|latest)(?:/|$)", urlsplit(final).path)):
            attempt["outcome"] = "retrieved without stable Documenter content"
            continue
        scope = site_scope(final)
        evidence = page.excerpts(final, "sha256:" + receipt["sha256"], receipt["fetched_at"])
        found = {final, candidate}
        queue = linked_pages(page, final, scope)
        attempted = 1
        for target in queue:
            if target in found:
                continue
            if attempted >= LIMIT:
                attempts.append(dict(kind=attempt["kind"], outcome="page limit", unvisited_url=target))
                break
            found.add(target)
            attempted += 1
            reply, raw = fetches.fetch(target)
            visited = dict(reply, kind=attempt["kind"])
            attempts.append(visited)
            if not raw:
                continue
            resolved = reply["final_url"]
            if resolved != target and resolved in found:
                continue
            found.add(resolved)
            if not in_scope(resolved, scope):
                visited["outcome"] = "retrieved outside documentation scope"
                continue
            child = Page()
            child.feed(raw.decode("utf-8"))
            if not wrapped and not child.documenter:
                visited["outcome"] = "retrieved without Documenter content"
                continue
            evidence.extend(child.excerpts(resolved, "sha256:" + reply["sha256"], reply["fetched_at"]))
            queue.extend(link for link in linked_pages(child, resolved, scope) if link not in found)
        return evidence
    return []


def in_scope(url, scope):
    parts = urlsplit(url)
    return parts.netloc.lower() == scope[0] and parts.path.startswith(scope[1])


def github_batch(cache, batch):
    key = sha256("\n".join(batch).encode()).hexdigest()
    path = cache / f"{key}.json"
    if path.exists():
        return load(path)
    fields = ("isPrivate url homepageUrl repositoryTopics(first:20) "
              "{ totalCount nodes { topic { name } } }")
    queries = []
    for index, name in enumerate(batch):
        owner, repo = map(json.dumps, name.split("/"))
        queries.append(f"r{index}:repository(owner:{owner},name:{repo}){{{fields}}}")
    query = "{" + " ".join(queries) + " rateLimit { remaining resetAt }}"
    url = "https://api.github.com/graphql"
    attempts = []
    payload = {}
    for retry in range(3):
        wait_for_load()
        started = stamp()
        try:
            result = subprocess.run(["gh", "api", "graphql", "-f", f"query={query}"],
                                    capture_output=True, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            attempts.append(dict(url=url, fetched_at=started, status="timeout"))
            time.sleep(2 ** (retry + 1))
            continue
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            payload = {}
        errors = payload.get("errors", [])
        status = next(iter(re.findall(rb"HTTP [0-9]{3}", result.stderr)), b"").decode()
        attempts.append(dict(url=url, fetched_at=started, exit_code=result.returncode, status=status,
                             error_types=[error.get("type") for error in errors]))
        if payload.get("data") and all(error.get("type") == "NOT_FOUND" for error in errors):
            break
        if status in {"HTTP 401", "HTTP 403", "HTTP 429"} or not any(
                code in status for code in ("500", "502", "503", "504")):
            break
        time.sleep(2 ** (retry + 1))
    records = {}
    remaining = (payload.get("data") or {}).get("rateLimit", {}).get("remaining")
    for index, name in enumerate(batch):
        row = (payload.get("data") or {}).get(f"r{index}") or {}
        record = dict(url=f"https://github.com/{name}", kind="github_metadata",
                      fetched_at=attempts[-1]["fetched_at"], requests=attempts, batch=key)
        if row.get("isPrivate") is False and github_repo(row.get("url")) == name:
            topics = row["repositoryTopics"]
            record.update(outcome="retrieved", homepage=normalized(row["homepageUrl"]) if row.get("homepageUrl") else None,
                          topics=[item["topic"]["name"] for item in topics["nodes"]],
                          topic_count=topics["totalCount"], remaining=remaining)
        else:
            record["outcome"] = ("refused repository identity or visibility" if row else
                                 "not found or unavailable" if payload.get("data") else "GitHub API refused or failed")
        records[name] = record
    save(path, records)
    time.sleep(0.7)
    return records


def linked_manuals(text):
    for line in text.splitlines():
        anchor_start = 0
        for match in MARKDOWN_LINK.finditer(line):
            url = normalized(match[1])
            # Keep the inner badge's label when reading the outer link target.
            label = line[anchor_start:match.start()]
            if url:
                parts = urlsplit(url)
                host = parts.hostname
                official_site = host.endswith((".github.io", ".juliadocs.org", ".readthedocs.io"))
                if host not in {"github.com", "shields.io", "img.shields.io", "juliahub.com",
                                "discourse.julialang.org", "codecov.io"} and (official_site or DOC_LINK.search(label + url)):
                    yield url
            if line[match.end():match.end() + 2] != "](":
                anchor_start = match.end()


def pinned_readme(package, root):
    pointer = package.get("readme") or {}
    repo = pointer.get("repository")
    revision = pointer.get("revision")
    if pointer.get("source_kind") == "release_tree" and pointer.get("registry") and pointer.get("tree"):
        path = root / "release-readmes" / f"{package['uuid']}-{pointer['registry']}-{pointer['tree']}.json"
    elif repo and revision:
        key = sha256(f"{repo}@{revision}".encode()).hexdigest()
        path = root / "github-readmes" / f"{key}.json"
    else:
        return None
    if path.is_file():
        record = load(path)
        if (record.get("oid"), record.get("source"), record.get("revision")) == (
                pointer.get("oid"), pointer.get("source"), pointer.get("revision")):
            return record


def doc_links(packet, *, origin=None):
    urls = []
    for item in packet["evidence"]:
        if origin and github_repo_for_blob(item["source"]) != origin:
            continue
        urls.extend(linked_manuals(item["text"]))
    return list(dict.fromkeys(urls))


def github_repo_for_blob(source):
    parsed = urlsplit(source)
    parts = parsed.path.split("/")
    if len(parts) >= 5 and parsed.hostname == "github.com" and parts[3] == "blob":
        return "/".join(parts[1:3]).lower()
    return None


def enrich(packet, facts, metadata, fetches):
    attempts = [metadata[facts["github"]]] if facts["github"] else [
        dict(kind="github_metadata", outcome="no GitHub origin")]
    context = list(packet.get("context", []))
    github = attempts[0]
    if github.get("topics"):
        context.append("GitHub repository topics (context only): " + ", ".join(github["topics"]))
    homepage = github.get("homepage") or facts["homepage"]
    if homepage:
        context.append("Repository homepage URL (context only): " + homepage)
    pointers = list(facts.get("pointers", []))
    pointers.extend(doc_links(packet, origin=facts["github"]) if facts["jll"] else doc_links(packet))
    if homepage and not facts.get("subdir"):
        pointers.append(homepage)
    pointers = list(dict.fromkeys(pointers))
    if facts.get("pointer_sources"):
        attempts.append(dict(kind="documentation_pointer_lookup", outcome="read pinned pointers",
                             sources=facts["pointer_sources"], pointers=facts["pointers"]))
    new = []
    if not pointers:
        attempts.append(dict(kind="documenter", outcome="no documentation pointer"))
    for pointer in pointers:
        new.extend(fetch_site(fetches, pointer, attempts))
        if new:
            break
    if facts["jll"]:
        wrapped = list(facts.get("wrapped_origins", []))
        wrapped.extend(key.removeprefix("public_source_").lower() for key in packet["attempts"]
                       if key.startswith("public_source_"))
        for item in packet["evidence"]:
            origin = github_repo_for_blob(item["source"])
            if origin and origin != facts["github"] and not origin.startswith("juliaweb/"):
                wrapped.append(origin)
        wrapped = [name for name in dict.fromkeys(wrapped)
                   if github_repo(f"https://github.com/{name}") == name and name != facts["github"]]
        for origin in wrapped[:2]:
            record = metadata.get(origin) or dict(outcome="refused malformed upstream origin", origin=origin)
            attempts.append(dict(record, kind="wrapped_github_metadata"))
            upstream = doc_links(packet, origin=origin)
            if record.get("homepage"):
                upstream.append(record["homepage"])
            if not upstream:
                attempts.append(dict(kind="wrapped_docs", outcome="no upstream docs pointer", origin=origin))
            for pointer in dict.fromkeys(upstream):
                new.extend(fetch_site(fetches, pointer, attempts, wrapped=True))
                if any(a["kind"] == "wrapped_docs" and a["outcome"] == "retrieved" for a in attempts):
                    break
        if not wrapped:
            attempts.append(dict(kind="wrapped_docs", outcome="no attributable wrapped project"))
    seen = {(item["source"], item["text"]) for item in packet["evidence"]}
    additions = []
    for line in new:
        tag = line["source"], line["text"]
        if tag not in seen:
            additions.append(line)
            seen.add(tag)
    enriched = dict(packet, context=context, evidence=packet["evidence"] + additions,
                    attempts={**packet["attempts"], "evidence1402": {"added_lines": len(additions),
                              "attempts": len(attempts), "github_topics_context_only": True}})
    dimensions = {key: facts[key] for key in ("host", "tier", "requests", "evidence_lines", "docs_index") if key in facts}
    return enriched, dict(uuid=packet["uuid"], added_lines=len(additions), attempts=attempts, **dimensions)


def measure(args):
    packets = {}
    pin = {}
    for path in sorted(args.packets.glob("packets-*.jsonl")):
        if path.name.endswith(".grades.jsonl"):
            continue
        pin[path.name] = digest(path)
        for packet in jsonl(path):
            uuid = packet["uuid"]
            if uuid in packets:
                raise ValueError(f"duplicate packet UUID {uuid}")
            packets[uuid] = len(packet["evidence"]), any(INDEX.search(e["source"]) for e in packet["evidence"])
    downloads = load(args.downloads)
    wanted = {uuid for uuid, (size, index) in packets.items() if size < 40 or not index}
    facts = {}
    population = set()
    for package in jsonl(args.catalog):
        uuid = package["uuid"]
        if uuid in population:
            raise ValueError(f"duplicate catalog UUID {uuid}")
        population.add(uuid)
        if uuid not in wanted:
            continue
        size, index = packets[uuid]
        requests = downloads["counts"].get(uuid, 0)
        origin = package.get("repository")
        homepage = (package.get("forge") or {}).get("homepageUrl")
        jll = package["name"].endswith("_jll")
        documented = [row for row in package.get("documentation_evidence", [])
                      if row.get("role") in {"manual", "documentation"} and normalized(row["url"])]
        pointers = [row["url"] for row in documented]
        pointer_sources = [{key: row.get(key) for key in ("source", "revision")} for row in documented]
        wrapped_origins = []
        if args.raw and (readme := pinned_readme(package, args.raw)):
            text = readme["text"]
            pointers.extend(linked_manuals(text))
            if jll:
                wrapped_origins.extend(filter(None, (github_repo(url) for url in WRAPPED_SOURCE.findall(text))))
            if pointers or wrapped_origins:
                pointer_sources.append({"source": readme["source"], "revision": readme["oid"]})
        facts[uuid] = dict(name=package["name"], evidence_lines=size, docs_index=index,
                           host=urlsplit(origin or "").hostname or "unknown", github=github_repo(origin),
                           homepage=normalized(homepage) if homepage else None, requests=requests,
                           tier=1 if requests >= 100 else 2 if requests else 3,
                           jll=jll, subdir=package.get("subdir"), pointers=list(dict.fromkeys(pointers)),
                           pointer_sources=pointer_sources, wrapped_origins=list(dict.fromkeys(wrapped_origins)))
    if population != packets.keys():
        raise ValueError("catalog and archived packet UUIDs differ")
    paths = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", args.ref, "data/label-shards"], text=True)
    receipts = [p for p in paths.splitlines() if SAMPLES.search(p) and p.endswith((".json", ".jsonl"))]
    earlier = set()
    for name in receipts:
        raw = subprocess.check_output(["git", "show", f"{args.ref}:{name}"], text=True)
        earlier.update(match.lower() for match in UUID_PATTERN.findall(raw))
    external = {}
    for path in args.exclude:
        external[str(path)] = digest(path)
        earlier.update(match.lower() for match in UUID_PATTERN.findall(path.read_text()))
    eligible = sorted(wanted - earlier)
    sample = random.Random(1402).sample(eligible, 200)
    counts = Counter((item["host"], item["tier"]) for item in facts.values())
    save(args.output / "cohort.json", dict(catalog_sha256=digest(args.catalog), packet_sha256=pin,
         request_window={key: downloads[key] for key in ("start", "end")}, downloads_sha256=digest(args.downloads),
         catalog_count=len(population), cohort_count=len(facts),
         under_40=sum(item["evidence_lines"] < 40 for item in facts.values()),
         without_index=sum(not item["docs_index"] for item in facts.values()),
         by_host_and_tier=[dict(host=h, tier=t, count=n) for (h, t), n in sorted(counts.items())],
         sample_seed=1402, sample=sample, sample_population=len(eligible), exclusions_ref=args.ref,
         exclusion_receipts=receipts, extra_exclusion_receipts=external))
    save(args.output / "tmp" / "facts.json", facts)
    print(f"Measured {len(facts):,} thin packets out of {len(population):,}", flush=True)


def write_shard(path, rows):
    partial = path.with_suffix(".partial")
    with partial.open("wb") as target, gzip.GzipFile(filename="", mode="wb", fileobj=target, mtime=0) as stream:
        for row in rows:
            stream.write((encode(row) + "\n").encode())
    partial.replace(path)


def gather(args):
    facts = load(args.output / "tmp" / "facts.json")
    sample = load(args.output / "cohort.json")["sample"]
    sample_set = set(sample)
    cache = args.output / "tmp" / "cache"
    fetches = Fetches(cache / "http")
    metadata = {}
    paths = [path for path in sorted(args.packets.glob("packets-*.jsonl"))
             if not path.name.endswith(".grades.jsonl")]

    def originals(wanted):
        for path in paths:
            yield from (packet for packet in jsonl(path) if packet["uuid"] in wanted)

    def repo_names(packet):
        fact = facts[packet["uuid"]]
        if fact["github"]:
            yield fact["github"]
        if fact["jll"]:
            yield from fact.get("wrapped_origins", [])
            yield from (k.removeprefix("public_source_").lower() for k in packet["attempts"] if k.startswith("public_source_"))
            yield from filter(None, (github_repo_for_blob(item["source"]) for item in packet["evidence"]))

    complete_cache = cache / "metadata"
    for path in sorted(complete_cache.glob("*.json")):
        metadata.update(load(path))

    def prefetch(packets):
        repos = dict.fromkeys(repo for packet in packets for repo in repo_names(packet)
                             if github_repo(f"https://github.com/{repo}") == repo and repo not in metadata)
        missing = list(repos)
        for start in range(0, len(missing), 70):
            metadata.update(github_batch(complete_cache, missing[start:start + 70]))
        if missing:
            print(f"GitHub metadata cached for {len(metadata):,} repositories", flush=True)

    def package(packet):
        uuid = packet["uuid"]
        path = cache / "packages-v2" / uuid[:2] / f"{uuid}.json"
        if path.exists():
            return load(path)
        result = enrich(packet, facts[uuid], metadata, fetches)
        save(path, result)
        return result
    from itertools import islice

    def groups():
        if not (args.output / "packets-sample.jsonl.gz").exists():
            by_uuid = {packet["uuid"]: packet for packet in originals(sample_set)}
            yield "sample", [by_uuid[uuid] for uuid in sample]
        if not args.sample_only:
            remaining = originals(facts.keys() - sample_set)
            index = 1
            while chunk := list(islice(remaining, 2000)):
                yield f"{index:03}", chunk
                index += 1

    with ThreadPoolExecutor(max_workers=POOL) as pool:
        for name, packets in groups():
            packet_path = args.output / f"packets-{name}.jsonl.gz"
            ledger_path = args.output / f"fetch-{name}.jsonl.gz"
            if packet_path.exists() and ledger_path.exists():
                continue
            prefetch(packets)
            wait_for_load()
            results = list(pool.map(package, packets))
            wait_for_load()
            write_shard(ledger_path, (pair[1] for pair in results))
            write_shard(packet_path, (pair[0] for pair in results))
            print(f"Finished {name}, {len(results):,} UUIDs, "
                  f"{sum(pair[1]['added_lines'] > 0 for pair in results):,} with new evidence", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["measure", "fetch"])
    parser.add_argument("--packets", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--downloads", type=Path)
    parser.add_argument("--raw", type=Path, help="Reuse pinned README observations under the Sandia raw cache")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--exclude", action="append", default=[], type=Path)
    parser.add_argument("--sample-only", action="store_true")
    args = parser.parse_args()
    wait_for_load()
    if args.command == "measure":
        measure(args)
    else:
        gather(args)


if __name__ == "__main__":
    main()
