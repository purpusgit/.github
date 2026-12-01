#!/usr/bin/env python3
"""Tests for secrets_isolation_lint.py (SECRETS-ISOLATION-1). Run: python3 scripts/test_secrets_isolation_lint.py"""
import os, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import secrets_isolation_lint as L


def scan(text, extra=frozenset()):
    return L.scan_workflow('r', '.github/workflows/w.yml', text, set(extra))


class T(unittest.TestCase):
    def test_prod_secret_on_shared_runner_is_found(self):
        f = scan('jobs:\n  rel:\n    runs-on: orbit-ci\n    steps:\n      - run: x\n        env:\n          K: ${{ secrets.PLAYSTORE_KEY }}\n')
        self.assertEqual([(x['job'], x['placement'], x['secrets']) for x in f], [('rel', 'shared', 'PLAYSTORE_KEY')])

    def test_hosted_and_trusted_pass(self):
        for ro in ('ubuntu-latest', '[orbit-ci-release]', '[self-hosted, orbit-ci-release]'):
            self.assertEqual(scan(f'jobs:\n  rel:\n    runs-on: {ro}\n    env:\n      K: ${{{{ secrets.ASC_PRIVATE_KEY }}}}\n'), [], ro)

    def test_self_hosted_plus_ubuntu_label_is_shared(self):
        f = scan('jobs:\n  j:\n    runs-on: [self-hosted, ubuntu-22.04]\n    env: {K: "${{ secrets.DOPPLER_TOKEN_FLUTTER_PRD }}"}\n')
        self.assertEqual(f[0]['placement'], 'shared')

    def test_non_prod_secret_ignored(self):
        self.assertEqual(scan('jobs:\n  j:\n    runs-on: orbit-ci\n    env: {K: "${{ secrets.DOPPLER_TOKEN_SBX }}"}\n'), [])

    def test_patterns(self):
        for n in ('DOPPLER_TOKEN_PRD', 'DOPPLER_TOKEN_PRD_GHCR_MIRROR', 'PROD_DB_URL', 'ORBIT_BOT_PRIVATE_KEY', 'ASC_KEY_ID', 'X_PROD'):
            self.assertTrue(L.is_prod(n, set()), n)
        for n in ('PRODUCT_KEY', 'SPRDX', 'ORBIT_BOT_APP_ID', 'DOPPLER_TOKEN_QA'):
            self.assertFalse(L.is_prod(n, set()), n)
        self.assertTrue(L.is_prod('MY_SPECIAL', {'MY_SPECIAL'}))

    def test_bracket_form_and_workflow_env(self):
        f = scan("env:\n  K: ${{ secrets['ORBIT_BOT_PRIVATE_KEY'] }}\njobs:\n  a:\n    runs-on: orbit-ci-light\n    steps: [{run: x}]\n")
        self.assertEqual(f[0]['secrets'], 'ORBIT_BOT_PRIVATE_KEY')

    def test_expression_runs_on_is_unknown(self):
        f = scan('jobs:\n  j:\n    runs-on: ${{ inputs.runner }}\n    env: {K: "${{ secrets.PLAYSTORE_KEY }}"}\n')
        self.assertEqual(f[0]['placement'], 'unknown')

    def test_group_form_is_shared(self):
        f = scan('jobs:\n  j:\n    runs-on: {group: orbit-ci, labels: [orbit-ci-heavy]}\n    env: {K: "${{ secrets.PLAYSTORE_KEY }}"}\n')
        self.assertEqual((f[0]['placement'], f[0]['labels']), ('shared', 'group:orbit-ci,orbit-ci-heavy'))

    def test_reusable_inherit_and_named(self):
        f = scan('jobs:\n  a:\n    uses: o/r/.github/workflows/x.yml@main\n    secrets: inherit\n'
                 '  b:\n    uses: o/r/.github/workflows/y.yml@main\n    secrets: {K: "${{ secrets.PLAYSTORE_KEY }}"}\n'
                 '  c:\n    uses: o/r/.github/workflows/z.yml@main\n    secrets: {K: "${{ secrets.SBX }}"}\n')
        self.assertEqual([(x['job'], x['placement'], x['secrets']) for x in f],
                         [('a', 'reusable', '(inherit)'), ('b', 'reusable', 'PLAYSTORE_KEY')])

    def test_inherit_is_a_note_and_does_not_enforce(self):
        with tempfile.TemporaryDirectory() as d:
            w = os.path.join(d, 'repo', '.github', 'workflows'); os.makedirs(w)
            with open(os.path.join(w, 'a.yml'), 'w') as fh:
                fh.write('jobs:\n  a:\n    uses: o/r/.github/workflows/x.yml@main\n    secrets: inherit\n')
            self.assertEqual(L.main([os.path.join(d, 'repo'), '--enforce', '--extra', '/nonexistent']), 0)

    def test_yaml_error_reported_not_crashed(self):
        self.assertIn('YAML error', scan('jobs: [unclosed\n')[0]['why'])

    def test_dir_scan_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as d:
            w = os.path.join(d, 'repo', '.github', 'workflows'); os.makedirs(w)
            with open(os.path.join(w, 'rel.yml'), 'w') as fh:
                fh.write('jobs:\n  rel:\n    runs-on: orbit-ci\n    env: {K: "${{ secrets.PLAYSTORE_KEY }}"}\n')
            root = os.path.join(d, 'repo')
            self.assertEqual(L.main([root, '--format', 'tsv', '--extra', '/nonexistent']), 0)
            self.assertEqual(L.main([root, '--enforce', '--extra', '/nonexistent']), 1)

    def test_output_never_contains_values(self):
        out = L.render(scan('jobs:\n  j:\n    runs-on: orbit-ci\n    env: {K: "${{ secrets.PLAYSTORE_KEY }}", V: "hunter2"}\n'), 'md')
        self.assertNotIn('hunter2', out)


if __name__ == '__main__':
    unittest.main()
