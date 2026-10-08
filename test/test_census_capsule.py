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
