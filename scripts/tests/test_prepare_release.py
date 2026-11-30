"""Exercise the actual release action offline, with no GitHub mutations."""
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
REPO = 'MangroveTechnologies/mangrove-agent'


class PrepareReleaseTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load((ROOT / '.github/workflows/prepare-release.yml').read_text())
        command = self.workflow['jobs']['prepare-release']['steps'][0]['run']
        source = command.split("python3 - <<'PYTHON'\n", 1)[1].rsplit('\nPYTHON', 1)[0]
        self.namespace = {'__name__': 'test_release_action'}
        exec(compile(source, 'prepare-release.yml', 'exec'), self.namespace)
        self.api = Mock()
        self.namespace['api'] = self.api
        self.environment = patch.dict(os.environ, {
            'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REF': 'refs/heads/main',
            'GITHUB_REPOSITORY': REPO,
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def prepare(self):
        return self.namespace['prepare']()

    def test_creates_only_dev_to_main_pr(self):
        self.api.side_effect = [[], {'ahead_by': 2, 'behind_by': 0, 'files': [{}]},
                                {'html_url': 'https://github.com/example/pull/1'}]
        self.assertIn('created', self.prepare())
        path, payload = self.api.call_args.args
        self.assertEqual(path, 'pulls')
        self.assertEqual(payload['head'], 'dev')
        self.assertEqual(payload['base'], 'main')
        self.assertIn('Approve workflows to run', payload['body'])
        self.assertEqual(self.api.call_count, 3)

    def test_reuses_existing_pr_without_editing_review_evidence(self):
        self.api.return_value = [{'head': {'ref': 'dev', 'repo': {'full_name': REPO}},
                                  'base': {'ref': 'main'}, 'html_url': 'existing-url'}]
        self.assertIn('existing-url', self.prepare())
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(len(self.api.call_args.args), 1)

    def test_no_changes_does_not_create_pr(self):
        for ahead, files in [(0, []), (2, [])]:
            with self.subTest(ahead=ahead):
                self.api.reset_mock()
                self.api.side_effect = [[], {'ahead_by': ahead, 'behind_by': 0, 'files': files}]
                self.assertIn('No changes', self.prepare())
                self.assertEqual(self.api.call_count, 2)

    def test_stale_dev_requires_sync(self):
        self.api.side_effect = [[], {'ahead_by': 3, 'behind_by': 1, 'files': [{}]}]
        with self.assertRaisesRegex(ValueError, 'Sync main into dev'):
            self.prepare()
        self.assertEqual(self.api.call_count, 2)

    def test_wrong_branch_event_or_fork_cannot_write(self):
        for key, value in [('GITHUB_REF', 'refs/heads/dev'),
                           ('GITHUB_EVENT_NAME', 'pull_request'),
                           ('GITHUB_REPOSITORY', 'someone/mangrove-agent')]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                with self.assertRaises(ValueError):
                    self.prepare()
                self.api.assert_not_called()

    def test_api_failure_does_not_retry_or_create(self):
        self.api.side_effect = RuntimeError('API unavailable')
        with self.assertRaises(RuntimeError):
            self.prepare()
        self.assertEqual(self.api.call_count, 1)

    def test_workflow_has_minimal_permissions_and_no_candidate_checkout(self):
        self.assertEqual(self.workflow[True], {'workflow_dispatch': None})
        self.assertEqual(self.workflow['permissions'], {'contents': 'read', 'pull-requests': 'write'})
        self.assertFalse(self.workflow['concurrency']['cancel-in-progress'])
        steps = self.workflow['jobs']['prepare-release']['steps']
        self.assertEqual(len(steps), 1)
        self.assertNotIn('uses', steps[0])


if __name__ == '__main__':
    unittest.main()
