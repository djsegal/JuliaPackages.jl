"""Classify exact census roots and record outcomes that require no build."""

from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import tomllib

from census_full import coordinate, sync_receipt

NO_USE = "not_built_no_observed_use"
EXERCISED = "exercised_by_dependent"
MACOS = "arm64 macOS laptop"
ANVIL = "x86_64 linux anvil"
RESERVATION_SCOPE = "all_registry_generations"


def downloads(root):
    data = json.loads((root / "downloads.json").read_bytes())
    window = {field: date.fromisoformat(data[field]).isoformat() for field in ("start", "end")}
    if date.fromisoformat(window["end"]) < date.fromisoformat(window["start"]):
        raise ValueError("Invalid package-server observation window")
    counts = data["counts"]
    if any(type(count) is not int or count < 0 for count in counts.values()):
        raise ValueError("Invalid package-server request count")
    return window, counts


def tier(count):
    return 1 if count >= 100 else 2 if count else 3


def family(result):
    """Outcome status, with its reason code when the status alone is too coarse."""
    code = result.get("reason_code")
    if result["status"] == "coverage_gap" and not code:
        # Retained capsules predate these stable codes. Keep raw errors out of the report.
        reason = result.get("reason") or ""
        if reason == "sealed input allocation limit":
            code = "sealed_input_allocation_limit"
        elif isinstance(reason, str) and reason.endswith(": missing project declaration"):
            code = "missing_project_declaration"
    return f"{result['status']}: {code}" if code and result["status"] != "verified" else result["status"]


def platform(receipt):
    return receipt.get("platform") or MACOS


def dependent_matches(root, path, receipt, wrappers, seen):
    """Match only exact publisher identities in checksum-bound installed manifests."""
    system = platform(receipt)
    if not any(system not in seen.get(coordinate(row), {}) for row in wrappers.values()):
        return
    receipt_sha = None
    for result in receipt["results"]:
        if result["status"] != "verified":
            continue
        checksum = result.get("phases", {}).get("install", {}).get("manifest_after")
        if not checksum or not result.get("job"):
            continue
        manifest = (path.parent / result["job"] / "Manifest.toml").resolve()
        if not manifest.is_relative_to(path.parent.resolve()) or not manifest.is_file():
            continue
        body = manifest.read_bytes()
        if sha256(body).hexdigest() != checksum:
            raise ValueError(f"Installed manifest checksum mismatch: {manifest}")
        authority = receipt["registry_archive"]["uuid"]
        registries = {item["uuid"]: item["registry"] for item in result.get("registry_authorities", ())}
        dependent = result["request"]
        for name, entries in tomllib.loads(body.decode()).get("deps", {}).items():
            if not name.endswith("_jll"):
                continue
            for entry in entries:
                uuid = entry["uuid"]
                row = wrappers.get((uuid, registries.get(uuid, authority), entry.get("version"),
                                    entry.get("git-tree-sha1")))
                if not row or row["name"] != name or dependent["uuid"] == uuid:
                    continue
                key = coordinate(row)
                systems = seen.setdefault(key, {})
                if system in systems:
                    continue
                receipt_sha = receipt_sha or sha256(path.read_bytes()).hexdigest()
                systems[system] = dict(request=row, status=EXERCISED, platform=system, dependent=dependent,
                                       dependent_receipt=str(path.relative_to(root)),
                                       dependent_receipt_sha256=receipt_sha, manifest_sha256=checksum)
                yield systems[system]


def reservation_path(root, active):
    return root / "build-census/anvil" / active / "reserved.json"


def reservation_paths(root):
    return sorted((root / "build-census/anvil").glob("*/reserved.json"))


def reserved_roots(root):
    keys = set()
    for path in reservation_paths(root):
        try:
            plan = json.loads(path.read_bytes())
        except FileNotFoundError:
            continue
        keys.update(coordinate(row) for chunk in plan["chunks"] for shard in chunk for row in shard["rows"])
    return keys


def ledger_dir(root):
    return root / "build-census/tier-outcomes"


def synthetic_results(root, rows, window):
    candidates = {coordinate(row) for row in rows}
    states = defaultdict(dict)
    for path in sorted(ledger_dir(root).glob("*.json")):
        receipt = json.loads(path.read_bytes())
        for row in receipt["results"]:
            if row["status"] == NO_USE and row["window"] != window:
                continue
            key = coordinate(row["request"])
            system = row.get("platform")
            if key not in candidates:
                continue
            if system in states[key]:
                raise ValueError(f"Duplicate census policy outcome for {key} on {system}")
            states[key][system] = {**row, "observed_at": receipt["observed_at"]}
    return states


def new_outcomes(rows, window, counts, states, built, matches):
    yield from matches
    for row in rows:
        key = coordinate(row)
        if tier(counts.get(row["uuid"], 0)) == 3 and not states.get(key) and key not in built:
            yield dict(request=row, status=NO_USE, window=window, requests=0)


def append_outcomes(root, results):
    """Publish a complete immutable receipt while holding the census lock."""
    if not results:
        return
    body = json.dumps({"observed_at": datetime.now(timezone.utc).isoformat(), "results": results},
                      sort_keys=True).encode() + b"\n"
    directory = ledger_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (sha256(body).hexdigest() + ".json")
    with NamedTemporaryFile(dir=directory) as staging:
        staging.write(body)
        staging.flush()
        os.link(staging.name, target)
        sync_receipt(target)
    return json.loads(body)["observed_at"]


def details(rows, window, counts, states, builds, build_times, policy_times, families=None, generations=None):
    by_tier = {str(number): Counter() for number in (1, 2, 3)}
    tier_outcomes = {str(number): Counter() for number in (1, 2, 3)}
    tier_generations = {str(number): Counter() for number in (1, 2, 3)}
    by_platform = defaultdict(Counter)
    tier_one_times = []
    wrappers = Counter()
    for row in rows:
        key = coordinate(row)
        number = tier(counts.get(row["uuid"], 0))
        bucket = by_tier[str(number)]
        bucket["eligible"] += 1
        policies = states.get(key, {})
        outcomes = builds.get(key, {})
        for system in outcomes.keys() | (policies.keys() - {None}):
            # Preserve a measured build as the platform outcome when both forms exist.
            status = outcomes[system] if system in outcomes else EXERCISED
            by_platform[system][status] += 1
        exercised = bool(policies.keys() - {None})
        if row["name"].endswith("_jll"):
            wrappers["eligible"] += 1
            wrappers["exercised_by_dependent"] += exercised
        bucket[NO_USE] += None in policies
        bucket[EXERCISED] += exercised
        if outcomes:
            # Same choice as the campaign status: a verified platform outcome wins.
            system = min(outcomes, key=lambda name: outcomes[name] != "verified")
            bucket["verified"] += outcomes[system] == "verified"
            tier_outcomes[str(number)][(families or {}).get(key, {}).get(system, outcomes[system])] += 1
            tier_generations[str(number)][(generations or {}).get(key, {}).get(system) or "unrecorded"] += 1
        elif exercised or None in policies:
            tier_outcomes[str(number)][EXERCISED if exercised else NO_USE] += 1
        timestamps = list(build_times.get(key, {}).values()) + list(policy_times.get(key, {}).values())
        done = bool(outcomes or exercised or (number == 3 and None in policies))
        bucket["done" if done else "pending"] += 1
        if number == 1 and done and timestamps:
            tier_one_times.append(min(timestamps))
    tier_one = by_tier["1"]
    completed = (max(tier_one_times).isoformat()
                 if tier_one["eligible"] and len(tier_one_times) == tier_one["eligible"] else None)
    return dict(observation_window=window, tiers=by_tier, platforms=dict(by_platform), jll=dict(wrappers),
                tier_1_completed_at=completed, tier_outcomes=tier_outcomes, tier_generations=tier_generations)
