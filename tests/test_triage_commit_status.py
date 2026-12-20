import unittest

from scripts.build_triage import build_triage_record, render_markdown
from test_build_triage import pr_packet


class CommitStatusTriageTests(unittest.TestCase):
    def report(self, state, *, check="success", items=True, total=1):
        packet = pr_packet()
        packet["ci"]["check_runs"]["items"][0]["conclusion"] = check
        if check is None:
            packet["ci"]["check_runs"]["items"] = []
        packet["ci"]["combined_status"] = {
            "state": state,
            "complete": True,
            "total_count_reported": total,
            "items": [{"context": "legacy", "state": state,
                       "target_url": "https://example.org/ci"}] if items else [],
        }
        return build_triage_record(packet)

    def test_green_check_runs_do_not_hide_failed_pending_or_error_status(self):
        for state, expected in [("failure", "failure"), ("pending", "pending"), ("error", "failure")]:
            with self.subTest(state=state):
                result = self.report(state)
                coverage = result["coverage"]
                self.assertEqual(coverage["ci_state"], "unknown")
                self.assertEqual(coverage["check_run_state"], "success")
                self.assertEqual(coverage["commit_status_state"], expected)
                self.assertTrue(coverage["ci_signals_disagree"])
                md = render_markdown(result)
                self.assertIn("Check Runs: **success**", md)
                self.assertIn(f"Commit Statuses: **{expected}**", md)
                self.assertIn("These signals disagree", md)

    def test_status_only_failure_has_evidence_linked_recommendation(self):
        result = self.report("failure", check=None)
        self.assertEqual(result["coverage"]["ci_state"], "failure")
        self.assertEqual(result["coverage"]["check_run_state"], "unknown")
        recommendation = next(r for r in result["recommendations"]
                              if r["action"] == "investigate_failed_commit_status")
        refs = set(recommendation["evidence_refs"])
        self.assertTrue(any(e["ref"] in refs and e["url"] == "https://example.org/ci"
                            for e in result["evidence"]))

    def test_aggregate_only_error_has_its_own_evidence(self):
        result = self.report("error", items=False)
        self.assertEqual(result["coverage"]["ci_state"], "unknown")
        recommendation = next(r for r in result["recommendations"]
                              if r["action"] == "investigate_failed_commit_status")
        self.assertTrue(any(e["ref"] in recommendation["evidence_refs"]
                            and e["kind"] == "combined_commit_status"
                            for e in result["evidence"]))

    def test_agreeing_green_signals_still_report_success(self):
        result = self.report("success")
        self.assertEqual(result["coverage"]["ci_state"], "success")
        self.assertFalse(result["coverage"]["ci_signals_disagree"])

    def test_pending_with_no_status_contexts_does_not_conflict(self):
        result = self.report("pending", items=False, total=0)
        self.assertEqual(result["coverage"]["ci_state"], "success")
        self.assertEqual(result["coverage"]["commit_status_state"], "unknown")
        self.assertFalse(result["coverage"]["ci_signals_disagree"])

    def test_red_check_with_green_status_keeps_failure_visible(self):
        result = self.report("success", check="failure")
        self.assertEqual(result["coverage"]["ci_state"], "unknown")
        self.assertEqual(result["coverage"]["check_run_state"], "failure")
        self.assertIn("investigate_failed_checks", {r["action"] for r in result["recommendations"]})
