#!/usr/bin/env python3
"""Verify annotated publisher tags for the current registered release tree."""

import argparse
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
from heapq import nsmallest
import json
from pathlib import Path
import re
from shutil import disk_usage
import subprocess
import tomllib
from urllib.parse import quote

from recover_release_trees import normalized_repository
from storage_guard import STOP_AT

PROJECTION = Path('raw/registered-release-tags.json')
CURSOR = Path('maintenance/registered-release-tag-cursor')
HEX40 = re.compile(r'[a-f0-9]{40}')


def registration_scope(package, registration):
    version = package.get('latest_version')
    release = registration.get('versions', {}).get(version, {})
    tree = release.get('git-tree-sha1') or ''
    repository = normalized_repository(registration.get('repository'))
    subdir = registration.get('subdir') or ''
    valid_subdir = not subdir or re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', subdir)
    if (not version or not re.fullmatch(r'\d[\w.+-]{0,62}', version) or release.get('yanked')
            or not HEX40.fullmatch(tree) or not repository.startswith('https://')
            or not valid_subdir
            or any(part in {'.', '..'} for part in subdir.split('/'))):
        return None
    return {'uuid': package['uuid'], 'name': package['name'], 'registry': registration['registry']['uuid'],
            'version': version, 'tree': tree, 'repository': repository, 'subdir': subdir}


def candidates(package):
    rows = [scope for row in package.get('registrations', ()) if (scope := registration_scope(package, row))]
    locations = {(row['repository'].casefold(), row['subdir'], row['tree']) for row in rows}
    return rows if len(locations) == 1 else []


def safe_tags(scope):
    version, name = scope['version'], scope['name']
    return (f'{name}-v{version}', f'{name}-{version}', f'{name}/v{version}', f'v{version}', version)


def accepted(package, evidence):
    if not isinstance(evidence, dict) or not any(all(evidence.get(key) == value for key, value in scope.items())
                                                 for scope in candidates(package)):
        return None
    if any((row['registry'], row['version'], row['tree']) ==
           (evidence['registry'], evidence['version'], evidence['tree']) for row in package.get('release_identity_conflicts', ())):
        return None
    objects = (evidence.get(key) for key in ('tag_object', 'commit', 'project_blob'))
    if evidence.get('tag') not in safe_tags(evidence) or not all(isinstance(oid, str) and HEX40.fullmatch(oid) for oid in objects):
        return None
    try:
        if datetime.fromisoformat(evidence.get('tagged_at', '')).tzinfo is None:
            return None
    except (TypeError, ValueError):
        return None
    return evidence


def verify(root, scope):
    repository = scope['repository']
    mirror = root / 'repos' / f'{sha256(repository.encode()).hexdigest()}.git'
    if not mirror.is_dir() or (mirror / 'objects/info/alternates').exists() or any((mirror / 'objects/pack').glob('*.promisor')):
        return None
    command = ['git', '--no-replace-objects', '--no-lazy-fetch', '-C', mirror]

    def git(*args):
        reply = subprocess.run([*command, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=6)
        return reply.stdout.strip() if not reply.returncode else ''

    if (normalized_repository(git('config', '--local', '--get', 'remote.origin.url')) != repository
            or git('rev-parse', '--is-bare-repository', '--is-shallow-repository') != 'true\nfalse'):
        return None
    verified = []
    for tag in safe_tags(scope):
        ref = f'refs/tags/{tag}'
        fields = git('for-each-ref', '--count=1', '--format=%(refname)%09%(objecttype)%09%(objectname)%09%(taggerdate:iso-strict)', ref).split('\t')
        if len(fields) != 4 or fields[:2] != [ref, 'tag']:
            continue
        _, _, oid, tagged = fields
        subdir = scope['subdir']
        # Peel the exact inspected object, even if the mirror refresh moves its ref concurrently.
        commit = git('rev-parse', '--verify', f'{oid}^{{commit}}')
        if not commit or git('rev-parse', '--verify', f'{commit}:{subdir}' if subdir else f'{commit}^{{tree}}') != scope['tree']:
            continue
        for filename in ('JuliaProject.toml', 'Project.toml'):
            project_ref = f'{scope["tree"]}:{filename}'
            if git('cat-file', '-t', project_ref) == 'blob':
                break
        else:
            continue
        if not 0 < int(git('cat-file', '-s', project_ref)) <= 150_000:
            continue
        project = tomllib.loads(git('show', project_ref))
        if tuple(project.get(key) for key in ('uuid', 'name', 'version')) != tuple(scope[key] for key in ('uuid', 'name', 'version')):
            continue
        timestamp = datetime.fromisoformat(tagged).astimezone(timezone.utc).isoformat()
        proof = dict(scope, tag=tag, tag_object=oid, tagged_at=timestamp, commit=commit,
                     project_blob=git('rev-parse', '--verify', project_ref), project_path=filename)
        if repository.startswith('https://github.com/'):
            proof['publisher_source'] = f'{repository}/tree/{commit}' + (f'/{quote(subdir)}' if subdir else '')
        verified.append(proof)
    if len({(row['commit'], row['tagged_at']) for row in verified}) == 1:
        return verified[0]


def read_projection(root):
    path = root / PROJECTION
    return json.loads(path.read_text()) if path.is_file() else {}


def replace_text(path, contents):
    temporary = path.with_suffix('.partial')
    temporary.write_text(contents)
    temporary.replace(path)


def refresh(root, limit, requested):
    if disk_usage(root).free < STOP_AT:
        return
    catalog = root / 'catalog.jsonl'
    if not catalog.is_file():
        return
    with (root / 'maintenance/registered-release-tags.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        cursor_path = root / CURSOR
        after = cursor_path.read_text().strip() if cursor_path.is_file() else ''
        with catalog.open() as stream:
            packages = map(json.loads, stream)
            if requested:
                packages = (package for package in packages if package['uuid'] in requested)
            else:
                packages = (package for package in packages if package['uuid'] > after)
            rows = (scopes[0] for package in packages if (scopes := candidates(package)))
            selection = {row['uuid']: row for row in nsmallest(limit, rows, key=lambda row: row['uuid'])}
        previous = read_projection(root)
        records = dict(previous)
        errors = 0
        for uuid, scope in selection.items():
            try:
                evidence = verify(root, scope)
            except (OSError, ValueError, subprocess.SubprocessError):
                errors += 1
                continue
            if evidence:
                records[uuid] = evidence
            else:
                records.pop(uuid, None)
        if records != previous:
            replace_text(root / PROJECTION, json.dumps(records, sort_keys=True) + '\n')
        if not requested:
            replace_text(cursor_path, (max(selection) if len(selection) == limit else '') + '\n')
        print(json.dumps({'examined': len(selection), 'verified': sum(uuid in records for uuid in selection),
                          'read_errors': errors, 'retained': len(records)}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--limit', type=int, default=64)
    parser.add_argument('--uuid', action='append')
    args = parser.parse_args()
    refresh(args.root, max(1, args.limit), set(args.uuid or ()))
