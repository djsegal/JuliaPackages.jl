from concurrent.futures import ThreadPoolExecutor
import fcntl
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import patch

from build_census import AllocationError
from census_capsule import (BuildPaused, CapsuleRun, HEAVY_RESOLVER_TIMEOUT, JuliaSlotBusy, MAX_SOURCE_CLOSURE,
                            SOURCE_BUDGET, STOP_AT, checked_scratch, digest, managed_phase,
                            resolver_timeout_cause, scratch_directory, scratch_lock, write_table)


class CensusCapsuleTest(TestCase):
    def test_full_registry_uses_only_unique_version_authority(self):
        from census_capsule import CURRENT_FULL_REGISTRY_SCOPE, RegistryOverlap, spec

        runner = CapsuleRun.__new__(CapsuleRun)
        runner.full_registry = True
        runner.production = {"scope": CURRENT_FULL_REGISTRY_SCOPE}
        runner.shipped = Path(".")
        runner.packed = False
        first, second = Path("first"), Path("second")
        runner.registries = {first: "a" * 64, second: "b" * 64}
        tree = "a" * 40
        entry = {"uuid": "id", "name": "A", "version": "1.0.0+1", "git-tree-sha1": tree}
        tables = {}
        for registry, version in [(first, "1.0.0+1"), (second, "1.0.0+2")]:
            tables[registry, "Registry.toml"] = {"packages": {"id": {"path": "A"}}}
            tables[registry, "A/Package.toml"] = {"name": "A", "uuid": "id"}
            tables[registry, "A/Versions.toml"] = {version: {"git-tree-sha1": tree}}
        runner.registry_table = lambda reg, path: tables[reg, path]
        with self.assertRaises(RegistryOverlap):
            runner.index_origins(False)
        with patch("census_capsule.manifest_entries", return_value=[entry]):
            for order in (runner.registries, dict(reversed(runner.registries.items()))):
                runner.registries = order
                runner.index_origins(True)
                self.assertNotIn("id", runner.origins)
                self.assertEqual(runner.prove_manifest(None, spec(entry))[2][0]["registry"], "first")
                other = dict(entry, version="1.0.0+2")
                self.assertEqual(runner.source_origin(other), (second, "A"))
                self.assertEqual(runner.source_origin(entry), (first, "A"))
            runner.full_registry = False
            with self.assertRaises(RegistryOverlap):
                runner.prove_manifest(None, spec(entry))
            runner.full_registry = True
            runner.production = {"scope": "other"}
            with self.assertRaises(RegistryOverlap):
                runner.prove_manifest(None, spec(entry))
            runner.production = {"scope": CURRENT_FULL_REGISTRY_SCOPE}
            for key, release in [("1.0.0+1", {"git-tree-sha1": tree}),
                                 ("1.0.0+1", {"git-tree-sha1": "b" * 40, "yanked": True}),
                                 ("v1.0.0+1", {"git-tree-sha1": tree}),
                                 ("1.0.0+01", {"git-tree-sha1": tree})]:
                tables[second, "A/Versions.toml"] = {key: release}
                with self.assertRaises(RegistryOverlap):
                    runner.prove_manifest(None, spec(entry))
            tables[second, "A/Versions.toml"] = {}
            for release in [{"git-tree-sha1": "b" * 40}, {"git-tree-sha1": tree, "yanked": True}]:
                tables[first, "A/Versions.toml"]["1.0.0+1"] = release
                with self.assertRaisesRegex(ValueError, "non-yanked"):
                    runner.prove_manifest(None, spec(entry))
            tables[first, "A/Package.toml"]["uuid"] = "other"
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                runner.prove_manifest(None, spec(entry))

    def test_exact_archive_then_mirror_before_network_for_sources_only(self):
        from census_capsule import Unsupported

        with TemporaryDirectory() as work:
            runner = CapsuleRun.__new__(CapsuleRun)
            runner.root = runner.archive_dir = Path(work)
            runner.archive_caches = []
            runner.archive_limit = 10
            runner.allow_fetch = True
            tree = "a" * 40
            cached = runner.root / f"{tree}.tar.gz"
            with patch.object(runner, "mirror_source") as mirror:
                cached.write_bytes(b"cache")
                with patch("census_capsule.archive_tree", return_value=tree):
                    self.assertEqual(runner.archive(tree, "url", source_uuid="uuid")[0], cached)
                mirror.assert_not_called()
                cached.unlink()
                self.assertIs(runner.archive(tree, "url", source_uuid="uuid"), mirror.return_value)
                runner.allow_fetch = False
                with self.assertRaises(Unsupported):
                    runner.archive(tree, "url", "b" * 64, source_uuid="uuid")
                mirror.assert_called_once_with("uuid", tree, None)

    def test_prior_archives_require_regular_files_and_matching_bytes_and_tree(self):
        import gzip
        from hashlib import sha256
        from census_capsule import Unsupported
        from recover_release_trees import archive_tree

        with TemporaryDirectory() as work:
            runner = CapsuleRun.__new__(CapsuleRun)
            runner.root = runner.archive_dir = Path(work)
            runner.archive_limit = 1024
            runner.allow_fetch = False
            data = gzip.compress(bytes(10240))
            tree = archive_tree(data)
            checksum = sha256(data).hexdigest()
            runner.archive_caches = [runner.root / name for name in ("bad", "linked", "good")]
            for cache in runner.archive_caches:
                cache.mkdir()
            bad, linked, good = [cache / f"{tree}.tar.gz" for cache in runner.archive_caches]
            bad.write_bytes(b"corrupt")
            original = runner.root / "other"
            original.write_bytes(data)
            linked.symlink_to(original)
            with self.assertRaises(Unsupported):
                runner.archive(tree, "url", checksum)
            good.write_bytes(data)
            with self.assertRaises(Unsupported):
                runner.archive(tree, "url", "0" * 64)
            with patch("census_capsule.archive_tree", return_value="a" * 40):
                with self.assertRaises(Unsupported):
                    runner.archive(tree, "url", checksum)
            self.assertEqual(runner.archive(tree, "url", checksum), (good, checksum, "verified_local_archive"))
            self.assertEqual(runner.archive(tree, "url")[0], good)

    def test_local_export_fails_closed_and_does_not_repeat_missing_tree(self):
        from hashlib import sha256
        from census_capsule import Unsupported

        with TemporaryDirectory() as work:
            runner = CapsuleRun.__new__(CapsuleRun)
            runner.root = runner.archive_dir = runner.sealed = Path(work)
            runner.archive_caches = []
            runner.archive_limit = 10
            runner.allow_fetch = runner.packed = False
            runner.origins = {"uuid": (runner.root, ".")}
            origin = "https://github.com/example/Example.jl"
            (runner.root / "Package.toml").write_text(f'repo = "{origin}.git"')
            (runner.root / "repos" / (sha256(origin.encode()).hexdigest() + ".git")).mkdir(parents=True)
            tree = "a" * 40
            with patch("census_capsule.run_guarded", return_value="worker_exit") as export:
                for _ in range(2):
                    with self.assertRaises(Unsupported) as failure:
                        runner.archive(tree, "url", source_uuid="uuid")
                    self.assertEqual(failure.exception.details["reason_code"], "archive_fetch_disabled")
                export.assert_called_once()
                self.assertEqual(export.call_args.kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
            target = runner.root / f"{tree}.mirror.tar.gz"
            target.write_bytes(b"wrong")
            with patch("census_capsule.archive_tree", return_value="b" * 40):
                self.assertIsNone(runner.mirror_source("uuid", tree))
            target.write_bytes(b"x" * 11)
            with patch("census_capsule.archive_tree") as verify:
                self.assertIsNone(runner.mirror_source("uuid", tree))
                verify.assert_not_called()

    def test_expansion_limit_is_distinct_from_failed_proof(self):
        with TemporaryDirectory() as work:
            runner = CapsuleRun.__new__(CapsuleRun)
            runner.download_seconds = 0
            job = Path(work)
            (job / "Manifest.toml").touch()
            for reason in ("uncompressed_size_limit", "archive proof mismatch"):
                report = {"phases": {}}
                with patch.object(runner, "stage", side_effect=ValueError(reason)):
                    runner.runtime(job, None, [], report)
                if reason == "uncompressed_size_limit":
                    self.assertEqual(report["status"], "unsupported")
                    self.assertEqual(report["reason_code"], "archive_uncompressed_size_limit")
                else:
                    self.assertEqual(report["status"], "source_or_manifest_proof_failed")

    def test_staged_file_collision_is_a_coverage_gap_without_leaking_scratch_paths(self):
        from census_capsule import Unsupported

        def collision(archive, staging, *args, **kwargs):
            raise FileExistsError(17, "File exists", str(staging / "README.md"))

        with TemporaryDirectory() as work:
            runner = CapsuleRun.__new__(CapsuleRun)
            runner.root = runner.archive_dir = runner.sealed = Path(work)
            runner.optimized = False
            with (patch("census_capsule.shutil.disk_usage", return_value=SimpleNamespace(free=100_000_000_000)),
                  patch("census_capsule.stage_archive", side_effect=collision) as stage):
                with self.assertRaises(Unsupported) as error:
                    runner.stage_input(None, None, "a" * 40)
                self.assertEqual(error.exception.details, {"reason_code": "filesystem_path_collision",
                                                           "blocked_tree": "a" * 40})
                self.assertNotIn(work, str(error.exception))
                stage.side_effect = FileExistsError(17, "File exists", str(Path(work) / "outside"))
                with self.assertRaises(FileExistsError):
                    runner.stage_input(None, None, "a" * 40)

    def test_pinned_bzip2_artifact_preserves_wire_digest_tree_and_size_limits(self):
        import bz2
        self.check_artifact_codec(bz2.compress, "bz2", "invalid_bzip2_archive")

    def test_pinned_xz_artifact(self):
        import lzma
        from recover_release_trees import archive_payload

        self.check_artifact_codec(lzma.compress, "xz", "invalid_xz_archive")
        packed = lzma.compress(b"contents")
        for bad in (packed + packed, packed + b"trailing", packed[:-1] + b"!"):
            with self.assertRaisesRegex(ValueError, "invalid_xz_archive"):
                archive_payload(bad, artifact_codecs=True)
        with patch("recover_release_trees.XZ_MEMORY_LIMIT", 1024):
            with self.assertRaisesRegex(ValueError, "invalid_xz_archive"):
                archive_payload(packed, artifact_codecs=True)

    def check_artifact_codec(self, compress, suffix, invalid):
        from hashlib import sha256
        import io
        import tarfile
        from recover_release_trees import archive_payload, tar_tree

        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as archive:
            item = tarfile.TarInfo("lib/example")
            item.size = 4
            archive.addfile(item, io.BytesIO(b"data"))
        payload = raw.getvalue()
        packed = compress(payload)
        with self.assertRaises(OSError):
            archive_payload(packed)
        with self.assertRaisesRegex(ValueError, invalid):
            archive_payload(packed[:-8], artifact_codecs=True)
        checksum = sha256(packed).hexdigest()
        tree = tar_tree(payload)
        url = f"https://github.com/example/example/releases/download/v1/example.tar.{suffix}"
        with TemporaryDirectory() as work:
            runner = CapsuleRun.__new__(CapsuleRun)
            runner.root = Path(work)
            runner.archive_dir = runner.root / "acquired"
            runner.sealed = runner.root / "sealed"
            runner.archive_dir.mkdir()
            runner.sealed.mkdir()
            runner.archive_caches = []
            runner.archive_limit = len(packed)
            runner.downloaded = runner.download_seconds = 0
            runner.optimized = runner.coverage = runner.allow_fetch = True
            runner.artifact_receipts = {}
            runner.opener = SimpleNamespace(open=lambda *args, **kwargs: io.BytesIO(packed))
            with patch("census_capsule.shutil.disk_usage", return_value=SimpleNamespace(free=100_000_000_000)):
                with self.assertRaisesRegex(ValueError, "archive proof mismatch"):
                    runner.artifact(tree, "0" * 64, url)
                with self.assertRaisesRegex(ValueError, "archive proof mismatch"):
                    runner.artifact("0" * 40, checksum, url)
                with patch("recover_release_trees.TREE_LIMIT", len(payload) - 1):
                    with self.assertRaisesRegex(ValueError, "uncompressed_size_limit"):
                        runner.artifact(tree, checksum, url)
                proof = runner.artifact(tree, checksum, url)
                self.assertEqual(proof["sha256"], checksum)
                self.assertEqual((runner.sealed / "artifacts" / tree / "lib/example").read_bytes(), b"data")
                runner.allow_fetch = False
                path, actual, source = runner.archive(tree, url, checksum)
                self.assertEqual(path.name, f"{tree}.tar.{suffix}")
                self.assertEqual((path.read_bytes(), actual, source), (packed, checksum, "verified_local_archive"))

    def test_publisher_worker_uses_pkg_test_warning_flags_and_working_directory(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            job = root / "job"
            source = root / "source"
            job.mkdir()
            (job / "depot").mkdir()
            (source / "test").mkdir(parents=True)
            manifest = job / "Manifest.toml"
            manifest.write_text("[deps]\n")
            table = write_table(job / "packages.tsv", [("Fixture", "uuid", "tree", str(source))])
            runner = SimpleNamespace(
                managed=False, prefix=lambda _: ["fence"], julia=root, runner=root / "capsule.jl",
                registries={}, coverage=False, sealed=source, shipped=root, root=root,
                job_over_quota=lambda _: False, check_registries=lambda: None,
            )
            with (patch("census_capsule.julia_count", return_value=0),
                  patch("census_capsule.run_guarded", return_value="verified") as worker):
                result = CapsuleRun.phase(runner, job, "test", table)
            command = worker.call_args.args[0]
            self.assertIn("--depwarn=yes", command)
            self.assertIn("--warn-overwrite=yes", command)
            self.assertEqual(worker.call_args.kwargs["cwd"], source / "test")
            self.assertEqual(result["manifest_after"], digest(manifest))
            self.assertEqual(result["output_sha256"], digest(job / "test.log"))

    def test_scratch_cleanup_holds_the_slot_until_cleanup(self):
        with TemporaryDirectory() as temporary, ThreadPoolExecutor(max_workers=1) as pool:
            scratch = Path(temporary)
            entered = Event()
            release = Event()
            exiting = Event()

            def shard():
                with scratch_directory(scratch) as local:
                    (local / 'depot').mkdir()
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError('Fixture never released scratch')
                    exiting.set()

            worker = pool.submit(shard)
            self.assertTrue(entered.wait(5))
            with scratch_lock(scratch):
                release.set()
                self.assertTrue(exiting.wait(5))
                self.assertEqual(len(list(scratch.glob('shard-*/depot'))), 1)
            worker.result(timeout=5)
            self.assertFalse(list(scratch.glob('shard-*')))

    def test_measurement_failure_defers_a_shard(self):
        with TemporaryDirectory() as temporary:
            scratch = Path(temporary)
            failure = AllocationError("Permission denied")
            local = scratch / "shard-own"
            with patch('census_capsule.scratch_usage', side_effect=failure):
                with self.assertRaisesRegex(BuildPaused, 'Permission denied'):
                    checked_scratch(scratch, local)

    def test_precompile_reserves_both_julia_slots(self):
        with TemporaryDirectory() as temporary, ThreadPoolExecutor(max_workers=3) as pool:
            root = Path(temporary)
            (root / 'build-census').mkdir()
            started = Barrier(3)
            release = Event()
            precompile_entered = Event()

            def guard(command, _root, _timeout, *, julia_count):
                julia_count()
                if command == 'precompile':
                    precompile_entered.set()
                else:
                    started.wait(timeout=5)
                    if not release.wait(5):
                        raise TimeoutError('Fixture did not release its Julia slots')
                return 'verified'

            with (patch('census_capsule.run_guarded', side_effect=guard),
                  patch('census_capsule.julia_count', return_value=0),
                  patch('census_capsule.julia_pids', return_value={'fixture'})):
                workers = [pool.submit(managed_phase, 'load', root, 'load') for _ in range(2)]
                started.wait(timeout=5)
                precompile = pool.submit(managed_phase, 'precompile', root, 'precompile')
                with (root / 'build-census/census.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertFalse(precompile_entered.wait(0.05))
                release.set()
                for worker in (*workers, precompile):
                    self.assertEqual(worker.result(timeout=5)[0], 'verified')

    def test_precompile_defers_when_two_foreign_julia_processes_are_running(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'build-census').mkdir()
            with (patch('census_capsule.julia_count', return_value=2),
                  patch('census_capsule.run_guarded') as guard):
                with self.assertRaises(JuliaSlotBusy):
                    managed_phase('precompile', root, 'precompile')
                guard.assert_not_called()

    def test_normal_capsule_defers_large_closure_before_source_acquisition(self):
        runner = CapsuleRun.__new__(CapsuleRun)
        runner.production = {'campaign_queue': 'normal'}
        runner.coverage = True
        job = Path('unused')
        report = {}
        exact = [{}] * (MAX_SOURCE_CLOSURE + 1)
        with patch.object(runner, 'prove_manifest', return_value=(exact, 5, [])):
            self.assertEqual(runner.stage(job, (), report), (None, [], None, 5))
        self.assertEqual(report['status'], 'deferred_heavy_closure')
        self.assertEqual(report['closure']['publisher_sources'], len(exact))

    def test_heavy_resolver_timeout_has_no_second_budget(self):
        runner = CapsuleRun.__new__(CapsuleRun)
        result = {'status': 'timeout', 'timeout_seconds': HEAVY_RESOLVER_TIMEOUT,
                  'wall_seconds': HEAVY_RESOLVER_TIMEOUT, 'cpu_seconds': 3}
        with TemporaryDirectory() as temporary, patch.object(runner, 'phase', return_value=result) as phase:
            job = Path(temporary)
            (job / 'resolve.log').write_text('resolver_checkpoint\tregistry_read\n')
            self.assertEqual(runner.resolve(job, [(job, job / 'request.tsv', None)]), result)
            self.assertEqual(resolver_timeout_cause(job, result), 'registry_read_wait')
            self.assertEqual(resolver_timeout_cause(job, {**result, 'cpu_seconds': 1150}), 'registry_read_cpu')
            phase.assert_called_once()

    def test_archive_acquisition_respects_remaining_staging_and_wire_budgets(self):
        import io
        from unittest.mock import Mock
        from census_capsule import TREE_LIMIT, Unsupported

        with TemporaryDirectory() as work:
            runner = CapsuleRun.__new__(CapsuleRun)
            runner.root = Path(work)
            runner.archive_dir = runner.root / "acquired"
            runner.sealed = runner.root / "sealed"
            runner.archive_caches = []
            runner.archive_limit = 100
            runner.coverage = True
            runner.download_seconds = 0
            runner.allow_fetch = True
            for room, downloaded, reason in [(0, 0, "sealed_input_allocation_limit"),
                                              (20, SOURCE_BUDGET, "tranche_download_limit"),
                                              (4, 0, "sealed_input_allocation_limit")]:
                with (self.subTest(room=room, downloaded=downloaded),
                      patch("census_capsule.shutil.disk_usage", return_value=SimpleNamespace(free=STOP_AT + SOURCE_BUDGET)),
                      patch("census_capsule.allocated_bytes", return_value=SOURCE_BUDGET - TREE_LIMIT - room)):
                    runner.downloaded = downloaded
                    stream = io.BytesIO(b"x" * 50)
                    runner.opener = Mock()
                    runner.opener.open.return_value = stream
                    with self.assertRaises(Unsupported) as error:
                        runner.archive("a" * 40, "https://github.com/JuliaBinaryWrappers/X/releases/download/v1/a", "b" * 64)
                    self.assertEqual(error.exception.details["reason_code"], reason)
                    if room == 4:
                        runner.opener.open.assert_called_once()
                        self.assertEqual(runner.downloaded, 5)
                    else:
                        runner.opener.open.assert_not_called()

    def test_source_stage_reserve_records_a_deferral(self):
        runner = CapsuleRun.__new__(CapsuleRun)
        with TemporaryDirectory() as temporary:
            job = runner.root = Path(temporary)
            runner.download_seconds = 0
            (job / 'Manifest.toml').touch()
            report = {'phases': {}}
            with (
                patch('census_capsule.shutil.disk_usage', return_value=SimpleNamespace(free=STOP_AT + SOURCE_BUDGET - 1)),
                patch.object(runner, 'stage', side_effect=lambda *args: runner.stage_input(None, None, None)),
            ):
                self.assertIsNone(runner.runtime(job, (), ['install'], report))
            self.assertEqual((report['status'], report['reason']), ('disk_floor', 'disk_floor'))

    def test_only_declared_artifacts_start_a_separate_phase(self):
        with TemporaryDirectory() as temporary:
            for declaration in (None, 'Artifacts.toml', 'JuliaArtifacts.toml', '.pkg/select_artifacts.jl'):
                with self.subTest(declaration=declaration):
                    runner = CapsuleRun.__new__(CapsuleRun)
                    runner.production = runner.environment = None
                    runner.coverage = True
                    runner.download_seconds = 0
                    runner.skip_empty_artifact_scan = True
                    job = Path(temporary) / str(declaration)
                    source = job / 'source'
                    source.mkdir(parents=True)
                    manifest = job / 'Manifest.toml'
                    manifest.touch()
                    if declaration:
                        (source / declaration).parent.mkdir(exist_ok=True)
                        (source / declaration).touch()
                    table = write_table(job / 'packages.tsv', [('name', 'uuid', 'tree', str(source))])
                    phase = {'status': 'verified', 'manifest_before': digest(manifest), 'manifest_after': digest(manifest)}
                    (job / 'artifacts.log').touch()
                    report = {'phases': {}}
                    with (
                        patch.object(runner, 'stage', return_value=(table, [], source, 0)),
                        patch.object(runner, 'phase', side_effect=lambda *args, **kwargs: phase.copy()) as run_phase,
                    ):
                        runner.runtime(job, (), ['install'], report)
                    expected = ['artifacts', 'install'] if declaration else ['install']
                    self.assertEqual([call.args[1] for call in run_phase.call_args_list], expected)
                    self.assertTrue(all(call.kwargs['selector'] == (declaration == '.pkg/select_artifacts.jl')
                                        for call in run_phase.call_args_list))
                    self.assertEqual(report['phases']['artifacts']['status'], 'verified')
                    self.assertEqual(report['phases']['artifacts']['manifest_after'], digest(manifest))

    def test_archive_fetch_sends_an_explicit_user_agent(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Thread
        from urllib.request import Request
        import census_capsule
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers['User-Agent'])
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_):
                pass

        opener = census_capsule.archive_opener()
        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            Thread(target=server.handle_request, daemon=True).start()
            opener.open(Request(f'http://127.0.0.1:{server.server_port}/'), timeout=5).close()
        self.assertEqual(seen, [census_capsule.USER_AGENT])
        self.assertNotIn('Python-urllib', census_capsule.USER_AGENT)
        self.assertIn('self.opener = archive_opener()', Path(census_capsule.__file__).read_text())

    def test_budget_override_is_explicit_and_absent_by_default(self):
        import json
        import os
        import subprocess
        import sys
        budgets = json.loads((Path(__file__).parents[1] / 'scripts/anvil/budgets.json').read_text())
        probe = ('import json, census_capsule as c, census_packed as p, recover_release_trees as r;'
                 'print(json.dumps([c.BUDGETS, c.SOURCE_BUDGET, c.CENSUS_ARCHIVE_LIMIT, c.TREE_LIMIT, r.TREE_LIMIT,'
                 ' c.JOB_DISK_LIMIT, c.PHASE_TIMEOUT, c.start_managed_phase.__kwdefaults__["timeout"],'
                 ' p.SCRATCH_LIMIT // p.SCRATCH_SHARDS]))')
        bin_dir = str(Path(__file__).parents[1] / 'bin')

        def load(**extra):
            environment = {key: value for key, value in os.environ.items() if key != 'CENSUS_CAPSULE_BUDGETS'}
            run = subprocess.run([sys.executable, '-B', '-c', probe], env={**environment, 'PYTHONPATH': bin_dir, **extra},
                                 capture_output=True, text=True)
            return run.returncode, run.stdout, run.stderr

        code, laptop, _ = load()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(laptop), [{}, 256 * 1024**2, 64 * 1024**2, 128 * 1024**2, 128 * 1024**2,
                                              256 * 1024**2, 150, 150, 4_000_000_000])
        code, anvil, _ = load(CENSUS_CAPSULE_BUDGETS=json.dumps(budgets))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(anvil), [budgets, budgets['source_budget_bytes'], budgets['archive_wire_bytes'],
                                             budgets['tree_bytes'], budgets['tree_bytes'], budgets['job_disk_bytes'],
                                             budgets['phase_timeout_seconds'], budgets['phase_timeout_seconds'],
                                             budgets['shard_scratch_bytes']])
        partial = dict(budgets)
        partial.pop('tree_bytes')
        self.assertNotEqual(load(CENSUS_CAPSULE_BUDGETS=json.dumps(partial))[0], 0)
        worker = (Path(__file__).parents[1] / 'scripts/anvil/worker.sh').read_text()
        self.assertIn('CENSUS_CAPSULE_BUDGETS=$(cat scripts/anvil/budgets.json)', worker)

    def test_bundled_stdlib_provenance_distinguishes_registry_source_and_genuine_mismatches(self):
        import tempfile
        import census_capsule as cc
        import census_campaign as camp

        # 1. Bundled stdlib with missing tree_hash and matching version (e.g., Downloads 1.7.0)
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory) / 'run-match'
            job.mkdir()
            req = ('Downloads', 'f43a241f-c20a-4ad4-852c-f6b1247861c6', '1.7.0',
                   'ca3091aba677e7d100eaccf8fefedac66418aa5b')
            (job / 'bundled-stdlib.toml').write_text(
                'kind = "bundled_stdlib_runtime"\n'
                'name = "Downloads"\n'
                'uuid = "f43a241f-c20a-4ad4-852c-f6b1247861c6"\n'
                'requested_version = "1.7.0"\n'
                'requested_tree = "ca3091aba677e7d100eaccf8fefedac66418aa5b"\n'
                'bundled_name = "Downloads"\n'
                'bundled_version = "1.7.0"\n'
                'bundled_tree_hash_present = false\n'
                'julia_version = "1.13.5"\n'
                f'julia_revision = "{cc.REVISION}"\n'
                'registry_source_proven = false\n'
            )
            report = {'request': {'name': req[0], 'uuid': req[1], 'version': req[2], 'tree': req[3]}}
            cc.classify_resolver_failure(job, req, report)
            self.assertEqual(report['status'], 'unsupported')
            self.assertEqual(report['reason_code'], 'bundled_stdlib_no_tree_hash')
            self.assertNotEqual(report['status'], 'verified')
            prov = report['stdlib_provenance']
            self.assertFalse(prov['registry_source_proven'])
            self.assertIsNone(prov['bundled_runtime']['tree_hash'])
            self.assertTrue(prov['bundled_runtime']['version_matches_request'])
            self.assertEqual(prov['registry_source']['tree'], req[3])
            self.assertEqual(prov['bundled_runtime']['julia_revision'], cc.REVISION)
            # In coverage mode, unsupported -> coverage_gap and is not retried as a missing coverage retry.
            cov = dict(report, status='coverage_gap')
            self.assertFalse(camp.needs_coverage_retry(cov))

        # 2. Bundled stdlib with missing tree_hash and DIFFERENT version (e.g., Tar 1.9.2 vs bundled 1.10.0)
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory) / 'run-verdiff'
            job.mkdir()
            req = ('Tar', 'a4e569a6-e804-4fa4-b0f3-eef7a1d5b13e', '1.9.2',
                   'f8d7ba38f13482269a9c61edbdb0f232b6026e51')
            (job / 'bundled-stdlib.toml').write_text(
                'kind = "bundled_stdlib_runtime"\n'
                'name = "Tar"\n'
                'uuid = "a4e569a6-e804-4fa4-b0f3-eef7a1d5b13e"\n'
                'requested_version = "1.9.2"\n'
                'requested_tree = "f8d7ba38f13482269a9c61edbdb0f232b6026e51"\n'
                'bundled_name = "Tar"\n'
                'bundled_version = "1.10.0"\n'
                'bundled_tree_hash_present = false\n'
                'julia_version = "1.13.5"\n'
                f'julia_revision = "{cc.REVISION}"\n'
                'registry_source_proven = false\n'
            )
            report = {'request': {'name': req[0], 'uuid': req[1], 'version': req[2], 'tree': req[3]}}
            cc.classify_resolver_failure(job, req, report)
            self.assertEqual(report['status'], 'unsupported')
            self.assertEqual(report['reason_code'], 'bundled_stdlib_version_mismatch')
            prov = report['stdlib_provenance']
            self.assertFalse(prov['registry_source_proven'])
            self.assertFalse(prov['bundled_runtime']['version_matches_request'])
            self.assertEqual(prov['registry_source']['version'], '1.9.2')
            self.assertEqual(prov['bundled_runtime']['version'], '1.10.0')

        # 3. Genuine resolved tree mismatch on non-stdlib AND on upgradable stdlib (non-null wrong tree)
        for is_stdlib in (False, True):
            with tempfile.TemporaryDirectory() as directory:
                job = Path(directory) / f'run-mismatch-{is_stdlib}'
                job.mkdir()
                req = ('Example', '7876af07-990d-54b4-ab0e-23690620f79a', '0.5.5', '1' * 40)
                (job / 'resolved-tree-mismatch.toml').write_text(
                    'kind = "resolved_tree_mismatch"\n'
                    'name = "Example"\n'
                    'uuid = "7876af07-990d-54b4-ab0e-23690620f79a"\n'
                    'requested_version = "0.5.5"\n'
                    f'requested_tree = "{"1" * 40}"\n'
                    'resolved_name = "Example"\n'
                    'resolved_version = "0.5.5"\n'
                    f'resolved_tree = "{"2" * 40}"\n'
                    f'is_stdlib = {"true" if is_stdlib else "false"}\n'
                )
                report = {'request': {'name': req[0], 'uuid': req[1], 'version': req[2], 'tree': req[3]}}
                cc.classify_resolver_failure(job, req, report)
                self.assertEqual(report['status'], 'source_or_manifest_proof_failed')
                self.assertEqual(report['reason_code'], 'resolved_tree_mismatch')
                self.assertNotIn('stdlib_provenance', report)
                self.assertEqual(report['tree_mismatch']['resolved_tree'], '2' * 40)
                self.assertEqual(report['tree_mismatch']['is_stdlib'], is_stdlib)

        # 4. Tampered provenance (claiming proven=true, wrong tree, or symlink) must fail closed
        for case, payload in (
            ('proven_true', 'registry_source_proven = true'),
            ('has_tree', 'bundled_tree_hash_present = true'),
            ('wrong_tree', 'requested_tree = "' + 'f' * 40 + '"'),
            ('symlink', None),
        ):
            with tempfile.TemporaryDirectory() as directory:
                job = Path(directory) / f'run-bad-{case}'
                job.mkdir()
                req = ('SHA', 'ea8e919c-243c-51af-8825-aaa63cd721ce', '0.7.0',
                       '8281f355957722c67a3b13e19cbdea004a4ad457')
                target = job / 'bundled-stdlib.toml'
                if case == 'symlink':
                    real = Path(directory) / 'outside.toml'
                    real.write_text('kind = "bundled_stdlib_runtime"\n')
                    target.symlink_to(real)
                else:
                    body = (
                        'kind = "bundled_stdlib_runtime"\n'
                        'name = "SHA"\n'
                        'uuid = "ea8e919c-243c-51af-8825-aaa63cd721ce"\n'
                        'requested_version = "0.7.0"\n'
                        'requested_tree = "8281f355957722c67a3b13e19cbdea004a4ad457"\n'
                        'bundled_name = "SHA"\n'
                        'bundled_version = "1.0.0"\n'
                        'bundled_tree_hash_present = false\n'
                        'julia_version = "1.13.5"\n'
                        f'julia_revision = "{cc.REVISION}"\n'
                        'registry_source_proven = false\n'
                    )
                    key = payload.split('=')[0].strip()
                    lines = [payload if l.startswith(key + ' ') else l for l in body.splitlines()]
                    target.write_text('\n'.join(lines) + '\n')
                report = {'request': {'name': req[0], 'uuid': req[1], 'version': req[2], 'tree': req[3]}}
                cc.classify_resolver_failure(job, req, report)
                self.assertEqual(report['status'], 'source_or_manifest_proof_failed', case)
                self.assertEqual(report['reason_code'], 'invalid_stdlib_provenance', case)
                self.assertNotIn('stdlib_provenance', report, case)

        # 5. Non-stdlib missing tree_hash still uses unsupported-dependency.txt unchanged
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory) / 'run-nonstdlib'
            job.mkdir()
            req = ('PkgA', '11111111-1111-1111-1111-111111111111', '1.0.0', 'a' * 40)
            (job / 'unsupported-dependency.txt').write_text('LocalDep 22222222-2222-2222-2222-222222222222')
            report = {'request': {'name': req[0], 'uuid': req[1], 'version': req[2], 'tree': req[3]}}
            cc.classify_resolver_failure(job, req, report)
            self.assertEqual(report['status'], 'unsupported')
            self.assertEqual(report['reason'], 'dependency: LocalDep 22222222-2222-2222-2222-222222222222')

        # 6. Verify bin/census_capsule.jl preserves strict tree assertion and stdlib provenance emission
        jl = (Path(__file__).parents[1] / 'bin/census_capsule.jl').read_text()
        self.assertIn('@assert string(chosen.tree_hash) == tree "resolved tree mismatch"', jl)
        self.assertIn('bundled-stdlib.toml', jl)
        self.assertIn('resolved-tree-mismatch.toml', jl)
        self.assertIn('"registry_source_proven" => false', jl)
