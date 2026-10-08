"""Regression checks for exact extraction and gated retrieval."""
import gzip
from hashlib import sha256
import io
from pathlib import Path
from types import SimpleNamespace
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from passage_pilot import archive_path, archive_tree, extract_archive, git_object
from retrieval_eval import PassageIndex, VectorCache, build_index, cited_answer, evidence_key, fuse, promotion_gate, score


class RetrievalQualityTest(unittest.TestCase):
    def test_exact_archive_extensions_and_examples(self):
        paths = {
            "src/Fixtures.jl": b"module Fixtures\nend\n",
            "ext/FixturesExt.jl": b"Base.length(value::Fixture) = 1\n",
            "examples/inspect.jl": b"using Fixtures\nprintln(1)\n",
            "test/runtests.jl": b"fixture_not_documentation() = nothing\n",
        }
        tar = io.BytesIO()
        with tarfile.open(fileobj=tar, mode="w") as archive:
            for path, contents in paths.items():
                member = tarfile.TarInfo(path)
                member.size = len(contents)
                archive.addfile(member, io.BytesIO(contents))
        body = gzip.compress(tar.getvalue())
        tree = archive_tree(body)
        package = {"uuid": "11111111-1111-1111-1111-111111111111", "name": "Fixtures",
                   "latest_version": "1.0", "registrations": [{
                       "registry": {"uuid": "22222222-2222-2222-2222-222222222222"},
                       "versions": {"1.0": {"git-tree-sha1": tree}},
                   }]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = archive_path(root / "release-trees", tree)
            archive.parent.mkdir(parents=True)
            archive.write_bytes(body)
            status, rows = extract_archive(root, package, limit=400)
            self.assertEqual(extract_archive(root, package, limit=400), (status, rows))
            self.assertEqual(status, "indexed")
            self.assertEqual({row["path"]: row["kind"] for row in rows},
                             {"examples/inspect.jl": "example", "ext/FixturesExt.jl": "declaration"})
            for row in rows:
                self.assertEqual(row["tree"], tree)
                self.assertEqual(row["blob"], git_object(b"blob", paths[row["path"]]).hex())
                self.assertEqual(row["sha256"], sha256(row["excerpt"].encode()).hexdigest())
            package["registrations"][0]["versions"]["1.0"]["git-tree-sha1"] = "a" * 40
            self.assertEqual(extract_archive(root, package), ("no_verified_archive", []))

    def test_cache_reuses_content_and_invalidates_each_revision(self):
        try:
            import numpy as np
        except ModuleNotFoundError:
            self.skipTest("Use the offline retrieval environment to exercise embedding storage")
        calls = []

        def embed(texts):
            calls.extend(texts)
            return [np.array([3, 4], dtype=np.float32) for _ in texts]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "vectors.sqlite"
            for revision, preprocessing, texts in (
                ("m1", "p1", ["same", "same"]),
                ("m1", "p1", ["same", "new"]),
                ("m2", "p1", ["same"]),
                ("m2", "p2", ["same"]),
            ):
                with VectorCache(path, revision, preprocessing) as cache:
                    vectors = cache.vectors(texts, embed)
                    self.assertEqual([vector.tolist() for vector in vectors], [[3, 4]] * len(texts))
        self.assertEqual(calls, ["same", "new", "same", "same"])

    def test_fusion_gate_and_exact_answer_review(self):
        first, second = {"uuid": "a"}, {"uuid": "b"}
        self.assertEqual(fuse([first], [second], "identity"), [first])
        self.assertEqual(fuse([], [second], "task"), [])
        self.assertEqual(fuse([first], [second], "symbol"), [first])
        self.assertEqual(fuse([first, second], [second], "task"), [second, first])
        baseline = {"identity_top_one": 10, "task_top_five": 7, "symbol_top_five": 4,
                    "negative_abstentions": 2, "retrieval_negative_abstentions": 2}
        good = {**baseline, "task_top_five": 11}
        self.assertTrue(promotion_gate(baseline, good, 10, 11))
        for bad in ({"identity_top_one": 9}, {"task_top_five": 10}, {"symbol_top_five": 3},
                    {"negative_abstentions": 1}, {"retrieval_negative_abstentions": 1}):
            self.assertFalse(promotion_gate(baseline, {**good, **bad}, 10, 11))

        case = {"query": "specific operation", "intent": "task", "targets": ["a"]}
        proof = dict(uuid="a", registry="r", version="1", tree="tree", blob="blob", path="docs.md",
                     first_line=1, last_line=1, source="immutable URL", excerpt="Supported quote")
        approvals = {case["query"]: {evidence_key(proof)}}
        self.assertEqual(cited_answer(case, [{"evidence": proof}], approvals), proof)
        self.assertIsNone(cited_answer(case, [{"evidence": {**proof, "excerpt": "different"}}], approvals))
        self.assertIsNone(cited_answer({"query": "wrong context"}, [{"evidence": proof}], approvals))
        answered = {"answer": proof, "ms": 500, "hit": True, "packages": [first]}
        abstained = {"answer": None, "ms": 500, "hit": False, "packages": [second]}
        counts = score([{**case, "fused": answered}, {"intent": "negative", "fused": abstained}], "fused", 36)
        self.assertEqual(counts["supported_answers"], 1)
        self.assertEqual(counts["negative_abstentions"], 1)
        self.assertEqual(counts["elapsed_seconds_per_useful_answer"], 1)
        self.assertEqual(counts["estimated_compute_cost_per_useful_answer"], 0.01)

    def test_index_resumes_without_reembedding_or_losing_passage_coordinates(self):
        try:
            import numpy as np
        except ModuleNotFoundError:
            self.skipTest("Use the offline retrieval environment to exercise embedding storage")
        import json

        calls = []

        class Embedder:
            embedding_size = 2

            def passage_embed(self, texts):
                calls.extend(texts)
                return [[1, 0] if text == "one" else [0, 1] for text in texts]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(index=root / "index", passages=root / "export.jsonl",
                                   cache=root / "cache.sqlite", models=root, snapshot="snapshot", count=4097)
            owner = str(UUID(int=1))
            args.passages.write_text((json.dumps(["a" * 64, owner, "one"]) + "\n") * 4096
                                     + json.dumps(["b" * 64, str(UUID(int=2)), "two"]) + "\n")
            with patch("retrieval_eval.local_embedder", return_value=Embedder()):
                with patch("retrieval_eval.wait_for_disk", side_effect=[None, None, InterruptedError]):
                    with self.assertRaises(InterruptedError):
                        build_index(args)
                with self.assertRaises(ValueError):
                    PassageIndex(args.index)
                with patch("retrieval_eval.wait_for_disk"):
                    self.assertTrue(build_index(args)["complete"])
                self.assertEqual(calls, ["one", "two"])
            index = PassageIndex(args.index)
            self.assertEqual(index.snapshot, args.snapshot)
            self.assertEqual(index.search(np.array([1, 0], dtype="<f4")), [{"uuid": owner, "passage_id": "a" * 64}])


if __name__ == "__main__":
    unittest.main()
