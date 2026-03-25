"""Project exact scoped census receipts into the catalog at publication time."""

from collections import defaultdict
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re

from build_census import GENERAL, registry_fingerprint, registry_snapshot
from census_full import (CURRENT_FULL_REGISTRY_SCOPE, FULL_REGISTRY_SCOPE, ORIGINAL,
                         all_receipt_paths as full_receipt_paths, coordinate, current_admissions,
                         receipt_paths as scoped_full_receipt_paths)
from registry_census import fixture_registries

HEX40 = re.compile(r"[a-f0-9]{40}")
HEX64 = re.compile(r"[a-f0-9]{64}")
PHASES = ("install", "precompile", "load", "test")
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


def warm_imports():
    if not WARM_IMPORT.is_file():
        return {}
    body = WARM_IMPORT.read_bytes()
    receipt = json.loads(body)
    return {(row["cohort_receipt_sha256"], coordinate(row["request"])): (row, sha256(body).hexdigest())
            for row in receipt["results"]}


def warm_import(row, measured):
    sample, receipt_digest = measured
    flags = ["--pkgimages=existing", "--compiled-modules=existing"]
    load = row["phases"]["load"]
    if (row["status"] != "verified" or row.get("runtime_observation") or sample["request"] != row["request"]
            or load.get("cache_mode") != "pkg_strict_cache_generated"
            or sample["runtime_identity"] != row["runtime_identity"]
            or sample["manifest_sha256"] != load["manifest_after"] or sample["cache_flags"] != flags):
        return None
    checks = sample["samples"]
    if (len(checks) != 3 or not all(check["status"] == "verified"
            and type(check["require_ns"]) is int and check["require_ns"] > 0
            and check["process_wall_s"] > 0 and check["hardware"] and check["platform"] for check in checks)
            or len({(check["hardware"], check["platform"]) for check in checks}) != 1):
        return None
    return {**{key: sample[key] for key in ("manifest_sha256", "cache_flags", "compiled_cache", "samples",
                                           "measurement_program_sha256")},
            "receipt_sha256": receipt_digest}


def receipt_paths(base):
    patterns = ("original/*/attempts/*/receipt.json", "current/*/attempts/*/receipt.json",
                "alternate/*/*/attempts/*/receipt.json", "original_alternate/*/*/attempts/*/receipt.json")
    return sorted(path for pattern in patterns for path in base.glob(pattern))


def observations(root, active):
    base = root / "build-census/offline-general"
    archives = {}
    output = defaultdict(dict)
    diagnostics = {(row["receipt_sha256"], row["uuid"], row["tree"]): row
                   for row in json.loads(DIAGNOSTICS.read_text())}
    for path in receipt_paths(base):
        try:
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
