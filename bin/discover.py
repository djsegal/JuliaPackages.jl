#!/usr/bin/env python3
"""Cache public package and registry discovery responses on disk."""
import argparse
from datetime import date, timedelta
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import time
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def cache_json(path, get, max_age=None):
    if path.exists() and (max_age is None or time.time() - path.stat().st_mtime < max_age):
        return json.loads(path.read_text())
    payload = get()
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(payload, ensure_ascii=False))
    partial.replace(path)
    return payload


class BoundaryRefresh:
    age = 7 * 86400

    def __init__(self, budget=0):
        self.budget = budget

    def read(self, path, get, boundary=False):
        stale = boundary and self.budget > 0 and path.is_file() and time.time() - path.stat().st_mtime >= self.age
        if stale:
            self.budget -= 1
        return cache_json(path, get, self.age if stale else None)


def coverage(root, partition, status, **details):
    directory = root / "coverage"
    directory.mkdir(exist_ok=True)
    path = directory / f"{partition}.json"
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps({"partition": partition, "status": status, "observed_at": time.time(),
                                  **details}, sort_keys=True) + "\n")
    partial.replace(path)


def github_search(query, page, endpoint="repositories"):
    repository_search = endpoint == "repositories"
    if repository_search:
        query += " is:public"
    command = [
        "gh", "api", "-X", "GET", f"search/{endpoint}",
        "-f", f"q={query}", "-F", f"page={page}", "-F", "per_page=100",
    ]
    for attempt in range(4):
        time.sleep((2.2 if repository_search else 6.2) * (2 ** attempt))
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            continue
        if result.returncode == 0:
            try:
                payload = json.loads(result.stdout)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict) or not {"items", "total_count", "incomplete_results"} <= payload.keys():
                continue
            if not repository_search:
                # The legacy code API does not support the is:public qualifier.
                received = len(payload["items"])
                payload["items"] = [row for row in payload["items"] if row["repository"].get("private") is False]
                payload["nonpublic_rows_excluded"] = received - len(payload["items"])
            return payload
        if ("unexpected end of JSON input" not in result.stderr
                and not any(f"HTTP {status}" in result.stderr for status in (502, 503, 504))):
            raise RuntimeError(result.stderr.strip())
    raise RuntimeError(f"GitHub search timed out for {query}, page {page}")


def page_counts(pages, identity, unique_key):
    advertised = pages[0]["total_count"]
    total = sum(len(page["items"]) for page in pages)
    unique = len({key for page in pages for item in page["items"] if (key := identity(item)) is not None})
    complete = (advertised <= 1000 and len(pages) == max(1, (advertised + 99) // 100)
                and total == unique == advertised
                and all(page["total_count"] == advertised and not page["incomplete_results"] for page in pages))
    return complete, {"advertised": advertised, unique_key: unique, "received_rows": total}


def repository_page_counts(pages):
    return page_counts(pages, lambda item: item["id"], "unique_repositories")


def project_identity(item):
    repo_id = item.get("repository", {}).get("id")
    path = item.get("path")
    return (repo_id, path) if repo_id and path else None


def public_project_location(item):
    if not isinstance(item, dict):
        return None
    repo = item.get("repository")
    path = item.get("path")
    if not isinstance(repo, dict) or not isinstance(path, str) or repo.get("private") is not False:
        return None
    name = repo.get("full_name")
    if (type(repo.get("id")) is not int or repo["id"] <= 0 or not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name)
            or any(part in {"", ".", "..", ".git"} for part in name.lower().split("/"))
            or any(part.lower() in {"", ".", "..", ".git"} for part in path.split("/"))
            or "\\" in path or any(ord(char) < 32 for char in path)):
        return None
    project = PurePosixPath(path)
    if project.name in {"Project.toml", "JuliaProject.toml"}:
        return name.lower(), "" if project.parent == PurePosixPath(".") else str(project.parent)
    return None


def retain_project_leads(root, partition, pages):
    directory = root / "incomplete-project-leads"
    path = directory / f"{partition}.json"
    observed = {}
    timestamp = time.time()
    for number, page in enumerate(pages, 1):
        for item in page["items"]:
            if public_project_location(item):
                repo = item["repository"]
                observed.setdefault(project_identity(item), {
                    "repository": {key: repo[key] for key in ("id", "full_name", "private")},
                    "path": item["path"], "page": number, "observed_at": timestamp,
                })
    if not observed:
        return 0
    current_count = len(observed)
    if path.is_file():
        for item in json.loads(path.read_text())["items"]:
            observed.setdefault(project_identity(item), item)
    directory.mkdir(exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps({"partition": partition, "items": list(observed.values())[:1000]}) + "\n")
    partial.replace(path)
    return current_count


def project_page_observation(pages):
    if not pages:
        return "missing_pages", {}
    complete, counts = page_counts(pages, project_identity, "unique_locations")
    caps = sorted({page["total_count"] for page in pages})
    counts["page_advertisements"] = caps
    if all("nonpublic_rows_excluded" in page for page in pages):
        excluded = sum(page["nonpublic_rows_excluded"] for page in pages)
        counts["nonpublic_rows_excluded"] = excluded
        advertised = counts["advertised"]
        complete = (len(caps) == 1 and advertised <= 1000 and not any(page["incomplete_results"] for page in pages)
                    and len(pages) == max(1, (advertised + 99) // 100)
                    and advertised == counts["received_rows"] + excluded
                    and counts["received_rows"] == counts["unique_locations"])
    status = ("stable" if complete else "capped" if caps[-1] > 1000 else
              "incomplete" if any(page["incomplete_results"] for page in pages) else "project_count_mismatch")
    return status, counts


def cached_repository_pages(root, partition, expected):
    paths = [root / f"{partition}-{page}.json" for page in range(1, expected + 1)]
    return paths, [json.loads(path.read_text()) for path in paths if path.is_file()]


def missing_page_numbers(root, partition, expected):
    return [page for page in range(1, expected + 1) if not (root / f"{partition}-{page}.json").is_file()]


def cached_project_observation(root, partition, expected):
    _, pages = cached_repository_pages(root, partition, expected)
    status, counts = project_page_observation(pages)
    # A smaller first page can look complete after an interrupted replacement.
    if len(pages) != expected:
        return "missing_pages", {**counts, "missing_page_numbers": missing_page_numbers(root, partition, expected)}
    return status, counts


def cached_repository_counts(root, partition, receipt):
    expected = receipt["expected_pages"]
    paths, pages = cached_repository_pages(root, partition, expected)
    if pages:
        complete, counts = repository_page_counts(pages)
    else:
        complete, counts = False, {"advertised": receipt["advertised"], "unique_repositories": 0, "received_rows": 0}
    if len(pages) != expected:
        counts["missing_page_numbers"] = missing_page_numbers(root, partition, expected)
        complete = False
    return paths, complete, counts


def repository_query(start, end, sizes=None, seconds=None):
    created = f"{start}..{end}"
    if seconds:
        def instant(second):
            hours, remainder = divmod(second, 3600)
            minutes, seconds = divmod(remainder, 60)
            return f"{start}T{hours:02}:{minutes:02}:{seconds:02}Z"

        created = f"{instant(seconds[0])}..{instant(seconds[1])}"
    query = f"language:Julia fork:false created:{created}"
    if sizes:
        lower, upper = sizes
        query += f" size:{lower}..{upper}" if upper is not None else f" size:>={lower}"
    return query


def retry_repository_leaves(root, limit):
    for path in sorted((root / "coverage").glob("github-*.json")):
        receipt = json.loads(path.read_text())
        partition = receipt["partition"]
        match = re.fullmatch(r"github-(\d{4}-\d\d-\d\d)-(\d{4}-\d\d-\d\d)"
                             r"(?:-size-(\d+)-(\d+|over))?(?:-second-(\d+)-(\d+))?", partition)
        if not match or receipt["status"] not in {"pages_observed", "repository_count_mismatch"}:
            continue
        expected = receipt["expected_pages"]
        if (receipt["status"] == "pages_observed" and receipt.get("unique_repositories") == receipt["advertised"]
                and not missing_page_numbers(root, partition, expected)):
            continue
        paths, complete, counts = cached_repository_counts(root, partition, receipt)
        if complete:
            due = min(path.stat().st_mtime for path in paths) + BoundaryRefresh.age
            coverage(root, partition, "pages_observed", **counts, expected_pages=expected,
                     retry_after=receipt.get("retry_after", due))
            continue
        if receipt["status"] == "pages_observed":
            coverage(root, partition, "repository_count_mismatch", **counts, expected_pages=expected)
        if limit <= 0 or receipt.get("reconciliation_retry_after", 0) > time.time():
            continue
        start, end, lower, upper, first_second, last_second = match.groups()
        sizes = (int(lower), None if upper == "over" else int(upper)) if lower else None
        seconds = (int(first_second), int(last_second)) if first_second else None
        query = repository_query(start, end, sizes, seconds)
        limit -= 1
        details = {}
        try:
            first = github_search(query, 1)
            total = first["total_count"]
            fresh = [first]
            if total <= 1000 and not first["incomplete_results"]:
                fresh.extend(github_search(query, page) for page in range(2, (total + 99) // 100 + 1))
            complete, details = repository_page_counts(fresh)
            if complete:
                # The discovery lock serializes writers. Retain cached pages on a failed retry.
                for page, payload in enumerate(fresh, 1):
                    target = root / f"{partition}-{page}.json"
                    partial = target.with_suffix(".partial")
                    partial.write_text(json.dumps(payload, ensure_ascii=False))
                    partial.replace(target)
                coverage(root, partition, "pages_observed", **details, expected_pages=len(fresh),
                         retry_after=time.time() + BoundaryRefresh.age)
                continue
        except RuntimeError as error:
            details = {"failure": str(error)[:200]}
        coverage(root, partition, "repository_count_mismatch", **counts,
                 expected_pages=expected, retry_observation=details, reconciliation_retry_after=time.time() + 21600)


def github_packages(root, start, end, refresh, sizes=None, seconds=None):
    stamp = f"github-{start}-{end}"
    if sizes:
        lower, upper = sizes
        stamp += f"-size-{lower}-{upper if upper is not None else 'over'}"
    if seconds:
        stamp += f"-second-{seconds[0]}-{seconds[1]}"
    query = repository_query(start, end, sizes, seconds)
    first = refresh.read(root / f"{stamp}-1.json", lambda: github_search(query, 1), boundary=True)
    count = first["total_count"]
    if count > 1000 or first["incomplete_results"]:
        if start != end:
            coverage(root, stamp, "split_by_date", advertised=count)
            midpoint = start + (end - start) // 2
            github_packages(root, start, midpoint, refresh)
            github_packages(root, midpoint + timedelta(days=1), end, refresh)
            return
        if not sizes:
            coverage(root, stamp, "split_by_size", advertised=count)
            github_packages(root, start, end, refresh, (0, 100000))
            github_packages(root, start, end, refresh, (100001, None))
            return
        if upper is None and count > 1000:
            coverage(root, stamp, "split_by_size", advertised=count)
            pivot = max(1, lower * 2)
            github_packages(root, start, end, refresh, (lower, pivot))
            github_packages(root, start, end, refresh, (pivot + 1, None))
            return
        if upper is not None and lower < upper:
            coverage(root, stamp, "split_by_size", advertised=count)
            pivot = (lower + upper) // 2
            github_packages(root, start, end, refresh, (lower, pivot))
            github_packages(root, start, end, refresh, (pivot + 1, upper))
            return
        if count > 1000:
            first_second, last_second = seconds or (0, 86_399)
            if first_second < last_second:
                coverage(root, stamp, "split_by_second", advertised=count)
                midpoint = (first_second + last_second) // 2
                github_packages(root, start, end, refresh, sizes, (first_second, midpoint))
                github_packages(root, start, end, refresh, sizes, (midpoint + 1, last_second))
                return
    last = max(1, min(10, (count + 99) // 100))
    pages = [first]
    for page in range(2, last + 1):
        result = refresh.read(root / f"{stamp}-{page}.json", lambda: github_search(query, page), boundary=page == last)
        pages.append(result)
    complete, counts = repository_page_counts(pages)
    if not complete and count <= 1000 and not any(page["incomplete_results"] for page in pages):
        previous = root / "coverage" / f"{stamp}.json"
        retry_after = json.loads(previous.read_text()).get("reconciliation_retry_after", 0) if previous.is_file() else 0
        coverage(root, stamp, "repository_count_mismatch", **counts, expected_pages=last,
                 reconciliation_retry_after=retry_after)
    else:
        coverage(root, stamp, "pages_observed" if complete else "capped_or_incomplete",
                 **counts, expected_pages=last, retry_after=time.time() + refresh.age)


def github_projects(root, filename, minimum, maximum, refresh):
    query = f"uuid filename:{filename} size:{minimum}..{maximum}"
    stamp = f"github-code-{filename}-{minimum}-{maximum}"
    receipt = root / "coverage" / f"{stamp}.json"
    if receipt.is_file():
        existing = json.loads(receipt.read_text())
        if existing["status"] in {"stable", "stale"} or existing.get("child_partitions"):
            return

    def page(number, boundary=False):
        return refresh.read(root / f"{stamp}-{number}.json", lambda: github_search(query, number, "code"), boundary)

    first = page(1, boundary=True)
    count = first["total_count"]
    if (count > 1000 or first["incomplete_results"]) and minimum != maximum:
        midpoint = (minimum + maximum) // 2
        coverage(root, stamp, "split", advertised=count)
        github_projects(root, filename, minimum, midpoint, refresh)
        github_projects(root, filename, midpoint + 1, maximum, refresh)
        return
    last = max(1, min(10, (count + 99) // 100))
    pages = [first]
    for number in range(2, last + 1):
        pages.append(page(number, boundary=number == last))
    status, counts = project_page_observation(pages)
    if status == "capped" and minimum < maximum:
        midpoint = (minimum + maximum) // 2
        coverage(root, stamp, "split", **counts)
        github_projects(root, filename, minimum, midpoint, refresh)
        github_projects(root, filename, midpoint + 1, maximum, refresh)
        return
    coverage(root, stamp, status, **counts, expected_pages=last,
             retry_after=time.time() + refresh.age)


def retry_project_leaves(root, limit):
    candidates = []
    for path in (root / "coverage").glob("github-code-*.json"):
        receipt = json.loads(path.read_text())
        if receipt["status"] == "split" or receipt.get("reconciliation_retry_after", 0) > time.time():
            continue
        partition = receipt["partition"]
        expected = receipt["expected_pages"]
        status, counts = cached_project_observation(root, partition, expected)
        if status == "stable" and receipt.get("retry_after", 0) > time.time():
            continue
        if status == "capped":
            continue  # The regular search subdivides capped ranges.
        score = abs(counts.get("advertised", 0) - counts.get("unique_locations", 0))
        needs_first_observation = receipt["status"] in {"pending_reconciliation", "missing_pages"}
        candidates.append((not needs_first_observation, -score, partition, receipt, status, counts))
    for _, _, partition, receipt, status, counts in sorted(candidates)[:limit]:
        filename, lower, upper = partition.removeprefix("github-code-").rsplit("-", 2)
        query = f"uuid filename:{filename} size:{lower}..{upper}"
        ancestry = {key: receipt[key] for key in ("parent_partition",) if key in receipt}
        fresh = []
        try:
            first = github_search(query, 1, "code")
            fresh.append(first)
            if first["total_count"] <= 1000 and not first["incomplete_results"]:
                fresh.extend(github_search(query, page, "code")
                             for page in range(2, (first["total_count"] + 99) // 100 + 1))
            fresh_status, details = project_page_observation(fresh)
            if fresh_status == "stable":
                for page, payload in enumerate(fresh, 1):
                    target = root / f"{partition}-{page}.json"
                    partial = target.with_suffix(".partial")
                    partial.write_text(json.dumps(payload, ensure_ascii=False))
                    partial.replace(target)
                coverage(root, partition, "stable", **details, expected_pages=len(fresh),
                         retry_after=time.time() + BoundaryRefresh.age, **ancestry)
                continue
            # Failed child fetches leave no cached pages. The prior mismatch lives in the receipt.
            prior_status = receipt.get("retry_observation", {}).get("status") if status == "missing_pages" else status
            unstable_total = (prior_status == fresh_status == "project_count_mismatch"
                              and len(details["page_advertisements"]) > 1)
            if (unstable_total or (ancestry and fresh_status == "capped")) and int(lower) < int(upper):
                midpoint = (int(lower) + int(upper)) // 2
                children = [f"github-code-{filename}-{lower}-{midpoint}",
                            f"github-code-{filename}-{midpoint + 1}-{upper}"]
                for child in children:
                    if not (root / "coverage" / f"{child}.json").is_file():
                        coverage(root, child, "pending_reconciliation", expected_pages=1, parent_partition=partition)
                coverage(root, partition, "split", **counts, expected_pages=receipt["expected_pages"],
                         child_partitions=children, retry_observation={**details, "status": fresh_status,
                             "public_leads_observed": retain_project_leads(root, partition, fresh)}, **ancestry)
                continue
            details["status"] = fresh_status
        except RuntimeError as error:
            details = {"failure": str(error)[:200], "status": "fetch_failed"}
        details["public_leads_observed"] = retain_project_leads(root, partition, fresh)
        coverage(root, partition, "stale" if status == "stable" else status, **counts,
                 expected_pages=receipt["expected_pages"],
                 retained_observed_at=receipt.get("retained_observed_at", receipt["observed_at"]),
                 retry_observation=details, reconciliation_retry_after=time.time() + 21600, **ancestry)


def other_forge(root, forge, refresh):
    from confirm_forges import conditional_page, retry_at, save, save_page

    urls = {
        "gitlab": "https://gitlab.com/api/v4/projects",
        "codeberg": "https://codeberg.org/api/v1/repos/search",
    }
    backoff = root / f"{forge}.retry"
    if backoff.is_file() and float(backoff.read_text()) > time.time():
        raise RuntimeError(f"{forge} discovery waits until {backoff.read_text()} UTC epoch")
    verification_backoff = root / f"{forge}.verify-retry"
    if verification_backoff.is_file() and float(verification_backoff.read_text()) > time.time():
        raise RuntimeError(f"{forge} verification requested a host pause")
    new_pages = 8
    for keyword in (".jl", "julia"):
        page = 1
        last_success = None
        while True:
            fields = (
                {"search": keyword, "simple": "true", "visibility": "public",
                 "order_by": "id", "sort": "asc", "per_page": 50, "page": page}
                if forge == "gitlab" else {"q": keyword, "limit": 50, "page": page}
            )
            url = urls[forge] + "?" + urlencode(fields)

            try:
                path = root / f"{forge}-{keyword}-{page}.json"
                next_path = root / f"{forge}-{keyword}-{page + 1}.json"
                exists = path.is_file()
                revalidate = (exists and refresh.budget > 0 and (page == 1 or not next_path.is_file())
                              and time.time() - path.stat().st_mtime >= refresh.age)
                if not exists and new_pages == 0:
                    coverage(root, f"{forge}-{keyword}", "page_budget_pending", next_page=page,
                             last_success_at=last_success, retry_after=time.time())
                    break
                if not exists:
                    new_pages -= 1
                if revalidate:
                    refresh.budget -= 1
                if not exists or revalidate:
                    payload, headers = conditional_page(url, path)
                    rows = payload if forge == "gitlab" else payload["data"]
                    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                        raise ValueError("Invalid forge search response")
                    save_page(path, payload, url, headers)
                else:
                    payload = json.loads(path.read_text())
                last_success = max(last_success or 0, path.stat().st_mtime)
            except HTTPError as error:
                if error.code == 429:
                    boundary = retry_at(error, time.time())
                    save(backoff, boundary)
                    coverage(root, f"{forge}-{keyword}", "http_429", next_page=page,
                             last_success_at=last_success, retry_after=boundary)
                    raise RuntimeError(f"{forge} returned HTTP 429; next attempt after {int(boundary)} UTC epoch") from error
                coverage(root, f"{forge}-{keyword}", f"http_{error.code}", next_page=page,
                         last_success_at=last_success, retry_after=time.time() + 1800)
                break
            except (URLError, TimeoutError, ValueError, KeyError) as error:
                coverage(root, f"{forge}-{keyword}", type(error).__name__, next_page=page,
                         last_success_at=last_success, retry_after=time.time() + 1800)
                break
            rows = payload if forge == "gitlab" else payload["data"]
            if len(rows) < 50:
                coverage(root, f"{forge}-{keyword}", "terminal_page_observed",
                         terminal_page=page, last_page_rows=len(rows), last_success_at=last_success,
                         retry_after=last_success + refresh.age)
                break
            page += 1
    return all(json.loads((root / "coverage" / f"{forge}-{keyword}.json").read_text())["status"]
               == "terminal_page_observed" for keyword in (".jl", "julia"))


def github_registries(root, archive_dir):
    records = {}
    queries = ('"julia" "registry" in:description fork:false',
               'topic:julia-registry fork:false', '"Julia package registry" in:readme fork:false')
    for index, query in enumerate(queries):
        for page in range(1, 11):
            path = root / f"registry-search-{index}-{page}.json"
            response = cache_json(path, lambda: github_search(query, page))
            for repo in response["items"]:
                records[repo["full_name"]] = repo["default_branch"]
            if len(response["items"]) < 100:
                break
    for name, branch in sorted(records.items()):
        if name == "JuliaRegistries/General":
            continue
        endpoint = f"repos/{name}/contents/Registry.toml"
        resolution = subprocess.run(
            ["gh", "api", endpoint, "--jq", ".sha"], text=True, capture_output=True, timeout=45,
        )
        if resolution.returncode and "HTTP 404" in resolution.stderr:
            continue
        resolution.check_returncode()
        commit = subprocess.check_output(
            ["gh", "api", f"repos/{name}/commits/{branch}", "--jq", ".sha"], text=True, timeout=45,
        ).strip()
        output = archive_dir / f"{name.replace('/', '--')}-{commit}.tar.gz"
        if output.exists():
            continue
        partial = output.with_suffix(".partial")
        with partial.open("wb") as stream:
            subprocess.run(["gh", "api", f"repos/{name}/tarball/{commit}"],
                           stdout=stream, check=True, timeout=90)
        partial.replace(output)
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=["github", "github-code", "github-reconcile", "github-code-reconcile", "gitlab", "gitlab-language", "codeberg", "registries"])
    parser.add_argument("cache", type=Path)
    parser.add_argument("--archives", type=Path)
    parser.add_argument("--refresh-boundaries", type=int, default=0)
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    refresh = BoundaryRefresh(args.refresh_boundaries)
    if args.source == "github":
        today = date.today()
        for year in range(today.year, 2008, -1):
            github_packages(args.cache, date(year, 1, 1), min(today, date(year, 12, 31)), refresh)
    elif args.source == "github-code":
        for filename in ("JuliaProject.toml", "Project.toml"):
            github_projects(args.cache, filename, 0, 384_000, refresh)
    elif args.source == "github-reconcile":
        retry_repository_leaves(args.cache, limit=1)
    elif args.source == "github-code-reconcile":
        retry_project_leaves(args.cache, limit=1)
    elif args.source == "gitlab-language":
        from confirm_forges import gitlab_language
        print(json.dumps(gitlab_language(args.cache), sort_keys=True))
    elif args.source == "registries":
        if args.archives is None:
            parser.error("--archives is required for registries")
        args.archives.mkdir(parents=True, exist_ok=True)
        github_registries(args.cache, args.archives)
    else:
        if not other_forge(args.cache, args.source, refresh):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
