from hashlib import sha256
from pathlib import Path
import subprocess
import tempfile
import unittest

from passage_pilot import extract


class PassageTagsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.url = "https://github.com/example/Wrappers.jl"
        self.repo = self.root / "repos" / (sha256(self.url.encode()).hexdigest() + ".git")
        subprocess.run(["git", "init", "-q", "--bare", self.repo], check=True)
        self.git("remote", "add", "origin", self.url + ".git")
        blob = self.git("hash-object", "-w", "--stdin", body="# Public documentation\n")
        self.tree = self.git("mktree", body=f"100644 blob {blob}\tREADME.md\n")
        self.commit = self.git("commit-tree", self.tree, "-m", "release")

    def git(self, *args, body=""):
        return subprocess.check_output(
            ["git", "-C", self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            text=True, input=body).strip()

    def passage(self, name="Sample_jll", version="1.0.0+1", subdir=None):
        registration = {"registry": {"uuid": "registry"}, "repository": self.url, "subdir": subdir,
                        "versions": {version: {"git-tree-sha1": self.tree}}}
        status, rows = extract(self.root, {"uuid": "uuid", "name": name, "latest_version": version,
                                           "registrations": [registration]}, {})
        self.assertEqual(status, "indexed")
        row, = rows
        return row

    def test_jll_build_and_unversioned_build_zero(self):
        self.git("tag", "Sample-v1.0.0+0", self.commit)
        self.assertIsNone(self.passage()["source"])
        self.assertEqual(self.passage(version="1.0.0")["commit"], self.commit)
        self.git("tag", "-a", "Sample-v1.0.0+1", self.commit, "-m", "binary")
        self.assertEqual(self.passage()["source"], f"{self.url}/blob/{self.commit}/README.md#L1-L1")

    def test_package_subdirectory_and_mismatched_root(self):
        root = self.git("mktree", body=f"040000 tree {self.tree}\tlib\n")
        commit = self.git("commit-tree", root, "-m", "monorepo")
        self.git("tag", "Sample/v1.0.0", commit)
        self.assertIsNone(self.passage("Sample", "1.0.0")["commit"])
        self.assertEqual(self.passage("Sample", "1.0.0", "lib")["source"],
                         f"{self.url}/blob/{commit}/lib/README.md#L1-L1")

    def test_conflicting_commits_and_aliases(self):
        self.git("tag", "v1.0.0+1", self.commit)
        self.git("tag", "1.0.0+1", self.commit)
        self.assertEqual(self.passage()["commit"], self.commit)
        other = self.git("commit-tree", self.tree, "-m", "other")
        self.git("tag", "Sample-v1.0.0+1", other)
        self.assertIsNone(self.passage()["source"])

    def test_wrong_origin_and_nested_tag(self):
        self.git("tag", "v1.0.0+1/other", self.commit)
        self.assertIsNone(self.passage()["commit"])
        self.git("tag", "1.0.0+1", self.commit)
        self.git("remote", "set-url", "origin", "https://github.com/other/Wrappers.jl")
        self.assertIsNone(self.passage()["source"])

    def test_nested_package_tag_takes_precedence_over_repository_version(self):
        root = self.git("mktree", body=f"040000 tree {self.tree}\tlib\n")
        package = self.git("commit-tree", root, "-m", "package")
        repo = self.git("commit-tree", root, "-m", "repository")
        self.git("tag", "v1.0.0", repo)
        self.git("tag", "-a", "Sample-v1.0.0", package, "-m", "package release")
        self.assertEqual(self.passage("Sample", "1.0.0", "lib")["source"],
                         f"{self.url}/blob/{package}/lib/README.md#L1-L1")
        self.git("tag", "Sample/v1.0.0", repo)
        self.assertIsNone(self.passage("Sample", "1.0.0", "lib")["source"])
