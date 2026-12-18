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
from confirm_project_sources import inspect as inspect_project
from catalog_summary import bare_mirror_checker, reconciliation_window, unregistered_tree_coverage
from mirror_repositories import MIRROR_RESERVE, guarded_fetch, recover_quota_partial, refresh_changed_mirrors
from mirror_unregistered import refresh_mirror
from recover_release_trees import (
    REVIEWED_LARGE_CUSTODY, archive_tree, install_large_archive, receipt_archive, receipt_archive_path, receipt_limit,
)
from refresh_catalog import atomic_json, publish_coverage, reconcile_registries, record_daily_publication, replay_search
from resume_discovery import main as resume_discovery, reconcile_repository_partition


class CatalogPublicationTest(unittest.TestCase):
    def test_shallow_project_confirmation_is_local_and_bound_to_origin_and_project(self):
        import confirm_project_sources as sources
        repo = "https://github.com/example/Package.jl"
        row = dict(uuid="target", name="Package", repository=repo, registrations=[], project_blob="a" * 40,
                   forge={"defaultBranchRef": {"target": {"oid": "b" * 40}}})
        (self.root / "catalog.jsonl").write_text(json.dumps(row) + "\n")
        mirror = self.root / "repos-unregistered-shallow" / (sha256(repo.encode()).hexdigest() + ".git")
        mirror.mkdir(parents=True)
        (mirror / "HEAD").touch()
        with (patch.object(sources.subprocess, "check_output", return_value=repo + ".git") as origin,
              patch.object(sources, "inspect", return_value=("confirmed", {"project_blob": "a" * 40})) as inspect):
            result = sources.main(self.root, 1)
            self.assertEqual("verified_shallow_git_commit", result["proofs"][0]["verification"])
            env = inspect.call_args.kwargs["env"]
            self.assertEqual(("1", ""), (env["GIT_NO_LAZY_FETCH"], env["GIT_ALLOW_PROTOCOL"]))
            inspect.return_value = ("confirmed", {"project_blob": "c" * 40})
            self.assertEqual([], sources.main(self.root, 1)["proofs"])
            origin.return_value = repo + "-other"
            self.assertEqual(1, sources.main(self.root, 1)["counts"]["origin_mismatch"])
            self.assertEqual(2, inspect.call_count)

    def test_full_project_confirmation_checks_origin_and_can_use_another_local_store(self):
        import confirm_project_sources as sources
        repo = "https://github.com/example/Package.jl"
        row = dict(uuid="target", name="Package", repository=repo, registrations=[],
                   forge={"defaultBranchRef": {"target": {"oid": "b" * 40}}})
        (self.root / "catalog.jsonl").write_text(json.dumps(row) + "\n")
        mirrors = [self.root / store / (sha256(repo.encode()).hexdigest() + ".git")
                   for store in ("repos", "repos-unregistered")]
        for mirror in mirrors:
            mirror.mkdir(parents=True)
            (mirror / "HEAD").touch()
        with (patch.object(sources.subprocess, "check_output", return_value=repo + "-other") as origin,
              patch.object(sources, "inspect", return_value=("confirmed", {})) as inspect):
            self.assertEqual(1, sources.main(self.root, 1)["counts"]["origin_mismatch"])
            inspect.assert_not_called()
            origin.return_value = repo + ".git"
            inspect.side_effect = [("missing_commit", None), ("confirmed", {"name": "Package"})]
            result = sources.main(self.root, 1)
            self.assertEqual([{"name": "Package"}], result["proofs"])
            self.assertEqual(mirrors, [call.args[1] for call in inspect.call_args_list])
            self.assertEqual(1, result["counts"]["confirmed"])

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

    def test_registered_mirror_shares_unknown_slots_across_ready_hosts(self):
        import mirror_repositories as mirrors
        (self.root / "SPACE_READY").touch()
        sizes = self.state / "sizes.json"
        sizes.write_text("{}")
        urls = [f"https://{host}.example/{i}" for host in "abcd" for i in range(6)]
        ledger = self.state / "registered-mirror-attempts"
        ledger.mkdir()
        recent = ledger / (sha256(urls[0].encode()).hexdigest() + ".json")
        recent.write_text("{}")
        attempts = []

        def fetch(command, root, url, timeout, **kwargs):
            attempts.append(url)
            return {urls[1]: "forge_busy", urls[6]: "forge_rate_limited"}.get(url, "worker_exit")

        with (patch("sys.argv", ["mirror_repositories", str(self.root), "unused", "--pending-sizes",
                                 str(sizes), "--remaining-bytes", str(4 * mirrors.UNKNOWN_QUOTA)]),
              patch.object(mirrors, "repository_claims", return_value=[(url, {}) for url in urls]),
              patch.object(mirrors, "guarded_fetch", side_effect=fetch),
              patch.object(mirrors.shutil, "disk_usage") as disk, patch("builtins.print")):
            disk.return_value.free = mirrors.MIRROR_FLOOR + 4 * mirrors.UNKNOWN_QUOTA
            mirrors.main()
        self.assertEqual([urls[i] for i in (1, 6, 12, 18, 13)], attempts)
        self.assertEqual(4, len(list(ledger.glob("*.json"))))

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

    def test_busy_band_reserves_one_local_proof_and_preserves_acquisition_order(self):
        from mirror_unregistered import order_band
        fresh = [{"uuid": key} for key in ("first", "second", "third")]
        refresh = {"uuid": "refresh", "refresh": True}
        local = [dict(uuid=key, refresh=True, backfill_tree=True) for key in ("a", "b")]
        rows = [*local, refresh, *fresh]
        order_band(rows, reserve_local=False)
        self.assertCountEqual(rows[:3], fresh)
        self.assertEqual(rows[3], refresh)
        self.assertCountEqual(rows[4:], local)
        original = rows.copy()
        order_band(rows, reserve_local=True)
        self.assertEqual(rows, [original[4], *original[:4], original[5]])
        order_band(rows, reserve_local=True)
        self.assertEqual(rows, [original[4], *original[:4], original[5]])

    def test_verified_origin_still_checks_local_sibling_once_without_fetching(self):
        from mirror_unregistered import main, MIRROR_FLOOR, SOURCE_BUDGET, JOB_DISK_LIMIT
        origin = "https://github.com/example/Monorepo.jl"
        revision = "a" * 40
        generation = "b" * 64
        registry = self.root / "registry-current" / generation
        registry.mkdir(parents=True)
        for name in ("registry.jsonl", "dependencies.tsv"):
            (registry / name).touch()
        atomic_json(self.state / "general-feed.json", {"active": generation})
        rows = [dict(name=name, uuid=f"00000000-0000-4000-8000-{i:012}", repository=origin,
                     registrations=[], status="verified", subdir=f"lib/{name}",
                     forge={"url": origin, "isPrivate": False, "diskUsage": 32768,
                            "defaultBranchRef": {"target": {"oid": revision}}})
                for i, name in enumerate(("First", "Second"), 1)]
        archive = gzip.compress("".join(json.dumps(row) + "\n" for row in rows).encode())
        pin = sha256(archive).hexdigest()
        snapshot = self.root / "snapshots" / pin
        snapshot.mkdir(parents=True)
        (snapshot / "catalog.jsonl.gz").write_bytes(archive)
        atomic_json(snapshot / "manifest.json", {"registry_generation": generation})
        (self.root / "catalog.sha256").write_text(pin)
        dest = self.root / "repos-unregistered-shallow"
        (dest / (sha256(origin.encode()).hexdigest() + ".git")).mkdir(parents=True)
        history = self.root / "repos-unregistered/tranches"
        history.mkdir(parents=True)
        first = dict(rows[0], status="verified", url=origin, commit=revision,
                     history_scope="depth_one_blob_limit_1m", scope_proof={"tree": "c" * 40})
        atomic_json(history / "prior.json", {"observed_at": "2026-12-10T00:00:00+00:00", "results": [first]})
        with (patch("sys.argv", ["mirror_unregistered", str(self.root)]) as argv,
              patch("mirror_unregistered.subprocess.check_output", return_value='{"remaining_budget_bytes":0}'),
              patch("mirror_unregistered.shutil.disk_usage") as disk,
              patch("mirror_unregistered.refresh_mirror", return_value=("verified", {"tree": "d" * 40}, 0)) as refresh,
              patch("mirror_unregistered.guarded_fetch") as fetch, patch("builtins.print")):
            disk.return_value.free = MIRROR_FLOOR + SOURCE_BUDGET + JOB_DISK_LIMIT + 256 * 1024 - 1
            main()
            refresh.assert_not_called()
            disk.return_value.free += 1
            main()
            refresh.assert_called_once()
            chosen = refresh.call_args.args[1]
            self.assertTrue(chosen["backfill_tree"])
            self.assertEqual(chosen["budget_kib"], 256)
            self.assertEqual(chosen["uuid"], rows[1]["uuid"])
            main()
            argv.extend(["--uuid", rows[1]["uuid"]])
            main()
            refresh.assert_called_once()
            fetch.assert_not_called()

    def test_regression_feed_retains_distinct_baselines_without_duplicate_events(self):
        from catalog_snapshots import recent_observations, retain_package_feeds

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            before, after = root / "before", root / "after"
            before.mkdir()
            after.mkdir()
            event = {"kind": "runtime_regression", "uuid": "package", "name": "Fixture",
                     "version": "1.0", "tree": "a" * 40, "phase": "load",
                     "receipt_sha256": "b" * 64, "baseline_receipt_sha256": "c" * 64,
                     "observed_at": "2026-12-13T21:00:00+00:00"}
            second = {**event, "baseline_receipt_sha256": "d" * 64}
            expected = {event["baseline_receipt_sha256"], second["baseline_receipt_sha256"]}

            retain_package_feeds(before, None, [], [event])
            retain_package_feeds(after, before, [], [event, second, second])
            feed = json.loads((after / "package-feeds/pac.json").read_bytes())["package"]
            for observations in (recent_observations([event, second, event], 25), feed["observations"]):
                self.assertEqual(2, len(observations))
                self.assertEqual(expected, {row["baseline_receipt_sha256"] for row in observations})

    def test_history_only_update_preserves_catalog_rows_and_changes_snapshot(self):
        from catalog_release import compress
        source = self.root / "catalog.jsonl"
        source.write_bytes(b'{"uuid":"active"}\n')
        archive = self.root / "catalog.jsonl.gz"
        old = {"retired": [{"name": "Fixture", "lines": [9, 18]}]}
        new = {"retired": [{"name": "Fixture", "lines": [9, 17]}]}
        with patch("catalog_snapshots.STOP_AT", 0):
            before = compress(source, archive, tombstones=old)
            self.assertEqual(before, retain(archive, self.root, tombstones=old))
            with self.assertRaisesRegex(ValueError, "different exclusion history"):
                retain(archive, self.root, before, tombstones=new)
            after = compress(source, archive, tombstones=new)
            self.assertNotEqual(before, after)
            self.assertEqual(after, retain(archive, self.root, before, tombstones=new))
            reordered = {"retired": [{"lines": [9, 17], "name": "Fixture"}]}
            self.assertEqual(after, compress(source, archive, tombstones=reordered))
            self.assertEqual(after, retain(archive, self.root, after, tombstones=reordered))
            for revision, expected in ((before, old), (after, new)):
                path = self.root / "snapshots" / revision
                bulk = (path / "catalog.jsonl.gz").read_bytes()
                self.assertEqual(sha256(bulk).hexdigest(), revision)
                self.assertEqual(source.read_bytes(), gzip.decompress(bulk))
                self.assertEqual(expected, json.loads((path / "fixture-history.json").read_bytes()))
            manifest = json.loads((path / "manifest.json").read_bytes())
            self.assertEqual(before, manifest["delta"]["from"])
            self.assertEqual(dict(unchanged=1, added=0, changed=0, deleted=0), manifest["delta"]["counts"])
            self.assertEqual(b"", gzip.decompress((path / "delta.jsonl.gz").read_bytes()))
            # The gzip XFL byte identifies maximum compression even for an empty stream.
            for name in ("catalog.jsonl.gz", "delta.jsonl.gz", "pkgeval-history.jsonl.gz"):
                with self.subTest(archive=name):
                    self.assertEqual(2, (path / name).read_bytes()[8])
            (path / "fixture-history.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                retain(archive, self.root, after, tombstones=new)
            self.assertEqual(compress(source, archive), compress(source, archive, tombstones={}))

    def test_history_only_update_keeps_verified_mirror_events_without_activity_cache(self):
        from catalog_release import compress
        source = self.root / "catalog.jsonl"
        archive = self.root / "catalog.jsonl.gz"
        repo = "https://github.com/example/Package"
        row = dict(uuid="active", name="Package", registrations=[
            dict(repository=repo, registry=dict(uuid="registry", sha256="f" * 64), versions={})])
        source.write_text(json.dumps(row) + "\n")
        receipt = self.root / "repository-activity" / (sha256(repo.encode()).hexdigest() + ".json")
        receipt.parent.mkdir()
        first = dict(revision="a" * 40, observed_at="2026-12-01T10:00:00+00:00")
        receipt.write_text(json.dumps(first))

        def advance(n, prior=None):
            tombstones = {"retired": [{"lines": [1, n]}]}
            compress(source, archive, tombstones=tombstones)
            with patch("catalog_snapshots.STOP_AT", 0):
                return retain(archive, self.root, prior, tombstones=tombstones)

        def events(revision):
            return self.root / "snapshots" / revision / "observations.json"

        original = advance(3)
        receipt.unlink()
        recovered = advance(4, original)
        self.assertEqual(events(original).read_bytes(), events(recovered).read_bytes())
        later = dict(revision="b" * 40, observed_at="2026-12-02T10:00:00+00:00")
        receipt.write_text(json.dumps(later))
        updated = advance(5, recovered)
        observation, = json.loads(events(updated).read_bytes())
        self.assertEqual((later["revision"], later["observed_at"]), (observation["revision"], observation["observed_at"]))
        receipt.unlink()
        source.write_text('{"uuid":"other"}\n')
        changed = advance(6, updated)
        self.assertEqual([], json.loads(events(changed).read_bytes()))
        shard = events(updated).parent / "package-feeds/act.json"
        saved = shard.read_bytes()
        for failure in ("changed", "missing", "extra"):
            with self.subTest(failure=failure):
                extra = shard.with_name("zzz.json")
                if failure == "changed":
                    shard.write_bytes(b"{}")
                elif failure == "missing":
                    shard.unlink()
                else:
                    extra.write_bytes(b"{}")
                with self.assertRaisesRegex(ValueError, "Parent package feed"):
                    advance(8, updated)
                extra.unlink(missing_ok=True)
                shard.write_bytes(saved)
        manifest = events(updated).parent / "manifest.json"
        data = json.loads(manifest.read_bytes())
        del data["package_feeds"]
        manifest.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "Parent package feed inventory missing"):
            advance(9, updated)
        with self.assertRaisesRegex(ValueError, "Parent catalog missing"):
            advance(10, "1" * 64)
        events(changed).write_text("[]")
        with self.assertRaisesRegex(ValueError, "observation checksum"):
            advance(7, changed)

    def test_receipt_only_delta_and_distinct_tombstone_reasons(self):
        previous = self.root / "previous.gz"
        previous.write_bytes(gzip.compress(b'{"uuid":"a","build":{"install":false}}\n{"uuid":"b"}\n{"uuid":"c"}\n{"uuid":"d"}\n'))
        latest = self.root / "latest.gz"
        latest.write_bytes(gzip.compress(b'{"uuid":"a","build":{"install":true}}\n{"uuid":"d"}\n'))
        with patch("catalog_snapshots.STOP_AT", 0):
            before = retain(previous, self.root)
            after = retain(latest, self.root, before, tombstones={"b": [{"reason": "fixture"}]})
        folder = self.root / "snapshots" / after
        history = (folder / "fixture-history.json").read_bytes()
        self.assertEqual({"b": [{"reason": "fixture"}]}, json.loads(history))
        for filename in ("manifest.json", "manifest-compact.json"):
            manifest = json.loads((folder / filename).read_bytes())
            self.assertEqual(sha256(history).hexdigest(), manifest["fixture_history_sha256"])
            self.assertEqual(sha256((folder / "changes.json").read_bytes()).hexdigest(), manifest["changes_sha256"])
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

    def test_finished_quota_clone_requires_matching_receipt_origin_budget_and_reachable_tree(self):
        partial = self.root / "fixture.partial.git"
        dest = self.root / "fixture.git"
        receipt = self.root / "attempt.json"
        url = "https://example.org/Fixture"
        subprocess.run(["git", "init", "--bare", "--quiet", partial], check=True)

        def git(*args, body=""):
            return subprocess.check_output(["git", "--git-dir", partial, *args], input=body, text=True).strip()

        git("remote", "add", "origin", url)
        tree = git("mktree")
        commit = git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit-tree", tree, "-m", "root")
        git("update-ref", "HEAD", commit)
        blob = git("hash-object", "-w", "--stdin", body="orphan")
        orphan = git("mktree", body=f"100644 blob {blob}\tfile\n")
        original = {"result": "job_quota", "repository": url}
        receipt.write_text(json.dumps(original))

        def recover(release=tree, limit=1024**2):
            claims = [{"versions": {"1.0": {"git-tree-sha1": release}}}]
            return recover_quota_partial(self.root, url, claims, partial, dest, receipt, limit)

        self.assertFalse(recover(limit=1))
        self.assertFalse(recover(orphan))
        receipt.write_text(json.dumps({**original, "result": "worker_exit"}))
        self.assertFalse(recover())
        receipt.write_text(json.dumps(original))
        git("remote", "set-url", "origin", url + "-other")
        self.assertFalse(recover())
        git("remote", "set-url", "origin", url)
        with patch("mirror_repositories.run_guarded", return_value="worker_exit"):
            self.assertFalse(recover())
        self.assertTrue(partial.is_dir())
        self.assertFalse(dest.exists())
        with patch("mirror_repositories.shutil.disk_usage") as disk:
            disk.return_value.free = 100_000_000_000
            self.assertTrue(recover())
        self.assertTrue(dest.is_dir())
        self.assertEqual(original, json.loads(receipt.read_bytes()))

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

    def test_project_proof_requires_regular_git_files(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", self.root, *args], text=True).strip()

        git("init", "--quiet")
        row = {"name": "Example", "uuid": "00000000-0000-0000-0000-000000000001",
               "repository": "https://example.org/project"}
        (self.root / "Project.toml").write_text(f'name = "Example"\nuuid = "{row["uuid"]}"\n')
        (self.root / "src").mkdir()
        (self.root / "src/Example.jl").write_text("module Example\nend\n")
        git("add", "Project.toml", "src/Example.jl")

        def check():
            rev = git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                      "commit-tree", git("write-tree"), "-m", "Fixture")
            return inspect_project(row, self.root / ".git", rev, "")[0]

        self.assertEqual("confirmed", check())
        for path, target, reason in [("src/Example.jl", "src/Example.jl", "non_regular_module"),
                                     ("JuliaProject.toml", "Project.toml", "non_regular_project")]:
            with self.subTest(path=path):
                git("update-index", "--add", "--cacheinfo", "120000", git("rev-parse", ":" + target), path)
                self.assertEqual(reason, check())
                git("add", "src/Example.jl")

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
        with ((self.root / "mirror.log").open("a") as log,
              patch("mirror_unregistered.allocated_bytes", return_value=0) as measure,
              patch("mirror_unregistered.guarded_fetch") as fetch):
            local = dict(row, backfill_tree=True)
            result = refresh_mirror(self.root, local, mirror, ["git"], env, log, 0)
            self.assertEqual((result[0], result[1]["tree"], result[2]), ("verified", proof["tree"], 0))
            wrong = dict(local, uuid="00000000-0000-0000-0000-000000000002")
            self.assertEqual(refresh_mirror(self.root, wrong, mirror, ["git"], env, log, 0),
                             ("pinned_project_proof_mismatch", None, 0))
            missing = dict(local, commit="0" * 40)
            self.assertEqual(refresh_mirror(self.root, missing, mirror, ["git"], env, log, 0),
                             ("missing_catalog_commit", None, 0))
            fetch.assert_not_called()
            measure.assert_not_called()
        atomic_json(mirror.parent / "tranche.json", {"results": [{**row, "scope_proof": proof, "status": status}]})
        result = unregistered_tree_coverage(self.root, [(uuid, row["url"], None, after),
                                                        ("unverified", row["url"], None, before)])
        host = result["example.org"]
        self.assertEqual({"tree_verified": 1, "awaiting_matching_mirror_receipt": 1}, host["latest"])
        self.assertEqual(proof["tree"], host["trees"][uuid]["tree"])

    def test_scheduled_discovery_can_finish_while_publication_is_busy(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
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

    def test_measurement_failure_keeps_publication_pending_and_retries_empty_batch(self):
        import refresh_catalog as refresh

        pin = "f" * 64
        generation = "b" * 64
        summary = {"catalog_revision": pin, "catalog_uuids": 2, "weekly_reconciliation": {}}
        location = refresh.coverage_path(self.root, pin)
        location.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(self.state / "catalog-refresh.json", {"catalog_sha256": pin})
        atomic_json(self.state / "general-feed.json", {"active": generation})
        (self.root / "catalog.sha256").write_text(pin + "  catalog.jsonl.gz\n")
        old = {"catalog_revision": pin, "current_passages": 1}
        new = {"catalog_revision": pin, "current_passages": 2}
        refresh.save_summary(self.root, pin, {**summary, "passage_corpus": old})
        batches = [{"stage": "complete", "attempts": count} for count in (1, 0)]
        with (patch.object(refresh, "passage_gap_page", return_value={"through": "", "missing": []}),
              patch.object(refresh, "refresh_passages", side_effect=batches),
              patch.object(refresh, "measure_passages", side_effect=[subprocess.CalledProcessError(1, "rails"), new]) as measure,
              patch.object(refresh, "prepare_discovery") as discovery,
              patch.object(refresh, "replay_search") as replay):
            with self.assertRaisesRegex(RuntimeError, "measurement"):
                publish_coverage(self.root, self.root / "catalog.jsonl", self.root, generation, pin, base_summary=summary)
            self.assertEqual("pending", refresh.read_json(self.state / "passage-tail.json")["state"])
            self.assertFalse((self.state / "catalog-daily").exists())
            self.assertFalse((self.state / "passage-gap-cursor.json").exists())
            self.assertEqual("retained_after_measurement_failure",
                             refresh.read_json(location)["passage_corpus"]["refresh_status"])
            discovery.assert_not_called()
            replay.assert_not_called()
            self.assertTrue(refresh.resume_passage_tail(self.root))
            self.assertEqual(2, measure.call_count)
            discovery.assert_called_once()
            replay.assert_called_once()
        self.assertEqual(new, refresh.read_json(location)["passage_corpus"])
        self.assertEqual("complete", refresh.read_json(self.state / "passage-tail.json")["state"])

    def test_successful_publication_tail_records_daily_delta_and_dispatches_replay(self):
        pin = "f" * 64
        summary = {"catalog_uuids": 2, "weekly_reconciliation": {"window_days": 7},
                   "passage_corpus": {"catalog_revision": pin}}
        with (patch("refresh_catalog.passage_gap_page", return_value={"through": "", "missing": []}),
              patch("refresh_catalog.refresh_passages", return_value={"stage": "complete"}),
              patch("refresh_catalog.refresh_summary", return_value=summary),
              patch("refresh_catalog.prepare_discovery") as discovery,
              patch("refresh_catalog.replay_search") as replay):
            publish_coverage(self.root, self.root / "catalog.jsonl", self.root, "registry", pin)
        discovery.assert_called_once_with(self.root, self.root, pin)
        replay.assert_called_once_with(self.root, self.root, pin)
        self.assertEqual("complete", json.loads((self.state / "passage-tail.json").read_bytes())["state"])
        self.assertEqual(pin, json.loads(next((self.state / "catalog-daily").glob("*.json")).read_bytes())["snapshot"])

    def test_catch_up_recovers_after_import_without_extracting_twice(self):
        import refresh_catalog as refresh

        pin = "f" * 64
        atomic_json(self.state / "catalog-refresh.json", {"catalog_sha256": pin, "loaded_at": "one"})
        refresh.save_summary(self.root, pin, {"catalog_revision": pin, "passage_corpus": {"catalog_revision": pin}})
        batch = {"stage": "complete", "attempts": 2, "shard_sha256": "new"}
        measured = {"catalog_revision": pin, "index_batch": batch}
        with (patch.object(refresh, "passage_gaps", return_value={"missing"}),
              patch.object(refresh, "refresh_passages", side_effect=[batch, {"stage": "complete", "attempts": 0}]) as extract,
              patch.object(refresh, "measure_passages", return_value=measured),
              patch.object(refresh, "prepare_discovery", side_effect=[RuntimeError("interrupted"), None]) as prepare):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                refresh.publish(self.root, passage_catch_up=2)
            refresh.publish(self.root, passage_catch_up=2)
            self.assertEqual(2, prepare.call_count)
            extract.assert_called_once()
        self.assertEqual(measured, refresh.read_json(self.root / "catalog-summary.json")["passage_corpus"])
        self.assertFalse((self.state / "passage-catch-up.json").exists())

    def test_catch_up_reconciles_unknown_commit_and_ignores_superseded_work(self):
        import refresh_catalog as refresh

        pin = "b" * 64
        receipt = self.state / "catalog-refresh.json"
        atomic_json(receipt, {"catalog_sha256": pin, "loaded_at": "one"})
        refresh.save_summary(self.root, pin, {"catalog_revision": pin, "passage_corpus": {"catalog_revision": pin}})
        with (patch.object(refresh, "passage_gaps", return_value=set()),
              patch.object(refresh, "refresh_passages", side_effect=[InterruptedError, InterruptedError,
                                                                    {"stage": "complete", "attempts": 0}]),
              patch.object(refresh, "measure_passages", return_value={"catalog_revision": pin}) as measure,
              patch.object(refresh, "prepare_discovery") as prepare):
            with self.assertRaises(InterruptedError):
                refresh.publish(self.root, passage_catch_up=2)
            refresh.publish(self.root, passage_catch_up=2)
            self.assertEqual("interrupted", measure.call_args.args[-1]["stage"])
            with self.assertRaises(InterruptedError):
                refresh.publish(self.root, passage_catch_up=2)
            atomic_json(receipt, {"catalog_sha256": pin, "loaded_at": "two"})
            refresh.publish(self.root, passage_catch_up=2)
            prepare.assert_called_once()
            measure.assert_called_once()

    def test_catch_up_does_not_publish_a_disk_reserve_stop(self):
        import refresh_catalog as refresh

        pin = "c" * 64
        atomic_json(self.state / "catalog-refresh.json", {"catalog_sha256": pin})
        prior = {"catalog_revision": pin, "passage_corpus": {"catalog_revision": pin}}
        refresh.save_summary(self.root, pin, prior)
        with (patch.object(refresh, "passage_gaps", return_value={"missing"}),
              patch.object(refresh, "refresh_passages", return_value={"stage": "disk_reserve", "attempts": 1}),
              patch.object(refresh, "measure_passages") as measure):
            with self.assertRaisesRegex(RuntimeError, "disk_reserve"):
                refresh.publish(self.root, passage_catch_up=2)
            measure.assert_not_called()
        self.assertEqual(prior, refresh.read_json(self.root / "catalog-summary.json"))
        self.assertFalse((self.state / "passage-catch-up.json").exists())

    def test_discovery_failure_keeps_publication_pending(self):
        pin = "f" * 64
        with (patch("refresh_catalog.passage_gap_page", return_value={"through": "", "missing": []}),
              patch("refresh_catalog.refresh_passages", return_value={"stage": "complete"}),
              patch("refresh_catalog.refresh_summary", return_value={"passage_corpus": {"catalog_revision": pin}}),
              patch("refresh_catalog.prepare_discovery", side_effect=ValueError("checksum mismatch")),
              patch("refresh_catalog.replay_search") as replay):
            with self.assertRaisesRegex(ValueError, "checksum"):
                publish_coverage(self.root, self.root / "catalog.jsonl", self.root, "registry", pin)
        replay.assert_not_called()
        self.assertEqual("pending", json.loads((self.state / "passage-tail.json").read_bytes())["state"])
        self.assertFalse((self.state / "passage-gap-cursor.json").exists())

    def test_discovery_verifies_publication_and_file(self):
        from refresh_catalog import prepare_discovery
        pin = "a" * 64
        path = self.root / "snapshots" / pin / "explore-v1.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"{}")
        atomic_json(self.state / "catalog-refresh.json", {"catalog_sha256": pin, "loaded_at": "now"})
        result = {"snapshot": pin, "loaded_at": "now", "sha256": sha256(b"{}").hexdigest()}
        with patch("refresh_catalog.passage_task", return_value=result):
            prepare_discovery(self.root, self.root, pin)
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "checksum"):
                prepare_discovery(self.root, self.root, pin)
            result["loaded_at"] = "older"
            with self.assertRaisesRegex(ValueError, "publication"):
                prepare_discovery(self.root, self.root, pin)

    def test_failed_search_retries_without_reimporting_passages(self):
        import refresh_catalog as refresh

        pin = "f" * 64
        generation = "b" * 64
        summary = {"catalog_revision": pin, "catalog_uuids": 2, "weekly_reconciliation": {},
                   "passage_corpus": {"catalog_revision": pin, "current_passages": 12}}
        folder = self.root / "snapshots" / pin
        folder.mkdir(parents=True, exist_ok=True)
        atomic_json(self.state / "catalog-refresh.json", {"catalog_sha256": pin, "loaded_at": "one"})
        atomic_json(self.state / "general-feed.json", {"active": generation})
        (self.root / "catalog.sha256").write_text(pin + "  catalog.jsonl.gz\n")
        refresh.save_summary(self.root, pin, summary)
        failure = subprocess.CompletedProcess([], 1, "", "wrong snapshot")
        success = subprocess.CompletedProcess([], 0, json.dumps(self.replay_result(pin)), "")
        with (patch.object(refresh, "passage_gap_page", return_value={"through": "next", "missing": []}),
              patch.object(refresh, "refresh_passages", return_value={"stage": "complete"}) as extract,
              patch.object(refresh, "refresh_summary", return_value=summary),
              patch.object(refresh, "prepare_discovery") as discovery,
              patch.object(refresh.subprocess, "run", side_effect=[failure, success]) as run):
            with self.assertRaisesRegex(RuntimeError, "search replay"):
                publish_coverage(self.root, self.root / "catalog.jsonl", self.root, generation, pin)
            self.assertFalse((self.state / "catalog-daily").exists())
            self.assertFalse((self.state / "passage-gap-cursor.json").exists())
            self.assertFalse((folder / "search-replay.json").exists())
            self.assertEqual(1, refresh.read_json(self.state / "search-replay.json")["exit_code"])
            self.assertTrue(refresh.resume_passage_tail(self.root))
            self.assertEqual(2, run.call_count)
            extract.assert_called_once()
            discovery.assert_called_once()
        self.assertFalse(refresh.resume_passage_tail(self.root))
        self.assertEqual("next", refresh.read_json(self.state / "passage-gap-cursor.json")["after"])
        self.assertEqual("complete", refresh.read_json(self.state / "passage-tail.json")["state"])
        self.assertEqual(0, refresh.read_json(folder / "search-replay.json")["exit_code"])
        self.assertEqual(pin, refresh.read_json(next((self.state / "catalog-daily").glob("*.json")))["snapshot"])

    @staticmethod
    def replay_result(pin):
        return {"snapshot": pin, "results": [{"query": str(i), "matches": []} for i in range(40)],
                "summary": {"queries": 40, "identity_top_one": 10, "identity_total": 10,
                                             "task_total": 14, "task_top_five": 11}}

    def test_empty_or_mismatched_search_results_never_become_success_receipts(self):
        pin = "a" * 64
        folder = self.root / "snapshots" / pin
        folder.mkdir(parents=True, exist_ok=True)
        atomic_json(self.state / "catalog-refresh.json", {"catalog_sha256": pin, "loaded_at": "first"})
        invalid = self.replay_result(pin)
        invalid["summary"]["task_top_five"] = 6
        truncated = self.replay_result(pin)
        truncated["results"].pop()
        duplicate = self.replay_result(pin)
        duplicate["results"][0] = duplicate["results"][1]
        for output in ("", "{}", "[]", json.dumps(self.replay_result("b" * 64)), json.dumps(invalid),
                       json.dumps(truncated), json.dumps(duplicate)):
            with patch("refresh_catalog.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output, "")):
                with self.assertRaisesRegex(RuntimeError, "search replay"):
                    replay_search(self.root, self.root, pin, port=3778)
                self.assertFalse((folder / "search-replay.json").exists())

    def test_replay_follows_passage_measurement_on_unchanged_catalog(self):
        pin = "f" * 64
        atomic_json(self.state / "catalog-refresh.json", {"catalog_sha256": pin, "loaded_at": "first"})
        folder = self.root / "snapshots" / pin
        folder.mkdir(parents=True, exist_ok=True)
        corpus = {"catalog_revision": pin, "current_passages": 200, "observed_at": "first"}
        success = subprocess.CompletedProcess([], 0, json.dumps(self.replay_result(pin)), "")
        with patch("refresh_catalog.subprocess.run", return_value=success) as run:
            for stamp in ("first", "second", "second"):
                corpus["observed_at"] = stamp
                atomic_json(folder / "coverage.json", {"passage_corpus": corpus})
                replay_search(self.root, self.root, pin, port=3778)
            self.assertEqual(2, run.call_count)
            corpus["current_passages"] += 1
            atomic_json(folder / "coverage.json", {"passage_corpus": corpus})
            replay_search(self.root, self.root, pin, port=3778)
            self.assertEqual(3, run.call_count)

    def test_replay_retries_failures_and_runs_once_for_each_import(self):
        pin = "f" * 64
        publication = self.state / "catalog-refresh.json"
        atomic_json(publication, {"catalog_sha256": pin, "loaded_at": "first"})
        failure = subprocess.CompletedProcess([], 1, "", "wrong snapshot")
        success = subprocess.CompletedProcess([], 0, json.dumps(self.replay_result(pin)), "")
        with patch("refresh_catalog.subprocess.run", side_effect=[failure, success, success]) as run:
            with self.assertRaisesRegex(RuntimeError, "search replay"):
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
