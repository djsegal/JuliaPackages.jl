#!/usr/bin/env python3
"""Verify exact release files and import bounded parser-only Julia declarations."""
import os
import argparse
import fcntl
from hashlib import sha256
import json
import re
from pathlib import Path
import shutil
import tempfile

from build_census import julia_count
from census_capsule import REVISION, private_env, prepare_job
from census_offline_pilot import PROFILE
from recover_release_trees import COMPRESSED_LIMIT, archive_path, archive_tree, git_object, open_archive, receipt_archive
from storage_guard import STOP_AT, run_guarded


def stage(root, directory, rows):
    files, trees = {}, {}
    for index, row in enumerate(rows):
        tree = row["tree"]
        if not re.fullmatch(r"[a-f0-9]{40}", tree):
            raise ValueError("Invalid archive tree")
        coordinate = (row["uuid"], row["registry"], row["version"], tree)
        if coordinate not in trees:
            store = root / "release-trees"
            proof_path = store / "receipts" / f"{coordinate[0]}-{coordinate[1]}-{tree}.json"
            proof = json.loads(proof_path.read_text()) if proof_path.is_file() else {}
            if proof.get("status") == "verified_exact_tree" and proof.get("version") == coordinate[2]:
                archive = receipt_archive(store, proof)
            else:
                with archive_path(store, tree).open("rb") as stream:
                    archive = stream.read(COMPRESSED_LIMIT + 1)
                if len(archive) > COMPRESSED_LIMIT:
                    archive = None
            if archive is None or archive_tree(archive) != tree:
                raise ValueError(f"{tree}: archive verification failed")
            trees[coordinate] = archive
        with open_archive(trees[coordinate]) as archive:
            member, = [item for item in archive.getmembers()
                       if item.isfile() and item.name.removeprefix("./") == row["path"]]
            if member.size > 200_000:
                raise ValueError(f"{row['path']}: file exceeds parser limit")
            body = archive.extractfile(member).read()
        if sha256(body).hexdigest() != row["bytes_sha256"] or git_object(b"blob", body).hex() != row["blob"]:
            raise ValueError(f"{row['path']}: file verification failed")
        path = directory / f"{index}.jl"
        path.write_bytes(body)
        files[str(path)] = (row, body)
    return files


def passages(log, files):
    seen = set()
    for line in log.read_text().splitlines():
        bits = line.split("\t")
        if len(bits) == 2:
            if bits[0] not in files or not bits[1].isdecimal():
                raise ValueError("JuliaSyntax parse did not complete")
            seen.add(bits[0])
            continue
        path, kind, declaration_line, start, end, symbol = bits
        if kind not in {"function", "type", "public"}:
            continue
        row, body = files[path]
        start, end = int(start), int(end)
        if not (0 <= start < end <= len(body)):
            raise ValueError("Invalid JuliaSyntax span")
        excerpt = body[start:end].decode()
        first_line = body.count(b"\n", 0, start) + 1
        if int(declaration_line) > first_line:
            raise ValueError("Invalid JuliaSyntax declaration line")
        yield {**row, "kind": "public" if kind == "public" else "declaration", "symbol": symbol or None, "excerpt": excerpt,
               "first_line": first_line, "last_line": first_line + excerpt.count("\n"),
               "start_byte": start, "end_byte": end, "source_scope": "exact_local_archive",
               "parser": {"name": "Base.JuliaSyntax", "julia_revision": REVISION, "kind": kind},
               "sha256": sha256(body[start:end]).hexdigest()}
    if seen != files.keys():
        raise ValueError("Parser results are incomplete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    rows = json.loads(args.input.read_text())
    if not (root.is_relative_to(Path(os.environ.get("JULIAPACKAGES_DATA", "data")).resolve()) and 0 < len(rows) <= 16):
        parser.error("Use JULIAPACKAGES_DATA and at most 16 exact file coordinates")
    with (root / "build-census/census.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if julia_count() or shutil.disk_usage(root).free < STOP_AT:
            raise RuntimeError("Julia slot or disk reserve unavailable")
        work = Path(tempfile.mkdtemp(prefix="syntax-", dir=root / "tmp"))
        job = prepare_job(work, "job")
        sealed = work / "sealed"
        sealed.mkdir()
        files = stage(root, sealed, rows)
        script = sealed / "parse.jl"
        shutil.copyfile(Path(__file__).with_suffix(".jl"), script)
        julia = root / "toolchains/julia-1.13.5"
        command = ["/usr/bin/sandbox-exec", "-D", f"JOB_DIR={job}", "-D", f"SOURCE_DIR={sealed}",
                   "-D", f"JULIA_ROOT={julia}", "-f", PROFILE, julia / "bin/julia",
                   "--startup-file=no", "--compiled-modules=existing", "--pkgimages=existing",
                   "--color=no", script, *files]
        log = work / "parser.tsv"
        with log.open("x") as output:
            result = run_guarded(command, root, 25, log=output, julia_count=julia_count, cwd=job,
                                 env=private_env(job, shipped=julia / "share/julia"))
        if result != "verified":
            raise RuntimeError(f"Parser guard returned {result}. See {log}")
        rows = list(passages(log, files))
        output = work / "passages.jsonl"
        output.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        print(json.dumps({"path": str(output), "files": len(files), "spans": len(rows),
                          "sha256": sha256(output.read_bytes()).hexdigest()}))


if __name__ == "__main__":
    main()
