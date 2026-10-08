import fcntl
import gzip
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from catalog_snapshots import retain
from catalog_summary import bare_mirror_checker, reconciliation_window, unregistered_tree_coverage
from mirror_repositories import MIRROR_RESERVE, guarded_fetch, refresh_changed_mirrors
from mirror_unregistered import refresh_mirror
from recover_release_trees import (
    REVIEWED_LARGE_CUSTODY, archive_tree, install_large_archive, receipt_archive, receipt_archive_path, receipt_limit,
)
from refresh_catalog import atomic_json, publish_coverage, reconcile_registries, record_daily_publication, replay_search
from resume_discovery import main as resume_discovery, reconcile_repository_partition


class CatalogPublicationTest(unittest.TestCase):
    def test_large_reviewed_archive_is_counted_with_existing_build_limit(self):
        import io
        import tarfile

        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w") as archive:
            data = b"name = 'Example'\n"
            member = tarfile.TarInfo("Project.toml")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        wire = gzip.compress(payload.getvalue())
        tree, digest = archive_tree(wire), sha256(wire).hexdigest()
        store = self.root / "release-trees"
        store.mkdir()
        source = self.root / "staged.tar.gz"
        source.write_bytes(wire)
        target = store / f"{tree}.tar.gz"
        url = f"https://storage.julialang.net/package/example/{tree}"
        with (patch("recover_release_trees.COMPRESSED_LIMIT", 32),
              patch("recover_release_trees.MIRROR_FLOOR", 0)):
            result = install_large_archive(self.root, (source, digest),
                                           {"source": url, "archive_bytes": len(wire)}, {}, {}, tree, url, target)
            receipt = {**result, "tree": tree}
            self.assertEqual(REVIEWED_LARGE_CUSTODY, result["custody_bound"])
            self.assertEqual(target, receipt_archive_path(store, receipt))
            self.assertEqual(32, receipt_limit(receipt))
            self.assertIsNone(receipt_archive(store, receipt))

    def test_mirror_rate_limit_defers_only_affected_host(self):
        def clone(command, root, timeout, *, log, reserve_bytes):
            self.assertEqual(MIRROR_RESERVE + 1024, reserve_bytes)
            if command == ["limited"]:
                log.write(b"fatal: The requested URL returned error: 429\n")
                return "worker_exit"
            return "verified"

        with (patch("mirror_repositories.run_guarded", side_effect=clone) as fetch,
              patch("mirror_repositories.time", return_value=100_000) as now,
              (self.root / "mirror-test.log").open("a") as log):
            def invoke(host, command):
                return guarded_fetch([command], self.root, f"https://{host}/repo", 10,
                                     log=log, reserve_bytes=1024)

            self.assertEqual("forge_rate_limited", invoke("one.example", "limited"))
            self.assertEqual("forge_cooldown", invoke("one.example", "limited"))
            self.assertEqual("verified", invoke("two.example", "ok"))
            now.return_value += 3600
            self.assertEqual("forge_rate_limited", invoke("one.example", "limited"))
            now.return_value += 3600
            self.assertEqual("forge_cooldown", invoke("one.example", "limited"))
            self.assertEqual(3, fetch.call_count)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.state = self.root / "maintenance"
        self.state.mkdir()

    def test_receipt_only_delta_and_distinct_tombstone_reasons(self):
        previous = self.root / "previous.gz"
        previous.write_bytes(gzip.compress(b'{"uuid":"a","build":{"install":false}}\n{"uuid":"b"}\n{"uuid":"c"}\n{"uuid":"d"}\n'))
        latest = self.root / "latest.gz"
        latest.write_bytes(gzip.compress(b'{"uuid":"a","build":{"install":true}}\n{"uuid":"d"}\n'))
        with patch("catalog_snapshots.STOP_AT", 0):
            before = retain(previous, self.root)
            after = retain(latest, self.root, before, tombstones={"b": [{"reason": "fixture"}]})
        folder = self.root / "snapshots" / after
        delta_path = folder / "delta.jsonl.gz"
        delta = [json.loads(row) for row in gzip.decompress(delta_path.read_bytes()).splitlines()]
        self.assertEqual(["a", "b", "c"], [row["uuid"] for row in delta])
        self.assertTrue(delta[0]["package"]["build"]["install"])
        self.assertEqual(["reviewed_fixture_exclusion", "absent_from_catalog"], [row["reason"] for row in delta[1:]])
        manifest = json.loads((folder / "manifest.json").read_bytes())
        self.assertEqual(sha256(delta_path.read_bytes()).hexdigest(), manifest["delta"]["sha256"])
        window = {"window_days": 7, "registries": {"unchanged": 1}}
        record_daily_publication(self.root, after, "registry", {"catalog_uuids": 2, "weekly_reconciliation": window})
        receipt = json.loads(next((self.state / "catalog-daily").glob("*.json")).read_bytes())
        self.assertEqual((after, manifest["delta"], window),
                         (receipt["snapshot"], receipt["delta"], receipt["weekly_reconciliation"]))

    def test_retry_unchanged_event_feed_without_retiring_registered_mirror(self):
        url = "https://github.com/example/project"
        (self.root / "SPACE_READY").touch()
        mirror = self.root / "repos" / (sha256(url.encode()).hexdigest() + ".git")
        mirror.mkdir(parents=True)
        census = self.root / "registry.jsonl"
        with (patch("mirror_repositories.repository_urls", return_value=iter([url])) as urls,
              patch("mirror_repositories.time", side_effect=[100, 100, 100, 86501, 86501]),
              patch("mirror_repositories.MIRROR_FLOOR", 0),
              patch("mirror_repositories.guarded_fetch", side_effect=["timeout", "verified"]) as fetch,
              patch("mirror_repositories.observe")):
            refresh_changed_mirrors(self.root, census, {"example/project"})
            receipt = self.state / "registered-mirror-refresh.json"
            self.assertEqual("timeout", json.loads(receipt.read_bytes())[url]["result"])
            urls.return_value = [url]
            refresh_changed_mirrors(self.root, census, set())
            self.assertEqual(2, fetch.call_count)
        self.assertTrue(mirror.is_dir())
        self.assertNotIn("next_retry_at", json.loads(receipt.read_bytes())[url])

    def test_bare_mirror_inventory_keeps_the_filesystem_witnesses(self):
        repos = self.root / "repos"
        complete = repos / "complete.git"
        incomplete = repos / "incomplete.git"
        (complete / "objects").mkdir(parents=True)
        (complete / "HEAD").touch()
        (incomplete / "HEAD").mkdir(parents=True)
        (incomplete / "objects").touch()

        with patch("catalog_summary.os.listdir", wraps=os.listdir) as listdir:
            verified_bare = bare_mirror_checker()
            self.assertTrue(verified_bare(complete))
            self.assertTrue(verified_bare(complete))
            self.assertFalse(verified_bare(incomplete))
            self.assertFalse(verified_bare(repos / "absent.git"))
            listdir.assert_called_once_with(repos)

        with patch("catalog_summary.os.listdir", side_effect=PermissionError):
            self.assertTrue(bare_mirror_checker()(complete))

    def test_unregistered_pinned_change_keeps_old_commit_and_proves_new_tree(self):
        work = self.root / "source"
        mirror = self.root / "repos-unregistered" / (sha256(b"https://example.org/project").hexdigest() + ".git")
        mirror.parent.mkdir()
        env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
               "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_EMAIL": "test@example.invalid",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

        def git(*args):
            return subprocess.check_output(["git", *map(str, args)], env=env, stderr=subprocess.PIPE, text=True).strip()

        git("init", "--quiet", work)
        uuid = "00000000-0000-0000-0000-000000000001"
        (work / "Project.toml").write_text(f'name = "Example"\nuuid = "{uuid}"\n')
        (work / "src").mkdir()
        module = work / "src/Example.jl"
        module.write_text("module Example\nend\n")
        git("-C", work, "add", ".")
        git("-C", work, "commit", "-qm", "Initial")
        before = git("-C", work, "rev-parse", "HEAD")
        git("clone", "--bare", work, mirror)
        module.write_text("module Example\nvalue = 2\nend\n")
        git("-C", work, "commit", "-qam", "Changed source")
        after = git("-C", work, "rev-parse", "HEAD")
        row = {"uuid": uuid, "name": "Example", "url": "https://example.org/project",
               "repository": "https://example.org/project", "clone_url": str(work), "subdir": None,
               "commit": after, "history_scope": "whole_history", "budget_kib": 1024}
        with ((self.root / "mirror.log").open("a") as log,
              patch("mirror_repositories.MIRROR_RESERVE", 0), patch("storage_guard.STOP_AT", 0)):
            status, proof, _ = refresh_mirror(self.root, row, mirror, ["git"], env, log, 0)
        self.assertEqual("verified", status)
        self.assertEqual(before, git("-C", mirror, "rev-parse", "HEAD"))
        self.assertEqual(after, git("-C", mirror, "rev-parse", f"refs/juliapackages/catalog/{after}"))
        self.assertEqual(git("-C", work, "rev-parse", "HEAD^{tree}"), proof["tree"])
        atomic_json(mirror.parent / "tranche.json", {"results": [{**row, "scope_proof": proof, "status": status}]})
        result = unregistered_tree_coverage(self.root, [(uuid, row["url"], None, after),
                                                        ("unverified", row["url"], None, before)])
        host = result["example.org"]
        self.assertEqual({"tree_verified": 1, "awaiting_matching_mirror_receipt": 1}, host["latest"])
        self.assertEqual(proof["tree"], host["trees"][uuid]["tree"])

    def test_scheduled_discovery_can_finish_while_publication_is_busy(self):
        (self.root / "tmp").mkdir()
        (self.root / "SPACE_READY").touch()
        commands = []

        def run(command, **_options):
            commands.append(command)
            return subprocess.CompletedProcess(command, 1 if command[0] == "pgrep" else 0)

        with (self.state / "refresh.lock").open("a") as publication:
            fcntl.flock(publication, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (patch.object(sys, "argv", ["resume_discovery.py", str(self.root)]),
                  patch("resume_discovery.Path.is_mount", return_value=True),
                  patch("resume_discovery.subprocess.run", side_effect=run),
                  patch("resume_discovery.archive_origins"),
                  patch("resume_discovery.refresh_linked_sources", return_value=True),
                  patch("resume_discovery.reconcile_repository_partition"),
                  patch("resume_discovery.refresh_sources") as acquire,
                  patch("resume_discovery.refresh_activity") as activity):
                resume_discovery()

        acquire.assert_called_once_with(self.root)
        activity.assert_called_once_with(self.root, limit=24)

        scripts = {Path(command[1]).name for command in commands}
        self.assertIn("discover.py", scripts)
        self.assertIn("fetch_label_evidence.py", scripts)
        self.assertNotIn("refresh_catalog.py", scripts)
        self.assertTrue((self.state / "github-code-discovery.done").is_file())

    def test_weekly_reconciliation_checks_due_authority_and_partition(self):
        generation = self.root / "registry-current" / "generation"
        generation.mkdir(parents=True)
        commit = "1" * 40
        atomic_json(self.state / "general-feed.json", {"active": "generation", "sources": {}})
        with (patch("refresh_catalog.inventory_sources", return_value={"authority": {"archive": f"owner--repo-{commit}.tar.gz"}}),
              patch("refresh_catalog.public_repository", return_value="owner/repo"),
              patch("refresh_catalog.probe_head", return_value={"commit": commit}) as probe,
              patch("refresh_catalog.STOP_AT", 0)):
            reconcile_registries(self.root)
            reconcile_registries(self.root)
            probe.assert_called_once_with("owner/repo")
        registries = json.loads((self.state / "general-feed.json").read_bytes())["sources"]
        cache = self.root / "discovery"
        (cache / "coverage").mkdir(parents=True)
        partition = "github-2024-01-01-2024-12-31"
        atomic_json(cache / "coverage" / f"{partition}.json",
                    {"partition": partition, "status": "pages_observed", "expected_pages": 1})
        with patch("resume_discovery.github_search", return_value={"total_count": 0, "items": [], "incomplete_results": False}) as search:
            reconcile_repository_partition(cache, self.state)
            reconcile_repository_partition(cache, self.state)
            search.assert_called_once()
        checked = json.loads((self.state / "weekly-github" / f"{partition}.json").read_bytes())
        result = reconciliation_window(registries, [("github", checked["status"], checked["verified_at"]),
                                                   ("codeberg", "pages_observed", 1)], datetime.now(timezone.utc))
        self.assertEqual({"unchanged": 1}, result["registries"])
        self.assertEqual({"github": {"pages_observed": 1}, "codeberg": {"due": 1}}, result["forge_partitions"])

    def test_successful_publication_tail_records_daily_delta_and_dispatches_replay(self):
        pin = "f" * 64
        summary = {"catalog_uuids": 2, "weekly_reconciliation": {"window_days": 7}}
        with (patch("refresh_catalog.passage_gap_page", return_value={"through": "", "missing": []}),
              patch("refresh_catalog.refresh_passages", return_value={"stage": "complete"}),
              patch("refresh_catalog.refresh_summary", return_value=summary),
              patch("refresh_catalog.replay_search") as replay):
            publish_coverage(self.root, self.root / "catalog.jsonl", self.root, "registry", pin)
        replay.assert_called_once_with(self.root, self.root, pin)
        self.assertEqual("complete", json.loads((self.state / "passage-tail.json").read_bytes())["state"])
        self.assertEqual(pin, json.loads(next((self.state / "catalog-daily").glob("*.json")).read_bytes())["snapshot"])

    def test_replay_retries_failures_and_runs_once_for_each_import(self):
        pin = "f" * 64
        publication = self.state / "catalog-refresh.json"
        atomic_json(publication, {"catalog_sha256": pin, "loaded_at": "first"})
        failure = subprocess.CompletedProcess([], 1, "", "wrong snapshot")
        success = subprocess.CompletedProcess([], 0, json.dumps({"snapshot": pin}), "")
        with patch("refresh_catalog.subprocess.run", side_effect=[failure, success, success]) as run:
            replay_search(self.root, self.root, pin, port=3778)
            replay_search(self.root, self.root, pin, port=3778)
            replay_search(self.root, self.root, pin, port=3778)
            self.assertEqual(2, run.call_count)
            atomic_json(publication, {"catalog_sha256": pin, "loaded_at": "second"})
            replay_search(self.root, self.root, pin, port=3778)
        self.assertEqual(["--port", "3778", "--snapshot", pin, "--minimum-task-hits", "7"], run.call_args.args[0][-6:])
        self.assertEqual(0, json.loads((self.state / "search-replay.json").read_bytes())["exit_code"])


if __name__ == "__main__":
    unittest.main()
