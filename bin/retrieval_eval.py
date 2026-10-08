#!/usr/bin/env python3
"""Compare lexical and offline semantic retrieval on a pinned catalog."""

import argparse
import csv
import gzip
from hashlib import file_digest, sha256
import json
import math
import os
from pathlib import Path
from itertools import batched
from shutil import disk_usage
import sqlite3
from statistics import median
from time import perf_counter, sleep
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID

MODEL = "minishlab/potion-retrieval-32M"
REVISION = "6fc8051fab2a1e0ee76689cf08c853792ac285e7"
PREPROCESSING = "passage-verbatim-v1"
FLOOR = 0.55
VISIT = "92b3e31e-268e-4e16-bc73-a8565089db71"
SCORE_BATCH = 32_768


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


class VectorCache:
    def __init__(self, path, model_revision, preprocessing):
        self.database = sqlite3.connect(path)
        self.model_revision = model_revision
        self.preprocessing = preprocessing
        self.database.execute("""CREATE TABLE IF NOT EXISTS embeddings (
            content_hash TEXT, model_revision TEXT, preprocessing TEXT, vector BLOB NOT NULL,
            PRIMARY KEY (content_hash, model_revision, preprocessing)) WITHOUT ROWID""")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.database.close()

    def vectors(self, texts, embed):
        import numpy as np

        texts = tuple(texts)
        unique = {sha256(text.encode()).hexdigest(): text for text in dict.fromkeys(texts)}
        found = {}
        for key in unique:
            row = self.database.execute("SELECT vector FROM embeddings WHERE "
                                        "content_hash=? AND model_revision=? AND preprocessing=?",
                                        (key, self.model_revision, self.preprocessing)).fetchone()
            if row:
                found[key] = np.frombuffer(row[0], dtype="<f4")
        missing = {key: text for key, text in unique.items() if key not in found}
        if missing:
            with self.database:
                for key, vector in zip(missing, embed(list(missing.values())), strict=True):
                    vector = np.asarray(vector, dtype="<f4")
                    if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all():
                        raise ValueError("Invalid embedding")
                    self.database.execute("INSERT OR IGNORE INTO embeddings VALUES (?, ?, ?, ?)",
                                          (key, self.model_revision, self.preprocessing, vector.tobytes()))
                    found[key] = vector
        return [found[sha256(text.encode()).hexdigest()] for text in texts]


def fuse(lexical, semantic, intent):
    if not lexical or intent in {"identity", "symbol"}:
        return lexical
    scores, rows = {}, {}
    for ranking in (lexical, semantic):
        for rank, row in enumerate(ranking, start=1):
            uuid = row["uuid"]
            scores[uuid] = scores.get(uuid, 0) + 1 / (60 + rank)
            if uuid not in rows or not rows[uuid].get("evidence"):
                rows[uuid] = row
    return [rows[uuid] for uuid in sorted(scores, key=scores.get, reverse=True)]


def evidence_key(evidence):
    keys = ("uuid", "registry", "version", "tree", "blob", "path", "first_line", "last_line")
    values = tuple(evidence.get(key) for key in keys)
    text = evidence.get("excerpt")
    anchor = evidence.get("source") or evidence.get("url")
    if all(values) and anchor and isinstance(text, str) and text.strip():
        return (*values, anchor, sha256(text.encode()).hexdigest())


def cited_answer(case, rows, judgments):
    # Every emitted claim is a verbatim reviewed excerpt at the reviewed coordinates.
    approved = judgments.get(case["query"], set())
    for row in rows:
        evidence = row.get("evidence") or {}
        if evidence_key(evidence) in approved:
            return evidence


def promotion_gate(baseline, candidate, identity_total, minimum_tasks):
    return (identity_total > 0 and candidate["identity_top_one"] == identity_total
            and candidate["symbol_top_five"] >= baseline["symbol_top_five"]
            and candidate["task_top_five"] >= minimum_tasks
            and candidate["task_top_five"] > baseline["task_top_five"]
            and candidate["negative_abstentions"] >= baseline["negative_abstentions"]
            and candidate["retrieval_negative_abstentions"] >= baseline["retrieval_negative_abstentions"])


def score(results, mode, compute_hour_rate):
    positives = [case for case in results if case["intent"] == "task"]
    negatives = [case for case in results if case["intent"] == "negative"]
    answers = [case for case in results if case[mode]["answer"]]
    supported = sum(case in positives and any(str(case[mode]["answer"].get(key, "")).casefold() in case["targets"]
                                              for key in ("uuid", "name")) for case in answers)
    seconds = sum(case[mode]["ms"] for case in results) / 1000
    return {
        "identity_top_one": sum(case[mode]["hit"] for case in results if case["intent"] == "identity"),
        "symbol_top_five": sum(case[mode]["hit"] for case in results if case["intent"] == "symbol"),
        "task_top_five": sum(case[mode]["hit"] for case in positives),
        "retrieval_negative_abstentions": sum(not case[mode]["packages"] for case in negatives),
        "negative_abstentions": sum(not case[mode]["answer"] for case in negatives),
        "supported_answers": supported,
        "emitted_answers": len(answers),
        "median_ms": median(case[mode]["ms"] for case in results),
        "elapsed_seconds_per_useful_answer": seconds / supported if supported else None,
        "estimated_compute_cost_per_useful_answer": seconds * compute_hour_rate / 3600 / supported if supported else None,
        "external_api_cost": 0,
    }


def fetch(port, path, **params):
    request = Request(f"http://127.0.0.1:{port}{path}?{urlencode(params)}", headers={"Ahoy-Visit": VISIT})
    with urlopen(request, timeout=90) as response:
        return json.load(response)


def load_corpus(path, catalog):
    releases = {
        (package["uuid"], registration["registry"]["uuid"], latest, release["git-tree-sha1"])
        for package in catalog if (latest := package.get("latest_version"))
        for registration in package["registrations"]
        if (release := registration.get("versions", {}).get(latest, {})).get("git-tree-sha1") and not release.get("yanked")
    }
    owners = []
    with path.open() as stream:
        for line in stream:
            row = json.loads(line)
            locator = row["locator"]
            key = row["uuid"], locator["registry"], locator["version"], row["tree"]
            owners.append((row["uuid"], locator["name"], row["id"]) if key in releases else None)
    return owners


def semantic_top(scores, owners, limit=20):
    import numpy as np

    # Restrict ranking to one exact passage per UUID before fusion.
    found = {}
    for position in np.argsort(-scores, kind="stable"):
        if scores[position] < FLOOR:
            break
        owner = owners[position]
        if owner is None:
            continue
        uuid, name, passage_id = owner
        found.setdefault(uuid, {"uuid": uuid, "name": name, "passage_id": passage_id})
        if len(found) == limit:
            break
    return list(found.values())


def local_embedder(models):
    from fastembed import TextEmbedding

    model_path = models / "models--minishlab--potion-retrieval-32M" / "refs/main"
    if model_path.read_text().strip() != REVISION:
        raise ValueError("Local embedding model revision differs from the frozen index")
    return TextEmbedding(model_name=MODEL, cache_dir=str(models), threads=1, local_files_only=True)


def cache_passages(args):
    embedder = local_embedder(args.models)
    started = perf_counter()
    embedded = 0

    def embed(texts):
        nonlocal embedded
        embedded += len(texts)
        return embedder.passage_embed(texts)

    with VectorCache(args.cache, f"{MODEL}@{REVISION}", PREPROCESSING) as cache, args.passages.open() as stream:
        seen = 0
        for batch in batched((json.loads(row)["excerpt"] for row in stream), 256):
            cache.vectors(batch, embed)
            seen += len(batch)
    return {"passages": seen, "embedded": embedded, "model": MODEL, "model_revision": REVISION,
            "preprocessing": PREPROCESSING, "seconds": round(perf_counter() - started, 3)}


def checkpoint(path, state):
    temporary = path.with_suffix(".part")
    with temporary.open("w") as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def wait_for_disk(directory):
    laptop = Path("/System/Volumes/Data")
    if not laptop.exists():
        laptop = Path("/")
    while disk_usage(laptop).free < 15 * 10**9 or disk_usage(directory).free < 50 * 10**9:
        print("Embedding paused at disk floor", flush=True)
        sleep(30)


def build_index(args):
    import fcntl

    args.index.mkdir(exist_ok=True)
    with (args.index / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return write_index(args)


def write_index(args):
    import numpy as np
    from numpy.lib.format import open_memmap

    started = perf_counter()
    progress = args.index / "index.json"
    pin = {"snapshot": args.snapshot, "corpus_sha256": digest(args.passages),
           "passages": args.count, "model": MODEL, "model_revision": REVISION,
           "preprocessing": PREPROCESSING}
    state = {"pin": pin, "rows": 0, "offset": 0, "embedded": 0}
    if progress.exists():
        state = json.loads(progress.read_text())
        if state["pin"] != pin:
            raise ValueError("Index inputs differ from checkpoint")
        if state.get("complete"):
            return state
    wait_for_disk(args.index)
    embedder = local_embedder(args.models)
    mode = "r+" if state["rows"] else "w+"
    vectors = open_memmap(args.index / "vectors.npy", mode=mode, dtype="<f4",
                          shape=(args.count, int(embedder.embedding_size)))
    owners = open_memmap(args.index / "owners.npy", mode=mode, dtype="V48", shape=(args.count,))

    def embed(texts):
        state["embedded"] += len(texts)
        return embedder.passage_embed(texts)

    with VectorCache(args.cache, f"{MODEL}@{REVISION}", PREPROCESSING) as cache, args.passages.open("rb") as stream:
        cache.database.execute("PRAGMA cache_size = -65536")
        stream.seek(state["offset"])
        for batch in batched(iter(stream.readline, b""), 4096):
            wait_for_disk(args.index)
            # COPY CSV uses a backspace quote byte outside the JSON value.
            rows = [json.loads(line.strip(b"\x08\r\n")) for line in batch]
            start = state["rows"]
            stop = start + len(rows)
            if stop > args.count:
                raise ValueError("Export exceeds the expected passage count")
            values = np.asarray(cache.vectors((row[2] for row in rows), embed), dtype="<f4")
            norms = np.linalg.norm(values, axis=1, keepdims=True)
            vectors[start:stop] = values / np.where(norms > 0, norms, 1)
            owners[start:stop] = np.asarray([UUID(uuid).bytes + bytes.fromhex(passage_id)
                                             for passage_id, uuid, _ in rows], dtype="V48")
            vectors.flush()
            owners.flush()
            state.update(rows=stop, offset=stream.tell())
            checkpoint(progress, state)
            if stop // 65536 != start // 65536:
                print(f"{stop}/{args.count} passages, {state['embedded']} new embeddings", flush=True)
    if state["rows"] != args.count or digest(args.passages) != pin["corpus_sha256"]:
        raise ValueError("Export changed or does not match the expected passage count")
    state.update(complete=True, seconds=round(perf_counter() - started, 3))
    checkpoint(progress, state)
    return state


class PassageIndex:
    def __init__(self, path):
        import numpy as np

        receipt = json.loads((path / "index.json").read_text())
        pin = receipt["pin"]
        if (not receipt.get("complete") or receipt["rows"] != pin["passages"]
                or (pin["model"], pin["model_revision"], pin["preprocessing"]) != (MODEL, REVISION, PREPROCESSING)):
            raise ValueError("Passage index is incomplete or incompatible")
        self.snapshot = pin["snapshot"]
        # Keep the scoring copy resident on the laptop. The full-precision
        # store stays on Sandia and each score uses a float32 dot product.
        vectors_path = path / "vectors.npy"
        mapped = np.load(vectors_path, mmap_mode="r")
        self.vectors = np.empty(mapped.shape, dtype="<f2")
        _, dimensions = mapped.shape
        # Sequential reads avoid demand-paging the Sandia file during conversion.
        with vectors_path.open("rb") as stream:
            stream.seek(mapped.offset)
            for start in range(0, len(mapped), SCORE_BATCH):
                count = min(SCORE_BATCH, len(mapped) - start)
                batch = np.fromfile(stream, dtype=mapped.dtype, count=count * dimensions)
                self.vectors[start:start + count] = batch.reshape(count, dimensions)
        self.owners = np.load(path / "owners.npy", mmap_mode="r")
        if len(self.vectors) != len(self.owners) or len(self.vectors) != pin["passages"]:
            raise ValueError("Passage index row counts differ")

    def search(self, vector):
        import numpy as np

        norm = np.linalg.norm(vector)
        if not np.isfinite(norm) or norm == 0:
            return []
        unit = vector / norm
        scores = np.empty(len(self.vectors), dtype="<f4")
        for start in range(0, len(scores), SCORE_BATCH):
            batch = self.vectors[start:start + SCORE_BATCH].astype("<f4")
            scores[start:start + len(batch)] = batch @ unit
        positions = np.flatnonzero(scores >= FLOOR)
        found = {}
        for index in positions[np.argsort(-scores[positions], kind="stable")]:
            uuid, passage = bytes(self.owners[index])[:16], bytes(self.owners[index])[16:]
            found.setdefault(uuid, {"uuid": str(UUID(bytes=uuid)), "passage_id": passage.hex()})
            if len(found) == 20:
                break
        return list(found.values())


def serve_index(args):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    index = PassageIndex(args.index)
    embedder = local_embedder(args.models)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            request = urlsplit(self.path)
            query = parse_qs(request.query).get("q", [""])[0]
            if request.path != f"/{index.snapshot}" or not 1 <= len(query) <= 512:
                self.send_error(404)
                return
            vector, = embedder.query_embed([query])
            body = json.dumps(index.search(vector)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    HTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


def read_judgments(path):
    judgments = {}
    if path:
        for row in json.loads(path.read_text()):
            key = evidence_key(row["evidence"])
            if not key or not row["reviewed_by"] or row["supported"] is not True:
                raise ValueError("Judgment must identify a reviewer and exact supporting evidence")
            judgments.setdefault(row["query"], set()).add(key)
    return judgments


def judge_route(args):
    judgments = read_judgments(args.judgments)
    with args.cohort.open() as stream:
        cohort = list(csv.DictReader(stream, delimiter="\t"))
    results = []
    for case in cohort:
        query = case["query"]
        started = perf_counter()
        payload = fetch(args.port, "/api/v1/search", search=query, summary="compact")
        if payload["catalog_revision"] != args.snapshot:
            raise ValueError("Search snapshot changed during evaluation")
        packages = payload["packages"][:1 if case["intent"] == "identity" else 5]
        targets = set(case["targets"].casefold().split(",")) - {"-"}
        hits = {value.casefold() for row in packages for value in (row["uuid"], row["url"].rsplit("/", 1)[-1])}
        answer = cited_answer(case, [{"evidence": row.get("match_evidence")} for row in packages], judgments)
        if answer:
            proof = fetch(args.port, f"{answer['url']}.json")
            if proof["catalog_revision"] != args.snapshot or evidence_key(answer) != evidence_key(proof):
                raise ValueError("Reviewed quotation does not match its live permalink")
            answer = dict(answer, excerpt_sha256=sha256(answer["excerpt"].encode()).hexdigest())
            del answer["excerpt"]
        result = {"hit": bool(hits & targets), "ms": round((perf_counter() - started) * 1000, 3),
                  "packages": [{key: row[key] for key in ("uuid", "name", "url", "match_reason")} for row in packages],
                  "answer": answer}
        results.append({**case, "targets": sorted(targets), "route": result})
    return {"snapshot": args.snapshot, "metrics": score(results, "route", 0), "results": results}


def evaluate(args):
    import numpy as np

    receipt = json.loads((args.corpus / "corpus-receipt.json").read_text())
    path = args.corpus / "frozen-corpus.jsonl"
    corpus_hash = digest(path)
    if corpus_hash != receipt["corpus_sha256"]:
        raise ValueError("Frozen corpus checksum differs from its receipt")
    if digest(args.catalog) != args.snapshot:
        raise ValueError("Catalog archive does not match the requested snapshot")
    with gzip.open(args.catalog, "rt") as stream:
        owners = load_corpus(path, map(json.loads, stream))
    vectors_path = args.corpus / f"{corpus_hash}-{REVISION}.npy"
    vectors = np.load(vectors_path, mmap_mode="r")
    if len(owners) != len(vectors):
        raise ValueError("Vector and corpus row counts differ")
    embedder = local_embedder(args.models)
    with args.cohort.open() as stream:
        cohort = list(csv.DictReader(stream, delimiter="\t"))
    judgments = read_judgments(args.judgments)
    results = []
    with VectorCache(args.cache, f"{MODEL}@{REVISION}", "query-verbatim-v1") as cache:
        for case in cohort:
            query, intent = case["query"], case["intent"]
            targets = set(case["targets"].casefold().split(",")) - {"-"}
            started = perf_counter()
            payload = fetch(args.port, "/api/v1/search", search=query, summary="compact")
            if payload["catalog_revision"] != args.snapshot:
                raise ValueError("Search snapshot changed during evaluation")
            lexical = [{"name": row["name"], "uuid": row["uuid"], "url": row["url"],
                        "evidence": row.get("match_evidence")} for row in payload["packages"]]
            lexical_ms = (perf_counter() - started) * 1000
            started = perf_counter()
            semantic = []
            if lexical and intent not in {"identity", "symbol"}:
                vector, = cache.vectors([query], embedder.query_embed)
                scores = vectors @ (vector / np.linalg.norm(vector))
                semantic = semantic_top(scores, owners)
            fused = fuse(lexical, semantic, intent)
            # A reviewed candidate can be cited only if the live permalink still resolves.
            if judgments.get(query):
                for row in fused[:5]:
                    if not row.get("evidence") and row.get("passage_id"):
                        try:
                            payload = fetch(args.port, f"/evidence/{row['passage_id']}.json")
                        except HTTPError as error:
                            if error.code == 404:
                                continue
                            raise
                        if payload["catalog_revision"] != args.snapshot:
                            raise ValueError("Evidence snapshot changed during evaluation")
                        row["evidence"] = payload
            semantic_ms = (perf_counter() - started) * 1000
            result = {"query": query, "intent": intent, "targets": sorted(targets)}
            for mode, ranking, ms in (("lexical", lexical, lexical_ms), ("fused", fused, lexical_ms + semantic_ms)):
                selected = ranking[:1 if intent == "identity" else 5]
                hits = {name.casefold() for row in selected for name in
                        (row["name"], row["uuid"], row.get("url", "").rsplit("/", 1)[-1])}
                result[mode] = {"hit": bool(hits & targets), "ms": round(ms, 3), "packages": selected,
                                "answer": cited_answer(case, selected, judgments)}
            results.append(result)
    counts = {mode: score(results, mode, args.compute_hour_rate) for mode in ("lexical", "fused")}
    return {"snapshot": args.snapshot, "corpus_sha256": corpus_hash, "vectors_sha256": digest(vectors_path),
            "model": MODEL, "model_revision": REVISION, "preprocessing": PREPROCESSING,
            "eligible_passages": sum(owner is not None for owner in owners),
            "retained_passages": len(owners), "ranking_floor": FLOOR, "compute_hour_rate": args.compute_hour_rate,
            "minimum_task_hits": args.minimum_task_hits, "metrics": counts,
            "semantic_promotion": promotion_gate(counts["lexical"], counts["fused"],
                                                  sum(row["intent"] == "identity" for row in results),
                                                  args.minimum_task_hits),
            "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    embed = modes.add_parser("cache-passages")
    for argument in ("passages", "models", "cache"):
        embed.add_argument(f"--{argument}", type=Path, required=True)
    build = modes.add_parser("build-index")
    for argument in ("passages", "models", "cache", "index"):
        build.add_argument(f"--{argument}", type=Path, required=True)
    build.add_argument("--count", type=int, required=True)
    build.add_argument("--snapshot", required=True)
    serve = modes.add_parser("serve-index")
    serve.add_argument("--index", type=Path, required=True)
    serve.add_argument("--models", type=Path, required=True)
    serve.add_argument("--port", type=int, default=3779)
    judge = modes.add_parser("judge-route")
    judge.add_argument("--cohort", type=Path, required=True)
    judge.add_argument("--judgments", type=Path, required=True)
    judge.add_argument("--snapshot", required=True)
    judge.add_argument("--port", type=int, default=3778)
    replay = modes.add_parser("evaluate")
    for argument in ("catalog", "corpus", "models", "cohort", "cache"):
        replay.add_argument(f"--{argument}", type=Path, required=True)
    replay.add_argument("--judgments", type=Path)
    replay.add_argument("--snapshot", required=True)
    replay.add_argument("--port", type=int, default=3778)
    replay.add_argument("--minimum-task-hits", type=int, default=11)
    replay.add_argument("--compute-hour-rate", type=float, default=0.0)
    args = parser.parse_args()
    if args.command == "cache-passages":
        print(json.dumps(cache_passages(args), indent=2))
        return
    if args.command == "build-index":
        print(json.dumps(build_index(args), indent=2))
        return
    if args.command == "serve-index":
        serve_index(args)
        return
    if args.command == "judge-route":
        print(json.dumps(judge_route(args), ensure_ascii=False, indent=2))
        return
    if not math.isfinite(args.compute_hour_rate) or args.compute_hour_rate < 0:
        parser.error("--compute-hour-rate must be finite and nonnegative")
    print(json.dumps(evaluate(args), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
