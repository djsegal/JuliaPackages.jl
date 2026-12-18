#!/usr/bin/env python3
"""Integrate reviewed topical judgments for an exact catalog, or judge gaps first."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from fcntl import flock, LOCK_EX
import gzip
from hashlib import file_digest, sha256
import io
import json
import os
import random
from pathlib import Path
import re
import shutil
import tarfile
from tempfile import mkdtemp
import subprocess
import tomllib
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen
from uuid import UUID

import review_label as astra
from fetch_label_evidence import package_storage
from label_queue import release_packets
from recover_release_trees import git_object
from registry_census import public_url

DATA = astra.ROOT / "data"
SHARDS = DATA / "label-shards"
OUTPUT = SHARDS / "1392"
STRICT_COVERAGE = SHARDS / "1394/coverage.json"
REVIEW_METHODS = {
    "readme_review", "package_evidence_review", "metadata_only_review",
    "checked_upstream_archive_1377h", "astra_evidence_review",
}
HOLDS = {"pending_taxonomy", "no_public_description"}


def rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as stream:
        yield from (json.loads(line) for line in stream if line.strip())


def index(path):
    result = {}
    for row in rows(path):
        uuid = row["uuid"]
        if uuid in result or uuid != str(UUID(uuid)):
            raise ValueError(f"{path}: duplicate or invalid UUID {uuid}")
        result[uuid] = row
    return result


def catalog_digest(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def write_jsonl(path, records):
    partial = path.with_suffix(".partial")
    with partial.open("w") as stream:
        for record in records:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    partial.replace(path)


def batches(directory, pattern="batch-*.jsonl"):
    for path in sorted(directory.glob(pattern)):
        for row in index(path).values():
            yield path, row


def method_is_review(method):
    return method in REVIEW_METHODS or method.startswith("reviewed_package_purpose_")


def verified(row):
    return (all(label["method"] == "astra_evidence_review" for label in row["labels"])
            if row["labels"] else row.get("review", {}).get("state")
            in {"insufficient_evidence", *HOLDS})


def earlier(left, right):
    def introduced(path):
        return subprocess.check_output(
            ["git", "log", "--diff-filter=A", "--format=%ct %H", "--", str(path)],
            cwd=astra.ROOT, text=True,
        ).splitlines()[-1].split()
    a, b = introduced(left), introduced(right)
    for first, second, path in ((a, b, left), (b, a, right)):
        if subprocess.run(["git", "merge-base", "--is-ancestor", first[1], second[1]],
                          cwd=astra.ROOT).returncode == 0:
            return path
    return left if a < b else right


def eligible(legacy):
    production = {}
    for shard in ("1391a", "1391i", "1391l"):
        for path, row in batches(SHARDS / shard):
            if verified(row):
                old = production.get(row["uuid"])
                if old is None or earlier(old[0], path) == path:
                    production[row["uuid"]] = path, row
    resolutions = {row["uuid"]: row for _, row in batches(SHARDS / "1391n")}
    result = {}
    for uuid, row in index(legacy).items():
        if "judgment" in row:
            continue
        labels = [label for label in row["labels"] if method_is_review(label["method"])]
        if labels or method_is_review(row.get("review", {}).get("method") or ""):
            result[uuid] = {**row, "labels": labels}
    for uuid, (_, row) in production.items():
        resolution = resolutions.get(uuid)
        if resolution and not row["labels"] and not resolution["labels"]:
            row = {**row, "review": {**row["review"], **resolution["review"]}}
        result[uuid] = row
    for uuid, row in resolutions.items():
        if any(label["method"] == "package_evidence_review" for label in row["labels"]):
            result[uuid] = row
    for _, row in batches(OUTPUT, "batch-gap-*.jsonl"):
        if not verified(row):
            raise ValueError(f"Invalid gap judgment for {row['uuid']}")
        result.setdefault(row["uuid"], row)
    return result


def normalize(row):
    if row["labels"]:
        if row.get("review", {}).get("state") in {"reviewed", "labeled"}:
            return row
        return {key: value for key, value in row.items() if key != "review"}
    review = row["review"]
    if review["state"] not in HOLDS:
        review = {**review, "state": "no_public_description"}
    return {**row, "review": review}


def document(evidence, source, revision, text):
    for number, line in enumerate(text.splitlines()[:100], 1):
        line = line.strip()
        if line and len(line) <= 900 and not line.startswith(("<!--", "![", "[![", "```", "<img")):
            evidence.append(dict(source=f"{source}#L{number}", revision=revision, text=line))


def publisher_documents(package, evidence):
    # Read package-local files at the catalog's pinned publisher revision.
    repo = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?",
                        package.get("repository") or "", re.I)
    target = ((package.get("forge") or {}).get("defaultBranchRef") or {}).get("target") or {}
    revision = target.get("oid") or ""
    if not repo or not re.fullmatch(r"[a-f\d]{40}", revision):
        return {"publisher": "no pinned GitHub origin"}
    origin = repo[1]
    subdir = package.get("subdir")
    result = {}
    for path in ("README.md", "README.rst", "README", "docs/src/index.md", "docs/index.md"):
        path = quote(f"{subdir}/{path}" if subdir else path, safe="/")
        source = f"https://github.com/{origin}/blob/{revision}/{path}"
        try:
            with urlopen(f"https://raw.githubusercontent.com/{origin}/{revision}/{path}", timeout=15) as stream:
                raw = stream.read(150_001)
            if len(raw) > 150_000:
                result[path] = "size limit"
                continue
            document(evidence, source, git_object(b"blob", raw).hex(), raw.decode())
            result[path] = "retrieved"
        except HTTPError as error:
            result[path] = f"HTTP {error.code}"
        except (OSError, URLError, UnicodeError) as error:
            result[path] = type(error).__name__
    return result


def wrapped_attempts(evidence):
    # Identify the exact public upstream, even when its docs cannot qualify
    # a former hold for a topical label.
    text = "\n".join(item["text"] for item in evidence)
    receipts = {}
    git_sources = re.findall(
        r"git repository: https://github.com/([\w.-]+/[\w.-]+?)(?:\.git)? "
        r"\([^\n]*?revision: `([a-f0-9]{40})`\)", text,
    )
    for repo, revision in git_sources[:2]:
        for name in ("README.md", "README.rst", "README"):
            url = f"https://raw.githubusercontent.com/{repo}/{revision}/{name}"
            try:
                with urlopen(url, timeout=12) as stream:
                    body = stream.read(150_001)
                receipts[url] = f"README blob {git_object(b'blob', body).hex()}" if len(body) <= 150_000 else "size limit"
                if body:
                    break
            except HTTPError as error:
                receipts[url] = f"HTTP {error.code}"
            except (OSError, URLError) as error:
                receipts[url] = type(error).__name__
    archives = re.findall(r"compressed archive: (https://\S+) \(SHA256 checksum: `([a-f0-9]{64})`\)", text)
    for url, checksum in archives[:2]:
        if not public_url(url):
            continue
        try:
            with urlopen(url, timeout=12) as stream:
                body = stream.read(2_000_001)
            if len(body) > 2_000_000 or sha256(body).hexdigest() != checksum:
                receipts[url] = "size limit or SHA-256 mismatch"
                continue
            receipts[url] = "verified archive, README missing within scan limits"
            with tarfile.open(fileobj=io.BytesIO(body), mode="r|*") as archive:
                for n, member in enumerate(archive):
                    if n >= 300 or member.size > 2_000_000:
                        break
                    if member.isfile() and re.fullmatch(r"README(?:\.(?:md|rst|txt))?",
                                                        Path(member.name).name, re.I):
                        source = archive.extractfile(member).read()
                        receipts[url] = {"archive_sha256": checksum, "readme": member.name,
                                         "git_blob": git_object(b"blob", source).hex()}
                        break
        except HTTPError as error:
            receipts[url] = f"HTTP {error.code}"
        except (OSError, URLError, tarfile.TarError, EOFError) as error:
            receipts[url] = type(error).__name__
    return receipts or {"status": "no supported pinned upstream source in wrapper README"}


def gap_packet(package, release, catalog, catalog_hash, line):
    evidence = []
    attempts = {"verified_release": bool(release)}
    jll = package["name"].endswith("_jll")
    documents = []
    if release:
        for doc in release["files"]:
            path = doc["path"]
            if not jll and not path.endswith(".jl"):
                source = release["source"] + "?path=" + quote(path, safe="/")
                for line_text in doc["text"].splitlines():
                    number, _, body = line_text.partition(": ")
                    if number.isdigit() and body.strip() and len(body) <= 900:
                        documents.append(dict(source=f"{source}#L{number}", revision=doc["blob"],
                                              text=body.strip()))
    attempts.update(publisher_documents(package, evidence))
    if not release and not evidence and package.get("registrations"):
        status, stored = package_storage(package)
        attempts["julia_storage"] = status
        if stored and not stored["path"].endswith(".jl"):
            path = stored["path"]
            document(evidence, stored["source"] + "?path=" + quote(path, safe="/"),
                     stored["git_blob"], stored["text"])
    if jll:
        attempts["wrapped_documentation"] = wrapped_attempts(evidence)
        evidence = []
    else:
        evidence = documents[:42] + evidence[:42]
        description = (package.get("description_evidence") or {}).get("excerpt")
        if description or not package.get("subdir"):
            description = description or (package.get("forge") or {}).get("description")
        if description:
            evidence.append(dict(source=f"{catalog}#L{line}", revision=catalog_hash,
                                 text="Catalog description: " + description[:600]))
    return dict(uuid=package["uuid"], name=package["name"], evidence=evidence, attempts=attempts)


def judge(packets, taxonomy_text, run, *, rubric=""):
    taxonomy = tomllib.loads(taxonomy_text)["subjects"]
    prompt = astra.render(packets, taxonomy_text + rubric)
    reply = astra.astra(prompt, run)
    records, errors = astra.parse_production(reply, packets, taxonomy, run)
    judgment = dict(method=astra.MODEL, prompt_sha256=sha256(prompt.encode()).hexdigest(),
                    taxonomy_sha256=sha256(taxonomy_text.encode()).hexdigest())
    judgments = dict.fromkeys(records, judgment)
    for packet in packets:
        uuid = packet["uuid"]
        if uuid not in errors:
            continue
        retry = run / f"retry-{uuid}"
        solo = astra.render([packet], taxonomy_text + rubric)
        recovered, failures = astra.parse_production(astra.astra(solo, retry), [packet], taxonomy, retry)
        if failures:
            raise ValueError(f"{retry}: invalid Astra judgment {failures}")
        records.update(recovered)
        judgments[uuid] = {**judgment, "prompt_sha256": sha256(solo.encode()).hexdigest()}
    return [dict(normalize(records[p["uuid"]] if rubric else astra.filter_siblings(records[p["uuid"]])),
                 judgment=judgments[p["uuid"]]) for p in packets]


def verified_prompt():
    receipt = dict(line.split() for line in (SHARDS / "1391h/VERIFIED").read_text().splitlines())
    if (sha256(astra.PROMPT.read_bytes()).hexdigest() != receipt["prompt_sha256"]
            or astra.FILTER_ID != receipt["filter_id"]):
        raise ValueError("Verified prompt or sibling filter changed")
    return receipt


def label_gaps(catalog, packages, known, evidence_root, run_dir, output=OUTPUT, positions=None, *, rubric=""):
    gaps = packages.keys() - known.keys()
    if positions is None:
        print(f"{len(gaps)} gaps across {len(packages)} catalog UUIDs", flush=True)
    else:
        print(f"{len(gaps)} gaps awaiting review", flush=True)
    if not gaps:
        return
    if not os.environ.get("READER_CODEX_HOME", "").strip():
        raise RuntimeError("READER_CODEX_HOME is unset. Automatic account selection is disabled.")
    verified_prompt()
    output.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(mkdtemp(prefix="gaps-", dir=run_dir))
    if positions is None:
        positions = {uuid: n for n, uuid in enumerate(packages, 1) if uuid in gaps}
    catalog_hash = catalog_digest(catalog)
    wanted = [packages[uuid] for uuid in sorted(gaps)]
    taxonomy_text = astra.TAXONOMY.read_text()
    releases, _ = release_packets(catalog, wanted, evidence_root, len(wanted))
    exact = {r["uuid"]: r for r in releases}
    serial = max((int(p.stem.rsplit("-", 1)[1]) for p in output.glob("batch-gap-*.jsonl")), default=0)
    for offset in range(0, len(wanted), 50):
        if shutil.disk_usage(evidence_root).free < 50_000_000_000:
            raise RuntimeError("Sandia free space below 50 GB")
        serial += 1
        stem = f"batch-gap-{serial:03}"
        print(f"Preparing {stem}", flush=True)
        chunk = wanted[offset:offset + 50]
        with ThreadPoolExecutor(max_workers=5) as pool:
            packets = list(pool.map(lambda p: gap_packet(
                p, exact.get(p["uuid"]), catalog, catalog_hash, positions[p["uuid"]]), chunk))
        packet_file = run_dir / f"{stem}-packets.jsonl"
        write_jsonl(packet_file, packets)
        print(f"Submitting {stem} to Astra", flush=True)
        result = judge(astra.load_packets(packet_file), taxonomy_text, run_dir / stem, rubric=rubric)
        write_jsonl(output / f"{stem}.jsonl", result)
        print(f"Saved {len(result)} judgments in {stem}", flush=True)


FILTERS = ("high-only", "high-or-strongest", "distinct-sibling-citations")
RANK = {"high": 0, "medium": 1, "low": 2}


def filtered(labels, rule):
    # Binary packaging is an operational label and is excluded from topical scoring.
    if rule == "baseline":
        return labels
    topical = [label for label in labels if label["subcategory"] != "Binary artifacts"]
    high = [label for label in topical if label["confidence"] == "high"]
    if rule == "high-only":
        keep = high
    elif rule == "high-or-strongest":
        keep = high or ([min(topical, key=lambda x: RANK[x["confidence"]])] if topical else [])
    else:
        citations = set()
        keep = []
        for label in sorted(topical, key=lambda x: RANK[x["confidence"]]):
            citation = label["category"], label.get("source"), label.get("revision")
            if citation not in citations:
                citations.add(citation)
                keep.append(label)
    return [label for label in labels if label["subcategory"] == "Binary artifacts" or label in keep]


def pairs(labels):
    return {(label["category"], label["subcategory"]) for label in labels
            if label["subcategory"] != "Binary artifacts"}


def case_counts(case, rule):
    gold = set(map(tuple, case["gold_pairs"]))
    pred = pairs(filtered(case["production"]["labels"], rule))
    return len(gold & pred), len(pred - gold), len(gold - pred)


def score(counts):
    t, f, n = map(sum, zip(*counts))
    return dict(matched=t, extra=f, missing=n, precision=t / (t + f) if t + f else 0,
                recall=t / (t + n) if t + n else 0,
                f1=2 * t / (2 * t + f + n) if t + f + n else 0)


def with_intervals(counts):
    rng = random.Random(1392)
    draws = [score(rng.choices(counts, k=len(counts))) for _ in range(10_000)]
    result = score(counts)
    for key in ("precision", "recall"):
        distribution = sorted(draw[key] for draw in draws)
        result[f"{key}_ci95"] = [distribution[249], distribution[9749]]
    return result


def gold_metrics():
    reference = verified_prompt()
    files = [SHARDS / "1391h" / f"gold-{n:03}.json" for n in range(2, 7)]
    files += [file for shard in ("1391i", "1391l")
              for file in sorted((SHARDS / shard).glob("gold-*.json"))]
    sets = []
    uuids = set()
    for file in files:
        gold = json.loads(file.read_bytes())
        comparisons = gold["comparisons"]
        if (gold["production_prompt_sha256"] != reference["prompt_sha256"]
                or gold["filter_id"] != reference["filter_id"]
                or len(comparisons) != len(gold["sample"])):
            raise ValueError(f"{file}: gold differs from VERIFIED production")
        for case in comparisons:
            if case["uuid"] in uuids:
                raise ValueError(f"{file}: repeated gold UUID")
            uuids.add(case["uuid"])
            votes = Counter(pair for grade in case["judge_records"].values() for pair in pairs(grade["labels"]))
            if set(map(tuple, case["gold_pairs"])) != {pair for pair, total in votes.items() if total >= 2}:
                raise ValueError(f"{file}: gold consensus differs")
        replay = score([case_counts(case, "baseline") for case in comparisons])
        if any(replay[key] != gold["production_metrics"][key] for key in ("matched", "extra", "missing")):
            raise ValueError(f"{file}: production counts differ")
        sets.append(comparisons)
    counts = {rule: [[case_counts(case, rule) for case in cases] for cases in sets]
              for rule in ("baseline", *FILTERS)}
    pooled = {rule: score(sum(by_set, [])) for rule, by_set in counts.items()}

    def choose(scores):
        return max((rule for rule in FILTERS if scores[rule]["recall"] >= .90),
                   key=lambda rule: scores[rule]["f1"], default="baseline")

    folds = []
    out_of_fold = []
    for fold in range(5):
        test = list(range(fold, len(sets), 5))
        train = [n for n in range(len(sets)) if n not in test]
        training = {rule: score(sum((counts[rule][n] for n in train), [])) for rule in FILTERS}
        selection = choose(training)
        held_out = {rule: score(sum((counts[rule][n] for n in test), [])) for rule in counts}
        out_of_fold.extend(sum((counts[selection][n] for n in test), []))
        folds.append(dict(test=[str(files[n].relative_to(SHARDS)) for n in test],
                          selected=selection, training=training, held_out=held_out))
    selected = choose(pooled)
    if selected == "baseline":
        raise ValueError("No post-filter meets the pooled 0.90 recall requirement")
    if pooled[selected]["recall"] < .88:
        raise ValueError("Post-filter recall is below the 0.88 kill floor")
    return dict(uuids=len(uuids), selected=selected, candidates={r: pooled[r] for r in FILTERS},
                before=with_intervals(sum(counts["baseline"], [])),
                after=with_intervals(sum(counts[selected], [])),
                out_of_fold=with_intervals(out_of_fold), folds=folds,
                intervals="95% percentile bootstrap over UUIDs, 10000 draws, seed 1392")


def integrate(packages, known, gold, destination):
    if gaps := packages.keys() - known.keys():
        raise ValueError(f"Exact coverage gate failed for {len(gaps)} UUIDs: {', '.join(sorted(gaps))}")
    updates = {}
    for _, row in batches(OUTPUT, "batch-taxonomy-*.jsonl"):
        uuid = row["uuid"]
        if uuid in updates or uuid not in known or known[uuid].get("review", {}).get("state") != "pending_taxonomy":
            raise ValueError(f"Unexpected or duplicate taxonomy re-judgment for {uuid}")
        old = known[uuid]["review"]
        if row["labels"]:
            updates[uuid] = row
        else:
            review = {**old, **row["review"], "prior_taxonomy_finding": {
                key: old[key] for key in ("source", "revision", "rationale")}}
            review["attempts"] = {**old.get("attempts", {}), **row["review"].get("attempts", {})}
            updates[uuid] = {**row, "review": review}
    taxonomy_hash = sha256(astra.TAXONOMY.read_bytes()).hexdigest()
    pending = {uuid for uuid in packages
               if known[uuid].get("review", {}).get("state") == "pending_taxonomy"
               and known[uuid].get("judgment", {}).get("taxonomy_sha256") != taxonomy_hash}
    if missing := pending - updates.keys():
        raise ValueError(f"{len(missing)} pending taxonomy UUIDs still need a new judgment")
    counts = Counter(dict(labeled=0, no_public_description=0, pending_taxonomy=0))
    categories = Counter()
    histogram = Counter()
    operational = 0
    result = []
    for uuid, package in packages.items():
        row = normalize(updates.get(uuid, known[uuid]))
        raw = row["labels"]
        labels = filtered(raw, gold["selected"])
        row = {**row, "name": package["name"], "labels": labels}
        if raw and not labels:
            row["review"] = dict(state="no_public_description", cause="integration_post_filter")
        if labels:
            counts["labeled"] += 1
        else:
            counts[row["review"]["state"]] += 1
        topical = pairs(labels)
        operational += len(labels) - len(topical)
        categories.update(category for category, _ in topical)
        histogram[len(topical)] += 1
        result.append(row)
    write_jsonl(destination, result)
    total_pairs = sum(categories.values())
    return dict(catalog_uuids=len(packages), **counts, topical_pairs=total_pairs,
                operational_labels=operational,
                pairs_per_package=total_pairs / len(packages),
                pairs_per_labeled_package=total_pairs / counts["labeled"],
                pair_count_histogram=dict(sorted(histogram.items())),
                per_category_label_counts=dict(sorted(categories.items())), pooled_gold=gold)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--legacy", type=Path, default=DATA / "labels.jsonl")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--label-gaps", action="store_true")
    mode.add_argument("--merged", type=Path, help="Write exact integrated judgments for export")
    mode.add_argument("--score-gold", action="store_true")
    parser.add_argument("--evidence-root", type=Path, default=Path(os.environ.get("JULIAPACKAGES_DATA", "data")))
    parser.add_argument("--run-dir", type=Path, default=OUTPUT / "tmp")
    parser.add_argument("--refresh-labels", type=Path, help="Publish scheduled gap judgments outside the checkout")
    args = parser.parse_args()
    if args.score_gold:
        print(json.dumps(gold_metrics(), indent=2))
    elif args.label_gaps:
        lock = args.run_dir / "gaps.lock" if args.refresh_labels else OUTPUT / "tmp/gaps.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a") as stream:
            flock(stream, LOCK_EX)
            if args.refresh_labels:
                legacy = index(args.legacy)
                output, rubric = args.run_dir / "judgments", ""
                strict = (STRICT_COVERAGE.is_file()
                          and json.loads(STRICT_COVERAGE.read_bytes())["deployment_gate"]["deployed"])
                if strict:
                    rubric = STRICT_COVERAGE.with_name("judgment-rubric.md").read_text()
                    selection = json.loads(STRICT_COVERAGE.with_name("selection.json").read_bytes())
                    if (selection["selected"] != "astra-high-or-strongest"
                            or sha256(rubric.encode()).hexdigest() != selection["ruling_sha256"]):
                        raise ValueError("Frozen Astra rule changed")
                    output = args.run_dir / selection["selected"]
                cached = index(args.refresh_labels) if args.refresh_labels.is_file() else {}
                judgments = cached.copy()
                if strict:
                    judgments = {uuid: row for uuid, row in judgments.items()
                                 if row.get("judgment", {}).get("rule") == selection["selected"]}
                missing, positions = {}, {}
                for number, row in enumerate(rows(args.catalog), 1):
                    uuid = row["uuid"]
                    if uuid not in legacy and uuid not in judgments:
                        if uuid in missing or uuid != str(UUID(uuid)):
                            raise ValueError(f"{args.catalog}: duplicate or invalid gap UUID {uuid}")
                        missing[uuid] = row
                        positions[uuid] = number
                if missing:
                    rule = ("high-or-strongest" if strict else
                            json.loads((OUTPUT / "coverage.json").read_bytes())["pooled_gold"]["selected"])
                    prior = {row["uuid"]: row for _, row in batches(output, "batch-gap-*.jsonl")}
                    if any(not verified(row) for row in prior.values()):
                        raise ValueError("Invalid scheduled gap judgment")
                    label_gaps(args.catalog, missing, prior, args.evidence_root, args.run_dir, output, positions,
                               rubric=rubric)
                    for _, row in batches(output, "batch-gap-*.jsonl"):
                        if not verified(row):
                            raise ValueError(f"Invalid scheduled gap judgment for {row['uuid']}")
                        if row["uuid"] not in legacy:
                            labels = filtered(row["labels"], rule)
                            row = normalize(row)
                            if strict:
                                row["judgment"] = {**row["judgment"], "rule": selection["selected"]}
                            if row["labels"] and not labels:
                                row["review"] = dict(state="no_public_description", cause="integration_post_filter")
                            judgments[row["uuid"]] = {**row, "labels": labels}
                    if missing.keys() - judgments.keys():
                        raise ValueError("Scheduled label-gap judgments are incomplete")
                if judgments != cached:
                    write_jsonl(args.refresh_labels, judgments.values())
            else:
                label_gaps(args.catalog, index(args.catalog), eligible(args.legacy), args.evidence_root, args.run_dir)
    else:
        coverage = integrate(index(args.catalog), eligible(args.legacy), gold_metrics(), args.merged)
        coverage["catalog_sha256"] = catalog_digest(args.catalog)
        if args.catalog.suffix == ".gz":
            with args.catalog.open("rb") as stream:
                coverage["catalog_snapshot_sha256"] = file_digest(stream, "sha256").hexdigest()
        partial = OUTPUT / "coverage.partial"
        partial.write_text(json.dumps(coverage, indent=2, ensure_ascii=False) + "\n")
        partial.replace(OUTPUT / "coverage.json")


if __name__ == "__main__":
    main()
