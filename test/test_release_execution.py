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
from runtime_projection import execution_key, execution_plan, main as execution_main, observations, run_execution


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
                run.assert_called_with(root.resolve(), active, [{"version": "1.0.0"}], wait_for_slot=True)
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

            def verify(_, work, *_args):
                with (campaign.parent / "census.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (work / "receipt.json").write_text("{}")
                self.assertEqual(execution_receipt_stamps(root), [])
                return {"completed": {"verified": 1}}

            with (patch("runtime_projection.registry_snapshot", return_value={GENERAL: {"sha256": "pin"}}),
                  patch("census_capsule.current_registry"),
                  patch("build_census.julia_count", return_value=0),
                  patch("shutil.disk_usage") as disk,
                  patch("census_capsule.run", side_effect=verify) as run):
                disk.return_value.free = 100_000_000_000
                self.assertEqual(run_execution(root, generation, []), 0)
                latest.write_text(json.dumps({"registry_generation": generation, "pending": 1}))
                self.assertEqual(run_execution(root, generation, []), 0)
                run.assert_not_called()
                latest.write_text(json.dumps({"registry_generation": generation, "pending": 0}))
                self.assertEqual(run_execution(root, generation, []), 0)
                run.assert_called_once()
                self.assertEqual(len(execution_receipt_stamps(root)), 1)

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
            record = {"scope": "bounded_general_pilot", "fence": "loopback_denied_source_read_only_sibling_denied",
                      "registry_archive": registry, "registry_sha256": digest, "julia": "1.13.5",
                      "julia_revision": "e" * 40, "platform": "arm64", "profile_sha256": "f" * 64,
                      "observed_at": "2026-12-13T10:00:00+00:00",
                      "results": [{"request": request, "status": "verified",
                                   "phases": {"load": {"status": "verified", "manifest_after": "d" * 64}},
                                   "warm_import": {"status": "verified", "manifest_sha256": "d" * 64},
                                   "execution_key": "c" * 64}]}
            path = root / "build-census/offline-general/execution" / generation / "capsules-fixture/receipt.json"
            path.parent.mkdir(parents=True)
            partial = path.with_suffix(".partial")
            partial.write_text(json.dumps(record))
            self.assertEqual(execution_receipt_stamps(root), [])
            partial.replace(path)
            first = execution_receipt_stamps(root)
            revised = path.read_text().replace("c" * 64, "9" * 64)
            stamp = path.stat()
            path.write_text(revised)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertNotEqual(first, execution_receipt_stamps(root))
            projected = observations(root, generation)[request["uuid"]]
            self.assertEqual(len(projected), 1)
            self.assertEqual(projected[0]["execution_key"], "9" * 64)
            self.assertEqual(projected[0]["receipt_sha256"], execution_receipt_stamps(root)[0][1])
            self.assertTrue(projected[0]["environment_current"])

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
