#!/usr/bin/env python3
"""Aggregate 30 days of user package requests by Julia UUID."""
from collections import Counter, defaultdict
import csv
from datetime import date, timedelta
import gzip
from hashlib import file_digest
import json
from pathlib import Path
import sys
from uuid import UUID

source, output = map(Path, sys.argv[1:3])
with source.open("rb") as stream:
    checksum = file_digest(stream, "sha256").hexdigest()
with gzip.open(source, "rt", newline="") as stream:
    dates = {date.fromisoformat(row["date"]) for row in csv.DictReader(stream)
             if row["client_type"] == "user" and row["status"] in {"200", "302"}}
    end = max(dates)
start = end - timedelta(days=29)
recent_start = end - timedelta(days=13)
previous_start = recent_start - timedelta(days=14)
previous_end = recent_start - timedelta(days=1)
totals = Counter()
daily = defaultdict(Counter)
recent, previous = Counter(), Counter()
with gzip.open(source, "rt", newline="") as stream:
    for row in csv.DictReader(stream):
        uuid = UUID(row["package_uuid"])
        if not (uuid.int and row["client_type"] == "user" and row["status"] in {"200", "302"}):
            continue
        day = date.fromisoformat(row["date"])
        count = int(row["request_count"])
        if start <= day <= end:
            if count < 0:
                raise ValueError(f"Negative request count for {uuid} on {day}")
            totals[str(uuid)] += count
            daily[str(uuid)][day] += count
        if recent_start <= day <= end:
            recent[str(uuid)] += count
        elif previous_start <= day <= previous_end:
            previous[str(uuid)] += count

payload = {
    "source": "https://julialang-logs.s3.amazonaws.com/public_outputs/current/package_requests_by_date.csv.gz",
    "sha256": checksum, "start": str(start), "end": str(end), "http_statuses": [200, 302], "counts": totals,
}
days = [start + timedelta(days=offset) for offset in range(30)]
payload["daily_counts"] = {uuid: [counts.get(day) for day in days] for uuid, counts in daily.items()}
if all(previous_start + timedelta(days=offset) in dates for offset in range(28)):
    payload["trend"] = {"start": str(recent_start), "end": str(end),
                        "previous_start": str(previous_start), "previous_end": str(previous_end)}
    payload["trend_counts"] = {uuid: [recent[uuid], previous[uuid]]
                               for uuid in recent.keys() & previous.keys()}
partial = output.with_suffix(".partial")
partial.write_text(json.dumps(payload, sort_keys=True))
partial.replace(output)
print(f"{len(totals)} UUIDs observed, {start} through {end}")
