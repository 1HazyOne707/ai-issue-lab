import unittest

from scripts.diagnosis_validation import validate_diagnosis
from scripts.repair_discovery import freeze_diagnosis


class DiagnosisValidationTests(unittest.TestCase):
    def setUp(self):
        self.diagnosis = freeze_diagnosis(
            {"candidates": [
                {"sha": "a", "failing_source_overlap": ["scripts/build_triage.py"]},
                {"sha": "b", "changed_files": ["README.md"]},
            ]},
            failed_sha="a" * 40, frozen_at="2026-12-18T23:50:00Z",
        )
        self.repair = {
            "failing_sha": "a" * 40, "repaired_sha": "b" * 40,
            "failing_test_ids": ["tests/test_build_triage.py::test_reference"],
            "reproduced_failure": True, "repaired_tests_passed": True,
            "causal_repair_verified": True,
            "changed_files": [{"filename": "scripts/build_triage.py"}],
        }

    def test_matching_location_and_false_positive(self):
        result = validate_diagnosis(self.diagnosis, self.repair)
        self.assertEqual(result["status"], "location_evaluated")
        self.assertEqual(result["precision"], 0.5)
        self.assertEqual(result["recall"], 1.0)
        self.assertIsNone(result["accuracy"])
        self.assertEqual(result["matches"][0]["matched_files"], ["scripts/build_triage.py"])

    def test_missing_repair_does_not_score_zero(self):
        result = validate_diagnosis(self.diagnosis, None)
        self.assertEqual(result["status"], "unverified")
        self.assertIsNone(result["precision"])

    def test_passing_tests_without_causal_proof_is_not_verified(self):
        self.repair["causal_repair_verified"] = False
        result = validate_diagnosis(self.diagnosis, self.repair)
        self.assertEqual(result["reason"], "repair_causality_not_verified")

    def test_unfrozen_diagnosis_rejected(self):
        del self.diagnosis["frozen_at"]
        self.assertEqual(validate_diagnosis(self.diagnosis, self.repair)["status"], "unverified")

    def test_repair_for_different_failed_commit_is_not_scored(self):
        self.repair["failing_sha"] = "c" * 40
        result = validate_diagnosis(self.diagnosis, self.repair)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "repair_failure_identity_mismatch")
        self.assertIsNone(result["accuracy"])
        self.assertIsNone(result["precision"])
        self.assertIsNone(result["recall"])
        self.assertEqual(result["matches"], [])

    def test_missing_frozen_failure_identity_is_not_scored(self):
        self.diagnosis = freeze_diagnosis(
            self.diagnosis["attribution"], failed_sha="",
            frozen_at=self.diagnosis["frozen_at"],
        )
        result = validate_diagnosis(self.diagnosis, self.repair)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "frozen_failure_identity_unavailable")
        self.assertIsNone(result["precision"])
        self.assertIsNone(result["recall"])
        self.assertEqual(result["matches"], [])

    def test_partial_recall(self):
        self.repair["changed_files"].append({"filename": "scripts/other.py"})
        result = validate_diagnosis(self.diagnosis, self.repair)
        self.assertEqual(result["recall"], 0.5)


if __name__ == "__main__":
    unittest.main()
