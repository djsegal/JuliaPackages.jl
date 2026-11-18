# Series variant: newest patch of each (major, minor) series.
# Over-approximate the source trees pending Tier 1 roots may need: every registry
# package reachable through any version's Deps.toml, at any version found in the
# local store, plus each reachable package's newest version and each root's tree.
import tarfile, tomllib, os, sys, json, re
root, plan_path, out = sys.argv[1:]
plan = json.load(open(plan_path))
store = {f.split('.')[0]: f for f in os.listdir(root + '/release-trees') if re.fullmatch(r'[0-9a-f]{40}\.tar\.(gz|zst)', f)}
def vkey(v): return tuple(int(x) if x.isdigit() else -1 for x in re.split(r'[.+-]', v))
versions, deps, names = {}, {}, {}
for entry in plan['registries'].values():
    t = tarfile.open(root + '/raw/registries/' + os.path.basename(entry['archive']))
    files = {m.name: t.extractfile(m).read() for m in t if m.isfile() and m.name.endswith(('/Versions.toml', '/Package.toml', '/Deps.toml'))}
    for n, b in files.items():
        if not n.endswith('/Package.toml'):
            continue
        d = n[:-len('Package.toml')]
        pkg = tomllib.loads(b.decode())
        u = pkg['uuid']; names[u] = pkg['name']
        if d + 'Versions.toml' in files:
            vs = tomllib.loads(files[d + 'Versions.toml'].decode())
            versions.setdefault(u, {}).update({v: x['git-tree-sha1'] for v, x in vs.items() if not x.get('yanked')})
        if d + 'Deps.toml' in files:
            for section in tomllib.loads(files[d + 'Deps.toml'].decode()).values():
                deps.setdefault(u, set()).update(section.values())
rows = [r for c in plan['chunks'] for s in c for r in s['rows']]
seen, todo = set(), [r['uuid'] for r in rows]
while todo:
    u = todo.pop()
    if u in seen: continue
    seen.add(u); todo.extend(deps.get(u, ()))
want = {}
for u in seen:
    vs = versions.get(u, {})
    for v, tree in vs.items():
        if tree in store: want[tree] = dict(uuid=u, name=names.get(u), version=v, tree=tree, local=store[tree])
    series = {}
    for v in vs:
        k = vkey(v)
        series.setdefault(k[:2], []).append(v)
    for group in series.values():
        v = max(group, key=vkey); tree = vs[v]
        want.setdefault(tree, dict(uuid=u, name=names.get(u), version=v, tree=tree, local=store.get(tree)))
for r in rows:
    want.setdefault(r['tree'], dict(uuid=r['uuid'], name=r.get('name'), version=r.get('version'), tree=r['tree'], local=store.get(r['tree'])))
local = [w for w in want.values() if w['local']]
size = sum(os.path.getsize(root + '/release-trees/' + w['local']) for w in local)
print(f'closure_packages={len(seen)} trees={len(want)} local={len(local)} local_gib={size/2**30:.2f} fetch={len(want)-len(local)}')
json.dump(sorted(want.values(), key=lambda w: w['tree']), open(out, 'w'), indent=0)
