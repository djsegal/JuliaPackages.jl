"""Verify harvested capsule evidence and score matched ForwardDiff pairs."""

import json
import re
from hashlib import file_digest, sha256
from pathlib import Path
from statistics import median
import sys
import tomllib


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def verify_phase(directory, result, phase):
    proof = result.get("phases", {}).get(phase)
    if not proof:
        return None
    job = directory / result["job"]
    manifest = job / "Manifest.toml"
    if proof["manifest_after"] != digest(manifest):
        raise ValueError(f"{manifest}: manifest differs from {phase} receipt")
    request = result["request"]
    deps = tomllib.loads(manifest.read_text())["deps"]
    for target in (request, *request.get("dependency_pins", [])):
        exact = [(row["uuid"], row.get("version"), row.get("git-tree-sha1")) for row in deps[target["name"]]]
        if (target["uuid"], target["version"], target["tree"]) not in exact:
            raise ValueError(f"{manifest}: missing exact {target['name']} coordinate")
    if phase == "test" and proof["output_sha256"] != digest(job / "test.log"):
        raise ValueError(f"{job}: publisher test output differs from receipt")
    return proof


def certify(path):
    receipt = json.loads(path.read_text())
    row, = receipt["results"]
    tested = row.get("upstream_test", {})
    load = verify_phase(path.parent, row, "load")
    test = verify_phase(path.parent, tested, "test")
    if tested.get("status") == "verified":
        if (tested["request"] != row["request"] or not tested.get("test_entry")
                or not test or test["status"] != "verified"
                or test["manifest_before"] != test["manifest_after"]):
            raise ValueError(f"{path}: incomplete or inconsistent publisher test proof")
    timing = row.get("warm_import", {})
    samples = []
    target = None
    if timing.get("status") == "verified":
        if timing["manifest_sha256"] != load["manifest_after"]:
            raise ValueError(f"{path}: warm import manifest differs from load")
        if not re.fullmatch(r"[a-f0-9]{64}", timing.get("measurement_method_sha256") or ""):
            raise ValueError(f"{path}: missing or invalid measurement method")
        measurements = timing["samples"]
        samples = [sample["require_ns"] for sample in measurements]
        targets = {(sample["platform"], sample["hardware"]) for sample in measurements}
        if (len(samples) != 3 or len(targets) != 1 or min(samples) <= 0 or
                median(samples) != timing["median_require_ns"] or
                [min(samples), max(samples)] != timing["range_require_ns"]):
            raise ValueError(f"{path}: inconsistent warm import samples")
        target, = targets
        for index, sample in enumerate(measurements, 1):
            log = path.parent / row["job"] / f"warm-import-{index}.log"
            output = log.read_bytes()
            fields = re.findall(r"(?m)^(require_ns|hardware|platform)=(.+)$", output.decode(errors="replace"))
            if (sample["status"] != "verified" or sample["output_sha256"] != sha256(output).hexdigest()
                    or len(fields) != 3 or dict(fields) != {key: str(sample[key])
                                                           for key in ("require_ns", "hardware", "platform")}):
                raise ValueError(f"{log}: warm import sample differs from receipt")
    return {
        "path": str(path), "sha256": digest(path), "request": row["request"],
        "execution_pin": receipt["execution_pin"], "generation": receipt["registry_generation"],
        "julia": receipt["julia"], "julia_revision": receipt["julia_revision"],
        "launcher_sha256": receipt["julia_launcher_sha256"], "fence_sha256": receipt["profile_sha256"],
        "platform": receipt["platform"], "observed_at": receipt["observed_at"],
        "status": row["status"], "reason": row.get("reason"),
        "load": load, "test": test, "test_entry": tested.get("test_entry"),
        "test_project": tested.get("test_project"), "test_status": tested.get("status"),
        "test_reason": tested.get("reason"), "target": target, "samples_ns": samples,
        "method_sha256": timing.get("measurement_method_sha256"), "warm_status": timing.get("status"),
    }


def regression(baseline, changed):
    comparable = ("julia", "julia_revision", "launcher_sha256", "fence_sha256", "platform", "target", "method_sha256")
    if not all(baseline[field] == changed[field] for field in comparable):
        return None
    old, new = baseline["samples_ns"], changed["samples_ns"]
    if not old or not new or min(new) <= max(old) or median(new) * 5 < median(old) * 6:
        return None
    request = changed["request"]
    identity = {key: request[key] for key in ("uuid", "name", "version", "tree")}
    return {
        **identity, "kind": "runtime_regression", "phase": "load", "registry": request["registry_uuid"],
        "julia": changed["julia"], "platform": changed["target"][0],
        "observed_at": max(baseline["observed_at"], changed["observed_at"]),
        "receipt_sha256": changed["sha256"], "baseline_receipt_sha256": baseline["sha256"],
        "manifest_sha256": changed["load"]["manifest_after"],
        "baseline_manifest_sha256": baseline["load"]["manifest_after"],
        "source": f"https://storage.julialang.net/package/{request['uuid']}/{request['tree']}",
        "summary": f"Warm import median rose from {median(old):,d} ns to {median(new):,d} ns "
                   "with ForwardDiff 1.5.0 and 1.5.1 pinned in the respective manifests.",
    }


def main():
    root = Path(sys.argv[1])
    rows = [certify(path) for path in sorted(root.glob("*/outputs/*/receipt.json"))]
    pairs = {}
    for row in rows:
        request = row["request"]
        pins = request.get("dependency_pins", [])
        if pins:
            pin, = pins
            assert pin["name"] == "ForwardDiff"
            identity = tuple(request[field] for field in ("uuid", "registry_uuid", "version", "tree"))
            versions = pairs.setdefault(identity, {})
            if pin["version"] in versions:
                raise ValueError(f"Duplicate observation for {identity} with {pin}")
            versions[pin["version"]] = row
    events = [event for pair in pairs.values() if {"1.5.0", "1.5.1"} <= pair.keys()
              if (event := regression(pair["1.5.0"], pair["1.5.1"]))]
    verified_dependents = sum(pair.get("1.5.1", {}).get("test_status") == "verified" for pair in pairs.values())
    print(json.dumps({"receipts": rows, "verified_changed_dependents": verified_dependents,
                      "paired_dependents": sum(len(pair) == 2 for pair in pairs.values()),
                      "regressions": events}, indent=2))


if __name__ == "__main__":
    main()
