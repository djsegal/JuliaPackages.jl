#!/usr/bin/env python3
"""Export reviewed semantic labels and verifiable binary-wrapper labels."""
import argparse
from collections import defaultdict
import csv
import gzip
import json
import re
from tempfile import TemporaryDirectory
import tomllib
from pathlib import Path
from uuid import UUID

from binary_artifacts import registry_label


PURPOSES = {
    r"numerical integration|quadrature": ("Mathematics", "Numerical integration"),
    r"automatic differentiation": ("Mathematics", "Automatic differentiation"),
    r"(?:solving )?(?:ordinary |partial |stochastic )?differential equations": ("Mathematics", "Differential equations"),
    r"numerical optimization|mathematical optimization": ("Mathematics", "Optimization"),
    r"plotting|data visualization": ("Visualization", "Scientific graphics"),
    r"image processing": ("Signals and imaging", "Image processing"),
    r"signal processing": ("Signals and imaging", "Signal processing"),
    r"time[- ]series analysis": ("Statistics and machine learning", "Time series"),
    r"bayesian inference": ("Statistics and machine learning", "Bayesian inference"),
    r"quantum computing": ("Physical sciences", "Quantum computing"),
    r"geospatial analysis": ("Earth and environment", "Geospatial analysis"),
    r"control systems": ("Engineering", "Control systems"),
}
PURPOSE_INTRO = r"(?:package|library|tool|toolkit|framework) (?:for|to) "


def declared_labels(readme):
    labels = {}
    for number, line in enumerate(readme["text"].splitlines()[:60], start=1):
        if line.lstrip().startswith(("[", "!", "<", "#", "`")):
            continue
        for pattern, (category, subcategory) in PURPOSES.items():
            if re.search(PURPOSE_INTRO + f"(?:{pattern})" + r"\b", line, re.I):
                labels.setdefault((category, subcategory), {
                    "category": category, "subcategory": subcategory,
                    "confidence": "medium", "method": "declared_purpose_rule",
                    "source": readme["source"], "revision": readme["oid"], "line": number,
                    "rationale": f"The opening README describes this package as a tool for {subcategory.lower()}.",
                })
    return list(labels.values())



def integrated_records(path):
    with path.open() as stream:
        records = {}
        for line in stream:
            row = json.loads(line)
            uuid = row["uuid"]
            if uuid in records or uuid != str(UUID(uuid)):
                raise ValueError(f"{path}: duplicate or invalid UUID {uuid}")
            records[uuid] = row
    return records


def export_integrated(catalog, judgments, output, taxonomy):
    records = integrated_records(judgments)
    if not records:
        raise ValueError("Integrated judgments are empty")
    opener = gzip.open if catalog.suffix == ".gz" else open
    counts = defaultdict(int)
    with TemporaryDirectory(dir=output.parent, prefix=f".{output.name}.") as directory:
        partial = Path(directory) / output.name
        with opener(catalog, "rt") as stream, partial.open("w", encoding="utf-8") as target:
            for package in map(json.loads, stream):
                uuid = package["uuid"]
                if uuid not in records:
                    raise ValueError(f"{uuid}: missing judgment or duplicate catalog UUID")
                row = records.pop(uuid)
                name = package["name"]
                labels = row["labels"]
                if not isinstance(labels, list) or row["name"] != name:
                    raise ValueError(f"{uuid}: invalid label array or catalog name")
                seen = set()
                for label in labels:
                    category, subcategory = label["category"], label["subcategory"]
                    pair = category, subcategory
                    if pair in seen or subcategory not in taxonomy.get(category, ()):
                        raise ValueError(f"{name} ({uuid}): invalid or duplicate label {pair}")
                    revision = label.get("revision")
                    legacy_unpinned = (label["method"] in {"package_evidence_review", "metadata_only_review"}
                                       and revision is None and isinstance(label.get("evidence"), dict))
                    if (label["confidence"] not in {"high", "medium", "low"}
                            or not all(isinstance(label.get(key), str) and label[key].strip()
                                       for key in ("method", "source"))
                            or not (legacy_unpinned or isinstance(revision, str) and revision.strip())):
                        raise ValueError(f"{name} ({uuid}): invalid evidence fields for {pair}")
                    seen.add(pair)
                state = row.get("review", {}).get("state")
                if ((not labels and state not in {"no_public_description", "pending_taxonomy"})
                        or (labels and state in {"no_public_description", "pending_taxonomy"})):
                    raise ValueError(f"{name} ({uuid}): invalid integrated review state")
                if state == "pending_taxonomy" and not all(row["review"].get(key)
                                                           for key in ("source", "revision", "rationale")):
                    raise ValueError(f"{name} ({uuid}): taxonomy hold has no documented purpose")
                counts["labeled" if labels else state] += 1
                target.write(json.dumps(row, ensure_ascii=False) + "\n")
        if records:
            raise ValueError(f"{len(records)} judgment UUIDs are outside the catalog")
        partial.replace(output)
    print(json.dumps(counts, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("census", type=Path)
    parser.add_argument("readmes", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cached-readmes", type=Path)
    parser.add_argument("--candidate-cache", type=Path)
    parser.add_argument("--integrated", type=Path, help="Export exact integrated judgments for every catalog UUID")
    args = parser.parse_args()
    data_dir = Path(__file__).parent.parent / "data"
    with (data_dir / "taxonomy.toml").open("rb") as source:
        taxonomy = tomllib.load(source)["subjects"]
    if args.integrated:
        export_integrated(args.census, args.integrated, args.output, taxonomy)
        return
    cached = {}
    if args.cached_readmes:
        for path in sorted(args.cached_readmes.glob("*.json")):
            readme = json.loads(path.read_text())
            if readme["status"] == "observed":
                cached[readme["source"].split("/blob/", 1)[0].lower()] = readme
    if args.candidate_cache:
        for path in sorted(args.candidate_cache.glob("*.json")):
            row = json.loads(path.read_text())
            if row["status"] != "verified":
                continue
            forge = row["forge"]
            readme = forge.get("readme")
            revision = (forge.get("defaultBranchRef") or {}).get("target", {}).get("oid")
            if readme and readme.get("text") and revision:
                base = row["repository"].lower().rstrip("/").removesuffix(".git")
                cached[base] = {
                    "source": f'{row["repository"]}/blob/{revision}/README.md',
                    "oid": readme["oid"], "text": readme["text"],
                }
    reviews = defaultdict(list)
    review_path = data_dir / "label_review.tsv"
    with review_path.open() as stream:
        for record in csv.DictReader(stream, delimiter="\t"):
            reviews[record.pop("package")].append(record)
    judgments = {}
    if args.output.is_file():
        with args.output.open() as stream:
            for line in stream:
                row = json.loads(line)
                if row.get("review") or any(label["method"] in {"package_evidence_review", "metadata_only_review",
                                                               "astra_evidence_review"}
                                            for label in row["labels"]):
                    judgments[row["uuid"]] = row
    counts = defaultdict(int)
    partial = args.output.with_suffix(".partial")
    with args.census.open() as stream, partial.open("w") as target:
        for line in stream:
            package = json.loads(line)
            name = package["name"]
            if package["uuid"] in judgments:
                row = judgments[package["uuid"]]
                for label in row["labels"]:
                    if label["subcategory"] not in taxonomy[label["category"]]:
                        raise ValueError(f"{name}: unrecognized taxonomy entry")
                target.write(json.dumps({**row, "name": name}, ensure_ascii=False) + "\n")
                for method in {label["method"] for label in row["labels"]}:
                    counts[method] += 1
                if not row["labels"]:
                    counts["insufficient_evidence"] += 1
                continue
            labels = []
            evidence = args.readmes / f"{name}.jl.json"
            if name in reviews and evidence.is_file() and evidence.stat().st_size:
                readme = json.loads(evidence.read_text())
                labels.extend(dict(review, confidence="high", method="readme_review",
                                   source=readme["html_url"], revision=readme["sha"])
                              for review in reviews[name])
            if label := registry_label(package):
                labels.append(label)
            url = (package["repository"] or "").lower().rstrip("/").removesuffix(".git")
            if not labels and not package["subdir"] and url in cached:
                labels.extend(declared_labels(cached[url]))
            if labels:
                for label in labels:
                    if label["subcategory"] not in taxonomy[label["category"]]:
                        raise ValueError(f"{name}: unrecognized taxonomy entry")
                target.write(json.dumps({"uuid": package["uuid"], "name": name, "labels": labels}) + "\n")
                for method in set(label["method"] for label in labels):
                    counts[method] += 1
            else:
                counts["pending"] += 1
    partial.replace(args.output)
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
