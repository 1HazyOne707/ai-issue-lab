import unittest

from scripts.repair_discovery import discover_repair_candidate, freeze_diagnosis


class RepairDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.failed = {
            "workflow_id": 4, "head_branch": "feature", "head_sha": "bad",
            "created_at": "2026-12-11T00:00:00Z",
        }
        self.later = [{
            "id": 12, "workflow_id": 4, "head_branch": "feature",
            "head_sha": "good", "created_at": "2026-12-12T00:00:00Z",
            "conclusion": "success",
        }]

    def test_freeze_is_independent_of_mutation_and_stable_digest(self):
        original = {"candidates": [{"sha": "one", "changed_files": ["a.py"]}]}
        frozen = freeze_diagnosis(original, failed_sha="bad", frozen_at="now")
        original["candidates"][0]["changed_files"].append("b.py")
        self.assertEqual(frozen["candidates"][0]["changed_files"], ["a.py"])
        self.assertEqual(frozen["sha256"], freeze_diagnosis(
            {"candidates": [{"sha": "one", "changed_files": ["a.py"]}]},
            failed_sha="bad", frozen_at="later",
        )["sha256"])

    def test_discovery_does_not_claim_causality(self):
        result = discover_repair_candidate(self.failed, self.later, {
            "base_sha": "bad", "head_sha": "good", "files_status": "complete",
            "files": [{"filename": "a.py"}],
        })
        self.assertEqual(result["status"], "candidate_only")
        self.assertFalse(result["causal_repair_verified"])
        self.assertFalse(result["repaired_tests_passed"])

    def test_cross_branch_success_is_not_a_repair(self):
        self.later[0]["head_branch"] = "other"
        self.assertEqual(discover_repair_candidate(self.failed, self.later, None)["status"], "not_found")

    def test_missing_diff_does_not_make_a_verified_repair(self):
        self.assertEqual(discover_repair_candidate(self.failed, self.later, None)["status"], "comparison_unavailable")


if __name__ == "__main__":
    unittest.main()
