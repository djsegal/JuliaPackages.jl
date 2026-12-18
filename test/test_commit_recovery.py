from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import refresh_catalog as refresh
from catalog_release import compress


class CommitRecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "maintenance"
        self.state.mkdir()
        self.old = {"catalog_sha256": "a" * 64, "loaded_at": "old"}
        self.receipt = self.state / "catalog-refresh.json"
        refresh.atomic_json(self.receipt, self.old)
        self.raw = self.root / "catalog-staged.jsonl"
        self.archive = self.root / "catalog-staged.jsonl.gz"
        self.raw.write_bytes(b'{"uuid":"new"}\n')
        self.history = self.state / "fixture-tombstones-staged.json"
        self.history.write_bytes(b'{}')
        self.pin = compress(self.raw, self.archive)
        self.folder = self.root / "snapshots" / self.pin
        with patch("catalog_snapshots.STOP_AT", 0):
            self.assertEqual(self.pin, refresh.retain(self.archive, self.root))
        self.job = {"previous": self.old, "catalog_sha256": self.pin, "registry_generation": "g",
                    "inputs_sha256": "b" * 64, "rails_projection_sha256": "c" * 64, "counts": {"packages": 1},
                    "raw_sha256": sha256(self.raw.read_bytes()).hexdigest(),
                    "history_sha256": sha256(self.history.read_bytes()).hexdigest()}
        self.pending = self.state / "catalog-commit.json"
        refresh.atomic_json(self.pending, self.job)

    def test_partial_rename_reuses_committed_database(self):
        self.raw.replace(self.root / "catalog.jsonl")
        with (patch.object(refresh, "projected_snapshot", return_value=self.pin, create=True),
              patch.object(refresh, "resume_passage_tail", return_value=True) as resume,
              patch.object(refresh, "import_catalog") as importer):
            refresh.publish(self.root)
            importer.assert_not_called()
            resume.assert_called_once()
        self.assertEqual(self.pin, refresh.read_json(self.receipt)["catalog_sha256"])
        self.assertEqual(self.pin, (self.root / "catalog.sha256").read_text().split()[0])
        self.assertEqual(self.job["counts"], refresh.read_json(self.root / "catalog-counts.json"))
        self.assertEqual("pending", refresh.read_json(self.state / "passage-tail.json")["state"])
        self.assertFalse(self.pending.exists())

    def test_rollback_leaves_old_files_and_receipt(self):
        with patch.object(refresh, "projected_snapshot", return_value=self.old["catalog_sha256"]):
            refresh.recover_commit(self.root)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.old, refresh.read_json(self.receipt))
        self.assertFalse((self.root / "catalog.jsonl").exists())

    def test_bad_staged_file_fails_before_any_rename(self):
        self.history.write_bytes(b'{"different":true}')
        with patch.object(refresh, "projected_snapshot", return_value=self.pin):
            with self.assertRaisesRegex(ValueError, "checksum"):
                refresh.recover_commit(self.root)
        self.assertTrue(self.raw.exists())
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.old, refresh.read_json(self.receipt))

    def test_unknown_database_and_superseded_receipt_are_preserved(self):
        with patch.object(refresh, "projected_snapshot", return_value="e" * 64):
            with self.assertRaises(ValueError):
                refresh.recover_commit(self.root)
        newer = {"catalog_sha256": "f" * 64}
        refresh.atomic_json(self.receipt, newer)
        with patch.object(refresh, "projected_snapshot", return_value=self.pin):
            with self.assertRaises(ValueError):
                refresh.recover_commit(self.root)
        self.assertEqual(newer, refresh.read_json(self.receipt))
        self.assertTrue(self.pending.exists())

    def test_database_reverted_after_first_rename(self):
        self.raw.replace(self.root / "catalog.jsonl")
        with patch.object(refresh, "projected_snapshot", return_value=self.old["catalog_sha256"]):
            with self.assertRaisesRegex(ValueError, "reverted"):
                refresh.recover_commit(self.root)
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.old, refresh.read_json(self.receipt))

    def test_restart_after_receipt_preserves_load_time(self):
        with patch.object(refresh, "projected_snapshot", return_value=self.pin):
            refresh.recover_commit(self.root)
            original = self.receipt.read_bytes()
            refresh.atomic_json(self.pending, self.job)
            refresh.recover_commit(self.root)
        self.assertEqual(original, self.receipt.read_bytes())
        self.assertFalse(self.pending.exists())

    def test_import_keeps_lock_through_rails_startup(self):
        with refresh.ExitStack() as stack, patch.object(refresh.subprocess, "run") as run:
            lock = refresh.publication_lock(stack, self.root, False)
            refresh.import_catalog(self.root, self.raw, self.root, self.history, lock=lock, snapshot=self.pin)
            self.assertEqual((lock.fileno(),), run.call_args.kwargs["pass_fds"])

    def test_bad_release_feed_prevents_recovery_before_and_after_receipt(self):
        path = self.folder / "changes.json"
        saved = path.read_bytes()
        with patch.object(refresh, "projected_snapshot", return_value=self.pin):
            for completed in (False, True):
                if completed:
                    refresh.recover_commit(self.root)
                    refresh.atomic_json(self.pending, self.job)
                prior = self.receipt.read_bytes()
                path.write_bytes(b"[]")
                with self.subTest(completed=completed), self.assertRaisesRegex(ValueError, "changes.json"):
                    refresh.recover_commit(self.root)
                self.assertEqual(prior, self.receipt.read_bytes())
                self.assertTrue(self.pending.exists())
                path.write_bytes(saved)

    def test_reuse_rejects_bad_snapshot_components(self):
        other = self.root / "other.gz"
        self.raw.write_bytes(b'{"uuid":"new","name":"Fixture","release_observations":'
                             b'[{"registry":"g","version":"1","tree":"t","status":"s","observed_at":"now"}]}\n')
        pin = compress(self.raw, other)
        self.enterContext(patch("catalog_snapshots.STOP_AT", 0))
        refresh.retain(other, self.root, self.pin)
        folder = self.root / "snapshots" / pin
        source = self.root / "independent.gz"
        source.write_bytes(other.read_bytes())
        for name in ("manifest-compact.json", "observations.json", "changes.json", "pkgeval-history.jsonl.gz",
                     "delta.jsonl.gz", "package-feeds/new.json", "catalog.jsonl.gz"):
            path = folder / name
            saved = path.read_bytes()
            path.write_bytes(b"{}")
            with self.subTest(name=name), self.assertRaises(ValueError):
                refresh.retain(source, self.root)
            path.write_bytes(saved)
        extra = folder / "package-feeds/zzz.json"
        extra.write_bytes(b"{}")
        with self.assertRaises(ValueError):
            refresh.retain(source, self.root)
        extra.unlink()
        self.assertEqual(pin, refresh.retain(source, self.root))

    def test_legacy_feed_requires_exact_reconstruction(self):
        for name in ("manifest.json", "manifest-compact.json"):
            path = self.folder / name
            manifest = json.loads(path.read_bytes())
            del manifest["changes_sha256"]
            path.write_text(json.dumps(manifest))
        refresh.verify_snapshot(self.folder, self.pin)
        (self.folder / "changes.json").write_bytes(b"[]")
        with self.assertRaisesRegex(ValueError, "changes.json"):
            refresh.verify_snapshot(self.folder, self.pin)
