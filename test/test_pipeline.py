from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import gzip
import fcntl
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from hashlib import sha1, sha256
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from binary_artifacts import WRAPPERS, registry_label, source_evidence
from confirm_github import verify_modules
from confirm_project_sources import inspect_local_sources, inspect_workspace, static_module_target
from compose_catalog import (GENERAL, add_community_links, add_description, add_documentation, add_download_observation, add_labels,
                             add_example, add_legacy_binary, add_pkgeval, add_recovered_registry_source,
                             add_release_purpose, add_unresolved_label_review,
                             apply_readme_source_review, apply_stdlib, downstream_references, matching_claim_readmes,
                             project_location, publication_record, readme_reference, resolve_discovery, reviewed_publisher_readme,
                             retain_discovered_publishers, stdlib_authorities)
from catalog_snapshots import reconcile_transitions, registry_transitions, retain, retain_package_feeds
from catalog_summary import label_review_disposition, linked_discovery, unregistered_tree_coverage
from census_capsule import CapsuleRun, matches_shipped_manifest_entry, normalized_version, reusable_runtime, runtime_identity
from census_offline_pilot import stage_archive
import census_full
from build_census import build_targets, matching_outcome, receipt_history, receipt_scope, registry_snapshot, terminal_outcome
from discover import BoundaryRefresh, github_packages, project_page_observation, repository_page_counts, retry_project_leaves
from discover_git_dependencies import dependency_claims, public_dependency_origin
from discover_links import forge_url
from discover_registries import update_registry_leads
from export_labels import declared_labels
from github_catalog import fetch as github_graphql, github_repo
from label_queue import changed_review, review_eligible
from passage_pilot import ARCHIVE_EXTRACTOR_VERSION, extract_archive, prose_units, refresh_passages, text_units
from check_manual_links import LEDGER, ScopedRedirect, candidates, in_scope, manual_scope, observed_manuals
from registry_census import apply_registry_authority, public_url
from recover_release_trees import (REVIEWED_LOCAL_CUSTODY, REVIEWED_SERVER_CUSTODY, archive_tree, cache_oversize_app_declarations, cache_readme,
                                   cache_release_fields, failures, fetch, receipt_archive, staged_candidates)
from advisory_feed import bounds, refresh as refresh_advisories
from runtime_projection import project
from reviewed_intake import match_license_files, merge_bare_files, reviewed_discovery
import census_general
import confirm_forges
import pkgeval_feed
import refresh_catalog
import refresh_general


class PipelineTest(unittest.TestCase):
    def test_publication_preserves_review_coordinates_without_machine_paths(self):
        tree, digest = "a" * 40, "b" * 64
        for path in ("catalog.jsonl#L2", "catalog-staged.jsonl#L3",
                     f"snapshots/{digest}/catalog.jsonl.gz#L57",
                     f"release-trees/{tree}.tar.gz?path=README.md#L7",
                     f"repos-unregistered-shallow/{digest}.git:{tree}:lib/P/src/P.jl#L2"):
            local = {"source": "/private/data/" + path, "revision": digest}
            remote = {"source": "https://example.org/catalog.jsonl#L2"}
            record = {"review": {"prior_taxonomy_finding": local},
                      "registry_origin": {"labels": [local]}, "labels": [remote, local]}
            published = publication_record(record, Path("/private/data"))
            expected = dict(local, source=path)
            self.assertEqual(published["labels"], [remote, expected])
            self.assertEqual(published["registry_origin"]["labels"], [expected])
            self.assertEqual(published["review"]["prior_taxonomy_finding"], expected)
            self.assertEqual(local["source"], "/private/data/" + path)
            self.assertEqual(publication_record(published, Path("/private/data")), published)

    def test_publication_rejects_unknown_absolute_review_paths(self):
        for path in ("/private/log#L1", "/private/data/../catalog.jsonl#L2"):
            with self.assertRaises(ValueError):
                publication_record({"review": {"source": path}}, Path("/private/data"))

    def test_review_attempts_keep_distinct_evidence(self):
        attempts = {"/data/raw/a": "verified", "https://example.org/a": "HTTP 200"}
        record = {"review": {"attempts": attempts}}
        self.assertEqual(publication_record(record, Path("/data"))["review"]["attempts"],
                         {"raw/a": "verified", "https://example.org/a": "HTTP 200"})
        attempts["raw/a"] = "other"
        with self.assertRaises(ValueError):
            publication_record(record, Path("/data"))

    def test_mirror_history_scope_matches_the_current_publisher_commit(self):
        repository, revision = "https://github.com/owner/Demo.jl", "a" * 40
        proof = {"subdir": "lib/Demo", "observed_at": "2026-12-13T10:00:00+00:00"}
        receipt = {"status": "verified", "scope_proof": proof, "url": repository, "uuid": "uuid",
                   "commit": revision, "history_scope": "depth_one_blob_limit_1m"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            name = sha256(repository.encode()).hexdigest() + ".git"
            mirror = root / "repos-unregistered-shallow" / name
            (mirror / "objects").mkdir(parents=True)
            (mirror / "HEAD").touch()
            (root / "repos-unregistered").mkdir()
            (root / "repos-unregistered/tranche.json").write_text(json.dumps({"results": [receipt]}))
            records = [("uuid", repository, "lib/Demo", revision), ("uuid", repository, "lib/Demo", "b" * 40)]
            result = unregistered_tree_coverage(root, records)["github.com"]
        self.assertEqual({"depth_one_blob_limit_1m": 1}, result["current_by_history_scope"])
        self.assertEqual(1, result["latest"]["awaiting_matching_mirror_receipt"])

    def test_shared_readmes_require_module_proof_at_each_distinct_location(self):
        text = "A simulation package.\n"
        oid = sha1(f"blob {len(text)}\0{text}".encode()).hexdigest()
        module = "a" * 40
        left = dict(name="Example", repository="https://github.com/left/Example.jl", subdir=None,
                    revision="1" * 40, module_blob=module)
        right = {**left, "repository": "https://github.com/right/Example.jl", "revision": "2" * 40}
        metadata = {**right, "module_blob": None}

        def claim(origin):
            return ("feed", {**origin, "module_oid": origin["module_blob"], "forge": {
                "defaultBranchRef": {"target": {"oid": origin["revision"]}},
                "readme": {"text": text, "oid": oid},
            }})

        origins = [left, right, metadata]
        result = matching_claim_readmes(list(map(claim, origins)), origins)
        self.assertEqual((result["module_blob"], result["readme_blob"], len(result["readmes"])), (module, oid, 2))

        for variant in ([left, metadata], [*origins, {**metadata, "revision": "3" * 40}],
                        [*origins, {**right, "module_blob": "b" * 40}]):
            with self.subTest(origins=variant):
                self.assertIsNone(matching_claim_readmes(list(map(claim, variant)), variant))

    def test_unresolved_publisher_retains_review_status_without_importing_disputed_labels(self):
        negative = {"source_authority": {"status": "unresolved"}}
        add_unresolved_label_review(negative, {"review": {"state": "no_public_description", "source": "disputed"}})
        self.assertEqual(negative["review"], {"state": "no_public_description"})
        self.assertEqual(label_review_disposition(negative, set()), "without_public_description")

        positive = {"source_authority": {"status": "unresolved"}}
        add_unresolved_label_review(positive, {"labels": [{"source": "disputed"}]})
        self.assertNotIn("labels", positive)
        self.assertEqual(label_review_disposition(positive, set()), "pending_source_resolution")

        shared = {"labels": [{"source": "verified shared documentation"}], "review": {"state": "reviewed"}}
        original = deepcopy(shared)
        add_unresolved_label_review(shared, {"review": {"state": "no_public_description"}})
        self.assertEqual(shared, original)

    def test_registered_readme_conflict_keeps_its_review_pending_source_resolution(self):
        publisher = {"commit": "d" * 40, "blob": "b" * 40, "source": "https://example.org/readme"}
        wrong = {"category": "Data", "subcategory": "Tabular data", "method": "reviewed_publisher",
                 "revision": publisher["commit"], "source": publisher["source"] + "#L1"}
        record = {"name": "Example", "registrations": [{}], "readme_source_conflict": {"publisher_readme": publisher}}
        add_labels(record, {"labels": [wrong]})
        self.assertEqual(record["labels"], [])
        self.assertEqual(label_review_disposition(record, set()), "pending_source_resolution")

        supported = wrong | {"revision": "c" * 40, "source": "https://example.org/verified"}
        record = {"name": "Example", "registrations": [{}], "readme_source_conflict": {"publisher_readme": publisher}}
        add_labels(record, {"labels": [wrong, supported]})
        self.assertEqual(record["labels"], [supported])
        self.assertNotIn("review", record)

    def test_linked_discovery_retains_last_success_when_a_provider_fails(self):
        with tempfile.TemporaryDirectory() as root:
            maintenance = Path(root) / "maintenance"
            maintenance.mkdir()
            observations = [
                ("2026-12-10T12:00:00+00:00", {"status": "observed", "links": 12,
                                               "listing_fetched_at": "2026-12-09T12:00:00+00:00"}),
                ("2026-12-11T12:00:00+00:00", {"status": "http_429", "links": 0}),
            ]
            for checked_at, observation in observations:
                (maintenance / f"linked-discovery-{checked_at}.json").write_text(json.dumps({
                    "observed_at": checked_at, "sources": {"discourse": observation},
                }))
            result = linked_discovery(Path(root))
            self.assertEqual(list(result), ["discourse"])
            self.assertEqual(result["discourse"]["status"], "http_429")
            self.assertEqual(result["discourse"]["checked_at"], observations[1][0])
            self.assertEqual(result["discourse"]["last_success"], {
                "checked_at": observations[0][0], "repository_link_pairs": 12,
                "listing_fetched_at": observations[0][1]["listing_fetched_at"],
            })

    def test_linked_project_checks_include_pending_and_verified_alternate_forge_leads(self):
        from catalog_summary import linked_project_checks
        from hashlib import sha256

        checked = "https://git.sr.ht/~example/JuliaPackage"
        pending = "https://bitbucket.org/example/missing"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            listing = root / "raw/discovery"
            listing.mkdir(parents=True)
            (listing / "linked-repositories.json").write_text(json.dumps({checked: [], pending: []}))
            observations = root / "raw/sourcehut-projects"
            observations.mkdir()
            (observations / f"{sha256(checked.encode()).hexdigest()}.json").write_text(
                json.dumps({"status": "verified", "uuid": "package-uuid"}))
            checks, verified = linked_project_checks(root)
            self.assertEqual(checks["bitbucket.org"]["observations"], {"pending": 1})
            self.assertEqual(checks["git.sr.ht"]["observations"], {"verified": 1})
            self.assertEqual(verified, {"package-uuid": [("git.sr.ht", checked)]})

    def test_registry_catalog_reconciliation_requires_the_current_registry_archive(self):
        from catalog_summary import registry_catalog_reconciliation

        registry = {"uuid": GENERAL, "sha256": "a" * 64}
        input_rows = [{"uuid": uuid, "registrations": [{"registry": registry}]} for uuid in ("current", "stale")]
        current = {("current", GENERAL, "a" * 64), ("stale", GENERAL, "b" * 64)}
        with tempfile.TemporaryDirectory() as temporary:
            inventory = Path(temporary) / "registry.jsonl"
            inventory.write_text("".join(json.dumps(row) + "\n" for row in input_rows))
            self.assertEqual(registry_catalog_reconciliation(inventory, current), {
                "eligible_uuids": 2, "cataloged_uuids": 1, "active_registration_claims": 2,
                "matched_registration_claims": 1, "missing_registration_claims": 1,
                "catalog_claims_outside_active_inventory": 1,
            })

    def test_exact_bare_file_enrichment_is_idempotent_and_preserves_prior_locators(self):
        manual = {"path": "docs/src/index.md", "blob": "a" * 40, "source": "first pinned source"}
        changelog = {"path": "NEWS.md", "blob": "b" * 40, "source": "pinned changelog"}
        existing = {"documentation": [manual.copy()], "pkg_apps": {"executables": []}}
        proof = {"documentation": [{**manual, "source": "another commit"}], "changelogs": [changelog]}
        merge_bare_files(existing, proof)
        merge_bare_files(existing, proof)
        self.assertEqual(existing, {
            "documentation": [manual], "changelogs": [changelog], "pkg_apps": {"executables": []},
        })

    def test_discourse_topic_aliases_preserve_other_evidence(self):
        repository = "https://github.com/example/Package.jl"
        record = {"uuid": "package", "repository": repository}
        bare = {"repository": repository, "kind": "topic", "url": "https://discourse.julialang.org/t/123"}
        slug = {**bare, "url": "https://discourse.julialang.org/t/package-announcement/123"}
        anchored = {**slug, "url": slug["url"] + "#example"}
        other_topic = {**bare, "url": "https://discourse.julialang.org/t/124"}
        external = {**bare, "kind": "CRAN", "url": "https://cran.r-project.org/package=Example"}
        paths = [{**external, "evidence": {"path": path}} for path in ("1_0/Project.toml", "1_10/Project.toml")]
        add_community_links(record, {"package": [bare, slug, anchored, other_topic, *paths]})
        self.assertEqual(record["community_links"], [slug, anchored, other_topic, *paths])

    def test_request_refresh_backfills_daily_series_on_not_modified(self):
        uuid = "11111111-2222-4333-8444-555555555555"
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            raw = root / "raw/pkgserver"
            raw.mkdir(parents=True)
            csv = "package_uuid,date,client_type,status,request_count\n"
            csv += "".join(f"{uuid},{day},{client},{status},{count}\n" for day, client, status, count in [
                ("2026-12-08", "user", 200, 0), ("2026-12-09", "ci", 200, 200),
                ("2026-12-09", "user", 404, 100), ("2026-12-10", "user", 200, 3),
                ("2026-12-10", "user", 302, 2)])
            compressed = gzip.compress(csv.encode())
            checksum = sha256(compressed).hexdigest()
            (raw / f"sha256-{checksum}.csv.gz").write_bytes(compressed)
            output = root / "downloads.json"
            output.write_text(json.dumps({"sha256": checksum}))
            with patch.object(refresh_catalog, "urlopen", side_effect=HTTPError("", 304, "", {}, None)):
                refresh_catalog.refresh_downloads(root)
            observation = json.loads(output.read_text())
            self.assertEqual(observation["counts"], {uuid: 5})
            self.assertEqual(observation["http_statuses"], [200, 302])
            self.assertEqual(observation["start"], "2026-11-11")
            self.assertEqual(observation["end"], "2026-12-10")
            self.assertEqual(observation["daily_counts"], {uuid: [None] * 27 + [0, None, 5]})
            self.assertNotIn("trend", observation)
            verified = {"uuid": uuid}
            add_download_observation(verified, observation)
            self.assertEqual(verified["downloads"]["daily_counts"], [None] * 27 + [0, None, 5])
            self.assertEqual(verified["downloads"]["successful_user_requests"], 5)
            self.assertNotIn("trend", verified["downloads"])

    def test_request_trends_follow_uuid_without_registration(self):
        record = {"uuid": "572bf9c6-b013-11e8-0682-13c52dd2789a", "registrations": []}
        uuid = record["uuid"]
        window = {"start": "2026-12-02", "previous_start": "2026-11-18"}
        add_download_observation(record, {"counts": {uuid: 10}, "trend": window, "trend_counts": {uuid: [2, 8]}})
        self.assertNotIn("trend_counts", record["downloads"])
        self.assertEqual(record["downloads"]["trend"], {**window, "requests": 2, "previous_requests": 8, "increase": -6})

    def test_registration_keeps_exact_publisher_evidence_and_separate_origins(self):
        published = {
            "uuid": "11111111-2222-4333-8444-555555555555", "name": "Example", "subdir": "Example",
            "repository": "https://github.com/original/Acme", "module_oid": "b" * 40,
            "project": {"version": "0.2.0"}, "forge": {
                "defaultBranchRef": {"target": {"oid": "a" * 40}}, "readme": {"text": "Example", "oid": "c" * 40}},
        }
        old = {**published, "repository": "https://github.com/archive/Other", "subdir": "Old"}
        release = {"tree": "d" * 40, "project": {"version": "0.1.0"}}
        registered = {key: published[key] for key in ("uuid", "name", "subdir", "repository")}
        registered.update(registrations=[{"versions": {"0.1.0": {"git-tree-sha1": release["tree"]}}}], release_fields=[release])
        retain_discovered_publishers(registered, [("github", published), ("github", old)], {}, [], {})
        self.assertEqual(registered["project"]["version"], "0.2.0")
        self.assertEqual(registered["release_fields"], [release])
        self.assertIn("/Example/README.md", registered["readme"]["source"])
        origins = {row["scope"]: row for row in registered["publisher_observations"]}
        self.assertEqual(origins["discovery_origin"]["repository"], old["repository"])
        self.assertIn("/Old/README.md", origins["discovery_origin"]["readme"]["source"])
        self.assertEqual(origins["current_publisher"]["module_oid"], published["module_oid"])

    def test_readme_review_requires_publisher_and_selected_release_proof(self):
        tree = "a" * 40
        publisher = {"source": "https://github.com/example/new/blob/commit/README.md",
                     "commit": "commit", "blob": "foreign"}
        older = {"uuid": "old-uuid", "name": "Older", "repository": "https://github.com/example/old.git",
                 "subdir": None, "latest_version": "1.0", "readme": {
                     "source": publisher["source"], "revision": publisher["commit"], "oid": publisher["blob"]},
                 "forge": {"description": "Foreign prose"}, "registrations": [{
                     "registry": {"uuid": GENERAL}, "versions": {"1.0": {"git-tree-sha1": tree}}}]}
        replacement = {"uuid": older["uuid"], "registry": GENERAL, "version": "1.0", "tree": tree}
        review = {"name": older["name"], "catalog_scope": {"repository": older["repository"], "subdir": None},
                  "publisher_readme": publisher, "publisher_project": {"uuid": "other-uuid"},
                  "release_readme": replacement, "release_readme_sha256": "checked", "release_identity": {}}
        cache = {f"old-uuid-{GENERAL}-{tree}.json": "checked"}
        result = deepcopy(older)
        self.assertTrue(apply_readme_source_review(result, review, cache))
        self.assertEqual(replacement, result["readme"])
        self.assertEqual({}, result["forge"])
        self.assertEqual(older["registrations"], result["registrations"])
        for changed in ({**older, "subdir": "sub"}, {**older, "uuid": "other-uuid"},
                        {**older, "readme": {**older["readme"], "oid": "changed"}}):
            self.assertFalse(apply_readme_source_review(changed, review, cache))
        for changed, bodies in (({**older, "latest_version": "2.0"}, cache), (deepcopy(older), {})):
            self.assertTrue(apply_readme_source_review(changed, review, bodies))
            self.assertNotIn("readme", changed)

    def test_alternate_registry_rotation_carries_over_to_new_generation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pins = ("a" * 64, "b" * 64, "b" * 64)
            candidates = {"counts": {"direct_dependencies_in_scope": 2},
                          "representative_candidates": [{"registry": "a"}, {"registry": "b"}]}
            with patch.object(census_general, "generation", side_effect=(pins[0], *pins)), \
                    patch.object(census_general, "build_alternate_preflight", return_value=candidates), \
                    patch.object(census_general, "julia_count", return_value=0), \
                    patch.object(census_general.shutil, "disk_usage") as disk_usage, \
                    patch.object(census_general, "alternate_run", return_value={"selected": 1}) as run:
                minimum = census_general.STOP_AT + census_general.SOURCE_BUDGET + census_general.JOB_DISK_LIMIT
                disk_usage.return_value.free = minimum - 1
                paused = census_general.alternate_round_robin(root, root / "census", 1, False)
                self.assertEqual("julia_slot_or_disk_reserve", paused["state"])
                run.assert_not_called()
                self.assertFalse((root / "census/alternate/round-robin.json").exists())
                disk_usage.return_value.free = minimum
                for _ in pins:
                    census_general.alternate_round_robin(root, root / "census", 1, False)
            self.assertEqual(["a", "b", "a"], [call.args[3] for call in run.call_args_list])
            cursor = root / "census/alternate/round-robin.json"
            self.assertEqual({"registry_uuid": "a", "pin": pins[-1]}, json.loads(cursor.read_text()))

    def test_github_graphql_retries_empty_cli_result(self):
        empty = subprocess.CompletedProcess([], 1, "", "unexpected end of JSON input")
        response = subprocess.CompletedProcess([], 0, '{"data":{"r0":{"isPrivate":false}}}', "")
        with patch("github_catalog.subprocess.run", side_effect=[empty, response]) as run, patch("github_catalog.time.sleep"):
            self.assertEqual({"r0": {"isPrivate": False}}, github_graphql(["r0:{isPrivate}"]))
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])

    def test_numeric_project_version_preserves_release_identity(self):
        self.assertEqual(normalized_version("1.19"), normalized_version("1.19.0"))
        self.assertNotEqual(normalized_version("1.19"), normalized_version("1.19.1"))
        self.assertNotEqual(normalized_version("1.19"), normalized_version("1.19.0-rc1"))
        self.assertEqual(normalized_version("v0.3.3"), normalized_version("0.3.3"))
        self.assertNotEqual(normalized_version("v0.3.3"), normalized_version("0.3.3+1"))

    def test_shipped_manifest_allows_only_declared_realized_optional_edges(self):
        project = """name = "Pkg"
uuid = "pkg"
version = "1.13.5"
[deps]
TOML = "toml"
[weakdeps]
REPL = "repl"
"""
        entry = {"name": "Pkg", "uuid": "pkg", "version": "1.13.5", "deps": ["TOML", "REPL"]}
        toml = {"name": "TOML", "uuid": "toml"}
        repl = {"name": "REPL", "uuid": "repl"}
        with tempfile.TemporaryDirectory() as tmp:
            stdlib = Path(tmp)
            (stdlib / "Pkg").mkdir()
            (stdlib / "Pkg/Project.toml").write_text(project)
            self.assertTrue(matches_shipped_manifest_entry(entry, [entry, toml, repl], stdlib))
            self.assertTrue(matches_shipped_manifest_entry({**entry, "deps": ["TOML"]}, [entry, toml], stdlib))
            self.assertFalse(matches_shipped_manifest_entry(entry, [entry, toml], stdlib))
            self.assertFalse(matches_shipped_manifest_entry(entry, [entry, toml, {**repl, "uuid": "other"}], stdlib))
            for change in ({"deps": ["REPL"]}, {"deps": ["TOML", "Other"]}, {"path": "Pkg"},
                           {"deps": {"TOML": "toml", "REPL": "other"}}):
                self.assertFalse(matches_shipped_manifest_entry({**entry, **change}, [entry, toml, repl], stdlib))

    def test_license_match_requires_exact_file_and_preserves_parallel_claims(self):
        release = {"registry": GENERAL, "version": "1.2.3", "tree": "a" * 40}
        commit = "b" * 40
        files = [{"path": name, "blob": digest * 40,
                  "source": f"https://github.com/owner/Example.jl/blob/{commit}/{name}"}
                 for name, digest in (("LICENSE-MIT", "c"), ("LICENSE-APACHE", "d"))]
        bare = {**release, "name": "Example", "commit": commit, "license_files": files}
        archived = {**release, "license_files": [{"path": files[0]["path"], "blob": files[0]["blob"]}]}
        proof = {**release, **files[0], "name": "Example", "commit": commit, "matched_identifier": "MIT",
                 "spdx_source": "https://spdx.org/licenses/MIT.json", "reference_digest": "e" * 64,
                 "source_scope": "exact_release_license_file_text", "method": "normalized_reference_license_text"}
        self.assertEqual(0, match_license_files([bare], [archived], [{**proof, "blob": "f" * 40}]))
        self.assertEqual(1, match_license_files([bare], [archived], [proof]))
        self.assertEqual("MIT", archived["license_files"][0]["text_match"]["matched_identifier"])
        self.assertNotIn("text_match", files[1])

    def test_registered_mirror_failure_ledger_preserves_http_outcomes(self):
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "mirror.log"
            rate_limited, challenged, timeout = ("https://gitlab.com/group/Some.jl",
                                                 "https://github.com/group/Other.jl",
                                                 "https://github.com/group/Slow.jl")
            unreachable = "https://repos.example.org/group/Missing.jl"
            log.write_text("\n".join((
                "fatal: unable to access repository: The requested URL returned error: 429",
                json.dumps(dict(repository=rate_limited, result="worker_exit")),
                "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
                json.dumps(dict(repository=challenged, result="worker_exit")),
                json.dumps(dict(repository=timeout, result="timeout")),
                "fatal: unable to access repository: Failed to connect to server",
                json.dumps(dict(repository=unreachable, result="worker_exit")),
            )))
            self.assertEqual({rate_limited: "forge_http_429", challenged: "anonymous_access_failed", timeout: "timeout",
                              unreachable: "forge_connection_failed"},
                             failures(log))


    def test_advisory_bounds_keep_union_and_reject_unsupported_scope(self):
        introduced = {"introduced": "0"}
        left = {"type": "SEMVER", "events": [introduced, {"fixed": "1.0.0+1"}]}
        right = {"type": "SEMVER", "events": [{"introduced": "2.0.0"}, {"last_affected": "2.0.1"}]}
        self.assertEqual(bounds({"ranges": [left, right], "versions": ["3.0.0"]}),
                         ("introduced:0,fixed:1.0.0+1;introduced:2.0.0,last_affected:2.0.1", ["3.0.0"]))
        with self.assertRaises(ValueError):
            bounds({"ranges": [{"type": "GIT", "events": [introduced]}]})
        with self.assertRaises(ValueError):
            bounds({"ranges": [{"type": "SEMVER", "events": [{"fixed": "1.0.0"}]}]})

    def test_changed_advisory_feed_keeps_old_proof_and_rejects_bad_identity(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        uuid = "cd3eb016-35fb-5094-929b-558a96fad6f3"
        tree = "e" * 40
        old, new, generation = "a" * 40, "b" * 40, "c" * 64
        with tempfile.TemporaryDirectory() as sandbox:
            root = Path(sandbox)
            (root / "raw").mkdir()
            census = root / "registry.jsonl"
            census.write_text(json.dumps({"uuid": uuid, "registrations": [
                {"registry": {"uuid": GENERAL}, "name": "HTTP", "versions": {"1.0.0": {"git-tree-sha1": tree}}}]}))

            def archive(revision, entries, withdrawn=None):
                path = root / f"{revision}.tar.gz"
                body = json.dumps({"id": "JLSEC-2026-1", "modified": "2026-12-10T00:00:00Z",
                                   "withdrawn": withdrawn, "affected": entries}).encode()
                with tarfile.open(path, "w:gz") as tar:
                    member = tarfile.TarInfo(f"SecurityAdvisories.jl-{revision}/2026/JLSEC-2026-1.json")
                    member.size = len(body)
                    tar.addfile(member, io.BytesIO(body))
                return path

            def explicit(name, identity):
                return {"package": {"name": name, "ecosystem": "Julia", "purl": f"pkg:julia/{name}?uuid={identity}"},
                        "versions": ["1.0.0"]}

            def empty_intervals(_root, _job, _queries, output):
                output.write_text("")
                return True

            first = archive(old, [explicit("HTTP", uuid), explicit("HTTP", "wrong-uuid"), explicit("Wrong", uuid)])
            second = archive(new, [explicit("HTTP", uuid)], "2026-12-11T00:00:00Z")
            with patch("advisory_feed.match", side_effect=empty_intervals):
                initial = refresh_advisories(root, generation, census, local_archive=first, revision=old)
                updated = refresh_advisories(root, generation, census, local_archive=second, revision=new)
            self.assertEqual(initial["counts"]["unmatched_identity"], 2)
            self.assertEqual(updated["counts"]["withdrawn_records"], 1)
            base = root / "raw/julia-advisories"
            first_scope = json.loads((base / f"{old}-{generation}.json").read_text())["packages"][uuid]
            second_scope = json.loads((base / f"{new}-{generation}.json").read_text())["packages"][uuid]
            self.assertEqual(first_scope["releases"]["1.0.0"]["advisory_ids"], ["JLSEC-2026-1"])
            self.assertEqual(second_scope["releases"]["1.0.0"]["advisory_ids"], [])
            self.assertIn(f"/blob/{new}/", second_scope["withdrawn"]["JLSEC-2026-1"]["source"])

    def test_full_census_resumes_after_complete_receipts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            packet = root / census_full.READY
            packet.parent.mkdir(parents=True)
            rows = [
                dict(uuid=uuid, registry="registry", version="1", tree="tree",
                     range_frontier=frontier, direct_and_weak_dependency_count=deps)
                for uuid, frontier, deps in (("completed", True, 1), ("interrupted", True, 2),
                                             ("ordinary", False, 0), ("range_only", True, 0))
            ]
            raw = json.dumps({"ready": rows}).encode()
            packet.write_bytes(raw)
            attempts = root / census_full.FULL_LEDGER / "attempts"
            (attempts / "finished").mkdir(parents=True)
            (attempts / "interrupted").mkdir()
            (attempts / "interrupted/receipt.partial").write_text("interrupted")
            request = {**rows[0], "registry_uuid": rows[0]["registry"]}
            (attempts / "finished/receipt.json").write_text(json.dumps({"results": [{"request": request}]}))
            with patch.object(census_full, "READY_SHA256", sha256(raw).hexdigest()):
                self.assertEqual(["interrupted", "ordinary"], [r["uuid"] for r in census_full.next_rows(root, 2)])
                self.assertEqual(["interrupted"], [r["uuid"] for r in census_full.next_rows(root, 8, True, True)])
            with self.assertRaisesRegex(ValueError, "reviewed pin"):
                census_full.next_rows(root, 1)

    def test_scheduled_full_tail_prioritizes_one_current_shard_even_after_cutoff(self):
        root = Path("data").resolve()
        for elapsed, returncode, expected in (
            (255, 0, [["--next", "4"], ["--current", "--next", "4", "--scheduled-tail"], ["--next", "4"]]),
            (300, 0, [["--next", "4"], ["--current", "--next", "4", "--scheduled-tail"]]),
            (255, 75, [["--next", "4"]]),
        ):
            with self.subTest(elapsed=elapsed, returncode=returncode), \
                    patch.object(census_general, "monotonic", return_value=elapsed), \
                    patch.object(census_general, "generation", return_value="active"), \
                    patch.object(census_full, "current_admission", return_value={"registry_generation": "active"}), \
                    patch.object(census_full, "current_ready", return_value=[{"uuid": "untouched"}]), \
                    patch.object(census_general.subprocess, "run", return_value=subprocess.CompletedProcess([], returncode)) as run, \
                    redirect_stdout(io.StringIO()):
                census_general.scheduled_full_tail(root, 0)
                self.assertEqual(expected, [call.args[0][2:] for call in run.call_args_list])

    def test_new_registry_pair_reuses_each_exact_snapshot(self):
        alternate = "01251907-5da5-4648-88a5-e27f7a11fa45"
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            (root / "toolchains/julia-1.13.5/share/julia/compiled").mkdir(parents=True)
            store = root / "build-census/offline-general/registries"
            registries = [{"uuid": uuid, "sha256": checksum} for uuid, checksum in (
                (GENERAL, "a" * 64), (alternate, "b" * 64))]
            expected = []
            for entry in registries:
                path = store / entry["sha256"] / "registries" / entry["uuid"]
                path.mkdir(parents=True)
                (path / ".snapshot").write_text(entry["sha256"])
                (path / "Registry.toml").write_text("[packages]\n")
                expected.append(path)
            attempt = root / "attempt"
            attempt.mkdir()
            with patch("census_capsule.digest", return_value="c" * 64):
                runner = CapsuleRun(root, attempt, registries[0]["sha256"], False, (),
                                    registry=registries[0], production={"scope": "general_plus_one_admission"},
                                    alternate=registries[1])
            self.assertEqual(list(runner.registries), expected)
            self.assertEqual(list(runner.registry_parameters.values()), expected)

    def test_archived_origins_preserve_the_original_host_and_remain_leads(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            snapshot = "b" * 40
            same_origin = [
                {"url": url, "snapshot_id": snapshot, "has_visits": True, "last_visit_date": "2026-01-01"}
                for url in ("https://codeberg.org/Owner/Package.jl", "https://codeberg.org/Owner/Package.jl.git",
                            "https://example.org/codeberg.org/Owner/Package.jl",
                            "https://codeberg.org/Owner/Package.jl/src/branch/main")
            ]
            with patch.object(confirm_forges, "request_json", side_effect=[([], {}), (same_origin, {})]) as fetch:
                confirm_forges.archive_origins(root)
                confirm_forges.archive_origins(root)
            self.assertEqual(fetch.call_count, 2)
            receipt = json.loads((root / "swh-origins-codeberg.json").read_text())
            self.assertEqual(receipt["counts"], {"raw_rows": 4, "distinct_origins": 1,
                                                "different_host_or_unverified_origin": 2})
            candidates = confirm_forges.candidate_rows("codeberg", root)
            self.assertEqual(list(candidates), ["https://codeberg.org/Owner/Package.jl"])
            self.assertIn("archive_origin_lead", next(iter(candidates.values())))
    def test_runtime_projection_tracks_final_manifest_and_generation(self):
        pin, fingerprint, final, resolver = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
        receipt = {"julia": "1.13.5", "julia_revision": "a" * 40, "platform": "arm64 macOS laptop",
                   "profile_sha256": "a" * 64, "registry_sha256": "b" * 64, "observed_at": "2026-12-11T00:00:00+00:00"}
        row = {**receipt, "julia_version": receipt["julia"], "registry_uuid": GENERAL,
               "scope": "production_general", "queue_scope": "current",
               "registry_generation": pin, "registry_set_sha256": fingerprint,
               "request": {"name": "Example", "uuid": "8dfed614-e22c-5e08-85e1-65c5234f0b40",
                           "version": "0.5.5", "tree": "a" * 40},
               "status": "verified", "resolved_manifest_sha256": resolver,
               "phases": {phase: {"status": "verified", "manifest_after": final}
                          for phase in ("install", "precompile", "load")}}
        registry = {"uuid": GENERAL, "name": "General", "sha256": receipt["registry_sha256"]}
        projected = project(row, receipt, "current", pin, fingerprint, registry, pin, fingerprint)
        self.assertEqual(projected["final_manifest_sha256"], final)
        self.assertEqual(projected["resolved_manifest_sha256"], resolver)
        self.assertTrue(projected["environment_current"])
        self.assertFalse(project(row, receipt, "current", pin, fingerprint, registry, resolver, fingerprint)
                         ["environment_current"])
        self.assertIsNone(project(dict(row, registry_uuid="alternate"), receipt, "current", pin,
                                  fingerprint, registry, pin, fingerprint))
        row["phases"]["precompile"]["status"] = "failed"
        self.assertIsNone(project(row, receipt, "current", pin, fingerprint, registry, pin, fingerprint))
        row["status"] = "phase_failed"
        self.assertEqual(project(row, receipt, "current", pin, fingerprint, registry, pin, fingerprint)
                         ["runtime_status"], "phase_failed")


    def test_gitlab_keyset_cursor_keeps_query_and_advances_through_later_arrivals(self):
        def link(project):
            query = {**confirm_forges.LANGUAGE_QUERY, "id_after": str(project), "simple": "false"}
            return confirm_forges.GITLAB_PROJECTS + "?" + urlencode(query)

        def rows(project):
            return [{"id": project, "web_url": f"https://gitlab.com/group/Project{project}"}]

        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            with patch.object(confirm_forges, "conditional_page", side_effect=[
                (rows(42), {"Link": f'<{link(42)}>; rel="next"'}), ([], {}), (rows(43), {}),
            ]) as get:
                first = confirm_forges.gitlab_language(cache, pages=1)
                self.assertEqual((42, "page_budget"), (first["after"], first["status"]))
                self.assertEqual("caught_up", confirm_forges.gitlab_language(cache, pages=1)["status"])
                self.assertEqual(43, confirm_forges.gitlab_language(cache, pages=1)["after"])
                self.assertEqual(link(42), get.call_args_list[1].args[0])
            self.assertEqual(2, len(confirm_forges.candidate_rows("gitlab", cache)))
            with self.assertRaises(ValueError):
                confirm_forges.next_cursor(link(42).replace("gitlab.com", "elsewhere.example"), 42)
            with self.assertRaises(ValueError):
                confirm_forges.next_cursor(link(42), 41)

    def test_gitlab_language_timeout_preserves_cursor_and_backs_off(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            path = cache / "gitlab.language-state"
            original = json.dumps({"after": 42, "scan_started_at": 1})
            path.write_text(original)
            with patch.object(confirm_forges, "conditional_page", side_effect=TimeoutError) as get:
                status = confirm_forges.gitlab_language(cache)
                self.assertEqual((42, "transport_retry"), (status["after"], status["status"]))
                deferred = confirm_forges.gitlab_language(cache)
                self.assertEqual((42, "backoff"), (deferred["after"], deferred["status"]))
                get.assert_called_once()
            self.assertEqual(original, path.read_text())

    def test_forge_verification_honors_shared_cooldown_and_persists_429(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "gitlab.retry").write_text("9999999999")
            catalog = root / "catalog.jsonl"
            catalog.write_text("")
            leads = {"https://gitlab.com/team/first.jl": {}, "https://gitlab.com/team/second.jl": {}}
            first = {"status": "verified", "uuid": "f70d9fcc-e3ba-4ec1-9ab9-601ca8507994"}
            blocked = HTTPError("https://gitlab.com", 429, "rate", {"Retry-After": "600"}, io.BytesIO())
            with patch.object(confirm_forges, "candidate_rows", return_value=leads), patch.object(
                    confirm_forges, "build_record", side_effect=[first, blocked]) as build:
                self.assertEqual(0, confirm_forges.run("gitlab", root, root / "projects", catalog, 8)["attempted"])
                build.assert_not_called()
                (root / "gitlab.retry").write_text("0")
                report = confirm_forges.run("gitlab", root, root / "projects", catalog, 8)
                self.assertEqual(1, report["attempted"])
                self.assertEqual(1, report["counts"]["pending"])
                self.assertEqual(1, report["counts"]["http_429"])
                self.assertGreater(report["retry_at"], 0)
                self.assertEqual(0, confirm_forges.run("gitlab", root, root / "projects", catalog, 8)["attempted"])
                self.assertEqual(2, build.call_count)
            blocked.close()

    def test_forge_304_keeps_payload_and_pagination_headers(self):
        with tempfile.TemporaryDirectory() as temporary:
            page = Path(temporary) / "cursor.cache"
            url = "https://gitlab.com/api/v4/projects"
            headers = {"ETag": '"abc"', "Link": "<next>; rel=\"next\""}
            confirm_forges.save_page(page, [{"id": 42}], url, headers)
            unchanged = HTTPError(url, 304, "unchanged", {}, io.BytesIO())
            with (patch.object(confirm_forges.OPENER, "open", side_effect=unchanged) as fetch,
                  patch.object(confirm_forges.time, "sleep")):
                self.assertEqual(([{"id": 42}], headers), confirm_forges.conditional_page(url, page))
                self.assertEqual('"abc"', fetch.call_args.args[0].get_header("If-none-match"))
            unchanged.close()

    def test_forge_root_confirmation_keeps_repositories_with_cataloged_subpackages(self):
        repository = "https://gitlab.com/group/mono"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            catalog = root / "catalog.jsonl"
            catalog.write_text(json.dumps({"uuid": "existing", "repository": repository, "subdir": "lib/A"}) + "\n")
            with (patch.object(confirm_forges, "candidate_rows", return_value={repository: {}}),
                  patch.object(confirm_forges, "build_record", return_value={"status": "missing_root_project"}) as check):
                result = confirm_forges.run("gitlab", root, root / "projects", catalog, 4)
            self.assertEqual(1, result["attempted"])
            check.assert_called_once_with("gitlab", repository, {})

    def test_explicit_git_dependency_leads_preserve_revision_and_subdirectory(self):
        dependency = {"uuid": "f70d9fcc-e3ba-4ec1-9ab9-601ca8507994",
                      "repo-url": "git@github.com:Owner/Package.jl.git",
                      "repo-rev": "v1.0", "repo-subdir": "lib/A", "git-tree-sha1": "a" * 40}
        for manifest in ({"A": [dependency]}, {"deps": {"A": [dependency]}}):
            self.assertEqual([("A", dependency)], list(dependency_claims("docs/Manifest-v1.11.toml", manifest)))
        self.assertEqual("https://github.com/Owner/Package.jl", public_dependency_origin(dependency["repo-url"]))
        self.assertIsNone(public_dependency_origin("https://github.com/Owner/Package.jl/blob/main/Project.toml"))

    def test_reviewed_gitlab_discovery_rejects_mismatched_module_path(self):
        projects = Path(__file__).resolve().parents[1] / "data/discovery/reviewed-projects.jsonl"
        with projects.open() as stream:
            row = next(row for row in map(json.loads, stream) if row["repository"].startswith("https://gitlab.com/"))
        self.assertEqual(row, reviewed_discovery(row))
        row["project_declarations"]["module"]["path"] = "test/fixture.jl"
        with self.assertRaisesRegex(ValueError, "matching pinned Project and module"):
            reviewed_discovery(row)

    def test_verified_forge_heads_refresh_under_the_same_package_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            discovery, cache = root / "discovery", root / "codeberg-projects"
            discovery.mkdir()
            cache.mkdir()
            old, new = "f" * 40, "a" * 40
            old_date, new_date = "2026-12-10T00:00:00+00:00", "2026-12-12T00:00:00+00:00"
            now = time.time()
            packages, targets = [], []
            for name in ("Example", "Other"):
                origin = f"https://codeberg.org/owner/{name}.jl"
                row = dict(uuid=name, name=name, status="verified", revision=old, repository=origin, subdir=None,
                           registrations=[], module_oid="c" * 40, discovery_sources=["https://example.org/community"],
                           forge={"defaultBranchRef": {"target": {"oid": old}}},
                           project_declarations={"revision": old, "observed_at": old_date})
                file = cache / f"{sha256(origin.encode()).hexdigest()}.json"
                file.write_text(json.dumps(row))
                os.utime(file, (now - 90000, now - 90000))
                packages.append(row)
                targets.append(file)
            first = dict(packages[0], revision=new, forge={"defaultBranchRef": {"target": {"oid": new}}},
                         project_declarations={"revision": new, "observed_at": new_date})
            foreign = dict(packages[1], uuid="different", revision=new)
            with (patch.object(confirm_forges, "publisher_head", return_value=new) as head,
                  patch.object(confirm_forges, "public_project", side_effect=lambda *args: {"private": False}),
                  patch.object(confirm_forges, "build_record", side_effect=[first, foreign]) as verify):
                self.assertEqual(({"updated": 1, "identity_changed": 1}, 0),
                                 confirm_forges.recheck_publishers("codeberg", discovery, cache, packages, now))
                self.assertEqual(({}, 0), confirm_forges.recheck_publishers("codeberg", discovery, cache, packages, now))
            self.assertEqual(2, head.call_count)
            self.assertEqual(2, verify.call_count)
            updated = json.loads(targets[0].read_text())
            self.assertEqual(new, updated["revision"])
            self.assertEqual(packages[1], json.loads(targets[1].read_text()))
            previous_review = ("reviewed_public_project", packages[0])
            self.assertEqual(updated, resolve_discovery([previous_review, ("codeberg-projects", updated)], {})[0])

    def test_census_reserves_distinct_first_recheck_and_retry_slots(self):
        rows = [dict(name=name, uuid=name, version="1", tree="a" * 40) for name in "ABCDEF"]
        historical = {census_general.release_key(row) for row in rows[:4]}
        # A retry can also have an earlier verified observation.
        historical.add(census_general.release_key(rows[-1]))
        attempt = lambda row: row["name"] == "F"
        def choices(candidates, limit):
            return [(row["name"], purpose) for row, purpose in
                    census_general.select_candidates(candidates, limit, historical, attempt, False, 2 * census_general.RETRY_SECONDS)]
        expected = [("E", "first_observation"), ("A", "environment_recheck"), ("F", "due_retry")]
        self.assertEqual(expected + [("B", "environment_recheck")], choices(rows, 4))
        self.assertEqual(expected + [("B", "environment_recheck")], choices([rows[0], *rows, rows[-1]], 4))
        self.assertEqual(expected[:1], choices(rows, 1))
        self.assertEqual(expected[:2], choices(rows, 2))
        self.assertEqual(expected[:2] + [("B", "environment_recheck")], choices(rows[:-1], 3))
        forced = census_general.select_candidates([rows[-1]], 1, set(), lambda row: 100, True, 101)
        self.assertEqual([(rows[-1], "requested_retry")], forced)

    def test_production_scope_holds_a_generation_shift_before_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            row = {"uuid": "f70d9fcc-e3ba-4ec1-9ab9-601ca8507994", "name": "Sample", "version": "1.0", "tree": "a" * 40}
            with patch.object(census_general, "plan", return_value=("b" * 64, {"sha256": "c" * 64}, [row], {"general": 1})), \
                    patch.object(census_general, "generation", return_value="d" * 64), patch.object(census_general, "run") as run:
                result = census_general.scope_run(root, root / "results", "current", 1, set(), False)
                self.assertEqual("registry_advanced", result["state"])
                run.assert_not_called()

    def test_reviewed_manual_providers_keep_the_project_redirect_boundary(self):
        reviewed = {"publication_scope": "observed_upstream_manual", "response_sha256": "a" * 64}
        root = "https://docs.sciml.ai/PureKLU/stable/"
        scope = manual_scope(dict(reviewed, url=root))
        self.assertTrue(in_scope(root, *scope))
        self.assertFalse(in_scope("https://docs.sciml.ai/Other/stable/", *scope))
        self.assertFalse(in_scope("https://docs.sciml.ai/PureKLU/%2e%2e/Other/", *scope))
        root = "https://gadjetjl.readthedocs.io/en/latest/"
        scope = manual_scope(dict(reviewed, url=root))
        self.assertTrue(in_scope(root, *scope))
        self.assertFalse(in_scope("https://else.readthedocs.io/en/latest/", *scope))

    def test_manual_requires_current_readme_and_package_tuple(self):
        source = "https://github.com/owner/example.jl/blob/" + "a" * 40 + "/README.md"
        repo = "https://github.com/owner/example.jl"
        url = "https://owner.github.io/example.jl/stable/"
        package = {"uuid": "package", "name": "Example", "repository": repo, "subdir": None,
                   "readme": {"source": source, "oid": "b" * 40}}
        row, = candidates(package, {"b" * 40: f"[Documentation]({url})"})
        row.update(publication_scope="observed_upstream_manual", role="manual")
        add_documentation(package, [{**row, "revision": "c" * 40}, {**row, "subdir": "Other"}, row])
        self.assertEqual(package["documentation_evidence"], [row])
        self.assertFalse(in_scope("https://owner.github.io/example.jl/%2e%2e/other/", "owner.github.io", "example.jl"))
        self.assertFalse(in_scope("https://owner.github.io:444/example.jl/", "owner.github.io", "example.jl"))
        with self.assertRaisesRegex(ValueError, "redirect_outside_package_scope"):
            ScopedRedirect("owner.github.io", "example.jl").redirect_request(
                None, None, 302, "", {}, "https://other.example/example.jl/")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ledger = root / LEDGER
            ledger.parent.mkdir()
            check = dict(row, status="identity_observed", http_status=200, resolved_url=url,
                         response_sha256="d" * 64, response_bytes=100, title="Example",
                         observed_at="2026-12-11T00:00:00+00:00", catalog_snapshot="e" * 64)
            observations = [check, dict(check, status="http_503", http_status=503),
                            dict(check, resolved_url=url + "tutorial/"),
                            dict(check, resolved_url="https://else.github.io/example.jl/stable/")]
            ledger.write_text("".join(json.dumps(item) + "\n" for item in observations) + '{"partial":')
            published, = observed_manuals(root).values()
            self.assertEqual(published["url"], url)
            self.assertEqual(published["response_sha256"], check["response_sha256"])
            self.assertIsNone(published["deployed_release"])
            add_documentation(package, [row], published)
            self.assertEqual(package["documentation_evidence"], [row])
            add_documentation(package, [], published)
            self.assertEqual(package["documentation_evidence"], [published])

    def test_source_only_module_descriptions_require_native_immutable_coordinates(self):
        commit, project, blob = "a" * 40, "b" * 40, "c" * 40
        for repository, browse in (("https://codeberg.org/owner/Example.jl", "/src/commit/"),
                                   ("https://gitlab.com/group/owner/Example.jl", "/-/blob/")):
            record = dict(uuid="exact", name="Example", repository=repository, subdir=None,
                          registrations=[], module_oid=blob, project_blob=project, project={"version": "0.1.0"},
                          forge={"defaultBranchRef": {"target": {"oid": commit}}})
            review = dict(uuid="exact", name="Example", repository=repository, subdir=None, commit=commit,
                          version="0.1.0", project_blob=project, blob=blob, sha256="d" * 64,
                          method="reviewed_package_module_description", path="src/Example.jl",
                          source=f"{repository}{browse}{commit}/src/Example.jl")
            for wrong in (dict(uuid="other"), dict(project_blob=blob), dict(blob=project), dict(version="0.2.0"),
                          dict(source=f"{repository}/blob/{commit}/src/Example.jl")):
                add_description(record, {"exact": [{**review, **wrong}]})
                self.assertNotIn("description_evidence", record)
            add_description(record, {"exact": [review]})
            self.assertEqual(record["description_evidence"], review)

    def test_subproject_readme_description_requires_current_package_scope(self):
        repository, subdir = "https://github.com/example/monorepo", "packages/Example"
        commit, readme, entrypoint = (char * 40 for char in "abc")
        path = f"{subdir}/readme.md"
        source = f"{repository}/blob/{commit}/{path}"
        record = dict(uuid="exact", name="Example", status="verified", repository=repository, subdir=subdir,
                      registrations=[], module_oid=entrypoint,
                      forge={"defaultBranchRef": {"target": {"oid": commit}}},
                      readme={"oid": readme, "revision": commit, "source": source, "path": path})
        review = dict(uuid="exact", name="Example", repository=repository, subdir=subdir, commit=commit,
                      module_oid=entrypoint, blob=readme, revision=readme, path=path, source=source,
                      method="reviewed_publisher_readme_description")
        for wrong in (dict(uuid="other"), dict(subdir="other"), dict(path="README.md"), dict(path=f"{subdir}/README.md"),
                      dict(commit="0" * 40), dict(module_oid="0" * 40), dict(blob="0" * 40)):
            add_description(record, {"exact": [{**review, **wrong}]})
            self.assertNotIn("description_evidence", record)
        add_description(record, {"exact": [review]})
        self.assertEqual(record["description_evidence"], review)

    def test_source_links_count_physical_lines(self):
        for separator in ("\f", "\v", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"):
            with self.subTest(separator=repr(separator)):
                text = f"# comment{separator}function hidden()\r\nfunction visible()\nend\n"
                functions = [(a, b, symbol) for kind, a, b, _, symbol, *_ in text_units("src/Example.jl", text)
                             if kind == "declaration"]
                self.assertEqual(functions, [(2, 2, "visible")])
                doc = f"paragraph{separator}padding\r\n# Physical line\r\n"
                headings = [row[1:4] for row in text_units("docs/page.md", doc) if row[0] == "heading"]
                self.assertEqual(headings, [(2, 2, "Physical line")])

    def test_long_fences_and_named_docstrings_keep_exact_coordinates(self):
        source = ["````jldoctest example", "```", "resample(r; crs=projection)", "````"]
        examples = [row for row in text_units("guide.md", "\n".join(source)) if row[0] == "example"]
        self.assertEqual(examples, [("example", 2, 3, "\n".join(source[1:3]), None)])
        doc = ['@doc """', "énoncé " * 150, "", "Categorical values use mode substitution for missing values.",
               '""" defaultstats']
        passages = list(text_units("substitute.jl", "\n".join(doc)))
        self.assertIn(("paragraph", 4, 4, doc[3], "defaultstats"), passages)
        for _, first, last, excerpt, symbol, *span in passages:
            self.assertEqual(symbol, "defaultstats")
            body = "\n".join(doc[first - 1:last]).encode()
            if span:
                body = body[span[0]["start_byte"]:span[0]["end_byte"]]
            self.assertEqual(body, excerpt.encode())

    def test_annotated_methods_skip_comments_and_strings(self):
        source = [
            '#= comment with a nested #= block',
            '@inline function commented(x)',
            '=#',
            '@generated function still_commented(x)',
            '=#',
            'const fake = """',
            '@inline function in_string(x)',
            '"""',
            '"""',
            'The real function computes a derivative at a single point.',
            '@generated function doc_example(x)',
            '"""',
            '@inline Base.@generated function real_method(x)',
            '    # @inline commented(x) = x',
            'end',
            'Base.@noinline short_method(x) = x',
            '@unrelated @inline function unknown(x)',
            'Other.@inline function other(x)',
            '@inline something(x) == x',
        ]
        units = list(text_units("src/Example.jl", "\n".join(source)))
        self.assertEqual([unit for unit in units if unit[0] == "declaration"], [
            ("declaration", 13, 13, source[12], "real_method"),
            ("declaration", 16, 16, source[15], "short_method"),
        ])
        self.assertIn(("paragraph", 10, 11, "\n".join(source[9:11]), "real_method"), units)

    def test_multiline_export_keeps_source_lines(self):
        source = """module RollingFunctions
export rolling,
       rollmean, rollmedian, # mean, median
       rollstd
rollstats
export
    running
export stop,
#= comment
ignore
=#
end"""
        exports = [unit for unit in text_units("src/RollingFunctions.jl", source, entrypoint=True)
                   if unit[0] == "export"]
        self.assertEqual(exports, [
            ("export", 2, 2, "export rolling,", None),
            ("export", 3, 3, "rollmean, rollmedian,", None),
            ("export", 4, 4, "rollstd", None),
            ("export", 7, 7, "running", None),
            ("export", 8, 8, "export stop,", None),
        ])
        self.assertFalse(any(unit[0] == "export" for unit in text_units("other.jl", source)))

    def test_first_purpose_queue_keeps_unreviewed_packages(self):
        packaging = {"category": "Developer tools", "subcategory": "Binary artifacts", "method": "registry_structure"}
        inferred = {"category": "Data and I/O", "subcategory": "Streams", "method": "declared_purpose_rule"}
        confirmed = {**inferred, "method": "reviewed_release_purpose"}
        unreviewable = {"review": {"state": "insufficient_evidence"}}
        self.assertTrue(review_eligible(unreviewable))
        self.assertTrue(review_eligible(unreviewable, changed=True))
        self.assertTrue(review_eligible({"labels": [packaging, inferred]}))
        self.assertTrue(review_eligible({"labels": [packaging]}, packaging_only=True))
        self.assertFalse(review_eligible({"labels": [packaging], **unreviewable}, packaging_only=True))
        self.assertFalse(review_eligible({"labels": [confirmed]}))

    def test_release_uses_preferred_manifest_and_preserves_prior_topic(self):
        uuid = "7876af07-990d-54b4-ab0e-23690620f79a"
        tree = "a" * 40
        version = "1.2.3"
        receipt = dict(uuid=uuid, name="Example", registry=GENERAL, version=version, tree=tree,
                       source="https://storage.julialang.net/package/example", status="verified_exact_tree")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "release-trees").mkdir()
            (root / "raw").mkdir()
            archive = root / "release-trees" / f"{tree}.tar.gz"
            with tarfile.open(archive, "w:gz") as source:
                for path, command in (("Project.toml", "fallback"), ("JuliaProject.toml", "preferred")):
                    body = f'name = "Example"\nuuid = "{uuid}"\n[apps]\n{command} = {{}}\n'.encode()
                    member = tarfile.TarInfo(path)
                    member.size = len(body)
                    source.addfile(member, io.BytesIO(body))
            receipt["archive_sha256"] = sha256(archive.read_bytes()).hexdigest()
            cache_release_fields(root, receipt)
            fields = json.loads(next((root / "raw/release-fields").glob("*.json")).read_text())
            self.assertEqual("JuliaProject.toml", fields["project"]["path"])
            self.assertEqual([{"executable": "preferred"}], fields["pkg_apps"]["executables"])
            self.assertEqual(("matched_project", uuid, receipt["archive_sha256"]),
                             tuple(fields["project_identity"][key] for key in ("status", "declared_uuid", "archive_sha256")))
            other_uuid = "0ea9e519-4b71-545c-a82d-87a78e0d033b"
            body = f'name = "Example"\nuuid = "{other_uuid}"\n'.encode()
            with tarfile.open(archive, "w:gz") as source:
                member = tarfile.TarInfo("Project.toml")
                member.size = len(body)
                source.addfile(member, io.BytesIO(body))
            receipt["archive_sha256"] = sha256(archive.read_bytes()).hexdigest()
            cache_release_fields(root, receipt)
            fields = json.loads(next((root / "raw/release-fields").glob("*.json")).read_text())
            self.assertEqual("different_declared_uuid", fields["project_identity"]["status"])
            self.assertEqual(other_uuid, fields["project_identity"]["declared_uuid"])
            self.assertNotIn("project", fields)
        prior_label = {"category": "Developer tools", "subcategory": "Documentation", "source": "existing"}
        new_label = {"category": "Developer tools", "subcategory": "Command-line tools"}
        record = {"latest_version": version, "labels": [prior_label], "review": {"state": "reviewed"},
                  "registrations": [{"registry": {"uuid": GENERAL}, "versions": {version: {"git-tree-sha1": tree}}}]}
        decision = {**receipt, "labels": [prior_label, new_label], "lines": [1, 1]}
        add_release_purpose(record, [{**decision, "tree": "b" * 40}, decision])
        self.assertEqual(["Documentation", "Command-line tools"], [label["subcategory"] for label in record["labels"]])
        self.assertEqual(prior_label, record["labels"][0])
        self.assertEqual(tree, record["labels"][1]["revision"])

        older = dict(decision, name="Example", path="README.md", blob="b" * 40)
        rolled = {**record, "name":"Example", "latest_version":"9.0.0", "labels":[prior_label],
                  "readme":{"oid":older["blob"]},
                  "registrations":[{"registry":{"uuid":GENERAL},
                                    "versions":{version:{"git-tree-sha1":tree},"9.0.0":{"git-tree-sha1":"c" * 40}}}]}
        changed = {**rolled, "readme":{"oid":"e" * 40}}
        add_release_purpose(rolled, [older])
        self.assertEqual(older, rolled["labels"][1]["evidence"])
        self.assertNotIn("description_evidence", rolled)
        add_release_purpose(changed, [older])
        self.assertEqual([prior_label], changed["labels"])

    def test_exact_mirror_project_can_supply_app_evidence_without_an_archive(self):
        repository = "https://github.com/owner/Example.jl"
        uuid = "7876af07-990d-54b4-ab0e-23690620f79a"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mirror = root / "repos" / f"{sha256(repository.encode()).hexdigest()}.git"
            mirror.parent.mkdir()
            (root / "raw").mkdir()
            subprocess.run(["git", "init", "--bare", "-q", mirror], check=True)
            git = ["git", "-C", mirror]
            body = f'name = "Example"\nuuid = "{uuid}"\n[apps]\nexample = {{}}\n'
            blob = subprocess.check_output(git + ["hash-object", "-w", "--stdin"], input=body, text=True).strip()
            tree = subprocess.check_output(git + ["mktree"],
                                           input=f"100644 blob {blob}\tJuliaProject.toml\n", text=True).strip()
            receipt = {"uuid": uuid, "name": "Example", "registry": GENERAL, "tree": tree, "version": "1.0.0",
                       "repository": repository, "source": f"https://storage.julialang.net/package/{uuid}/{tree}"}
            cache_oversize_app_declarations(root, receipt)
            row = json.loads(next((root / "raw/release-fields").glob("*.json")).read_text())
            self.assertEqual("exact_bare_git_tree", row["verification"])
            self.assertEqual(blob, row["pkg_apps"]["blob"])
            self.assertFalse((root / "release-trees").exists())

    def test_legacy_binary_classification_preserves_purpose_review(self):
        release = {"registry": GENERAL, "version": "1.0.0+0", "tree": "a" * 40, "name": "Legacy_jll"}
        purpose = {"category": "Data and I/O", "subcategory": "Compression"}
        record = {"name": release["name"], "latest_version": release["version"], "labels": [purpose],
                  "review": {"state": "reviewed"}, "registrations": [{"registry": {"uuid": GENERAL},
                  "versions": {release["version"]: {"git-tree-sha1": release["tree"]}}}]}
        proof = {**release, "verified_scope": "declared_legacy_binary_artifact_wrapper", "source": "wrapper"}
        add_legacy_binary(record, [{**proof, "tree": "b" * 40}])
        self.assertEqual([purpose], record["labels"])
        add_legacy_binary(record, [proof])
        add_legacy_binary(record, [proof])
        self.assertEqual([purpose, "Binary artifacts"], [record["labels"][0], record["labels"][1]["subcategory"]])
        self.assertEqual(proof, record["labels"][1]["evidence"])
        self.assertEqual({"state": "reviewed"}, record["review"])

    def test_stale_confirmation_queue_keeps_positives_and_recent_negatives(self):
        import os
        from confirm_github import cache_path, confirmation_queue, save_result

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            now = 15 * 86400
            locations = {(name, "") for name in ("test/verified", "test/fresh", "test/stale", "test/changed", "test/new")}
            for name, age, status in (("verified", 10, "verified"), ("fresh", 0, "missing_project"),
                                      ("stale", 8, "invalid_project"), ("changed", 2, "missing_project")):
                path = cache_path(cache, f"test/{name}", "")
                save_result(path, {"status": status})
                os.utime(path, (now - age * 86400,) * 2)
            fresh, retry = confirmation_queue(locations, cache, {"test/changed": "1970-01-15T00:00:00Z"}, now)
            self.assertEqual([row[0] for row in fresh], ["test/new"])
            self.assertEqual([row[0] for row in retry], ["test/changed", "test/stale"])
            _, _, path, old = retry[0]
            save_result(path, {"status": "verified"}, old)
            history, = (cache / "history").glob("*.json")
            self.assertEqual(json.loads(history.read_text()), old)
            self.assertEqual(json.loads(path.read_text()), {"status": "verified"})

    def test_workspaces_confirm_nested_packages_and_exclude_support_projects(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", directory], check=True)

            def write(path, text):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)

            write("Project.toml", '[workspace]\nprojects = ["nested", "nested", "examples", "../outside", "environment"]\n')
            write("nested/Project.toml", '[workspace]\nprojects = ["Lib"]\n')
            project = 'name = "Lib"\nuuid = "7876af07-990d-54b4-ab0e-23690620f79a"\n'
            for folder in ("nested/Lib", "examples", "environment"):
                write(folder + "/Project.toml", project)
            write("nested/Lib/src/Lib.jl", "module Lib\nend\n")
            write("examples/src/Lib.jl", "module Lib\nend\n")
            write("client/Project.toml", '''
[deps]
Lib = "7876af07-990d-54b4-ab0e-23690620f79a"
Outside = "c3145ca6-21ca-4b9e-90e9-fdde7ccb7384"
Wrong = "c3145ca6-21ca-4b9e-90e9-fdde7ccb7384"
[sources]
Lib = {path = "../nested/Lib"}
Outside = {path = "../../outside"}
Wrong = {path = "../examples"}
''')
            subprocess.run(["git", "-C", directory, "add", "."], check=True)
            subprocess.run(["git", "-C", directory, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                            "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture"], check=True)
            revision = subprocess.check_output(["git", "-C", directory, "rev-parse", "HEAD"], text=True).strip()
            result = inspect_workspace(root / ".git", revision, "https://github.com/example/project.jl")
            self.assertEqual(result["counts"], {"confirmed": 1, "excluded_support_project": 1, "unsafe_path": 1,
                                                "workspace_environment": 1, "missing_module": 1})
            self.assertEqual(result["proofs"][0]["subdir"], "nested/Lib")
            self.assertEqual(result["proofs"][0]["workspace_parent"], "nested/Project.toml")
            result = inspect_local_sources(root / ".git", revision, "https://github.com/example/project.jl",
                                           "client/Project.toml")
            self.assertEqual(result["counts"], {"over_limit": 0, "confirmed": 1, "unsafe_path": 1,
                                                "project_identity_mismatch": 1})
            self.assertEqual(result["proofs"][0]["subdir"], "nested/Lib")
            self.assertEqual(result["proofs"][0]["declared_path"], "../nested/Lib")

    def test_capped_single_day_single_size_partitions_split_at_second_boundaries(self):
        from datetime import date

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            day = date(2026, 12, 1)
            with patch("discover.github_search", side_effect=[
                {"total_count": 1_050, "incomplete_results": False, "items": []},
                {"total_count": 1, "incomplete_results": False, "items": [{"id": 13}]},
                {"total_count": 1, "incomplete_results": False, "items": [{"id": 41}]},
            ]) as search:
                github_packages(root, day, day, BoundaryRefresh(), (48, 48))
            left, right = [call.args[0] for call in search.call_args_list[1:]]
            self.assertIn("T00:00:00Z..2026-12-01T11:59:59Z size:48..48", left)
            self.assertIn("T12:00:00Z..2026-12-01T23:59:59Z size:48..48", right)

    def test_long_markdown_line_keeps_exact_utf8_slices(self):
        phrase = "Read the mapped file using views with no separate allocation."
        line = "αβγ " * 158 + phrase + " δ " * 400
        markdown = f"# Title\n{line}\n\n```julia\n{line}\n```\n"
        spans = list(prose_units(markdown))
        self.assertTrue(any(phrase in excerpt for _, _, _, excerpt, _, _ in spans))
        for kind, first, last, excerpt, symbol, span in spans:
            self.assertEqual(("paragraph", 2, 2, None), (kind, first, last, symbol))
            self.assertEqual(excerpt.encode(), line.encode()[span["start_byte"]:span["end_byte"]])
            self.assertLessEqual(len(excerpt), 800)

    def test_jll_formats_keep_declared_platforms_and_package_local_products(self):
        project = {"deps": {"LazyJLLWrappers": WRAPPERS["LazyJLLWrappers"]}}
        manifest = b'''[[builds]]
platform = "aarch64-apple-darwin"
[[builds.products]]
name = "libdemo"
type = "library"
[[builds]]
platform = "x86_64-linux-gnu"
[[builds.products]]
name = "libdemo"
type = "library"
[[builds.products]]
name = "optional_demo"
type = "executable"
'''
        files = {"JLL.toml": manifest,
                 "src/Demo_jll.jl": b"module Demo_jll\nusing LazyJLLWrappers\n@generate_jll_from_toml()\nend\n"}
        evidence = source_evidence(files, "Demo_jll", project)
        self.assertEqual(["libdemo"], [row["name"] for row in evidence["common_products"]])
        self.assertEqual(4, evidence["common_products"][0]["source"]["line"])
        self.assertEqual(2, len(evidence["declared_platforms"]))
        self.assertIsNone(source_evidence(files, "Demo", project))
        wrapper = b'JLLWrappers.@declare_library_product(libdemo, "libdemo")\n'
        conventional = {"src/wrappers/aarch64-apple-darwin.jl": wrapper}
        evidence = source_evidence(conventional, "Demo_jll", {"deps": {"JLLWrappers": WRAPPERS["JLLWrappers"]}})
        self.assertEqual("generated_wrappers", evidence["packaging"])
        self.assertEqual([], evidence["declared_platforms"])
        self.assertEqual("libdemo", evidence["common_products"][0]["name"])
        registration = {"registry": {"url": "https://example.test/Registry", "sha256": "a" * 64, "uuid": GENERAL},
                        "dependencies": {"0": project["deps"]}}
        label = registry_label({"name": "Demo_jll", "registrations": [registration]})
        self.assertEqual({"LazyJLLWrappers": ["0"]}, label["evidence"]["dependency_ranges"])

    def test_jll_manifest_size_skip_preserves_the_measured_size_for_matched_projects(self):
        uuid = "7876af07-990d-54b4-ab0e-23690620f79a"
        project = (f'name = "Demo_jll"\nuuid = "{uuid}"\n[deps]\n'
                   f'LazyJLLWrappers = "{WRAPPERS["LazyJLLWrappers"]}"\n').encode()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "release-trees").mkdir()
            (root / "raw").mkdir()
            tree = "a" * 40
            archive = root / "release-trees" / f"{tree}.tar.gz"
            with tarfile.open(archive, "w:gz") as source:
                for path, body in (("Project.toml", project), ("JLL.toml", b"# oversize")):
                    member = tarfile.TarInfo(path)
                    member.size = len(body)
                    source.addfile(member, io.BytesIO(body))
            receipt = dict(uuid=uuid, name="Demo_jll", registry=GENERAL, version="1.0", tree=tree,
                           source="https://storage.julialang.net/package/demo", status="verified_exact_tree",
                           archive_sha256=sha256(archive.read_bytes()).hexdigest())
            with patch("recover_release_trees.JLL_MANIFEST_LIMIT", 4):
                cache_release_fields(root, receipt)
            fields = json.loads(next((root / "raw/release-fields").glob("*.json")).read_text())
        self.assertNotIn("binary_artifacts", fields)
        self.assertEqual({"status": "jll_manifest_size_limit", "path": "JLL.toml", "bytes": 10, "limit": 4},
                         fields["binary_artifact_observation"])

    def test_fixture_registry_is_retained_and_never_used_as_production_identity(self):
        fixture = {"registry": {"uuid": "fixture"}, "name": "DemoFixture", "repository": None, "subdir": None}
        genuine = {"registry": {"uuid": GENERAL}, "name": "Demo", "repository": "https://github.com/julia/demo", "subdir": "lib/Demo"}
        package = {"registrations": [fixture, genuine], "name": fixture["name"]}
        self.assertEqual([genuine], apply_registry_authority(package, {"fixture"})["registrations"])
        self.assertEqual([fixture], package["historical_registrations"])
        self.assertEqual(genuine["name"], package["name"])
        self.assertEqual([], apply_registry_authority({"registrations": [fixture]}, {"fixture"})["registrations"])

    def test_code_retry_preserves_prior_stable_pages_at_transient_or_capped_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "coverage").mkdir()
            partition = "github-code-Project.toml-1-2"
            page = root / f"{partition}-1.json"
            receipt = root / "coverage" / f"{partition}.json"
            item = {"repository": {"id": 8}, "path": "lib/Project.toml"}
            complete = {"total_count": 1, "incomplete_results": False, "items": [item]}
            page.write_text(json.dumps(complete))
            receipt.write_text(json.dumps({"partition": partition, "status": "stable", "observed_at": 1, "expected_pages": 1}))
            for transient in (RuntimeError("temporarily unavailable"), dict(complete, total_count=1001)):
                patch_args = {"side_effect": transient} if isinstance(transient, Exception) else {"return_value": transient}
                with patch("discover.github_search", **patch_args):
                    retry_project_leaves(root, 1)
                self.assertEqual(complete, json.loads(page.read_text()))
                self.assertEqual("stale", json.loads(receipt.read_text())["status"])
                receipt.write_text(json.dumps({"partition": partition, "status": "stable", "observed_at": 1, "expected_pages": 1}))
            status, details = project_page_observation([dict(complete, total_count=2, items=[item, item])])
            self.assertEqual(("project_count_mismatch", 1), (status, details["unique_locations"]))

    def test_partial_code_cache_cannot_become_stable_after_a_smaller_first_page(self):
        from discover import coverage

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = "github-code-Project.toml-1-2"
            coverage(root, key, "stable", expected_pages=2, retry_after=time.time() + 86400)
            small = dict(total_count=0, items=[], incomplete_results=False)
            first = root / f"{key}-1.json"
            first.write_text(json.dumps(small))
            with patch("discover.github_search", side_effect=RuntimeError("unavailable")) as search:
                retry_project_leaves(root, 1)
            search.assert_called_once()
            receipt = json.loads((root / "coverage" / f"{key}.json").read_bytes())
            self.assertEqual("missing_pages", receipt["status"])
            self.assertEqual([2], receipt["missing_page_numbers"])
            self.assertEqual(small, json.loads(first.read_bytes()))
            with patch("discover.github_search") as search:
                retry_project_leaves(root, 1)
                search.assert_not_called()
            with (patch("discover.time.time", return_value=time.time() + 21601),
                  patch("discover.github_search", return_value=small) as search):
                retry_project_leaves(root, 1)
                search.assert_called_once()
            recovered = json.loads((root / "coverage" / f"{key}.json").read_bytes())
            self.assertEqual(("stable", 1), (recovered["status"], recovered["expected_pages"]))
            self.assertNotIn("missing_page_numbers", recovered)

    def test_missing_middle_repository_page_invalidates_prior_success(self):
        from discover import coverage, retry_repository_leaves
        from resume_discovery import reconcile_repository_partition

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = "github-2026-03-30-2026-04-20"
            coverage(root, key, "pages_observed", expected_pages=3, advertised=201,
                     unique_repositories=201, received_rows=201)
            for page in [1, 3]:
                (root / f"{key}-{page}.json").write_text(json.dumps(dict(
                    total_count=201, incomplete_results=False, items=[{"id": page}])))
            state = root / "maintenance"
            weekly = state / "weekly-github"
            weekly.mkdir(parents=True)
            (weekly / f"{key}.json").write_text(json.dumps({"verified_at": time.time()}))
            with patch("resume_discovery.github_search", side_effect=RuntimeError("offline")) as search:
                reconcile_repository_partition(root, state)
            search.assert_called_once()
            with patch("discover.github_search") as search:
                retry_repository_leaves(root, 0)
                search.assert_not_called()
            receipt = json.loads((root / "coverage" / f"{key}.json").read_bytes())
            self.assertEqual("repository_count_mismatch", receipt["status"])
            self.assertEqual([2], receipt["missing_page_numbers"])
            self.assertEqual(2, receipt["unique_repositories"])
            with patch("discover.github_search", return_value=dict(total_count=0, items=[],
                                                                    incomplete_results=False)):
                retry_repository_leaves(root, 1)
            recovered = json.loads((root / "coverage" / f"{key}.json").read_bytes())
            self.assertEqual(("pages_observed", 1), (recovered["status"], recovered["expected_pages"]))
            self.assertNotIn("missing_page_numbers", recovered)

    def test_repository_retry_recovers_complete_cache_after_interrupted_receipt_update(self):
        from discover import coverage, retry_repository_leaves

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            partition = "github-2026-03-30-2026-04-20"
            coverage(root, partition, "repository_count_mismatch", advertised=101, expected_pages=2,
                     reconciliation_retry_after=0)
            for number, ids in enumerate((range(100), [100]), 1):
                (root / f"{partition}-{number}.json").write_text(json.dumps({
                    "total_count": 101, "incomplete_results": False, "items": [{"id": i} for i in ids]}))
            with patch("discover.github_search") as query:
                retry_repository_leaves(root, 1)
                query.assert_not_called()
            result = json.loads((root / "coverage" / f"{partition}.json").read_bytes())
            self.assertEqual(("pages_observed", 101), (result["status"], result["unique_repositories"]))

    def test_repository_candidates_respect_completed_partition_page_count(self):
        from confirm_github import candidates as repository_candidates
        from discover import coverage

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            partition = "github-2026-01-01-2026-01-31"
            unverified = "github-2026-02-01-2026-02-28"

            def write_page(stamp, page, name):
                path = root / f"{stamp}-{page}.json"
                path.write_text(json.dumps({"items": [{"full_name": name, "private": False}]}))
                return path

            write_page(partition, 1, "Owner/Current.jl")
            retained = write_page(partition, 2, "Owner/Retained.jl")
            write_page(unverified, 1, "Owner/Unverified.jl")
            write_page("github-legacy", 1, "Owner/Legacy.jl")
            coverage(root, partition, "pages_observed", expected_pages=1)
            coverage(root, unverified, "repository_count_mismatch", expected_pages=0)

            self.assertEqual(
                ["owner/current.jl", "owner/unverified.jl", "owner/legacy.jl"],
                [name for name, _ in repository_candidates(root)],
            )
            self.assertTrue(retained.is_file())

    def test_weekly_repository_empty_refresh_retires_stale_candidate_pages(self):
        from confirm_github import candidates as repository_candidates
        from discover import BoundaryRefresh, coverage
        from resume_discovery import reconcile_repository_partition

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache, state = root / "cache", root / "maintenance"
            cache.mkdir()
            state.mkdir()
            stamp = "github-2026-01-01-2026-01-31"
            first, last = (cache / f"{stamp}-{page}.json" for page in (1, 2))
            for path, name in ((first, "Current"), (last, "Retained")):
                path.write_text(json.dumps({"items": [{"full_name": f"Owner/{name}.jl", "private": False}]}))
            old_pages = [path.read_bytes() for path in (first, last)]
            coverage(cache, stamp, "pages_observed", expected_pages=2)
            receipt = cache / "coverage" / f"{stamp}.json"
            old_receipt = receipt.read_bytes()
            now = time.time() + BoundaryRefresh.age + 1
            empty = {"total_count": 0, "items": [], "incomplete_results": False}

            with (patch("resume_discovery.time.time", return_value=now),
                  patch("resume_discovery.github_search", return_value={**empty, "incomplete_results": True})):
                reconcile_repository_partition(cache, state)
            self.assertEqual(old_receipt, receipt.read_bytes())
            self.assertEqual(old_pages, [path.read_bytes() for path in (first, last)])
            self.assertEqual(2, len(list(repository_candidates(cache))))

            with (patch("resume_discovery.time.time", return_value=now + 21601),
                  patch("resume_discovery.github_search", return_value=empty) as search):
                reconcile_repository_partition(cache, state)
            search.assert_called_once()
            self.assertEqual(1, search.call_args.args[1])
            completed = json.loads(receipt.read_bytes())
            self.assertEqual(("pages_observed", 1, 0),
                             (completed["status"], completed["expected_pages"], completed["advertised"]))
            self.assertEqual(empty, json.loads(first.read_bytes()))
            self.assertEqual(old_pages[1], last.read_bytes())
            self.assertEqual([], list(repository_candidates(cache)))

    def test_code_retry_retains_only_public_project_leads_from_a_partial_fetch(self):
        from confirm_github import code_candidates
        from discover import cached_repository_pages

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "coverage").mkdir()
            partition = "github-code-Project.toml-1-2"
            receipt = root / "coverage" / f"{partition}.json"
            receipt.write_text(json.dumps({"partition": partition, "status": "missing_pages",
                                           "observed_at": 1, "expected_pages": 2}))
            item = {"repository": {"id": 8, "full_name": "Owner/Package.jl", "private": False},
                    "path": "lib/Project.toml"}
            first = {"total_count": 101, "incomplete_results": False, "items": [
                item, item, {**item, "path": "lib/../Project.toml"},
                {**item, "repository": {**item["repository"], "id": 9, "private": True}},
            ]}
            with patch("discover.github_search", side_effect=[first, RuntimeError("unavailable")]):
                retry_project_leaves(root, 1)
            self.assertEqual([], cached_repository_pages(root, partition, 2)[1])
            self.assertEqual([("owner/package.jl", "lib")], list(code_candidates(root)))
            observed = json.loads((root / "incomplete-project-leads" / receipt.name).read_text())
            self.assertEqual((partition, 1), (observed["partition"], observed["items"][0]["page"]))
            self.assertEqual("missing_pages", json.loads(receipt.read_text())["status"])

    def test_code_retry_splits_after_repeated_mismatches_without_cached_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "coverage").mkdir()
            parent = "github-code-Project.toml-94-117"
            receipt = root / "coverage" / f"{parent}.json"
            receipt.write_text(json.dumps({"partition": parent, "status": "missing_pages",
                                           "parent_partition": "github-code-Project.toml-94-140",
                                           "observed_at": 1, "expected_pages": 1,
                                           "retry_observation": {"status": "project_count_mismatch",
                                                                 "page_advertisements": [153, 168]}}))
            pages = [{"total_count": count, "incomplete_results": False, "items": []}
                     for count in (153, 168)]
            with patch("discover.github_search", side_effect=pages) as query:
                retry_project_leaves(root, 1)
                self.assertEqual(2, query.call_count)
            split = json.loads(receipt.read_text())
            self.assertEqual("split", split["status"])
            self.assertEqual(["github-code-Project.toml-94-105", "github-code-Project.toml-106-117"],
                             split["child_partitions"])
            self.assertEqual("github-code-Project.toml-94-140", split["parent_partition"])
            self.assertFalse(list(root.glob("github-code-*.json")))

    def test_code_retry_subdivides_unstable_totals_with_a_bounded_followup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "coverage").mkdir()
            parent = "github-code-Project.toml-1-8"
            pages = [{"total_count": count, "incomplete_results": False, "items": []}
                     for count in (101, 102)]
            for number, payload in enumerate(pages, 1):
                (root / f"{parent}-{number}.json").write_text(json.dumps(payload))
            receipt = root / "coverage" / f"{parent}.json"
            receipt.write_text(json.dumps({"partition": parent, "status": "project_count_mismatch",
                                           "observed_at": 1, "expected_pages": 2}))
            with patch("discover.github_search", side_effect=pages) as query:
                retry_project_leaves(root, 1)
                self.assertEqual(2, query.call_count)
            split = json.loads(receipt.read_text())
            self.assertEqual("split", split["status"])
            self.assertEqual(["github-code-Project.toml-1-4", "github-code-Project.toml-5-8"],
                             split["child_partitions"])
            self.assertEqual(pages[1], json.loads((root / f"{parent}-2.json").read_text()))
            with patch("discover.github_search", return_value={**pages[0], "total_count": 0}) as query:
                retry_project_leaves(root, 1)
                query.assert_called_once_with("uuid filename:Project.toml size:1..4", 1, "code")
            observed = [json.loads((root / "coverage" / f"{child}.json").read_text())
                        for child in split["child_partitions"]]
            self.assertEqual(["stable", "pending_reconciliation"], [child["status"] for child in observed])
            self.assertTrue(all(child["parent_partition"] == parent for child in observed))

    def test_census_reuse_requires_the_same_verified_runtime_inputs(self):
        phases = ["install", "precompile", "load"]
        row = {
            "request": {"name": "Example", "uuid": "package", "version": "1.0", "tree": "root"},
            "requested_phases": phases,
            "resolved_manifest_sha256": "resolved",
            "sources": [{"name": "Example", "uuid": "package", "version": "1.0",
                         "tree": "source", "archive_sha256": "compressed-1"}],
            "artifacts": [{"tree": "artifact", "sha256": "bytes"}],
            "phases": {phase: {"status": "verified", "manifest_after": "installed"} for phase in ["artifacts", *phases]},
            "status": "verified",
        }
        environment = {"julia_revision": "toolchain", "platform": "arm64", "profile_sha256": "sandbox"}
        row["runtime_identity"] = runtime_identity(row, environment)
        candidate = [({"receipt": "receipt.json"}, row)]
        self.assertIsNotNone(reusable_runtime(row["runtime_identity"], candidate))
        new = deepcopy(row)
        new["sources"][0]["archive_sha256"] = "compressed-2"
        self.assertIsNotNone(reusable_runtime(runtime_identity(new, environment), candidate))
        for field, key in [("sources", "tree"), ("artifacts", "sha256")]:
            new = deepcopy(row)
            new[field][0][key] = "changed"
            self.assertIsNone(reusable_runtime(runtime_identity(new, environment), candidate))
        self.assertIsNone(reusable_runtime(runtime_identity(row, {**environment, "julia_revision": "wrong"}), candidate))
        self.assertIsNone(reusable_runtime(runtime_identity(row, {**environment, "precompile_mode": "pkg_strict_single_worker"}), candidate))
        new = deepcopy(row)
        new["requested_phases"] = ["install", "load"]
        self.assertIsNone(reusable_runtime(runtime_identity(new, environment), candidate))
        row["phases"]["precompile"]["status"] = "worker_exit"
        self.assertIsNone(reusable_runtime(row["runtime_identity"], candidate))

    def test_coverage_timeout_retains_only_the_matching_dated_measurement(self):
        from refresh_catalog import refresh_summary

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "catalog-summary.json"
            evidence = {"catalog_revision": "a", "observed_at": "2026-12-11T04:00:00Z", "current_passages": 668}
            path.write_text(json.dumps({"passage_corpus": evidence}))
            with patch("refresh_catalog.subprocess.check_output", side_effect=["{}", subprocess.TimeoutExpired("rails", 90)]):
                refresh_summary(root, root / "catalog.jsonl", None, "a")
            self.assertEqual({**evidence, "refresh_status": "retained_after_measurement_failure"},
                             json.loads(path.read_text())["passage_corpus"])
            with patch("refresh_catalog.subprocess.check_output", side_effect=["{}", subprocess.TimeoutExpired("rails", 90)]):
                refresh_summary(root, root / "catalog.jsonl", None, "b")
            self.assertNotIn("passage_corpus", json.loads(path.read_text()))

    def test_empty_passage_catch_up_preserves_the_published_shard(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "maintenance").mkdir()
            (root / "maintenance/catalog-refresh.json").write_text(json.dumps({"catalog_sha256": "a"}))
            summary_path = refresh_catalog.coverage_path(root, "a")
            summary_path.parent.mkdir(parents=True)
            summary = json.dumps({"catalog_revision": "a", "passage_corpus": {
                "catalog_revision": "a", "index_batch": {"shard_sha256": "observed-shard"}
            }})
            summary_path.write_text(summary)
            (root / "catalog.jsonl").touch()
            shard = root / "maintenance/passage-refresh.jsonl"
            shard.write_bytes(b"prior release rows")
            with (patch.object(refresh_catalog, "passage_gaps", return_value=set()),
                  patch.object(refresh_catalog, "measure_passages") as measure):
                refresh_catalog.publish(root, passage_catch_up=48)
            self.assertEqual(shard.read_bytes(), b"prior release rows")
            measure.assert_not_called()
            self.assertEqual(summary, summary_path.read_text())
            with patch.object(refresh_catalog, "measure_passages") as measure:
                refresh_catalog.refresh_summary(root, root / "catalog.jsonl", None, "a", {"attempts": 0},
                                                base_summary={"catalog_revision": "a", "catalog_uuids": 2})
            measure.assert_not_called()
            updated = json.loads(summary_path.read_text())
            self.assertEqual(2, updated["catalog_uuids"])
            self.assertEqual(json.loads(summary)["passage_corpus"], updated["passage_corpus"])

    def test_registry_transient_keeps_prepared_active_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "maintenance").mkdir()
            generation = root / "registry-current" / "pinned"
            generation.mkdir(parents=True)
            archive = "general-" + "a" * 40 + ".tar.gz"
            baseline = json.dumps({"registrations": [{"registry": {"uuid": GENERAL, "archive": archive}}]})
            (root / "registry-v3.jsonl").write_text(baseline)
            (generation / "registry.jsonl").write_text(baseline)
            feed = root / "maintenance" / "general-feed.json"
            feed.write_text(json.dumps({"active": "pinned"}))
            with (patch("refresh_general.poll_commit", side_effect=URLError("temporary")),
                  patch("refresh_general.probe_head", side_effect=URLError("temporary")),
                  patch("refresh_general.julia_count", return_value=1)):
                self.assertEqual(generation, refresh_general.refresh_general(root))
            state = json.loads(feed.read_text())
            self.assertEqual("pinned", state["active"])
            self.assertTrue(all(source["outcome"] == "URLError" for source in state["sources"].values()))

    def test_registry_inventory_is_reused_when_a_julia_slot_opens(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "maintenance").mkdir()
            (root / "build-census").mkdir()
            raw = root / "raw/registries"
            raw.mkdir(parents=True)
            active = root / "registry-current/pinned"
            active.mkdir(parents=True)
            intake = root / "empty-intake.jsonl"
            intake.touch()
            old_commit, new_commit = "a" * 40, "b" * 40
            old_archive = f"general-{old_commit}.tar.gz"
            new_archive = f"general-{new_commit}.tar.gz"
            (raw / old_archive).touch()
            (raw / new_archive).touch()

            def inventory(archive):
                return json.dumps({"registrations": [{"registry": {
                    "uuid": GENERAL, "archive": archive, "url": "https://github.com/JuliaRegistries/General",
                }}]}) + "\n"

            (root / "registry-v3.jsonl").write_text(inventory(old_archive))
            (active / "registry.jsonl").write_text(inventory(old_archive))
            feed = root / "maintenance/general-feed.json"
            feed.write_text(json.dumps({"active": active.name, "sources": {GENERAL: {"archive": new_archive}}}))
            commands = []

            def run(command, **_options):
                commands.append(command)
                if Path(command[1]).name == "registry_census.py":
                    Path(command[4]).write_text(inventory(new_archive))
                else:
                    for output in command[-2:]:
                        output.touch()

            with (patch.object(refresh_general, "INTAKE", intake),
                  patch.object(refresh_general, "STOP_AT", 0),
                  patch.object(refresh_general, "update_registry_leads"),
                  patch.object(refresh_general, "poll_commit", return_value={"commit": new_commit}),
                  patch.object(refresh_general, "julia_count", side_effect=[2, 1]),
                  patch.object(refresh_general.subprocess, "run", side_effect=run)):
                self.assertEqual(active, refresh_general.refresh_general(root))
                desired = json.loads(feed.read_bytes())["desired_generation"]
                next_generation = root / "registry-current" / desired
                self.assertTrue((next_generation / "inventory-ready").is_file())
                self.assertFalse((next_generation / "ready").exists())
                self.assertEqual(1, len(commands))
                self.assertEqual(next_generation, refresh_general.refresh_general(root))

            self.assertEqual(2, len(commands))
            self.assertTrue((next_generation / "ready").is_file())
            self.assertEqual(desired, json.loads(feed.read_bytes())["active"])
            self.assertEqual(inventory(old_archive), (active / "registry.jsonl").read_text())

    def test_discovery_source_order_and_exact_fixture_tombstone(self):
        project = {"uuid": "shared", "name": "Example", "repository": "https://github.com/julia/fixture",
                   "subdir": "tests/Example", "module_oid": "fixture-blob",
                   "forge": {"defaultBranchRef": {"target": {"oid": "fixture-revision"}}}}
        reusable = dict(project, repository="https://github.com/julia/reusable", subdir="examples/Example")
        alternate = dict(project, repository="https://github.com/julia/alternate")
        fixture = {"revision": "fixture-revision", "module_blob": "fixture-blob"}
        exclusions = {("shared", project_location(project), "Example"): fixture}
        claims = [("forge-a", project), ("forge-b", reusable), ("forge-c", alternate)]
        result = resolve_discovery(claims, exclusions)
        self.assertEqual(result, resolve_discovery(reversed(claims), exclusions))
        self.assertEqual(2, result[1])
        self.assertEqual([fixture], result[3])
        self.assertEqual(reusable, resolve_discovery(claims[:2], exclusions)[0])
        self.assertEqual((None, 0, [], [fixture]), resolve_discovery(claims[:1], exclusions))
        # History contributes to the snapshot digest even when all locations are excluded.
        another = dict(fixture, repository=alternate["repository"])
        both = {**exclusions, ("shared", project_location(alternate), "Example"): another}
        for order in (claims, reversed(claims)):
            self.assertEqual([another, fixture], resolve_discovery(order, both)[3])
        root = dict(project, subdir=None, module_oid="root-blob", project_blob="root-project")
        proof = dict(fixture, root={"name": "Example", "module_blob": "root-blob", "project_blob": "root-project"},
                     project_blob="nested-project", test_harness=[{"path": "test/runtests.jl", "blob": "a" * 40}])
        exact = {("shared", project_location(project), "Example"): proof}
        self.assertEqual(1, resolve_discovery([("root", root), ("test", project)], exact)[1])
        for changed in (dict(project, module_oid="changed"), dict(project, project_blob="changed"),
                        dict(project, forge={"defaultBranchRef": {"target": {"oid": "changed"}}})):
            self.assertEqual(2, resolve_discovery([("root", root), ("test", changed)], exact)[1])

        reviewed = dict(fixture, status="new_uuid_scope_review", project_blob="a" * 40)
        exact = {("shared", project_location(project), "Example"): reviewed}
        self.assertEqual(root, resolve_discovery([("root", root), ("test", project)], exact)[0])
        metadata_only = ("metadata", dict(project, module_oid=None))
        self.assertEqual(root, resolve_discovery([metadata_only, ("root", root), ("test", project)], exact)[0])
        self.assertEqual(metadata_only[1], resolve_discovery([metadata_only], exact)[0])
        self.assertEqual(alternate, resolve_discovery([metadata_only, ("alt", alternate), ("test", project)], exact)[0])
        nested = dict(project, project_declarations={"project_blob": "a" * 40})
        self.assertEqual(root, resolve_discovery([("root", root), ("test", nested)], exact)[0])
        for changed in (dict(project, module_oid="changed"), dict(project, project_blob="b" * 40),
                        dict(project, project_declarations={"project_blob": "b" * 40}),
                        dict(project, forge={"defaultBranchRef": {"target": {"oid": "changed"}}})):
            self.assertEqual(2, resolve_discovery([("root", root), ("test", changed)], exact)[1])

    def test_repository_completion_requires_distinct_results_and_stable_counts(self):
        first = {"total_count": 3, "incomplete_results": False, "items": [{"id": 1}, {"id": 2}]}
        self.assertFalse(repository_page_counts([first])[0])
        self.assertFalse(repository_page_counts([dict(first, items=[{"id": 1}] * 3)])[0])
        self.assertTrue(repository_page_counts([dict(first, items=[{"id": i} for i in range(3)])])[0])

    def test_current_source_identity_cannot_supply_a_registry_release(self):
        registration = {"registry": {"uuid": GENERAL, "sha256": "digest"}, "repository": None,
                        "subdir": None, "versions": {"1.0": {"git-tree-sha1": "tree"}}}
        record = {"repository": None, "registrations": [registration]}
        claim = {"registry": GENERAL, "registry_archive_sha256": "digest", "subdir": None,
                 "repository": "https://github.com/example/package", "status": "current_project_uuid_matched"}
        add_recovered_registry_source(record, claim)
        self.assertEqual(claim, record["current_source_identity"])
        self.assertIsNone(record["repository"])
        self.assertNotIn("release_observations", record)
        exact = dict(claim, status="exact_tree_uuid_matched", version="1.0", tree="tree")
        add_recovered_registry_source(record, dict(exact, tree="wrong"))
        self.assertNotIn("release_observations", record)
        add_recovered_registry_source(record, exact)
        self.assertEqual([exact], record["release_observations"])

    def test_stdlib_release_authority_preserves_separate_registry_history(self):
        authorities = stdlib_authorities()
        self.assertEqual(62, len(authorities))
        linear = authorities["37e2e46d-f89d-539d-b4ee-838fcccc9c8e"]
        self.assertEqual("1.13.5", linear["julia_version"])
        self.assertIn("fada3e07c57a2c778c9fc9230d3527467073af8c", linear["source"])
        self.assertIn("#LinearAlgebra.mul!", linear["symbols"]["linearalgebra.mul!"]["source"])
        old = {"repository": "https://example.com/old", "forge": {"description": "Historical"},
               "registrations": [{"name": "LinearAlgebra"}], "readme": {"oid": "old"}, "labels": ["old"]}
        result = apply_stdlib(old, linear, [{"repository": "https://example.com/copy"}])
        self.assertEqual("https://github.com/JuliaLang/LinearAlgebra.jl", result["repository"])
        self.assertEqual("Historical", result["registry_origin"]["forge"]["description"])
        self.assertNotIn("forge", result)
        self.assertNotIn("readme", result)
        self.assertNotIn("labels", result)

    def test_downstream_reference_requires_exact_release_and_dependency(self):
        registration = {"registry": {"uuid": "registry"}, "versions": {"1.0": {"git-tree-sha1": "tree"}}}
        record = {"uuid": "consumer", "registrations": [registration]}
        observation = {"uuid": "consumer", "version": "1.0", "registry": "registry", "tree": "tree",
                       "dependency": {"scope": "deps", "name": "Target", "uuid": "target", "compat": "2"}}
        fields = {"consumer": [dict(observation, project={"deps": {"Target": "target"}, "compat": {"Target": "2"}})]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "refs.jsonl"
            registry = Path(directory) / "registry.jsonl"
            path.write_text(json.dumps(observation) + "\n")
            registry.write_text(json.dumps(record) + "\n")
            self.assertEqual({"target": [observation]}, downstream_references(path, registry, fields))
            fields["consumer"][0]["project"]["deps"]["Target"] = "homonym"
            self.assertEqual({}, downstream_references(path, registry, fields))
            fields["consumer"][0]["project"]["deps"]["Target"] = "target"
            registration["versions"]["1.0"]["yanked"] = True
            registry.write_text(json.dumps(record) + "\n")
            self.assertEqual({}, downstream_references(path, registry, fields))

    def test_re_review_requires_comparable_evidence(self):
        readme = "https://github.com/example/example/blob"
        row = {"labels": [{"source": f"{readme}/old/README.md", "revision": "old-blob"}]}
        self.assertFalse(changed_review(row, {"source": f"{readme}/new/README.md", "text": "same",
                                              "revision": "old-blob"}))
        self.assertTrue(changed_review(row, {"source": f"{readme}/new/README.md", "text": "updated",
                                             "revision": "new-blob"}))
        self.assertFalse(changed_review(row, {"source": f"{readme}/new/lib/README.md", "text": "other",
                                              "revision": "other-blob"}))

    def test_release_readme_cache_requires_a_verified_archive_checksum(self):
        from hashlib import sha256

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "release-trees").mkdir()
            (root / "raw").mkdir()
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
                body = b"# Example\n"
                member = tarfile.TarInfo("README.md")
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
            compressed = buffer.getvalue()
            tree = archive_tree(compressed)
            (root / "release-trees" / f"{tree}.tar.gz").write_bytes(compressed)
            receipt = {"status": "verified_exact_tree", "uuid": "7876af07-990d-54b4-ab0e-23690620f79a",
                       "registry": GENERAL, "tree": tree, "version": "0.5.5", "archive_sha256": "wrong"}
            self.assertEqual("archive_checksum_mismatch", cache_readme(root, receipt))
            receipt["archive_sha256"] = sha256(compressed).hexdigest()
            self.assertEqual("cached", cache_readme(root, receipt))
            self.assertEqual("unchanged", cache_readme(root, receipt))

    def test_pkgeval_refresh_preserves_valid_run_and_reuses_etag(self):
        now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        day = "2026-12-10"
        report = {"run": f"daily-{day}", "date": day, "build": {"repo": "JuliaLang/julia", "sha": "a" * 40},
                  "tests": {"Example": {"status": "test", "version": "0.5.5", "duration": 1.0}}}
        body = json.dumps(report).encode()
        requests = []

        def fake_open(request, timeout):
            requests.append(request)
            if "2026-12-11" in request.full_url:
                raise HTTPError(request.full_url, 403, "", {}, None)
            if request.get_header("If-none-match") == '"cached"':
                raise HTTPError(request.full_url, 304, "", {}, None)
            response = io.BytesIO(body)
            response.status = 200
            response.headers = {"ETag": '"cached"'}
            return response

        with tempfile.TemporaryDirectory() as directory, patch.object(pkgeval_feed, "urlopen", fake_open):
            root = Path(directory)
            pkgeval_feed.refresh(root, now)
            pkgeval_feed.refresh(root, now + timedelta(hours=5))
            raw = root / "raw/pkgeval"
            self.assertEqual(body, (raw / "daily.json").read_bytes())
            self.assertEqual(body, (raw / f"daily-{day}-{sha256(body).hexdigest()}.json").read_bytes())
            self.assertEqual(4, len(requests))
            self.assertEqual(304, json.loads((raw / f"daily-{day}-check.json").read_bytes())["status"])
            self.assertEqual(403, json.loads((raw / "daily-2026-12-11-check.json").read_bytes())["status"])
            with self.assertRaises(ValueError):
                pkgeval_feed.read_report(body, "2026-12-11")
            with self.assertRaises(ValueError):
                pkgeval_feed.read_report(body.replace(b'"duration": 1.0', b'"duration": -1'))

    def test_upstream_test_requires_a_matching_general_release(self):
        registration = {"name": "Example", "registry": {"uuid": "other"},
                        "versions": {"1.0": {"git-tree-sha1": "tree"}}}
        record = {"uuid": "record", "latest_version": "1.0", "registrations": [registration]}
        tests = {"Example": {"status": "test", "version": "1.1"}}
        origin = {"logs": "https://example.test/"}
        add_pkgeval(record, tests, origin)
        self.assertNotIn("pkgeval", record)
        registration["registry"]["uuid"] = GENERAL
        add_pkgeval(record, tests, origin)
        self.assertNotIn("pkgeval", record)
        tests["Example"]["version"] = "1.0"
        add_pkgeval(record, tests, origin)
        self.assertEqual(("tree", "test"), (record["pkgeval"]["tree"], record["pkgeval"]["status"]))
        self.assertNotIn("build", record)
        self.assertEqual("general_registry_name_and_version", record["pkgeval"]["match_basis"])
        older = {**record, "latest_version": "1.1", "release_identity_conflicts": [
            {"registry": GENERAL, "version": "1.0", "tree": "tree", "status": "different_declared_uuid",
             "declared_uuid": "publisher", "project_blob": "blob"}
        ]}
        older.pop("pkgeval")
        add_pkgeval(older, tests, origin)
        self.assertNotIn("pkgeval", older)
        entry, = older["historical_pkgeval"]
        self.assertEqual("publisher", entry["publisher_identity_conflict"]["declared_uuid"])
        older["release_identity_conflicts"][0].pop("project_blob")
        add_pkgeval(older, tests, origin)
        self.assertNotIn("project_blob", older["historical_pkgeval"][0]["publisher_identity_conflict"])
        registration["versions"]["1.0"]["yanked"] = True
        older.pop("historical_pkgeval")
        add_pkgeval(older, tests, origin)
        self.assertNotIn("historical_pkgeval", older)

    def test_discourse_refresh_advances_past_the_first_post_budget(self):
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlsplit
        from discover_links import discourse

        calls = []

        def fetch(url):
            calls.append(url)
            parsed = urlsplit(url)
            if parsed.path.startswith("/c/"):
                page = int(parse_qs(parsed.query)["page"][0])
                return json.dumps({"topic_list": {"more_topics_url": "/next" if page == 0 else None,
                    "topics": [{"id": n} for n in (range(1, 9) if page == 0 else range(9, 11))]}})
            topic = parsed.path.rsplit("/", 1)[-1].removesuffix(".json")
            return json.dumps({"post_stream": {"posts": [{"cooked": f'<a href="https://github.com/Test/Package{topic}.jl">'}]}})

        with tempfile.TemporaryDirectory() as directory, patch("discover_links.fetch", side_effect=fetch):
            cache = Path(directory)
            self.assertEqual(8, len(list(discourse(cache, refresh=True))))
            self.assertEqual(10, len(calls))
            self.assertEqual(10, len(list(discourse(cache, refresh=True))))
            self.assertEqual(12, len(calls))
            self.assertEqual(10, len(list(discourse(cache, refresh=True))))
            self.assertEqual(12, len(calls))

    def test_archive_custody_only_enriches_the_same_verified_publisher_commit(self):
        from compose_catalog import add_publisher_archive_proof

        repo = "https://codeberg.org/owner/Example.jl"
        commit, project_blob, module_blob, tree = [digit * 40 for digit in "abcd"]
        identity = {"uuid": "fixture", "name": "Example", "repository": repo}
        declaration = dict(identity, revision=commit, project_blob=project_blob, module={"blob": module_blob},
                           verification="verified_pinned_forge_blobs")
        current = dict(identity, status="verified", project_declarations=declaration, module_oid=module_blob,
                       forge={"isPrivate": False, "url": repo, "defaultBranchRef": {"target": {"oid": commit}}})
        archived = dict(identity, relationship="same_observed_publisher_head", revision=commit,
                        tree=tree, project_blob=project_blob, module_oid=module_blob)
        checked = dict(current)
        add_publisher_archive_proof(checked, [archived])
        self.assertEqual(tree, checked["tree"])
        self.assertEqual(tree, checked["project_declarations"]["tree"])
        self.assertEqual("verified_archive_pinned_blobs_at_live_publisher_head",
                         checked["project_declarations"]["verification"])
        for field in ("revision", "project_blob", "module_oid", "relationship"):
            with self.subTest(field=field):
                unchanged = dict(current)
                add_publisher_archive_proof(unchanged, [{**archived, field: "different"}])
                self.assertEqual(current, unchanged)

    def test_alternate_forge_readme_coordinates_require_current_package_proof(self):
        from publisher_readme_passages import current_coordinates, line_fragment

        commit, blob, tree = "a" * 40, "b" * 40, "c" * 40
        for host, browse in (("gitlab.com/group", "/-/blob/"), ("codeberg.org", "/src/commit/")):
            with self.subTest(host=host):
                repository = f"https://{host}/owner/Example.jl"
                proof = {"uuid": "fixture", "name": "Example", "repository": repository, "revision": commit,
                         "verification": "verified_archive_pinned_blobs_at_live_publisher_head"}
                readme = {"source": f"{repository}{browse}{commit}/readme.md", "path": "readme.md",
                          "revision": commit, "oid": blob, "tree": tree}
                package = {"status": "verified", "uuid": "fixture", "name": "Example", "repository": repository,
                           "forge": {"isPrivate": False, "url": repository},
                           "readme": readme, "project_declarations": proof}
                self.assertEqual((repository, None, commit, blob, "readme.md"), current_coordinates(package))
                self.assertIsNone(current_coordinates(dict(package, source_authority={"status": "contested"})))
                self.assertIsNone(current_coordinates(dict(package, readme=dict(readme, source=readme["source"] + "?raw=1"))))
                if host == "codeberg.org":
                    self.assertIsNone(current_coordinates(dict(package, project_declarations=dict(proof, revision="d" * 40))))
                    self.assertIsNone(current_coordinates(dict(package, readme=dict(readme, tree=None))))
                    self.assertEqual("#L2-L2", line_fragment(repository, 2, 2))
                else:
                    self.assertEqual("#L2", line_fragment(repository, 2, 2))
                    self.assertEqual("#L2-4", line_fragment(repository, 2, 4))

    def test_label_coverage_distinguishes_the_deployed_fresh_test_from_tuning(self):
        from catalog_summary import label_review_sample

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            baseline = directory / "1392/coverage.json"
            fresh = directory / "1394/coverage.json"
            baseline.parent.mkdir()
            fresh.parent.mkdir()
            counts = {"labeled": 10, "no_public_description": 1, "pending_taxonomy": 1}
            baseline.write_text(json.dumps({**counts, "catalog_sha256": "baseline",
                "pooled_gold": {"uuids": 400, "after": {"precision": 0.84, "recall": 0.90}}}))
            self.assertEqual("tuning_set", label_review_sample(directory)["evaluation"])
            spot = {"seed": 1395, "sampled_uuids": 200, "precision": 0.544, "recall": 0.893, "rule": "1392"}
            fresh.write_text(json.dumps({**counts, "catalog_sha256": "baseline", "deployed_filter": "1392",
                                         "reported_spot_check": spot}))
            result = label_review_sample(directory)
            self.assertEqual(("fresh_test", 200, 0.544), (result["evaluation"], result["sampled_uuids"], result["precision"]))
            strict = {**spot, "precision": 0.813, "recall": 0.790, "rule": "astra-high-or-strongest"}
            pending = {**counts, "catalog_sha256": "strict", "deployed_filter": strict["rule"],
                       "reported_spot_check": strict, "deployment_gate": {"deployed": False}}
            fresh.write_text(json.dumps(pending))
            self.assertEqual("tuning_set", label_review_sample(directory)["evaluation"])
            fresh.write_text(json.dumps({**pending, "deployment_gate": {"deployed": True}}))
            result = label_review_sample(directory)
            self.assertEqual((0.813, 0.790, "strict"), (result["precision"], result["recall"], result["review_export_catalog_sha256"]))
            self.assertNotIn("batches", result)

        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary)
            shards = data / "label-shards"
            (shards / "1392").mkdir(parents=True)
            (shards / "1392/coverage.json").write_text(json.dumps({**counts, "catalog_sha256": "baseline",
                "pooled_gold": {"uuids": 400, "after": {"precision": 0.84, "recall": 0.90}}}))
            labels = data / "labels.jsonl"
            labels.write_text('{"labels": [{"category": "A"}]}\n{"labels": []}\n')
            check = {"precision": 0.781, "recall": 0.658, "precision_ci95": [0.6, 0.9], "recall_ci95": [0.5, 0.8]}
            (data / "label-evidence/1412").mkdir(parents=True)
            (data / "label-evidence/1412/merge.json").write_text(json.dumps(
                {"labeled": 1, "labels_sha256": __import__("hashlib").sha256(labels.read_bytes()).hexdigest(), "spotcheck": check}))
            result = label_review_sample(shards)
            self.assertEqual({"labeled": 1, "no_public_description": 1, "pending_taxonomy": 1}, result["export_counts"])
            batch = result["batches"][0]
            self.assertEqual(("1412", 0.781, 0.658), (batch["batch"], batch["precision"], batch["recall"]))
            labels.write_text("")
            self.assertEqual(10, label_review_sample(shards)["export_counts"]["labeled"])

    def test_description_candidates_require_the_verified_current_release_readme(self):
        from description_candidates import cached_excerpts, current_readme
        from recover_release_trees import git_object

        text = "# Example\n\nProcesses sampled audio streams and converts them between sampling rates.\n"
        tree = "a" * 40
        blob = git_object(b"blob", text.encode()).hex()
        coordinates = {"registry": GENERAL, "version": "1.0.0", "tree": tree}
        readme = dict(coordinates, source_kind="release_tree", path="README.md", oid=blob)
        package = {"name": "Example", "uuid": "fixture", "latest_version": "1.0.0", "readme": readme,
                   "registrations": [{"registry": {"uuid": GENERAL}, "versions": {"1.0.0": {"git-tree-sha1": tree}}}],
                   "release_observations": [dict(coordinates, status="verified_exact_tree")]}
        self.assertEqual(readme, current_readme(package))
        self.assertIsNone(current_readme(dict(package, release_observations=[])))
        self.assertIsNone(current_readme(dict(package, latest_version="2.0.0")))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "raw/release-readmes"
            cache.mkdir(parents=True)
            file = cache / f"fixture-{GENERAL}-{tree}.json"
            file.write_text(json.dumps({"text": text}))
            self.assertEqual([{"lines": [3, 3], "excerpt": text.splitlines()[2]}], cached_excerpts(root, package, readme))
            file.write_text(json.dumps({"text": text + "Different source"}))
            self.assertEqual([], cached_excerpts(root, package, readme))

    def test_publisher_readme_planning_sections_respect_heading_levels_and_fences(self):
        from publisher_readme_passages import planning_lines

        text = "\n".join(("# Package", "Current text", "## Roadmap", "### Tasks", "Future work only",
                          "```julia", "# This code comment cannot close the roadmap", "```",
                          "## Usage", "```julia", "# Todo", "```", "Current example", "## ToDos:", "A planned change"))
        self.assertEqual(set(range(3, 9)) | {14, 15}, planning_lines(text))

    def test_publisher_readme_batches_preserve_order_and_resume_with_unseen_coordinates(self):
        from publisher_readme_passages import refresh_publisher_readmes
        from types import SimpleNamespace

        packages = [{"uuid": uuid} for uuid in ("one", "two", "three")]
        origin, commit, blob = "https://github.com/julia/Example", "a" * 40, "b" * 40
        receipts = {(row["uuid"], origin.casefold(), commit, None): ({}, "receipt-digest") for row in packages}
        coords = origin, None, commit, blob, "README.md"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "maintenance").mkdir()
            catalog = root / "catalog.jsonl"
            catalog.write_text("".join(json.dumps(row) + "\n" for row in packages))
            shard = root / "maintenance/publisher-readme-refresh.jsonl"
            with (patch("publisher_readme_passages.shutil.disk_usage", return_value=SimpleNamespace(free=10**12)),
                  patch("publisher_readme_passages.mirror_receipts", return_value=receipts),
                  patch("publisher_readme_passages.current_coordinates", return_value=coords),
                  patch("publisher_readme_passages.extract", side_effect=lambda _, row, coords, receipt: [row]),
                  patch("publisher_readme_passages.subprocess.check_output", return_value="{}") as importer):
                first = refresh_publisher_readmes(root, catalog, root, limit=2)
                self.assertEqual(list(map(json.loads, shard.read_text().splitlines())), packages[:2])
                self.assertEqual(first["attempts"], 2)
                previous = shard.read_bytes()
                importer.side_effect = subprocess.TimeoutExpired("rails", 90)
                with self.assertRaises(subprocess.TimeoutExpired):
                    refresh_publisher_readmes(root, catalog, root, limit=2)
                self.assertEqual(shard.read_bytes(), previous)
                importer.side_effect = None
                second = refresh_publisher_readmes(root, catalog, root, limit=2)
                self.assertEqual(list(map(json.loads, shard.read_text().splitlines())), packages[2:])
                self.assertEqual(second["attempts"], 1)
                previous = shard.read_bytes()
                self.assertEqual(refresh_publisher_readmes(root, catalog, root)["attempts"], 0)
                self.assertEqual(shard.read_bytes(), previous)

    def test_publisher_readme_opening_prose_keeps_exact_source_lines(self):
        from publisher_readme_passages import readme_units

        purpose = "A proof-of-concept implementation of delimited continuations for Julia."
        text = f"# Example.jl\n\n{purpose}\n\n```julia\napi_key = ENV[\"DEMO\"]\n```\n"
        rows = list(readme_units("Example", "README.md", text))
        self.assertIn(("paragraph", 3, 3, purpose), rows)
        self.assertFalse(any("api_key" in row[3] for row in rows))

    def test_general_registration_requests_require_a_general_pull_request_and_root_origin(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from discover_links import general_registration_requests

        source = "https://github.com/JuliaRegistries/General/pull/42"
        candidate = "https://github.com/example/Demo.jl"
        request = {"pull_request": {"html_url": source}, "html_url": source,
                   "body": f"- Repo: `{candidate}.git`"}
        payload = [request, {**request, "pull_request": None},
                   {**request, "html_url": "https://github.com/example/General/pull/42"},
                   {**request, "body": f"Repo: {candidate}/tree/main"}]
        with TemporaryDirectory() as directory, patch("discover_links.fetch", return_value=json.dumps(payload)) as fetch:
            cache = Path(directory)
            self.assertEqual(list(general_registration_requests(cache, refresh=True)), [(candidate, source)])
            self.assertEqual(list(general_registration_requests(cache, refresh=True)), [(candidate, source)])
            fetch.assert_called_once()
            self.assertIn("labels=new+package", fetch.call_args.args[0])
            self.assertIn("per_page=20", fetch.call_args.args[0])
            self.assertEqual(json.loads((cache / "general-registration-requests.json").read_text()), [[candidate, source]])

    def test_zenodo_refresh_uses_newest_order_and_separate_page_cache(self):
        from urllib.parse import parse_qs, urlsplit
        from discover_links import zenodo

        calls = []

        def fetch(url):
            args = parse_qs(urlsplit(url).query)
            calls.append(args)
            page = int(args.get("page", ["1"])[0])
            return json.dumps({"hits": {"hits": [{"id": page, "metadata": {
                "related_identifiers": [{"identifier": f"https://github.com/Test/Package{page}.jl"}]}}]},
                "links": {"next": f"https://zenodo.org/api/records?sort=newest&page={page + 1}"}})

        with tempfile.TemporaryDirectory() as directory, patch("discover_links.fetch", side_effect=fetch):
            cache = Path(directory)
            historical = cache / "zenodo-julia-1.json"
            historical.write_text("{}")
            self.assertEqual(len(list(zenodo(cache, refresh=True))), 2)
            self.assertEqual([row["sort"] for row in calls], [["newest"], ["newest"]])
            self.assertTrue((cache / "zenodo-julia-newest-1.json").is_file())
            self.assertEqual(historical.read_text(), "{}")

    def test_discourse_archive_resumes_the_bounded_page_and_wraps_at_the_end(self):
        from urllib.error import HTTPError
        from urllib.parse import parse_qs, urlsplit
        from discover_links import discourse_archive

        calls = []

        def fetch(url):
            parsed = urlsplit(url)
            if parsed.path.startswith("/c/"):
                page = int(parse_qs(parsed.query)["page"][0])
                calls.append(("page", page))
                ids = [1, 2, 3, 4, 5, 6, 6] if page == 3 else [7]
                return json.dumps({"topic_list": {"more_topics_url": "/next" if page == 3 else None,
                                                  "topics": [{"id": topic} for topic in ids]}})
            topic = int(parsed.path.rsplit("/", 1)[-1].removesuffix(".json"))
            calls.append(("topic", topic))
            if topic == 2:
                raise HTTPError(url, 410, "gone", {}, None)
            return json.dumps({"post_stream": {"posts": [{"cooked": f'<a href="https://github.com/Test/Package{topic}.jl">'}]}})

        with tempfile.TemporaryDirectory() as directory, patch("discover_links.fetch", side_effect=fetch):
            cache = Path(directory)
            first = {}
            self.assertEqual(len(list(discourse_archive(cache, first))), 3)
            self.assertEqual((first["page"], first["next_page"], first["attempts"], first["deferred_topics"]), (3, 3, 4, 2))
            second = {}
            self.assertEqual(len(list(discourse_archive(cache, second))), 5)
            self.assertEqual((second["next_page"], second["attempts"], second["unavailable_topics"]), (4, 2, 1))
            third = {}
            self.assertEqual(len(list(discourse_archive(cache, third))), 1)
            self.assertEqual((third["next_page"], third["completed_passes"]), (3, 1))
            self.assertEqual(calls, [("page", 3), ("topic", 1), ("topic", 2), ("topic", 3), ("topic", 4),
                                     ("topic", 5), ("topic", 6), ("page", 4), ("topic", 7)])

    def test_runtime_events_keep_exact_receipts_and_exclude_reuse(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        tree = "a" * 40
        receipt = {"uuid": "package", "name": "Example", "registry": GENERAL, "tree": tree, "version": "1.0",
                   "observed_at": "2026-12-11T00:00:00+00:00", "receipt_sha256": "b" * 64,
                   "resolved_manifest_sha256": "c" * 64, "final_manifest_sha256": "c" * 64,
                   "phases": {"install": {"status": "verified"}, "precompile": {"status": "job_quota"}}}
        package = {"uuid": "package", "name": "Example", "registrations": [
            {"registry": {"uuid": GENERAL, "sha256": "old"}, "versions": {"1.0": {"git-tree-sha1": tree}}}],
            "runtime_observations": [receipt, receipt, {**receipt, "tree": "d" * 40},
                                     {**receipt, "runtime_observation": {"sha256": "e" * 64}}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "archive.gz"
            archive.write_bytes(gzip.compress((json.dumps(package) + "\n").encode()))
            before = retain(archive, root)
            package["registrations"][0]["registry"]["sha256"] = "new"
            package["registrations"][0]["versions"]["1.1"] = {"git-tree-sha1": tree}
            archive = root / "next.gz"
            archive.write_bytes(gzip.compress((json.dumps(package) + "\n").encode()))
            after = retain(archive, root, before)
            first, = json.loads((root / "snapshots" / before / "observations.json").read_text())
            events = json.loads((root / "snapshots" / after / "observations.json").read_text())
            self.assertEqual(("precompile", "job_quota", receipt["receipt_sha256"]),
                             (first["phase"], first["status"], first["receipt_sha256"]))
            self.assertEqual([first], [row for row in events if row["kind"] == "runtime_observation"])
            self.assertEqual(1, sum(row["kind"] == "registry_addition" for row in events))
            shard = root / "snapshots" / after / "package-feeds" / "pac.json"
            history = json.loads(shard.read_text())["package"]
            self.assertEqual([], history["releases"])
            self.assertCountEqual(events, history["observations"])
            manifest = json.loads((shard.parent.parent / "manifest.json").read_text())
            self.assertEqual(sha256(shard.read_bytes()).hexdigest(), manifest["package_feeds"]["pac"])

    def test_equal_timestamp_feed_order_survives_replay_and_cutoff(self):
        events = [dict(uuid="package", kind="registry_addition", observed_at="2026-12-10", version=str(i))
                  for i in range(27)]
        events.append(dict(uuid="package", kind="mirror", observed_at="2026-12-10", revision="abc"))
        with tempfile.TemporaryDirectory() as directory:
            first, replay, swapped = [Path(directory) / name for name in ("first", "replay", "swapped")]
            for folder in (first, replay, swapped):
                folder.mkdir()
            expected = retain_package_feeds(first, None, [], events)
            self.assertEqual(expected, retain_package_feeds(replay, first, [], []))
            self.assertEqual(expected, retain_package_feeds(swapped, None, [], events[::-1]))
            feed = json.loads((first / "package-feeds/pac.json").read_text())
            self.assertEqual(26, len(feed["package"]["observations"]))

    def test_changed_feed_replaces_partial_hardlink_without_touching_the_prior_snapshot(self):
        event = {"uuid": "package", "kind": "mirror", "observed_at": "2026-12-10", "revision": "old"}
        later = {**event, "observed_at": "2026-12-11", "revision": "new"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before, partial = root / "before", root / "partial"
            before.mkdir()
            partial.mkdir()
            previous = retain_package_feeds(before, None, [], [event])
            self.assertEqual(previous, retain_package_feeds(partial, before, [], [event]))
            original = before / "package-feeds/pac.json"
            staged = partial / "package-feeds/pac.json"
            self.assertTrue(original.samefile(staged))
            updated = retain_package_feeds(partial, before, [], [later])
            self.assertFalse(original.samefile(staged))
            self.assertEqual(previous["pac"], sha256(original.read_bytes()).hexdigest())
            self.assertEqual([later, event], json.loads(staged.read_text())["package"]["observations"])
            self.assertEqual(updated, retain_package_feeds(partial, before, [], [later]))

    def test_projection_change_replays_without_changing_snapshot(self):
        self.enterContext(patch("catalog_snapshots.STOP_AT", 0))
        stamps = []
        receipts = []

        def stamp(path):
            stamps.append(str(path))
            return str(path)

        def read(path):
            if path.name != "catalog-refresh.json":
                return {}
            fingerprint = sha256(json.dumps(sorted(stamps)).encode()).hexdigest()
            return dict(receipts[-1] if receipts else {}, inputs_sha256=fingerprint, catalog_sha256=pin)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "maintenance").mkdir()
            raw = root / "catalog.jsonl"
            history = root / "maintenance/fixture-tombstones.json"
            history.write_text("{}")
            raw.write_bytes(b'{"uuid":"active"}\n')
            archive = root / "catalog.jsonl.gz"
            refresh_catalog.compress(raw, archive)
            pin = retain(archive, root)
            with (patch.object(refresh_catalog, "file_stamp", side_effect=stamp),
                  patch.object(refresh_catalog, "staged_paths", return_value=[]),
                  patch.object(refresh_catalog, "read_json", side_effect=read),
                  patch.object(refresh_catalog, "atomic_json", side_effect=lambda _, receipt: receipts.append(receipt)),
                  patch.object(refresh_catalog, "import_catalog") as project,
                  patch.object(refresh_catalog, "refresh_readmes") as readmes,
                  patch.object(refresh_catalog, "publish_coverage") as coverage):
                for path, replacement in ((raw, b"{}"), (history, b'{"missing":true}')):
                    saved = path.read_bytes()
                    path.write_bytes(replacement)
                    with self.assertRaisesRegex(ValueError, "Rails input differs"):
                        refresh_catalog.publish(root)
                    project.assert_not_called()
                    coverage.assert_not_called()
                    path.write_bytes(saved)
                    stamps.clear()
                refresh_catalog.publish(root)
                self.assertEqual(root / "catalog.jsonl", project.call_args.args[1])
                self.assertEqual(4, len(project.call_args.args))
                self.assertEqual(pin, receipts[0]["catalog_sha256"])
                self.assertEqual(pin, coverage.call_args.args[-1])
                readmes.assert_not_called()
                stamps.clear()
                refresh_catalog.publish(root)
                project.assert_called_once()
                readmes.assert_called_once()
                self.assertEqual(pin, coverage.call_args.args[-1])

    def test_release_scan_decodes_each_catalog_line_once(self):
        import json
        from catalog_snapshots import dated_releases
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "catalog.gz"
            archive.write_bytes(gzip.compress(b'{"uuid":"a"}\n{"uuid":"b"}\n'))
            with patch("catalog_snapshots.json.loads", wraps=json.loads) as decode:
                self.assertEqual([], list(dated_releases(archive)))
                self.assertEqual(2, decode.call_count)

    def test_snapshot_delta_contains_changed_added_and_deleted_uuids(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        import json
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "original.gz"
            original.write_bytes(gzip.compress(b'{"uuid":"a","value":1}\n{"uuid":"b"}\n'))
            previous = retain(original, root)
            latest = root / "latest.gz"
            latest.write_bytes(gzip.compress(b'{"uuid":"a","value":2}\n{"uuid":"c"}\n'))
            current = retain(latest, root, previous)
            folder = root / "snapshots" / current
            manifest = json.loads((folder / "manifest.json").read_text())
            with gzip.open(folder / "delta.jsonl.gz", "rt") as stream:
                delta = [json.loads(line) for line in stream]
            self.assertEqual(previous, manifest["delta"]["from"])
            self.assertEqual([("changed", "a"), ("added", "c"), ("deleted", "b")],
                             [(row["op"], row["uuid"]) for row in delta])
            self.assertEqual(current, retain(latest, root, previous))

    def test_overlapping_addition_ranges_use_witnessed_presence_runs(self):
        tree = "a" * 40
        event = {"kind": "registry_addition", "uuid": "package", "version": "1.0", "tree": tree,
                 "registry": "authority", "registry_before": "a", "registry_after": "b", "observed_at": "02"}
        lapse = {**event, "registry_before": "d", "registry_after": "e", "observed_at": "05"}
        skip = {**event, "registry_after": "c", "observed_at": "03"}
        skips_lapse = {**event, "registry_after": "e", "observed_at": "06"}
        independent = {**event, "registry": "another"}
        revised = {**event, "tree": "b" * 40}
        with tempfile.TemporaryDirectory() as directory:
            history = []
            for stamp, (revision, present) in enumerate(zip("abcde", (False, True, True, False, True))):
                path = Path(directory) / revision
                registration = {"registry": {"uuid": "authority", "sha256": revision}, "versions": {}}
                rows = [{"uuid": "anchor", "registrations": [registration]}]
                if present:
                    rows.append({"uuid": "package", "registrations": [
                        {**registration, "versions": {"1.0": {"git-tree-sha1": tree}}}]})
                path.write_text("".join(json.dumps(row) + "\n" for row in rows))
                history.append((stamp, path))
            results = list(reconcile_transitions([skip, lapse, event, skips_lapse, independent, revised], history))
        self.assertEqual(4, len(results))
        first = next(row for row in results if row["registry_after"] == "b" and row.get("registry_transitions"))
        second = next(row for row in results if row["registry_before"] == "d")
        self.assertEqual(["b", "c"], [row["registry_after"] for row in first["registry_transitions"]])
        self.assertTrue(first["first_observed_registration"])
        self.assertNotIn("first_observed_registration", second)
        self.assertEqual(["05", "06"], [row["observed_at"] for row in second["registry_transitions"]])
        self.assertIn(independent, results)
        self.assertIn(revised, results)

    def test_skipped_registry_refresh_preserves_distinct_yank_runs(self):
        tree = "a" * 40
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous = None
            for index, (revision, yanked) in enumerate(zip("abcdef", (False, True, True, False, True, True))):
                folder = root / "registry-current" / revision
                folder.mkdir(parents=True)
                release = {"git-tree-sha1": tree, "yanked": yanked}
                registration = {"registry": {"uuid": GENERAL, "sha256": revision}, "versions": {"1.0": release}}
                package = {"uuid": "example", "name": "Example", "registrations": [registration]}
                data = (json.dumps(package) + "\n").encode()
                (folder / "registry.jsonl").write_bytes(data)
                ready = folder / "ready"
                ready.touch()
                os.utime(ready, (100 + index, 100 + index))
                if revision in "acf":
                    source = folder / "catalog.jsonl.gz"
                    source.write_bytes(gzip.compress(data))
                    previous = retain(source, root, previous, folder)
            snapshot = root / "snapshots" / previous
            events = json.loads((snapshot / "observations.json").read_text())
            feed = json.loads((snapshot / "package-feeds" / "exa.json").read_text())
            self.assertEqual(events, feed["example"]["observations"])
            self.assertEqual([("d", "e"), ("a", "b")],
                             [(e["registry_before"], e["registry_after"]) for e in events])
            self.assertTrue(all(e["kind"] == "registry_yank" and "first_observed_registration" not in e
                                for e in events))
            self.assertEqual({"b", "c"}, {r["registry_after"] for r in events[1]["registry_transitions"]})

    def test_registry_transitions_use_retained_states_and_keep_the_observation_date(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree = "a" * 40
            paths = [root / f"{i}.gz" for i in range(2)]
            release = {"git-tree-sha1": tree}
            for path, versions in zip(paths, [{"1.0": release}, {"1.0": dict(release, yanked=True), "1.1": release}]):
                registration = {"registry": {"uuid": GENERAL, "sha256": path.stem}, "versions": versions}
                row = {"name": "Example", "uuid": "example", "registrations": [registration]}
                path.write_bytes(gzip.compress((json.dumps(row) + "\n").encode()))
            events = list(registry_transitions(*paths, "dated"))
            self.assertEqual([("registry_yank", "1.0"), ("registry_addition", "1.1")],
                             [(row["kind"], row["version"]) for row in events])
            self.assertTrue(all(row["observed_at"] == "dated" for row in events))
            self.assertEqual([], list(registry_transitions(paths[1], paths[1], "later")))

    def test_build_receipt_matches_identity_tree_and_resolved_manifest(self):
        job = "Example", "package", "1.0"
        receipt = {"uuid": "package", "name": "Example", "version": "1.0", "julia": "1.13.5"}
        target = {"tree": "a" * 40}
        exact = dict(receipt, source_tree=target["tree"], resolved_version="1.0", manifest_sha256="f" * 64)
        for observed, scope in [(receipt, "version_only"), (exact, "exact_tree_matched"),
                                (dict(exact, source_tree="b" * 40), "tree_conflict"),
                                (dict(exact, resolved_version="1.1"), "incomplete_manifest"),
                                (dict(exact, uuid="different"), "identity_mismatch")]:
            self.assertEqual(scope, receipt_scope(observed, job, "1.13.5", target))

    def test_build_completion_requires_matching_resolver_inputs_or_a_loaded_tree(self):
        job = "Example", "package", "1.0"
        fixture = {"uuid": "fixture", "sha256": "f" * 64}
        production = {"uuid": "production", "sha256": "a" * 64}
        target_tree = "1" * 40
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            path.write_text(json.dumps({"uuid": "package", "registrations": [
                {"registry": fixture, "versions": {"1.0": {"git-tree-sha1": "0" * 40}}},
                {"registry": production, "versions": {"1.0": {"git-tree-sha1": target_tree}}},
            ]}) + "\n")
            targets = build_targets(path, [job], {"fixture"})
            self.assertEqual({"production": production}, registry_snapshot(path, {"fixture"}))
            self.assertEqual(target_tree, targets["package"]["tree"])
        target = targets["package"]
        rejection = {"uuid": "package", "name": "Example", "version": "1.0", "julia": "1.13.5", "target": target,
                     "registry_set_sha256": "current", "failure_phase": "install", "failure_class": "dependency_resolution"}
        self.assertEqual("resolver_rejected", terminal_outcome(rejection, job, "1.13.5", target, "current"))
        self.assertEqual("version_only", receipt_scope(rejection, job, "1.13.5", target))
        self.assertIsNone(terminal_outcome(rejection, job, "1.13.5", target, "changed"))
        self.assertIsNone(terminal_outcome(dict(rejection, failure_class="timeout"), job, "1.13.5", target, "current"))
        success = dict(rejection, load=True, source_tree=target_tree, resolved_version="1.0", manifest_sha256="b" * 64)
        self.assertEqual("exact_tree_matched", terminal_outcome(success, job, "1.13.5", target, "current"))
        self.assertIsNone(terminal_outcome(success, job, "1.13.5", target, "changed"))
        self.assertIsNone(terminal_outcome(dict(success, load=False), job, "1.13.5", target, "current"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package-1.0.json"
            path.write_text(json.dumps(dict(rejection, registry_set_sha256="changed")))
            history = path.parent / "history"
            history.mkdir()
            (history / f"{path.stem}-{'a' * 64}.json").write_text(json.dumps(success))
            receipts = receipt_history(path.parent)
            self.assertEqual("exact_tree_matched", matching_outcome(path, receipts, job, "1.13.5", target, "current"))
            self.assertEqual("resolver_rejected", matching_outcome(path, receipts, job, "1.13.5", target, "changed"))

    def test_catalog_refresh_does_not_dispatch_model_work_or_preview_activation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue = root / "maintenance/1377zzzs/activation-request.json"
            queue.parent.mkdir(parents=True)
            queue.write_text("{}")
            for local in (True, False):
                with (self.subTest(local=local), patch.object(refresh_catalog, "STOP_AT", 0),
                      patch.object(refresh_catalog, "refresh_sources"),
                      patch.object(refresh_catalog, "publish") as publish,
                      patch.object(refresh_catalog.subprocess, "run") as run):
                    refresh_catalog.main(root, local_only=local)
                    self.assertFalse(run.called)
                    publish.assert_called_once_with(root, wait=local)
                    self.assertEqual("{}", queue.read_text())

    def test_publication_lock_is_independent_of_discovery_and_acquisition(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "maintenance"
            state.mkdir()
            with (state / "discovery.lock").open("a") as discovery, \
                    (state / "refresh-acquisition.lock").open("a") as acquisition, \
                    (state / "refresh.lock").open("a") as publication:
                for lock in (discovery, acquisition, publication):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(refresh_catalog, "STOP_AT", 0), \
                        patch.object(refresh_catalog, "refresh_sources") as acquire, \
                        patch.object(refresh_catalog, "read_json", side_effect=ValueError("staged failure")) as read:
                    refresh_catalog.main(root)
                    acquire.assert_not_called()
                    read.assert_not_called()
                    fcntl.flock(publication, fcntl.LOCK_UN)
                    with self.assertRaisesRegex(ValueError, "staged failure"):
                        refresh_catalog.main(root, local_only=True)
                    read.assert_called_once()
                fcntl.flock(publication, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_passage_refresh_reuses_exact_tree_after_registry_admission(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        from passage_pilot import extract
        origin = "https://github.com/owner/NewlyRegistered.jl"
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "maintenance").mkdir()
            key = sha256(origin.encode()).hexdigest() + ".git"
            old = root / "repos-unregistered-shallow" / key
            old.parent.mkdir()
            subprocess.run(["git", "init", "--bare", "-q", old], check=True)
            git = ["git", "-C", old]
            blob = subprocess.check_output(git + ["hash-object", "-w", "--stdin"], text=True,
                                           input="# Newly registered documentation\n").strip()
            tree = subprocess.check_output(git + ["mktree"], text=True,
                                           input=f"100644 blob {blob}\tREADME.md\n").strip()
            package = {"uuid": "target", "name": "NewlyRegistered", "latest_version": "1.0.0",
                       "registrations": [{"registry": {"uuid": GENERAL}, "repository": origin + ".git",
                                          "versions": {"1.0.0": {"git-tree-sha1": tree}}}]}
            catalog = root / "catalog.jsonl"
            catalog.write_text(json.dumps(package) + "\n")
            with patch("passage_pilot.subprocess.check_output", return_value='{"staged": 1}') as importer:
                stats = refresh_passages(root, catalog, root, missing={"target"}, current_only=True)
            self.assertEqual(stats["current_gap_owners_processed"], 1)
            importer.assert_called_once()
            passage = json.loads((root / "maintenance/passage-refresh.jsonl").read_text())
            self.assertEqual((passage["tree"], passage["blob"], passage["registry"]), (tree, blob, GENERAL))
            self.assertIsNone(passage["commit"])
            primary = root / "repos" / key
            primary.parent.mkdir()
            subprocess.run(["git", "init", "--bare", "-q", primary], check=True)
            self.assertEqual(extract(root, package, {})[0], "indexed")
            package["registrations"][0]["versions"]["1.0.0"]["git-tree-sha1"] = "0" * 40
            self.assertEqual(extract(root, package, {}), ("missing_tree_object", []))
            package["registrations"][0]["repository"] = origin + "-unrelated"
            self.assertEqual(extract(root, package, {}), ("no_verified_mirror", []))

    def test_passage_refresh_prioritizes_the_receipt_release_over_the_latest(self):
        self.enterContext(patch("shutil.disk_usage")).return_value.free = 100_000_000_000
        older, latest = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "maintenance").mkdir()
            receipts = root / "release-trees" / "receipts"
            receipts.mkdir(parents=True)
            for tree in (older, latest):
                (receipts.parent / f"{tree}.tar.gz").touch()
            (receipts / "known.json").write_text(json.dumps({
                "uuid": "target", "name": "Target", "registry": GENERAL, "version": "1.0.0", "tree": older,
                "requested_by": "registry_rollover", "status": "verified_exact_tree",
            }))
            catalog = root / "catalog.jsonl"
            catalog.write_text(json.dumps({
                "uuid": "target", "name": "Target", "latest_version": "1.1.0", "registrations": [{
                    "registry": {"uuid": GENERAL}, "repository": "https://github.com/julia/target",
                    "versions": {"1.0.0": {"git-tree-sha1": older}, "1.1.0": {"git-tree-sha1": latest}},
                }],
            }) + "\n")
            with patch("passage_pilot.extract_archive", return_value=("no_passages", [])) as extract:
                refresh_passages(root, catalog, root, limit=1)
            self.assertEqual("1.0.0", extract.call_args.args[1]["latest_version"])
            self.assertIn(f"target:{GENERAL}:1.0.0:{older}:{ARCHIVE_EXTRACTOR_VERSION}",
                          json.loads((root / "maintenance/passage-refresh.json").read_text()))
            shard = root / "maintenance/passage-refresh.jsonl"
            shard.write_bytes(b"previous")
            with (patch("passage_pilot.extract_archive", return_value=("indexed", [{"uuid": "target"}])),
                  patch("passage_pilot.subprocess.check_output", return_value="invalid") as importer):
                with self.assertRaises(json.JSONDecodeError):
                    refresh_passages(root, catalog, root, limit=1)
                self.assertEqual(shard.read_bytes(), b"previous")
                importer.return_value = '{"staged": 1}'
                stats = refresh_passages(root, catalog, root, limit=1)
                self.assertEqual(json.loads(shard.read_bytes()), {"uuid": "target"})
                self.assertEqual(stats["shard_sha256"], importer.call_args.kwargs["env"]["JULIAPACKAGES_PASSAGE_SHA256"])

    def test_disputed_passage_tree_does_not_hide_another_registration_or_version(self):
        from passage_pilot import selected_release
        tree = "a" * 40
        releases = {v: {"git-tree-sha1": tree} for v in ("1", "2")}
        first, second = [{"registry": {"uuid": name}, "versions": releases} for name in ("one", "two")]
        coordinate = dict(registry="one", tree=tree)
        for conflict in ({"release_identity_conflicts": [dict(coordinate, version="2")]},
                         {"readme_source_conflict": {"release_project_conflict": dict(coordinate, release="2")}}):
            package = dict(conflict, latest_version="2", registrations=[first])
            self.assertEqual(("2", None), selected_release(package))
            self.assertEqual(("no_selected_release", []), extract_archive(Path("."), package))
            self.assertEqual(("1", first), selected_release(dict(package, latest_version="1")))
            self.assertEqual(("2", second), selected_release(dict(package, registrations=[first, second])))

    def test_current_passage_gap_uses_only_sealed_matching_census_trees(self):
        from passage_pilot import census_archives
        body = io.BytesIO()
        with tarfile.open(fileobj=body, mode="w") as archive:
            text = b"# Example Package\nExample package documentation with a useful description.\n"
            member = tarfile.TarInfo("README.md")
            member.size = len(text)
            archive.addfile(member, io.BytesIO(text))
        payload = gzip.compress(body.getvalue())
        tree = archive_tree(payload)
        generation = "c" * 64
        package = {"uuid": "target", "name": "Target", "latest_version": "1.0.0", "registrations": [
            {"registry": {"uuid": GENERAL}, "repository": "https://github.com/example/Target.jl",
             "versions": {"1.0.0": {"git-tree-sha1": tree}}}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "maintenance").mkdir()
            catalog = root / "catalog.jsonl"
            catalog.write_text(json.dumps(package) + "\n")
            job = root / "build-census/campaign-1377zzzs" / generation / "attempts/shard-test"
            store = job / "acquired"
            store.mkdir(parents=True)
            source = store / f"{tree}.tar.gz"
            source.write_bytes(payload)
            self.assertFalse(census_archives(root, generation))
            (job / "receipt.json").write_text("{}")
            (store / ("a" * 40 + ".tar.gz")).symlink_to(source)
            self.assertFalse(census_archives(root, "b" * 64))
            self.assertEqual({tree: source}, census_archives(root, generation))
            os.utime(job / "receipt.json", (1, 1))
            for index in range(16):
                newer = job.parent / f"shard-{index}"
                newer.mkdir()
                (newer / "receipt.json").write_text("{}")
            self.assertNotIn(tree, census_archives(root, generation))
            self.assertEqual({tree: source}, census_archives(root, generation, wanted={tree}))
            self.assertEqual({}, census_archives(root, generation, wanted={"a" * 40}))
            self.assertEqual({}, census_archives(root, generation, wanted=set()))
            with patch("passage_pilot.monotonic", side_effect=[0, 16]):
                self.assertEqual({}, census_archives(root, generation, wanted={tree}))
            alias = job.parent.parent.parent / ("d" * 64)
            alias.symlink_to(job.parent.parent)
            self.assertEqual({}, census_archives(root, alias.name, wanted={tree}))
            wrong = json.loads(json.dumps(package))
            wrong["registrations"][0]["versions"]["1.0.0"]["git-tree-sha1"] = "b" * 40
            self.assertEqual(("tree_mismatch", []), extract_archive(root, wrong, fallback=source))
            with (patch("passage_pilot.STOP_AT", 0),
                  patch("passage_pilot.subprocess.check_output", return_value='{"staged": 1}')):
                stats = refresh_passages(root, catalog, root, missing={"target"}, current_only=True,
                                         generation=generation)
            self.assertEqual(1, stats["current_gap_owners_processed"])
            rows = (root / "maintenance/passage-refresh.jsonl").read_text().splitlines()
            self.assertEqual({"exact_local_archive"}, {json.loads(line)["source_scope"] for line in rows})

    def test_bounded_archive_passages_keep_later_source_files_and_documentation(self):
        body = io.BytesIO()
        with tarfile.open(fileobj=body, mode="w") as archive:
            files = {
                "README.md": b"# Bounded search\nFind documentation and source declarations in the same archive.\n",
                "src/a.jl": "".join(f"function early_{n}()\nend\n" for n in range(25)).encode(),
                "src/z.jl": b"function late()\nend\n",
            }
            for path, content in files.items():
                member = tarfile.TarInfo(path)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        payload = gzip.compress(body.getvalue())
        tree = archive_tree(payload)
        package = {"uuid": "target", "name": "Target", "latest_version": "1.0.0", "registrations": [
            {"registry": {"uuid": GENERAL}, "versions": {"1.0.0": {"git-tree-sha1": tree}}}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = root / "release-trees"
            store.mkdir()
            (store / f"{tree}.tar.gz").write_bytes(payload)
            with patch("passage_pilot.monotonic", side_effect=[0, 10]):
                self.assertEqual(("scan_timeout", []), extract_archive(root, package, limit=8))
            status, passages = extract_archive(root, package, limit=8)
        self.assertEqual("indexed", status)
        self.assertEqual(8, len(passages))
        self.assertEqual(set(files), {row["path"] for row in passages})
        self.assertIn("late", {row["symbol"] for row in passages})
        self.assertEqual({(GENERAL, "1.0.0", tree)}, {tuple(row[key] for key in ("registry", "version", "tree"))
                                                    for row in passages})

    def test_reviewed_large_passages_require_both_archive_and_tree_identity(self):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as archive:
            text = b"# Large archive example\n"
            member = tarfile.TarInfo("README.md")
            member.size = len(text)
            archive.addfile(member, io.BytesIO(text))
        payload = gzip.compress(raw.getvalue())
        tree = archive_tree(payload)
        package = {"uuid": "target", "name": "Target", "latest_version": "1.0.0", "registrations": [
            {"registry": {"uuid": GENERAL}, "versions": {"1.0.0": {"git-tree-sha1": tree}}}]}
        proof = dict(uuid="target", registry=GENERAL, version="1.0.0", tree=tree, archive_codec="gzip",
                     status="verified_exact_tree", acquisition="verified_public_archive",
                     custody_bound="reviewed_exact_large_gzip", archive_bytes=len(payload),
                     archive_tar_bytes=len(raw.getvalue()), archive_sha256=sha256(payload).hexdigest(),
                     source=f"https://storage.julialang.net/package/target/{tree}")
        with (tempfile.TemporaryDirectory() as directory, patch("recover_release_trees.COMPRESSED_LIMIT", 1),
              patch("passage_pilot.shutil.disk_usage") as usage):
            root = Path(directory)
            store = root / "release-trees"
            (store / "receipts").mkdir(parents=True)
            receipt = store / "receipts" / f"target-{GENERAL}-{tree}.json"
            receipt.write_text(json.dumps(proof))
            path = store / f"{tree}.tar.gz"
            path.write_bytes(payload)
            usage.return_value.free = 0
            self.assertEqual(("disk_reserve", []), extract_archive(root, package, limit=8))
            usage.return_value.free = 100 * 1024**3
            status, passages = extract_archive(root, package, limit=8)
            self.assertEqual("indexed", status)
            self.assertEqual("verified_public_archive", passages[0]["source_scope"])
            for field, value in (("archive_sha256", "0" * 64), ("archive_tar_bytes", 1), ("archive_bytes", 2)):
                receipt.write_text(json.dumps({**proof, field: value}))
                self.assertEqual(("archive_receipt_mismatch", []), extract_archive(root, package, limit=8))
            changed = gzip.compress(raw.getvalue().replace(b"example", b"altered"))
            path.write_bytes(changed)
            receipt.write_text(json.dumps(dict(proof, archive_bytes=len(changed), archive_sha256=sha256(changed).hexdigest())))
            self.assertEqual(("tree_mismatch", []), extract_archive(root, package, limit=8))

    def test_release_archive_hash_matches_git(self):
        body = io.BytesIO()
        with tarfile.open(fileobj=body, mode="w") as archive:
            file = tarfile.TarInfo("test.txt")
            file.size = 9
            archive.addfile(file, io.BytesIO(b"contents\n"))
        self.assertEqual("226a1b0e22eb6ed311e8cdf5cbb511008c70d896", archive_tree(gzip.compress(body.getvalue())))

        body = io.BytesIO()
        with tarfile.open(fileobj=body, mode="w") as archive:
            archive.addfile(tarfile.TarInfo("../outside"))
        with self.assertRaisesRegex(ValueError, "invalid_path"):
            archive_tree(gzip.compress(body.getvalue()))

    def test_sealed_archive_allows_internal_parent_links_but_rejects_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, destination in (("internal", "../LICENSE"), ("dangling", "../absent.txt"),
                                      ("escape", "../../outside")):
                body = io.BytesIO()
                with tarfile.open(fileobj=body, mode="w") as archive:
                    license_entry = tarfile.TarInfo("LICENSE")
                    license_entry.size = 3
                    archive.addfile(license_entry, io.BytesIO(b"MIT"))
                    link = tarfile.TarInfo("docs/LICENSE")
                    link.type = tarfile.SYMTYPE
                    link.linkname = destination
                    archive.addfile(link)
                archive_path = root / f"{name}.tar.gz"
                binary = gzip.compress(body.getvalue())
                archive_path.write_bytes(binary)
                target = root / name
                args = archive_path, target, sha256(binary).hexdigest(), archive_tree(binary)
                if name == "internal":
                    stage_archive(*args)
                    self.assertEqual("MIT", (target / "docs/LICENSE").read_text())
                elif name == "dangling":
                    # Packages ship broken in-tree links (editor locks, removed fixtures); the tree hash covers them.
                    stage_archive(*args)
                    self.assertEqual("../absent.txt", os.readlink(target / "docs/LICENSE"))
                else:
                    with self.assertRaisesRegex(ValueError, "must stay inside"):
                        stage_archive(*args)

    def test_stage_replay_preserves_verified_archive_bytes_for_other_receipts(self):
        body = io.BytesIO()
        with tarfile.open(fileobj=body, mode="w") as archive:
            file = tarfile.TarInfo("test.txt")
            file.size = 9
            archive.addfile(file, io.BytesIO(b"contents\n"))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "existing.tar.gz"
            staged = Path(directory) / "staged.tar.gz"
            target.write_bytes(gzip.compress(body.getvalue(), mtime=0))
            staged.write_bytes(gzip.compress(body.getvalue(), mtime=1))
            tree = archive_tree(target.read_bytes())
            cached_digest = sha256(target.read_bytes()).hexdigest()
            staged_digest = sha256(staged.read_bytes()).hexdigest()
            self.assertNotEqual(cached_digest, staged_digest)
            receipt = fetch("", tree, target, (staged, staged_digest))
            self.assertEqual(cached_digest, receipt["archive_sha256"])
            self.assertEqual("staged_checksum_mismatch", fetch("", tree, target, (staged, cached_digest))["status"])
            self.assertEqual(cached_digest, sha256(target.read_bytes()).hexdigest())

    def test_staged_mirror_alias_requires_the_verified_registration_origin(self):
        repository = "https://github.com/publisher/Example.jl.git"
        tree = "a" * 40
        registration = {"repository": "git://legacy.invalid/Example", "registry": {"uuid": GENERAL},
                        "versions": {"1.0": {"git-tree-sha1": tree}}}
        package = {"uuid": GENERAL, "name": "Example", "latest_version": "1.0", "registrations": [registration]}
        key = (package["uuid"], GENERAL, "1.0", tree)
        staged = {key: (None, {"acquisition": "verified_bare_mirror", "repository": repository})}
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.jsonl"
            catalog.write_text(json.dumps(package) + "\n")
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual([], list(staged_candidates(catalog, staged, latest_only=True)))
            self.assertIn("active_identity_mismatch", output.getvalue())
            registration["verified_public_origin"] = {"repository": repository.removesuffix(".git")}
            catalog.write_text(json.dumps(package) + "\n")
            selection, = staged_candidates(catalog, staged, latest_only=True)
            self.assertEqual(repository.removesuffix(".git"), selection[2])
            self.assertEqual(registration["repository"], selection[-1]["registered_repository"])

    def test_staged_zstd_keeps_wire_receipt_and_tree_limit(self):
        try:
            from compression import zstd
        except ImportError:
            self.skipTest("Zstandard intake requires Python 3.14 or newer")
        body = io.BytesIO()
        with tarfile.open(fileobj=body, mode="w") as archive:
            entry = tarfile.TarInfo("README.md")
            entry.size = 9
            archive.addfile(entry, io.BytesIO(b"contents\n"))
        raw = body.getvalue()
        packed = zstd.compress(raw)
        digest = sha256(packed).hexdigest()
        tree = archive_tree(gzip.compress(raw))
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory) / "stage.tar.zst"
            target = Path(directory) / "stored.tar.zst"
            stage.write_bytes(packed)
            report = fetch("", tree, target, (stage, digest))
            self.assertEqual(("verified_exact_tree", "zstd", len(raw), digest),
                             tuple(report[key] for key in ("status", "archive_codec", "archive_tar_bytes", "archive_sha256")))
            self.assertEqual(packed, target.read_bytes())
            self.assertEqual(report, fetch("", tree, target, (stage, digest)))
            with patch("recover_release_trees.TREE_LIMIT", len(raw) - 1):
                self.assertEqual("uncompressed_size_limit", fetch("", tree, target, (stage, digest))["status"])
            store = Path(directory)
            admitted = store / f"{tree}.tar.zst"
            with patch("recover_release_trees.COMPRESSED_LIMIT", len(packed) - 1):
                self.assertEqual("compressed_size_limit", fetch("", tree, admitted, (stage, digest),
                                                                 staged_limit=len(packed) - 1)["status"])
                with patch("recover_release_trees.urlopen", return_value=io.BytesIO(packed)):
                    self.assertEqual("compressed_size_limit", fetch("https://example.org/archive", tree, admitted,
                                                                     staged_limit=len(packed))["status"])
                self.assertEqual("staged_checksum_mismatch", fetch("", tree, admitted, (stage, "0" * 64),
                                                                    staged_limit=len(packed))["status"])
                report = fetch("", tree, admitted, (stage, digest), staged_limit=len(packed))
                receipt = dict(report, tree=tree, acquisition="verified_bare_mirror")
                self.assertIsNone(receipt_archive(store, receipt))
                receipt["custody_bound"] = REVIEWED_LOCAL_CUSTODY
                self.assertEqual(packed, receipt_archive(store, receipt))
                self.assertIsNone(receipt_archive(store, dict(receipt, archive_sha256="0" * 64)))
                self.assertIsNone(receipt_archive(store, dict(receipt, acquisition="verified_public_archive")))
                server = dict(receipt, uuid="fixture", acquisition="verified_public_archive",
                              source=f"https://storage.julialang.net/package/fixture/{tree}",
                              custody_bound=REVIEWED_SERVER_CUSTODY)
                self.assertEqual(packed, receipt_archive(store, server))
                self.assertIsNone(receipt_archive(store, dict(server, source="https://example.org/archive")))
                self.assertIsNone(receipt_archive(store, dict(server, archive_bytes=len(packed) + 1)))

    def test_only_stale_boundary_pages_consume_the_refresh_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "page.json"
            path.write_text('{"generation": 1}')
            os.utime(path, (0, 0))
            refresh = BoundaryRefresh(1)
            self.assertEqual({"generation": 1}, refresh.read(path, lambda: self.fail("interior page refreshed")))
            with self.assertRaisesRegex(RuntimeError, "retry"):
                refresh.read(path, lambda: (_ for _ in ()).throw(RuntimeError("retry")), boundary=True)
            self.assertEqual({"generation": 1}, refresh.read(path, lambda: self.fail("budget exceeded"), boundary=True))
            self.assertEqual({"generation": 2}, BoundaryRefresh(1).read(path, lambda: {"generation": 2}, boundary=True))

    def test_reviewed_evidence_requires_the_exact_revision(self):
        record = {"uuid": "uuid", "readme": {"oid": "current", "source": "url"}, "latest_version": "1.0",
                  "registrations": [{"registry": {"uuid": "registry"}, "versions": {"1.0": {"git-tree-sha1": "tree"}}}]}
        add_description(record, {"uuid": [{"revision": "old", "source": "url"}]})
        self.assertNotIn("description_evidence", record)
        add_description(record, {"uuid": [{"revision": "current", "source": "url"}]})
        self.assertIn("description_evidence", record)
        add_example(record, {"uuid": [{"version": "1.0", "registry": "registry", "tree": "different"}]})
        self.assertNotIn("documented_example", record)
        add_example(record, {"uuid": [{"version": "1.0", "registry": "registry", "tree": "tree"}]})
        self.assertIn("documented_example", record)
        historical = record.pop("documented_example")
        rolled = {**record, "latest_version": "2.0"}
        add_example(rolled, {"uuid": [historical]})
        self.assertNotIn("documented_example", rolled)
        self.assertEqual([historical], rolled["historical_documented_examples"])
        record.pop("description_evidence")
        record.pop("readme")
        reviewed_release = {"version": "1.0", "registry": "registry", "tree": "tree"}
        add_description(record, {"uuid": [dict(reviewed_release, tree="different")]})
        self.assertNotIn("description_evidence", record)
        add_description(record, {"uuid": [reviewed_release]})
        self.assertEqual(reviewed_release, record.pop("description_evidence"))
        record["forge"] = {"description": "Upstream description"}
        add_description(record, {"uuid": [reviewed_release]})
        self.assertNotIn("description_evidence", record)

    def test_require_direct_purpose_statement(self):
        readme = {"source": "https://example.com/README", "oid": "example",
                  "text": "# A library for plotting\nA Julia library for numerical integration."}
        labels = declared_labels(readme)
        self.assertEqual(["Numerical integration"], [row["subcategory"] for row in labels])
        self.assertEqual(2, labels[0]["line"])

    def test_public_repositories(self):
        self.assertIsNone(public_url("https://172.29.20.213/project"))
        self.assertIsNone(public_url("https://owner:password@example.org/project"))
        self.assertIsNone(public_url("https://example.org/project?token=example"))
        self.assertEqual("https://gitlab.com/group/name", public_url("https://gitlab.com/group/name"))
        self.assertEqual("julialang/example.jl", github_repo("https://github.com/JuliaLang/Example.jl.git"))

    def test_require_package_local_module_at_project_revision(self):
        registration = {"status": "verified", "candidate": "owner/mono", "subdir": "lib/Demo",
                        "name": "Demo", "project": {"name": "Demo"},
                        "repository": "https://github.com/owner/mono",
                        "forge": {"defaultBranchRef": {"target": {"oid": "tree"}}}}
        source = {"isPrivate": False, "source": {"oid": "module", "text": "module Demo\nend"},
                  "project": {"oid": "project", "text": 'name = "Demo"'},
                  "lowercaseReadme": {"oid": "readme", "text": "Demo package."}}
        with patch("confirm_github.fetch", return_value={"r0": source}) as fetch:
            verify_modules([registration], None)
        self.assertIn("tree:lib/Demo/src/Demo.jl", fetch.call_args.args[0][0])
        self.assertIn("tree:lib/Demo/Project.toml", fetch.call_args.args[0][0])
        self.assertIn("tree:lib/Demo/readme.md", fetch.call_args.args[0][0])
        self.assertEqual("module", registration["module_oid"])
        self.assertEqual({"oid": "readme", "revision": "tree", "status": "observed", "path": "lib/Demo/readme.md",
                          "source": "https://github.com/owner/mono/blob/tree/lib/Demo/readme.md"},
                         readme_reference(registration))

    def test_sourcehut_readme_requires_the_pinned_current_identity(self):
        repository = "https://git.sr.ht/~owner/Example.jl"
        commit, project_blob, module_blob, readme_blob = [digit * 40 for digit in "abcd"]
        identity = {"uuid": "fixture", "name": "Example", "repository": repository, "subdir": None}
        record = dict(identity, module_oid=module_blob, forge={"defaultBranchRef": {"target": {"oid": commit}}},
                      project_declarations=dict(identity, revision=commit, project_blob=project_blob,
                                                 verification="verified_pinned_forge_blobs"))
        readme = dict(identity, module_oid=module_blob, project_blob=project_blob, revision=commit,
                      oid=readme_blob, status="observed", source=f"{repository}/blob/{commit}/README.md")
        self.assertEqual(readme["source"], reviewed_publisher_readme(record, readme)["source"])
        self.assertIsNone(reviewed_publisher_readme(dict(record, project_declarations={}), readme))
        self.assertIsNone(reviewed_publisher_readme(record, dict(readme, source=f"{repository}/blob/HEAD/README.md")))

    def test_reviewed_readme_requires_exact_github_project_scope_and_filename(self):
        revision, project, module, oid = (c * 40 for c in "abcd")
        repository = "https://github.com/owner/mono"
        source = f"{repository}/blob/{revision}/lib/Demo/Readme.md"
        record = dict(name="Demo", repository=repository, subdir="lib/Demo", module_oid=module,
                      project_blob=project, forge={"defaultBranchRef": {"target": {"oid": revision}}})
        proof = dict(name="Demo", repository=repository, subdir="lib/Demo", revision=revision,
                     module_oid=module, project_blob=project, oid=oid, path="lib/Demo/Readme.md",
                     source=source, status="observed")
        self.assertEqual(reviewed_publisher_readme(record, proof)["source"], source)
        self.assertIsNone(reviewed_publisher_readme(record, {**proof, "source": source.replace("Readme.md", "README.md")}))
        self.assertIsNone(reviewed_publisher_readme(record, {**proof, "project_blob": "e" * 40}))

    def test_module_byte_order_mark_preserves_source_identities(self):
        from codecs import BOM_UTF8
        from confirm_project_sources import confirm

        row = dict(uuid="d08950ee-ad6d-11ea-286e-07c2c7531373", name="Rankings",
                   repository="https://example.org/Rankings.jl", module_oid="a" * 40)
        project = f'name = "Rankings"\nuuid = "{row["uuid"]}"\n'.encode()

        def verify(source):
            return confirm(row, "b" * 40, "", "Project.toml", "c" * 40, project,
                           lambda _: (row["module_oid"], BOM_UTF8 + source), "verified_bare_mirror")

        outcome, proof = verify(b"module Rankings\r\nend\r\n")
        self.assertEqual(outcome, "confirmed")
        self.assertEqual(proof["module"]["blob"], row["module_oid"])
        self.assertEqual(proof["sha256"], sha256(project).hexdigest())
        self.assertEqual(verify(b"module Other\nend")[0], "module_declaration_mismatch")
        self.assertEqual(verify(b"# module Rankings")[0], "module_declaration_mismatch")

    def test_project_uuid_case_preserves_the_original_file_digest(self):
        from confirm_project_sources import confirm

        uuid = "19d8228f-71fc-4fca-a505-eca906948e9b"
        row = dict(uuid=uuid, name="Demo", repository="https://example.org/Demo.jl")
        project = b'name = "Demo"\nuuid = "19d8228f-71fc-4fca-a505-eca906948e9B"\n'

        def verify(body):
            return confirm(row, "b" * 40, "", "Project.toml", "c" * 40, body,
                           lambda _: ("a" * 40, b"module Demo\nend"), "verified_bare_mirror")

        outcome, proof = verify(project)
        self.assertEqual(outcome, "confirmed")
        self.assertEqual(proof["uuid"], uuid)
        self.assertEqual(proof["sha256"], sha256(project).hexdigest())
        for changed in (project.replace(b"9B", b"9A"), project.replace(b"Demo", b"demo"),
                        project.replace(b"9B", b"9B "), b'name = "Demo"\nuuid = 123'):
            self.assertEqual(verify(changed), ("project_identity_mismatch", None))

    def test_static_entrypoint_accepts_one_literal_package_root_file(self):
        entry = b'Base.include(@__MODULE__, joinpath(@__DIR__, "..", "main.jl"))\n'
        source = b'module Demo\nend\n'
        for prefix in ("", "packages/Example/"):
            path = prefix + "src/Demo.jl"
            target = prefix + "main.jl"
            files = {target: ("a" * 40, source)}
            self.assertEqual(static_module_target(entry, path, "Demo", files.__getitem__),
                             {"path": target, "blob": "a" * 40, "sha256": sha256(source).hexdigest()})
            for bad in (b"../outside.jl", b"/tmp/file.jl", b"$file.jl", b"dir/main.jl", b"main.jl\x00"):
                self.assertIsNone(static_module_target(entry.replace(b"main.jl", bad), path, "Demo", self.fail))
            for bad in (entry + b'run(cmd)\n', entry * 2, entry.replace(b"@__DIR__", b"pwd()"),
                        entry.replace(b'".."', b'"..", ".."'), entry.replace(b'"main.jl"', b'variable')):
                self.assertIsNone(static_module_target(bad, path, "Demo", self.fail))
            for other in ("Demo.jl", "lib/Demo.jl", "src/Other.jl"):
                self.assertIsNone(static_module_target(entry, prefix + other, "Demo", self.fail))
            for invalid in (b'module Other\nend', b'#=\nmodule Demo\n=#', b'println(1)\nmodule Demo\nend'):
                self.assertIsNone(static_module_target(entry, path, "Demo", lambda _: ("a" * 40, invalid)))

    def test_static_entrypoint_requires_one_local_include_and_leading_module(self):
        shim = b'# Loader shim\nBase.include(@__MODULE__, "julia/Demo.jl")\n'
        path = "lib/demo/src/Demo.jl"
        target = "lib/demo/src/julia/Demo.jl"

        def verify(entry, body):
            return static_module_target(entry, path, "Demo", {target: ("a" * 40, body)}.__getitem__)

        body = b'# License\n"""\nDemo purpose.\n"""\nmodule Demo\nend\n'
        self.assertEqual({"path": target, "blob": "a" * 40, "sha256": sha256(body).hexdigest()}, verify(shim, body))
        from codecs import BOM_UTF8
        signed = BOM_UTF8 + body
        self.assertEqual(sha256(signed).hexdigest(), verify(BOM_UTF8 + shim, signed)["sha256"])
        self.assertIsNone(verify(shim.replace(b"julia/", b"../"), body))
        self.assertIsNone(verify(shim + b"run(thing)\n", body))
        for invalid in (b"# module Demo\n", b"#=\nmodule Demo\n=#\n", b'"""\nmodule Demo\n"""\n',
                        b'"""\nDoc\n"""\nprintln(1)\n"""\nOther\n"""\nmodule Demo\n'):
            self.assertIsNone(verify(shim, invalid))

    def test_confirmed_registry_alias_is_retained_without_retrying_active_uuid(self):
        uuid = "efe96826-6319-11ea-2526-2d08b851a775"
        origin = "j-fu/packagenursery"
        lead = {"uuid": uuid, "status": "manifest_verified_pending_archive_review", "source": "pinned"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "maintenance").mkdir()
            state = root / "maintenance/registry-leads.json"
            state.write_text(json.dumps({"leads": {origin: lead}}))
            empty = root / "reviewed.json"
            empty.write_text("[]")
            with patch("discover_registries.REVIEWED_LEADS", empty), patch("discover_registries.build_opener"):
                with patch("refresh_general.probe_head") as probe:
                    update_registry_leads(root, {"j-fu/packagenursery.jl"}, probe, active_uuids={uuid})
                    probe.assert_not_called()
            result = json.loads(state.read_text())
            self.assertEqual({"uuid": uuid, "status": "active_registry_identity_observed", "source": "pinned"},
                             result["leads"][origin])

    def test_public_publication_links(self):
        self.assertEqual("https://github.com/owner/Demo.jl",
                         forge_url("https://github.com/owner/Demo.jl/tree/v1.0"))
        self.assertIsNone(forge_url("https://other.invalid/owner/Demo.jl"))
        self.assertIsNone(forge_url("https://person@github.com/owner/Demo.jl"))
