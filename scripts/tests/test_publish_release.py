"""Exercise publication gates and uncertain-write recovery without remote writes."""
import base64
import copy
import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("publish_release", ROOT / "scripts/publish_release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
SOURCE = "a" * 40
DEV = "b" * 40


def encoded(text):
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


class PublishReleaseTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            "git/ref/heads/main": {"object": {"sha": SOURCE}},
            "actions/runs/42": {"head_sha": SOURCE, "event": "push", "head_branch": "main",
                                "conclusion": "success", "status": "completed",
                                "path": ".github/workflows/ci.yml",
                                "head_repository": {"full_name": release.REPOSITORY},
                                "html_url": "https://github.com/example/actions/runs/42"},
            "actions/runs/42/jobs?filter=latest&per_page=100": {
                "total_count": 3, "jobs": [{"name": name, "conclusion": "success"}
                                           for name in ("lint-and-test", "custody-security")]},
            f"commits/{SOURCE}": {"parents": [{"sha": "c" * 40}, {"sha": DEV}]},
            f"commits/{SOURCE}/pulls?per_page=100": [
                {"merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": SOURCE,
                 "base": {"ref": "main", "repo": {"full_name": release.REPOSITORY}},
                 "head": {"ref": "dev", "sha": DEV, "repo": {"full_name": release.REPOSITORY}},
                 "html_url": "https://github.com/example/pull/1"}],
            f"contents/server/pyproject.toml?ref={SOURCE}": encoded('[project]\nversion="0.3.0"'),
            f"contents/server/src/__init__.py?ref={SOURCE}": encoded('__version__ = "0.3.0"\n'),
            f"contents/release-notes/0.3.0.md?ref={SOURCE}": encoded("Reviewed release notes"),
            "git/ref/tags/v0.3.0": None,
            "releases/tags/v0.3.0": None,
            "releases/latest": None,
        }
        for path in release.MANIFESTS:
            self.data[f"contents/{path}?ref={SOURCE}"] = encoded('{"version":"0.3.0"}')
        self.calls = []
        self.fail_write = False
        self.patcher = patch.object(release, "api", side_effect=self.api)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def api(self, path, payload=None, missing=False):
        self.calls.append((path, payload))
        if payload is not None:
            self.assertEqual(path, "releases")
            if self.fail_write:
                raise RuntimeError("uncertain POST")
            self.assertEqual(payload["target_commitish"], SOURCE)
            self.assertEqual(payload["tag_name"], "v0.3.0")
            self.data["git/ref/tags/v0.3.0"] = {"object": {"type": "commit", "sha": SOURCE}}
            self.data["releases/tags/v0.3.0"] = {"id": 7, "draft": False, "prerelease": False,
                                                "html_url": "https://github.com/example/releases/v0.3.0"}
            return copy.deepcopy(self.data["releases/tags/v0.3.0"])
        if path not in self.data:
            raise AssertionError(f"Unexpected API request: {path}")
        return copy.deepcopy(self.data[path])

    def prepare(self):
        return release.prepare(SOURCE, 42)

    def assert_no_writes(self):
        self.assertTrue(all(payload is None for _, payload in self.calls))

    def test_qualification_is_read_only_and_binds_notes_source_pr_ci(self):
        plan = self.prepare()
        self.assertEqual(plan["tag"], "v0.3.0")
        for text in (SOURCE, "Reviewed release notes", "/pull/1", "/runs/42"):
            self.assertIn(text, plan["body"])
        self.assert_no_writes()

    def test_publishes_once_at_exact_source_and_reads_back_tag_and_release(self):
        result = release.publish(self.prepare())
        self.assertEqual(result["status"], "published")
        self.assertEqual(sum(payload is not None for _, payload in self.calls), 1)
        self.calls.clear()
        self.assertEqual(release.publish(self.prepare())["status"], "already-published")
        self.assert_no_writes()

    def test_failed_write_is_not_retried(self):
        self.fail_write = True
        with self.assertRaisesRegex(RuntimeError, "uncertain POST"):
            release.publish(self.prepare())
        self.assertEqual(sum(payload is not None for _, payload in self.calls), 1)

    def test_main_movement_before_publication_refuses_write(self):
        plan = self.prepare()
        self.data["git/ref/heads/main"]["object"]["sha"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "no longer main"):
            release.publish(plan)
        self.assert_no_writes()

    def test_wrong_ci_identity_or_result_refused(self):
        fields = {"head_sha": DEV, "event": "pull_request", "head_branch": "dev",
                  "conclusion": "failure", "status": "in_progress", "path": "other.yml",
                  "head_repository": {"full_name": "fork/mangrove-agent"}}
        original = copy.deepcopy(self.data["actions/runs/42"])
        for key, value in fields.items():
            with self.subTest(key=key):
                self.data["actions/runs/42"] = {**original, key: value}
                with self.assertRaises(ValueError):
                    self.prepare()
                self.assert_no_writes()

    def test_missing_failed_duplicate_or_skipped_required_job_refused(self):
        jobs = self.data["actions/runs/42/jobs?filter=latest&per_page=100"]
        original = copy.deepcopy(jobs["jobs"])
        for variant in [original[:1], original + original[:1],
                        [{**job, "conclusion": "skipped"} for job in original],
                        [{**job, "conclusion": "failure"} for job in original]]:
            jobs["jobs"] = variant
            with self.assertRaises(ValueError):
                self.prepare()
        self.assert_no_writes()

    def test_direct_push_squash_rebase_or_different_dev_head_refused(self):
        key = f"commits/{SOURCE}"
        for parents in [[{"sha": DEV}], [{"sha": "c" * 40}, {"sha": "e" * 40}]]:
            self.data[key]["parents"] = parents
            with self.assertRaisesRegex(ValueError, "merge commit"):
                self.prepare()
        self.data[key]["parents"] = [{"sha": "c" * 40}, {"sha": DEV}]
        self.data[f"commits/{SOURCE}/pulls?per_page=100"] = []
        with self.assertRaises(ValueError):
            self.prepare()
        self.assert_no_writes()

    def test_unmerged_wrong_base_feature_or_fork_pr_refused(self):
        key = f"commits/{SOURCE}/pulls?per_page=100"
        original = copy.deepcopy(self.data[key][0])
        variants = [dict(original, merged_at=None), dict(original, merge_commit_sha=DEV),
                    dict(original, head={**original["head"], "ref": "feature/example"}),
                    dict(original, head={**original["head"], "repo": {"full_name": "fork/agent"}}),
                    dict(original, base={**original["base"], "ref": "dev"})]
        for pr in variants:
            self.data[key] = [pr]
            with self.assertRaises(ValueError):
                self.prepare()
        self.assert_no_writes()

    def test_version_reuse_at_other_source_refused(self):
        self.data["git/ref/tags/v0.3.0"] = {"object": {"type": "commit", "sha": DEV}}
        with self.assertRaisesRegex(ValueError, "another source"):
            self.prepare()
        self.assert_no_writes()

    def test_annotated_tag_same_source_can_recover_missing_release(self):
        self.data["git/ref/tags/v0.3.0"] = {"object": {"type": "tag", "sha": "f" * 40}}
        self.data[f"git/tags/{'f' * 40}"] = {"object": {"type": "commit", "sha": SOURCE}}
        self.assertEqual(self.prepare()["tag"], "v0.3.0")
        self.assert_no_writes()

    def test_existing_draft_or_prerelease_not_overwritten(self):
        self.data["git/ref/tags/v0.3.0"] = {"object": {"type": "commit", "sha": SOURCE}}
        for draft, prerelease in [(True, False), (False, True)]:
            self.data["releases/tags/v0.3.0"] = {"draft": draft, "prerelease": prerelease}
            with self.assertRaisesRegex(ValueError, "inconsistent"):
                self.prepare()
        self.assert_no_writes()

    def test_downgrade_refused(self):
        self.data["releases/latest"] = {"tag_name": "v0.4.0"}
        with self.assertRaisesRegex(ValueError, "greater"):
            self.prepare()

    def test_candidate_registry_checks_are_read_only_and_reject_used_versions(self):
        with patch.object(release, "read_version", return_value=("0.3.0", "notes")):
            self.assertEqual(release.check_candidate(ROOT)["version"], "0.3.0")
            self.assert_no_writes()
            self.data["git/ref/tags/v0.3.0"] = {"object": {"type": "commit", "sha": DEV}}
            with self.assertRaisesRegex(ValueError, "already published"):
                release.check_candidate(ROOT)
            self.assert_no_writes()

    def test_tag_change_after_qualification_refuses_write(self):
        plan = self.prepare()
        self.data["git/ref/tags/v0.3.0"] = {"object": {"type": "commit", "sha": DEV}}
        with self.assertRaisesRegex(ValueError, "changed after qualification"):
            release.publish(plan)
        self.assert_no_writes()

    def test_version_drift_or_missing_notes_refused(self):
        key = f"contents/.claude-plugin/plugin.json?ref={SOURCE}"
        original = self.data[key]
        self.data[key] = encoded('{"version":"0.2.0"}')
        with self.assertRaisesRegex(ValueError, "Version differs"):
            self.prepare()
        self.data[key] = original
        self.data[f"contents/release-notes/0.3.0.md?ref={SOURCE}"] = encoded(" ")
        with self.assertRaisesRegex(ValueError, "notes"):
            self.prepare()
        self.assert_no_writes()

    def test_publish_cli_requires_native_main_event(self):
        for name, value in [("GITHUB_EVENT_NAME", "workflow_dispatch"),
                            ("GITHUB_REF", "refs/heads/dev"),
                            ("GITHUB_REPOSITORY", "fork/agent")]:
            env = {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_REF": "refs/heads/main",
                   "GITHUB_REPOSITORY": release.REPOSITORY, name: value}
            with patch.dict(os.environ, env), patch("sys.argv", ["release", "--publish"]):
                with self.assertRaisesRegex(ValueError, "native main"):
                    release.main()
        self.assert_no_writes()

    def test_workflow_uses_only_trusted_controller_and_main_ci(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/publish-release.yml").read_text())
        self.assertEqual(workflow[True], {"workflow_run": {
            "workflows": ["CI"], "branches": ["main"], "types": ["completed"]}})
        job = workflow["jobs"]["publish"]
        self.assertIn("workflow_run.event == 'push'", job["if"])
        self.assertEqual(job["permissions"], {"contents": "write", "actions": "read", "pull-requests": "read"})
        self.assertEqual(job["steps"][0]["with"]["ref"], "${{ github.sha }}")
        self.assertFalse(job["steps"][0]["with"]["persist-credentials"])
        self.assertFalse(workflow["concurrency"]["cancel-in-progress"])


if __name__ == "__main__":
    unittest.main()
