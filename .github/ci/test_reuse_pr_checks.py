import unittest
from unittest.mock import patch

import reuse_pr_checks

REPO = "ang-ee/angee-django"
PR_HEAD = "1" * 40
PR_BASE = "2" * 40
PR_MERGE = "3" * 40
BEFORE = "4" * 40
HEAD = "5" * 40
RUN_ID = 123


class ReusePRChecksTest(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "number": 42,
            "merged_at": "2026-11-30T18:35:00Z",
            "merge_commit_sha": HEAD,
            "base": {"ref": "main"},
            "head": {"repo": {"full_name": REPO}, "sha": PR_HEAD},
        }
        self.run = {
            "id": RUN_ID,
            "run_attempt": 2,
            "head_repository": {"full_name": REPO},
            "head_sha": PR_HEAD,
            "event": "pull_request",
            "conclusion": "success",
            "referenced_workflows": [
                {
                    "path": f"{REPO}/.github/workflows/reusable-checks.yml@{PR_MERGE}",
                    "sha": PR_MERGE,
                    "ref": "refs/pull/42/merge",
                }
            ],
        }
        self.jobs = [
            {
                "name": name,
                "conclusion": "success",
                "labels": ["ubuntu-latest"],
                "runner_group_name": "GitHub Actions",
            }
            for name in ("checks / uv", "checks / stack")
        ]
        self.responses = {
            f"commits/{HEAD}/pulls": [self.pr],
            f"actions/workflows/ci.yml/runs?event=pull_request&status=success&head_sha={PR_HEAD}": {
                "workflow_runs": [self.run],
            },
            f"git/commits/{PR_MERGE}": {
                "tree": {"sha": "checked tree"},
                "parents": [{"sha": PR_BASE}, {"sha": PR_HEAD}],
            },
            f"git/commits/{HEAD}": {"tree": {"sha": "checked tree"}},
            f"git/commits/{PR_BASE}": {"tree": {"sha": "base tree"}},
            f"git/commits/{BEFORE}": {"tree": {"sha": "base tree"}},
            f"actions/runs/{RUN_ID}/attempts/2/jobs?per_page=100": {"jobs": self.jobs},
        }
        self.enterContext(patch.object(reuse_pr_checks, "api", side_effect=self.responses.__getitem__))

    def test_reuses_different_commits_with_identical_base_and_head_trees(self):
        self.assertEqual(reuse_pr_checks.verified_run(REPO, BEFORE, HEAD), RUN_ID)

    def test_changed_comparison_base_tree_runs_checks(self):
        self.responses[f"git/commits/{BEFORE}"]["tree"]["sha"] = "changed base"
        self.assertIsNone(reuse_pr_checks.verified_run(REPO, BEFORE, HEAD))

    def test_changed_workflow_or_lock_changes_the_head_tree(self):
        self.responses[f"git/commits/{HEAD}"]["tree"]["sha"] = "changed lock or workflow"
        self.assertIsNone(reuse_pr_checks.verified_run(REPO, BEFORE, HEAD))

    def test_synthetic_checkout_must_come_from_the_associated_pr(self):
        self.run["referenced_workflows"][0]["ref"] = "refs/pull/41/merge"
        self.assertIsNone(reuse_pr_checks.verified_run(REPO, BEFORE, HEAD))

    def test_fork_pr_does_not_supply_push_evidence(self):
        self.pr["head"]["repo"]["full_name"] = "other/angee-django"
        self.assertIsNone(reuse_pr_checks.verified_run(REPO, BEFORE, HEAD))

    def test_different_runner_does_not_supply_push_evidence(self):
        self.jobs[0]["runner_group_name"] = "Self-hosted"
        self.assertIsNone(reuse_pr_checks.verified_run(REPO, BEFORE, HEAD))

    def test_skipped_or_missing_required_job_runs_checks(self):
        for conclusion in ("skipped", "failure"):
            with self.subTest(conclusion=conclusion):
                self.jobs[0]["conclusion"] = conclusion
                self.assertIsNone(reuse_pr_checks.verified_run(REPO, BEFORE, HEAD))
        self.jobs.pop()
        self.assertIsNone(reuse_pr_checks.verified_run(REPO, BEFORE, HEAD))
