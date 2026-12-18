from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from build_census import GENERAL
from catalog_snapshots import recent_observations, runtime_milestones
from refresh_catalog import execution_receipt_stamps
from runtime_projection import observations


class RuntimeProjectionInputsTest(unittest.TestCase):
    def test_published_input_fingerprint_changes_with_backing_registry_evidence(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            generation = "a" * 64
            ready = root / "registry-current" / generation / "ready"
            ready.parent.mkdir(parents=True)
            ready.touch()
            archive = root / "raw/registries/fixture.tar.gz"
            archive.parent.mkdir(parents=True)
            body = b"fixture registry"
            archive.write_bytes(body)
            digest = sha256(body).hexdigest()
            path = root / "build-census/offline-general/execution" / generation / "capsules-fixture/receipt.json"
            path.parent.mkdir(parents=True)
            request = {"uuid": "package", "name": "Fixture", "version": "1.0", "tree": "b" * 40,
                       "registry_uuid": GENERAL}
            job = path.parent / "test-resolver-0/job"
            job.mkdir(parents=True)
            (job / "Manifest.toml").write_bytes(b"manifest")
            log = job / "test.log"
            log.write_bytes(b"passed")
            manifest = sha256(b"manifest").hexdigest()
            publisher = {"request": request, "status": "verified", "job": "test-resolver-0/job",
                         "phases": {"test": {"status": "verified", "manifest_before": manifest,
                                             "manifest_after": manifest, "output_sha256": sha256(b"passed").hexdigest()}},
                         "test_entry": {"path": "test/runtests.jl", "sha256": "c" * 64}}
            row = {"request": request, "status": "verified", "upstream_test": publisher,
                   "resolved_manifest_sha256": "d" * 64,
                   "phases": {"load": {"status": "verified", "manifest_after": "d" * 64}}}
            receipt = {"scope": "bounded_general_pilot", "fence": "loopback_denied_source_read_only_sibling_denied",
                       "registry_archive": {"uuid": GENERAL, "sha256": digest, "archive": archive.name, "name": "General"},
                       "registry_sha256": digest, "julia": "1.13.5", "julia_revision": "e" * 40,
                       "profile_sha256": "f" * 64, "platform": "arm64", "observed_at": "2026-12-15T12:00:00+00:00",
                       "results": [row]}
            path.write_text(json.dumps(receipt))
            original, diagnostics = root / "original.json", root / "diagnostics.json"
            original.write_text("{}")
            diagnostics.write_text("[]")

            def input_stamps():
                return execution_receipt_stamps(root, include_sources=True)

            with (patch("runtime_projection.ORIGINAL", original), patch("runtime_projection.DIAGNOSTICS", diagnostics),
                  patch("runtime_projection.current_admissions", return_value={}),
                  patch("runtime_projection.full_observations", return_value=[]),
                  patch("runtime_projection.MANIFEST_PILOTS", [])):
                start = input_stamps()
                current, = observations(root, generation)["package"]
                self.assertEqual("verified", current["publisher_execution"]["status"])
                for evidence in (log, job / "Manifest.toml"):
                    before = input_stamps()
                    evidence_bytes = evidence.read_bytes()
                    evidence.write_bytes(b"x" * len(evidence_bytes))
                    self.assertNotEqual(before, input_stamps())
                    changed, = observations(root, generation)["package"]
                    self.assertEqual("unverified", changed["publisher_execution"]["status"])
                    self.assertNotIn("test", changed["phases"])
                    self.assertEqual("verified", changed["runtime_status"])
                    evidence.rename(job / (evidence.name + ".missing"))
                    missing, = observations(root, generation)["package"]
                    self.assertEqual("unverified", missing["publisher_execution"]["status"])
                    evidence.write_bytes(evidence_bytes)
                restored, = observations(root, generation)["package"]
                self.assertEqual("verified", restored["publisher_execution"]["status"])


                row["upstream_test"] = {**publisher, "request": {**request, "tree": "9" * 40}}
                path.write_text(json.dumps(receipt))
                foreign_inputs = input_stamps()
                self.assertNotEqual(start, foreign_inputs)
                foreign, = observations(root, generation)["package"]
                self.assertNotIn("publisher_execution", foreign)

                row["upstream_test"] = {"status": "unsupported_test_environment", "reason": "publisher_test_manifest"}
                path.write_text(json.dumps(receipt))
                unsupported, = observations(root, generation)["package"]
                self.assertEqual(row["upstream_test"], unsupported["publisher_execution"])
                package = {"uuid": "package", "registrations": [
                    {"registry": {"uuid": GENERAL}, "versions": {"1.0": {"git-tree-sha1": request["tree"]}}}
                ], "runtime_observations": [unsupported]}
                event, = runtime_milestones(package)
                self.assertEqual(("runtime_observation", "load", "verified"),
                                 (event["kind"], event["phase"], event["status"]))
                self.assertNotIn("publisher_execution", event)

                # The scheduler can also select a stratum member as a pinned dependent.
                pin = {"uuid": "dep", "version": "2.0", "name": "Dep", "tree": "e" * 40}
                receipt["results"].append({**row, "request": {**request, "dependency_pins": [pin]}})
                path.write_text(json.dumps(receipt))
                rows = observations(root, generation)["package"]
                self.assertEqual(2, len(rows))
                self.assertEqual([[], [pin]], [r["dependency_pins"] for r in rows])
                package["runtime_observations"] = rows
                events = list(runtime_milestones(package))
                self.assertEqual(2, len(recent_observations(events * 2, 25)))
                self.assertEqual(1, len({event["receipt_sha256"] for event in events}))

                before_removal = input_stamps()
                archive.unlink()
                self.assertNotEqual(before_removal, input_stamps())
                self.assertEqual({}, observations(root, generation))
                archive.write_bytes(body)
                before_not_ready = input_stamps()
                self.assertIn("package", observations(root, generation))
                ready.unlink()
                self.assertNotEqual(before_not_ready, input_stamps())
                self.assertEqual({}, observations(root, generation))

    def test_matched_warm_imports_reach_global_and_package_feeds(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        import gzip
        from catalog_snapshots import retain
        from runtime_projection import execution_key, execution_observations, WARM_FLAGS

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            generation = "a" * 64
            ready = root / "registry-current" / generation / "ready"
            ready.parent.mkdir(parents=True)
            ready.touch()
            registry = root / "raw/registries/General.tar.gz"
            registry.parent.mkdir(parents=True)
            registry.write_bytes(b"fixture")
            checksum = sha256(registry.read_bytes()).hexdigest()
            request = dict(uuid="12345678-1234-1234-1234-123456789012", name="Fixture", version="1.0.0",
                           tree="b" * 40, registry_uuid=GENERAL)
            manifest = sha256(b"manifest").hexdigest()
            method, launcher, revision = "c" * 64, "d" * 64, "e" * 40
            key = execution_key(request, manifest, [revision, launcher, "linux", "cpu"], method)

            def project(hour, values):
                folder = root / "build-census/offline-general/execution" / generation / f"capsules-{hour}"
                job = folder / "resolver/run-0"
                job.mkdir(parents=True)
                (job / "Manifest.toml").write_bytes(b"manifest")
                samples = []
                for i, value in enumerate(values, 1):
                    raw = f"require_ns={value}\nhardware=cpu\nplatform=linux\n".encode()
                    (job / f"warm-import-{i}.log").write_bytes(raw)
                    samples.append(dict(require_ns=value, hardware="cpu", platform="linux", status="verified",
                                        process_wall_s=1, output_sha256=sha256(raw).hexdigest()))
                timing = dict(status="verified", samples=samples, cache_flags=WARM_FLAGS,
                              measurement_method_sha256=method, manifest_sha256=manifest)
                row = dict(request=request, status="verified", job="resolver/run-0", resolved_manifest_sha256=manifest,
                           execution_key=key, warm_import=timing, phases=dict(load=dict(status="verified", manifest_after=manifest)))
                receipt = dict(scope="bounded_general_pilot", fence="loopback_denied_source_read_only_sibling_denied",
                               registry_archive=dict(uuid=GENERAL, name="General", archive=registry.name, sha256=checksum),
                               registry_sha256=checksum, julia="1.13.5", julia_revision=revision, profile_sha256="f" * 64,
                               julia_launcher_sha256=launcher, observed_at=f"2026-12-15T{hour}:00:00Z",
                               platform="linux", results=[row])
                path = folder / "receipt.json"
                path.write_text(json.dumps(receipt))
                entry, = execution_observations(path, root, generation)
                return path, entry

            _, old = project(10, [95, 100, 105])
            path, new = project(11, [115, 120, 125])
            package = dict(uuid=request["uuid"], name="Fixture", runtime_observations=[new, old], registrations=[
                {"registry": {"uuid": GENERAL, "sha256": checksum}, "versions": {"1.0.0": {"git-tree-sha1": request["tree"]}}}])
            archive = root / "catalog.gz"
            archive.write_bytes(gzip.compress((json.dumps(package) + "\n").encode()))
            snapshot = root / "snapshots" / retain(archive, root)
            local = json.loads((snapshot / "package-feeds/123.json").read_bytes())[request["uuid"]]["observations"]
            for feed in (local, json.loads((snapshot / "observations.json").read_bytes())):
                event, = [e for e in feed if e["kind"] == "runtime_regression"]
                self.assertEqual((old["receipt_sha256"], new["receipt_sha256"]),
                                 (event["baseline_receipt_sha256"], event["receipt_sha256"]))
            for change in ({"execution_key": "1" * 64}, {"profile_sha256": "2" * 64},
                           {"observed_at": old["observed_at"]}, {"runtime_status": "unsupported"}):
                package["runtime_observations"] = [old, {**new, **change}]
                self.assertFalse(any(e["kind"] == "runtime_regression" for e in runtime_milestones(package)))
            job = path.parent / "resolver/run-0"
            alternate = job.with_name("run-1")
            job.rename(alternate)
            receipt = json.loads(path.read_bytes())
            receipt["results"][0]["job"] = "resolver/run-1"
            path.write_text(json.dumps(receipt))
            misplaced, = execution_observations(path, root, generation)
            self.assertNotIn("warm_import", misplaced)
            receipt["results"][0]["job"] = "resolver/run-0"
            path.write_text(json.dumps(receipt))
            alternate.rename(job)
            restored, = execution_observations(path, root, generation)
            self.assertTrue(restored["warm_import"]["logs_verified"])
            stamps = execution_receipt_stamps(root, include_sources=True)
            (path.parent / "resolver/run-0/warm-import-1.log").write_text("changed")
            self.assertNotEqual(stamps, execution_receipt_stamps(root, include_sources=True))
            changed, = execution_observations(path, root, generation)
            self.assertNotIn("warm_import", changed)
            self.assertNotIn("execution_key", changed)
            self.assertEqual(changed["phases"]["load"]["status"], "verified")
            package["runtime_observations"] = [old, changed]
            self.assertFalse(any(e["kind"] == "runtime_regression" for e in runtime_milestones(package)))
            revised = root / "revised.gz"
            revised.write_bytes(gzip.compress((json.dumps(package) + "\n").encode()))
            current = root / "snapshots" / retain(revised, root, snapshot.name)
            shard = Path("package-feeds/123.json")
            for feed in (json.loads((current / "observations.json").read_bytes()),
                         json.loads((current / shard).read_bytes())[request["uuid"]]["observations"]):
                self.assertFalse(any(e["kind"] == "runtime_regression" for e in feed))
                self.assertEqual(2, sum(e["kind"] == "runtime_observation" for e in feed))
            self.assertEqual(local, json.loads((snapshot / shard).read_bytes())[request["uuid"]]["observations"])
