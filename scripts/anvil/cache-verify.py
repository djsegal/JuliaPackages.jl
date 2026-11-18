#!/usr/bin/env python3
"""Move tree-verified archives from <cache>.incoming into <cache>. Run in a Slurm job at the pin.

Usage: python3 -I scripts/anvil/cache-verify.py <bin dir> <census-inputs dir>
Prints "tree_ok|tree_bad <sha256> <file>" per archive. Only archives whose Git tree hash
matches their name and that fit the census 64 MiB limit enter the cache.
"""
import hashlib
import os
import sys
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, sys.argv[1])
from recover_release_trees import archive_tree  # noqa: E402

ROOT = sys.argv[2]


def check(name):
    path = f"{ROOT}/release-trees.incoming/{name}"
    data = open(path, "rb").read()
    try:
        ok = len(data) <= 64 << 20 and archive_tree(data) == name.split(".")[0]
    except Exception:
        ok = False
    if ok:
        os.replace(path, f"{ROOT}/release-trees/{name}")
    return "tree_ok" if ok else "tree_bad", hashlib.sha256(data).hexdigest(), name


if __name__ == "__main__":
    names = sorted(n for n in os.listdir(f"{ROOT}/release-trees.incoming") if n.endswith(".tar.gz"))
    # A dead worker raises BrokenProcessPool instead of hanging like multiprocessing.Pool (job 126083).
    with ProcessPoolExecutor(4) as pool:
        for row in pool.map(check, names, chunksize=10):
            print(*row, flush=True)
