import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import watch_repositories


class RepositoryWatcherTests(unittest.TestCase):
    def test_collection_retrieves_all_pages(self):
        first = [{"id": index} for index in range(watch_repositories.PAGE_SIZE)]
        second = [{"id": 101}]
        requested_pages = []
        def fake_request(path, token, params):
            requested_pages.append(dict(params))
            return first if len(requested_pages) == 1 else second
        with patch.object(watch_repositories, "request_json", side_effect=fake_request):
            result = watch_repositories.collection("/repos/acme/project/issues", "token")
        self.assertEqual(len(result), 101)
        self.assertEqual([params["page"] for params in requested_pages], [1, 2])

    def test_discovery_uses_authenticated_owner_endpoint(self):
        repositories = [
            {"full_name": "acme/project", "owner": {"login": "acme"}, "archived": False, "private": False},
            {"full_name": "acme/private", "owner": {"login": "acme"}, "archived": False, "private": True},
        ]
        with patch.object(
            watch_repositories, "request_json", return_value={"login": "acme"}
        ), patch.object(watch_repositories, "collection", return_value=repositories) as collection:
            result, scope = watch_repositories.discover_repositories("acme", "token")
        self.assertEqual([item["full_name"] for item in result], ["acme/project"])
        self.assertEqual(scope, "authenticated_owner_public_only")
        self.assertEqual(collection.call_args.args[0], "/user/repos")
        self.assertEqual(collection.call_args.args[2]["affiliation"], "owner")

    def test_discovery_falls_back_to_public_owner_endpoint(self):
        repositories = [
            {"full_name": "acme/project", "owner": {"login": "acme"}, "archived": False, "private": False},
            {"full_name": "acme/private", "owner": {"login": "acme"}, "archived": False, "private": True},
            {"full_name": "acme/old", "owner": {"login": "acme"}, "archived": True},
            {"full_name": "other/project", "owner": {"login": "other"}, "archived": False},
        ]
        with patch.object(
            watch_repositories, "request_json", return_value={"login": "automation[bot]"}
        ), patch.object(watch_repositories, "collection", return_value=repositories) as collection:
            result, scope = watch_repositories.discover_repositories("acme", "token")
        self.assertEqual([item["full_name"] for item in result], ["acme/project"])
        self.assertEqual(scope, "public_owner_fallback")
        self.assertEqual(collection.call_args.args[0], "/users/acme/repos")

    def test_record_event_deduplicates_same_updated_record(self):
        events = []
        seen = {}
        args = ("acme/project", "issue", 7, "2026-12-07T10:00:00Z", "2026-12-07T09:00:00Z", "https://example.test/7", {"title": "Example"})
        watch_repositories.record_event(events, seen, *args)
        watch_repositories.record_event(events, seen, *args)
        self.assertEqual(len(events), 1)
        self.assertEqual(len(seen), 1)

    def test_scan_collects_issue_pr_comments_reviews_and_failed_runs_once(self):
        now = watch_repositories.utc_now()
        updated = now.isoformat().replace("+00:00", "Z")
        repo_state = {"last_successful_scan": (now - timedelta(hours=1)).isoformat(), "seen": {}}
        issue = {"id": 10, "number": 2, "title": "Issue", "state": "open", "updated_at": updated, "created_at": updated, "html_url": "https://example.test/issues/2", "user": {"login": "jack"}, "labels": []}
        pull_issue = {"id": 11, "number": 3, "title": "PR", "state": "open", "updated_at": updated, "created_at": updated, "html_url": "https://example.test/pull/3", "user": {"login": "contributor"}, "labels": [], "pull_request": {"url": "https://api.github.test/pulls/3"}}
        comment = {"id": 20, "updated_at": updated, "created_at": updated, "html_url": "https://example.test/comment/20", "body": "Issue discussion", "user": {"login": "reviewer"}, "issue_url": "https://api.github.test/issues/2"}
        review_comment = {"id": 21, "updated_at": updated, "created_at": updated, "html_url": "https://example.test/review-comment/21", "body": "Inline feedback", "user": {"login": "reviewer"}, "path": "app.py", "pull_request_url": "https://api.github.test/pulls/3"}
        review = {"id": 30, "submitted_at": updated, "html_url": "https://example.test/review/30", "state": "CHANGES_REQUESTED", "body": "Please revise", "user": {"login": "reviewer"}}

        def fake_collection(path, token, params=None):
            if path.endswith("/issues"):
                return [issue, pull_issue]
            if path.endswith("/pulls/3/reviews"):
                return [review]
            if path.endswith("/issues/comments"):
                return [comment]
            if path.endswith("/pulls/comments"):
                return [review_comment]
            raise AssertionError(path)

        def fake_request(path, token, params=None):
            if path.endswith("/pulls/3"):
                return {"id": 11, "updated_at": updated, "html_url": "https://example.test/pull/3"}
            if path.endswith("/actions/runs"):
                return {"workflow_runs": [{"id": 40, "updated_at": updated, "created_at": updated, "html_url": "https://example.test/run/40", "name": "CI", "status": "completed", "conclusion": "failure", "head_branch": "main", "event": "push"}]}
            raise AssertionError(path)

        with patch.object(watch_repositories, "collection", side_effect=fake_collection), patch.object(
            watch_repositories, "request_json", side_effect=fake_request
        ):
            events, errors, warnings, complete = watch_repositories.scan_repository("acme/project", "token", repo_state, 24)
            again, _, _, second_complete = watch_repositories.scan_repository("acme/project", "token", repo_state, 24)

        self.assertTrue(complete)
        self.assertTrue(second_complete)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertEqual(again, [])
        self.assertEqual(
            {event["kind"] for event in events},
            {"issue", "pull_request", "pull_request_review", "issue_comment", "pull_request_review_comment", "workflow_failure"},
        )
        self.assertEqual(len(events), 6)

    def test_incomplete_scan_does_not_advance_checkpoint(self):
        previous = "2026-12-07T08:00:00+00:00"
        repo_state = {"last_successful_scan": previous, "seen": {}}

        def fake_collection(path, token, params=None):
            if path.endswith("/issues"):
                raise watch_repositories.GitHubAPIError("temporary failure")
            return []

        with patch.object(watch_repositories, "collection", side_effect=fake_collection), patch.object(
            watch_repositories, "request_json", return_value={"workflow_runs": []}
        ):
            _, errors, _, complete = watch_repositories.scan_repository("acme/project", "token", repo_state, 24)

        self.assertFalse(complete)
        self.assertTrue(errors)
        self.assertEqual(repo_state["last_successful_scan"], previous)


    def test_truncated_actions_run_page_emits_warning_and_advances_checkpoint(self):
        now = watch_repositories.utc_now()
        repo_state = {"last_successful_scan": (now - timedelta(hours=1)).isoformat(), "seen": {}}
        def fake_collection(path, token, params=None):
            return []
        def fake_request(path, token, params=None):
            return {"total_count": 250, "workflow_runs": []}
        with patch.object(watch_repositories, "collection", side_effect=fake_collection), patch.object(
            watch_repositories, "request_json", side_effect=fake_request
        ):
            events, errors, warnings, complete = watch_repositories.scan_repository(
                "acme/project", "token", repo_state, 24
            )
        self.assertTrue(complete)
        self.assertEqual(events, [])
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("newest 0 of 250", warnings[0])
        self.assertGreaterEqual(watch_repositories.parse_time(repo_state["last_successful_scan"], now), now - timedelta(seconds=2))

    def test_actions_permission_error_is_reported_as_warning(self):
        now = watch_repositories.utc_now()
        repo_state = {"last_successful_scan": (now - timedelta(hours=1)).isoformat(), "seen": {}}
        def fake_collection(path, token, params=None):
            return []
        def fake_request(path, token, params=None):
            raise watch_repositories.GitHubAPIError("HTTP 403: Resource not accessible")
        with patch.object(watch_repositories, "collection", side_effect=fake_collection), patch.object(
            watch_repositories, "request_json", side_effect=fake_request
        ):
            _, errors, warnings, complete = watch_repositories.scan_repository(
                "acme/project", "token", repo_state, 24
            )
        self.assertTrue(complete)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("workflow runs are not accessible", warnings[0])

    def test_report_writes_json_and_markdown(self):
        report = {
            "owner": "acme", "generated_at": "2026-12-07T00:00:00Z", "repository_count": 1,
            "discovery_scope": "authenticated_owner_public_only", "repositories": ["acme/project"],
            "events": [], "errors": [], "warnings": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            json_path, markdown_path = watch_repositories.write_report(report, Path(directory))
            self.assertIn('"repository_count": 1', json_path.read_text())
            self.assertIn("No new events", markdown_path.read_text())
            self.assertIn("authenticated_owner_public_only", markdown_path.read_text())
            self.assertIn("acme/project", markdown_path.read_text())


if __name__ == "__main__":
    unittest.main()
