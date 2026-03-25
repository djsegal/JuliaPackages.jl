"""Refresh the public PkgEvalFarm daily report, keeping the last valid run."""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

RUN_ROOT = "https://pkgeval.s3.us-east-2.amazonaws.com/runs"
MAX_BYTES = 4 * 1024 * 1024
STATUSES = {"test", "fail", "skip", "crash", "kill"}
CONDITIONAL = {"ETag": "If-None-Match", "Last-Modified": "If-Modified-Since"}
RECHECK = timedelta(hours=4)


def report_url(run):
    return f"{RUN_ROOT}/{run}/report/daily.json"


def read_report(body, expected_date=None):
    if len(body) > MAX_BYTES:
        raise ValueError("report exceeds byte limit")
    report = json.loads(body)
    if not isinstance(report, dict) or not isinstance(report.get("date"), str):
        raise ValueError("invalid report header")
    reported_date = date.fromisoformat(report["date"]).isoformat()
    build = report.get("build")
    if (report["date"] != reported_date or report.get("run") != f"daily-{reported_date}"
            or (expected_date and expected_date != reported_date)
            or not isinstance(build, dict) or build.get("repo") != "JuliaLang/julia"
            or not isinstance(build.get("sha"), str) or not re.fullmatch(r"[a-f0-9]{40}", build["sha"])):
        raise ValueError("invalid daily run or Julia build")
    tests = report.get("tests")
    if not isinstance(tests, dict) or not tests:
        raise ValueError("missing daily test rows")
    for row in tests.values():
        if (not isinstance(row, dict) or not isinstance(row.get("status"), str) or row["status"] not in STATUSES
                or "version" not in row or not isinstance(row["version"], (str, type(None)))
                or not isinstance(row.get("reason"), (str, type(None)))
                or type(row.get("duration")) not in (int, float) or not 0 <= row["duration"] < math.inf):
            raise ValueError("invalid daily test row")
    return report


def read_bounded(path):
    with path.open("rb") as stream:
        return stream.read(MAX_BYTES + 1)


def atomic_write(path, body):
    partial = path.with_suffix(".partial")
    partial.write_bytes(body)
    partial.replace(path)


def retain(raw, body, run):
    digest = sha256(body).hexdigest()
    archive = raw / f"{run}-{digest}.json"
    if not archive.is_file():
        atomic_write(archive, body)
    return digest


def refresh(root, now=None):
    now = now or datetime.now(timezone.utc)
    raw = root / "raw/pkgeval"
    raw.mkdir(parents=True, exist_ok=True)
    current = raw / "daily.json"
    try:
        current_body = read_bounded(current)
        current_report = read_report(current_body)
    except (OSError, ValueError):
        current_report = None
    current_hash = retain(raw, current_body, current_report["run"]) if current_report else None
    for day in (now.date(), now.date() - timedelta(days=1)):
        requested = day.isoformat()
        if current_report and current_report["date"] > requested:
            break
        run = f"daily-{requested}"
        record_path = raw / f"{run}-check.json"
        try:
            prior = json.loads(record_path.read_text())
            checked_recently = now - datetime.fromisoformat(prior["checked_at"]) < RECHECK
        except (OSError, ValueError, KeyError, TypeError):
            prior, checked_recently = {}, False
        if checked_recently:
            continue
        cached = bool(current_report and current_report["run"] == run and current_hash == prior.get("sha256"))
        headers = {"User-Agent": "JuliaPackages catalog refresh"}
        if cached:
            headers.update({request: prior[key] for key, request in CONDITIONAL.items() if key in prior})
        check = {"run": run, "date": requested, "source": report_url(run), "checked_at": now.isoformat()}
        if cached:
            check.update({key: prior[key] for key in (*CONDITIONAL, "sha256", "julia_build_sha", "bytes", "rows") if key in prior})
        try:
            with urlopen(Request(check["source"], headers=headers), timeout=10) as response:
                body = response.read(MAX_BYTES + 1)
                report = read_report(body, requested)
                digest = retain(raw, body, run)
                if digest != current_hash:
                    atomic_write(current, body)
                check = {**check, "status": response.status, "sha256": digest, "bytes": len(body),
                         "rows": len(report["tests"]), "julia_build_sha": report["build"]["sha"]}
                for key in CONDITIONAL:
                    check.pop(key, None)
                    if key in response.headers:
                        check[key] = response.headers[key]
        except HTTPError as error:
            check["status"] = error.code
            error.close()
        except (URLError, OSError, ValueError) as error:
            check["status"] = type(error).__name__
        atomic_write(record_path, (json.dumps(check, sort_keys=True) + "\n").encode())
        if check["status"] == 200 or (check["status"] == 304 and cached):
            break
