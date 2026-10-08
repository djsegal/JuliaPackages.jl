import unittest

from release_ci import observation, query, subtree_query


class ReleaseChecksTest(unittest.TestCase):
    def test_publisher_tag_commit_requires_the_exact_registered_subtree(self):
        commit = 'a' * 40
        root_tree = 'b' * 40
        registered_tree = 'c' * 40
        rollup = {'state': 'SUCCESS'}
        row = {'isPrivate': False,
               'commit0': {'oid': commit, 'tree': {'oid': root_tree}, 'committedDate': '2026-04-04T22:15:00Z',
                           'url': 'https://github.com/julia-example/Workspace.jl/commit/' + commit,
                           'statusCheckRollup': rollup},
               'commit1': None, 'commit2': None}
        requests = query(0, 'julia-example/Workspace.jl', '1.2.3', commit)
        self.assertIn(f'commit0:object(expression:"{commit}")', requests)
        self.assertIn('commit1:object(expression:"refs/tags/v1.2.3^{commit}")', requests)
        self.assertIn(f'tree0:object(expression:"{commit}:packages/Example")',
                      subtree_query(0, 'julia-example/Workspace.jl', 'packages/Example', row))
        self.assertEqual(observation(row, registered_tree, {'tree0': {'oid': root_tree}})['status'],
                         'no_matching_version_tag')
        self.assertEqual(observation(row, registered_tree, {'tree0': {'oid': registered_tree}})['rollup'], rollup)
        self.assertEqual(observation({**row, 'isPrivate': True}, registered_tree,
                                     {'tree0': {'oid': registered_tree}})['status'], 'public_repository_unconfirmed')
