import unittest

from scripts.repair_discovery import discover_merged_pr_repair


class MergedPRRepairTests(unittest.TestCase):
    def setUp(self):
        self.prs = [{"number": 56, "merged_at": "2026-12-14T00:00:00Z",
                     "html_url": "https://example.test/pull/56"}]
        self.commits = {56: [{"sha": "first"}, {"sha": "failed"}, {"sha": "regex-fix"}, {"sha": "test-fix"}]}
        self.comparison = {56: {"base_sha": "failed", "head_sha": "test-fix",
                                "behind_by": 0, "status": "ahead",
                                "files": [{"filename": "scripts/build_triage.py"},
                                          {"filename": "tests/test_build_triage.py"}]}}

    def test_discovers_descendant_but_does_not_certify(self):
        result = discover_merged_pr_repair("failed", self.prs, self.commits, self.comparison)
        self.assertEqual(result["source"], "merged_pr_ancestry")
        self.assertEqual(result["pr_number"], 56)
        self.assertEqual(result["candidate_sha"], "test-fix")
        self.assertFalse(result["causal_repair_verified"])

    def test_diverged_diff_is_not_accepted(self):
        self.comparison[56]["behind_by"] = 2
        self.assertEqual(discover_merged_pr_repair(
            "failed", self.prs, self.commits, self.comparison)["status"], "not_found")

    def test_pr_not_merged_is_rejected(self):
        self.prs[0]["merged_at"] = None
        self.assertEqual(discover_merged_pr_repair(
            "failed", self.prs, self.commits, self.comparison)["status"], "not_found")

    def test_failed_sha_must_precede_repair(self):
        self.commits[56] = [{"sha": "first"}, {"sha": "test-fix"}, {"sha": "failed"}]
        self.assertEqual(discover_merged_pr_repair(
            "failed", self.prs, self.commits, self.comparison)["status"], "not_found")


if __name__ == "__main__":
    unittest.main()
