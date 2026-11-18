#!/usr/bin/env python3
"""Grade 1–50 JSONL evidence packets with the tool-free Astra reader."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
PROMPT = ROOT / "data/label-shards/1391g/prompt.md"
TAXONOMY = ROOT / "data/taxonomy.toml"
ASTRA = Path.home() / "code/science-space/tools/codex_astra.sh"
CONFIDENCES = {"high", "medium", "low"}
MODEL = "gpt-6.2-astra"
FILTER_ID = "high-confidence-siblings-v1"


def filter_siblings(record):
    """Keep the strongest label in each subject and any other high-confidence labels."""
    confidence_rank = {"high": 0, "medium": 1, "low": 2}
    labels = record["labels"]
    primary = {}
    for label in sorted(labels, key=lambda label: confidence_rank[label["confidence"]]):
        primary.setdefault(label["category"], label)
    return {
        **record,
        "labels": [label for label in labels
                   if label["confidence"] == "high" or label is primary[label["category"]]],
    }


def citations(packet):
    return dict(enumerate(packet["evidence"], 1))


def render(packets, taxonomy):
    parts = [PROMPT.read_text().replace("{count}", str(len(packets))), "## Taxonomy\n\n" + taxonomy]
    for packet in packets:
        parts.append(f'## {packet["name"]} ({packet["uuid"]})')
        parts.extend(packet.get("context", []))
        previous = None
        for number, item in citations(packet).items():
            document = item["source"].split("#L", 1)[0], item["revision"]
            if document != previous:
                parts.append(f"### {document[0]} ({document[1]})")
                previous = document
            parts.append(f'{number}: {item["text"]}')
    return "\n".join(parts) + "\n"


def valid_text(value):
    return isinstance(value, str) and bool(value.strip())


def parse_package(grade, packet, taxonomy):
    evidence = citations(packet)
    record = {"uuid": packet["uuid"], "name": packet["name"], "labels": []}
    pairs = grade["pairs"]
    if not isinstance(pairs, list):
        raise ValueError("pairs is not an array")
    seen = set()
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 5:
            raise ValueError("pair lacks citation, rationale, or confidence")
        category, subcategory, number, rationale, confidence = pair
        if not all(map(valid_text, (category, subcategory, confidence, rationale))):
            raise ValueError("invalid pair fields")
        key = category, subcategory
        if (subcategory not in taxonomy.get(category, []) or subcategory == "Binary artifacts"
                or key in seen or confidence not in CONFIDENCES):
            raise ValueError("invalid or duplicate pair")
        if type(number) is not int or number not in evidence:
            raise ValueError("citation is not a supplied source line")
        seen.add(key)
        item = evidence[number]
        record["labels"].append(dict(category=category, subcategory=subcategory, confidence=confidence,
                                     method="astra_evidence_review", source=item["source"],
                                     revision=item["revision"], rationale=rationale.strip()))
    if not pairs:
        state = grade.get("hold", "insufficient_evidence")
        if state == "pending_taxonomy":
            number, rationale = grade["citation"], grade["rationale"]
            if type(number) is not int or number not in evidence or not valid_text(rationale):
                raise ValueError("taxonomy hold lacks cited purpose")
            item = evidence[number]
            record["review"] = dict(state=state, source=item["source"], revision=item["revision"],
                                    rationale=rationale.strip())
        elif state == "insufficient_evidence":
            record["review"] = dict(state=state, attempts=packet["attempts"])
        else:
            raise ValueError("invalid hold")
    return record


def parse(reply, packets, taxonomy):
    reply = re.sub(r"^\x60{3}(?:json)?\s*\n(.*)\n\x60{3}$", r"\1", reply.strip(), flags=re.S)
    grades = json.loads(reply)
    if not isinstance(grades, list) or any(
        not isinstance(row, dict) or not valid_text(row.get("uuid")) for row in grades
    ):
        raise ValueError("expected an array of UUID grades")
    counts = Counter(row["uuid"] for row in grades)
    if counts.keys() - {p["uuid"] for p in packets}:
        raise ValueError("unexpected UUID")
    by_uuid = {row["uuid"]: row for row in grades}
    records, errors = {}, {}
    for packet in packets:
        uuid = packet["uuid"]
        try:
            if counts[uuid] != 1:
                raise ValueError("missing or duplicate UUID")
            records[uuid] = parse_package(by_uuid[uuid], packet, taxonomy)
        except (KeyError, ValueError) as error:
            errors[uuid] = str(error)
    return records, errors


def repair_hold_rationale_key(reply):
    return re.subn(
        r'("hold"\s*:\s*"pending_taxonomy"\s*,\s*"citation"\s*:\s*\d+\s*,)'
        r'(\s*"(?:[^"\\]|\\.)*"\s*})',
        r'\1"rationale":\2', reply,
    )


def parse_production(reply, packets, taxonomy, run):
    try:
        return parse(reply, packets, taxonomy)
    except json.JSONDecodeError:
        fixed, count = repair_hold_rationale_key(reply)
        if not count:
            raise
        records, errors = parse(fixed, packets, taxonomy)
        (run / "normalized-grade.json").write_text(fixed)
        return records, errors


def astra(prompt, run, model=MODEL, *, https=False):
    run.mkdir()
    with tempfile.TemporaryDirectory(prefix="astra-label-") as directory:
        packet = Path(directory)
        brief = packet / "brief.md"
        brief.write_text(prompt)
        (packet / "packet_manifest.json").write_text('{"reader_images": []}\n')
        output = run.resolve() / "reply.json"
        command = ["bash", ASTRA, "-m", model, "--effort", "medium",
                   "-C", packet, "-f", brief, "-o", output]
        if https:
            command.append("--https")
        with (run / "route.log").open("w") as log:
            result = subprocess.run(
                command,
                env={**os.environ, "ASTRA_PACKET_READER": "1"}, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT,
            )
    if result.returncode:
        # Route failures must stop the run and preserve earlier successful batches.
        raise RuntimeError(f"Astra route exited {result.returncode}. See {run / 'route.log'}")
    return read_astra_reply(run)


def read_astra_reply(run):
    output = run.resolve() / "reply.json"
    transcript = Path(f"{output}.transcript.jsonl")
    completed = False
    for line in transcript.read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "turn.completed":
            completed = True
        item = event.get("item", {})
        if item and item.get("type") not in {"reasoning", "agent_message"}:
            raise RuntimeError(f"Astra used a tool or returned an unexpected event in {run}")
    if not completed:
        raise RuntimeError(f"Astra completion missing in {run}")
    return output.read_text()


def load_packets(path):
    packets = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    ids = {p["uuid"] for p in packets}
    if not 1 <= len(packets) <= 50 or len(ids) != len(packets) or any(str(UUID(u)) != u for u in ids):
        raise ValueError("expected 1–50 distinct canonical UUIDs")
    for p in packets:
        if not valid_text(p["name"]) or not isinstance(p["attempts"], dict) or not p["attempts"]:
            raise ValueError(f'packet lacks name or evidence attempts for {p["uuid"]}')
        for item in p["evidence"]:
            if (not all(valid_text(item[key]) for key in ("source", "revision", "text"))
                    or not re.search(r"#L[1-9]\d*(?:-L[1-9]\d*)?$", item["source"])):
                raise ValueError(f'packet lacks a source line or revision for {p["uuid"]}')
    return packets


def grade_batch(packets, taxonomy_text, run, *, judge=astra):
    taxonomy = tomllib.loads(taxonomy_text)["subjects"]
    reply = judge(render(packets, taxonomy_text), run)
    records, errors = parse_production(reply, packets, taxonomy, run)
    for packet in packets:
        uuid = packet["uuid"]
        if uuid not in errors:
            continue
        retry = run / f"retry-{uuid}"
        reply = judge(render([packet], taxonomy_text), retry)
        try:
            recovered, retry_errors = parse_production(reply, [packet], taxonomy, retry)
        except ValueError as error:
            recovered, retry_errors = {}, {uuid: str(error)}
        if retry_errors:
            records[uuid] = dict(
                uuid=uuid, name=packet["name"], labels=[],
                review=dict(state="judge_failed", attempts=2, error=retry_errors[uuid]),
            )
        else:
            records.update(recovered)
    return [filter_siblings(records[packet["uuid"]]) for packet in packets]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packets", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run-dir", type=Path, help="Local scratch directory for reader receipts")
    mode.add_argument("--render", action="store_true", help="Print the blind inline prompt")
    mode.add_argument("--parse", type=Path, help="Validate a saved blind grade without calling a judge")
    args = parser.parse_args()
    packets = load_packets(args.packets)
    taxonomy_text = TAXONOMY.read_text()
    taxonomy = tomllib.loads(taxonomy_text)["subjects"]
    if args.render:
        sys.stdout.write(render(packets, taxonomy_text))
        return
    if args.parse:
        records, errors = parse(args.parse.read_text(), packets, taxonomy)
        if errors:
            parser.error(json.dumps(errors))
    else:
        args.run_dir.parent.mkdir(parents=True, exist_ok=True)
        for record in grade_batch(packets, taxonomy_text, args.run_dir):
            print(json.dumps(record, ensure_ascii=False))
        return
    for packet in packets:
        print(json.dumps(records[packet["uuid"]], ensure_ascii=False))


if __name__ == "__main__":
    main()
