#!/usr/bin/env python3
"""Validate the ordered shard 8-f batches and their progress receipt."""

import argparse
from collections import Counter
import gzip
from hashlib import file_digest
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from uuid import UUID

LANE = Path(__file__).resolve().parent
DATA = LANE.parents[1]
SANDIA = Path("${JULIAPACKAGES_DATA}")
FROZEN_CATALOG = SANDIA / "snapshots/e79003d2207f4b00538e9706108a1c3e33f82124af27678bc3e07c6b43d31c29/catalog.jsonl.gz"
FROZEN_REQUESTS = SANDIA / "raw/pkgserver/sha256-c4dcba3affd4a91110ce9d0d93b4c39cfb4385aa3a96ad871e0d81b937ef8715.csv.gz"
SUPPLEMENT_CATALOG = SANDIA / "snapshots/37c9317071fb6324e5d6412491414d3547ef56fdc1f6dc98ec6fe56af3a3bc10/catalog.jsonl.gz"
SUPPLEMENT_REQUESTS = SANDIA / "raw/pkgserver/sha256-64a7d4df2b1df2586b5d7883cf5d85932eebf6a3efbb6b79a8aa5fdb3cc74025.csv.gz"
LABEL_FIELDS = {"category", "subcategory", "confidence", "method", "source", "revision", "rationale"}
CONFIDENCES = {"high", "medium", "low"}
SOURCE_LINE = re.compile(r"#L[1-9]\d*(?:-L[1-9]\d*)?$")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_text())


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def scope(catalog, downloads, holdouts):
    frozen = read_json(holdouts)
    excluded = set(frozen if isinstance(frozen, list) else (
        uuid for group in frozen.values() for uuid in group
    ))
    requests = read_json(downloads)["counts"]
    inventory = []
    excluded_here = []
    catalog_hash = sha256()
    open_catalog = gzip.open if catalog.suffix == ".gz" else open
    with open_catalog(catalog, "rb") as stream:
        for line in stream:
            catalog_hash.update(line)
            row = json.loads(line)
            uuid = row["uuid"]
            if uuid[0] in "89abcdef":
                if uuid in excluded:
                    excluded_here.append(uuid)
                else:
                    inventory.append([uuid, row["name"]])
    inventory.sort(key=lambda pair: (-requests.get(pair[0], 0), pair[1].casefold(), pair[0]))
    require(len({uuid for uuid, _ in inventory}) == len(inventory), "duplicate catalog UUID")
    return dict(catalog_sha256=catalog_hash.hexdigest(), downloads_sha256=digest(downloads),
                holdouts_sha256=digest(holdouts), excluded=sorted(excluded_here), ordered=inventory)


def archived_scope(catalog, requests, holdouts):
    with TemporaryDirectory(prefix="shard-8-f-downloads-") as directory:
        downloads = Path(directory) / "downloads.json"
        script = DATA.parent / "bin/package_downloads.py"
        subprocess.run([sys.executable, script, requests, downloads],
                       check=True, stdout=subprocess.DEVNULL)
        return scope(catalog, downloads, holdouts)


def production_scope(catalog, holdouts, downloads=None):
    primary = (archived_scope(catalog, FROZEN_REQUESTS, holdouts) if downloads is None
               else scope(catalog, downloads, holdouts))
    closing = archived_scope(SUPPLEMENT_CATALOG, SUPPLEMENT_REQUESTS, holdouts)
    original = {uuid for uuid, _ in primary["ordered"]}
    additions = [entry for entry in closing["ordered"] if entry[0] not in original]
    primary["ordered"].extend(additions)
    primary["excluded"] = sorted(set(primary["excluded"]) | set(closing["excluded"]))
    primary["supplement"] = dict(
        catalog_sha256=closing["catalog_sha256"],
        downloads_sha256=closing["downloads_sha256"],
        uuids=[uuid for uuid, _ in additions],
    )
    return primary


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_record(row, taxonomy):
    uuid = row["uuid"]
    require(str(UUID(uuid)) == uuid and uuid[0] in "89abcdef", "invalid shard UUID")
    labels = row.get("labels")
    require(isinstance(labels, list), "invalid labels")
    if not labels:
        review = row.get("review")
        require(isinstance(review, dict), "missing hold")
        state = review.get("state")
        if state == "insufficient_evidence":
            require(isinstance(review.get("attempts"), dict) and bool(review["attempts"]), "missing evidence attempts")
        elif state == "judge_failed":
            require(all(nonempty(review.get(field)) for field in ("initial_error", "retry_error")),
                    "failed judgment lacks both parse errors")
        else:
            require(state == "pending_taxonomy", "invalid hold state")
            require(all(nonempty(review.get(field)) for field in ("source", "revision", "rationale"))
                    and SOURCE_LINE.search(review["source"]), "taxonomy hold lacks a cited rationale")
        return state
    require("review" not in row, "labeled record has a hold")
    pairs = set()
    nonhigh = Counter()
    for label in labels:
        require(isinstance(label, dict) and all(nonempty(label.get(field)) for field in LABEL_FIELDS), "incomplete label")
        pair = label["category"], label["subcategory"]
        require(pair[1] in taxonomy.get(pair[0], ()) and pair[1] != "Binary artifacts" and pair not in pairs,
                "invalid or duplicate topical pair")
        pairs.add(pair)
        level = label["confidence"]
        require(level in CONFIDENCES and label["method"] == "astra_evidence_review"
                and SOURCE_LINE.search(label["source"]), "invalid label confidence, method, or citation")
        if level != "high":
            nonhigh[pair[0]] += 1
    subjects = Counter(subject for subject, _ in pairs)
    require(all(subjects[subject] == 1 for subject in nonhigh), "extra sibling lacks high confidence")
    return "labeled"


def batch_records(paths, inventory, taxonomy):
    records = {}
    for number, path in enumerate(paths, 1):
        require(path.name == f"batch-{number:03}.jsonl", f"unexpected batch {path}")
        batch = path.read_text().splitlines()
        require(1 <= len(batch) <= 50, f"wrong batch size in {path}")
        for line, text in enumerate(batch, 1):
            try:
                row = json.loads(text)
                uuid = row["uuid"]
                require(uuid in inventory and inventory[uuid] == row["name"], "outside frozen cohort")
                require(uuid not in records, "duplicate UUID")
                records[uuid] = row, validate_record(row, taxonomy)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"{path}:{line}: {error}") from error
    return records


def lane_state(plan, batches=None):
    taxonomy = tomllib.loads((DATA / "taxonomy.toml").read_text())["subjects"]
    inventory = dict(plan["ordered"])
    paths = sorted(LANE.glob("batch-*.jsonl")) if batches is None else batches
    own = batch_records(paths, inventory, taxonomy)
    supplement = plan.get("supplement")
    supplemental_ids = set(supplement["uuids"]) if supplement else set()
    peer_inventory = {uuid: name for uuid, name in inventory.items() if uuid not in supplemental_ids}
    peer = batch_records(sorted((LANE.parent / "1391l").glob("batch-*.jsonl")), peer_inventory, taxonomy)
    require(not own.keys() & peer.keys(), "duplicate UUID across rollout lanes")
    head = [uuid for uuid in inventory if uuid not in peer]
    tail = [uuid for uuid in reversed(peer_inventory) if uuid not in own]
    require(list(own) == head[:len(own)], "head batches differ from frozen queue order")
    require(list(peer) == tail[:len(peer)], "tail batches differ from frozen queue order")
    states = Counter(state for _, state in own.values())
    confidence = Counter(label["confidence"] for row, _ in own.values() for label in row["labels"])
    pending = head[len(own):]
    processed = len(own)
    receipt = dict(catalog_sha256=plan["catalog_sha256"], downloads_sha256=plan["downloads_sha256"],
                   holdouts_sha256=plan["holdouts_sha256"], catalog_shard=len(inventory) + len(plan["excluded"]),
                   holdouts=len(plan["excluded"]), batches=len(paths), processed=processed,
                   peer_processed=len(peer), overlap=0, pending=len(pending), done=states["labeled"],
                   insufficient=states["insufficient_evidence"], pending_taxonomy=states["pending_taxonomy"],
                   judge_failed=states["judge_failed"], confidence=dict(sorted(confidence.items())))
    if supplement:
        receipt["supplement"] = supplement
    return receipt, pending


def validate(plan, batches=None):
    return lane_state(plan, batches)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=FROZEN_CATALOG)
    parser.add_argument("--downloads", type=Path, help="Override the frozen download summary")
    parser.add_argument("--holdouts", type=Path, default=SANDIA / "maintenance/labeling-1377b/sample-ids.json")
    parser.add_argument("--complete", action="store_true")
    args = parser.parse_args()
    plan = production_scope(args.catalog, args.holdouts, args.downloads)
    expected = validate(plan)
    recorded = read_json(LANE / "progress.json")
    # Tail batches can land between head checkpoints.
    peer_at_checkpoint = recorded["peer_processed"]
    require(0 <= peer_at_checkpoint <= expected["peer_processed"], "invalid peer checkpoint")
    expected_at_checkpoint = dict(expected, peer_processed=peer_at_checkpoint,
                                  pending=expected["pending"] + expected["peer_processed"] - peer_at_checkpoint)
    require(expected_at_checkpoint == recorded, "progress receipt does not match the batches")
    if args.complete:
        require(expected["pending"] == 0, "shard still has pending UUIDs")
        require(len(list(LANE.glob("gold-*.json"))) == expected["processed"] // 5000, "missing periodic gold receipt")
    print(json.dumps(expected, sort_keys=True))


if __name__ == "__main__":
    main()
