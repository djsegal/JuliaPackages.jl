import gzip
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from catalog_snapshots import retain
from pkgeval_feed import GENERAL, SNAPSHOT_HISTORY, load_snapshot_history, restore_historical_results

UUID = "00000000-0000-4000-8000-000000000001"
TREE = "f" * 40


class PkgEvalHistoryTest(unittest.TestCase):
    def test_only_exact_old_release_is_carried_after_current_rollover(self):
        previous = {"uuid": UUID, "registry": GENERAL, "version": "1.0.0", "tree": TREE,
                    "status": "test", "run": "daily-2026-12-11"}
        newer = {**previous, "status": "fail", "run": "daily-2026-12-12"}
        current = {**previous, "version": "2.0.0", "run": "daily-2026-12-12"}
        package = {
            "uuid": UUID, "latest_version": "2.0.0", "pkgeval": current,
            "registrations": [{"registry": {"uuid": GENERAL}, "versions": {
                "1.0.0": {"git-tree-sha1": TREE}, "2.0.0": {"git-tree-sha1": TREE},
                "1.1.0": {"git-tree-sha1": TREE, "yanked": True},
            }}],
        }
        restore_historical_results(package, [
            previous, newer, current,
            {**newer, "version": "1.1.0"},
            {**newer, "tree": "0" * 40},
            {**newer, "uuid": "other"},
            {**newer, "registry": "other"},
        ])
        self.assertEqual(package["historical_pkgeval"], [newer])
        self.assertEqual(package["pkgeval"], current)

    def test_retained_projection_and_legacy_snapshot_have_identical_history(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        observation = {"uuid": UUID, "registry": GENERAL, "version": "1.0.0", "tree": TREE,
                       "status": "test", "run": "daily-2026-12-11"}
        package = {"uuid": UUID, "name": "Example", "pkgeval": observation}
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "catalog.jsonl.gz"
            archive.write_bytes(gzip.compress((json.dumps(package) + "\n").encode(), mtime=0))
            snapshot = root / "snapshots" / retain(archive, root)
            projection = snapshot / SNAPSHOT_HISTORY
            manifest_path = snapshot / "manifest-compact.json"
            manifest = json.loads(manifest_path.read_text())
            self.assertEqual(manifest["pkgeval_history_sha256"], sha256(projection.read_bytes()).hexdigest())
            self.assertEqual(load_snapshot_history(snapshot), {UUID: [observation]})
            projection.write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "checksum"):
                load_snapshot_history(snapshot)
            del manifest["pkgeval_history_sha256"]
            manifest_path.write_text(json.dumps(manifest))
            self.assertEqual(load_snapshot_history(snapshot), {UUID: [observation]})
