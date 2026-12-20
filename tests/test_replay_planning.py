import unittest
from scripts.replay_planning import (checkout_sha, failure_signatures, select_replay,
                                     _dependency_diagnosis, _unchanged_context, _failure_clock)

# Reduced excerpts of the actual GitHub Actions log for run 48684049196.
LOG = b"""2026-12-14T05:17:18.000Z Syncing repository: 1HazyOne707/ai-issue-lab
2026-12-14T05:17:18.6376297Z [command]/usr/bin/git log -1 --format=%H
2026-12-14T05:17:18.6479796Z 27802e1b254b1a15e8677252d2681c3eac7d847f
2026-12-14T05:17:20.1564784Z ERROR: test_issue_closing_reference_is_preserved_but_not_resolved (test_build_triage.BuildTriageTests.test_issue_closing_reference_is_preserved_but_not_resolved)
2026-12-14T05:17:20.1573870Z IndexError: list index out of range
2026-12-14T05:17:20.1574532Z FAIL: test_unresolved_linked_issue_error_is_not_treated_as_closed (test_build_triage.BuildTriageTests.test_unresolved_linked_issue_error_is_not_treated_as_closed)
2026-12-14T05:17:20.1576410Z AssertionError: 'open' != 'unresolved'
2026-12-14T05:17:20.1577480Z Ran 153 tests in 0.836s
"""

class ReplayPlanningTests(unittest.TestCase):
    def test_actual_historical_checkout(self):
        self.assertEqual(checkout_sha(LOG, "1HazyOne707/ai-issue-lab"),
                         "27802e1b254b1a15e8677252d2681c3eac7d847f")
        self.assertIsNone(checkout_sha(LOG, "other/repo"))

    def test_actual_failure_signatures_are_separate(self):
        self.assertEqual(failure_signatures(LOG), {
            "test_build_triage.BuildTriageTests.test_issue_closing_reference_is_preserved_but_not_resolved":
                "IndexError: list index out of range",
            "test_build_triage.BuildTriageTests.test_unresolved_linked_issue_error_is_not_treated_as_closed":
                "AssertionError: 'open' != 'unresolved'",
        })

    def test_unverified_run_never_queries_or_executes(self):
        def forbidden(*args):
            self.fail("unverified run must not perform more API requests")
        plan = select_replay("owner/repo", "", {}, {}, forbidden, forbidden, forbidden, str)
        self.assertEqual(plan["status"], "unsupported_run")
        self.assertEqual(plan["execution"], "not_executed")

    def test_missing_dependency_requires_installation_evidence_in_matching_workflow(self):
        run = {"path": ".github/workflows/structured-triage.yml"}
        cases = [{"expected_signature": "AssertionError: test not found in No module named pytest"}]
        files = [{"filename": run["path"], "status": "modified",
                  "patch": "+      - name: Install integration-test dependencies\n+        run: python -m pip install -r requirements-test.txt"},
                 {"filename": "requirements-test.txt", "status": "added", "patch": "+pytest>=8,<10"}]
        log = b"2026-12-14T18:31:01.2650039Z python -m pip install -r requirements-test.txt\n2026-12-14T18:31:03.9013314Z Successfully installed pytest-9.2.0\n"
        evidence = _dependency_diagnosis(run, cases, files, log, str)
        self.assertEqual(evidence[0]["module"], "pytest")
        self.assertEqual(evidence[0]["diagnosis"], "missing_dependency_installation_supported")
        self.assertIsNone(_dependency_diagnosis(run, cases, files, b"", str))
        self.assertIsNone(_dependency_diagnosis(run, cases, files + [
            {"filename": "scripts/other.py", "status": "modified"}], log, str))
        self.assertIsNone(_dependency_diagnosis({"path": ".github/workflows/other.yml"}, cases, files, log, str))

    def test_context_must_be_unchanged_and_complete(self):
        def entry(path, sha):
            return {"path": path, "mode": "100644", "type": "blob", "sha": sha * 40, "size": 12}
        old = [entry("tests/test_example.py", "a"), entry("scripts/example.py", "c"),
               entry("tests/fixtures/example.json", "d")]
        new = [entry("tests/test_example.py", "b"), *old[1:]]
        snapshots = {"old": old, "new": new}
        def request(path, token, params):
            return {"tree": snapshots[path.rsplit("/", 1)[-1]], "truncated": False}
        self.assertEqual(_unchanged_context("/repos/owner/repo", "old", "new",
                                            {"tests/test_example.py"}, "", request),
                         ["scripts/example.py", "tests/fixtures/example.json"])
        new[-1] = entry("tests/fixtures/example.json", "e")
        self.assertIsNone(_unchanged_context("/repos/owner/repo", "old", "new",
                                           {"tests/test_example.py"}, "", request))

    def test_clock_is_taken_from_matching_historical_exception(self):
        self.assertEqual(_failure_clock(LOG, "IndexError: list index out of range"),
                         "2026-12-14T05:17:20.1573870Z")
        self.assertIsNone(_failure_clock(LOG, "AssertionError: unknown"))
