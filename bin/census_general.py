#!/usr/bin/env python3
"""Run bounded production tranches for exact registry sets."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import fcntl
from functools import cache
from hashlib import sha256
import json
import os
from os import scandir
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from time import monotonic, sleep, time

from build_census import GENERAL, RETRY_SECONDS, build_priority, build_targets, jobs, julia_count, read_receipt, registry_fingerprint, registry_snapshot
from census_capsule import HEX64, JOB_DISK_LIMIT, SOURCE_BUDGET, JuliaSlotBusy, RegistryOverlap, run
from census_packed import BuildPaused, laptop_ready
from registry_census import fixture_registries
from runtime_projection import receipt_paths
from storage_guard import STOP_AT

ORIGINAL = '9356e224e4d8adee451ff4e7cb2bfee75af7792f74aee5b5ae476977d25b083f'
REGISTRY_URL = 'https://github.com/JuliaRegistries/General.git'
PHASES = ('artifacts', 'install', 'precompile', 'load')


def generation(root):
    return json.loads((root / 'maintenance/general-feed.json').read_text())['active']


def plan(root, scope, pinned_generation=None):
    if scope == 'original':
        active = None
        census, queue = root / 'registry-v3.jsonl', root / 'build-queue.tsv'
    else:
        active = pinned_generation or generation(root)
        if not HEX64.fullmatch(active):
            raise ValueError('Expected a content-addressed active registry generation')
        snapshot = root / 'registry-current' / active
        census, queue = snapshot / 'registry.jsonl', snapshot / 'build.tsv'
    requested = list(jobs(queue))
    excluded = fixture_registries()
    targets = build_targets(census, requested, excluded)
    registry = registry_snapshot(census, excluded)[GENERAL]
    if registry['url'] != REGISTRY_URL or not HEX64.fullmatch(registry['sha256']):
        raise ValueError('Official General archive metadata required')
    if scope == 'original' and registry['sha256'] != ORIGINAL:
        raise ValueError('Original General archive changed')
    if any(entry['registry'] == GENERAL and entry['registry_sha256'] != registry['sha256']
           for entry in targets.values()):
        raise ValueError('General targets reference more than one archive')
    eligible = [dict(name=name, uuid=uuid, version=version, tree=targets[uuid]['tree'])
                for name, uuid, version in requested if uuid in targets and targets[uuid]['registry'] == GENERAL]
    counts = {'queue': len(requested), 'excluded_or_missing': len(requested) - len(targets),
              'general': len(eligible), 'other_registry_deferred': len(targets) - len(eligible)}
    return active, registry, eligible, counts


def release_key(item):
    return tuple(item[key] for key in ('name', 'uuid', 'version', 'tree'))


@cache
def census_receipt(path):
    # Attempt receipts are published once, and the scheduled cycle reloads between scans.
    body = path.read_bytes()
    return json.loads(body), sha256(body).hexdigest(), path.stat().st_mtime


def select_candidates(candidates, limit, historical, last_attempt, explicit, now, ready=(), *, ranked=False):
    queues = {'first_observation': [], 'environment_recheck': [], 'due_retry': []}
    classified = []
    seen = set()
    for item in candidates:
        key = release_key(item)
        if key in seen:
            continue
        seen.add(key)
        stamp = last_attempt(item)
        if stamp:
            purpose = 'environment_recheck' if explicit and key in historical else 'due_retry'
            if explicit and purpose == 'due_retry' and now - stamp < RETRY_SECONDS:
                purpose = 'requested_retry'
        elif key in historical:
            purpose = 'environment_recheck'
        else:
            purpose = 'first_observation'
        choice = (item, purpose)
        classified.append(choice)
        if not explicit:
            queues[purpose].append(choice)
    if explicit or ranked:
        return classified[:limit]
    reserved = [queue[0] for queue in queues.values() if queue]
    remaining = [choice for queue in queues.values() for choice in queue[1:]]
    for index, (item, purpose) in enumerate(remaining):
        if purpose == 'first_observation' and release_key(item) in ready:
            reserved.append(remaining.pop(index))
            break
    return (reserved + remaining)[:limit]


def observations(base, eligible, location, *, include_local=False):
    keys = {release_key(item) for item in eligible}
    historical, runtime = {}, defaultdict(list)
    for path in receipt_paths(base):
        local = path.parent.parent.parent == location
        if local and not include_local:
            continue
        receipt, checksum, stamp = census_receipt(path)
        for row in receipt['results']:
            key = release_key(row['request'])
            if key not in keys or row['status'] != 'verified':
                continue
            origin = {
                'receipt': str(path.relative_to(base)), 'sha256': checksum,
                'job': row['job'], 'registry_generation': row.get('registry_generation'),
                'registry_set_sha256': row['registry_set_sha256'], 'queue_scope': row['queue_scope'],
                'observed_at': receipt.get('observed_at') or datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                'julia_revision': row['julia_revision'], 'platform': row['platform'],
            }
            if not local and key not in historical:
                historical[key] = origin
            if row.get('runtime_identity') and not row.get('runtime_observation'):
                runtime[key].append((origin, row))
    return historical, runtime


def scope_run(root, base, scope, limit, names, fetch, recheck=False):
    active, registry, eligible, counts = plan(root, scope)
    fingerprint = registry['sha256']
    registry_set = registry_fingerprint({GENERAL: registry})
    location = base / scope / (active or fingerprint)
    location.mkdir(parents=True, exist_ok=True)
    identity = {'scope': 'production_general', 'queue_scope': scope, 'registry_generation': active,
                'registry_set_sha256': registry_set, 'registry_uuid': GENERAL}
    outcomes = location / 'attempts'
    outcomes.mkdir(exist_ok=True)
    previous = {}
    for path in outcomes.glob('*/receipt.json'):
        receipt, _, stamp = census_receipt(path)
        for row in receipt['results']:
            target = row['request']
            key = (target['uuid'], target['version'], target['tree'])
            before, prior = previous.get(key, (0, {}))
            if (row['status'] == 'verified', stamp) > (prior.get('status') == 'verified', before):
                previous[key] = (stamp, row)
    selection_start = monotonic()
    historical, runtime = observations(base, eligible, location, include_local=recheck)
    receipt_selection_seconds = round(monotonic() - selection_start, 3)
    candidates, statuses = [], Counter()
    now = time()
    for item in eligible:
        key = (item['uuid'], item['version'], item['tree'])
        stamp, prior = previous.get(key, (0, {}))
        if prior:
            statuses[prior['status']] += 1
        if prior.get('status') == 'verified' and not (recheck and item['name'] in names):
            continue
        if (names and item['name'] in names) or (not names and now - stamp >= RETRY_SECONDS):
            candidates.append(item)
    def last_attempt(item):
        return previous.get((item['uuid'], item['version'], item['tree']), (0, {}))[0]

    archive_path = root / 'release-trees'
    archives = set()
    if archive_path.is_dir():
        with scandir(archive_path) as entries:
            archives = {entry.name.split('.', 1)[0] for entry in entries if entry.name.endswith(('.tar.gz', '.tar.zst')) and entry.is_file()}
    dependency_file = root / ('dependencies.tsv' if not active else f'registry-current/{active}/dependencies.tsv')
    priority = build_priority(root, dependency_file)
    candidates.sort(key=lambda item: (*priority(item['uuid']), release_key(item) not in historical, last_attempt(item),
                                      item["tree"] not in archives, item['name']))
    readiness = root / 'maintenance/census-simple-projects.jsonl'
    ready = set()
    if readiness.is_file() and not names:
        with readiness.open() as stream:
            ready = {release_key(item) for item in map(json.loads, stream) if item['tree'] in archives}
    selections = select_candidates(candidates, limit, historical, last_attempt, bool(names), now, ready, ranked=True)
    selected = [item for item, _ in selections]
    purposes = {release_key(item): purpose for item, purpose in selections}
    if names and len(selected) != len(names):
        raise ValueError(f'{scope}: explicit target unavailable, already complete, or outside limit')
    report = {**identity, 'registry_sha256': fingerprint, 'targets': counts, 'previous_outcomes': dict(statuses),
              'previous_pending': counts['general'] - statuses['verified'], 'due': len(candidates),
              'selected_by_purpose': dict(Counter(purposes.values())),
              'simple_project_due': sum(release_key(item) in ready for item in candidates),
              'simple_project_selected': sum(release_key(item) in ready for item in selected),
              'selected': len(selected), 'receipt_selection_seconds': receipt_selection_seconds,
              'historically_verified_exact_releases': len(historical),
              'historical_environment_counts': dict(Counter(row['registry_set_sha256'] for row in historical.values())),
              'observed_at': datetime.now(timezone.utc).isoformat()}
    if selected:
        if active and generation(root) != active:
            return {**report, 'state': 'registry_advanced'}
        work = Path(tempfile.mkdtemp(prefix='tranche-', dir=outcomes))
        result = run(root, work, selected, fingerprint, fetch, True, [], registry, identity,
                     runtime_candidates=runtime, packed=True)
        outcomes_by_purpose = defaultdict(Counter)
        for row in result['results']:
            target = row['request']
            outcomes_by_purpose[purposes[release_key(target)]][row['status']] += 1
            key = (target['uuid'], target['version'], target['tree'])
            if row['status'] == 'verified' or previous.get(key, (0, {}))[1].get('status') != 'verified':
                previous[key] = (time(), row)
        report.update(receipt=str(work / 'receipt.json'), outcomes=result['completed'],
                      observed_wall_seconds=result['wall_seconds'], attempted_per_hour=result['requests_per_hour'],
                      outcomes_by_purpose=dict(outcomes_by_purpose),
                      simple_project_outcomes=dict(Counter(row['status'] for row in result['results']
                                                           if release_key(row['request']) in ready)))
    reports = [row for _, row in previous.values()]
    def phase_status(row, phase):
        observation = row['phases'][phase]
        if (phase == 'artifacts' and observation['status'] == 'verified'
                and 'materialized' not in observation and 'install' not in row['phases']):
            return 'materialization_unverified'
        return observation['status']

    report['phase_totals'] = {phase: dict(Counter(phase_status(row, phase) for row in reports if phase in row['phases']))
                              for phase in PHASES}
    report['phase_unobserved'] = {phase: counts['general'] - sum(totals.values())
                                  for phase, totals in report['phase_totals'].items()}
    report['latest_outcomes'] = dict(Counter(row['status'] for row in reports))
    report['verified_distinct_exact_releases'] = len(historical.keys() | {
        release_key(row['request']) for row in reports if row['status'] == 'verified'
    })
    report['runtime_reused'] = sum(bool(row.get('runtime_observation')) for row in reports)
    report['resolved'] = sum('resolve_seconds' in row for row in reports)
    report['source_verified'] = sum(bool(row.get('sources')) for row in reports)
    report['pending_after'] = counts['general'] - report['latest_outcomes'].get('verified', 0)
    partial = location / 'latest.partial'
    partial.write_text(json.dumps(report, sort_keys=True) + '\n')
    partial.replace(location / 'latest.json')
    return report


def alternate_inputs(root, scope, active):
    if scope == 'original':
        return root / 'registry-v3.jsonl', root / 'build-queue.tsv'
    census = root / 'registry-current' / active / 'registry.jsonl'
    return census, census.with_name('build.tsv')


def alternate_run(root, base, preflight, registry_uuid, limit, fetch, scope='current'):
    active = ORIGINAL if scope == 'original' else generation(root)
    if preflight['active_generation'] != active:
        return {'state': 'alternate_preflight_stale', 'registry_generation': active}
    _, general, _, counts = plan(root, scope, active)
    census, queue = alternate_inputs(root, scope, active)
    registries = registry_snapshot(census, fixture_registries())
    alternate = registries[registry_uuid]
    if registry_uuid == GENERAL:
        raise ValueError('Select a non-General registry')
    if preflight['registries'][registry_uuid]['registry_sha256'] != alternate['sha256']:
        return {'state': 'alternate_preflight_stale', 'registry_generation': active}
    requested = list(jobs(queue))
    targets = build_targets(census, requested, fixture_registries())
    requested = set(requested)
    selected = []
    for row in preflight['representative_candidates']:
        if row['registry'] != registry_uuid or row['status'] != 'direct_dependencies_in_scope':
            continue
        target = targets.get(row['uuid'])
        if (target and target['registry'] == registry_uuid
                and (row['name'], row['uuid'], row['version']) in requested
                and target['tree'] == row['tree']
                and alternate_project(root, row) == row['project_blob']):
            selected.append({key: row[key] for key in ('name', 'uuid', 'version', 'tree')})
    if scope == 'current' and generation(root) != active:
        return {'state': 'alternate_preflight_stale', 'registry_generation': active}
    if not selected:
        return {'state': 'no_matching_exact_alternate_candidates', 'registry_generation': active,
                'registry_uuid': registry_uuid}
    registry_set = registry_fingerprint({GENERAL: general, registry_uuid: alternate})
    queue_scope = 'original_alternate' if scope == 'original' else 'alternate'
    identity = {'scope': 'general_plus_one_admission', 'queue_scope': queue_scope,
                'registry_generation': active if scope == 'current' else None, 'registry_set_sha256': registry_set,
                'registry_uuid': registry_uuid, 'registry_name': alternate['name'],
                'overlapping_registry_uuids': 0, 'other_registry_targets': counts['other_registry_deferred']}
    outcomes = base / queue_scope / active / registry_set / 'attempts'
    outcomes.mkdir(parents=True, exist_ok=True)
    verified, recent = set(), set()
    now = time()
    for path in outcomes.glob('*/receipt.json'):
        receipt, _, stamp = census_receipt(path)
        for row in receipt['results']:
            key = release_key(row['request'])
            if row['status'] == 'verified':
                verified.add(key)
            elif now - stamp < RETRY_SECONDS:
                recent.add(key)
    dependency_file = root / 'dependencies.tsv' if scope == 'original' else census.with_name('dependencies.tsv')
    priority = build_priority(root, dependency_file)
    due = sorted((row for row in selected if release_key(row) not in verified | recent),
                 key=lambda row: priority(row['uuid']))[:limit]
    if not due:
        return {**identity, 'state': 'no_due_candidates', 'candidate_roots': len(selected),
                'verified_candidates': sum(release_key(row) in verified for row in selected)}
    work = Path(tempfile.mkdtemp(prefix='tranche-', dir=outcomes))
    try:
        result = run(root, work, due, general['sha256'], fetch, True,
                     [root / 'maintenance/owner-after-1377u-census-admission/archive-sample'],
                     general, identity, alternate, packed=True)
    except RegistryOverlap as error:
        return {**identity, 'state': 'blocked_registry_overlap', 'overlapping_registry_uuids': len(error.uuids),
                'conflicting_package_uuids': error.uuids, 'candidate_roots': len(selected), 'selected': 0,
                'observed_at': datetime.now(timezone.utc).isoformat()}
    verified.update(release_key(row['request']) for row in result['results'] if row['status'] == 'verified')
    verified_candidates = sum(release_key(row) in verified for row in selected)
    report = {**identity, 'selected': len(result['results']), 'outcomes': result['completed'],
              'observed_at': result['observed_at'], 'observed_wall_seconds': result['wall_seconds'],
              'candidate_roots': len(selected), 'verified_candidates': verified_candidates,
              'pending_candidates': len(selected) - verified_candidates, 'receipt': str(work / 'receipt.json')}
    partial = outcomes.parent / 'latest.partial'
    partial.write_text(json.dumps(report, sort_keys=True) + '\n')
    partial.replace(outcomes.parent / 'latest.json')
    return report


def alternate_project(root, row):
    field = read_receipt(root / 'raw/release-fields' / f"{row['uuid']}-{row['registry']}-{row['tree']}.json")
    keys = ('uuid', 'registry', 'version', 'tree')
    if all(field.get(key) == row[key] for key in keys):
        return (field.get('project') or {}).get('blob')


def build_alternate_preflight(root, active, scope):
    census, queue_file = alternate_inputs(root, scope, active)
    excluded = fixture_registries()
    queue = list(jobs(queue_file))
    targets = build_targets(census, queue, excluded)
    registries = registry_snapshot(census, excluded)
    members = defaultdict(set)
    with census.open() as stream:
        for package in map(json.loads, stream):
            for entry in package['registrations']:
                members[entry['registry']['uuid']].add(package['uuid'])
    stdlib = json.loads((Path(__file__).resolve().parents[1] / 'data/stdlib-sources.json').read_text())
    general = members[GENERAL] | {item['uuid'] for item in stdlib['packages']}
    overlaps = {registry: len(uuids & members[GENERAL]) for registry, uuids in members.items()}
    candidates = []
    counts = Counter()
    for name, uuid, version in queue:
        if not (target := targets.get(uuid)) or target['registry'] == GENERAL:
            continue
        registry, tree = target['registry'], target['tree']
        if overlaps[registry]:
            counts['blocked_registry_uuid_overlap'] += 1
            continue
        field = read_receipt(root / 'raw/release-fields' / f'{uuid}-{registry}-{tree}.json')
        project = field.get('project') or {}
        if tuple(field.get(key) for key in ('uuid', 'registry', 'version', 'tree')) != (uuid, registry, version, tree):
            counts['archive_or_field_not_observed'] += 1
        elif not project.get('blob'):
            counts['no_exact_project_proof'] += 1
        elif set(project.get('deps', {}).values()) - general - members[registry]:
            counts['dependency_registry_not_in_scope'] += 1
        else:
            counts['direct_dependencies_in_scope'] += 1
            candidates.append(dict(name=name, uuid=uuid, version=version, tree=tree, registry=registry,
                                   project_blob=project['blob'], status='direct_dependencies_in_scope'))
    return {'active_generation': active, 'counts': counts, 'representative_candidates': candidates,
            'registries': {uuid: {'registry_sha256': entry['sha256'], 'shared_general_uuids': overlaps[uuid]}
                           for uuid, entry in registries.items()}}


def alternate_round_robin(root, base, limit, fetch, scope='current'):
    active = ORIGINAL if scope == 'original' else generation(root)
    state = base / ('original_alternate' if scope == 'original' else 'alternate') / active
    state.mkdir(parents=True, exist_ok=True)
    preflight_path = state / 'preflight.json'
    if not (preflight := read_receipt(preflight_path)) or time() - preflight_path.stat().st_mtime >= RETRY_SECONDS:
        preflight = build_alternate_preflight(root, active, scope)
        partial = preflight_path.with_suffix('.partial')
        partial.write_text(json.dumps(preflight, sort_keys=True) + '\n')
        partial.replace(preflight_path)
    registries = sorted({row['registry'] for row in preflight['representative_candidates']})
    if not registries:
        return {'state': 'no_alternate_candidates', 'registry_generation': active, 'preflight_counts': preflight['counts']}
    if julia_count() or shutil.disk_usage(root).free < STOP_AT + SOURCE_BUDGET + JOB_DISK_LIMIT:
        return {'state': 'julia_slot_or_disk_reserve'}
    # Keep scheduling position across generations while retaining pin-specific receipts.
    cursor = state.parent / 'round-robin.json'
    position = read_receipt(cursor)
    if not position:
        legacy = max(state.parent.glob('*/round-robin.json'), key=lambda path: path.stat().st_mtime, default=None)
        position = read_receipt(legacy) if legacy else {}
    last = position.get('registry_uuid', '')
    registry = next((uuid for uuid in registries if uuid > last), registries[0])
    result = alternate_run(root, base, preflight, registry, limit, fetch, scope)
    if result.get('state') != 'alternate_preflight_stale':
        partial = cursor.with_suffix('.partial')
        partial.write_text(json.dumps({'registry_uuid': registry, 'pin': active}) + '\n')
        partial.replace(cursor)
    return {**result, 'round_robin_registries': len(registries), 'preflight_counts': preflight['counts']}


def scheduled_full_tail(root, cycle_started):
    from census_full import current_admission, current_ready

    # The scheduled cadence is 600 seconds. Let each admitted shard finish and seal.
    tail_cutoff = cycle_started + 300
    for shard in range(1, 3):
        started = monotonic()
        if shard > 1 and started >= tail_cutoff:
            break
        result = subprocess.run([sys.executable, Path(__file__).with_name('census_full.py'), '--next', '4'])
        print(json.dumps({'scope': 'original_full_scheduled_tail', 'exit_code': result.returncode,
                          'shard': shard, 'cycle_seconds': round(monotonic() - cycle_started, 3),
                          'wall_seconds': round(monotonic() - started, 3)}), flush=True)
        if result.returncode:
            break
        started = monotonic()
        if shard == 1:
            pin = current_admission(generation(root))
            if pin and current_ready(root, pin, 4):
                result = subprocess.run([sys.executable, Path(__file__).with_name('census_full.py'), '--current', '--next', '4', '--scheduled-tail'])
                print(json.dumps({'scope': 'current_full_scheduled_tail', 'exit_code': result.returncode,
                                  'cycle_seconds': round(monotonic() - cycle_started, 3),
                                  'wall_seconds': round(monotonic() - started, 3)}), flush=True)
                if result.returncode:
                    break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--scope', choices=('original', 'current', 'both'), default='both')
    parser.add_argument('--limit', type=int, default=3, choices=range(1, 9), metavar='1-8')
    parser.add_argument('--name', action='append', default=[])
    parser.add_argument('--recheck', action='store_true', help='Resolve named verified releases again.')
    parser.add_argument('--alternate', help='One active alternate registry UUID for admission.')
    parser.add_argument('--preflight', type=Path, help='Exact locally reviewed alternate-root input.')
    parser.add_argument('--alternate-round-robin', action='store_true', help='Run one scheduled alternate tranche only.')
    parser.add_argument('--fetch', action='store_true', help='Acquire bounded, verified public closure archives and artifacts.')
    parser.add_argument('--wait', action='store_true', help='Wait for the shared census worker lock.')
    args = parser.parse_args()
    cycle_started = monotonic()
    if bool(args.alternate) != bool(args.preflight) or (args.recheck and not args.name) or (args.alternate and args.alternate_round_robin):
        parser.error('Alternate admission requires preflight, and recheck requires explicit names')
    root = args.root.resolve()
    data = Path(os.environ.get('JULIAPACKAGES_DATA', 'data')).resolve()
    if not root.is_relative_to(data) or not data.is_dir():
        parser.error('JULIAPACKAGES_DATA storage is required')
    scheduled = args.scope == 'both' and args.fetch and not args.name and root == data
    if not scheduled:
        return run_census(args, root, cycle_started, scheduled=False)
    from census_campaign import campaign_lock, campaign_pending
    with campaign_lock(root) as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({'state': 'campaign_active'}), flush=True)
            return
        if campaign_pending(root, generation(root)):
            print(json.dumps({'state': 'campaign_pending'}), flush=True)
            return
        return run_census(args, root, cycle_started, scheduled=True)


def run_census(args, root, cycle_started, *, scheduled):
    base = root / 'build-census/offline-general'
    with (base.parent / 'census.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if args.wait else fcntl.LOCK_NB))
        except BlockingIOError:
            print(json.dumps({'state': 'census_lock_busy'}))
            return
        if julia_count() or shutil.disk_usage(root).free < STOP_AT + SOURCE_BUDGET + JOB_DISK_LIMIT:
            print(json.dumps({'state': 'julia_slot_or_disk_reserve'}))
            return
        if not laptop_ready(root):
            print(json.dumps({'state': 'laptop_paused'}), flush=True)
            return
        if args.alternate:
            print(json.dumps(alternate_run(root, base, json.loads(args.preflight.read_text()), args.alternate,
                                           args.limit, args.fetch, 'original' if args.scope == 'original' else 'current'), sort_keys=True))
            return
        if args.alternate_round_robin:
            print(json.dumps(alternate_round_robin(root, base, args.limit, args.fetch,
                                                   'original' if args.scope == 'original' else 'current'), sort_keys=True))
            return
        work_selected = False
        for scope in ('original', 'current') if args.scope == 'both' else (args.scope,):
            report = scope_run(root, base, scope, args.limit, set(args.name), args.fetch, args.recheck)
            work_selected |= report.get('selected', 0) > 0
            print(json.dumps(report, sort_keys=True), flush=True)
        if args.scope == 'both' and args.fetch and not args.name:
            print(json.dumps(alternate_round_robin(root, base, min(args.limit, 2), args.fetch), sort_keys=True), flush=True)
            print(json.dumps(alternate_round_robin(root, base, 1, args.fetch, 'original'), sort_keys=True), flush=True)

    # Keep all four incumbent scopes and the first original shard ahead of the current tail.
    if scheduled:
        scheduled_full_tail(root, cycle_started)
        if work_selected and shutil.disk_usage(root).free >= STOP_AT + SOURCE_BUDGET + JOB_DISK_LIMIT:
            # Let publication acquire the census lock between cycles and reload the live worker code.
            sleep(1)
            os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == '__main__':
    try:
        main()
    except (BuildPaused, JuliaSlotBusy) as error:
        print(str(error), flush=True)
