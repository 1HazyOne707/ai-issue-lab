"""Diagnosis decisions from the real structured-triage regression replay."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from scripts.diagnose_regression import classify, diagnose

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

    def test_test_only_repair_uses_unchanged_dependency_and_fixture(self):
        with TemporaryDirectory() as tmp:
            old, new = Path(tmp) / "old", Path(tmp) / "new"
            for root, expected in ((old, 0), (new, 2)):
                (root / "tests").mkdir(parents=True)
                (root / "helper.py").write_text("def count():\n    return len(open('items.txt').read())\n")
                (root / "items.txt").write_text("ab")
                (root / "tests/test_counter.py").write_text(
                    "import unittest\nfrom helper import count\nclass Counter(unittest.TestCase):\n"
                    f"    def test_count(self):\n        self.assertEqual(count(), {expected})\n")
            report = diagnose(old, new, [], ["tests/test_counter.py"], [{
                "test_file": "tests/test_counter.py", "test_id": "test_counter.Counter.test_count",
                "expected_signature": "AssertionError: 2 != 0",
            }], context_files=["helper.py", "items.txt"])
            case = report["cases"][0]
            self.assertEqual(case["diagnosis"], "test_change_isolates_failure")
            self.assertEqual(len(case["isolated_hunks"]), 1)
            self.assertFalse(report["source_changes"])
            (new / "items.txt").write_text("changed")
            with self.assertRaisesRegex(ValueError, "context differs"):
                diagnose(old, new, [], ["tests/test_counter.py"], [{
                    "test_file": "tests/test_counter.py", "test_id": "test_counter.Counter.test_count",
                    "expected_signature": "AssertionError: 2 != 0",
                }], context_files=["helper.py", "items.txt"])

    def test_historical_clock_replays_exact_failure_without_relaxing_signature(self):
        with TemporaryDirectory() as tmp:
            old, new = Path(tmp) / "old", Path(tmp) / "new"
            for root, fixed in ((old, False), (new, True)):
                (root / "tests").mkdir(parents=True)
                (root / "helper.py").write_text("from datetime import datetime, timezone\ndef year():\n    return datetime.now(timezone.utc).year\n")
                operation = "self.assertEqual(2020, 2020)" if fixed else "self.assertEqual(year(), 2020)"
                (root / "tests/test_clock.py").write_text(
                    "import unittest\nfrom helper import year\nclass Clock(unittest.TestCase):\n"
                    f"    def test_year(self):\n        {operation}\n")
            case = diagnose(old, new, [], ["tests/test_clock.py"], [{
                "test_file": "tests/test_clock.py", "test_id": "test_clock.Clock.test_year",
                "expected_signature": "AssertionError: 2021 != 2020",
                "historical_clock": "2021-01-01T00:00:00Z",
            }], context_files=["helper.py"])["cases"][0]
            self.assertEqual(case["clock_used"], "2021-01-01T00:00:00Z")
            self.assertEqual(case["outcomes"]["failed_failed"]["signature"], "AssertionError: 2021 != 2020")
            self.assertEqual(case["diagnosis"], "test_change_isolates_failure")
