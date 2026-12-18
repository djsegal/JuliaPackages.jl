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
RECENT_ARCHIVES = 16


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


def prior_results(root, active, candidates, heavy=None, *, per_platform=False, visit=None, first=None, carry=False):
    """Latest outcome per root and platform.

    Verified outcomes and outcomes from the active generation always apply. With ``carry``, a root that has
    neither keeps its latest outcome from an earlier generation while its coordinate is unchanged; the
    coordinate (UUID, registry, version, tree) is the key, so a new version is a new root.
    """
    outcomes = {}
    carried = {}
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
            result["registry_generation"] = result.get("registry_generation") or receipt.get("registry_generation")
            active_result = result["registry_generation"] == active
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
            if carry:
                result["receipt_sha256"] = fingerprint.hex()
            if identity not in carried or end >= carried[identity][0]:
                carried[identity] = (end, result)
            applies = result["status"] == "verified" or active_result
            if applies:
                # The latest applicable terminal receipt wins, including a failed retry.
                if identity not in outcomes or end >= outcomes[identity][0]:
                    outcomes[identity] = (end, result)
            if (applies or carry) and first is not None and not needs_coverage_retry(result):
                observed = datetime.fromtimestamp(end, timezone.utc)
                first[identity] = min(first.get(identity, observed), observed)
        if visit is not None:
            visit(path, receipt)
    if carry:
        outcomes = carried | outcomes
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
    publication = dict(summary)
    if policy is not None:
        publication["package_shards"] = policy.package_shards(directory, outcomes)
    atomic_text(directory / "latest.json", json.dumps(publication) + "\n")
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


def start_shard(root, work, shard, active, registries, owner, recent, queue):
    scope = {GENERAL: registries[GENERAL]} if shard[0]["registry_uuid"] == GENERAL else registries
    atomic_text(work / "admission.json", json.dumps([active, scope, shard]))
    atomic_text(work / "queue", queue + "\n")
    return subprocess.Popen([sys.executable, "-B", __file__, str(root), str(work),
                             *(name for _, name in recent[:RECENT_ARCHIVES])],
                            pass_fds=(owner.fileno(),))


def recent_archives(work, names):
    # Only published siblings of this admission can supply local cache candidates.
    for name in names[:RECENT_ARCHIVES]:
        if not name.name.startswith("shard-") or name != Path(name.name):
            continue
        sibling = work.parent / name
        cache = sibling / "acquired"
        receipt = sibling / "receipt.json"
        if (sibling != work and not sibling.is_symlink() and not receipt.is_symlink()
                and receipt.is_file() and not cache.is_symlink() and cache.is_dir()):
            yield cache


def run_shard(root, work, *recent):
    active, scope, shard = json.loads((work / "admission.json").read_text())
    queue_path = work / "queue"
    queue = {"campaign_queue": queue_path.read_text().strip()} if queue_path.is_file() else {}
    archive = scope[GENERAL]
    general_only = shard[0]["registry_uuid"] == GENERAL
    try:
        run(root, work, shard, archive["sha256"], general_only, True, tuple(recent_archives(work, recent)), archive,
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
        self.root, self.rows, self.active = root, rows, active
        self.window, self.counts = tiers.downloads(root)
        self.anvil_reserved = tiers.reserved_roots(root)
        self.wrappers = {coordinate(row): row for row in rows if row["name"].endswith("_jll")}
        self.states = tiers.synthetic_results(root, rows, self.window)
        for key in list(self.states):
            if self.counts.get(key[0], 0):
                self.states[key].pop(None, None)
        self.precompile_limits = set()
        self.solo_limits = set()
        self.matches = []
        self.shards = defaultdict(list)
        self.checksums = {}
        self.dirty = set()
        self.receipts = defaultdict(dict)
        for row in rows:
            bucket = sha256(row["uuid"].encode()).hexdigest()[:2]
            self.shards[bucket].append(row)
            self.dirty.add(bucket)
        self.builds = defaultdict(dict)
        self.build_times = defaultdict(dict)
        self.families = defaultdict(dict)
        self.generations = defaultdict(dict)
        self.policy_times = defaultdict(dict)
        for key, systems in self.states.items():
            for system, outcome in systems.items():
                if system is not None:
                    self.policy_times[key][system] = datetime.fromisoformat(outcome["observed_at"])
        self.recent = []
        first = {}
        previous = prior_results(root, active, {coordinate(row) for row in rows}, heavy,
                                 per_platform=True, visit=self.visit, first=first, carry=True)
        for (key, system), result in previous.items():
            heavy_eligible = system == tiers.MACOS and (
                key in heavy or (needs_resolver_retry(result) and tiers.tier(self.counts.get(key[0], 0)) in (1, 2))
            )
            if not needs_campaign_retry(result, heavy_eligible):
                self.record(key, system, result)
                self.build_times[key][system] = first.get((key, system), datetime.now(timezone.utc))
        self.requeued = {
            key: result for (key, system), result in previous.items()
            if system == tiers.MACOS and needs_campaign_retry(
                result, key in heavy or (needs_resolver_retry(result) and tiers.tier(self.counts.get(key[0], 0)) in (1, 2))
            )
        }
        heavy.update(self.requeued)

    def record(self, key, system, result):
        self.dirty.add(sha256(key[0].encode()).hexdigest()[:2])
        self.receipts[key][system] = result["receipt_sha256"]
        self.builds[key][system] = result["status"]
        self.families[key][system] = tiers.family(result)
        self.generations[key][system] = result.get("registry_generation")

    def platform_result(self, key, system):
        if system in self.builds.get(key, {}):
            return dict(platform=system, status=self.builds[key][system],
                        receipt_sha256=self.receipts[key][system],
                        observed_generation=self.generations[key][system],
                        reason=self.families[key][system])
        evidence = self.states[key][system]
        return dict(platform=system, status=tiers.EXERCISED,
                    dependent_uuid=evidence["dependent"]["uuid"],
                    receipt_sha256=evidence["dependent_receipt_sha256"],
                    manifest_sha256=evidence["manifest_sha256"])

    def package_shards(self, directory, outcomes):
        """Publish only changed buckets. Readers verify each against latest.json."""
        base = directory / "packages"
        base.mkdir(exist_ok=True)
        pointer = directory / "latest.json"
        previous = json.loads(pointer.read_bytes()).get("package_shards", {}) if pointer.is_file() else {}
        for bucket in self.dirty:
            entries = []
            for row in self.shards[bucket]:
                key = coordinate(row)
                status = outcomes.get(key, "pending")
                entry = dict(row, status=status, tier=tiers.tier(self.counts.get(key[0], 0)))
                # Keep the original root verdict. A result on one platform must
                # not hide a different verdict on another platform.
                systems = self.builds.get(key, {})
                decisions = self.states.get(key, {})
                platforms = systems.keys() | (decisions.keys() - {None})
                if platforms:
                    primary = min(systems, key=lambda name: systems[name] != "verified") if systems else min(platforms)
                    entry.update(self.platform_result(key, primary))
                    if len(platforms) > 1:
                        entry["other_platforms"] = [self.platform_result(key, name)
                                                    for name in sorted(platforms - {primary})]
                elif status == tiers.NO_USE:
                    entry.update(window=self.window)
                entries.append(entry)
            body = json.dumps(entries, sort_keys=True, separators=(",", ":")) + "\n"
            # Keep the published bytes readable until latest.json commits the new map.
            # Two slots per bucket bound disk use across retries and generation rolls.
            digest = sha256(body.encode()).hexdigest()
            path = base / f"{bucket}.json"
            if path.exists() and sha256(path.read_bytes()).hexdigest() == previous.get(bucket):
                path = base / f"{bucket}-next.json"
            if not path.exists() or sha256(path.read_bytes()).hexdigest() != digest:
                atomic_text(path, body)
            self.checksums[bucket] = digest
        self.dirty.clear()
        return self.checksums.copy()

    def stale(self):
        """Roots whose only outcomes are failures carried from an earlier generation."""
        return {key for key, systems in self.builds.items() if systems and not any(
            status == "verified" or self.generations[key][system] == self.active
            for system, status in systems.items())}

    def visit(self, path, receipt):
        # Only count sealed attempts from this local campaign and registry generation.
        if path.parent.parent == self.root / CAMPAIGN / self.active / "attempts":
            self.recent.append((path.stat().st_mtime_ns, path.parent.name))
            self.recent.sort(reverse=True)
            del self.recent[RECENT_ARCHIVES:]
            for result in receipt["results"]:
                if result["status"] == "precompile_julia_limit":
                    key = coordinate(result["request"])
                    self.precompile_limits.add(key)
                    if len(receipt["results"]) == 1 and path.with_name("solo-retry").is_file():
                        self.solo_limits.add(key)
        self.matches.extend(tiers.dependent_matches(self.root, path, receipt, self.wrappers, self.states))

    def publish(self):
        results = list(tiers.new_outcomes(self.rows, self.window, self.counts, self.states,
                                         self.builds, self.matches))
        if observed := tiers.append_outcomes(self.root, results):
            for result in results:
                key = coordinate(result["request"])
                system = result.get("platform")
                self.dirty.add(sha256(key[0].encode()).hexdigest()[:2])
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
                                    self.build_times, self.policy_times, self.families, self.generations))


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
                checksum = sha256((work / "receipt.json").read_bytes()).hexdigest()
                for row in receipt["results"]:
                    if recorded_outcome(row):
                        key = coordinate(row["request"])
                        policy.record(key, tiers.MACOS, {**row, "registry_generation": current, "receipt_sha256": checksum})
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
        # Give a capacity-limited precompile one solo retry. Repeated contention
        # stays pending, including after a controller restart, without blocking other roots.
        limits = policy.precompile_limits
        pending = [row for row in pending if coordinate(row) not in policy.solo_limits]
        if not pending and not inflight:
            print(json.dumps({"state": "precompile_capacity_deferred", "generation": active}), flush=True)
            return
        first_tier = [row for row in pending if tiers.tier(policy.counts.get(row["uuid"], 0)) == 1]
        ready = [row for row in first_tier or pending if coordinate(row) not in reserved
                 and retries.get(coordinate(row), 0) <= started]
        solo = next((row for row in ready if coordinate(row) in limits), None)
        if any(limits.intersection(job[2]) for job in inflight.values()):
            sleep(0.25)
            continue
        if solo and not inflight and not julia_count():
            queue = "heavy" if coordinate(solo) in heavy else "normal"
            shard = [solo]
        else:
            if solo:
                ready = [row for row in ready if coordinate(row) not in limits]
            queue, shard = choose_shard(ready, heavy, {job[4] for job in inflight.values()})
        retry_alone = bool(shard and coordinate(shard[0]) in limits)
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
                        elif campaign_slots(inflight) < (MAX_SHARDS if retry_alone else 1):
                            wait = "julia_slot"
                        else:
                            work = Path(mkdtemp(prefix="shard-", dir=attempts))
                            if retry_alone:
                                (work / "solo-retry").touch()
                            worker = start_shard(root, work, shard, current, registries, owner, policy.recent, queue)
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
