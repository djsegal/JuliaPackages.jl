#!/usr/bin/env python3
"""Summarize twelve complete UTC weeks of default-branch history from bare mirrors."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit


def observe(mirror, destination, *, weekly_sweep=False):
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = today - timedelta(days=today.weekday())
    start = end - timedelta(weeks=12)
    path = destination / (mirror.stem + ".json")
    prior = json.loads(path.read_text()) if path.exists() else {}
    same_week = prior.get("end_exclusive") == str(end.date())
    if weekly_sweep and same_week:
        return
    git = ["git", "-C", str(mirror)]
    source = subprocess.check_output(git + ["config", "--local", "--get", "remote.origin.url"],
                                     text=True, timeout=10).strip().rstrip("/").removesuffix(".git")
    url = urlsplit(source)
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment
            or sha256(source.encode()).hexdigest() != mirror.stem):
        raise ValueError("Mirror origin does not match the public receipt key")
    revision = subprocess.check_output(git + ["rev-parse", "--verify", "HEAD"], text=True, timeout=10).strip()
    if same_week and prior.get("revision") == revision:
        return
    log = subprocess.check_output(
        git + ["log", "--format=%ct", f"--since-as-filter={start.isoformat()}", revision, "--"],
        text=True, timeout=90,
    )
    dates = Counter()
    for unix_time in log.splitlines():
        timestamp = datetime.fromtimestamp(int(unix_time), timezone.utc)
        if start <= timestamp < end:
            dates[(timestamp - start).days // 7] += 1
    result = {
        "source": source, "revision": revision, "start": str(start.date()), "end_exclusive": str(end.date()),
        "observed_at": now.isoformat(timespec="seconds"),
        "weekly_commits": [dates[index] for index in range(12)],
    }
    with NamedTemporaryFile(mode="w", dir=destination, delete=False) as stream:
        json.dump(result, stream)
    Path(stream.name).replace(path)


def main(root, limit=None):
    destination = root / "repository-activity"
    destination.mkdir(exist_ok=True)
    with (destination / "sweep.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        sweep(root, destination, limit)


def sweep(root, destination, limit):
    failures = destination / "retry.json"
    retry = json.loads(failures.read_text()) if failures.is_file() else {}
    now = time.time()
    retry = {key: after for key, after in retry.items() if after > now}
    week_end = datetime.now(timezone.utc).date()
    week_end -= timedelta(days=week_end.weekday())
    unregistered_limit = min(limit, max(1, limit // 4)) if limit else 0
    for folder, quota in (("repos", None if limit is None else limit - unregistered_limit),
                          ("repos-unregistered", None if limit is None else unregistered_limit)):
        attempted = 0
        for mirror in sorted((root / folder).glob("*.git")):
            if quota is not None and attempted >= quota:
                break
            if not re.fullmatch(r"[a-f0-9]{64}", mirror.stem) or mirror.stem in retry:
                continue
            path = destination / (mirror.stem + ".json")
            try:
                if path.is_file() and json.loads(path.read_text()).get("end_exclusive") == str(week_end):
                    continue
                attempted += 1
                observe(mirror, destination, weekly_sweep=True)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"{mirror.name}: {type(error).__name__}", file=sys.stderr)
                retry[mirror.stem] = now + 86400
    with NamedTemporaryFile(mode="w", dir=destination, delete=False) as stream:
        json.dump(retry, stream)
    Path(stream.name).replace(failures)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
