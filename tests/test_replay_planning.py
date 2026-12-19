import unittest
from scripts.replay_planning import plan_replay


class ReplayPlanningTests(unittest.TestCase):
    def setUp(self):
        self.failed = "a" * 40
        self.repaired = "b" * 40
        self.incident = {"frozen_diagnosis": {"sha256": "sealed", "failed_sha": self.failed},
                         "test_candidates": {"failed_tests": [
                             {"nodeid": "tests/test_example.py::TestExample::test_failure"}]}}
        self.candidate = {"status": "candidate_only", "failing_sha": self.failed,
                          "candidate_sha": self.repaired, "source": "merged_pr_ancestry"}

    def test_merged_pr_candidate_requires_explicit_replay_approval(self):
        result = plan_replay(self.incident, self.candidate)
        self.assertEqual(result["status"], "needs_commit_sequence_and_execution_approval")
        self.assertEqual(result["execution"], "not_performed")
        self.assertEqual(result["test_ids"], ["tests/test_example.py::TestExample::test_failure"])

    def test_green_run_does_not_imply_repair_commit_sequence(self):
        self.candidate["source"] = "successful_run"
        result = plan_replay(self.incident, self.candidate)
        self.assertEqual(result["status"], "not_ready")
        self.assertEqual(result["reason"], "repair_commit_sequence_unavailable")

    def test_mismatched_candidate_is_rejected(self):
        self.candidate["failing_sha"] = "c" * 40
        self.assertEqual(plan_replay(self.incident, self.candidate)["status"], "not_ready")

    def test_untrusted_test_path_is_rejected(self):
        self.incident["test_candidates"]["failed_tests"] = [{"nodeid": "../run.py"}]
        self.assertEqual(plan_replay(self.incident, self.candidate)["reason"],
                         "pytest_test_ids_unavailable")


if __name__ == "__main__":
    unittest.main()
