from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from check_publication import check, GENERAL, replay_identity


class PublicationHealthTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        checked = self.now.isoformat()
        pin, generation = "a" * 64, "b" * 64
        self.folder = self.root / "snapshots" / pin
        self.m = self.root / "maintenance"
        self.folder.mkdir(parents=True)
        (self.m / "catalog-daily").mkdir(parents=True)
        self.daily = self.m / "catalog-daily/2026-12-18.json"
        identity = dict(snapshot=pin, loaded_at="2026-12-10T00:00:00Z", rails_projection_sha256="c" * 64)
        self.summary = dict(queries=40, identity_top_one=10, identity_total=10, task_top_five=11, task_total=14)
        self.general = dict(checked_at=checked, outcome="unchanged", observed_head="d" * 40, commit="d" * 40)
        self.docs = {
            self.m / "catalog-refresh.json": dict(catalog_sha256=pin, loaded_at=identity["loaded_at"],
                                                  rails_projection_sha256=identity["rails_projection_sha256"]),
            self.folder / "manifest-compact.json": dict(snapshot=pin, registry_generation=generation, packages=3),
            self.folder / "coverage.json": dict(catalog_revision=pin, catalog_uuids=3,
                registry_refresh=dict(active_generation=generation), passage_corpus=dict(catalog_revision=pin, current_passages=1)),
            self.m / "general-feed.json": dict(active="e" * 64, sources={GENERAL: self.general}),
            self.m / "passage-tail.json": dict(snapshot=pin, registry_generation=generation, state="complete"),
            self.daily: dict(snapshot=pin, registry_generation=generation, catalog_uuids=3, observed_at=checked),
            self.m / "search-replay.json": dict(identity=identity, exit_code=0, result=dict(
                snapshot=pin, summary=self.summary, results=[dict(query=str(i), matches=[]) for i in range(40)])),
        }
        self.docs[self.m / "search-replay.json"]["identity"] = replay_identity(
            self.docs[self.m / "catalog-refresh.json"], pin, self.docs[self.folder / "coverage.json"]["passage_corpus"])
        (self.root / "catalog.sha256").write_text(pin + "  catalog.jsonl.gz\n")

    def evaluate(self):
        for path, data in self.docs.items():
            path.write_text(json.dumps(data))
        return check(self.root, self.now)

    def test_unchanged_catalog_with_recent_checks(self):
        report = self.evaluate()
        self.assertEqual([], report["problems"])
        self.assertTrue(report["registry_input_differs"])

    def test_fresh_passages_invalidate_old_search_receipt(self):
        self.docs[self.folder / "coverage.json"]["passage_corpus"]["current_passages"] += 1
        self.assertEqual(["Search replay failed or does not match"], self.evaluate()["problems"])

    def test_old_heartbeat_with_healthy_search(self):
        self.now += timedelta(hours=4)
        self.assertEqual(["Publisher heartbeat overdue"], self.evaluate()["problems"])

    def test_stale_general_and_failed_probe(self):
        for patch in (dict(checked_at="2026-12-12T00:00:00Z"), dict(outcome="http_429", checked_at=self.now.isoformat())):
            self.general.update(patch)
            self.assertEqual(["General check failed or stale"], self.evaluate()["problems"])

    def test_interrupted_refresh(self):
        self.docs[self.m / "passage-tail.json"]["state"] = "pending"
        self.docs[self.folder / "coverage.json"].pop("passage_corpus")
        self.docs[self.daily]["snapshot"] = "f" * 64
        self.docs[self.m / "search-replay.json"]["identity"]["snapshot"] = "f" * 64
        self.assertEqual(4, len(self.evaluate()["problems"]))

    def test_incomplete_search_and_missing_receipt(self):
        self.summary["identity_top_one"] = 0
        self.assertEqual(["Search replay failed or does not match"], self.evaluate()["problems"])
        self.daily.unlink()
        with self.assertRaises(ValueError):
            check(self.root, self.now)

    def test_wrong_generation_and_digest(self):
        (self.root / "catalog.sha256").write_text("wrong")
        with self.assertRaisesRegex(ValueError, "disagree"):
            self.evaluate()
        self.docs[self.folder / "coverage.json"]["registry_refresh"]["active_generation"] = "e" * 64
        with self.assertRaisesRegex(ValueError, "generation"):
            self.evaluate()

    def test_unfinished_commit_with_healthy_old_catalog(self):
        (self.m / "catalog-commit.json").write_text("{}")
        self.assertEqual(["Catalog commit incomplete"], self.evaluate()["problems"])

    def test_file_check_rejects_missing_files_and_wrong_public_archive(self):
        from unittest.mock import patch
        self.assertEqual([], self.evaluate()["problems"])
        with self.assertRaises(FileNotFoundError):
            check(self.root, self.now, verify_files=True)
        (self.root / "catalog.jsonl.gz").write_bytes(b"wrong")
        with patch("catalog_snapshots.verify_snapshot") as verify:
            with self.assertRaisesRegex(ValueError, "Published archive differs"):
                check(self.root, self.now, verify_files=True)
            verify.assert_called_once_with(self.folder, self.folder.name)
