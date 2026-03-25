#!/usr/bin/env python3
"""Resume only unfinished public discovery passes in the Sandia cache."""
import argparse
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


from confirm_forges import archive_origins

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_root", type=Path)
    args = parser.parse_args()
    root = args.data_root
    if not Path("${DATA_VOLUME}").is_mount() or shutil.disk_usage(root).free < 52_000_000_000:
        print("Waiting for Sandia disk headroom.")
        return
    scripts = Path(__file__).resolve().parent
    refresh = [sys.executable, str(scripts / "refresh_catalog.py"), str(root)]
    with (root / "tmp/catalog-refresh-scheduled.log").open("a") as log:
        subprocess.run(refresh, stdout=log, stderr=subprocess.STDOUT)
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

        # Cached verification progresses independently of remote search pagination.
        for forge in ("gitlab", "codeberg"):
            with (root / "tmp" / f"confirm-{forge}.log").open("a") as log:
                subprocess.run([sys.executable, str(scripts / "confirm_forges.py"), forge,
                                str(cache / "discovery"), str(cache / f"{forge}-projects"),
                                str(root / "catalog.jsonl")], stdout=log, stderr=subprocess.STDOUT)

        with (root / "tmp/resume-gitlab-language.log").open("a") as log:
            subprocess.run([sys.executable, str(scripts / "discover.py"), "gitlab-language",
                            str(cache / "discovery")], stdout=log, stderr=subprocess.STDOUT)

        with (root / "tmp/resume-github.log").open("a") as log:
            subprocess.run([sys.executable, str(scripts / "discover.py"), "github-reconcile", str(cache / "discovery")],
                           stdout=log, stderr=subprocess.STDOUT)
        with (state / "refresh-acquisition.lock").open("a") as acquisition:
            try:
                fcntl.flock(acquisition, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                with (root / "tmp/resume-github-code.log").open("a") as log:
                    subprocess.run([sys.executable, str(scripts / "discover.py"), "github-code-reconcile",
                                    str(cache / "discovery")], stdout=log, stderr=subprocess.STDOUT)

        links = cache / "discovery/linked-repositories.json"
        latest_links = max((path.stat().st_mtime for path in state.glob("linked-discovery-*.json")), default=0)
        if not links.exists() or time.time() - latest_links >= 86400:
            with (root / "tmp/resume-links.log").open("a") as log:
                subprocess.run([sys.executable, str(scripts / "discover_links.py"), str(root), "--refresh"],
                               stdout=log, stderr=subprocess.STDOUT)

        for forge in ("gitlab", "codeberg", "github", "github-code"):
            receipt = state / f"{forge}-discovery.done"
            if receipt.exists() and time.time() - receipt.stat().st_mtime < 86400:
                continue
            steps = [[str(scripts / "discover.py"), forge, str(cache / "discovery"), "--refresh-boundaries", "4"]]
            if forge == "github":
                steps.extend([
                    [str(scripts / "confirm_github.py"), str(root / "registry-v3.jsonl"),
                     str(cache / "discovery"), str(cache / "github-projects"),
                     "--legacy", str(scripts.parent / "data" / "packages.csv")],
                    [str(scripts / "github_readmes.py"), str(cache / "github-registered"),
                     str(cache / "github-readmes")],
                ])
            elif forge == "github-code":
                steps.append([str(scripts / "confirm_github.py"), str(root / "registry-v3.jsonl"),
                              str(cache / "discovery"), str(cache / "github-code-projects"), "--code-paths"])
            with (root / "tmp" / f"resume-{forge}.log").open("a") as log:
                for step in steps:
                    if shutil.disk_usage(root).free < 52_000_000_000:
                        return
                    if subprocess.run([sys.executable, *step], stdout=log, stderr=subprocess.STDOUT).returncode:
                        break
                else:
                    receipt.write_text(datetime.now(timezone.utc).isoformat() + "\n")
            with (root / "tmp/catalog-refresh-scheduled.log").open("a") as log:
                subprocess.run(refresh, stdout=log, stderr=subprocess.STDOUT)
        with (root / "tmp/fetch-label-evidence.log").open("a") as log:
            subprocess.run([sys.executable, str(scripts / "fetch_label_evidence.py"), str(root), "--limit", "200"],
                           stdout=log, stderr=subprocess.STDOUT)
        if (root / "scheduled-mirror.json").is_file() and (root / "tmp/scheduled-mirror-run.log").is_file():
            with (root / "tmp/release-trees.log").open("a") as log:
                subprocess.run([sys.executable, str(scripts / "recover_release_trees.py"), str(root), "--limit", "20", "--mirror-fallback"],
                               stdout=log, stderr=subprocess.STDOUT)
        if (root / "catalog.jsonl").is_file():
            with (root / "tmp/release-ci.log").open("a") as log:
                subprocess.run([sys.executable, str(scripts / "release_ci.py"), str(root),
                                str(root / "catalog.jsonl"), "--limit", "20"], stdout=log, stderr=subprocess.STDOUT)


if __name__ == "__main__":
    main()
