from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from catalog_snapshots import recent_observations, retain_package_feeds

DIRECTORY = Path(__file__).resolve().parents[1] / "docs/evidence/runtime-refresh"
RULE = runpy.run_path(str(DIRECTORY / "project-pair.py"))


def planned_measurement(plan_name, uuid=None):
    plan = json.loads((DIRECTORY / plan_name).read_bytes())
    request = next(row for row in plan["rows"] if row["uuid"] == uuid or uuid is None)
    return dict(request=request, generation=plan["generation"], julia="1.13.5",
                julia_revision="1" * 40, launcher_sha256="2" * 64, fence_sha256="3" * 64,
                platform="linux", target=("linux-platform", "cpu"), method_sha256="4" * 64,
                warm_status="verified", load={"status": "verified", "manifest_after": "5" * 64},
                sha256="6" * 64, samples_ns=[95, 100, 105], observed_at="2026-12-15T10:00:00+00:00")


class RuntimeRegressionPairTest(unittest.TestCase):
    def setUp(self):
        self.baseline = planned_measurement("anvil-baseline.json")
        self.measured = planned_measurement("anvil-plan.json", self.baseline["request"]["uuid"])
        self.measured.update(sha256="7" * 64, samples_ns=[115, 120, 125],
                             observed_at="2026-12-15T11:00:00+00:00")

    def test_exact_checkpoint_pair_projects_both_receipts_to_feed(self):
        event = RULE["project_pair"](self.baseline, self.measured)
        self.assertEqual("runtime_regression", event["kind"])
        self.assertEqual((self.baseline["sha256"], self.measured["sha256"]),
                         (event["baseline_receipt_sha256"], event["receipt_sha256"]))
        self.assertEqual([event], recent_observations([event], 25))
        with tempfile.TemporaryDirectory() as work:
            snapshot = Path(work)
            retain_package_feeds(snapshot, None, [], [event])
            path = snapshot / "package-feeds" / f"{event['uuid'][:3]}.json"
            self.assertEqual([event], json.loads(path.read_bytes())[event["uuid"]]["observations"])

    def test_rejects_foreign_release_wrong_dependency_pin_and_incompatible_measurement(self):
        for changes in ({"target": ("other", "cpu")}, {"method_sha256": "8" * 64},
                        {"warm_status": "verification_failed"}, {"samples_ns": [105, 120, 125]},
                        {"samples_ns": [107, 110, 114]}):
            with self.subTest(changes=changes):
                self.assertIsNone(RULE["project_pair"](self.baseline, {**self.measured, **changes}))
        for request in ({**self.measured["request"], "tree": "9" * 40},
                        {**self.measured["request"], "dependency_pins": self.baseline["request"]["dependency_pins"]}):
            with self.subTest(request=request), self.assertRaises(ValueError):
                RULE["project_pair"](self.baseline, {**self.measured, "request": request})

    def test_cli_certifies_local_receipt_bytes_and_rejects_changed_sample_log(self):
        def write_receipt(folder, measurement):
            job = folder / "job"
            job.mkdir(parents=True)
            request = measurement["request"]
            manifest = "".join(
                f"[[deps.{entry['name']}]]\nuuid = {json.dumps(entry['uuid'])}\n"
                f"version = {json.dumps(entry['version'])}\n"
                f"git-tree-sha1 = {json.dumps(entry['tree'])}\n"
                for entry in (request, *request["dependency_pins"])
            )
            (job / "Manifest.toml").write_text(manifest)
            manifest_sha256 = sha256(manifest.encode()).hexdigest()
            samples = []
            for index, value in enumerate(measurement["samples_ns"], 1):
                platform, hardware = measurement["target"]
                content = f"require_ns={value}\nhardware={hardware}\nplatform={platform}\n".encode()
                (job / f"warm-import-{index}.log").write_bytes(content)
                samples.append({"require_ns": value, "status": "verified",
                                "platform": measurement["target"][0], "hardware": measurement["target"][1],
                                "output_sha256": sha256(content).hexdigest()})
            row = {"request": request, "job": "job", "status": "verified",
                   "phases": {"load": {"status": "verified", "manifest_after": manifest_sha256}},
                   "warm_import": {"status": "verified", "manifest_sha256": manifest_sha256,
                                   "samples": samples, "median_require_ns": samples[1]["require_ns"],
                                   "range_require_ns": [samples[0]["require_ns"], samples[-1]["require_ns"]],
                                   "measurement_method_sha256": measurement["method_sha256"]}}
            receipt = {"results": [row], "execution_pin": {}, "registry_generation": measurement["generation"],
                       "julia": measurement["julia"], "julia_revision": measurement["julia_revision"],
                       "julia_launcher_sha256": measurement["launcher_sha256"],
                       "profile_sha256": measurement["fence_sha256"],
                       "platform": measurement["platform"], "observed_at": measurement["observed_at"]}
            path = folder / "receipt.json"
            path.write_text(json.dumps(receipt))
            return path

        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            baseline = write_receipt(folder / "baseline", self.baseline)
            measured = write_receipt(folder / "measured", self.measured)
            with patch.object(sys, "argv", ["project-pair.py", str(baseline), str(measured)]):
                with redirect_stdout(StringIO()) as output:
                    RULE["main"]()
                event, = json.loads(output.getvalue())
                self.assertEqual(sha256(baseline.read_bytes()).hexdigest(), event["baseline_receipt_sha256"])
                self.assertEqual(sha256(measured.read_bytes()).hexdigest(), event["receipt_sha256"])
                original = measured.read_bytes()
                for key, value in (("require_ns", 114), ("hardware", "other"), ("platform", "different")):
                    timing = json.loads(original)
                    warm = timing["results"][0]["warm_import"]
                    if key == "require_ns":
                        warm["samples"][0][key] = warm["range_require_ns"][0] = value
                    else:
                        for sample in warm["samples"]:
                            sample[key] = value
                    measured.write_text(json.dumps(timing))
                    with self.subTest(key=key), self.assertRaisesRegex(ValueError, "sample differs from receipt"):
                        RULE["SCORER"]["certify"](measured)
                missing = json.loads(original)
                del missing["results"][0]["warm_import"]["measurement_method_sha256"]
                measured.write_text(json.dumps(missing))
                with self.assertRaisesRegex(ValueError, "measurement method"):
                    RULE["SCORER"]["certify"](measured)
                measured.write_bytes(original)
                (measured.parent / "job/warm-import-1.log").write_text("changed")
                with redirect_stdout(StringIO()) as rejected:
                    with self.assertRaisesRegex(ValueError, "sample differs from receipt"):
                        RULE["main"]()
                self.assertEqual("", rejected.getvalue())
