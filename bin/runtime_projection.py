"""Project exact scoped census receipts into the catalog at publication time."""

from collections import defaultdict
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re

from build_census import GENERAL, registry_fingerprint

HEX40 = re.compile(r"[a-f0-9]{40}")
HEX64 = re.compile(r"[a-f0-9]{64}")
PHASES = ("install", "precompile", "load", "test")
SCOPES = {"original": "production_general", "current": "production_general",
          "alternate": "general_plus_one_admission"}


def receipt_paths(root):
    base = root / "build-census/offline-general"
    patterns = ("original/*/attempts/*/receipt.json", "current/*/attempts/*/receipt.json",
                "alternate/*/*/attempts/*/receipt.json")
    return sorted(path for pattern in patterns for path in base.glob(pattern))


def observations(root, active):
    base = root / "build-census/offline-general"
    archives = {}
    output = defaultdict(dict)
    for path in receipt_paths(root):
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
                    or (scope == "alternate") != bool(alternate)):
                continue
            registry = alternate or general
            registry_set = {GENERAL: general}
            if alternate:
                if alternate["uuid"] == GENERAL:
                    continue
                registry_set[alternate["uuid"]] = alternate
            fingerprint = registry_fingerprint(registry_set)
            generation = None if scope == "original" else pin
            if scope == "original" and pin != general["sha256"]:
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
                        output[entry["uuid"]][digest, entry["registry"], entry["version"]] = entry
        except (OSError, KeyError, TypeError, ValueError):
            # Incomplete and incompatible receipts remain in the census ledger.
            continue
    return {uuid: sorted(rows.values(), key=lambda row: (row["environment_current"], row["observed_at"]), reverse=True)
            for uuid, rows in output.items()}


def project(row, receipt, scope, pin, fingerprint, registry, active, digest):
    generation = None if scope == "original" else pin
    if tuple(row.get(key) for key in ("scope", "queue_scope", "registry_generation", "registry_set_sha256", "registry_uuid")) != (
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
                     if key in {"status", "wall_seconds", "manifest_after", "evidence", "cache_mode"}}
              for name in PHASES if name in row["phases"]}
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
