#!/usr/bin/env python3
"""Export reviewed semantic labels and verifiable binary-wrapper labels."""
import argparse
from collections import defaultdict
import csv
import json
import re
import tomllib
from pathlib import Path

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



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("census", type=Path)
    parser.add_argument("readmes", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cached-readmes", type=Path)
    parser.add_argument("--candidate-cache", type=Path)
    args = parser.parse_args()
    data_dir = Path(__file__).parent.parent / "data"
    with (data_dir / "taxonomy.toml").open("rb") as source:
        taxonomy = tomllib.load(source)["subjects"]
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
                if row.get("review") or any(label["method"] in {"package_evidence_review", "metadata_only_review"}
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
