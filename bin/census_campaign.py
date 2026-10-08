"""Drain the active exact build queue in download and dependent order."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import mkdtemp
from time import monotonic, sleep

from build_census import AllocationError, GENERAL, build_priority, build_targets, jobs, julia_count, registry_fingerprint, registry_snapshot
from census_capsule import (COVERAGE_POLICY, CURRENT_FULL_REGISTRY_SCOPE, JOB_DISK_LIMIT, MAX_SOURCE_CLOSURE,
                            SOURCE_BUDGET, JuliaSlotBusy, run, scratch_lock)
import census_tiers as tiers
from census_full import all_receipt_paths, coordinate, sync_receipt
from census_general import generation
from census_packed import BuildPaused, LAPTOP_FLOOR, SCRATCH_ROOT, laptop_ready, pause_active
from registry_census import fixture_registries
from runtime_projection import receipt_paths
from storage_guard import STOP_AT


CAMPAIGN = Path("build-census/campaign-1377zzzs")
THROUGHPUT = Path(__file__).resolve().parents[1] / "docs/evidence/1377zzzs/throughput.tsv"
MAX_SHARDS = 2


def atomic_text(path, text):
    partial = path.with_suffix(".partial")
    partial.write_text(text)
    partial.replace(path)


def plan(root, active):
    snapshot = root / "registry-current" / active
    if not (snapshot / "ready").is_file():
        raise ValueError(f"Active registry snapshot is incomplete: {active}")
    census = snapshot / "registry.jsonl"
    requested = list(jobs(snapshot / "build.tsv"))
    excluded = fixture_registries()
    targets = build_targets(census, requested, excluded)
    registries = registry_snapshot(census, excluded)
    priority = build_priority(root, snapshot / "dependencies.tsv")
    rows = [dict(name=name, uuid=uuid, version=version, tree=targets[uuid]["tree"],
                 registry_uuid=targets[uuid]["registry"]) for name, uuid, version in requested if uuid in targets]
    return sorted(rows, key=lambda row: (*priority(row["uuid"]), row["uuid"])), registries


def recorded_outcome(row):
    if (row.get("reason") in {"Julia slot busy", "disk_floor"}
            or row.get("status") in {"disk_floor", "deferred_heavy_closure"}):
        return False
    guarded = [row.get("resolver", {}), *row.get("phases", {}).values()]
    return all(phase.get("status") not in {"julia_limit", "disk_floor"} for phase in guarded)


class LedgerConflict(RuntimeError):
    pass


def build_receipts(root):
    paths = [*receipt_paths(root / "build-census/offline-general"), *all_receipt_paths(root),
             *(root / CAMPAIGN).glob("*/attempts/*/receipt.json"),
             *(root / "build-census/anvil").glob("*/attempts/*/receipt.json")]
    return sorted(set(paths))


def prior_results(root, active, candidates, heavy=None, *, per_platform=False, visit=None, first=None):
    outcomes = {}
    windows = defaultdict(list)
    for path in build_receipts(root):
        body = path.read_bytes()
        receipt = json.loads(body)
        if receipt.get("fence") != "loopback_denied_source_read_only_sibling_denied":
            continue
        system = tiers.platform(receipt)
        admitted = set()
        observed = receipt.get("observed_at")
        end = datetime.fromisoformat(observed).timestamp() if observed else path.stat().st_mtime
        started = receipt.get("started_at")
        start = (datetime.fromisoformat(started).timestamp() if started else
                 end - receipt.get("wall_seconds", 0) - receipt.get("setup_seconds", 0))
        fingerprint = sha256(body).digest()
        authority = receipt.get("alternate_registry_archive") or receipt["registry_archive"]
        for result in receipt["results"]:
            row = result["request"]
            key = coordinate({**row, "registry_uuid": row.get("registry_uuid", authority["uuid"])})
            if key not in candidates:
                continue
            identity = (key, system)
            if identity in admitted:
                raise LedgerConflict(f"Duplicate census root {key} in {path}")
            admitted.add(identity)
            active_result = (result.get("registry_generation") or receipt.get("registry_generation")) == active
            if heavy is not None and system == tiers.MACOS and active_result and (
                    needs_coverage_retry(result)
                    or result.get("closure", {}).get("publisher_sources", 0) > MAX_SOURCE_CLOSURE):
                heavy.add(key)
            for other_start, other_end, other_path, other_fingerprint in windows[identity]:
                if fingerprint != other_fingerprint and max(start, other_start) < min(end, other_end):
                    raise LedgerConflict(f"Census admission race for {row['name']} {key}: {other_path}, {path}")
            windows[identity].append((start, end, path, fingerprint))
            if not recorded_outcome(result):
                continue
            if result["status"] == "verified" or active_result:
                # The latest applicable terminal receipt wins, including a failed retry.
                if identity not in outcomes or end >= outcomes[identity][0]:
                    outcomes[identity] = (end, result)
                if first is not None and not needs_coverage_retry(result):
                    observed = datetime.fromtimestamp(end, timezone.utc)
                    first[identity] = min(first.get(identity, observed), observed)
        if visit is not None:
            visit(path, receipt)
    if per_platform:
        return {identity: result for identity, (_, result) in outcomes.items()}
    return {key: result for (key, system), (_, result) in outcomes.items() if system == tiers.MACOS}


def prior_outcomes(root, active, candidates):
    return {key: result["status"] for key, result in prior_results(root, active, candidates).items()}


def needs_coverage_retry(result):
    return (result["status"] == "unsupported"
            and result.get("reason_code") != "artifact_platform_unavailable"
            and not result.get("reason", "").startswith("unsupported artifact platform: "))


def needs_resolver_retry(result):
    return (result["status"] == "resolver_job_error"
            and result.get("resolver", {}).get("status") == "timeout"
            and not result.get("campaign_queue"))


def needs_campaign_retry(result, heavy):
    return needs_coverage_retry(result) or (heavy and needs_resolver_retry(result))


def choose_shard(ready, heavy, active_queues):
    normal = [row for row in ready if coordinate(row) not in heavy]
    if ("heavy" not in active_queues and
            ("normal" in active_queues or not normal)):
        if first := next((row for row in ready if coordinate(row) in heavy), None):
            return "heavy", [first]
    shard = []
    for row in normal[:4]:
        if shard and (row["registry_uuid"] == GENERAL) != (shard[0]["registry_uuid"] == GENERAL):
            break
        shard.append(row)
    return "normal", shard


def progress(directory, active, rows, outcomes, policy=None):
    keys = {coordinate(row) for row in rows}
    finished = keys & outcomes.keys()
    verified = sum(outcomes[key] == "verified" for key in finished)
    failed = sum(outcomes[key] not in {"verified", tiers.NO_USE, tiers.EXERCISED} for key in finished)
    summary = {"registry_generation": active, "eligible": len(keys), "verified": verified,
               "failed": failed, "pending": len(keys - finished),
               "policy_only": len(finished) - verified - failed}
    if policy is not None:
        summary.update(policy.details())
    atomic_text(directory / "latest.json", json.dumps(summary) + "\n")
    return summary


def throughput(directory):
    opening = datetime.fromisoformat((directory / "started-at").read_text().strip())
    paths = sorted(directory.glob("*/attempts/*/receipt.json"), key=lambda path: path.stat().st_mtime_ns)
    lines = ["roots\twindow_roots_per_hour\telapsed_roots_per_hour\tobserved_at"
             "\tverified\twindow_verified_per_hour\telapsed_verified_per_hour"]
    seen = set()
    window = opening
    observed = opening
    verified = window_verified = 0

    def rate(count, seconds):
        return f"{count*3600/seconds:.2f}" if seconds > 0 else ""

    def log(total, count):
        window_seconds = (observed - window).total_seconds()
        elapsed_seconds = (observed - opening).total_seconds()
        lines.append(f"{total}\t{rate(count, window_seconds)}\t"
                     f"{rate(total, elapsed_seconds)}\t{observed.isoformat()}\t{verified}\t"
                     f"{rate(verified-window_verified, window_seconds)}\t"
                     f"{rate(verified, elapsed_seconds)}")

    for path in paths:
        receipt = json.loads(path.read_bytes())
        for row in receipt["results"]:
            if not recorded_outcome(row) or needs_coverage_retry(row):
                continue
            key = coordinate(row["request"])
            if key in seen:
                continue
            observed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            seen.add(key)
            verified += row["status"] == "verified"
            total = len(seen)
            if total % 1000 == 0:
                log(total, 1000)
                window, window_verified = observed, verified
    if len(seen) % 1000:
        log(len(seen), len(seen) % 1000)
    atomic_text(THROUGHPUT, "\n".join(lines) + "\n")
    return len(seen)


def campaign_lock(root):
    base = root / CAMPAIGN.parent
    base.mkdir(parents=True, exist_ok=True)
    return (base / "campaign.lock").open("a")


def campaign_pending(root, active):
    directory = root / CAMPAIGN
    if not (directory / "enabled").is_file():
        # A maintenance boundary or hard stop must also keep the legacy queue closed.
        return (directory / "paused").is_file() or any(directory.glob("stopped-*"))
    latest = directory / "latest.json"
    if not latest.is_file():
        return True
    summary = json.loads(latest.read_text())
    if summary["registry_generation"] != active or summary["pending"] > 0:
        return True
    try:
        window, _ = tiers.downloads(root)
    except FileNotFoundError:
        return False
    return summary.get("observation_window") != window


def start_shard(root, work, shard, active, registries, owner, queue):
    scope = {GENERAL: registries[GENERAL]} if shard[0]["registry_uuid"] == GENERAL else registries
    atomic_text(work / "admission.json", json.dumps([active, scope, shard]))
    atomic_text(work / "queue", queue + "\n")
    return subprocess.Popen([sys.executable, "-B", __file__, str(root), str(work)],
                            pass_fds=(owner.fileno(),))


def run_shard(root, work):
    active, scope, shard = json.loads((work / "admission.json").read_text())
    queue_path = work / "queue"
    queue = {"campaign_queue": queue_path.read_text().strip()} if queue_path.is_file() else {}
    archive = scope[GENERAL]
    general_only = shard[0]["registry_uuid"] == GENERAL
    try:
        run(root, work, shard, archive["sha256"], general_only, True, (), archive,
            {"scope": "campaign_1377zzzs" if general_only else CURRENT_FULL_REGISTRY_SCOPE,
             "registry_generation": active, "skip_empty_artifact_scan": True,
             "coverage_policy": COVERAGE_POLICY,
             "registry_set_sha256": registry_fingerprint(scope), **queue},
            resolver_registries=[scope[uuid] for uuid in sorted(scope) if uuid != GENERAL],
            packed=True, managed=True, receipt_name="receipt.ready")
    except (AllocationError, BuildPaused, JuliaSlotBusy) as error:
        print(json.dumps({"state": "shard_deferred", "shard": work.name, "reason": str(error)}), flush=True)
        return 75
    return 0


def publish_receipt(work):
    path = work / "receipt.json"
    (work / "receipt.ready").replace(path)
    sync_receipt(path)


def check_receipt(work, receipt, keys):
    got = [coordinate(row["request"]) for row in receipt["results"]]
    if len(set(got)) != len(got):
        raise LedgerConflict(f"Census ledger conflict in {work.name}: admission race")
    if set(got) != keys:
        raise LedgerConflict(f"Census ledger conflict in {work.name}: lost or unexpected root")


def stop_for_ledger(directory):
    if (directory / "enabled").is_file():
        (directory / "enabled").rename(directory / "stopped-ledger-conflict")


def campaign_slots(workers):
    foreign = julia_count(excluding_children_of=tuple(workers))
    return max(0, MAX_SHARDS - foreign - len(workers))


def run_campaign(root):
    stopping = False

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGTERM, request_stop)
    try:
        with campaign_lock(root) as owner:
            while not stopping:
                try:
                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    sleep(1)
                else:
                    print(json.dumps({"state": "campaign_started", "pid": os.getpid(),
                                      "started_unix": datetime.now(timezone.utc).timestamp()}), flush=True)
                    return drain(root, owner, lambda: stopping)
    finally:
        signal.signal(signal.SIGTERM, previous)


class TierLedger:
    def __init__(self, root, active, rows, heavy):
        self.root, self.rows = root, rows
        self.window, self.counts = tiers.downloads(root)
        self.anvil_reserved = tiers.reserved_roots(root)
        self.wrappers = {coordinate(row): row for row in rows if row["name"].endswith("_jll")}
        self.states = tiers.synthetic_results(root, rows, self.window)
        for key in list(self.states):
            if self.counts.get(key[0], 0):
                self.states[key].pop(None, None)
        self.matches = []
        self.builds = defaultdict(dict)
        self.build_times = defaultdict(dict)
        self.policy_times = defaultdict(dict)
        for key, systems in self.states.items():
            for system, outcome in systems.items():
                if system is not None:
                    self.policy_times[key][system] = datetime.fromisoformat(outcome["observed_at"])
        first = {}
        previous = prior_results(root, active, {coordinate(row) for row in rows}, heavy,
                                 per_platform=True, visit=self.visit, first=first)
        for (key, system), result in previous.items():
            if not needs_campaign_retry(result, system == tiers.MACOS and key in heavy):
                self.builds[key][system] = result["status"]
                self.build_times[key][system] = first.get((key, system), datetime.now(timezone.utc))
        self.requeued = {key: result for (key, system), result in previous.items()
                         if system == tiers.MACOS and needs_campaign_retry(result, key in heavy)}
        heavy.update(self.requeued)

    def visit(self, path, receipt):
        self.matches.extend(tiers.dependent_matches(self.root, path, receipt, self.wrappers, self.states))

    def publish(self):
        results = list(tiers.new_outcomes(self.rows, self.window, self.counts, self.states,
                                         self.builds, self.matches))
        if observed := tiers.append_outcomes(self.root, results):
            for result in results:
                key = coordinate(result["request"])
                system = result.get("platform")
                self.states[key][system] = result
                if system is not None:
                    self.policy_times[key][system] = datetime.fromisoformat(observed)
        self.matches.clear()

    def status(self):
        outcomes = {key: min(systems.values(), key=lambda status: status != "verified")
                    for key, systems in self.builds.items() if systems}
        for key, systems in self.states.items():
            if key not in outcomes and systems:
                outcomes[key] = tiers.EXERCISED if systems.keys() - {None} else tiers.NO_USE
        return outcomes

    def details(self):
        return dict(anvil_reserved=len(self.anvil_reserved), anvil_reservation_scope=tiers.RESERVATION_SCOPE,
                    **tiers.details(self.rows, self.window, self.counts, self.states, self.builds,
                                    self.build_times, self.policy_times))


def tier_input_stamp(root):
    stamps = []
    imported = sorted((root / "build-census/anvil").glob("*/attempts"))
    for path in [root / "downloads.json", *imported, *tiers.reservation_paths(root)]:
        try:
            stamps.append((path, path.stat().st_mtime_ns))
        except FileNotFoundError:
            continue
    return stamps


def drain(root, owner, stopping):
    directory = root / CAMPAIGN
    lock_path = root / "build-census/census.lock"
    current = None
    inflight = {}
    retries = {}
    cutoff = 0
    waits = defaultdict(float)
    fatal = None
    stamp = None
    while True:
        started = monotonic()
        if shutil.disk_usage(root).free < STOP_AT:
            stop_for_sandia(directory)
        completed = [(pid, job, job[0].poll()) for pid, job in inflight.items()]
        if len(inflight) == MAX_SHARDS and all(status is None for _, _, status in completed):
            sleep(0.25)
            waits["workers"] += monotonic() - started
            continue
        active = generation(root)
        inputs = tier_input_stamp(root)
        if (current != active or stamp != inputs) and not inflight and not stopping() and fatal is None:
            rows, registries = plan(root, active)
            attempts = directory / active / "attempts"
            attempts.mkdir(parents=True, exist_ok=True)
            # A previous controller can exit after the worker seals a receipt.
            try:
                for path in directory.glob("*/attempts/*/receipt.ready"):
                    admission = path.with_name("admission.json")
                    if admission.is_file():
                        _, _, shard = json.loads(admission.read_text())
                        check_receipt(path.parent, json.loads(path.read_text()), {coordinate(row) for row in shard})
                    with lock_path.open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        publish_receipt(path.parent)
                heavy = set()
                policy = TierLedger(root, active, rows, heavy)
            except LedgerConflict:
                stop_for_ledger(directory)
                raise
            requeued = policy.requeued
            if requeued:
                reasons = Counter("resolver_timeout" if needs_resolver_retry(row)
                                  else row.get("reason_code") or row.get("reason") or "unspecified"
                                  for row in requeued.values())
                print(json.dumps({"state": "coverage_requeued", "roots": len(requeued),
                                  "reasons": dict(reasons)}), flush=True)
            retries.clear()
            if not (directory / "started-at").is_file():
                atomic_text(directory / "started-at", datetime.now(timezone.utc).isoformat() + "\n")
            evaluated = throughput(directory)
            cutoff = 1 if not evaluated else (evaluated // 1000 + 1) * 1000
            current, stamp = active, inputs
            with lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                policy.publish()
                outcomes = policy.status()
                print(json.dumps(progress(directory, active, rows, outcomes, policy)), flush=True)

        for pid, (worker, work, keys, admission_seconds, queue), status in completed:
            if status is None:
                continue
            del inflight[pid]
            ready_receipt = work / "receipt.ready"
            if status != 0 and not ready_receipt.is_file():
                retries.update(dict.fromkeys(keys, monotonic() + 3))
                if status != 75:
                    print(json.dumps({"state": "worker_retry", "worker": worker.pid, "shard": work.name,
                                      "exit_code": status, "queue": queue}), flush=True)
                continue
            try:
                if not ready_receipt.is_file():
                    raise LedgerConflict(f"Census ledger conflict in {work.name}: lost shard receipt")
                receipt = json.loads(ready_receipt.read_text())
                check_receipt(work, receipt, keys)
                if any(tiers.MACOS in policy.builds.get(key, {}) for key in keys):
                    raise LedgerConflict(f"Census ledger conflict in {work.name}: admission race")
            except LedgerConflict as error:
                fatal = error
                if ready_receipt.is_file():
                    ready_receipt.rename(work / "receipt-conflict.json")
                stop_for_ledger(directory)
                continue
            recorded = {coordinate(row["request"]): row["status"] for row in receipt["results"]
                        if recorded_outcome(row)}
            promoted = {coordinate(row["request"]) for row in receipt["results"]
                        if row["status"] == "deferred_heavy_closure"}
            heavy.update(promoted)
            with lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                sealing_started = monotonic()
                publish_receipt(work)
                sync_seconds = monotonic() - sealing_started
                observed = datetime.fromisoformat(receipt["observed_at"]) if "observed_at" in receipt else datetime.now(timezone.utc)
                for key, status in recorded.items():
                    policy.builds[key][tiers.MACOS] = status
                    policy.build_times[key][tiers.MACOS] = observed
                policy.visit(work / "receipt.json", receipt)
                policy.publish()
                outcomes = policy.status()
                summary = progress(directory, current, rows, outcomes, policy)
            retries.update(dict.fromkeys(keys - recorded.keys() - promoted, monotonic() + 3))
            evaluated += len(recorded)
            print(json.dumps({**summary, "shard": work.name, "shard_outcomes": receipt["completed"],
                              "queue": queue,
                              "sealed_unix": datetime.now(timezone.utc).timestamp(),
                              "admission_seconds": round(admission_seconds, 3),
                              "wait_seconds": {key: round(value, 3) for key, value in waits.items()},
                              "receipt_sync_seconds": round(sync_seconds, 3)}), flush=True)
            waits.clear()
        if cutoff and evaluated >= cutoff:
            evaluated = throughput(directory)
            cutoff = (evaluated // 1000 + 1) * 1000

        if stopping() or fatal is not None or not (directory / "enabled").is_file():
            if not inflight:
                if fatal is not None:
                    raise fatal
                return
            sleep(0.25)
            continue
        if current != active or stamp != inputs:
            sleep(0.25)
            continue
        reserved = policy.anvil_reserved | set().union(*(job[2] for job in inflight.values()))
        pending = [row for row in rows if coordinate(row) not in outcomes]
        if not pending:
            throughput(directory)
            return
        first_tier = [row for row in pending if tiers.tier(policy.counts.get(row["uuid"], 0)) == 1]
        ready = [row for row in first_tier or pending if coordinate(row) not in reserved
                 and retries.get(coordinate(row), 0) <= started]
        queue, shard = choose_shard(ready, heavy, {job[4] for job in inflight.values()})
        wait = "workers"
        if len(inflight) < MAX_SHARDS and shard:
            if shutil.disk_usage(Path.home()).free < LAPTOP_FLOOR or pause_active(root):
                wait = "laptop"
                # Refresh the pause hysteresis while admission is closed.
                SCRATCH_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
                with scratch_lock(SCRATCH_ROOT):
                    laptop_ready(root)
            elif shutil.disk_usage(root).free < STOP_AT + (len(inflight) + 1) * (SOURCE_BUDGET + JOB_DISK_LIMIT):
                wait = "sandia_reserve"
            else:
                with lock_path.open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        wait = "lock"
                    else:
                        if tier_input_stamp(root) != stamp:
                            wait = "tier_update"
                        elif not campaign_slots(inflight):
                            wait = "julia_slot"
                        else:
                            work = Path(mkdtemp(prefix="shard-", dir=attempts))
                            worker = start_shard(root, work, shard, current, registries, owner, queue)
                            keys = {coordinate(row) for row in shard}
                            inflight[worker.pid] = (worker, work, keys, monotonic() - started, queue)
                            print(json.dumps({"state": "shard_started", "shard": work.name, "worker": worker.pid,
                                              "queue": queue, "roots": [row["name"] for row in shard],
                                              "in_flight": len(inflight), "started_unix": datetime.now(timezone.utc).timestamp()}),
                                  flush=True)
                            continue
        sleep(0.25 if inflight else 1)
        waits[wait] += monotonic() - started


def stop_for_sandia(directory):
    (directory / "enabled").rename(directory / "stopped-sandia-floor")
    raise RuntimeError("Sandia crossed the 52 GB census floor")


if __name__ == "__main__":
    sys.exit(run_shard(*(Path(path) for path in sys.argv[1:])))
