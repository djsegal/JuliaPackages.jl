from hashlib import sha256
import fcntl
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from advisory_feed import prepare
from build_census import GENERAL
from refresh_catalog import execution_receipt_stamps
from runtime_projection import WARM_FLAGS, execution_key, execution_plan, main as execution_main, observations, run_execution


class ReleaseExecutionTest(unittest.TestCase):
    def test_strata_and_highest_impact_changed_dependency(self):
        def row(index, name, **fields):
            return {"uuid": str(index), "registry_uuid": GENERAL, "name": name, "version": "2.0.0",
                    "tree": f"{index:040x}", **fields}

        current = [row(1, "Pure"), row(2, "UsesPure", dependencies=True), row(3, "Binary_jll"),
                   row(4, "Subpackage", subdir="Subpackage"), row(5, "AlsoUsesPure", dependencies=True)]
        previous = [{**entry, "tree": "a" * 40} for entry in current]
        jobs = execution_plan(current, previous, [("2", "1"), ("5", "1"), ("4", "3")],
                              lambda uuid: (int(uuid),))
        self.assertEqual([job.get("stratum") for job in jobs[:4]],
                         ["without_dependencies", "with_dependencies", "jll", "monorepo"])
        self.assertEqual([job["uuid"] for job in jobs[4:]], ["2", "5"])
        for job in jobs[4:]:
            self.assertEqual(job["dependency_pins"], [{key: current[0][key] for key in ("name", "uuid", "version", "tree")}])
        self.assertTrue(all(job["upstream_test"] and job["measure_warm_import"] for job in jobs))
        self.assertEqual(len(execution_plan(current, current, [("2", "1")], lambda _: (0,))), 4)

    def test_separate_execution_identity_for_all_invalidation_inputs(self):
        target = {"uuid": "root", "registry_uuid": GENERAL, "version": "1.0.0", "tree": "a" * 40}
        key = execution_key(target, "manifest", "julia", "method")
        for changed in [
            ({**target, "tree": "b" * 40}, "manifest", "julia", "method"),
            (target, "new manifest", "julia", "method"),
            (target, "manifest", "new julia", "method"),
            (target, "manifest", "julia", "new method"),
            ({**target, "dependency_pins": [{"tree": "c" * 40}]}, "manifest", "julia", "method"),
        ]:
            with self.subTest(changed=changed):
                self.assertNotEqual(key, execution_key(*changed))

    def test_scheduler_uses_active_and_preceding_ready_generations_and_runs_again(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            active, previous, unready, newer = (letter * 64 for letter in "abcd")
            feed = root / "maintenance/general-feed.json"
            feed.parent.mkdir()
            feed.write_text(json.dumps({"active": active, "desired_generation": unready}))
            for generation, timestamp in ((active, 3), (previous, 2), (unready, 1), (newer, 4)):
                folder = root / "registry-current" / generation
                folder.mkdir(parents=True)
                if generation != unready:
                    ready = folder / "ready"
                    ready.touch()
                    os.utime(ready, (timestamp, timestamp))

            def targets(directory):
                return ([directory.name], [])

            with (patch.object(sys, "argv", ["runtime_projection.py", str(root), "--scheduled"]),
                  patch("runtime_projection.registry_execution_input", side_effect=targets),
                  patch("runtime_projection.execution_plan", return_value=[{"version": "1.0.0"}]) as plan,
                  patch("runtime_projection.run_execution", return_value=0) as run,
                  patch("shutil.disk_usage") as disk):
                disk.return_value.free = 100_000_000_000
                for _ in range(2):
                    with self.assertRaises(SystemExit) as result:
                        execution_main()
                    self.assertEqual(result.exception.code, 0)
                self.assertEqual(run.call_count, 2)
                run.assert_called_with(root.resolve(), active, [{"version": "1.0.0"}], previous=previous, scheduled=True,
                                       maintenance_window=False)
                self.assertEqual(plan.call_args.args[:3], ([active], [previous], []))

                disk.return_value.free = 1
                with self.assertRaises(SystemExit) as result:
                    execution_main()
                self.assertEqual(result.exception.code, 75)
                self.assertEqual(run.call_count, 2)

    def test_execution_yields_and_releases_the_common_lock_before_verifying(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            campaign = root / "build-census/campaign-1377zzzs"
            campaign.mkdir(parents=True)
            (campaign / "enabled").touch()
            latest = campaign / "latest.json"
            generation = "generation"

            def verify(_, work, *_args, execution_selection):
                with (campaign.parent / "census.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (work / "receipt.json").write_text("{}")
                self.assertNotIn(str(work / "receipt.json"), dict(execution_receipt_stamps(root)))
                return {"completed": {"verified": 1}}

            with (patch("runtime_projection.registry_snapshot", return_value={GENERAL: {"sha256": "pin"}}),
                  patch("census_capsule.current_registry"),
                  patch("build_census.julia_count", return_value=0),
                  patch("shutil.disk_usage") as disk,
                  patch("census_capsule.run_capsule", side_effect=verify) as run):
                disk.return_value.free = 100_000_000_000
                self.assertEqual(run_execution(root, generation, []), 0)
                latest.write_text(json.dumps({"registry_generation": generation, "pending": 1}))
                self.assertEqual(run_execution(root, generation, []), 0)
                run.assert_not_called()
                with (campaign.parent / "campaign.lock").open("a") as owner:
                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(run_execution(root, generation, [], maintenance_window=True), 0)
                    run.assert_not_called()
                with patch("builtins.print") as log:
                    self.assertEqual(run_execution(root, generation, [], previous="b" * 64,
                                                   scheduled=True, maintenance_window=True), 0)
                published = json.loads(log.call_args.args[0])
                self.assertEqual(published["state"], "execution_published")
                self.assertTrue(published["scheduled"])
                self.assertEqual(published["previous_generation"], "b" * 64)
                self.assertEqual(published["current_generation"], generation)
                receipt = Path(published["path"]) / "receipt.json"
                self.assertEqual(receipt.read_bytes(), b"{}")
                self.assertEqual(published["receipt_sha256"], sha256(receipt.read_bytes()).hexdigest())
                run.assert_called_once()
                self.assertEqual(len(execution_receipt_stamps(root)), 1)
                run.reset_mock()
                latest.write_text(json.dumps({"registry_generation": generation, "pending": 0}))
                self.assertEqual(run_execution(root, generation, []), 0)
                run.assert_called_once()
                self.assertEqual(len(execution_receipt_stamps(root)), 2)

    def test_recover_scheduled_selection_after_publish_log_loss(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        import gzip
        from catalog_snapshots import retain
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            generation = "a" * 64
            previous = "b" * 64
            ready = root / "registry-current" / generation / "ready"
            ready.parent.mkdir(parents=True)
            ready.touch()
            archive = root / "raw/registries/fixture"
            archive.parent.mkdir(parents=True)
            archive.write_bytes(b"fixture")
            digest = sha256(archive.read_bytes()).hexdigest()
            registry = {"uuid": GENERAL, "name": "General", "archive": archive.name, "sha256": digest}
            uuid = "12345678-1234-1234-1234-123456789012"
            request = {"registry_uuid": GENERAL, "uuid": uuid, "name": "Fixture",
                       "version": "1.0", "tree": "c" * 40}
            (root / "build-census").mkdir()
            (root / "bin").mkdir()
            (root / "bin/julia").touch()

            def resolve(_, group):
                (group[0][0] / "resolved.txt").write_text("0.1")
                return {"status": "verified"}

            def runtime(job, target, phases, report):
                report.update(status="verified", resolved_manifest_sha256="d" * 64,
                              phases={"load": {"status": "verified", "manifest_after": "d" * 64}})

            with (patch("runtime_projection.registry_snapshot", return_value={GENERAL: registry}),
                  patch("census_capsule.current_registry", return_value=registry),
                  patch("census_campaign.campaign_pending", return_value=False),
                  patch("build_census.julia_count", return_value=0),
                  patch("shutil.disk_usage") as disk, patch("census_capsule.verify_policy"),
                  patch("census_capsule.CapsuleRun") as worker,
                  patch("builtins.print", side_effect=[None, BrokenPipeError])):
                disk.return_value.free = 100_000_000_000
                runner = worker.return_value
                runner.coverage = runner.packed = False
                runner.sealed = runner.julia = root
                runner.profile = archive
                runner.resolve.side_effect = resolve
                runner.runtime.side_effect = runtime
                runner.download_seconds = runner.receipt_seconds = runner.downloaded = 0
                with self.assertRaises(BrokenPipeError):
                    run_execution(root, generation, [request], previous=previous, scheduled=True)
            (path, checksum), = execution_receipt_stamps(root)
            record = json.loads(Path(path).read_bytes())
            expected = {"scheduled": True, "current_generation": generation, "previous_generation": previous}
            self.assertEqual(expected, record["execution_selection"])
            entry, = observations(root, generation)[uuid]
            package = {"uuid": uuid, "name": "Fixture", "latest_version": "1.0",
                       "repository": "https://example.invalid/Fixture.jl", "registrations": [
                {"registry": registry, "versions": {"1.0": {"git-tree-sha1": request["tree"]}}}
            ], "runtime_observations": [entry]}
            source = root / "catalog.jsonl.gz"
            source.write_bytes(gzip.compress((json.dumps(package) + "\n").encode()))
            snapshot = root / "snapshots" / retain(source, root, registry_generation=ready.parent)
            event, = json.loads((snapshot / "observations.json").read_bytes())
            local = json.loads((snapshot / "package-feeds/123.json").read_bytes())
            self.assertEqual(local[uuid]["observations"], [event])
            self.assertEqual(event["receipt_sha256"], checksum)
            self.assertEqual(event["execution_selection"], expected)
            for change in ({"current_generation": previous}, {"scheduled": "false"},
                           {"previous_generation": "unknown"}, {"previous_generation": generation}):
                record["execution_selection"] = {**expected, **change}
                Path(path).write_text(json.dumps(record))
                self.assertFalse(observations(root, generation).get(uuid))

    def test_sealed_receipt_bytes_trigger_publication_and_project_execution(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            generation = "a" * 64
            registry_dir = root / "registry-current" / generation
            registry_dir.mkdir(parents=True)
            (registry_dir / "ready").touch()
            archive = root / "raw/registries/General.tar.gz"
            archive.parent.mkdir(parents=True)
            archive.write_bytes(b"fixture registry")
            digest = sha256(archive.read_bytes()).hexdigest()
            registry = {"uuid": GENERAL, "name": "General", "archive": archive.name, "sha256": digest}
            request = {"registry_uuid": GENERAL, "uuid": "package", "name": "Fixture", "version": "1.0.0", "tree": "b" * 40}
            test_phase = {"status": "verified", "manifest_before": "1" * 64,
                          "manifest_after": "1" * 64, "output_sha256": "2" * 64}
            test_project = {"path": "test/Project.toml", "sha256": "3" * 64,
                            "resolved_project_sha256": "4" * 64}
            raw = b"require_ns=10\nhardware=cpu\nplatform=arm64\n"
            manifest = sha256(b"load manifest").hexdigest()
            sample = {"status": "verified", "require_ns": 10, "process_wall_s": 0.1,
                      "hardware": "cpu", "platform": "arm64", "output_sha256": sha256(raw).hexdigest()}
            timing = {"status": "verified", "manifest_sha256": manifest, "cache_flags": WARM_FLAGS,
                      "measurement_method_sha256": "6" * 64, "samples": [sample] * 3}
            key = execution_key(request, manifest, ["e" * 40, "7" * 64, "arm64", "cpu"], "6" * 64)
            record = {"julia_launcher_sha256": "7" * 64, "scope": "bounded_general_pilot", "fence": "loopback_denied_source_read_only_sibling_denied",
                      "registry_archive": registry, "registry_sha256": digest, "julia": "1.13.5",
                      "julia_revision": "e" * 40, "platform": "arm64", "profile_sha256": "f" * 64,
                      "observed_at": "2026-12-13T10:00:00+00:00",
                      "results": [{"request": request, "status": "verified",
                                   "phases": {"load": {"status": "verified", "manifest_after": manifest}},
                                   "warm_import": timing,
                                   "upstream_test": {"request": request, "status": "verified",
                                                     "test_entry": {"path": "test/runtests.jl", "sha256": "5" * 64},
                                                     "test_project": test_project, "phases": {"test": test_phase}},
                                   "execution_key": key}]}
            path = root / "build-census/offline-general/execution" / generation / "capsules-fixture/receipt.json"
            path.parent.mkdir(parents=True)
            load_job = path.parent / "resolver/run-0"
            load_job.mkdir(parents=True)
            record["results"][0]["job"] = "resolver/run-0"
            (load_job / "Manifest.toml").write_bytes(b"load manifest")
            for index in range(1, 4):
                (load_job / f"warm-import-{index}.log").write_bytes(raw)
            job = path.parent / "test-resolver-0/job"
            job.mkdir(parents=True)
            record["results"][0]["upstream_test"]["job"] = "test-resolver-0/job"
            (job / "Manifest.toml").write_bytes(b"manifest")
            (job / "test.log").write_bytes(b"passed")
            test_phase.update(manifest_before=sha256(b"manifest").hexdigest(),
                              manifest_after=sha256(b"manifest").hexdigest(),
                              output_sha256=sha256(b"passed").hexdigest())
            partial = path.with_suffix(".partial")
            partial.write_text(json.dumps(record))
            self.assertEqual(execution_receipt_stamps(root), [])
            partial.replace(path)
            first = execution_receipt_stamps(root)
            valid, = observations(root, generation)[request["uuid"]]
            self.assertEqual(key, valid["execution_key"])
            self.assertEqual(timing["samples"], valid["warm_import"]["samples"])
            self.assertNotIn("source_closure_limit", valid)
            blocked = {"request": request, "status": "unsupported", "phases": {},
                       "reason_code": "source_closure_limit", "reason": "private path"}
            for count, limit, expected in [(85, 64, True), (64, 64, False), ("85", 64, False),
                                           (85, True, False), (85, 0, False)]:
                closure = {"publisher_sources": count, "source_limit": limit}
                path.write_text(json.dumps({**record, "results": [{**blocked, "closure": closure}]}))
                row, = observations(root, generation)[request["uuid"]]
                self.assertEqual(row.get("source_closure_limit"), closure if expected else None)
                self.assertNotIn("private path", json.dumps(row))
            path.write_text(json.dumps(record))
            revised = path.read_text().replace(key, "9" * 64)
            stamp = path.stat()
            path.write_text(revised)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertNotEqual(first, execution_receipt_stamps(root))
            projected = observations(root, generation)[request["uuid"]]
            self.assertEqual(len(projected), 1)
            self.assertNotIn("execution_key", projected[0])
            self.assertNotIn("warm_import", projected[0])
            self.assertEqual(projected[0]["receipt_sha256"], execution_receipt_stamps(root)[0][1])
            self.assertTrue(projected[0]["environment_current"])
            self.assertEqual(projected[0]["publisher_execution"]["test_project"], test_project)
            self.assertEqual(projected[0]["publisher_execution"]["manifest_sha256"], test_phase["manifest_after"])
            self.assertEqual(projected[0]["phases"]["test"], test_phase)
            for samples in ([], [sample, sample, {**sample, "hardware": "other"}],
                            [sample, sample, {**sample, "process_wall_s": None}]):
                with self.subTest(samples=samples):
                    timing["samples"] = samples
                    path.write_text(json.dumps(record))
                    entry, = observations(root, generation)[request["uuid"]]
                    self.assertNotIn("warm_import", entry)
                    self.assertIn("publisher_execution", entry)

            tested = record["results"][0]["upstream_test"]
            tested["status"] = "upstream_test_failed"
            path.write_text(json.dumps(record))
            mismatched, = observations(root, generation)[request["uuid"]]
            self.assertNotIn("publisher_execution", mismatched)
            test_phase["status"] = "worker_exit"
            path.write_text(json.dumps(record))
            failed, = observations(root, generation)[request["uuid"]]
            self.assertEqual(failed["publisher_execution"]["status"], "upstream_test_failed")
            stamp = execution_receipt_stamps(root, include_sources=True)
            (job / "test.log").write_bytes(b"edited")
            self.assertNotEqual(stamp, execution_receipt_stamps(root, include_sources=True))
            changed, = observations(root, generation)[request["uuid"]]
            self.assertEqual(changed["publisher_execution"]["status"], "unverified")
            self.assertNotIn("test", changed["phases"])
            self.assertEqual(changed["runtime_status"], "verified")

    def test_execution_projection_does_not_attribute_foreign_publisher_test_status(self):
        from runtime_projection import execution_observations

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            generation = "a" * 64
            registry_dir = root / "registry-current" / generation
            registry_dir.mkdir(parents=True)
            (registry_dir / "ready").touch()
            archive = root / "raw/registries/General.tar.gz"
            archive.parent.mkdir(parents=True)
            archive.write_bytes(b"fixture registry")
            digest = sha256(archive.read_bytes()).hexdigest()
            registry = {"uuid": GENERAL, "name": "General", "archive": archive.name, "sha256": digest}
            path = root / "execution" / generation / "capsule/receipt.json"
            path.parent.mkdir(parents=True)
            request = {"registry_uuid": GENERAL, "uuid": "package", "name": "Fixture",
                       "version": "1.0.0", "tree": "b" * 40}
            unsupported = {"status": "unsupported_test_environment", "reason": "publisher_test_manifest"}
            foreign = {"request": {**request, "tree": "c" * 40}, "status": "verified",
                       "test_entry": {"path": "test/runtests.jl", "sha256": "d" * 64}}
            exact = {**foreign, "request": request}
            phase = {"status": "verified", "manifest_before": "1" * 64,
                     "manifest_after": "1" * 64, "output_sha256": "2" * 64}
            legacy = {key: value for key, value in phase.items() if key != "output_sha256"}
            base = {"scope": "bounded_general_pilot", "fence": "loopback_denied_source_read_only_sibling_denied",
                    "registry_archive": registry, "registry_sha256": digest, "julia": "1.13.5",
                    "julia_revision": "e" * 40, "platform": "arm64", "profile_sha256": "f" * 64,
                    "observed_at": "2026-12-13T10:00:00+00:00"}
            for tested, expected in ((foreign, None), ({"status": "verified"}, None),
                                     (unsupported, unsupported),
                                     (exact, None),
                                     ({**exact, "phases": {"test": legacy}},
                                      {"status": "unverified", "reason": "test_output_checksum_missing"}),
                                     ({"request": request, "status": "verified"}, None),
                                     ({**exact, "phases": {"test": {**phase, "status": "worker_exit"}}}, None),
                                     ({**exact, "phases": {"test": {**phase, "manifest_before": "3" * 64}}}, None),
                                     ({**exact, "phases": {"test": {**phase, "output_sha256": ""}}}, None),
                                     ({**exact, "phases": {"test": phase}, "test_entry": {}}, None),
                                     ({"request": request, "status": "resolve_failed"}, {"status": "resolve_failed"})):
                with self.subTest(tested=tested):
                    row = {"request": request, "status": "verified", "phases": {}, "upstream_test": tested}
                    path.write_text(json.dumps({**base, "results": [row]}))
                    entry, = execution_observations(path, root, generation)
                    self.assertEqual("verified", entry["runtime_status"])
                    self.assertEqual(expected, entry.get("publisher_execution"))
                    self.assertNotIn("test", entry["phases"])

    def test_namesake_records_require_review_and_do_not_create_matches(self):
        def registration(identity):
            return {"uuid": identity, "registrations": [{"name": "Namesake", "registry": {"uuid": GENERAL},
                    "versions": {"1.0.0": {"git-tree-sha1": "a" * 40}}}]}

        advisory = {"id": "JLSEC-2026-1", "affected": [{"package": {
            "ecosystem": "Julia", "name": "Namesake", "purl": "pkg:julia/Namesake"
        }, "versions": ["1.0.0"]}]}
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            census = folder / "registry.jsonl"
            census.write_text("\n".join(json.dumps(registration(uuid)) for uuid in ("candidate-a", "candidate-b")))
            query = folder / "query.tsv"
            with patch("advisory_feed.records", return_value=[(advisory, "https://example.test/record")]):
                rows, relationships, counts = prepare(folder / "unused", "b" * 40, census, query)
            self.assertEqual(set(rows), {"candidate-a", "candidate-b"})
            self.assertEqual(counts["identity_review_candidates"], 2)
            self.assertEqual(relationships, [])
            self.assertEqual(query.read_text(), "")
            for row in rows.values():
                self.assertEqual(row["releases"]["1.0.0"]["advisory_ids"], [])
                self.assertIn("JLSEC-2026-1", row["identity_review"])
