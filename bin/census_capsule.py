#!/usr/bin/env python3
"""Run bounded General-only evidence capsules outside the production census."""
import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
from platform import mac_ver
import re
import resource
import shutil
import tempfile
import tarfile
from time import monotonic
import tomllib
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.error import URLError
from uuid import UUID

from build_census import (AllocationError, allocated_bytes, julia_count, julia_pids, prepare_registries,
                          registry_fingerprint)
from census_offline_pilot import PROFILE, stage_archive, verify_policy
from census_packed import (LAPTOP_FLOOR, SCRATCH_ROOT, SCRATCH_SHARDS, BuildPaused, BuildStorageLimit, authority_tables,
                           packed_registry, scratch_usage)
from recover_release_trees import (COMPRESSED_LIMIT, TREE_LIMIT, XZ_MAGIC, archive_path, archive_tree, git_object,
                                   receipt_archive_path, receipt_limit)
from registry_census import public_url
from storage_guard import STOP_AT, run_guarded

GENERAL = '23338594-aafe-5451-b93e-139f81909106'
REVISION = 'f7631d187504626452bee31f4609bbd0ffbcad16'
HEX40 = re.compile(r'[a-f0-9]{40}')
HEX64 = re.compile(r'[a-f0-9]{64}')
SOURCE_BUDGET = 256 * 1024**2
MAX_SOURCE_CLOSURE = 64
CENSUS_SOURCE_CLOSURE = 512
CENSUS_ARCHIVE_LIMIT = 64 * 1024**2
COVERAGE_POLICY = 2
ARTIFACT_FILES = ('JuliaArtifacts.toml', 'Artifacts.toml')
ARTIFACT_HOOKS = ('.pkg/select_artifacts.jl', '.pkg/platform_augmentation.jl')
JOB_DISK_LIMIT = 256 * 1024**2
PRECOMPILE_MODE = 'pkg_strict_single_worker'
PHASE_TIMEOUT = 150
HEAVY_RESOLVER_TIMEOUT = 1200
FULL_REGISTRY_SCOPE = 'sealed_original_full_registry'
CURRENT_FULL_REGISTRY_SCOPE = 'sealed_current_full_registry'
# storage.julialang.net refuses Python's default urllib User-Agent with 403.
USER_AGENT = 'JuliaPackages-census/1.0'
BUDGET_KEYS = {'source_budget_bytes', 'archive_wire_bytes', 'tree_bytes', 'job_disk_bytes', 'phase_timeout_seconds',
               'shard_scratch_bytes'}


def read_budgets(environ=os.environ):
    """Anvil runs raise the pilot limits explicitly. Without the setting the laptop limits stay as they are."""
    budgets = json.loads(environ.get('CENSUS_CAPSULE_BUDGETS', '{}'))
    if budgets and (budgets.keys() != BUDGET_KEYS
                    or any(type(value) is not int or value <= 0 for value in budgets.values())):
        raise ValueError('CENSUS_CAPSULE_BUDGETS must set every budget as a positive integer')
    return budgets


BUDGETS = read_budgets()
if BUDGETS:
    import census_packed
    import recover_release_trees
    SOURCE_BUDGET = BUDGETS['source_budget_bytes']
    CENSUS_ARCHIVE_LIMIT = BUDGETS['archive_wire_bytes']
    TREE_LIMIT = recover_release_trees.TREE_LIMIT = BUDGETS['tree_bytes']
    JOB_DISK_LIMIT = BUDGETS['job_disk_bytes']
    PHASE_TIMEOUT = BUDGETS['phase_timeout_seconds']
    census_packed.SCRATCH_LIMIT = BUDGETS['shard_scratch_bytes'] * SCRATCH_SHARDS


class Unsupported(ValueError):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


class RegistryOverlap(ValueError):
    def __init__(self, uuids):
        self.uuids = sorted(uuids)
        super().__init__(f'Overlapping registry UUID: {self.uuids[0]}')


class JuliaSlotBusy(RuntimeError):
    """Another Julia process took the slot before a phase could start."""


class SourceDiskFloor(RuntimeError):
    """Sandia temporarily lacks the reserve needed for source acquisition."""


class PublicArchiveRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, new_url):
        destination = urlsplit(new_url)
        if (urlsplit(req.full_url).hostname != 'github.com' or destination.scheme != 'https'
                or destination.hostname not in {'release-assets.githubusercontent.com', 'objects.githubusercontent.com'}
                or destination.username is not None):
            raise Unsupported('archive_redirect')
        return super().redirect_request(req, fp, code, msg, headers, new_url)


def archive_opener():
    opener = build_opener(ProxyHandler({}), PublicArchiveRedirect())
    opener.addheaders = [('User-Agent', USER_AGENT)]
    return opener


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


# A deliberately narrow subset with one spelling per Julia VersionNumber.
_COMPONENT = r"(?:0|[1-9][0-9]*)"
CANONICAL_RELEASE = re.compile(rf"{_COMPONENT}[.]{_COMPONENT}[.]{_COMPONENT}(?:[+]{_COMPONENT})?")


def normalized_version(version):
    # Julia VersionNumber accepts a leading v and pads omitted components with zero.
    if isinstance(version, str) and re.fullmatch(r"v?[0-9]+(?:\.[0-9]+){0,2}", version):
        return tuple(map(int, (version.removeprefix("v") + ".0.0").split(".")[:3]))
    return version


def matches_shipped_manifest_entry(entry, entries, stdlib):
    if {'git-tree-sha1', 'path', 'repo-url', 'repo-rev'} & entry.keys():
        return False
    project_path = (stdlib / entry['name'] / 'Project.toml').resolve()
    if not project_path.is_relative_to(stdlib.resolve()) or not project_path.is_file():
        return False
    fields = tomllib.loads(project_path.read_text())
    if ((fields.get('name'), fields.get('uuid'), normalized_version(fields.get('version'))) !=
            (entry['name'], entry['uuid'], normalized_version(entry.get('version')))):
        return False
    declared = fields.get('deps', {})
    dependencies = entry.get('deps', [])
    allowed = fields.get('weakdeps', {}) | declared
    names = set(dependencies)
    if not declared.keys() <= names <= allowed.keys():
        return False
    expected = {name: allowed[name] for name in names}
    if isinstance(dependencies, dict) and dependencies != expected:
        return False
    realized = {(package['name'], package['uuid']) for package in entries}
    return expected.items() <= realized


def runtime_identity(report, environment):
    return {
        'environment': environment,
        'request': {key: report['request'][key] for key in ('name', 'uuid', 'version', 'tree')},
        'resolved_manifest': report['resolved_manifest_sha256'],
        'installed_manifest': report['phases']['install']['manifest_after'],
        'sources': sorted([row[key] for key in ('name', 'uuid', 'version', 'tree')] for row in report['sources']),
        'artifacts': sorted([row[key] for key in ('tree', 'sha256')] for row in report['artifacts']),
        'phases': report['requested_phases'],
    }


def reusable_runtime(identity, candidates):
    for observation, row in candidates:
        if (row.get('status') == 'verified' and row.get('runtime_identity') == identity
                and not row.get('runtime_observation')
                and all(row['phases'].get(phase, {}).get('status') == 'verified'
                        for phase in ('artifacts', 'install', *identity['phases']))):
            return observation, row


def write_table(path, rows):
    with path.open('x') as output:
        for row in rows:
            if any('\n' in cell or '\t' in cell for cell in row):
                raise ValueError('Unsafe table value')
            output.write('\t'.join(row) + '\n')
    return path


def private_env(job, source=None, shipped=None):
    depot = ':'.join(str(path) for path in (job / 'depot', source, shipped) if path is not None)
    return {'PATH': '/usr/bin:/bin', 'HOME': str(job), 'TMPDIR': str(job),
            'JULIA_DEPOT_PATH': depot,
            'JULIA_LOAD_PATH': '@:@stdlib', 'JULIA_PKG_SERVER': '', 'JULIA_PKG_GC_AUTO': 'false',
            'JULIA_PKG_UNPACK_REGISTRY': 'false',
            'JULIA_PKG_PRECOMPILE_AUTO': '0', 'JULIA_NUM_THREADS': '1', 'JULIA_NUM_PRECOMPILE_TASKS': '1'}


def prepare_job(work, name):
    job = work / name
    job.mkdir()
    (job / 'depot').mkdir()
    (job / 'Project.toml').touch(exist_ok=False)
    return job


def manifest_entries(job):
    manifest = tomllib.loads((job / 'Manifest.toml').read_text())
    return [{'name': name, **entry} for name, entries in manifest['deps'].items() for entry in entries]


def spec(entry):
    return tuple(entry[field] for field in ('name', 'uuid', 'version', 'git-tree-sha1'))


def closure_identity(job):
    return sorted(tuple(entry.get(key, '') for key in ('name', 'uuid', 'version', 'git-tree-sha1',
                                                       'path', 'repo-url', 'repo-rev'))
                  for entry in manifest_entries(job))


def package_project(path):
    return next((path / name for name in ('JuliaProject.toml', 'Project.toml') if (path / name).is_file()), None)


def cpu_seconds():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


@contextmanager
def scratch_lock(scratch):
    with (scratch / '.usage.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def scratch_directory(scratch):
    with scratch_lock(scratch):
        if len(list(scratch.glob('shard-*'))) >= SCRATCH_SHARDS:
            raise BuildPaused('Census scratch slots are in use')
        temporary = tempfile.TemporaryDirectory(prefix='shard-', dir=scratch)
    try:
        yield Path(temporary.name)
    finally:
        # Keep the slot reserved until its scratch is gone.
        with scratch_lock(scratch):
            temporary.cleanup()


def checked_scratch(root, scratch, *, before_shard=False):
    with scratch_lock(scratch.parent):
        try:
            usage = scratch_usage(root, scratch, before_shard=before_shard)
        except (AllocationError, OSError) as error:
            raise BuildPaused(f'Census scratch measurement failed: {error}') from error
    if usage['laptop_available_bytes'] < LAPTOP_FLOOR:
        raise BuildPaused('Census paused for laptop free space')
    return usage


def managed_phase(command, root, phase, *, selector=False, **kwargs):
    # Strict precompile and Pkg's artifact selectors use a child Julia.
    exclusive = phase == 'precompile' or selector
    with (root / 'build-census/julia-phases.lock').open('a') as slots:
        started = monotonic()
        fcntl.flock(slots, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        waited = monotonic() - started
        return start_managed_phase(command, root, 2 if exclusive else 1, **kwargs), waited


def start_managed_phase(command, root, slots, *, timeout=PHASE_TIMEOUT, **kwargs):
    # Legacy census workers take this lock and check for Julia before starting.
    # Release the admission lock as soon as the new Julia is visible to them.
    with (root / 'build-census/census.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if julia_count() + slots > 2:
            raise JuliaSlotBusy('Julia slot busy')
        admitted = False
        deadline = monotonic() + 2

        def guarded_count():
            nonlocal admitted
            if not admitted and julia_pids((os.getpid(),)):
                fcntl.flock(lock, fcntl.LOCK_UN)
                admitted = True
            if not admitted and monotonic() >= deadline:
                return 3
            return julia_count()

        return run_guarded(command, root, timeout, julia_count=guarded_count, **kwargs)


class CapsuleRun:
    def __init__(self, root, work, fingerprint, allow_fetch, archive_caches, registry=None, production=None, alternate=None, runtime_candidates=None, *, overlap_experiment=False, resolver_registries=(), scratch=None, managed=False):
        self.root, self.work, self.fingerprint = root, work, fingerprint
        self.scratch = scratch
        self.managed = managed
        self.packed = {}
        self.registry_tables = {}
        shared = root / 'depot/build-census'
        registries = {GENERAL: registry}
        if alternate:
            registries[alternate['uuid']] = alternate
        if resolver_registries:
            campaign_fetch = managed and (production or {}).get('coverage_policy') == COVERAGE_POLICY
            if alternate or not production or not overlap_experiment or (allow_fetch and not campaign_fetch):
                raise ValueError('A full registry set requires a fenced resolver experiment')
            registries.update((entry['uuid'], entry) for entry in resolver_registries)
        paths = {}
        if scratch:
            local = work
            staging = local / 'registries'
            staging.mkdir()
            for uuid, entry in registries.items():
                if str(UUID(uuid)) != uuid or not HEX64.fullmatch(entry['sha256']):
                    raise ValueError('Invalid registry snapshot identity')
                if (root / 'build-census/packed-registries/by-archive' / f"{entry['sha256']}.json").is_file():
                    descriptor, provenance = packed_registry(root, staging, entry)
                else:
                    with (root / 'build-census/packed-registries.lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        descriptor, provenance = packed_registry(root, staging, entry)
                self.packed[descriptor] = provenance
                paths[uuid] = descriptor
                self.registry_tables[descriptor] = authority_tables(descriptor)
                checked_scratch(root, scratch)
        elif production:
            pin = registry_fingerprint(registries) if len(registries) > 1 else fingerprint
            store = root / 'build-census/offline-general/registries'
            local = store / pin
            for uuid, entry in registries.items():
                if str(UUID(uuid)) != uuid or not HEX64.fullmatch(entry['sha256']):
                    raise ValueError('Invalid registry snapshot identity')
                relative = Path('registries') / uuid
                pinned = local / relative
                if (pinned / '.snapshot').is_file():
                    paths[uuid] = pinned.resolve()
                else:
                    depot = store / entry['sha256']
                    prepare_registries(root, depot, {uuid: entry}, shared)
                    paths[uuid] = (depot / relative).resolve()
        elif registry is None:
            local = shared
        else:
            local = work / 'metadata'
            prepare_registries(root, local, registries, shared)
        if not production and not scratch:
            paths = {uuid: (local / 'registries' / uuid).resolve() for uuid in registries}
        self.registry = paths[GENERAL]
        self.registries = {path: fingerprint if uuid == GENERAL else registries[uuid]['sha256']
                           for uuid, path in paths.items()}
        self.check_registries()
        self.julia = (root / 'toolchains/julia-1.13.5').resolve()
        self.shipped = self.julia / 'share/julia'
        if self.shipped.resolve() != self.shipped or not (self.shipped / 'compiled').is_dir():
            raise ValueError('Pinned toolchain shipped depot unavailable')
        self.production = production
        self.coverage = bool(production and (production.get('coverage_policy') == COVERAGE_POLICY
                                            or production['scope'] == CURRENT_FULL_REGISTRY_SCOPE))
        self.archive_limit = CENSUS_ARCHIVE_LIMIT if self.coverage else COMPRESSED_LIMIT
        self.optimized = (production or {}).get('compare_no_declarations', False)
        self.skip_empty_artifact_scan = self.optimized or (production or {}).get('skip_empty_artifact_scan', False)
        self.full_registry = bool(resolver_registries)
        self.index_origins(overlap_experiment)
        self.sealed = work / 'sealed'
        self.sealed.mkdir()
        self.profile = work / 'capsule.sb'
        if scratch:
            self.registry_parameters = {'REGISTRY_DIR': work / 'registries'}
        elif len(paths) == 1 or all(path.parent == local / 'registries' for path in self.registries):
            self.registry_parameters = {'REGISTRY_DIR': self.registry.parent if len(paths) > 1 else self.registry}
        else:
            self.registry_parameters = {f'REGISTRY_{index}': path for index, path in enumerate(self.registries)}
        registry_rules = ''.join(f'\n  (subpath (param "{param}"))' for param in self.registry_parameters)
        self.profile.write_text(PROFILE.read_text().replace('(subpath (param "SOURCE_DIR"))',
            '(subpath (param "SOURCE_DIR"))' + registry_rules))
        self.runner = self.sealed / 'capsule.jl'
        shutil.copyfile(Path(__file__).with_suffix('.jl'), self.runner)
        self.environment = {
            'julia_revision': REVISION, 'julia_launcher_sha256': digest(self.julia / 'bin/julia'),
            'julia_library_sha256': digest(self.julia / 'lib/libjulia.dylib'),
            'julia_internal_sha256': digest(self.julia / 'lib/julia/libjulia-internal.dylib'),
            'system_image_sha256': digest(self.julia / 'lib/julia/sys.dylib'), 'macos': mac_ver()[0],
            'runner_sha256': digest(self.runner), 'profile_sha256': digest(self.profile),
            'precompile_mode': PRECOMPILE_MODE,
        } if production else None
        self.runtime_candidates = runtime_candidates or {}
        self.archive_dir = work / 'acquired'
        self.archive_dir.mkdir()
        self.downloaded = 0
        self.download_seconds = 0.0
        self.receipt_seconds = 0.0
        self.allow_fetch = allow_fetch
        self.archive_caches = archive_caches
        self.opener = archive_opener()
        self.source_receipts = {}
        self.artifact_receipts = {}

    def check_registries(self):
        for path, fingerprint in self.registries.items():
            if self.packed:
                if digest(path.with_suffix('.tar.gz')) != self.packed[path]['packed_sha256']:
                    raise ValueError('Packed registry archive changed')
            elif (path / '.snapshot').read_text().strip() != fingerprint:
                raise ValueError('Registry fingerprint mismatch')

    def index_origins(self, allow_overlap):
        self.origins = {}
        self.shared_origins = {}
        for registry in self.registries:
            index = self.registry_table(registry, 'Registry.toml')['packages']
            if not allow_overlap and (overlap := self.origins.keys() & index.keys()):
                raise RegistryOverlap(overlap)
            for uuid, entry in index.items():
                location = registry, entry['path']
                if uuid in self.origins:
                    self.shared_origins[uuid] = [self.origins.pop(uuid)]
                if uuid in self.shared_origins:
                    self.shared_origins[uuid].append(location)
                else:
                    self.origins[uuid] = location
        self.overlapping_uuids = set(self.shared_origins)

    def source_origin(self, entry):
        uuid = entry['uuid']
        if uuid not in self.shared_origins:
            return self.origins[uuid]
        # Pkg merges bounds from every registry listing the selected version.
        # Only disjoint versions have a unique authority. Refuse aliases that
        # Julia could normalize to the same VersionNumber, even for yanked rows.
        if (not self.full_registry or (self.production or {}).get('scope') != CURRENT_FULL_REGISTRY_SCOPE
                or 'git-tree-sha1' not in entry):
            raise RegistryOverlap([uuid])
        matches = []
        for registry, relative in self.shared_origins[uuid]:
            versions = self.registry_table(registry, f'{relative}/Versions.toml')
            if not all(CANONICAL_RELEASE.fullmatch(v) for v in versions):
                raise RegistryOverlap([uuid])
            if entry['version'] in versions:
                matches.append((registry, relative))
        if len(matches) != 1:
            raise RegistryOverlap([uuid])
        registry, relative = matches[0]
        package = self.registry_table(registry, f'{relative}/Package.toml')
        if (package['uuid'], package['name']) != (uuid, entry['name']):
            raise ValueError('Selected registry package identity mismatch')
        return registry, relative

    def registry_id(self, path):
        return self.packed[path]['uuid'] if self.packed else path.name

    def registry_table(self, registry, filename):
        if self.packed:
            return tomllib.loads(self.registry_tables[registry][filename])
        path = (registry / filename).resolve()
        if not path.is_relative_to(registry):
            raise ValueError('Registry package path escapes snapshot')
        return tomllib.loads(path.read_text())

    def job_over_quota(self, job):
        if self.scratch:
            checked_scratch(self.root, self.scratch)
        return allocated_bytes(job) > JOB_DISK_LIMIT

    def prefix(self, job):
        return ['/usr/bin/sandbox-exec', '-D', f'JOB_DIR={job}', '-D', f'SOURCE_DIR={self.sealed}',
                *(item for name, path in self.registry_parameters.items() for item in ('-D', f'{name}={path}')),
                '-D', f'JULIA_ROOT={self.julia}', '-f', str(self.profile)]

    def phase(self, job, phase, table, include_sources=True, *, minimal_compile=False, selector=False):
        if not self.managed and julia_count():
            raise JuliaSlotBusy('Julia slot busy')
        resolver_flags = ['--compile=min'] if phase == 'resolve' and (self.optimized or minimal_compile) else []
        test_flags = ['--depwarn=yes', '--warn-overwrite=yes'] if phase == 'test' else []
        command = [*self.prefix(job), str(self.julia / 'bin/julia'), '--startup-file=no', '--pkgimages=existing',
                   '--compiled-modules=existing', *resolver_flags, *test_flags, f'--project={job}', str(self.runner), phase,
                   '|'.join(map(str, self.registries)), str(table)]
        if self.coverage and phase == 'artifacts':
            command.append('publisher-hooks')
        manifest = job / 'Manifest.toml'
        before = digest(manifest) if manifest.is_file() else None
        closure = closure_identity(job) if before and phase == 'install' else None
        bytes_before = allocated_bytes(job / 'depot')
        start, cpu = monotonic(), cpu_seconds()
        with (job / f'{phase}.log').open('x') as output:
            cwd = Path(table.read_text().splitlines()[0].split('\t')[-1]) / 'test' if phase == 'test' else job
            options = dict(log=output, cwd=cwd,
                           env=private_env(job, self.sealed if include_sources else None, self.shipped),
                           reserve_bytes=SOURCE_BUDGET, quota_check=lambda: self.job_over_quota(job))
            if self.managed:
                timeout = (HEAVY_RESOLVER_TIMEOUT
                           if phase == 'resolve' and (self.production or {}).get('campaign_queue') == 'heavy'
                           else PHASE_TIMEOUT)
                if timeout != PHASE_TIMEOUT:
                    options['timeout'] = timeout
                status, slot_wait = managed_phase(command, self.root, phase, selector=selector, **options)
            else:
                status = run_guarded(command, self.root, PHASE_TIMEOUT, julia_count=julia_count, **options)
        elapsed = monotonic() - start
        after = digest(manifest) if manifest.is_file() else None
        if status not in {'julia_limit', 'disk_floor'} and before and before != after:
            if phase != 'install' or not after or closure != closure_identity(job):
                status = 'manifest_changed'
        try:
            self.check_registries()
        except (ValueError, OSError):
            status = 'registry_changed'
        result = {'status': status, 'wall_seconds': round(elapsed, 3), 'cpu_seconds': round(cpu_seconds()-cpu, 3),
                **({'slot_wait_seconds': round(slot_wait, 3)} if self.managed else {}),
                **({'mode': PRECOMPILE_MODE} if phase == 'precompile' else {}),
                **({'compile': 'min' if resolver_flags else 'default'} if phase == 'resolve' else {}),
                'depot_delta_bytes': allocated_bytes(job / 'depot') - bytes_before,
                 'job_allocated_bytes': allocated_bytes(job), 'job_disk_limit_bytes': JOB_DISK_LIMIT,
                'manifest_before': before, 'manifest_after': after}
        if phase == 'resolve':
            result['timeout_seconds'] = options.get('timeout', PHASE_TIMEOUT)
            if status == 'timeout':
                result['timeout_cause'] = resolver_timeout_cause(job, result)
        if phase == 'test':
            result['output_sha256'] = digest(job / 'test.log')
            result['julia_flags'] = test_flags
        return result

    def mirror_source(self, uuid, tree, location=None):
        location = location or self.origins.get(uuid)
        if not location:
            return None
        registry, relative = location
        repository = self.registry_table(registry, f'{relative}/Package.toml').get('repo')
        if not repository or not public_url(repository):
            return None
        origin = repository.rstrip('/').removesuffix('.git')
        mirror = self.root / 'repos' / f'{sha256(origin.encode()).hexdigest()}.git'
        if (not mirror.is_dir() or mirror.is_symlink()
                or (mirror / 'objects/info/alternates').exists()):
            return None
        target = self.archive_dir / f'{tree}.mirror.tar.gz'
        if not target.is_file():
            marker = self.archive_dir / f'{tree}.export.log'
            if marker.exists():
                return None
            limit = min(self.archive_limit, self.archive_room())
            if limit <= 0:
                return None
            # A partial clone must never turn a local lookup into a fetch.
            env = dict(PATH=os.environ['PATH'], GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1', GIT_OPTIONAL_LOCKS='0',
                       GIT_TERMINAL_PROMPT='0')
            partial = target.with_suffix('.partial')
            command = ['git', '--no-replace-objects', f'--git-dir={mirror}', 'archive',
                       '--format=tar.gz', f'--output={partial}', tree]
            with marker.open('x') as log:
                status = run_guarded(command, self.root, 15, log=log, env=env, reserve_bytes=SOURCE_BUDGET,
                                     quota_check=lambda: partial.exists() and partial.stat().st_size > limit)
            if status == 'disk_floor':
                raise SourceDiskFloor('disk_floor')
            if status != 'verified' or not partial.is_file() or partial.stat().st_size > limit:
                return None
            partial.rename(target)
        if target.stat().st_size > self.archive_limit or self.archive_room() < 0:
            return None
        body = target.read_bytes()
        # Git export-ignore and export-subst can change an otherwise present tree.
        try:
            if archive_tree(body) == tree:
                return target, sha256(body).hexdigest(), 'verified_bare_mirror'
        except (ValueError, EOFError, OSError, tarfile.TarError):
            pass
        return None

    def archive(self, tree, url, expected_digest=None, *, source_uuid=None, source_location=None):
        coordinate = {'kind': 'artifact' if expected_digest else 'publisher_source',
                      'tree': tree, 'source': url, 'sha256': expected_digest}
        # Check the release store first. Never scan prior shards on a store hit.
        stores = (self.root / 'release-trees', self.archive_dir, *self.archive_caches)
        for directory in stores:
            path = archive_path(directory, tree)
            candidates = [path]
            if expected_digest:
                candidates.extend(directory / f'{tree}.tar.{ext}' for ext in ('bz2', 'xz'))
            for path in candidates:
                try:
                    if not path.is_file() or path.is_symlink() or path.stat().st_size > self.archive_limit:
                        continue
                    with path.open('rb') as stream:
                        data = stream.read(self.archive_limit + 1)
                    if len(data) > self.archive_limit:
                        continue
                    checksum = sha256(data).hexdigest()
                    if expected_digest and checksum != expected_digest:
                        continue
                    if archive_tree(data, artifact_codecs=bool(expected_digest)) == tree:
                        return path, checksum, 'verified_local_archive'
                except (ValueError, EOFError, OSError, tarfile.TarError):
                    if directory not in self.archive_caches:
                        raise
        if source_uuid and not expected_digest:
            local = self.mirror_source(source_uuid, tree, source_location)
            if local:
                return local
        if not self.allow_fetch:
            raise Unsupported(f'archive_unavailable: {tree}', blocked_archive=coordinate,
                              reason_code='archive_fetch_disabled')
        if shutil.disk_usage(self.root).free < STOP_AT + SOURCE_BUDGET:
            raise SourceDiskFloor('disk_floor')
        storage = url.startswith('https://storage.julialang.net/')
        if not storage and not (expected_digest and self.artifact_origin(url)):
            raise Unsupported('unapproved acquisition origin')
        # Leave room for extraction before opening a remote archive. Recheck
        # allocated blocks at staging because disk allocation can exceed wire size.
        remaining = SOURCE_BUDGET - self.downloaded
        if remaining <= 0:
            raise Unsupported('archive acquisition limit', blocked_archive=coordinate,
                              reason_code='tranche_download_limit')
        room = self.archive_room()
        if room <= 0:
            raise Unsupported('sealed input allocation limit', blocked_archive=coordinate,
                              reason_code='sealed_input_allocation_limit')
        limit = min(self.archive_limit, remaining, room)
        started = monotonic()
        try:
            with self.opener.open(url, timeout=15) as response:
                if storage and response.url != url:
                    raise Unsupported('archive_redirect')
                data = response.read(limit + 1)
        except URLError as error:
            raise Unsupported(f'archive_unavailable: {tree}: {error.reason}', blocked_archive=coordinate,
                              reason_code='archive_unavailable') from error
        finally:
            self.download_seconds += monotonic() - started
        self.downloaded += len(data)
        if len(data) > limit:
            code = ('archive_wire_limit' if limit == self.archive_limit else
                    'tranche_download_limit' if limit == remaining else 'sealed_input_allocation_limit')
            raise Unsupported('archive acquisition limit', blocked_archive=coordinate, reason_code=code)
        checksum = sha256(data).hexdigest()
        if ((expected_digest and checksum != expected_digest)
                or archive_tree(data, artifact_codecs=bool(expected_digest)) != tree):
            raise ValueError(f'archive proof mismatch: {tree}')
        suffix = 'xz' if data.startswith(XZ_MAGIC) else 'bz2' if data.startswith(b'BZh') else 'gz'
        path = self.archive_dir / f'{tree}.tar.{suffix}'
        with path.open('xb') as output:
            output.write(data)
        return path, checksum, 'verified_bounded_fetch'

    def archive_room(self):
        return SOURCE_BUDGET - TREE_LIMIT - allocated_bytes(self.sealed, self.archive_dir)

    def stage_input(self, archive, checksum, tree, *, limit=COMPRESSED_LIMIT, tree_verified=False, artifact_codecs=False):
        if shutil.disk_usage(self.root).free < STOP_AT + SOURCE_BUDGET:
            raise SourceDiskFloor('disk_floor')
        if self.archive_room() < 0:
            raise Unsupported('sealed input allocation limit', reason_code='sealed_input_allocation_limit')
        staging = Path(tempfile.mkdtemp(prefix='stage-', dir=self.archive_dir)) / tree
        # The digest binds the staged bytes to the archive whose tree was checked.
        try:
            stage_archive(archive, staging, checksum, tree, limit=limit, tree_verified=self.optimized and tree_verified,
                          artifact_codecs=artifact_codecs)
        except FileExistsError as error:
            # Distinct Git names can alias on the scratch filesystem. Never merge them.
            if not error.filename or not Path(error.filename).is_relative_to(staging):
                raise
            raise Unsupported('scratch filesystem cannot preserve distinct archive paths',
                              reason_code='filesystem_path_collision', blocked_tree=tree) from error
        return staging

    def source(self, entry, slug):
        name, uuid, version, tree = spec(entry)
        if not HEX40.fullmatch(tree) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', name) or not re.fullmatch(r'[A-Za-z0-9]{5}', slug):
            raise ValueError('Unsafe resolved source coordinate')
        key = (name, uuid, version, tree)
        path = self.sealed / 'packages' / name / slug
        if key not in self.source_receipts:
            url = f'https://storage.julialang.net/package/{uuid}/{tree}'
            store = self.root / 'release-trees'
            location = self.source_origin(entry) if self.production else self.origins.get(uuid)
            registry = self.registry_id(location[0]) if location else None
            receipt = store / 'receipts' / f'{uuid}-{registry}-{tree}.json'
            proof = json.loads(receipt.read_text()) if receipt.is_file() else {}
            limit = self.archive_limit
            tree_verified = False
            if ((proof.get('uuid'), proof.get('registry'), proof.get('version'), proof.get('tree'))
                    == (uuid, registry, version, tree) and receipt_limit(proof) > COMPRESSED_LIMIT):
                archive = receipt_archive_path(store, proof)
                if not archive:
                    raise ValueError(f'{name}: reviewed local archive unavailable')
                checksum, cache, limit = proof['archive_sha256'], proof['custody_bound'], receipt_limit(proof)
            else:
                archive, checksum, cache = self.archive(tree, url, source_uuid=uuid, source_location=location)
                tree_verified = True
            staging = self.stage_input(archive, checksum, tree, limit=limit, tree_verified=tree_verified)
            declared = package_project(staging)
            if not declared:
                raise Unsupported(f'{name}: missing project declaration', reason_code='missing_project_declaration')
            fields = tomllib.loads(declared.read_text())
            if ((fields.get('name'), fields.get('uuid')) != (name, uuid)
                    or normalized_version(fields.get('version')) != normalized_version(version)):
                raise ValueError(f'{name}: package project identity mismatch')
            self.guard_source_scripts(key, staging)
            path.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(path)
            self.source_receipts[key] = {'name': name, 'uuid': uuid, 'version': version, 'tree': tree,
                                         'archive_sha256': checksum, 'archive_bytes': archive.stat().st_size, 'cache': cache}
        return path, self.source_receipts[key]

    def guard_source_scripts(self, coordinate, source):
        guarded = ('deps/build.jl',) if self.coverage else (*ARTIFACT_HOOKS, 'deps/build.jl')
        special = [path for path in guarded if (source / path).is_file()]
        if special:
            raise Unsupported(f'{coordinate[0]}: package code required for {", ".join(special)}',
                              reason_code='package_script_limit')

    def artifact_origin(self, url):
        prefix = 'https://github.com/' if self.coverage else 'https://github.com/JuliaBinaryWrappers/'
        return url.startswith(prefix) and '/releases/download/' in url

    def artifact(self, tree, checksum, declared_url):
        if not HEX40.fullmatch(tree) or not HEX64.fullmatch(checksum):
            raise ValueError('Invalid artifact coordinates')
        key = (tree, checksum)
        if key not in self.artifact_receipts:
            if not self.artifact_origin(declared_url):
                raise Unsupported('artifact download origin outside approved scope', reason_code='archive_origin_limit')
            archive, actual, cache = self.archive(tree, declared_url, checksum)
            path = self.sealed / 'artifacts' / tree
            if not path.exists():
                staging = self.stage_input(archive, actual, tree, limit=self.archive_limit, tree_verified=True,
                                           artifact_codecs=True)
                path.parent.mkdir(parents=True, exist_ok=True)
                staging.rename(path)
            self.artifact_receipts[key] = {'tree': tree, 'sha256': actual, 'declared_url': declared_url,
                                            'cache': cache, 'archive_bytes': archive.stat().st_size}
        return self.artifact_receipts[key]

    def prove_manifest(self, job, request):
        entries = manifest_entries(job)
        stdlib = self.shipped / 'stdlib' / 'v1.13'
        overlap = {entry['uuid'] for entry in entries if entry['uuid'] in self.overlapping_uuids
                   and (not self.full_registry or not self.production or 'git-tree-sha1' not in entry)
                   and not matches_shipped_manifest_entry(entry, entries, stdlib)}
        if overlap:
            raise RegistryOverlap(overlap)
        exact = [entry for entry in entries if 'git-tree-sha1' in entry]
        shipped = len(entries) - len(exact)
        authorities = []
        for entry in entries:
            if {'path', 'repo-url', 'repo-rev'} & entry.keys():
                raise Unsupported(f'{entry["name"]}: non-registry manifest source')
            if self.full_registry and 'git-tree-sha1' not in entry:
                if not matches_shipped_manifest_entry(entry, entries, stdlib):
                    raise ValueError(f'{entry["name"]}: closure differs from shipped Project')
            if self.production and 'git-tree-sha1' in entry:
                registry, relative = self.source_origin(entry)
                release = self.registry_table(registry, f'{relative}/Versions.toml')[entry['version']]
                if release['git-tree-sha1'] != entry['git-tree-sha1'] or release.get('yanked'):
                    raise ValueError(f'{entry["name"]}: closure differs from non-yanked registry release')
                authorities.append({'name': entry['name'], 'uuid': entry['uuid'], 'version': entry['version'],
                                    'tree': entry['git-tree-sha1'], 'registry': self.registry_id(registry),
                                    'registry_sha256': self.registries[registry]})
        if not any(spec(entry) == request for entry in exact):
            raise ValueError('Manifest lacks exact requested package')
        return exact, shipped, authorities

    def stage(self, job, request, report=None):
        exact, shipped, authorities = self.prove_manifest(job, request)
        limit = CENSUS_SOURCE_CLOSURE if self.coverage else MAX_SOURCE_CLOSURE
        if report is not None:
            report['closure'] = {'total_entries': len(exact) + shipped, 'publisher_sources': len(exact),
                                 'verified_shipped_entries': shipped,
                                 'source_limit': limit}
            if (self.production or {}).get('campaign_queue') == 'normal' and len(exact) > MAX_SOURCE_CLOSURE:
                report['status'] = 'deferred_heavy_closure'
                return None, [], None, shipped
            if self.full_registry:
                if self.production.get('scope') in {FULL_REGISTRY_SCOPE, CURRENT_FULL_REGISTRY_SCOPE}:
                    expected = report['request']['registry_uuid']
                    if not any(row['uuid'] == request[1] and row['registry'] == expected for row in authorities):
                        raise ValueError('Requested registry differs from resolved root authority')
                report['registry_authorities'] = authorities
        if len(exact) > limit:
            raise Unsupported('source closure above capsule limit', reason_code='source_closure_limit')
        slugs = dict(line.split('\t') for line in (job / 'slugs.tsv').read_text().splitlines())
        rows, proof = [], []
        exact.sort(key=lambda entry: (entry['uuid'] != request[1], entry['name']))
        for entry in exact:
            path, receipt = self.source(entry, slugs[entry['uuid']])
            if entry['uuid'] == request[1] and report and 'archive_sha256' in report['request']:
                expected = report['request']
                project_blob = git_object(b'blob', package_project(path).read_bytes()).hex()
                if (receipt['archive_sha256'], project_blob) != (expected['archive_sha256'], expected['project_blob']):
                    raise ValueError('Root archive or Project blob differs from the source-ready queue')
                receipt = {**receipt, 'project_blob': project_blob}
            rows.append((entry['name'], entry['uuid'], entry['git-tree-sha1'], str(path)))
            proof.append(receipt)
        table = write_table(job / 'packages.tsv', rows)
        return table, proof, Path(rows[0][3]), shipped

    def runtime(self, job, request, phases, report):
        report['resolved_manifest_sha256'] = digest(job / 'Manifest.toml')
        started = monotonic()
        download_before = self.download_seconds
        try:
            table, sources, target, shipped = self.stage(job, request, report)
            if table is None:
                return None
            report['source_seal_seconds'] = round(monotonic() - started - (self.download_seconds - download_before), 3)
            report.update(sources=sources, shipped_entries=shipped, artifacts=[])
            self.save_job(job, {**report, 'status': 'source_verified'})
            if 'test' in phases:
                entry = target / 'test/runtests.jl'
                if not entry.is_file():
                    raise Unsupported('upstream_test_entry_unavailable')
                report['test_entry'] = {'path': 'test/runtests.jl', 'sha256': digest(entry)}
            # Install repeats the source tree and package location proofs before Pkg runs.
            packages = [Path(line.split('\t')[-1]) for line in table.read_text().splitlines()]
            hooks = [{'package': package.parent.name, 'path': name, 'sha256': digest(path)}
                     for package in packages for name in ARTIFACT_HOOKS
                     if self.coverage and (path := package / name).is_file()]
            if hooks:
                report['artifact_hooks'] = hooks
            selector = any(hook['path'] == ARTIFACT_HOOKS[0] for hook in hooks)
            no_declarations = self.skip_empty_artifact_scan and phases[0] == 'install' and not any(
                (package / name).is_file() for package in packages for name in ARTIFACT_FILES
            ) and not hooks
            artifact_log = []
            if no_declarations:
                manifest = digest(job / 'Manifest.toml')
                report['phases']['artifacts'] = {'status': 'materialization_pending', 'evidence': 'no_declarations',
                                                 'manifest_before': manifest, 'manifest_after': manifest}
            else:
                report['phases']['artifacts'] = self.phase(job, 'artifacts', table, selector=selector)
                self.save_job(job, {**report, 'status': 'artifact_inspection'})
                if report['phases']['artifacts']['status'] != 'verified':
                    message = (job / 'artifacts.log').read_text(errors='replace')
                    reason = re.search(r'unsupported artifact (?:platform|without download): [^\n]+', message)
                    report['status'] = 'artifact_metadata_failed'
                    if reason:
                        code = 'artifact_platform_unavailable' if 'artifact platform:' in reason[0] else 'artifact_download_undeclared'
                        report.update(status='unsupported', reason=reason[0], reason_code=code)
                    return None
                artifact_log = (job / 'artifacts.log').read_text().splitlines()
            report['deferred_lazy_artifacts'] = [
                line.split('\t', 2)[1:] for line in artifact_log if line.startswith('deferred_lazy_artifact\t')]
            artifact_rows = [line.split('\t')[1:] for line in artifact_log if line.startswith('artifact\t')]
            artifact_phase = report['phases']['artifacts']
            artifact_phase.update(status='materialization_pending', metadata_status='verified')
            started = monotonic()
            download_before = self.download_seconds
            for tree, checksum, url in sorted({tuple(row) for row in artifact_rows}):
                report['artifacts'].append(self.artifact(tree, checksum, url))
            write_table(job / 'artifacts.tsv', [(artifact['tree'], str(self.sealed / 'artifacts' / artifact['tree']))
                                                for artifact in report['artifacts']])
            artifact_phase['seal_seconds'] = round(monotonic() - started - (self.download_seconds - download_before), 3)
            if not no_declarations:
                artifact_phase.update(status='verified', materialized=len(report['artifacts']))
            report['status'] = 'verified'
            for phase in phases:
                result = self.phase(job, phase, table, selector=selector and phase == 'install')
                report['phases'][phase] = result
                if no_declarations and phase == 'install':
                    artifact_phase.update(status='verified' if result['status'] == 'verified' else 'materialization_failed',
                                          materialized=0)
                self.save_job(job, {**report, 'status': 'running'})
                if (phase == 'install' and result['status'] == 'verified' and self.environment
                        and phases == ['install', 'precompile', 'load']):
                    platform = next(line.removeprefix('platform=') for line in
                                    (job / 'install.log').read_text().splitlines() if line.startswith('platform='))
                    identity = runtime_identity(report, {**self.environment, 'platform': platform})
                    report['runtime_identity'] = identity
                    prior = reusable_runtime(identity, self.runtime_candidates.get(request, ()))
                    if prior:
                        observation, row = prior
                        report['runtime_observation'] = observation
                        for observed_phase in ('precompile', 'load'):
                            report['phases'][observed_phase] = {
                                'status': 'verified', 'evidence': 'reused',
                                'manifest_after': row['phases'][observed_phase]['manifest_after'],
                                **({'mode': PRECOMPILE_MODE} if observed_phase == 'precompile' else {}),
                            }
                        break
                if phase == 'load':
                    cache = report['phases'].get('precompile', {}).get('status')
                    result['cache_mode'] = ('pkg_strict_cache_generated' if cache == 'verified' else
                                            'partial_cache_after_precompile_failure' if cache else 'fresh_job_depot')
                if result['status'] != 'verified':
                    if report['status'] == 'verified':
                        report['status'] = ('upstream_test_failed' if phase == 'test' and result['status'] == 'worker_exit'
                                            else f'{phase}_{result["status"]}')
                    if phase == 'precompile' and result['status'] == 'worker_exit':
                        continue
                    break
            return target
        except Unsupported as error:
            report.update(status='unsupported', reason=str(error), **error.details)
        except SourceDiskFloor as error:
            report.update(status='disk_floor', reason=str(error))
        except (ValueError, KeyError, EOFError, tarfile.TarError) as error:
            if isinstance(error, ValueError) and str(error) == 'uncompressed_size_limit':
                report.update(status='unsupported', reason=str(error), reason_code='archive_uncompressed_size_limit')
            else:
                report.update(status='source_or_manifest_proof_failed', reason=str(error))
        except (OSError, RuntimeError) as error:
            report.update(status='runtime_job_error', reason=str(error))
        artifact_phase = report['phases'].get('artifacts', {})
        if artifact_phase.get('status') == 'materialization_pending':
            artifact_phase['status'] = 'materialization_failed'
        return None

    def save_job(self, job, report):
        if self.production:
            started = monotonic()
            path = job / 'outcome.partial'
            path.write_text(json.dumps(report, sort_keys=True) + '\n')
            path.replace(job / 'outcome.json')
            self.receipt_seconds += monotonic() - started

    def resolve(self, batch, plans):
        table = write_table(batch / 'requests.tsv', [(str(job), str(request), str(extras or ''))
                                                    for job, request, extras in plans])
        first = self.phase(batch, 'resolve', table, include_sources=False)
        if (first['status'] != 'timeout' or first.get('timeout_seconds') == HEAVY_RESOLVER_TIMEOUT
                or first['cpu_seconds'] >= 15
                or any((job / 'resolved.txt').exists() or (job / 'resolve-error.log').exists()
                       for job, _, _ in plans)):
            return first
        (batch / 'resolve.log').rename(batch / 'resolve-first.log')
        # A startup stall can exhaust the deadline before the resolver reaches any root.
        return {**self.phase(batch, 'resolve', table, include_sources=False, minimal_compile=True),
                'startup_retry': first}


def resolver_timeout_cause(job, result):
    log = (job / 'resolve.log').read_text(errors='replace')
    checkpoints = [line.split('\t', 2)[1] for line in log.splitlines()
                   if line.startswith('resolver_checkpoint\t')]
    elapsed = result['wall_seconds'] - result.get('slot_wait_seconds', 0)
    if result['cpu_seconds'] >= elapsed / 2:
        return f'{checkpoints[-1] if checkpoints else "startup"}_cpu'
    return f'{checkpoints[-1] if checkpoints else "startup"}_wait'


def run(root, work, cohort, fingerprint, fetch, batch_resolver, archive_caches, registry=None, production=None,
        alternate=None, runtime_candidates=None, *, resolver_registries=(), packed=False, managed=False,
        receipt_name='receipt.json'):
    args = (cohort, fingerprint, fetch, batch_resolver, archive_caches, registry, production, alternate, runtime_candidates)
    if not packed:
        return run_capsule(root, work, *args, resolver_registries=resolver_registries)

    started = monotonic()
    scratch = SCRATCH_ROOT
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    if scratch.resolve() != scratch or scratch.stat().st_dev != Path.home().stat().st_dev:
        raise BuildStorageLimit("Census scratch must be a real directory on the laptop SSD")
    with scratch_directory(scratch) as local:
        opening = checked_scratch(root, local, before_shard=True)
        receipt = run_capsule(root, local, *args, resolver_registries=resolver_registries, scratch=local,
                              managed=managed)
        closing = checked_scratch(root, local)
        proving = monotonic()

        def omit_depots(path, names):
            return {'depot'}

        for name in ('fence', 'resolver', 'sealed', 'acquired', *[p.name for p in local.glob('test-resolver-*')]):
            shutil.copytree(local / name, work / name, symlinks=True,
                            ignore=omit_depots if name.startswith(('resolver', 'test-resolver', 'fence')) else None)
        for name in ('capsule.sb', 'sibling-marker'):
            shutil.copyfile(local / name, work / name)
        receipt['laptop_scratch'] = {'opening': opening, 'closing': closing,
                                     'evidence_copy_seconds': round(monotonic() - proving, 3)}
        receipt['end_to_end_seconds'] = round(monotonic() - started, 3)
        receipt['verified_per_end_to_end_hour'] = round(
            receipt['completed'].get('verified', 0) * 3600 / receipt['end_to_end_seconds'], 2)
        partial = work / 'receipt.partial'
        partial.write_text(json.dumps(receipt, indent=2) + '\n')
        partial.replace(work / receipt_name)
        return receipt


def _read_bounded_toml(path, limit=16384):
    if not path.exists() or path.is_symlink() or not path.is_file():
        return None
    raw = path.read_bytes()
    if len(raw) > limit:
        return {}
    try:
        parsed = tomllib.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def classify_resolver_failure(job, request, report, *, alternate=None, resolver_registries=(), dependency_pins=()):
    """Classify failed resolution without weakening tree proofs or crediting bundled stdlibs as verified."""
    refusal = job / 'resolver-rejection.txt'
    report['status'] = (('resolver_rejected' if alternate or resolver_registries else 'general_resolver_rejected')
                        if refusal.is_file() else 'resolver_job_error')
    unsupported = job / 'unsupported-dependency.txt'
    if unsupported.is_file():
        report.update(status='unsupported', reason='dependency: ' + unsupported.read_text())
        return report

    targets = {request[1]: (request[0], request[2], request[3])}
    for pin in dependency_pins:
        targets[pin['uuid']] = (pin['name'], pin['version'], pin['tree'])

    bundled_path = job / 'bundled-stdlib.toml'
    if bundled_path.exists() or bundled_path.is_symlink():
        data = _read_bounded_toml(bundled_path)
        uuid = data.get('uuid') if isinstance(data, dict) else None
        expected = targets.get(uuid)
        valid = (
            isinstance(data, dict)
            and data.get('kind') == 'bundled_stdlib_runtime'
            and expected is not None
            and (data.get('name'), data.get('requested_version'), data.get('requested_tree')) == expected
            and HEX40.fullmatch(data['requested_tree']) is not None
            and data.get('bundled_tree_hash_present') is False
            and 'bundled_tree_hash' not in data
            and data.get('registry_source_proven') is False
            and data.get('julia_version') == '1.13.5'
            and data.get('julia_revision') == REVISION
            and isinstance(data.get('bundled_name'), str) and bool(data['bundled_name'])
            and isinstance(data.get('bundled_version'), str)
        )
        if not valid:
            report.update(
                status='source_or_manifest_proof_failed',
                reason_code='invalid_stdlib_provenance',
                reason='invalid bundled stdlib provenance record',
            )
            return report
        req_name, req_ver, req_tree = expected
        bname = data['bundled_name']
        bver = data['bundled_version']
        version_matches = bool(bver) and normalized_version(bver) == normalized_version(req_ver)
        code = 'bundled_stdlib_no_tree_hash' if version_matches else 'bundled_stdlib_version_mismatch'
        report.update(
            status='unsupported',
            reason_code=code,
            reason=(
                f"bundled Julia {data['julia_version']} stdlib runtime ({bname} {bver or 'unversioned'}, "
                f"tree_hash=null) cannot prove versioned registry source ({req_name} {req_ver}, tree={req_tree})"
            ),
            stdlib_provenance={
                'kind': 'bundled_stdlib_runtime',
                'target_role': 'root' if uuid == request[1] else 'dependency_pin',
                'registry_source': {'name': req_name, 'uuid': uuid, 'version': req_ver, 'tree': req_tree},
                'bundled_runtime': {
                    'name': bname,
                    'version': bver or None,
                    'tree_hash': None,
                    'julia_version': data['julia_version'],
                    'julia_revision': data['julia_revision'],
                    'version_matches_request': version_matches,
                },
                'registry_source_proven': False,
            },
        )
        return report

    mismatch_path = job / 'resolved-tree-mismatch.toml'
    if mismatch_path.exists() or mismatch_path.is_symlink():
        data = _read_bounded_toml(mismatch_path)
        uuid = data.get('uuid') if isinstance(data, dict) else None
        expected = targets.get(uuid)
        resolved_tree = data.get('resolved_tree') if isinstance(data, dict) else None
        valid = (
            isinstance(data, dict)
            and data.get('kind') == 'resolved_tree_mismatch'
            and expected is not None
            and (data.get('name'), data.get('requested_version'), data.get('requested_tree')) == expected
            and isinstance(resolved_tree, str) and HEX40.fullmatch(resolved_tree) is not None
            and resolved_tree != expected[2]
            and isinstance(data.get('is_stdlib'), bool)
        )
        if not valid:
            report.update(
                status='source_or_manifest_proof_failed',
                reason_code='resolved_tree_mismatch',
                reason='invalid resolved tree mismatch record',
            )
            return report
        req_name, req_ver, req_tree = expected
        rver = data.get('resolved_version') if isinstance(data.get('resolved_version'), str) else ''
        report.update(
            status='source_or_manifest_proof_failed',
            reason_code='resolved_tree_mismatch',
            reason=f'{req_name}: resolved tree {resolved_tree} does not match requested registry tree {req_tree}',
            tree_mismatch={
                'target_role': 'root' if uuid == request[1] else 'dependency_pin',
                'name': req_name,
                'uuid': uuid,
                'requested_version': req_ver,
                'requested_tree': req_tree,
                'resolved_version': rver or None,
                'resolved_tree': resolved_tree,
                'is_stdlib': data['is_stdlib'],
            },
        )
        return report

    if (report.get('resolver', {}).get('status') == 'timeout'
            and not refusal.is_file() and not (job / 'resolve-error.log').is_file()
            and report.get('campaign_queue')):
        report.update(status='resolver_timeout', reason_code=report['resolver']['timeout_cause'])
    return report


def run_capsule(root, work, cohort, fingerprint, fetch, batch_resolver, archive_caches, registry=None, production=None,
                alternate=None, runtime_candidates=None, *, resolver_registries=(), scratch=None, managed=False,
                execution_selection=None):
    setup_started = monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    runner = CapsuleRun(root, work, fingerprint, fetch, archive_caches, registry, production, alternate, runtime_candidates,
                        overlap_experiment=bool(resolver_registries), resolver_registries=resolver_registries,
                        scratch=scratch, managed=managed)
    verify_job = prepare_job(work, 'fence')
    verify_policy(runner.prefix(verify_job), runner.sealed, verify_job, work / 'sibling-marker', private_env(verify_job))
    begin = monotonic()
    resolver = prepare_job(work, 'resolver')
    # The trusted resolver may write each standalone environment. Runtime jobs see only their own writable path.
    runtime_jobs, requests, resolve_receipts = [], [], []
    for index, row in enumerate(cohort):
        job = prepare_job(resolver, f'run-{index}')
        request = (row['name'], row['uuid'], row['version'], row['tree'])
        pins = [tuple(pin[key] for key in ('name', 'uuid', 'version', 'tree'))
                for pin in row.get('dependency_pins', ())]
        requests.append((job, write_table(job / 'request.tsv', [request, *pins]), None))
        runtime_jobs.append((job, request, row))
    groups = [requests] if batch_resolver else [[request] for request in requests]
    for index, group in enumerate(groups):
        if index:
            (resolver / 'requests.tsv').rename(resolver / f'requests-{index}.tsv')
            (resolver / 'resolve.log').rename(resolver / f'resolve-{index}.log')
        resolve_receipts.append(runner.resolve(resolver, group))
    results = []
    for index, (job, request, row) in enumerate(runtime_jobs):
        phases = row.get('phases', ['install', 'precompile', 'load'])
        report = {'request': row, 'job': str(job.relative_to(work)), 'requested_phases': phases, 'phases': {}}
        if production:
            report.update(production, resolver=resolve_receipts[0 if batch_resolver else index],
                          registry_sha256=fingerprint, julia_revision=REVISION, julia_version='1.13.5',
                          platform='arm64 macOS laptop', profile_sha256=digest(runner.profile))
        if runner.coverage:
            report['coverage_policy'] = COVERAGE_POLICY
        results.append(report)
        if not (job / 'resolved.txt').is_file():
            classify_resolver_failure(
                job, request, report,
                alternate=alternate,
                resolver_registries=resolver_registries,
                dependency_pins=row.get('dependency_pins', ()),
            )
            runner.save_job(job, report)
            continue
        report['resolve_seconds'] = round(float((job / 'resolved.txt').read_text()), 3)
        report['status'] = 'resolved_only'
        runner.save_job(job, report)
        source = runner.runtime(job, request, phases, report) if phases else None
        if source and row.get('measure_warm_import') and report['status'] == 'verified':
            from runtime_projection import execution_key, measure_warm_import
            try:
                report['warm_import'] = measure_warm_import(runner, job, report)
            except (OSError, RuntimeError, ValueError):
                report['warm_import'] = {'status': 'infrastructure_error'}
            measured = report['warm_import']
            if measured['status'] == 'verified':
                report['execution_key'] = execution_key(
                    row, measured['manifest_sha256'],
                    [REVISION, digest(runner.julia / 'bin/julia'), measured['samples'][0]['platform'],
                     measured['samples'][0]['hardware']], measured['measurement_method_sha256'])
        runner.save_job(job, report)
        loaded_after_precompile_exit = (report['status'] == 'precompile_worker_exit'
                                        and report['phases'].get('load', {}).get('status') == 'verified')
        if source and row.get('upstream_test') and (report['status'] == 'verified' or loaded_after_precompile_exit):
            test_resolver = prepare_job(work, f'test-resolver-{index}')
            test = prepare_job(test_resolver, 'job')
            # Verified sources are in the read-only lower directory during test resolution.
            test_path = source / 'test'
            test_project = package_project(test_path)
            if any(path.is_file() for pattern in ('Manifest*.toml', 'JuliaManifest*.toml') for path in test_path.glob(pattern)):
                report['upstream_test'] = {'status': 'unsupported_test_environment', 'reason': 'publisher_test_manifest'}
                continue
            test_proof = {}
            if test_project:
                try:
                    declarations = tomllib.loads(test_project.read_text())
                    if declarations.keys() - {'deps', 'compat', 'preferences'} or not isinstance(declarations.get('deps'), dict):
                        raise ValueError('unsupported test project fields')
                except (ValueError, OSError):
                    report['upstream_test'] = {'status': 'unsupported_test_environment', 'reason': 'test_project_scope'}
                    continue
                test_proof = {'test_project': {'path': str(test_project.relative_to(source)), 'sha256': digest(test_project)}}
                if 'preferences' in declarations:
                    shutil.copyfile(test_project, test / 'Project.toml')
            fixed = write_table(test / 'fixed.tsv', [spec(e) for e in manifest_entries(job) if 'git-tree-sha1' in e])
            tested = {'request': row, 'job': str(test.relative_to(work)), 'phases': {},
                      'requested_phases': ['install', 'test'], **test_proof}
            report['upstream_test'] = tested
            tested['resolve'] = runner.resolve(test_resolver, [(test, fixed, test_project or package_project(source))])
            if (test / 'resolved.txt').is_file():
                if test_project and 'preferences' in declarations:
                    project = test / 'Project.toml'
                    if tomllib.loads(project.read_text()).get('preferences') != declarations['preferences']:
                        tested.update(status='unsupported_test_environment', reason='test_preferences_changed')
                        continue
                    tested['test_project']['resolved_project_sha256'] = digest(project)
                runner.runtime(test, request, ['install', 'test'], tested)
            else:
                tested['status'] = 'resolve_failed'
    if runner.coverage:
        for report in results:
            if report['status'] == 'unsupported' and report.get('reason_code') != 'artifact_platform_unavailable':
                report['status'] = 'coverage_gap'
                runner.save_job(work / report['job'], report)
    if BUDGETS:
        # A root that fails at a raised budget names that budget beside its outcome.
        for report in results:
            report['capsule_budgets'] = BUDGETS
    elapsed = monotonic() - begin
    receipt = {'scope': production['scope'] if production else 'bounded_general_pilot', 'registry_sha256': fingerprint, 'julia': '1.13.5',
               'julia_revision': REVISION, 'platform': 'arm64 macOS laptop', 'profile_sha256': digest(runner.profile),
               'started_at': started_at, 'observed_at': datetime.now(timezone.utc).isoformat(),
               'fence': 'loopback_denied_source_read_only_sibling_denied', 'resolver_mode': 'batch' if batch_resolver else 'per_request',
               'resolver': resolve_receipts, 'results': results, 'wall_seconds': round(elapsed, 3),
               'setup_seconds': round(begin - setup_started, 3),
               'requests_per_hour': round(len(results) * 3600 / elapsed, 2), 'completed': dict(Counter(x['status'] for x in results)),
               'verified_per_hour': round(sum(x['status'] == 'verified' for x in results) * 3600 / elapsed, 2),
               'download_seconds': round(runner.download_seconds, 3), 'outcome_write_seconds': round(runner.receipt_seconds, 3),
               'downloaded_bytes': runner.downloaded, 'sealed_allocated_bytes': allocated_bytes(runner.sealed),
               'julia_launcher_sha256': digest(runner.julia / 'bin/julia'), 'registry_archive': registry, 'alternate_registry_archive': alternate}
    if execution_selection is not None:
        receipt['execution_selection'] = execution_selection
    if runner.coverage:
        receipt['coverage_policy'] = COVERAGE_POLICY
    if BUDGETS:
        receipt['capsule_budgets'] = BUDGETS
    if runner.packed:
        receipt['packed_registry_trees'] = list(runner.packed.values())
    if resolver_registries:
        if 'registry_generation' in production:
            receipt['registry_generation'] = production['registry_generation']
        receipt['registry_set_sha256'] = production['registry_set_sha256']
        receipt['registry_count'] = 1 + len(resolver_registries)
        if production.get('scheduled_tail') is True:
            receipt['scheduled_tail'] = True
        receipt['peak_process_limit'] = 2
        receipt['allocated_bytes'] = allocated_bytes(work)
    partial = work / 'receipt.partial'
    started = monotonic()
    partial.write_text(json.dumps(receipt, indent=2) + '\n')
    partial.replace(work / 'receipt.json')
    receipt['receipt_write_seconds'] = round(monotonic() - started, 3)
    return receipt


def current_registry(root, generation, fingerprint, requests):
    if not HEX64.fullmatch(generation) and not HEX40.fullmatch(generation):
        raise ValueError("Invalid registry generation")
    current = json.loads((root / "maintenance/general-feed.json").read_text())["active"]
    if current != generation:
        raise ValueError("Registry generation is no longer active")
    census = root / "registry-current" / generation / "registry.jsonl"
    eligible = set()
    requested = {tuple(target[key] for key in ("name", "uuid", "version", "tree"))
                 for row in requests for target in (row, *row.get("dependency_pins", ()))}
    registry = None
    with census.open() as stream:
        for record in map(json.loads, stream):
            for registration in record["registrations"]:
                if registration["registry"]["uuid"] != GENERAL:
                    continue
                metadata = registration["registry"]
                if metadata["sha256"] != fingerprint or (registry and metadata != registry):
                    raise ValueError("Current General registry fingerprint differs")
                registry = metadata
                for name, uuid, version, tree in requested:
                    release = registration["versions"].get(version, {})
                    if (name, uuid) == (record["name"], record["uuid"]) and not release.get("yanked") and release.get("git-tree-sha1") == tree:
                        eligible.add((name, uuid, version, tree))
    if not registry or eligible != requested:
        raise ValueError("Requested sources lack exact non-yanked current General coordinates")
    return registry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data', type=Path)
    parser.add_argument('scratch', type=Path)
    parser.add_argument('cohort', type=Path)
    parser.add_argument('--registry-sha256', required=True)
    parser.add_argument('--registry-generation', help='Use a pinned active Sandia General registry and validate every target.')
    parser.add_argument('--wait-for-slot', action='store_true', help='Wait for the local census lock.')
    parser.add_argument('--fetch', action='store_true')
    parser.add_argument('--archive-cache', action='append', type=Path, default=[])
    parser.add_argument('--per-request', action='store_true')
    args = parser.parse_args()
    root, scratch = args.data.resolve(), args.scratch.resolve()
    cohort = json.loads(args.cohort.read_text())
    execution_directory = root / 'build-census/offline-general/execution'
    execution_run = (args.registry_generation and HEX64.fullmatch(args.registry_generation)
                     and scratch == execution_directory / args.registry_generation)
    if not (scratch.is_relative_to(root / 'maintenance') or execution_run) or not (root / 'SPACE_READY').is_file():
        parser.error('Sandia maintenance or an exact execution directory, and SPACE_READY required')
    archive_caches = [path.resolve() for path in args.archive_cache]
    if any(not path.is_relative_to(root) or not path.is_dir() for path in archive_caches):
        parser.error('Archive caches must be directories on Sandia Julia storage')
    if not HEX64.fullmatch(args.registry_sha256) or not 1 <= len(cohort) <= 8:
        parser.error('A pinned registry fingerprint and a cohort of at most eight requests are required')
    for row in cohort:
        phases = row.get('phases', ['install', 'precompile', 'load'])
        if phases != [phase for phase in ('install', 'precompile', 'load') if phase in phases]:
            parser.error('Unsupported requested execution phases')
        pins = row.get('dependency_pins', [])
        if (len(pins) > 4 or len({pin["uuid"] for pin in pins}) != len(pins)
                or any(pin['uuid'] == row['uuid'] for pin in pins)):
            parser.error('Execution requires at most four distinct dependency pins per root')
        if pins and not args.registry_generation:
            parser.error('Dependency pins require an exact active registry generation')
        for request in (row, *pins):
            if (not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', request['name'])
                    or str(UUID(request['uuid'])) != request['uuid'] or not HEX40.fullmatch(request['tree'])
                    or not re.fullmatch(r'[0-9][A-Za-z0-9.+-]{0,62}', request['version'])):
                parser.error('Invalid exact release coordinates')
    with (root / 'build-census/census.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if args.wait_for_slot else fcntl.LOCK_NB))
        if julia_count() or shutil.disk_usage(root).free < STOP_AT + SOURCE_BUDGET:
            parser.error('Julia slot or Sandia reserve unavailable')
        work = Path(tempfile.mkdtemp(prefix='capsules-', dir=scratch)).resolve()
        print(work, flush=True)
        registry = current_registry(root, args.registry_generation, args.registry_sha256, cohort) if args.registry_generation else None
        result = run(root, work, cohort, args.registry_sha256, args.fetch, not args.per_request, archive_caches, registry)
        print(result['completed'])


if __name__ == '__main__':
    main()
