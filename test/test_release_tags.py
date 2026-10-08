import os
from hashlib import sha256
from pathlib import Path
import subprocess
import tempfile
import unittest

from release_tags import accepted, candidates, verify


class ReleaseTagTest(unittest.TestCase):
    def test_exact_annotated_tag_uses_the_registered_monorepo_tree(self):
        repository = 'https://github.com/julia-example/Workspace.jl'
        uuid = '7876af07-990d-54b4-ab0e-23690620f79a'
        registry = '23338594-aafe-5451-b93e-139f81909106'
        env = dict(os.environ, GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                   GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid',
                   GIT_COMMITTER_DATE='2026-04-04T22:15:00Z', GIT_AUTHOR_DATE='2026-04-04T19:00:00Z')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            working = root / 'workspace'
            working.mkdir()

            def git(*args):
                return subprocess.check_output(['git', *args], cwd=working, env=env, text=True, stderr=subprocess.DEVNULL).strip()

            git('init', '-q')
            (working / 'packages/Example').mkdir(parents=True)
            (working / 'packages/Example/Project.toml').write_text(f'name = "Example"\nuuid = "{uuid}"\nversion = "1.2.3"\n')
            git('add', 'packages/Example/Project.toml')
            git('commit', '-qm', 'Fixture release')
            git('tag', 'v1.2.3')
            git('tag', '-a', 'Example-v1.2.3', '-m', 'Fixture annotation')
            commit = git('rev-parse', 'HEAD')
            tree = git('rev-parse', 'HEAD:packages/Example')
            root_tree = git('rev-parse', 'HEAD^{tree}')
            mirror = root / 'repos' / f'{sha256(repository.encode()).hexdigest()}.git'
            mirror.parent.mkdir()
            git('clone', '--bare', '--quiet', str(working), str(mirror))
            git('--git-dir', str(mirror), 'remote', 'set-url', 'origin', repository)
            registration = {'registry': {'uuid': registry}, 'repository': repository, 'subdir': 'packages/Example',
                            'versions': {'1.2.3': {'git-tree-sha1': tree}}}
            package = {'uuid': uuid, 'name': 'Example', 'latest_version': '1.2.3', 'registrations': [registration]}
            scope, = candidates(package)
            evidence = verify(root, scope)
            self.assertEqual((evidence['tag'], evidence['commit'], evidence['tagged_at']),
                             ('Example-v1.2.3', commit, '2026-04-04T22:15:00+00:00'))
            self.assertEqual(accepted(package, evidence), evidence)
            self.assertIsNone(accepted({**package, 'release_identity_conflicts': [scope]}, evidence))
            self.assertIsNone(accepted({**package, 'latest_version': '1.2.4'}, evidence))
            self.assertIsNone(verify(root, {**scope, 'tree': root_tree}))
            self.assertEqual(candidates({**package, 'registrations': [registration, {**registration, 'subdir': 'other'}]}), [])
            git('--git-dir', str(mirror), 'tag', '-d', 'Example-v1.2.3')
            self.assertIsNone(verify(root, scope))
