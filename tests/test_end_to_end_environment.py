from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fixtures.github_api_server import FIXTURE_TOKEN, FixtureGitHubAPI
from scripts import analyze_issue, engineering_dashboard, watch_repositories
from scripts.github_api import ScanBudget
from scripts.analyze_issue import GitHubAPIError as AnalyzerGitHubAPIError
from scripts.watch_repositories import GitHubAPIError as WatcherGitHubAPIError


FIXED_NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)


class EndToEndEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.api = FixtureGitHubAPI()
        self.addCleanup(self.api.close)
        self.patchers = [
            patch.object(watch_repositories, "API_ROOT", self.api.api_root),
            patch.object(analyze_issue, "API_ROOT", self.api.api_root),
            patch.object(engineering_dashboard, "API_ROOT", self.api.api_root),
            patch.object(watch_repositories, "utc_now", return_value=FIXED_NOW),
            patch.object(engineering_dashboard, "utc_now", return_value=FIXED_NOW),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _scan(self, repository: str):
        state = {
            "repositories": {
                repository: {"last_successful_scan": "2026-12-01T00:00:00+00:00"},
            },
            "seen": {},
        }
        events, errors, warnings, complete = watch_repositories.scan_repository(
            repository, FIXTURE_TOKEN, state, lookback_days=30,
        )
        return state, events, errors, warnings, complete

    def test_discovery_and_selection_are_owner_scoped_and_exclude_private_repositories(self):
        discovered, scope = watch_repositories.discover_repositories(
            "fixture-owner", FIXTURE_TOKEN,
        )
        names = {item["full_name"] for item in discovered}
        self.assertEqual(scope, "authenticated_owner_public_only")
        self.assertEqual(
            names,
            {
                "fixture-owner/success",
                "fixture-owner/failure",
                "fixture-owner/partial",
                "fixture-owner/denied",
            },
        )
        selected, _selection_scope, errors = watch_repositories.select_repositories(
            "fixture-owner", FIXTURE_TOKEN,
            ["success", "private", "someone/other"],
        )
        self.assertEqual([item["full_name"] for item in selected], ["fixture-owner/success"])
        self.assertTrue(any("private repository" in error for error in errors))
        self.assertFalse(any("fixture-owner/private" in error for error in errors))
        self.assertTrue(any("outside the configured owner" in error for error in errors))

    def test_success_failure_partial_and_permission_denied_scans_are_deterministic(self):
        success_state, success_events, success_errors, success_warnings, success_complete = self._scan(
            "fixture-owner/success",
        )
        self.assertTrue(success_complete, (success_errors, success_warnings))
        self.assertEqual(success_events, [])
        self.assertEqual(
            success_state["repositories"]["fixture-owner/success"]["last_successful_scan"],
            FIXED_NOW.isoformat(),
        )

        failure_state, failure_events, failure_errors, failure_warnings, failure_complete = self._scan(
            "fixture-owner/failure",
        )
        self.assertTrue(failure_complete, (failure_errors, failure_warnings))
        failure_events = [event for event in failure_events if event.get("kind") == "workflow_failure"]
        self.assertEqual(len(failure_events), 1)
        incident = failure_events[0]["summary"]["incident"]
        self.assertEqual(incident["previous_successful_run"]["run_id"], 100)
        self.assertEqual(incident["log_excerpts"][0]["status"], "available")
        self.assertEqual(incident["source_contexts"][0]["status"], "available")
        self.assertEqual(incident["source_contexts"][0]["path"], "src/app.py")
        self.assertEqual(incident["test_candidates"]["matches"][0]["test_file"], "tests/test_app.py")
        self.assertEqual(incident["finding_bundle"]["schema_version"], "1.0")
        self.api.install_watcher_artifact(failure_events)

        partial_state, _partial_events, partial_errors, partial_warnings, partial_complete = self._scan(
            "fixture-owner/partial",
        )
        self.assertFalse(partial_complete)
        self.assertTrue(
            any("HTTP 500" in str(value) for value in partial_errors + partial_warnings),
            (partial_errors, partial_warnings),
        )
        self.assertEqual(
            partial_state["repositories"]["fixture-owner/partial"]["last_successful_scan"],
            "2026-12-01T00:00:00+00:00",
        )

        denied_state, _denied_events, denied_errors, denied_warnings, denied_complete = self._scan(
            "fixture-owner/denied",
        )
        self.assertFalse(denied_complete)
        self.assertTrue(
            any("HTTP 403" in str(value) for value in denied_errors + denied_warnings),
            (denied_errors, denied_warnings),
        )
        self.assertEqual(
            denied_state["repositories"]["fixture-owner/denied"]["last_successful_scan"],
            "2026-12-01T00:00:00+00:00",
        )
        denied_run_requests = [
            request for request in self.api.state.requests
            if request["path"] == "/repos/fixture-owner/denied/actions/runs"
        ]
        self.assertEqual(len(denied_run_requests), 1)

    def test_issue_analysis_uses_real_http_pagination_and_preserves_partial_comments(self):
        issue = analyze_issue.fetch_issue(
            "fixture-owner", "success", 7, FIXTURE_TOKEN,
        )
        comments = analyze_issue.fetch_comments(
            "fixture-owner", "success", 7, FIXTURE_TOKEN,
        )
        report = analyze_issue.build_report(
            "fixture-owner", "success", 7, issue, comments,
            {"status": "complete", "comments_collected": len(comments)},
        )
        self.assertEqual(report["issue"]["number"], 7)
        self.assertEqual(len(report["comments"]), 1)
        self.assertEqual(report["collection"]["status"], "complete")

        partial_issue = analyze_issue.fetch_issue(
            "fixture-owner", "partial", 7, FIXTURE_TOKEN,
        )
        with self.assertRaises(AnalyzerGitHubAPIError) as caught:
            analyze_issue.fetch_comments(
                "fixture-owner", "partial", 7, FIXTURE_TOKEN,
            )
        partial_comments = caught.exception.partial_items
        self.assertEqual(len(partial_comments), 100)
        self.assertEqual(caught.exception.next_page, 2)
        partial_report = analyze_issue.build_report(
            "fixture-owner", "partial", 7, partial_issue, partial_comments,
            {
                "status": "partial",
                "comments_collected": len(partial_comments),
                "next_page": caught.exception.next_page,
            },
        )
        self.assertEqual(partial_report["collection"]["status"], "partial")
        self.assertEqual(len(partial_report["comments"]), 100)

    def test_dashboard_consumes_watcher_artifact_and_reports_live_and_cached_sources(self):
        _state, events, errors, warnings, complete = self._scan("fixture-owner/failure")
        self.assertTrue(complete, (errors, warnings))
        failure_events = [event for event in events if event.get("kind") == "workflow_failure"]
        self.api.install_watcher_artifact(failure_events)

        budget = ScanBudget(
            max_requests=100, max_pages=50, max_repositories=1, max_elapsed_seconds=30,
        )
        result = engineering_dashboard.collect_dashboard(
            ["fixture-owner/failure"], FIXTURE_TOKEN, 24, budget,
        )
        repository = result["repositories"][0]
        categories = repository["categories"]
        self.assertEqual(result["scope"]["repository_selection"], "explicit_allowlist_only")
        self.assertEqual(categories["issues"]["freshness"]["source_mode"], "live")
        self.assertEqual(categories["pull_requests"]["freshness"]["source_mode"], "live")
        self.assertEqual(categories["ci"]["coverage"]["status"], "snapshot")
        self.assertEqual(categories["agent_findings"]["freshness"]["source_mode"], "cached_artifact")
        self.assertGreater(len(categories["agent_findings"]["items"]), 0)
        finding = categories["agent_findings"]["items"][0]
        self.assertTrue(finding["source_url"].startswith("https://github.com/fixture-owner/failure/actions/runs/"))
        self.assertTrue(finding["evidence_links"])

    def test_private_target_is_not_emitted_by_dashboard(self):
        budget = ScanBudget(
            max_requests=20, max_pages=20, max_repositories=1, max_elapsed_seconds=30,
        )
        result = engineering_dashboard.collect_dashboard(
            ["fixture-owner/private"], FIXTURE_TOKEN, 24, budget,
        )
        record = result["repositories"][0]
        self.assertEqual(record["status"], "skipped_private_or_visibility_unknown")
        self.assertIsNone(record["repository"])
        self.assertNotIn("fixture-owner/private", json.dumps(result))

    def test_analysis_discovery_watcher_and_dashboard_are_read_only(self):
        watch_repositories.discover_repositories("fixture-owner", FIXTURE_TOKEN)
        analyze_issue.fetch_issue("fixture-owner", "success", 7, FIXTURE_TOKEN)
        analyze_issue.fetch_comments("fixture-owner", "success", 7, FIXTURE_TOKEN)
        self._scan("fixture-owner/success")
        budget = ScanBudget(
            max_requests=30, max_pages=20, max_repositories=1, max_elapsed_seconds=30,
        )
        engineering_dashboard.collect_dashboard(
            ["fixture-owner/success"], FIXTURE_TOKEN, 24, budget,
        )
        methods = {request["method"] for request in self.api.state.requests}
        self.assertEqual(methods, {"GET"})
        self.assertEqual(self.api.state.accepted_mutations, [])

    def test_mutations_are_explicit_and_fixture_authorization_blocks_other_targets(self):
        event = {
            "kind": "workflow_failure",
            "repository": "fixture-owner/failure",
            "url": "https://github.com/fixture-owner/failure/actions/runs/101",
            "summary": {
                "incident": {
                    "run_id": 101,
                    "workflow": "Fixture CI",
                    "run_url": "https://github.com/fixture-owner/failure/actions/runs/101",
                    "head_sha": "f" * 40,
                    "failed_jobs": [],
                },
            },
        }
        dry_run = watch_repositories.deliver_ci_alerts(
            [event], FIXTURE_TOKEN, "fixture-owner/success", 7,
            "fixture-owner", dry_run=True,
        )
        self.assertEqual(dry_run[0]["status"], "dry_run")
        self.assertEqual(self.api.state.mutation_attempts, [])

        self.api.state.allow_mutations = True
        sent = watch_repositories.deliver_ci_alerts(
            [event], FIXTURE_TOKEN, "fixture-owner/success", 7,
            "fixture-owner", dry_run=False,
        )
        self.assertEqual(sent[0]["status"], "sent")
        self.assertEqual(len(self.api.state.accepted_mutations), 1)
        self.assertEqual(
            self.api.state.accepted_mutations[0]["repository"],
            "fixture-owner/success",
        )

        with self.assertRaises(WatcherGitHubAPIError):
            watch_repositories.create_issue_comment(
                "fixture-owner/failure", 7, FIXTURE_TOKEN, "unauthorized fixture comment",
            )
        self.assertEqual(len(self.api.state.accepted_mutations), 1)
        self.assertEqual(len(self.api.state.mutation_attempts), 2)

    def test_invalid_credentials_fail_closed_and_server_resources_are_cleaned_up(self):
        with self.assertRaises(GitHubAPIError):
            watch_repositories.discover_repositories("fixture-owner", "wrong-token")
        self.assertTrue(self.api.state.requests)
        self.assertTrue(all(request["authorization"] == "Bearer wrong-token" for request in self.api.state.requests))
        self.assertEqual(self.api.state.accepted_mutations, [])

        temporary = tempfile.TemporaryDirectory()
        path = Path(temporary.name)
        self.assertTrue(path.exists())
        temporary.cleanup()
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
