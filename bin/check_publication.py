#!/usr/bin/env python3
"""Check local publisher receipts without starting a refresh or contacting a provider."""
import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

GENERAL = "23338594-aafe-5451-b93e-139f81909106"


def read(path):
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError(f"Invalid {path.name}")
    return data


def replay_identity(publication, snapshot, corpus):
    # Passage catch-up can change search results without changing the catalog.
    measured = json.dumps(corpus, sort_keys=True, separators=(",", ":")).encode()
    return {"snapshot": snapshot, "loaded_at": publication.get("loaded_at"),
            "rails_projection_sha256": publication.get("rails_projection_sha256"),
            "passage_sha256": sha256(measured).hexdigest()}


def valid_replay(receipt, identity):
    result = receipt.get("result")
    if (receipt.get("exit_code") != 0 or receipt.get("identity") != identity or
            not isinstance(result, dict) or result.get("snapshot") != identity["snapshot"]):
        return False
    rows = result.get("results")
    if not isinstance(rows, list) or len(rows) != 40:
        return False
    queries = {row["query"] for row in rows if isinstance(row, dict) and isinstance(row.get("query"), str)
               and row["query"].strip() and isinstance(row.get("matches"), list)}
    if len(queries) != len(rows):
        return False
    summary = result.get("summary")
    return (isinstance(summary, dict) and summary.get("queries") == 40 and
            summary.get("identity_total") == summary.get("identity_top_one") == 10 and
            summary.get("task_total") == 14 and type(summary.get("task_top_five")) is int and
            7 <= summary["task_top_five"] <= 14)


def check(root, now, *, verify_files=False):
    maintenance = root / "maintenance"
    publication = maintenance / "catalog-refresh.json"
    current = read(publication)
    pin = current["catalog_sha256"]
    if not re.fullmatch(r"[a-f0-9]{64}", pin):
        raise ValueError("Invalid catalog digest")
    folder = root / "snapshots" / pin
    if verify_files:
        from catalog_snapshots import digest, verify_snapshot
        verify_snapshot(folder, pin)
        if digest(root / "catalog.jsonl.gz") != pin:
            raise ValueError("Published archive differs from the snapshot")
    manifest = read(folder / "manifest-compact.json")
    coverage = read(folder / "coverage.json")
    generation = manifest["registry_generation"]
    if not re.fullmatch(r"[a-f0-9]{64}", generation) or coverage["registry_refresh"]["active_generation"] != generation:
        raise ValueError("Coverage registry generation does not match")
    count = manifest["packages"]
    if (manifest["snapshot"] != pin or coverage["catalog_revision"] != pin or
            type(count) is not int or count < 1 or coverage["catalog_uuids"] != count or
            (root / "catalog.sha256").read_text().split() != [pin, "catalog.jsonl.gz"]):
        raise ValueError("Catalog, manifest and coverage disagree")

    def fresh(stamp, hours):
        age = now - datetime.fromisoformat(stamp)
        return timedelta(minutes=-5) <= age <= timedelta(hours=hours)

    feed = read(maintenance / "general-feed.json")
    general = feed["sources"][GENERAL]
    problems = []
    if (maintenance / "catalog-commit.json").exists():
        problems.append("Catalog commit incomplete")
    if (general["outcome"] not in ("unchanged", "verified_archive") or
            general["observed_head"] != general["commit"] or not fresh(general["checked_at"], 24)):
        problems.append("General check failed or stale")
    tail = read(maintenance / "passage-tail.json")
    corpus = coverage.get("passage_corpus") or {}
    if corpus.get("catalog_revision") != pin or corpus.get("refresh_status") or corpus.get("current_passages", 0) <= 0:
        problems.append("Current passage counts missing")
    if (tail["snapshot"], tail["registry_generation"], tail["state"]) != (pin, generation, "complete"):
        problems.append("Passage refresh incomplete")
    daily = max((maintenance / "catalog-daily").glob("????-??-??.json"), default=None)
    if not daily:
        raise ValueError("Missing daily publication")
    receipt = read(daily)
    if (receipt["snapshot"], receipt["registry_generation"], receipt["catalog_uuids"]) != (pin, generation, count):
        problems.append("Daily publication does not match")
    if not fresh(receipt["observed_at"], 3):
        problems.append("Publisher heartbeat overdue")
    replay = read(maintenance / "search-replay.json")
    identity = replay_identity(current, pin, corpus)
    if not valid_replay(replay, identity):
        problems.append("Search replay failed or does not match")
    if read(publication) != current:
        raise ValueError("Publication changed during check")
    return {"snapshot": pin, "packages": count, "registry_generation": generation,
            "registry_input_differs": feed["active"] != generation,
            "publisher_checked_at": receipt["observed_at"], "general_checked_at": general["checked_at"],
            "problems": problems}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--verify-files", action="store_true", help="Check all immutable catalog and feed files")
    args = parser.parse_args()
    try:
        result = check(args.root, datetime.now(timezone.utc), verify_files=args.verify_files)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"Cannot verify publication: {error}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(result, sort_keys=True))
    sys.exit(1 if result["problems"] else 0)
