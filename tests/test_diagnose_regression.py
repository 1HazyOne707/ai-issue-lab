"""Diagnosis decisions from the real structured-triage regression replay."""
import unittest
from scripts.diagnose_regression import classify

class DiagnosisDecisionTests(unittest.TestCase):
    def test_observed_implementation_regression_matrix(self):
        fail = {"status": "fail", "signature": "IndexError: list index out of range"}
        passed = {"status": "pass", "signature": None}
        matrix = dict(failed_failed=fail, failed_repaired=fail,
                      repaired_failed=passed, repaired_repaired=passed)
        self.assertEqual(classify(matrix, fail["signature"]), "implementation_change_isolates_failure")

    def test_observed_fixture_regression_matrix(self):
        fail = {"status": "fail", "signature": "AssertionError: 'open' != 'unresolved'"}
        passed = {"status": "pass", "signature": None}
        matrix = dict(failed_failed=fail, failed_repaired=passed,
                      repaired_failed=fail, repaired_repaired=passed)
        self.assertEqual(classify(matrix, fail["signature"]), "test_change_isolates_failure")
        self.assertEqual(classify(matrix, "IndexError: list index out of range"),
                         "original_failure_not_reproduced")

    def test_unavailable_counterfactual_does_not_establish_causation(self):
        fail = {"status": "fail", "signature": "IndexError: list index out of range"}
        passed = {"status": "pass", "signature": None}
        matrix = dict(failed_failed=fail, failed_repaired={"status": "unavailable"},
                      repaired_failed=passed, repaired_repaired=passed)
        self.assertEqual(classify(matrix, fail["signature"]), "inconclusive")
