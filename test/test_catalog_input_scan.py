from hashlib import sha256
import json
import fcntl
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from catalog_input_scan import directory_stamps
import refresh_catalog
from refresh_catalog import file_stamp


class CatalogInputScanTest(TestCase):
    def test_scheduled_refresh_resumes_the_published_passage_tail(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            maintenance = root / "maintenance"
            maintenance.mkdir()
            snapshot = "a" * 64
            generation = "b" * 64
            tail = {"snapshot": snapshot, "registry_generation": generation, "state": "pending"}
            refresh_catalog.atomic_json(maintenance / "passage-tail.json", tail)
            refresh_catalog.atomic_json(maintenance / "catalog-refresh.json", {"catalog_sha256": snapshot})
            refresh_catalog.atomic_json(maintenance / "general-feed.json", {"active": generation})
            summary_path = refresh_catalog.coverage_path(root, snapshot)
            summary_path.parent.mkdir(parents=True)
            summary = {"catalog_revision": snapshot}
            refresh_catalog.atomic_json(summary_path, summary)
            checksum = root / "catalog.sha256"
            checksum.write_text("wrong\n")

            with patch.object(refresh_catalog, "publish_coverage") as coverage:
                with self.assertRaisesRegex(ValueError, "differs from the published catalog"):
                    refresh_catalog.publish(root)
                coverage.assert_not_called()
                checksum.write_text(f"{snapshot}  catalog.jsonl\n")
                refresh_catalog.publish(root)
                coverage.assert_called_once_with(
                    root, root / "catalog.jsonl", refresh_catalog.SCRIPTS.parent.parent / "julia_packages",
                    generation, snapshot, base_summary=summary,
                )

    def test_fingerprint_matches_glob_and_stat_after_input_changes(self):
        def digest(stamps):
            return sha256(json.dumps(sorted(stamps)).encode()).hexdigest()

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "inputs"
            directory.mkdir()
            first = directory / "first.json"
            first.write_text('{"value":1}')
            os.utime(first, ns=(1234567890123456789, 1234567890123456789))
            (directory / "ignored.partial").write_text("{}")
            (directory / ".visible-to-glob.json").write_text("{}")
            (directory / "linked.json").symlink_to(first.name)
            (directory / "folder.json").mkdir()

            def scan():
                expected = digest(map(file_stamp, directory.glob("*.json")))
                self.assertEqual(expected, digest(directory_stamps(directory, file_stamp)[0]))
                return expected

            original = scan()
            replacement = directory / "next.partial"
            replacement.write_text('{"value":222}')
            replacement.replace(first)
            changed = scan()
            self.assertNotEqual(original, changed)

            first.write_text('{"value":333}')
            os.utime(first, ns=(1234567890123456790, 1234567890123456790))
            modified = scan()
            self.assertNotEqual(changed, modified)

            (directory / "linked.json").rename(directory / "linked.ignored")
            missing = scan()
            self.assertNotEqual(modified, missing)
            self.assertEqual([], directory_stamps(directory / "absent", file_stamp)[0])

    def test_publication_discards_scan_when_a_peer_publishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            maintenance = root / "maintenance"
            maintenance.mkdir()
            receipt = maintenance / "catalog-refresh.json"

            def scan(directory, _stamp):
                if directory == root / "raw/bitbucket-projects":
                    with (maintenance / "refresh.lock").open("a") as peer:
                        fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        receipt.write_text('{"catalog_sha256":"new"}')
                return [], {}

            with (patch.object(refresh_catalog, "file_stamp", side_effect=str),
                  patch.object(refresh_catalog, "staged_paths", return_value=[]),
                  patch.object(refresh_catalog, "directory_stamps", side_effect=scan),
                  patch.object(refresh_catalog, "refresh_readmes") as readmes,
                  patch.object(refresh_catalog, "import_catalog") as importer,
                  patch.object(refresh_catalog, "publish_coverage") as coverage):
                refresh_catalog.publish(root)
                readmes.assert_not_called()
                importer.assert_not_called()
                coverage.assert_not_called()
