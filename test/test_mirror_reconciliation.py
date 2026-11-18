import json
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from catalog_summary import (
    SHALLOW, bare_mirror_checker, mirror_key, mirror_origin_coverage,
    reviewed_mirror_holds, unregistered_attempts, unregistered_tree_coverage,
)


class MirrorReconciliationTest(unittest.TestCase):
    def test_scheduler_rechecks_complete_inventory_and_recounts_after_worker(self):
        from unittest.mock import patch
        from scheduled_mirror import main

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "SPACE_READY").touch()
            census = root / "registry-v3.jsonl"
            urls = ["https://github.com/example/project", "https://example.org/other"]
            census.write_text(json.dumps({"registrations": [{"repository": url} for url in urls]}) + "\n")
            cache = root / "raw/github-registered/sizes.json"
            cache.parent.mkdir(parents=True)
            cache.write_text(json.dumps({"example/project": {"nameWithOwner": "example/project", "diskUsage": 4}}))
            receipt = root / "scheduled-mirror.json"
            prior = json.dumps({"inventory": census.name, "state": "complete", "repositories_remaining": 0})
            receipt.write_text(prior)
            known, other = (root / "repos" / mirror_key(url) for url in urls)
            (known / "objects").mkdir(parents=True)
            (known / "HEAD").touch()
            (known / "shallow").touch()
            other.mkdir()
            with (patch("sys.argv", ["scheduled_mirror", work, "--check-only"]) as argv,
                  patch("scheduled_mirror.shutil.disk_usage") as disk,
                  patch("scheduled_mirror.subprocess.run") as worker, patch("builtins.print") as log):
                disk.return_value.free = 100_000_000_000
                main()
                check = json.loads(log.call_args.args[0])
                self.assertEqual(check["repositories_remaining"], 2)
                self.assertEqual((check["known_pending"], check["unknown_pending"]), (1, 1))
                self.assertEqual(receipt.read_text(), prior)
                worker.assert_not_called()

                # The worker must leave existing incomplete directories untouched.
                argv.pop()
                main()
                worker.assert_not_called()
                self.assertEqual(json.loads(receipt.read_text())["state"], "partial")
                known.rename(root / "old-shallow")
                receipt.write_text(prior)

                def publish(*args, **kwargs):
                    (known / "objects").mkdir(parents=True)
                    (known / "HEAD").touch()
                    return subprocess.CompletedProcess(args, 0)

                (root / "tmp").mkdir()
                (root / "maintenance").mkdir()
                worker.side_effect = publish
                main()
                report = json.loads(receipt.read_text())
                self.assertEqual(report["state"], "partial")
                self.assertEqual((report["repositories_remaining"], report["known_pending"],
                                  report["unknown_pending"]), (1, 0, 1))
                self.assertEqual(report["remaining_budget_bytes"], 128 * 1024**2)
                worker.assert_called_once()
                (other / "objects").mkdir()
                (other / "HEAD").touch()
                argv.append("--check-only")
                main()
                refreshed = json.loads(log.call_args.args[0])
                self.assertEqual(refreshed["state"], "complete")
                self.assertEqual(refreshed["remaining_budget_bytes"], 0)
                self.assertEqual(refreshed["repositories_remaining"], 0)
                self.assertEqual(json.loads(receipt.read_text()), report)
                worker.assert_called_once()

    def test_commit_only_receipt_preserves_exact_tree_evidence(self):
        url = "https://github.com/example/project"
        commit, tree = "a" * 40, "b" * 40
        proof = {"subdir": None, "observed_at": "2026-12-13T21:00:00+00:00"}
        row = {"url": url, "uuid": "uuid", "commit": commit, "status": "verified"}
        coordinate = "uuid", url, None, commit
        coordinates = {}
        attempts = [
            ({**row, "scope_proof": {**proof, "tree": tree}}, {"receipt": "tree.json"}),
            ({**row, "scope_proof": proof}, {"receipt": "commit.json"}),
        ]
        unregistered_tree_coverage(Path("."), [coordinate], lambda _: True,
                                   attempts=attempts, coordinates=coordinates)
        status, scopes = coordinates[coordinate]
        self.assertEqual("tree_verified", status)
        self.assertEqual(("tree.json", tree),
                         (scopes["whole_history"]["receipt"], scopes["whole_history"]["tree"]))

    def test_archived_file_order_does_not_replace_newer_tree_proof(self):
        url = "https://github.com/example/project"
        commit, tree = "a" * 40, "b" * 40
        coordinate = "uuid", url, None, commit
        row = {"url": url, "uuid": "uuid", "commit": commit, "status": "verified"}
        newer, older = "2026-12-13T23:00:00+00:00", "2026-12-13T21:00:00+00:00"
        attempts = [
            ({**row, "scope_proof": {"tree": tree, "observed_at": observed}},
             {"receipt": receipt, "observed_at": observed})
            for receipt, observed in (("a-newer.json", newer), ("z-older.json", older))
        ]
        for receipts in (attempts, attempts[::-1]):
            with self.subTest(order=[source["receipt"] for _, source in receipts]):
                coordinates = {}
                result = unregistered_tree_coverage(Path("."), [coordinate], lambda _: True,
                                                    attempts=receipts, coordinates=coordinates)
                self.assertEqual(newer, result["github.com"]["last_verified_at"])
                self.assertEqual("a-newer.json", coordinates[coordinate][1]["whole_history"]["receipt"])

    def test_equal_observation_preserves_both_history_scopes(self):
        url = "https://github.com/example/project"
        commit, tree = "a" * 40, "b" * 40
        coordinate = "uuid", url, None, commit
        proof = {"tree": tree, "observed_at": "2026-12-13T23:00:00+00:00"}
        row = {"url": url, "uuid": "uuid", "commit": commit, "status": "verified", "scope_proof": proof}
        attempts = [
            ({**row, "history_scope": scope}, {"receipt": f"{name}.json"})
            for scope, name in (("whole_history", "whole"), (SHALLOW, "shallow"))
        ]
        for receipts in (attempts, attempts[::-1]):
            with self.subTest(order=[source["receipt"] for _, source in receipts]):
                coordinates = {}
                host = unregistered_tree_coverage(Path("."), [coordinate], lambda _: True,
                                                  attempts=receipts, coordinates=coordinates)["github.com"]
                self.assertEqual("whole_history", host["trees"]["uuid"]["history_scope"])
                self.assertEqual({"whole_history", SHALLOW}, set(host["current_by_history_scope"]))
                self.assertEqual({"whole.json", "shallow.json"},
                                 {entry["receipt"] for entry in coordinates[coordinate][1].values()})

    def test_receipt_scope_and_current_pin_control_origin_completion(self):
        complete, label, demand, stale, hold = (
            f"https://github.com/example/{name}" for name in ("full", "label", "demand", "stale", "hold")
        )
        commit, changed = "a" * 40, "b" * 40
        older = "2026-12-13T21:00:00+00:00"
        newer = "2026-12-13T22:00:00+00:00"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for url, store in ((complete, "repos"), *(
                    (url, "repos-unregistered-shallow") for url in (label, demand, stale))):
                path = root / store / mirror_key(url)
                (path / "objects").mkdir(parents=True)
                (path / "HEAD").touch()
            archived = root / "repos-unregistered/tranches"
            archived.mkdir(parents=True)
            proof = {"subdir": None, "observed_at": older}
            receipts = [{"url": url, "uuid": uuid, "commit": commit, "history_scope": SHALLOW,
                         "scope_proof": proof, "status": "verified"}
                        for url, uuid in ((label, "label-a"), (label, "label-b"),
                                          (demand, "demand"), (stale, "stale"))]
            old = {"observed_at": older, "results": receipts}
            (archived / "prior.json").write_text(json.dumps(old))
            failure = {**receipts[0], "status": "timeout", "scope_proof": None}
            (root / "repos-unregistered/tranche.json").write_text(json.dumps(
                {"observed_at": newer, "results": [failure]}))
            evidence = root / "maintenance/probe.json"
            evidence.parent.mkdir()
            evidence.write_text('{"http_status":410}\n')
            decision = {"origin": hold, "registry_generation": "g1", "scope": "unregistered_label_only",
                        "reason": "provider_retired_origin", "evidence": str(evidence.relative_to(root)),
                        "evidence_sha256": sha256(evidence.read_bytes()).hexdigest()}
            (evidence.parent / "mirror-origin-holds.jsonl").write_text(json.dumps(decision) + "\n")
            holds = reviewed_mirror_holds(root, "g1")
            self.assertEqual({}, reviewed_mirror_holds(root, "g2"))
            evidence.write_text("{}\n")
            with self.assertRaisesRegex(ValueError, "checksum differs"):
                reviewed_mirror_holds(root, "g1")

            attempts = list(unregistered_attempts(root))
            coordinates = {}
            verified_bare = bare_mirror_checker()
            rows = [(row["uuid"] + "-new", label, "lib", commit) if row["url"] == label
                    else (row["uuid"], row["url"], None, changed if row["url"] == stale else commit)
                    for row in receipts]
            unregistered_tree_coverage(root, rows, verified_bare, attempts=attempts, coordinates=coordinates)
            details = {"origins": [], "exact_source_backfill_rows": []}
            result = mirror_origin_coverage(root, {complete}, {label, demand, stale, hold}, {demand},
                                            attempts, coordinates, verified_bare, holds, details)

        self.assertEqual(1, result["registered"]["counts"]["verified_whole_history"])
        self.assertEqual(1, result["unregistered_whole_history"]["counts"]["pending"])
        self.assertEqual(
            {"eligible": 3, "completed": 1, "verified_whole_history": 0,
             "approved_depth_one": 1, "terminal_hold": 1, "pending": 1},
            result["unregistered_label_only"]["by_host"]["github.com"])
        self.assertEqual({"commit_verified_tree_unrecorded": 1, "awaiting_matching_mirror_receipt": 3},
                         result["exact_source_backfill"])
        self.assertEqual(5, len(details["origins"]))
        self.assertEqual(4, len(details["exact_source_backfill_rows"]))


if __name__ == "__main__":
    unittest.main()
