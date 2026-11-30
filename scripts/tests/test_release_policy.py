"""Exercise the real workflow gate with GitHub-shaped events, entirely offline."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
REPO = 'MangroveTechnologies/mangrove-agent'


class ReleasePolicyTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())
        self.command = self.workflow['jobs']['source-branch']['steps'][0]['run']

    def check_event(self, event, allowed, event_name='pull_request'):
        with tempfile.TemporaryDirectory() as directory:
            event_path = Path(directory) / 'event.json'
            event_path.write_text(json.dumps(event))
            result = subprocess.run(
                ['bash', '-eu', '-c', self.command], cwd=directory,
                env={**os.environ, 'GITHUB_EVENT_NAME': event_name,
                     'GITHUB_EVENT_PATH': str(event_path), 'GITHUB_REPOSITORY': REPO},
                capture_output=True, text=True,
            )
        self.assertEqual(result.returncode == 0, allowed, result.stdout + result.stderr)

    @staticmethod
    def event(base='main', head='dev', repo=REPO, repo_id=1):
        return {'pull_request': {
            'base': {'ref': base, 'repo': {'full_name': REPO, 'id': 1}},
            'head': {'ref': head, 'repo': {'full_name': repo, 'id': repo_id}},
        }}

    def test_release_from_own_dev(self):
        self.check_event(self.event(), True)

    def test_feature_and_fork_contributions_to_dev(self):
        for repo, repo_id in [(REPO, 1), ('contributor/mangrove-agent', 2)]:
            with self.subTest(repo=repo):
                self.check_event(self.event('dev', 'feature/example', repo, repo_id), True)

    def test_main_can_be_synchronized_back_to_dev(self):
        self.check_event(self.event('dev', 'main'), True)

    def test_retargeting_feature_pr_reruns_gate_and_rejects_main(self):
        trigger = self.workflow[True]['pull_request']
        activities = trigger.get('types', ['opened', 'synchronize', 'reopened'])
        self.assertIn('edited', activities, 'Changing the PR base must rerun CI.')
        for activity in ['opened', 'synchronize', 'reopened']:
            self.assertIn(activity, activities, 'Keep the existing PR triggers.')

        event = self.event('dev', 'feat/example')
        event['action'] = 'opened'
        self.check_event(event, True)
        event['action'] = 'edited'
        event['changes'] = {'base': {'ref': {'from': 'dev'}}}
        event['pull_request']['base']['ref'] = 'main'
        self.assertIn('main', trigger['branches'])
        self.check_event(event, False)

    def test_fork_named_dev_cannot_release(self):
        self.check_event(self.event(repo='contributor/mangrove-agent', repo_id=2), False)

    def test_repository_identity_must_match(self):
        self.check_event(self.event(repo_id=2), False)

    def test_feature_and_hotfix_cannot_skip_dev(self):
        for branch in ['feat/new-tool', 'hotfix/emergency', 'main', 'dev; exit 0']:
            with self.subTest(branch=branch):
                self.check_event(self.event(head=branch), False)

    def test_invalid_metadata_fails_closed(self):
        for event in [{}, None, {'pull_request': None}, self.event(base='other')]:
            with self.subTest(event=event):
                self.check_event(event, False)
        event = self.event()
        event['pull_request']['head']['repo'] = None
        self.check_event(event, False)
        event = self.event()
        event['pull_request']['base']['repo']['full_name'] = 'other/repo'
        self.check_event(event, False)

    def test_non_pr_event_fails_closed(self):
        self.check_event(self.event(), False, 'push')

    def test_both_branches_run_existing_checks(self):
        # PyYAML's YAML 1.1 loader parses the key `on` as True.
        triggers = self.workflow[True]
        for trigger in ['push', 'pull_request']:
            self.assertEqual(set(triggers[trigger]['branches']), {'dev', 'main'})
        self.assertNotIn('pull_request_target', triggers)
        self.assertEqual(self.workflow['permissions'], {'contents': 'read'})
        for job in ['custody-security', 'lint-and-test']:
            self.assertNotIn('if', self.workflow['jobs'][job])

    def test_protection_requires_ci_and_review_without_admin_bypass(self):
        for branch in ['dev', 'main']:
            policy = json.loads((ROOT / f'.github/branch-protection/{branch}.json').read_text())
            self.assertTrue(policy['enforce_admins'])
            self.assertFalse(policy['allow_force_pushes'])
            self.assertFalse(policy['allow_deletions'])
            checks = policy['required_status_checks']
            self.assertTrue(checks['strict'])
            self.assertEqual({c['context'] for c in checks['checks']},
                             {'custody-security', 'lint-and-test', 'Enforce Source Branch'})
            reviews = policy['required_pull_request_reviews']
            self.assertEqual(reviews['required_approving_review_count'], 1)
            self.assertTrue(reviews['dismiss_stale_reviews'])
            self.assertTrue(reviews['require_code_owner_reviews'])


if __name__ == '__main__':
    unittest.main()
