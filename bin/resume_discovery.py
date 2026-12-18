#!/usr/bin/env python3
"""Resume only unfinished public discovery passes in the Sandia cache."""
import argparse
from datetime import date, datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


from confirm_forges import archive_origins
from discover import BoundaryRefresh, coverage, github_search, missing_page_numbers, repository_page_counts, repository_query
from mirror_activity import main as refresh_activity
from refresh_catalog import refresh_sources

REPOSITORY_PARTITION = re.compile(r"github-(\d{4}-\d\d-\d\d)-(\d{4}-\d\d-\d\d)"
                                  r"(?:-size-(\d+)-(\d+|over))?(?:-second-(\d+)-(\d+))?")

def discovery_registry(root):
    feed = root / "maintenance/general-feed.json"
    generation = json.loads(feed.read_text()).get("active") if feed.is_file() else None
    if generation:
        return root / "registry-current" / generation / "registry.jsonl"
    return root / "registry-v3.jsonl"


def refresh_linked_sources(root, scripts, cache, state):
    links = cache / "discovery/linked-repositories.json"
    latest_links = max((path.stat().st_mtime for path in state.glob("linked-discovery-*.json")), default=0)
    if links.exists() and time.time() - latest_links < 86400:
        return False
    previous = links.stat().st_mtime_ns if links.is_file() else None
    with (root / "tmp/resume-links.log").open("a") as log:
        result = subprocess.run([sys.executable, str(scripts / "discover_links.py"), str(root), "--refresh"],
                                stdout=log, stderr=subprocess.STDOUT)
        if result.returncode == 0 and links.is_file() and links.stat().st_mtime_ns != previous:
            subprocess.run([sys.executable, str(scripts / "confirm_github.py"), str(discovery_registry(root)),
                            str(cache / "discovery"), str(cache / "github-projects"), "--linked-only"],
                           stdout=log, stderr=subprocess.STDOUT)
    return True


def reconcile_repository_partition(cache, state):
    """Refresh one due terminal GitHub partition without replacing sound cached evidence on failure."""
    now = time.time()
    weekly = state / "weekly-github"
    weekly.mkdir(exist_ok=True)
    candidates = []
    for path in (cache / "coverage").glob("github-*.json"):
        match = REPOSITORY_PARTITION.fullmatch(path.stem)
        if not match:
            continue
        row = json.loads(path.read_bytes())
        if row["status"] != "pages_observed":
            continue
        receipt = weekly / path.name
        prior = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
        first = cache / f"{path.stem}-1.json"
        last = cache / f"{path.stem}-{row['expected_pages']}.json"
        retained = min((page.stat().st_mtime if page.is_file() else 0) for page in (first, last))
        missing = missing_page_numbers(cache, path.stem, row["expected_pages"])
        previous = 0 if missing else max(retained, prior.get("verified_at", 0))
        if previous + BoundaryRefresh.age <= now and prior.get("retry_after", 0) <= now:
            candidates.append((previous, path.stem, match, receipt, prior))
    if not candidates:
        return
    _, partition, match, receipt, prior = min(candidates)
    start, end, lower, upper, first_second, last_second = match.groups()
    sizes = (int(lower), None if upper == "over" else int(upper)) if lower else None
    seconds = (int(first_second), int(last_second)) if first_second else None
    query = repository_query(date.fromisoformat(start), date.fromisoformat(end), sizes, seconds)
    report = {**prior, "attempted_at": now, "retry_after": now + 21600}
    try:
        first = github_search(query, 1)
        pages = [first]
        if first["total_count"] <= 1000 and not first["incomplete_results"]:
            pages.extend(github_search(query, page) for page in range(2, (first["total_count"] + 99) // 100 + 1))
        complete, counts = repository_page_counts(pages)
        report.update(status="pages_observed" if complete else "repository_count_mismatch", counts=counts)
        if complete:
            for page, payload in enumerate(pages, 1):
                target = cache / f"{partition}-{page}.json"
                partial = target.with_suffix(".partial")
                partial.write_text(json.dumps(payload, ensure_ascii=False))
                partial.replace(target)
            coverage(cache, partition, "pages_observed", **counts, expected_pages=len(pages),
                     retry_after=now + BoundaryRefresh.age)
            report["verified_at"] = now
            report.pop("error", None)
    except (OSError, KeyError, ValueError, RuntimeError) as error:
        report.update(status="fetch_failed", error=str(error)[:200])
    partial = receipt.with_suffix(".partial")
    partial.write_text(json.dumps(report, sort_keys=True) + "\n")
    partial.replace(receipt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    args = parser.parse_args()
    root = args.data_root
    if not root.is_dir() or shutil.disk_usage(root).free < 52_000_000_000:
        print("Waiting for data disk headroom.")
        return
    scripts = Path(__file__).resolve().parent
    # The independent catalog refresh publishes retained discovery evidence.
    running = subprocess.run(
        ["pgrep", "-f", r"[/]JuliaPackages\.jl/bin/(discover\.py|confirm_github\.py|github_readmes\.py|confirm_forges\.py|fetch_label_evidence\.py)"],
        capture_output=True,
    )
    if running.returncode == 0:
        print("An acquisition pass is already running.")
        return

    cache, state = root / "raw", root / "maintenance"
    os.environ.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    with (state / "discovery.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return

        archive_origins(cache / "discovery")
        linked_started = refresh_linked_sources(root, scripts, cache, state)

        # Search first so verification cannot spend a newly opened rate-limit window.
        for forge in ("gitlab", "codeberg"):
            receipt = state / f"{forge}-discovery.done"
            if not receipt.is_file() or time.time() - receipt.stat().st_mtime >= 86400:
                with (root / "tmp" / f"resume-{forge}.log").open("a") as log:
                    result = subprocess.run([sys.executable, str(scripts / "discover.py"), forge,
                                             str(cache / "discovery"), "--refresh-boundaries", "4"],
                                            stdout=log, stderr=subprocess.STDOUT)
                if result.returncode == 0:
                    receipt.write_text(datetime.now(timezone.utc).isoformat() + "\n")

        with (root / "tmp/resume-gitlab-language.log").open("a") as log:
            subprocess.run([sys.executable, str(scripts / "discover.py"), "gitlab-language",
                            str(cache / "discovery")], stdout=log, stderr=subprocess.STDOUT)

        for forge in ("gitlab", "codeberg"):
            with (root / "tmp" / f"confirm-{forge}.log").open("a") as log:
                subprocess.run([sys.executable, str(scripts / "confirm_forges.py"), forge,
                                str(cache / "discovery"), str(cache / f"{forge}-projects"),
                                str(root / "catalog.jsonl")], stdout=log, stderr=subprocess.STDOUT)

        with (root / "tmp/resume-github.log").open("a") as log:
            subprocess.run([sys.executable, str(scripts / "discover.py"), "github-reconcile", str(cache / "discovery")],
                           stdout=log, stderr=subprocess.STDOUT)
        try:
            reconcile_repository_partition(cache / "discovery", state)
        except (OSError, ValueError) as error:
            print(f"Weekly GitHub partition reconciliation failed: {error}", flush=True)
        with (state / "refresh-acquisition.lock").open("a") as acquisition:
            try:
                fcntl.flock(acquisition, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                refresh_sources(root)
                with (root / "tmp/resume-github-code.log").open("a") as log:
                    subprocess.run([sys.executable, str(scripts / "discover.py"), "github-code-reconcile",
                                    str(cache / "discovery")], stdout=log, stderr=subprocess.STDOUT)

        if not linked_started:
            refresh_linked_sources(root, scripts, cache, state)

        registry = discovery_registry(root)
        for forge in ("github", "github-code"):
            receipt = state / f"{forge}-discovery.done"
            if receipt.exists() and time.time() - receipt.stat().st_mtime < 86400:
                continue
            steps = [[str(scripts / "discover.py"), forge, str(cache / "discovery"), "--refresh-boundaries", "4"]]
            if forge == "github":
                steps.extend([
                    [str(scripts / "confirm_github.py"), str(registry),
                     str(cache / "discovery"), str(cache / "github-projects"),
                     "--legacy", str(scripts.parent / "data" / "packages.csv")],
                    [str(scripts / "github_readmes.py"), str(cache / "github-registered"),
                     str(cache / "github-readmes")],
                ])
            elif forge == "github-code":
                steps.append([str(scripts / "confirm_github.py"), str(registry),
                              str(cache / "discovery"), str(cache / "github-code-projects"), "--code-paths"])
            with (root / "tmp" / f"resume-{forge}.log").open("a") as log:
                for step in steps:
                    if shutil.disk_usage(root).free < 52_000_000_000:
                        return
                    if subprocess.run([sys.executable, *step], stdout=log, stderr=subprocess.STDOUT).returncode:
                        break
                else:
                    receipt.write_text(datetime.now(timezone.utc).isoformat() + "\n")
        with (root / "tmp/fetch-label-evidence.log").open("a") as log:
            subprocess.run([sys.executable, str(scripts / "fetch_label_evidence.py"), str(root), "--limit", "200"],
                           stdout=log, stderr=subprocess.STDOUT)
        if (root / "scheduled-mirror.json").is_file() and (root / "tmp/scheduled-mirror-run.log").is_file():
            with (root / "tmp/release-trees.log").open("a") as log:
                subprocess.run([sys.executable, str(scripts / "recover_release_trees.py"), str(root), "--limit", "20", "--mirror-fallback"],
                               stdout=log, stderr=subprocess.STDOUT)
        with (root / "tmp/registered-release-tags.log").open("a") as log:
            subprocess.run([sys.executable, str(scripts / "release_tags.py"), str(root)],
                           stdout=log, stderr=subprocess.STDOUT)
        if (root / "catalog.jsonl").is_file():
            with (root / "tmp/release-ci.log").open("a") as log:
                subprocess.run([sys.executable, str(scripts / "release_ci.py"), str(root),
                                str(root / "catalog.jsonl"), "--limit", "20"], stdout=log, stderr=subprocess.STDOUT)
        if (root / "SPACE_READY").is_file():
            refresh_activity(root, limit=24)


if __name__ == "__main__":
    main()
