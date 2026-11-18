# From harvested receipts, list blocked publisher-source trees plus every version in the
# newest three (major, minor) series of each blocked package. Output: "uuid tree" lines.
import glob, json, os, re, sys, tarfile, tomllib
root, plan_path, harvest, present_path, out = sys.argv[1:]
def vkey(v): return tuple(int(x) if x.isdigit() else -1 for x in re.split(r'[.+-]', v))
blocked = {}
for f in glob.glob(harvest + '/*/outputs/census/*/shard-*/receipt.json'):
    for r in json.load(open(f))['results']:
        b = r.get('blocked_archive') or {}
        if r.get('reason_code') == 'archive_unavailable' and b.get('kind') == 'publisher_source':
            blocked[b['source'].split('/')[-1]] = b['source'].split('/')[-2]
uuids = set(blocked.values())
want = {(u, t) for t, u in blocked.items()}
plan = json.load(open(plan_path))
for entry in plan['registries'].values():
    t = tarfile.open(root + '/raw/registries/' + os.path.basename(entry['archive']))
    files = {m.name: m for m in t if m.isfile() and m.name.endswith(('/Package.toml', '/Versions.toml'))}
    for n, m in files.items():
        if not n.endswith('/Package.toml'): continue
        u = tomllib.loads(t.extractfile(m).read().decode())['uuid']
        v = n[:-len('Package.toml')] + 'Versions.toml'
        if u not in uuids or v not in files: continue
        vs = {k: x['git-tree-sha1'] for k, x in tomllib.loads(t.extractfile(files[v]).read().decode()).items() if not x.get('yanked')}
        top = sorted({vkey(k)[:2] for k in vs})[-3:]
        want |= {(u, tree) for k, tree in vs.items() if vkey(k)[:2] in top}
present = set(open(present_path).read().split())
rows = sorted((u, t) for u, t in want if t not in present)
open(out, 'w').writelines(f'{u} {t}\n' for u, t in rows)
print(f'blocked_trees={len(blocked)} packages={len(uuids)} fetch={len(rows)}')
