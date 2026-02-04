from copy import deepcopy
import gzip
import fcntl
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from binary_artifacts import WRAPPERS, registry_label, source_evidence
from confirm_github import verify_modules
from confirm_project_sources import inspect_local_sources, inspect_workspace
from compose_catalog import (GENERAL, add_description, add_documentation, add_example, add_legacy_binary, add_pkgeval, add_recovered_registry_source, add_release_purpose,
                             apply_stdlib, downstream_references, project_location, resolve_discovery, stdlib_authorities)
from catalog_snapshots import registry_transitions, retain
from census_capsule import normalized_version, reusable_runtime, runtime_identity
from build_census import build_targets, matching_outcome, receipt_history, receipt_scope, registry_snapshot, terminal_outcome
from discover import BoundaryRefresh, github_packages, project_page_observation, repository_page_counts, retry_project_leaves
from discover_links import forge_url
from export_labels import declared_labels
from github_catalog import fetch as github_graphql, github_repo
from label_queue import changed_review
from passage_pilot import ARCHIVE_EXTRACTOR_VERSION, prose_units, refresh_passages, text_units
from check_manual_links import ScopedRedirect, candidates, in_scope, manual_scope
from registry_census import apply_registry_authority, public_url
from recover_release_trees import archive_tree, cache_oversize_app_declarations, cache_readme, cache_release_fields, failures, fetch
from advisory_feed import bounds, refresh as refresh_advisories
from runtime_projection import project
from reviewed_intake import match_license_files
import census_general
import confirm_forges
import refresh_catalog
import refresh_general


class PipelineTest(unittest.TestCase):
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
            with patch.object(confirm_forges, "request_json", side_effect=[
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

    def test_forge_verification_progress_is_independent_and_persists_429(self):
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
                report = confirm_forges.run("gitlab", root, root / "projects", catalog, 8)
                self.assertEqual(1, report["attempted"])
                self.assertEqual(1, report["counts"]["pending"])
                self.assertEqual(1, report["counts"]["http_429"])
                self.assertGreater(report["retry_at"], 0)
                self.assertEqual(0, confirm_forges.run("gitlab", root, root / "projects", catalog, 8)["attempted"])
                self.assertEqual(2, build.call_count)
            blocked.close()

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
        prior_label = {"category": "Developer tools", "subcategory": "Documentation", "source": "existing"}
        new_label = {"category": "Developer tools", "subcategory": "Command-line tools"}
        record = {"latest_version": version, "labels": [prior_label], "review": {"state": "reviewed"},
                  "registrations": [{"registry": {"uuid": GENERAL}, "versions": {version: {"git-tree-sha1": tree}}}]}
        decision = {**receipt, "labels": [prior_label, new_label], "lines": [1, 1]}
        add_release_purpose(record, [{**decision, "tree": "b" * 40}, decision])
        self.assertEqual(["Documentation", "Command-line tools"], [label["subcategory"] for label in record["labels"]])
        self.assertEqual(prior_label, record["labels"][0])
        self.assertEqual(tree, record["labels"][1]["revision"])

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
        for changed in (dict(project, module_oid="changed"), dict(project, project_blob="b" * 40),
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

    def test_runtime_events_keep_exact_receipts_and_exclude_reuse(self):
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

    def test_snapshot_delta_contains_changed_added_and_deleted_uuids(self):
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

    def test_passage_refresh_prioritizes_the_receipt_release_over_the_latest(self):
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
        add_example(record, {"uuid": {"version": "1.0", "registry": "registry", "tree": "different"}})
        self.assertNotIn("documented_example", record)
        add_example(record, {"uuid": {"version": "1.0", "registry": "registry", "tree": "tree"}})
        self.assertIn("documented_example", record)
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
                        "forge": {"defaultBranchRef": {"target": {"oid": "tree"}}}}
        source = {"isPrivate": False, "source": {"oid": "module", "text": "module Demo\nend"},
                  "project": {"oid": "project", "text": 'name = "Demo"'}}
        with patch("confirm_github.fetch", return_value={"r0": source}) as fetch:
            verify_modules([registration])
        self.assertIn("tree:lib/Demo/src/Demo.jl", fetch.call_args.args[0][0])
        self.assertIn("tree:lib/Demo/Project.toml", fetch.call_args.args[0][0])
        self.assertEqual("module", registration["module_oid"])

    def test_public_publication_links(self):
        self.assertEqual("https://github.com/owner/Demo.jl",
                         forge_url("https://github.com/owner/Demo.jl/tree/v1.0"))
        self.assertIsNone(forge_url("https://other.invalid/owner/Demo.jl"))
        self.assertIsNone(forge_url("https://person@github.com/owner/Demo.jl"))
