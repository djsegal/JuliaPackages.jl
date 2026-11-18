"""Project exact scoped census receipts into the catalog at publication time."""

from collections import defaultdict
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
from statistics import median
from time import perf_counter

from build_census import GENERAL, registry_fingerprint, registry_snapshot
from census_full import (CURRENT_FULL_REGISTRY_SCOPE, FULL_REGISTRY_SCOPE, ORIGINAL,
                         all_receipt_paths as full_receipt_paths, coordinate, current_admissions,
                         receipt_paths as scoped_full_receipt_paths)
from registry_census import fixture_registries

HEX40 = re.compile(r"[a-f0-9]{40}")
HEX64 = re.compile(r"[a-f0-9]{64}")
PHASES = ("install", "precompile", "load", "test")
PUBLISHER_PHASE_STATUS = {"verified": "verified", "upstream_test_failed": "worker_exit"}
SCOPES = {"original": "production_general", "current": "production_general",
          "alternate": "general_plus_one_admission", "original_alternate": "general_plus_one_admission"}
ORIGINAL_SCOPES = {"original", "original_alternate"}
ALTERNATE_SCOPES = {"alternate", "original_alternate"}
DIAGNOSTICS = Path(__file__).resolve().parents[1] / "docs/evidence/1377zr/runtime-diagnostics.json"
WARM_IMPORT = DIAGNOSTICS.parents[1] / "1377zzg/warm-import.json"
BINARYWRAPPERS_PILOT = DIAGNOSTICS.parents[1] / "1377zzl/binarywrappers-pilot.json"
BINARYWRAPPERS_MANIFEST = BINARYWRAPPERS_PILOT.with_name("binarywrappers-fixed-Manifest.toml")
BLOCKSPARSEARRAYS_PILOT = DIAGNOSTICS.parents[1] / "1377zzm/blocksparsearrays-pilot.json"
BLOCKSPARSEARRAYS_MANIFEST = BLOCKSPARSEARRAYS_PILOT.with_name("blocksparsearrays-fixed-Manifest.toml")
BLOCKSPARSEARRAYS_TEST = DIAGNOSTICS.parents[1] / "1377zzn/blocksparsearrays-test.json"
MANIFEST_PILOTS = (
    (BINARYWRAPPERS_PILOT, BINARYWRAPPERS_MANIFEST, "binarywrappers_exact_manifest_pilot", "General",
     "Historical BinaryWrappers pilot. Verified four exact source trees and Pkg source fixup. "
     "The optional Perl extension stayed inactive. Artifact inspection found no required "
     "downloads. The fixed manifest stayed identical through install, precompile, and separate load."),
    (BLOCKSPARSEARRAYS_PILOT, BLOCKSPARSEARRAYS_MANIFEST, "blocksparsearrays_exact_manifest_pilot", "ITensorRegistry",
     "Historical BlockSparseArrays pilot. Verified 26 exact publisher trees and source-derived weak dependencies. "
     "The fixed manifest stayed identical through install, strict precompile, and separate load."),
)
ARTIFACT_DIAGNOSTICS = {
    "artifact_platform_unavailable": "The release did not declare a matching artifact for this platform.",
    "artifact_download_undeclared": "The release did not declare a download for a required artifact.",
}
WARM_REPETITIONS = 3
WARM_FLAGS = ["--pkgimages=existing", "--compiled-modules=existing"]
WARM_MEASUREMENT = """        @assert !haskey(Base.loaded_modules, root)
        start = time_ns()
        Base.require(root)
        elapsed = time_ns() - start
        println("require_ns=", elapsed)
        println("hardware=", Sys.CPU_NAME, ":", Sys.ARCH, ":", Sys.CPU_THREADS)
        println("platform=", Base.BinaryPlatforms.triplet(PLATFORM))
"""


def execution_key(request, manifest, toolchain, method):
    identity = {key: request[key] for key in ("uuid", "registry_uuid", "version", "tree")}
    identity["dependency_pins"] = request.get("dependency_pins", [])
    return sha256(json.dumps([identity, manifest, toolchain, method], sort_keys=True).encode()).hexdigest()


def execution_plan(current, previous, dependencies, priority, *, per_stratum=1, dependent_limit=2):
    """Return bounded exact General targets and explicitly pinned regression jobs."""
    roots = {row["uuid"]: row for row in current}
    old = {row["uuid"]: row for row in previous}
    reverse = defaultdict(set)
    for depender, dependee in dependencies:
        if depender in roots and dependee in roots and depender != dependee:
            reverse[dependee].add(depender)

    def rank(uuid):
        return (*priority(uuid), uuid)

    selected = []
    strata = defaultdict(int)
    for uuid in sorted(roots, key=rank):
        row = roots[uuid]
        stratum = ("jll" if row["name"].endswith("_jll") else
                   "monorepo" if row.get("subdir") else
                   "with_dependencies" if row.get("dependencies") else "without_dependencies")
        if strata[stratum] < per_stratum:
            selected.append({**row, "stratum": stratum, "upstream_test": True, "measure_warm_import": True})
            strata[stratum] += 1
    changed = [uuid for uuid in reverse if uuid in old and old[uuid]["tree"] != roots[uuid]["tree"]]
    changed.sort(key=lambda uuid: (-len(reverse[uuid]), *rank(uuid)))
    if changed:
        target = roots[changed[0]]
        pin = {key: target[key] for key in ("name", "uuid", "version", "tree")}
        for uuid in sorted(reverse[target["uuid"]], key=rank)[:dependent_limit]:
            selected.append({**roots[uuid], "dependency_pins": [pin],
                             "upstream_test": True, "measure_warm_import": True})
    return selected


def registry_execution_input(directory):
    from build_census import jobs

    versions = {uuid: version for _, uuid, version in jobs(directory / "build.tsv")}
    with (directory / "dependencies.tsv").open() as stream:
        edges = [tuple(line.rstrip("\n").split("\t")) for line in stream]
    with_dependencies = {depender for depender, _ in edges}
    targets = []
    with (directory / "registry.jsonl").open() as stream:
        for package in map(json.loads, stream):
            uuid = package["uuid"]
            version = versions.get(uuid)
            for entry in package["registrations"]:
                registry = entry["registry"]
                release = entry["versions"].get(version, {})
                if registry["uuid"] != GENERAL or not release or release.get("yanked"):
                    continue
                tree = release.get("git-tree-sha1")
                if HEX40.fullmatch(tree or ""):
                    targets.append(dict(uuid=uuid, name=entry["name"], version=version, tree=tree, registry_uuid=GENERAL,
                                        subdir=entry.get("subdir"), dependencies=uuid in with_dependencies))
    return targets, edges


def compiled_cache(job):
    from census_capsule import digest

    directory = job / "depot/compiled"
    entries = [(str(path.relative_to(directory)), digest(path)) for path in sorted(directory.rglob("*"))
               if path.is_file() and path.suffix in {".ji", ".dylib", ".so"}]
    return {"files": len(entries), "sha256": sha256(json.dumps(entries).encode()).hexdigest()}


def measure_warm_import(runner, job, report):
    from build_census import julia_count
    from census_capsule import SOURCE_BUDGET, digest, managed_phase, private_env
    from storage_guard import run_guarded

    manifest = job / "Manifest.toml"
    checksum = digest(manifest)
    cache = compiled_cache(job)
    if (not cache["files"] or report.get("runtime_observation") or
            report["phases"]["load"].get("cache_mode") != "pkg_strict_cache_generated"):
        return {"status": "compiled_cache_unavailable"}
    original = runner.runner.read_text()
    needle = "        Base.require(root)\n"
    if original.count(needle) != 1:
        return {"status": "measurement_program_unavailable"}
    code = original.replace(needle, WARM_MEASUREMENT)
    command = [*runner.prefix(job), str(runner.julia / "bin/julia"), "--startup-file=no",
               *WARM_FLAGS, f"--project={job}", "-e", code, "--", "load",
               "|".join(map(str, runner.registries)), str(job / "packages.tsv")]
    samples = []
    for index in range(WARM_REPETITIONS):
        if not runner.managed and julia_count():
            return {"status": "julia_limit"}
        path = job / f"warm-import-{index + 1}.log"
        with path.open("x") as log:
            started = perf_counter()
            options = dict(log=log, cwd=job, env=private_env(job, runner.sealed, runner.shipped),
                           reserve_bytes=SOURCE_BUDGET, quota_check=lambda: runner.job_over_quota(job))
            if runner.managed:
                status, _ = managed_phase(command, runner.root, "warm-import", timeout=30, **options)
            else:
                status = run_guarded(command, runner.root, 30, julia_count=julia_count, **options)
            wall = perf_counter() - started
        fields = dict(re.findall(r"(?m)^(require_ns|hardware|platform)=(.+)$", path.read_text(errors="replace")))
        if status != "verified" or fields.keys() != {"require_ns", "hardware", "platform"}:
            return {"status": status if status != "verified" else "measurement_missing"}
        if not fields["require_ns"].isdigit() or int(fields["require_ns"]) <= 0:
            return {"status": "measurement_missing"}
        samples.append({**fields, "require_ns": int(fields["require_ns"]), "process_wall_s": round(wall, 6),
                        "status": status, "output_sha256": digest(path)})
    if digest(manifest) != checksum or compiled_cache(job) != cache:
        return {"status": "measurement_inputs_changed"}
    if len({(sample["hardware"], sample["platform"]) for sample in samples}) != 1:
        return {"status": "hardware_mismatch"}
    values = [sample["require_ns"] for sample in samples]
    return {"status": "verified", "manifest_sha256": checksum, "cache_flags": WARM_FLAGS, "compiled_cache": cache,
            "measurement_program_sha256": sha256(code.encode()).hexdigest(), "samples": samples,
            "measurement_method_sha256": sha256(json.dumps([code, WARM_FLAGS, WARM_REPETITIONS]).encode()).hexdigest(),
            "median_require_ns": median(values), "range_require_ns": [min(values), max(values)]}


def warm_imports():
    if not WARM_IMPORT.is_file():
        return {}
    body = WARM_IMPORT.read_bytes()
    receipt = json.loads(body)
    return {(row["cohort_receipt_sha256"], coordinate(row["request"])): (row, sha256(body).hexdigest())
            for row in receipt["results"]}


def valid_warm_samples(samples):
    return (isinstance(samples, list) and len(samples) == WARM_REPETITIONS
            and all(isinstance(s, dict) and s.get("status") == "verified"
                    and type(s.get("require_ns")) is int and s["require_ns"] > 0
                    and type(s.get("process_wall_s")) in (int, float) and s["process_wall_s"] > 0
                    and all(isinstance(s.get(k), str) and s[k] for k in ("hardware", "platform"))
                    for s in samples)
            and len({(s["hardware"], s["platform"]) for s in samples}) == 1)


def publisher_files(receipt_path, tested, index):
    job = f"test-resolver-{index}/job"
    if not isinstance(tested, dict) or tested.get("job") != job or tested.get("status") not in PUBLISHER_PHASE_STATUS:
        return ()
    directory = receipt_path.parent / job
    return directory / "Manifest.toml", directory / "test.log"


def publisher_files_match(path, tested, index, phase):
    files = publisher_files(path, tested, index)
    if not files:
        return False
    try:
        for source, key in zip(files, ("manifest_after", "output_sha256"), strict=True):
            if not source.is_file() or source.resolve() != path.parent.resolve() / source.relative_to(path.parent):
                return False
            with source.open("rb") as stream:
                if file_digest(stream, "sha256").hexdigest() != phase[key]:
                    return False
    except OSError:
        return False
    return True


def timing_files(receipt_path, row, index):
    job = row.get("job")
    if job != f"resolver/run-{index}":
        return ()
    directory = receipt_path.parent / job
    return (directory / "Manifest.toml", *(directory / f"warm-import-{i}.log" for i in range(1, WARM_REPETITIONS + 1)))


def timing_files_match(receipt_path, row, index):
    paths = timing_files(receipt_path, row, index)
    timing = row["warm_import"]
    try:
        if not paths or any(not p.is_file() or p.resolve() != receipt_path.parent.resolve() / p.relative_to(receipt_path.parent)
                            for p in paths):
            return False
        if sha256(paths[0].read_bytes()).hexdigest() != timing["manifest_sha256"]:
            return False
        for path, sample in zip(paths[1:], timing["samples"], strict=True):
            raw = path.read_bytes()
            fields = re.findall(r"(?m)^(require_ns|hardware|platform)=(.+)$", raw.decode(errors="replace"))
            if (sha256(raw).hexdigest() != sample["output_sha256"] or len(fields) != 3
                    or dict(fields) != {key: str(sample[key]) for key in ("require_ns", "hardware", "platform")}):
                return False
    except OSError:
        return False
    return True


def verified_execution_timing(row, receipt):
    timing = row.get("warm_import") or {}
    load = row["phases"].get("load", {})
    samples = timing.get("samples")
    if (timing.get("status") != "verified" or load.get("status") != "verified"
            or timing.get("manifest_sha256") != load.get("manifest_after")
            or timing.get("cache_flags") != WARM_FLAGS or not valid_warm_samples(samples)):
        return False
    method = timing.get("measurement_method_sha256")
    launcher = receipt.get("julia_launcher_sha256")
    hashes = [method, launcher, load.get("manifest_after"), *(s.get("output_sha256") for s in samples)]
    if not all(isinstance(value, str) and HEX64.fullmatch(value) for value in hashes):
        return False
    toolchain = [receipt["julia_revision"], launcher, samples[0]["platform"], samples[0]["hardware"]]
    return row.get("execution_key") == execution_key(row["request"], load["manifest_after"], toolchain, method)


def warm_import(row, measured):
    sample, receipt_digest = measured
    flags = ["--pkgimages=existing", "--compiled-modules=existing"]
    load = row["phases"]["load"]
    if (row["status"] != "verified" or row.get("runtime_observation") or sample["request"] != row["request"]
            or load.get("cache_mode") != "pkg_strict_cache_generated"
            or sample["runtime_identity"] != row["runtime_identity"]
            or sample["manifest_sha256"] != load["manifest_after"] or sample["cache_flags"] != flags):
        return None
    if not valid_warm_samples(sample.get("samples")):
        return None
    return {**{key: sample[key] for key in ("manifest_sha256", "cache_flags", "compiled_cache", "samples",
                                           "measurement_program_sha256")},
            "receipt_sha256": receipt_digest}


def receipt_paths(base):
    patterns = ("original/*/attempts/*/receipt.json", "current/*/attempts/*/receipt.json",
                "alternate/*/*/attempts/*/receipt.json", "original_alternate/*/*/attempts/*/receipt.json")
    return sorted(path for pattern in patterns for path in base.glob(pattern))


def execution_receipt_paths(base):
    return sorted(base.glob("execution/*/capsules-*/receipt.json"))


def execution_observations(path, root, active, archive_hashes=None):
    body = path.read_bytes()
    receipt = json.loads(body)
    if (receipt["scope"] != "bounded_general_pilot" or
            receipt["fence"] != "loopback_denied_source_read_only_sibling_denied"):
        return
    registry = receipt["registry_archive"]
    if registry["uuid"] != GENERAL or registry["sha256"] != receipt["registry_sha256"]:
        return
    archive = root / "raw/registries" / Path(registry["archive"]).name
    if archive_hashes is None:
        archive_hashes = {}
    if archive not in archive_hashes:
        with archive.open("rb") as stream:
            archive_hashes[archive] = file_digest(stream, "sha256").hexdigest()
    if archive_hashes[archive] != registry["sha256"]:
        return
    generation = path.parent.parent.name
    if not HEX64.fullmatch(generation) or not (root / "registry-current" / generation / "ready").is_file():
        return
    if receipt.get("registry_generation", generation) != generation:
        return
    # Older receipts predate durable scheduler metadata. Never infer a run mode for them.
    if "execution_selection" in receipt:
        selection = receipt["execution_selection"]
        if (not isinstance(selection, dict) or set(selection) != {"scheduled", "current_generation", "previous_generation"}
                or selection["current_generation"] != generation or not isinstance(selection["scheduled"], bool)):
            return
        previous = selection["previous_generation"]
        if previous is not None and (not isinstance(previous, str) or not HEX64.fullmatch(previous) or previous == generation):
            return
    checksum = sha256(body).hexdigest()
    # Keep the existing feed ID for the last result, previously the only one retained.
    results = receipt["results"]
    last = {(r["request"]["uuid"], r["request"]["version"]): i for i, r in enumerate(results)
            if r["request"].get("registry_uuid") == GENERAL and HEX40.fullmatch(r["request"]["tree"])}
    for index, row in enumerate(results):
        request = row["request"]
        if request.get("registry_uuid") != GENERAL or not HEX40.fullmatch(request["tree"]):
            continue
        tested = row.get("upstream_test") or {}
        proof = tested.get("test_entry")
        phases = {name: phase for name, phase in row["phases"].items() if name in PHASES}
        timing = row.get("warm_import") or {}
        entry = {
            **{name: request[name] for name in ("uuid", "name", "version", "tree")},
            "registry": GENERAL, "registry_name": registry["name"], "registry_generation": generation,
            "registry_archive_sha256": registry["sha256"], "registry_set_sha256": registry_fingerprint({GENERAL: registry}),
            "queue_scope": "stratified_execution", "environment_current": generation == active,
            **{key: receipt[key] for key in ("julia", "julia_revision", "platform", "profile_sha256", "observed_at")},
            "receipt_sha256": checksum, "runtime_status": row["status"], "phases": phases,
            "resolved_manifest_sha256": row.get("resolved_manifest_sha256"),
            "final_manifest_sha256": phases.get("load", {}).get("manifest_after"),
            "execution_stratum": request.get("stratum"), "dependency_pins": request.get("dependency_pins", []),
        }
        if "execution_selection" in receipt:
            entry["execution_selection"] = receipt["execution_selection"]
        closure = row.get("closure")
        if (row["status"] == "unsupported" and row.get("reason_code") == "source_closure_limit"
                and isinstance(closure, dict)):
            count, limit = closure.get("publisher_sources"), closure.get("source_limit")
            if type(count) is int and type(limit) is int and count > limit > 0:
                entry["source_closure_limit"] = {"publisher_sources": count, "source_limit": limit}
        if index != last[entry["uuid"], entry["version"]]:
            entry["receipt_result_index"] = index
        matches_request = tested.get("request") == request
        unsupported_before_test = "request" not in tested and tested.get("status") == "unsupported_test_environment"
        phase = tested.get("phases", {}).get("test", {})
        expected_phase = PUBLISHER_PHASE_STATUS.get(tested.get("status"))
        if matches_request and expected_phase:
            # A request match alone cannot establish that the publisher test ran.
            matches_request = (
                isinstance(proof, dict) and proof.get("path") == "test/runtests.jl"
                and isinstance(phase, dict) and phase.get("status") == expected_phase
                and phase.get("manifest_before") == phase.get("manifest_after")
                and all(isinstance(value, str) and HEX64.fullmatch(value) for value in
                        (proof.get("sha256"), phase.get("manifest_after")))
            )
            if matches_request and "output_sha256" not in phase:
                # Earlier capsules recorded the manifest but did not seal the test log.
                entry["publisher_execution"] = {"status": "unverified", "reason": "test_output_checksum_missing"}
                matches_request = False
            elif matches_request:
                matches_request = isinstance(phase["output_sha256"], str) and HEX64.fullmatch(phase["output_sha256"])
                if matches_request and not publisher_files_match(path, tested, index, phase):
                    entry["publisher_execution"] = {"status": "unverified", "reason": "test_evidence_missing_or_changed"}
                    matches_request = False
        if matches_request and proof:
            entry["publisher_execution"] = {**proof, "status": tested["status"],
                                            "manifest_sha256": phase.get("manifest_after")}
            if project := tested.get("test_project"):
                entry["publisher_execution"]["test_project"] = project
            if phase:
                phases["test"] = phase
        elif matches_request or unsupported_before_test:
            entry["publisher_execution"] = {"status": tested["status"]}
        if "publisher_execution" in entry and tested.get("reason"):
            entry["publisher_execution"]["reason"] = tested["reason"]
        if verified_execution_timing(row, receipt) and timing_files_match(path, row, index):
            entry["warm_import"] = {**timing, "receipt_sha256": checksum, "logs_verified": True}
            entry["execution_key"] = row["execution_key"]
        yield entry


def observations(root, active):
    base = root / "build-census/offline-general"
    archives = {}
    output = defaultdict(dict)
    diagnostics = {(row["receipt_sha256"], row["uuid"], row["tree"]): row
                   for row in json.loads(DIAGNOSTICS.read_text())}
    for path in (*receipt_paths(base), *execution_receipt_paths(base)):
        try:
            if path.relative_to(base).parts[0] == "execution":
                for entry in execution_observations(path, root, active, archives):
                    key = (entry["receipt_sha256"], entry["registry"], entry["version"], entry.get("receipt_result_index"))
                    output[entry["uuid"]][key] = entry
                continue
            body = path.read_bytes()
            receipt = json.loads(body)
            scope, pin, *tail = path.relative_to(base).parts
            if (SCOPES.get(scope) != receipt["scope"] or not HEX64.fullmatch(pin)
                    or receipt.get("fence") != "loopback_denied_source_read_only_sibling_denied"):
                continue
            general = receipt["registry_archive"]
            alternate = receipt.get("alternate_registry_archive")
            if (general["uuid"] != GENERAL or general["sha256"] != receipt["registry_sha256"]
                    or (scope in ALTERNATE_SCOPES) != bool(alternate)):
                continue
            registry = alternate or general
            registry_set = {GENERAL: general}
            if alternate:
                if alternate["uuid"] == GENERAL:
                    continue
                registry_set[alternate["uuid"]] = alternate
            fingerprint = registry_fingerprint(registry_set)
            generation = None if scope in ORIGINAL_SCOPES else pin
            if scope in ORIGINAL_SCOPES and pin != general["sha256"]:
                continue
            if generation and not (root / "registry-current" / generation / "ready").is_file():
                continue
            if alternate and (not tail or tail[0] != fingerprint):
                continue
            for source in registry_set.values():
                archive = root / "raw/registries" / Path(source["archive"]).name
                if archive not in archives:
                    with archive.open("rb") as stream:
                        archives[archive] = file_digest(stream, "sha256").hexdigest()
                if archives[archive] != source["sha256"]:
                    break
            else:
                stamp = receipt.get("observed_at") or datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
                receipt["observed_at"] = stamp
                if datetime.fromisoformat(stamp).utcoffset() is None:
                    continue
                digest = sha256(body).hexdigest()
                for row in receipt["results"]:
                    entry = project(row, receipt, scope, pin, fingerprint, registry, active, digest)
                    if entry:
                        observation = diagnostics.get((digest, entry["uuid"], entry["tree"]))
                        if observation and entry["phases"].get(observation["phase"], {}).get("status") == observation["phase_status"]:
                            entry["diagnostic"] = observation
                        output[entry["uuid"]][digest, entry["registry"], entry["version"]] = entry
        except (OSError, KeyError, TypeError, ValueError):
            # Incomplete and incompatible receipts remain in the census ledger.
            continue
    for pin in (json.loads(ORIGINAL.read_text()), *current_admissions().values()):
        for entry in full_observations(root, pin, active):
            output[entry["uuid"]][entry["receipt_sha256"], entry["registry"], entry["version"]] = entry
    for pilot, manifest, scope, registry_name, detail in MANIFEST_PILOTS:
        if pilot.is_file() and manifest.is_file() and (entry := manifest_pilot(pilot, manifest, scope, registry_name, detail)):
            if pilot == BLOCKSPARSEARRAYS_PILOT and BLOCKSPARSEARRAYS_TEST.is_file():
                body = BLOCKSPARSEARRAYS_TEST.read_bytes()
                test = json.loads(body)
                if (test["basis_receipt_sha256"] == entry["receipt_sha256"]
                        and test["request"] == {key: entry[key] for key in ("name", "uuid", "registry", "version", "tree")}
                        and test["scope"] == "publisher_test_subset" and test["status"] == "verified"
                        and test["final_manifest_sha256"] == entry["final_manifest_sha256"]
                        and sha256(test["log"].encode()).hexdigest() == test["log_sha256"]):
                    entry["publisher_test_subset"] = {key: test[key] for key in (
                        "scope", "status", "path", "blob", "observed_at", "elapsed_seconds", "profile_sha256",
                        "source_trees_reused", "full_suite_missing_dependencies", "final_manifest_sha256", "log_sha256")}
                    entry["publisher_test_subset"]["receipt_sha256"] = sha256(body).hexdigest()
            output[entry["uuid"]][entry["receipt_sha256"], entry["registry"], entry["version"]] = entry
    return {uuid: sorted(rows.values(), key=lambda row: (row["environment_current"], row["observed_at"]), reverse=True)
            for uuid, rows in output.items()}


def manifest_pilot(pilot, manifest_path, scope, registry_name, detail):
    body = pilot.read_bytes()
    receipt = json.loads(body)
    target = receipt["request"]
    phase_names = ("source_fixup", "artifacts", "install", "precompile", "load")
    phases = receipt["phases"]
    manifest = sha256(manifest_path.read_bytes()).hexdigest()
    if (receipt["scope"] != scope
            or receipt["fence"] != "loopback_denied_source_read_only_sibling_denied"
            or receipt["status"] != "verified" or receipt["fixed_manifest_sha256"] != manifest
            or any(phases.get(phase, {}).get("status") != "verified"
                   or phases[phase]["manifest_after"] != manifest for phase in phase_names)
            or any(phases[phase]["manifest_before"] != manifest for phase in phase_names[1:])
            or phases["source_fixup"]["manifest_before"] != receipt["original_manifest_sha256"]):
        return None
    source, = [item for item in receipt["sources"]
               if all(item[key] == value for key, value in target.items())]
    return {
        **target, "registry_name": registry_name, "queue_scope": scope,
        "registry_archive_sha256": source["registry_sha256"], "environment_current": False,
        **{key: receipt[key] for key in ("registry_set_sha256", "registry_generation", "julia", "julia_revision",
                                        "profile_sha256", "platform", "observed_at")},
        "receipt_sha256": sha256(body).hexdigest(), "runtime_status": receipt["status"],
        "resolved_manifest_sha256": receipt["original_manifest_sha256"], "final_manifest_sha256": manifest,
        "phases": {name: {key: value for key, value in phases[name].items() if key in
                         {"status", "wall_seconds", "manifest_before", "manifest_after", "materialized", "mode"}}
                   for name in phase_names},
        "diagnostic": {"code": "exact_manifest_pilot", "phase": "source_fixup",
                       "detail": detail},
    }

# This historical scheduler receipt predates the explicit invocation field.
SCHEDULED_TAIL_S = "656cd013c4eebb6aaea60437516f0a944aaecd288454d6e752043564d70c20c9"


def full_observations(root, pin=None, active=None):
    if pin is None:
        pin = json.loads(ORIGINAL.read_text())
    generation = pin.get("registry_generation")
    paths = scoped_full_receipt_paths(root, generation)
    if not paths:
        return
    scope = "current_full" if generation else "original_full"
    expected_scope = CURRENT_FULL_REGISTRY_SCOPE if generation else FULL_REGISTRY_SCOPE
    census = root / "registry-current" / generation / "registry.jsonl" if generation else root / "registry-v3.jsonl"
    with census.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != pin["registry_sha256"]:
            return
    registries = registry_snapshot(census, fixture_registries())
    fingerprint = registry_fingerprint(registries)
    if fingerprint != pin["registry_set_sha256"]:
        return
    expected_roots = {coordinate(row): row for row in pin["cohort"]} if generation else {}
    timings = warm_imports() if generation else {}
    for path in paths:
        try:
            body = path.read_bytes()
            receipt = json.loads(body)
            if (receipt["scope"] != expected_scope or receipt.get("registry_generation") != generation
                    or receipt["registry_set_sha256"] != fingerprint
                    or receipt["registry_count"] != len(registries) or receipt["registry_archive"] != registries[GENERAL]
                    or receipt["registry_sha256"] != registries[GENERAL]["sha256"]
                    or receipt["fence"] != "loopback_denied_source_read_only_sibling_denied"
                    or datetime.fromisoformat(receipt["observed_at"]).utcoffset() is None):
                continue
            checksum = sha256(body).hexdigest()
            for row in receipt["results"]:
                target = row["request"]
                if generation:
                    expected = expected_roots.get(coordinate(target))
                    if not expected or any(target[key] != expected[key] for key in ("name", "project_blob", "archive_sha256")):
                        continue
                registry = registries[target["registry_uuid"]]
                if row["status"] == "verified":
                    authority = next((a for a in row["registry_authorities"] if a["uuid"] == target["uuid"]), None)
                    source = next((a for a in row["sources"] if a["uuid"] == target["uuid"]), None)
                    keys = ("name", "uuid", "version", "tree")
                    if (not authority or not source or any(a.get(k) != target[k] for a in (authority, source) for k in keys)
                            or (authority["registry"], authority["registry_sha256"]) != (registry["uuid"], registry["sha256"])
                            or row["phases"]["artifacts"]["status"] != "verified"
                            or ("archive_sha256" in target and any(source.get(k) != target[k]
                                                                  for k in ("archive_sha256", "project_blob")))):
                        continue
                entry = project(row, receipt, scope, generation, fingerprint, registry, active, checksum)
                if entry:
                    if generation and (checksum == SCHEDULED_TAIL_S or
                                       (receipt.get("scheduled_tail") is True and row.get("scheduled_tail") is True)):
                        entry["scheduled_tail"] = True
                    diagnostic = full_diagnostic(row)
                    if diagnostic:
                        entry["diagnostic"] = diagnostic
                    measured = timings.get((checksum, coordinate(target)))
                    if measured and (timing := warm_import(row, measured)):
                        entry["warm_import"] = timing
                    yield entry
        except (OSError, KeyError, TypeError, ValueError):
            continue


def full_diagnostic(row):
    if row["status"] == "unsupported":
        code = row.get("reason_code")
        if code in ARTIFACT_DIAGNOSTICS:
            return {"code": code, "phase": "artifacts", "detail": ARTIFACT_DIAGNOSTICS[code]}
        reason = row.get("reason") or ""
        if reason.endswith(": package code required for deps/build.jl"):
            return {"code": "publisher_build_script_required", "phase": "install",
                    "detail": "The package requires a publisher build script. This guarded run did not execute it."}
        if reason == "artifact download origin outside pilot scope":
            return {"code": "artifact_origin_outside_scope", "phase": "artifacts",
                    "detail": "The artifact download origin falls outside this guarded run's acquisition scope."}
    for phase in ("install", "precompile", "load"):
        if row["status"] == f"{phase}_worker_exit" and row["phases"].get(phase, {}).get("status") == "worker_exit":
            return {"code": "worker_exit", "phase": phase,
                    "detail": f"The {phase} worker exited before this phase could be verified."}
    return None


def project(row, receipt, scope, pin, fingerprint, registry, active, digest):
    generation = None if scope in ORIGINAL_SCOPES else pin
    full = scope in {"original_full", "current_full"}
    if full:
        expected_scope = CURRENT_FULL_REGISTRY_SCOPE if scope == "current_full" else FULL_REGISTRY_SCOPE
        if (row["scope"], row.get("registry_generation"), row["registry_set_sha256"], row["request"]["registry_uuid"]) != (
                expected_scope, generation, fingerprint, registry["uuid"]):
            return None
    elif tuple(row.get(key) for key in ("scope", "queue_scope", "registry_generation", "registry_set_sha256", "registry_uuid")) != (
            SCOPES[scope], scope, generation, fingerprint, registry["uuid"]):
        return None
    if tuple(row.get(key) for key in ("julia_version", "julia_revision", "platform", "profile_sha256", "registry_sha256")) != (
            receipt["julia"], receipt["julia_revision"], receipt["platform"], receipt["profile_sha256"], receipt["registry_sha256"]):
        return None
    target = row["request"]
    if (not HEX40.fullmatch(target["tree"]) or not HEX40.fullmatch(receipt["julia_revision"])
            or not HEX64.fullmatch(receipt["profile_sha256"])):
        return None
    phases = {name: {key: value for key, value in row["phases"][name].items()
                     if key in {"status", "wall_seconds", "manifest_after", "evidence", "cache_mode", "mode"}}
              for name in (*(("artifacts",) if full else ()), *PHASES) if name in row["phases"]}
    final = next((phase["manifest_after"] for phase in reversed(phases.values())
                  if HEX64.fullmatch(phase.get("manifest_after") or "")), None)
    if row["status"] == "verified" and (not final or not HEX64.fullmatch(row.get("resolved_manifest_sha256") or "")
            or any(phases.get(phase, {}).get("status") != "verified"
                   or phases[phase].get("manifest_after") != final for phase in PHASES[:3])):
        return None
    return {
        **{key: target[key] for key in ("name", "uuid", "version", "tree")},
        "registry": registry["uuid"], "registry_name": registry["name"],
        "registry_archive_sha256": registry["sha256"],
        "registry_set_sha256": fingerprint, "registry_generation": generation, "queue_scope": scope,
        "environment_current": bool(generation and generation == active),
        **{key: receipt[key] for key in ("julia", "julia_revision", "platform", "profile_sha256", "observed_at")},
        "receipt_sha256": digest, "runtime_status": row["status"], "phases": phases,
        "resolved_manifest_sha256": row.get("resolved_manifest_sha256"), "final_manifest_sha256": final,
        **({"runtime_observation": {key: row["runtime_observation"][key] for key in
            ("sha256", "observed_at", "registry_set_sha256", "registry_generation")}}
           if row.get("runtime_observation") else {}),
    }


def scheduled_generations(root):
    """Pin one active generation and its preceding ready generation for this run."""
    active = json.loads((root / "maintenance/general-feed.json").read_text())["active"]
    if not HEX64.fullmatch(active or ""):
        raise ValueError("No active content-addressed registry generation")
    base = root / "registry-current"
    ready = base / active / "ready"
    if not ready.is_file():
        raise ValueError("Active registry generation is not ready")
    cutoff = ready.stat().st_mtime_ns
    prior = []
    for path in base.glob("*/ready"):
        generation = path.parent.name
        if generation != active and HEX64.fullmatch(generation):
            timestamp = path.stat().st_mtime_ns
            if timestamp < cutoff:
                prior.append((timestamp, generation))
    return active, max(prior)[1] if prior else None


def run_execution(data, generation, plan, *, previous=None, scheduled=False, maintenance_window=False):
    import fcntl
    import shutil
    from tempfile import mkdtemp
    from build_census import julia_count
    from census_campaign import campaign_lock, campaign_pending
    from census_capsule import SOURCE_BUDGET, JuliaSlotBusy, current_registry, run_capsule
    from census_full import sync_receipt
    from storage_guard import STOP_AT

    selection = {"scheduled": scheduled, "previous_generation": previous, "current_generation": generation}
    lock_path = data / "build-census/census.lock"
    with campaign_lock(data) as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({**selection, "state": "execution_deferred", "reason": "campaign_active",
                              "lock_hold_seconds": 0}), flush=True)
            return 0
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if scheduled else fcntl.LOCK_NB))
            except BlockingIOError:
                print(json.dumps({**selection, "state": "execution_deferred", "reason": "census_lock_busy"}), flush=True)
                return 0
            started = perf_counter()
            pending = campaign_pending(data, generation)
            held = perf_counter() - started
        deferred = pending and not maintenance_window
        print(json.dumps({**selection, "state": "execution_deferred" if deferred else "execution_admitted",
                          "campaign_pending": pending, "maintenance_window": maintenance_window,
                          "lock_hold_seconds": round(held, 6)}), flush=True)
        if deferred:
            return 0
        base = data / "registry-current" / generation
        fingerprint = registry_snapshot(base / "registry.jsonl", ())[GENERAL]["sha256"]
        registry = current_registry(data, generation, fingerprint, plan)
        if julia_count() or shutil.disk_usage(data).free < STOP_AT + SOURCE_BUDGET:
            return 75
        directory = data / "build-census/offline-general/execution" / generation
        directory.mkdir(parents=True, exist_ok=True)
        work = Path(mkdtemp(prefix=".capsules-", dir=directory))
        try:
            receipt = run_capsule(data, work, plan, fingerprint, False, True, (), registry,
                                  execution_selection=selection)
        except JuliaSlotBusy:
            return 75
        with (work / "receipt.json").open("rb") as stream:
            checksum = file_digest(stream, "sha256").hexdigest()
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            started = perf_counter()
            published = work.with_name(work.name[1:])
            work.rename(published)
            sync_receipt(published / "receipt.json")
            held = perf_counter() - started
        print(json.dumps({**selection, "state": "execution_published", "path": str(published),
                          "receipt_sha256": checksum,
                          "lock_hold_seconds": round(held, 6), "completed": receipt["completed"]}), flush=True)
        return 0


def main():
    import argparse
    import shutil
    from build_census import build_priority
    from census_packed import LAPTOP_FLOOR, pause_active
    from storage_guard import STOP_AT

    parser = argparse.ArgumentParser(description="Plan a bounded execution cohort from two registry generations")
    parser.add_argument("data", type=Path)
    parser.add_argument("generation", nargs="?")
    parser.add_argument("--scheduled", action="store_true",
                        help="Resolve and measure a fresh bounded cohort on the active registry")
    parser.add_argument("--maintenance-window", action="store_true",
                        help="Allow the scheduled cohort while the drained campaign still has pending work")
    parser.add_argument("--previous")
    parser.add_argument("--execute", action="store_true", help="Run the exact plan with the guarded capsule worker")
    args = parser.parse_args()
    args.data = args.data.resolve()
    if args.maintenance_window and not args.scheduled:
        parser.error("--maintenance-window requires --scheduled")
    if args.scheduled:
        if args.generation or args.previous or args.execute:
            parser.error("--scheduled selects the registry generations and enables execution")
        args.generation, args.previous = scheduled_generations(args.data)
        args.execute = True
    if not HEX64.fullmatch(args.generation or "") or (args.previous and not HEX64.fullmatch(args.previous)):
        parser.error("Expected content-addressed registry generations")
    if args.previous == args.generation:
        parser.error("Previous and current registry generations must differ")
    base = args.data / "registry-current"
    current, edges = registry_execution_input(base / args.generation)
    previous = registry_execution_input(base / args.previous)[0] if args.previous else []
    plan = execution_plan(current, previous, edges, build_priority(args.data, base / args.generation / "dependencies.tsv"))
    if not args.execute:
        print(json.dumps(plan, indent=2))
        return
    if (shutil.disk_usage(Path.home()).free < LAPTOP_FLOOR or
            shutil.disk_usage(args.data).free < STOP_AT or (args.scheduled and pause_active(args.data))):
        parser.exit(75, "Execution paused at the disk floor\n")
    if plan:
        parser.exit(run_execution(args.data, args.generation, plan, previous=args.previous, scheduled=args.scheduled,
                                  maintenance_window=args.maintenance_window))


if __name__ == "__main__":
    main()
