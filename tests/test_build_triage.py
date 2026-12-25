import unittest

from scripts import build_triage


def issue_report(**overrides):
    issue = {
        "title": "Add structured triage",
        "state": "open",
        "state_reason": None,
        "author": "maintainer",
        "labels": ["bug", "priority:unreviewed"],
        "assignees": [],
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-02T00:00:00Z",
        "closed_at": None,
        "body": "## Summary\nImprove triage.\n\nCloses #9",
    }
    issue.update(overrides.pop("issue", {}))
    return {
        "schema_version": "1.0",
        "source": {"owner": "acme", "repository": "widget", "issue_number": 8,
                   "url": "https://github.com/acme/widget/issues/8"},
        "issue": issue,
        "comments": [],
        "evidence": [],
        **overrides,
    }


def pr_packet(**overrides):
    packet = {
        "schema_version": "1.0",
        "packet_type": "github_pull_request_evidence",
        "source": {"repository": "acme/widget", "pull_request_number": 4,
                   "pull_request_url": "https://github.com/acme/widget/pull/4",
                   "base_sha": "base", "head_sha": "head"},
        "pull_request": {"title": "Implement feature", "state": "open",
                         "draft": False, "merged": False, "base_ref": "main",
                         "head_ref": "feature"},
        "requirements": {"linked_issues": [
            {"reference": "acme/widget#8", "url": "https://github.com/acme/widget/issues/8",
             "title": "Add feature", "state": "open"}
        ]},
        "ci": {"check_runs": {"complete": True, "items": [
            {"name": "tests", "status": "completed", "conclusion": "success",
             "html_url": "https://github.com/acme/widget/actions/runs/10"}
        ]}, "combined_status": {"items": []}},
        "discussion": {"reviews": []},
        "completeness": {"complete": True, "reviews": True, "linked_issues": True, "linked_issue_errors": []},
    }
    for key, value in overrides.items():
        packet[key] = value
    return packet


class BuildTriageTests(unittest.TestCase):
    def test_open_unassigned_issue_recommends_owner_and_preserves_unknown_labels(self):
        record = build_triage.build_triage_record(issue_report())
        self.assertEqual(record["item"]["classification"], "open_unassigned")
        self.assertEqual(record["source"]["repository"], "acme/widget")
        self.assertEqual(record["item"]["attributes"]["labels"], ["bug", "priority:unreviewed"])
        self.assertEqual(record["coverage"]["labels_preserved"], ["bug", "priority:unreviewed"])
        self.assertEqual(record["schema_version"], "1.0")
        self.assertEqual(record["recommendations"][0]["action"], "consider_assigning_an_owner")
        recommendation = record["recommendations"][0]
        evidence_refs = {item["ref"] for item in record["evidence"]}
        self.assertGreaterEqual(recommendation["confidence"], 0.0)
        self.assertLessEqual(recommendation["confidence"], 1.0)
        self.assertTrue(set(recommendation["evidence_refs"]).issubset(evidence_refs))
        self.assertFalse(record["recommendations"][0]["action_applied"])
        self.assertEqual(record["actions_applied"], [])

    def test_open_assigned_issue_does_not_infer_missing_owner(self):
        record = build_triage.build_triage_record(issue_report(issue={"assignees": ["dev"]}))
        self.assertEqual(record["item"]["classification"], "open_assigned")
        self.assertEqual(record["recommendations"], [])

    def test_closed_issue_has_no_open_work_recommendation(self):
        record = build_triage.build_triage_record(issue_report(issue={"state": "closed", "closed_at": "2026-12-03T00:00:00Z"}))
        self.assertEqual(record["item"]["classification"], "closed")
        self.assertEqual(record["recommendations"], [])

    def test_issue_closing_reference_is_preserved_but_not_resolved(self):
        record = build_triage.build_triage_record(issue_report())
        self.assertEqual(record["linked_work"][0]["reference"], "acme/widget#9")
        self.assertEqual(record["linked_work"][0]["target_state"], "not_collected")

    def test_open_pr_with_failed_check_recommends_investigation_not_cause(self):
        packet = pr_packet()
        packet["ci"]["check_runs"]["items"] = [
            {"name": "tests", "status": "completed", "conclusion": "failure",
             "html_url": "https://github.com/acme/widget/actions/runs/10"}
        ]
        record = build_triage.build_triage_record(packet)
        actions = [x["action"] for x in record["recommendations"]]
        self.assertIn("investigate_failed_checks", actions)
        failed = next(x for x in record["recommendations"] if x["action"] == "investigate_failed_checks")
        self.assertIn("does not establish the cause", failed["limitations"][0])
        self.assertEqual(record["item"]["attributes"]["ci_state"], "failure")

    def test_mixed_successful_check_and_failing_commit_status(self):
        packet = pr_packet()
        packet["ci"]["combined_status"] = {"state": "failure", "items": [
            {"context": "legacy/ci", "state": "failure",
             "target_url": "https://github.com/acme/widget/status/12"}
        ]}
        record = build_triage.build_triage_record(packet)
        self.assertEqual(record["item"]["attributes"]["ci_state"], "failure")
        self.assertEqual(record["coverage"]["ci_state"], "failure")
        recommendation = next(x for x in record["recommendations"]
                              if x["action"] == "investigate_failed_checks")
        refs = {e["ref"] for e in record["evidence"] if e["kind"] == "commit_status"}
        self.assertTrue(refs.intersection(recommendation["evidence_refs"]))
        self.assertEqual(record["actions_applied"], [])

    def test_statuses_only_failure_is_not_unknown(self):
        packet = pr_packet()
        packet["ci"]["check_runs"] = {"complete": True, "items": []}
        packet["ci"]["combined_status"] = {"state": "failure", "items": [
            {"context": "legacy/ci", "state": "failure",
             "target_url": "https://github.com/acme/widget/status/12"}
        ]}
        record = build_triage.build_triage_record(packet)
        self.assertEqual(record["item"]["attributes"]["ci_state"], "failure")
        self.assertIn("investigate_failed_checks",
                      [r["action"] for r in record["recommendations"]])

    def test_statuses_only_success_does_not_claim_complete_ci(self):
        packet = pr_packet()
        packet["ci"]["check_runs"] = {"complete": True, "items": []}
        packet["ci"]["combined_status"] = {"state": "success", "items": [
            {"context": "legacy/ci", "state": "success"}
        ]}
        record = build_triage.build_triage_record(packet)
        self.assertEqual(record["item"]["attributes"]["ci_state"], "unknown")

    def test_open_pr_without_approval_recommends_review(self):
        record = build_triage.build_triage_record(pr_packet())
        self.assertEqual(record["item"]["classification"], "open_for_review")
        self.assertIn("request_or_complete_review", [x["action"] for x in record["recommendations"]])

    def test_draft_pr_and_open_linked_issue_are_separate_recommendations(self):
        packet = pr_packet()
        packet["pull_request"]["draft"] = True
        record = build_triage.build_triage_record(packet)
        actions = [x["action"] for x in record["recommendations"]]
        self.assertIn("continue_draft_work_before_review", actions)
        self.assertIn("track_open_linked_work", actions)

    def test_merged_pr_is_completed_and_has_no_review_recommendation(self):
        packet = pr_packet()
        packet["pull_request"].update({"state": "closed", "merged": True, "draft": False})
        record = build_triage.build_triage_record(packet)
        self.assertEqual(record["item"]["classification"], "merged")
        self.assertEqual(record["recommendations"], [])

    def test_unresolved_linked_issue_error_is_not_treated_as_closed(self):
        packet = pr_packet()
        packet["requirements"]["linked_issues"] = []
        packet["completeness"]["linked_issue_errors"] = [
            {"reference": "acme/widget#8", "url": "https://github.com/acme/widget/issues/8", "error": "HTTP 403"}
        ]
        record = build_triage.build_triage_record(packet)
        self.assertEqual(record["linked_work"][0]["target_state"], "unresolved")

    def test_missing_ci_evidence_remains_unknown(self):
        packet = pr_packet()
        packet["ci"]["check_runs"] = {"complete": False, "items": []}
        record = build_triage.build_triage_record(packet)
        self.assertEqual(record["item"]["attributes"]["ci_state"], "unknown")

    def test_repeated_input_has_stable_triage_identity(self):
        first = build_triage.build_triage_record(issue_report())
        second = build_triage.build_triage_record(issue_report())
        self.assertEqual(first["triage_id"], second["triage_id"])



    def test_closed_unmerged_pr_is_distinct_from_merged(self):
        packet = pr_packet()
        packet["pull_request"].update({"state": "closed", "merged": False, "draft": False})
        record = build_triage.build_triage_record(packet)
        self.assertEqual(record["item"]["classification"], "closed_unmerged")
        self.assertEqual(record["recommendations"], [])

    def test_changes_requested_review_is_evidence_linked(self):
        packet = pr_packet()
        packet["discussion"]["reviews"] = [
            {"state": "CHANGES_REQUESTED", "url": "https://github.com/acme/widget/pull/4#pullrequestreview-2"}
        ]
        record = build_triage.build_triage_record(packet)
        recommendation = next(
            x for x in record["recommendations"]
            if x["action"] == "address_requested_review_changes"
        )
        evidence_refs = {item["ref"] for item in record["evidence"]}
        self.assertTrue(recommendation["evidence_refs"])
        self.assertTrue(set(recommendation["evidence_refs"]).issubset(evidence_refs))

    def test_incomplete_review_collection_does_not_recommend_review(self):
        packet = pr_packet()
        packet["completeness"]["reviews"] = False
        record = build_triage.build_triage_record(packet)
        self.assertNotIn("request_or_complete_review", [x["action"] for x in record["recommendations"]])

    def test_non_success_non_failure_check_conclusion_is_not_reported_as_success(self):
        packet = pr_packet()
        packet["ci"]["check_runs"]["items"] = [
            {"name": "optional", "status": "completed", "conclusion": "neutral",
             "html_url": "https://github.com/acme/widget/actions/runs/10"}
        ]
        record = build_triage.build_triage_record(packet)
        self.assertEqual(record["item"]["attributes"]["ci_state"], "unknown")

    def test_unsupported_input_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unsupported input"):
            build_triage.build_triage_record({"anything": True})


if __name__ == "__main__":
    unittest.main()
