from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import census_campaign as campaign


def request(index):
    return {'name': f'Fixture{index}', 'uuid': str(index), 'registry_uuid': campaign.GENERAL,
            'version': '1.0.0', 'tree': 'tree'}


def seal(work, rows, result):
    receipt = {
        'fence': 'loopback_denied_source_read_only_sibling_denied',
        'registry_archive': {'uuid': campaign.GENERAL},
        'registry_generation': 'generation',
        'results': [{**result, 'request': row} for row in rows],
        'completed': {result['status']: len(rows)},
    }
    (work / 'receipt.ready').write_text(json.dumps(receipt))


class CensusCampaignTest(TestCase):
    def run_fixture(self, root, rows, start, julia_count, **overrides):
        directory = root / campaign.CAMPAIGN
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'enabled').touch()
        if not (root / 'downloads.json').exists():
            (root / 'downloads.json').write_text(json.dumps({
                'start': '2026-11-13', 'end': '2026-12-12', 'counts': {row['uuid']: 100 for row in rows},
            }))
        patches = {
            'generation': lambda _: 'generation',
            'plan': lambda *_: (rows, {campaign.GENERAL: {'sha256': 'registry'}}),
            'receipt_paths': lambda _: [],
            'all_receipt_paths': lambda _: [],
            'start_shard': start,
            'julia_count': julia_count,
            'THROUGHPUT': root / 'throughput.tsv',
        } | overrides
        with (patch.object(campaign.shutil, 'disk_usage', return_value=SimpleNamespace(free=100_000_000_000)),
              patch.multiple(campaign, **patches),
              redirect_stdout(StringIO())):
            campaign.run_campaign(root)
        return directory

    def test_capacity_refusals_retry_until_verified(self):
        row = request(1)
        attempts = [
            None,
            {'status': 'runtime_job_error', 'reason': 'Julia slot busy'},
            {'status': 'runtime_job_error', 'reason': 'disk_floor'},
            {'status': 'disk_floor'},
            {'status': 'resolver_job_error', 'resolver': {'status': 'disk_floor'}},
            {'status': 'install_julia_limit', 'phases': {'install': {'status': 'julia_limit'}}},
            {'status': 'verified'},
        ]
        with TemporaryDirectory() as temp:
            root = Path(temp)
            results = iter(attempts)
            snapshots = []
            now = 0

            def wait(seconds):
                nonlocal now
                now += seconds

            def start(_, work, shard, *_args):
                self.assertEqual(shard, [row])
                summary = json.loads((root / campaign.CAMPAIGN / 'latest.json').read_text())
                snapshots.append((summary['pending'], summary['failed'], summary['verified']))
                result = next(results)
                if result is None:
                    return SimpleNamespace(pid=1, poll=lambda: 1)
                seal(work, shard, result)
                return SimpleNamespace(pid=1, poll=lambda: 0)

            counts = iter([3, 3])
            directory = self.run_fixture(root, [row], start, lambda **_: next(counts, 0),
                                         sleep=wait, monotonic=lambda: now)
            self.assertEqual(snapshots, [(1, 0, 0)] * len(attempts))
            self.assertGreaterEqual(now, 17)
            self.assertEqual(len(list(directory.glob('*/attempts/*/receipt.json'))), len(attempts) - 1)
            key = campaign.coordinate(row)
            self.assertEqual(campaign.prior_outcomes(root, 'generation', {key}), {key: 'verified'})
            self.assertEqual(json.loads((directory / 'latest.json').read_text())['pending'], 0)

    def test_overlapping_shards_publish_every_root_once(self):
        with TemporaryDirectory() as temp, ThreadPoolExecutor(max_workers=2) as pool:
            root = Path(temp)
            rows = list(map(request, range(8)))
            rendezvous = Barrier(2)
            launched = []

            def work_at_boundary(work, shard):
                rendezvous.wait(timeout=5)
                seal(work, shard, {'status': 'verified'})
                return 0

            def start(_, work, shard, *_args):
                launched.append(shard)
                completed = pool.submit(work_at_boundary, work, shard)
                return SimpleNamespace(pid=len(launched), poll=lambda: completed.result() if completed.done() else None)

            directory = self.run_fixture(root, rows, start, lambda **_: 0)
            self.assertEqual(launched, [rows[:4], rows[4:]])
            published = sorted(directory.glob('*/attempts/*/receipt.json'))
            self.assertEqual(len(published), 2)
            keys = [campaign.coordinate(row['request']) for path in published
                    for row in json.loads(path.read_text())['results']]
            self.assertCountEqual(keys, list(map(campaign.coordinate, rows)))
            self.assertFalse(list(directory.glob('*/attempts/*/receipt.ready')))
            summary = json.loads((directory / 'latest.json').read_text())
            self.assertEqual((summary['verified'], summary['failed'], summary['pending']), (8, 0, 0))

    def test_active_anvil_reservation_prevents_mac_admission(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            rows = list(map(request, range(3)))
            reservation = campaign.tiers.reservation_path(root, "previous-generation")
            reservation.parent.mkdir(parents=True)
            reservation.write_text(json.dumps({"chunks": [[{"rows": rows[:1]}]]}))
            starts = []

            def start(_, work, shard, *_args):
                starts.append(shard)
                if len(starts) == 1:
                    reservation.rename(reservation.with_name("released.json"))
                seal(work, shard, {"status": "verified"})
                return SimpleNamespace(pid=1, poll=lambda: 0)

            self.run_fixture(root, rows, start, lambda **_: 0)
            self.assertEqual(starts, [rows[1:], rows[:1]])

    def test_normal_queue_keeps_moving_while_heavy_shard_runs(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            rows = list(map(request, range(11)))
            directory = root / campaign.CAMPAIGN
            for index in (0, 2):
                work = directory / f'generation/attempts/pilot-{index}'
                work.mkdir(parents=True)
                seal(work, [rows[index]], {'status': 'unsupported', 'reason_code': 'source_closure_limit'})
                campaign.publish_receipt(work)
            launches = []

            def start(_, work, shard, *_args):
                queue = _args[-1]
                launches.append((queue, [row['name'] for row in shard]))
                pid = len(launches)
                seal(work, shard, {'status': 'verified'})
                waits_until = {1: 2, 2: 4}.get(pid, pid)
                return SimpleNamespace(pid=pid, poll=lambda: 0 if len(launches) >= waits_until else None)

            self.run_fixture(root, rows, start, lambda **_: 0)
            self.assertEqual(launches, [
                ('normal', ['Fixture1', 'Fixture3', 'Fixture4', 'Fixture5']),
                ('heavy', ['Fixture0']),
                ('normal', ['Fixture6', 'Fixture7', 'Fixture8', 'Fixture9']),
                ('normal', ['Fixture10']),
                ('heavy', ['Fixture2']),
            ])

    def test_large_resolved_closure_is_pending_and_routes_to_heavy_after_restart(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            row = request(0)
            directory = root / campaign.CAMPAIGN
            work = directory / 'generation/attempts/normal-attempt'
            work.mkdir(parents=True)
            seal(work, [row], {'status': 'deferred_heavy_closure',
                               'closure': {'publisher_sources': campaign.MAX_SOURCE_CLOSURE + 1}})
            campaign.publish_receipt(work)

            def start(_, work, shard, *_args):
                self.assertEqual(_args[-1], 'heavy')
                self.assertEqual(shard, [row])
                seal(work, shard, {'status': 'verified'})
                return SimpleNamespace(pid=1, poll=lambda: 0)

            self.run_fixture(root, [row], start, lambda **_: 0)
            self.assertEqual(len(list(directory.glob('*/attempts/*/receipt.json'))), 2)
            self.assertEqual(json.loads((directory / 'latest.json').read_text())['verified'], 1)

    def test_only_old_unmeasured_resolver_failure_retries_under_new_method(self):
        first = {'status': 'resolver_job_error', 'resolver': {'status': 'timeout'}}
        self.assertTrue(campaign.needs_resolver_retry(first))
        self.assertFalse(campaign.needs_resolver_retry({**first, 'campaign_queue': 'heavy'}))
        self.assertFalse(campaign.needs_resolver_retry({**first, 'status': 'resolver_timeout'}))

    def test_machine_and_capsule_slot_limits(self):
        with patch.object(campaign, 'julia_count') as count:
            for foreign, inflight, available in [(0, 0, 2), (1, 0, 1), (2, 0, 0),
                                                  (3, 0, 0), (2, 1, 0), (0, 2, 0)]:
                with self.subTest(foreign=foreign, inflight=inflight):
                    count.return_value = foreign
                    self.assertEqual(campaign.campaign_slots(tuple(range(inflight))), available)

    def test_maintenance_and_hard_stop_hold_legacy_admission(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / campaign.CAMPAIGN
            directory.mkdir(parents=True)
            self.assertFalse(campaign.campaign_pending(root, 'generation'))
            paused = directory / 'paused'
            paused.touch()
            self.assertTrue(campaign.campaign_pending(root, 'generation'))
            paused.rename(directory / 'stopped-ledger-conflict')
            self.assertTrue(campaign.campaign_pending(root, 'generation'))

    def test_policy_only_totals_reconcile_and_legacy_yield_works_without_downloads(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / campaign.CAMPAIGN
            directory.mkdir(parents=True)
            (directory / "enabled").touch()
            rows = list(map(request, range(3)))
            outcomes = dict(zip(map(campaign.coordinate, rows),
                                ["verified", campaign.tiers.NO_USE, campaign.tiers.EXERCISED], strict=True))
            summary = campaign.progress(directory, "generation", rows, outcomes)
            self.assertEqual(summary["policy_only"], 2)
            self.assertEqual(summary["eligible"],
                             sum(summary[field] for field in ("verified", "failed", "pending", "policy_only")))
            self.assertFalse(campaign.campaign_pending(root, "generation"))
            self.assertTrue(campaign.campaign_pending(root, "later-generation"))

    def test_recovers_a_sealed_result_before_admitting(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            row = request(1)
            directory = root / campaign.CAMPAIGN
            work = directory / 'generation/attempts/shard-orphan'
            work.mkdir(parents=True)
            (directory / 'started-at').write_text('2026-01-01T00:00:00+00:00\n')
            seal(work, [row], {'status': 'verified'})
            self.run_fixture(root, [row], lambda *_: self.fail('Root dispatched twice'), lambda **_: 0)
            self.assertTrue((work / 'receipt.json').is_file())

    def test_throughput_logs_milestone_when_a_receipt_crosses_it(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / campaign.CAMPAIGN
            for name, rows, status, seconds in [
                ('first', range(998), 'verified', 1800),
                ('second', range(998, 1001), 'unsupported', 3600),
            ]:
                work = directory / f'generation/attempts/{name}'
                work.mkdir(parents=True)
                seal(work, list(map(request, rows)), {'status': status, 'reason_code': 'artifact_platform_unavailable'})
                campaign.publish_receipt(work)
                timestamp = 1767225600 + seconds
                os.utime(work / 'receipt.json', (timestamp, timestamp))
            (directory / 'started-at').write_text('2026-01-01T00:00:00+00:00\n')
            output = root / 'throughput.tsv'
            with patch.object(campaign, 'THROUGHPUT', output):
                self.assertEqual(campaign.throughput(directory), 1001)
            _, milestone, partial = [line.split('\t') for line in output.read_text().splitlines()]
            self.assertEqual(milestone[:3], ['1000', '1000.00', '1000.00'])
            self.assertEqual(milestone[4:], ['998', '998.00', '998.00'])
            self.assertEqual(partial[:3], ['1001', '', '1001.00'])

    def test_latest_terminal_receipt_wins_and_overlap_stops_admission(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            row = request(1)
            attempts = root / campaign.CAMPAIGN / 'generation/attempts'
            # Reverse path order and make the later outcome a failure.
            paths = []
            for name, status, start, end in [('z-first', 'verified', 1, 2),
                                              ('a-retry', 'install_timeout', 2, 3)]:
                work = attempts / name
                work.mkdir(parents=True)
                seal(work, [row], {'status': status})
                path = work / 'receipt.json'
                (work / 'receipt.ready').rename(path)
                receipt = json.loads(path.read_text())
                receipt.update(started_at=f'2026-01-01T00:00:0{start}+00:00',
                               observed_at=f'2026-01-01T00:00:0{end}+00:00')
                path.write_text(json.dumps(receipt))
                paths.append(path)
            key = campaign.coordinate(row)
            self.assertEqual(campaign.prior_outcomes(root, 'generation', {key}), {key: 'install_timeout'})
            self.assertTrue(all(path.is_file() for path in paths))
            receipt['started_at'] = '2026-01-01T00:00:01.500+00:00'
            paths[-1].write_text(json.dumps(receipt))
            with self.assertRaisesRegex(campaign.LedgerConflict, 'admission race for Fixture1'):
                self.run_fixture(root, [row], lambda *_: self.fail('Root dispatched'), lambda **_: 0)
            self.assertTrue((root / campaign.CAMPAIGN / 'stopped-ledger-conflict').is_file())
            self.assertTrue(all(path.is_file() for path in paths))

    def test_incomplete_receipt_stops_before_changing_the_ledger(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)

            def start(_, work, shard, *_args):
                seal(work, shard[:1], {'status': 'verified'})
                return SimpleNamespace(pid=1, poll=lambda: 0)

            with self.assertRaisesRegex(RuntimeError, 'Census ledger conflict'):
                self.run_fixture(root, [request(0), request(1)], start, lambda **_: 0)
            directory = root / campaign.CAMPAIGN
            self.assertTrue((directory / 'stopped-ledger-conflict').is_file())
            self.assertFalse(list(directory.glob('*/attempts/*/receipt.json')))
            self.assertEqual(json.loads((directory / 'latest.json').read_text())['pending'], 2)

    def test_package_failures_remain_outcomes(self):
        self.assertTrue(campaign.recorded_outcome({'status': 'precompile_timeout',
                                                   'phases': {'precompile': {'status': 'timeout'}}}))
        self.assertTrue(campaign.recorded_outcome({'status': 'runtime_job_error', 'reason': 'Registry checksum mismatch'}))

    def test_only_unsupported_coverage_gaps_are_requeued(self):
        gap = {'status': 'unsupported', 'reason_code': 'source_closure_limit'}
        self.assertTrue(campaign.needs_coverage_retry(gap))
        self.assertFalse(campaign.needs_coverage_retry({**gap, 'status': 'coverage_gap'}))
        self.assertFalse(campaign.needs_coverage_retry({**gap, 'reason_code': 'artifact_platform_unavailable'}))
        self.assertFalse(campaign.needs_coverage_retry(
            {'status': 'unsupported', 'reason': 'unsupported artifact platform: Libmount'}))
