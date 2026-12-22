import unittest
from scripts.replay_planning import collect_failed_investigation, select_replay
from test_replay_planning import LOG


class FailedInvestigationTests(unittest.TestCase):
    def test_failed_only_plan_exists_before_later_success(self):
        repo = "1HazyOne707/ai-issue-lab"
        head = "a" * 40
        tree = "b" * 40
        run = {"id": 7, "head_sha": head, "workflow_id": 3, "head_branch": "feature",
               "created_at": "2026-12-14T00:00:00Z", "event": "pull_request",
               "conclusion": "failure", "head_repository": {"full_name": repo}}
        incident = {"failed_jobs": [{"job_id": 8, "name": "test"}],
                    "test_candidates": {"failed_tests": [{
                        "framework": "unittest", "status": "verified_in_failed_commit_source",
                        "test_file": "tests/test_build_triage.py",
                        "test_id": "BuildTriageTests::test_issue_closing_reference_is_preserved_but_not_resolved"}]}}
        calls = []
        def request(path, token, params=None):
            calls.append(path)
            if "/git/commits/" in path:
                return {"tree": {"sha": tree}}
            if "/actions/workflows/" in path:
                return {"workflow_runs": [], "total_count": 0}
            self.fail(path)
        ctx = collect_failed_investigation(repo, "", run, incident, request, lambda *_: LOG, str)
        plan = ctx[0]
        self.assertEqual(plan["status"], "ready_for_native_investigation")
        self.assertEqual(plan["failed_tree_sha"], tree)
        self.assertEqual(plan["cases"][0]["expected_signature"], "IndexError: list index out of range")
        self.assertTrue(all("/git/commits/" in p for p in calls))
        replay = select_replay(repo, "", run, incident, request, lambda *_: [],
                               lambda *_: self.fail("logs refetched"), str, failure_context=ctx)
        self.assertEqual(replay["status"], "awaiting_later_success")
        self.assertEqual(plan["status"], "ready_for_native_investigation")
        self.assertEqual(len(calls), 3)

    def test_unverified_plan_does_not_fetch(self):
        plan, raw, job = collect_failed_investigation("owner/repo", "", {}, {},
            lambda *_: self.fail("metadata fetched"), lambda *_: self.fail("logs fetched"), str)
        self.assertEqual(plan["status"], "unsupported_run")
        self.assertIsNone(raw)
        self.assertIsNone(job)
