#!/usr/bin/env python3
"""Cache README evidence at public GitHub repository revisions."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import time

from github_catalog import fetch, github_repo, matching_metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    records = {}
    for page in sorted(args.metadata.glob("*.json"), key=lambda path: (path.stat().st_mtime_ns, path.name)):
        for name, record in json.loads(page.read_text()).items():
            if matching_metadata(name, record) and record["defaultBranchRef"]:
                records[record["nameWithOwner"]] = record
    queue = []
    for name, record in records.items():
        revision = record["defaultBranchRef"]["target"]["oid"]
        key = hashlib.sha256(f"{name}@{revision}".encode()).hexdigest()
        path = args.cache / f"{key}.json"
        if not path.exists():
            queue.append((name, revision, path))
    queue = queue[:args.limit]
    for offset in range(0, len(queue), 25):
        if shutil.disk_usage(args.cache).free < 50_100_000_000:
            raise OSError("Sandia is at the catalog storage floor")
        batch = queue[offset:offset + 25]
        queries = []
        for index, (name, revision, _) in enumerate(batch):
            owner, repo = map(json.dumps, name.split("/"))
            queries.append(f"""r{index}: repository(owner:{owner}, name:{repo}) {{
              isPrivate url
              markdown: object(expression:"{revision}:README.md") {{ ... on Blob {{ text oid byteSize }} }}
              lowercaseMarkdown: object(expression:"{revision}:readme.md") {{ ... on Blob {{ text oid byteSize }} }}
              titlecaseMarkdown: object(expression:"{revision}:Readme.md") {{ ... on Blob {{ text oid byteSize }} }}
              plain: object(expression:"{revision}:README") {{ ... on Blob {{ text oid byteSize }} }}
              rst: object(expression:"{revision}:README.rst") {{ ... on Blob {{ text oid byteSize }} }}
            }}""")
        results = fetch(queries)
        for index, (name, revision, path) in enumerate(batch):
            row = results.get(f"r{index}")
            result = {"repository": name, "revision": revision, "status": "missing"}
            if row and row["isPrivate"] is False and github_repo(row["url"]) == name.lower():
                for key, filename in (("markdown", "README.md"), ("lowercaseMarkdown", "readme.md"),
                                      ("titlecaseMarkdown", "Readme.md"), ("plain", "README"), ("rst", "README.rst")):
                    evidence = row.get(key)
                    if evidence and evidence["text"] is not None:
                        result.update(status="observed", source=f'{row["url"]}/blob/{revision}/{filename}',
                                      oid=evidence["oid"], byte_size=evidence["byteSize"],
                                      text=evidence["text"][:150_000])
                        break
            partial = path.with_suffix(".partial")
            partial.write_text(json.dumps(result, ensure_ascii=False))
            partial.replace(path)
        time.sleep(1)


if __name__ == "__main__":
    main()
