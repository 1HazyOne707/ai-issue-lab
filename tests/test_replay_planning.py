import unittest
from scripts.replay_planning import checkout_sha, failure_signatures, select_replay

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
