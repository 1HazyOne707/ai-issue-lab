import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import watch_repositories


class RepositoryWatcherTests(unittest.TestCase):
    def test_workflow_module_entrypoint_imports_without_running_collection(self):
        repository_root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, "-m", "scripts.watch_repositories", "--help"],
            cwd=repository_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--owner OWNER", result.stdout)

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

    def test_explicit_allowlist_rejects_private_repositories_for_public_reports(self):
        records = {
            "/repos/acme/private-project": {"full_name": "acme/private-project", "private": True, "archived": False},
            "/repos/acme/public-project": {"full_name": "acme/public-project", "private": False, "archived": False},
        }
        def fake_request(path, token, params=None):
            return records[path]
        with patch.object(watch_repositories, "request_json", side_effect=fake_request):
            repositories, scope, errors = watch_repositories.select_repositories(
                "acme", "token", ["private-project", "public-project", "other/repo"]
            )
        self.assertEqual([item["full_name"] for item in repositories], ["acme/public-project"])
        self.assertEqual(scope, "explicit_allowlist")
        self.assertEqual(len(errors), 2)
        self.assertIn("private repository selection was skipped", errors[0])
        self.assertIn("outside the configured owner", errors[1])
        self.assertNotIn("private-project", " ".join(errors))

    def test_explicit_allowlist_reports_inaccessible_repository(self):
        with patch.object(
            watch_repositories, "request_json", side_effect=watch_repositories.GitHubAPIError("HTTP 404: Not Found")
        ):
            repositories, scope, errors = watch_repositories.select_repositories(
                "acme", "token", ["private-project"]
            )
        self.assertEqual(repositories, [])
        self.assertEqual(scope, "explicit_allowlist")
        self.assertIn("inaccessible or unauthorized", errors[0])
        self.assertNotIn("private-project", errors[0])

    def test_workflow_run_pagination_continues_until_scan_window_is_covered(self):
        now = watch_repositories.utc_now()
        recent = [{"id": index, "updated_at": (now - timedelta(minutes=5)).isoformat()} for index in range(100)]
        old = [{"id": 101, "updated_at": (now - timedelta(hours=3)).isoformat()}]
        calls = []
        def fake_request(path, token, params=None):
            calls.append(params["page"])
            if params["page"] == 1:
                return {"total_count": 250, "workflow_runs": list(recent)}
            return {"total_count": 250, "workflow_runs": old}
        with patch.object(watch_repositories, "request_json", side_effect=fake_request):
            runs, warnings = watch_repositories.fetch_workflow_runs(
                "acme/project", "token", now - timedelta(hours=1)
            )
        self.assertEqual(calls, [1, 2])
        self.assertEqual(len(runs), 101)
        self.assertEqual(warnings, [])

    def test_extract_failed_log_excerpts_matches_failed_job_and_step(self):
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w") as archive:
            archive.writestr("analyze/Fetch Analyze Issue.txt", "setup\ntraceback line\nerror: missing token\n")
            archive.writestr("analyze/Checkout.txt", "checkout succeeded\n")
        jobs = [{
            "name": "analyze",
            "steps": [
                {"name": "Fetch Analyze Issue", "conclusion": "failure"},
                {"name": "Checkout", "conclusion": "success"},
            ],
        }]
        excerpts = watch_repositories.extract_failed_log_excerpts(archive_buffer.getvalue(), jobs)
        self.assertEqual(len(excerpts), 1)
        self.assertEqual(excerpts[0]["step"], "Fetch Analyze Issue")
        self.assertIn("error: missing token", excerpts[0]["excerpt"])

    def test_extract_failed_log_excerpts_reads_plain_text_job_log(self):
        secret_token = "ghp_" + "B" * 36
        log = (
            "\ufeff2026-12-13T00:00:00Z ##[group]Run repository behavior tests\n"
            "Traceback (most recent call last):\n"
            "AssertionError: test failed\n"
            f"GITHUB_TOKEN={secret_token}\n"
            "##[error]Process completed with exit code 1.\n"
        ).encode("utf-8")
        jobs = [{"name": "tests", "steps": [
            {"name": "Run repository behavior tests", "conclusion": "failure"},
        ]}]

        excerpts = watch_repositories.extract_failed_log_excerpts(log, jobs)

        self.assertEqual(len(excerpts), 1)
        self.assertEqual(excerpts[0]["file"], "job.log")
        self.assertEqual(excerpts[0]["step"], "Run repository behavior tests")
        self.assertEqual(excerpts[0]["status"], "available")
        self.assertIn("AssertionError: test failed", excerpts[0]["excerpt"])
        self.assertNotIn(secret_token, excerpts[0]["excerpt"])
        self.assertIn("[REDACTED]", excerpts[0]["excerpt"])

    def test_extract_failed_log_excerpts_marks_oversized_plain_text_truncated(self):
        jobs = [{"name": "tests", "steps": [
            {"name": "Run tests", "conclusion": "failure"},
        ]}]
        with patch.object(watch_repositories, "MAX_LOG_ENTRY_BYTES", 5):
            excerpts = watch_repositories.extract_failed_log_excerpts(b"123456", jobs)
        self.assertEqual(excerpts[0]["status"], "truncated")
        self.assertEqual(excerpts[0]["excerpt"], "")

    def test_extract_failed_log_excerpts_redacts_common_credentials(self):
        secret_token = "ghp_" + "A" * 36
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w") as archive:
            archive.writestr(
                "analyze/Fetch Analyze Issue.txt",
                f"GITHUB_TOKEN={secret_token}\nAuthorization: Bearer bearer-secret-value\nAuthorization: token legacy-test-sentinel\npassword=hunter2\n",
            )
        jobs = [{"name": "analyze", "steps": [{"name": "Fetch Analyze Issue", "conclusion": "failure"}]}]

        excerpts = watch_repositories.extract_failed_log_excerpts(archive_buffer.getvalue(), jobs)

        self.assertEqual(excerpts[0]["status"], "available")
        self.assertEqual(excerpts[0]["redaction_status"], "best_effort")
        self.assertNotIn(secret_token, excerpts[0]["excerpt"])
        self.assertNotIn("bearer-secret-value", excerpts[0]["excerpt"])
        self.assertNotIn("legacy-test-sentinel", excerpts[0]["excerpt"])
        self.assertNotIn("hunter2", excerpts[0]["excerpt"])
        self.assertGreaterEqual(excerpts[0]["excerpt"].count("[REDACTED]"), 3)

    def test_extract_failed_log_excerpts_marks_oversized_entry_truncated(self):
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w") as archive:
            archive.writestr("analyze/Fetch Analyze Issue.txt", "123456")
        jobs = [{"name": "analyze", "steps": [{"name": "Fetch Analyze Issue", "conclusion": "failure"}]}]

        with patch.object(watch_repositories, "MAX_LOG_ENTRY_BYTES", 5):
            excerpts = watch_repositories.extract_failed_log_excerpts(archive_buffer.getvalue(), jobs)

        self.assertEqual(excerpts[0]["status"], "truncated")
        self.assertEqual(excerpts[0]["excerpt"], "")
        self.assertEqual(excerpts[0]["redaction_status"], "best_effort")

    def test_log_redirect_strips_authorization_only_when_origin_changes(self):
        handler = watch_repositories._StripAuthorizationOnCrossHostRedirect()
        request = watch_repositories.Request(
            "https://api.github.com/repos/acme/project/actions/jobs/1/logs",
            headers={"Authorization": "Bearer diagnostic-token"},
        )

        cross_host = handler.redirect_request(
            request, None, 302, "Found", {}, "https://logs.example.test/job.log?signature=redacted",
        )
        same_origin = handler.redirect_request(
            request, None, 302, "Found", {}, "https://api.github.com/next",
        )

        self.assertIsNone(cross_host.get_header("Authorization"))
        self.assertEqual(same_origin.get_header("Authorization"), "Bearer diagnostic-token")

    def test_request_bytes_rejects_declared_oversized_archive_before_reading(self):
        class FakeResponse:
            headers = {"Content-Length": "9"}
            read_calls = 0
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def read(self, _size=-1):
                self.read_calls += 1
                return b"x"

        response = FakeResponse()
        class FakeOpener:
            def open(self, *_args, **_kwargs): return response

        with patch.object(watch_repositories, "MAX_LOG_ARCHIVE_BYTES", 8), patch.object(
            watch_repositories, "build_opener", return_value=FakeOpener()
        ), self.assertRaisesRegex(watch_repositories.GitHubAPIError, "download size limit"):
            watch_repositories.request_bytes("/repos/acme/project/actions/jobs/1/logs", "token")
        self.assertEqual(response.read_calls, 0)

    def test_request_bytes_enforces_streamed_limit_without_content_length(self):
        class FakeResponse:
            headers = {}
            data = b"0123456789"
            offset = 0
            requested = []
            def __enter__(self): return self
            def __exit__(self, *_args): return False
            def read(self, size=-1):
                self.requested.append(size)
                chunk = self.data[self.offset:self.offset + size]
                self.offset += len(chunk)
                return chunk

        response = FakeResponse()
        class FakeOpener:
            def open(self, *_args, **_kwargs): return response

        with patch.object(watch_repositories, "MAX_LOG_ARCHIVE_BYTES", 8), patch.object(
            watch_repositories, "build_opener", return_value=FakeOpener()
        ), self.assertRaisesRegex(watch_repositories.GitHubAPIError, "download size limit"):
            watch_repositories.request_bytes("/repos/acme/project/actions/jobs/1/logs", "token")
        self.assertLessEqual(response.offset, 9)

    def test_fetch_commit_comparison_returns_changed_files_and_bounded_redacted_patch(self):
        patch_text = "diff --git a/app.py b/app.py\n+GITHUB_TOKEN=" + "ghp_" + "A" * 36 + "\n" + ("+line\n" * 1000)
        pages = [
            {"status": "ahead", "html_url": "https://example.test/compare/base...head",
             "ahead_by": 2, "behind_by": 0, "total_commits": 2,
             "files": [{"filename": "app.py", "status": "modified", "additions": 401,
                        "deletions": 1, "changes": 402, "blob_url": "https://example.test/blob/app",
                        "raw_url": "https://example.test/raw/app", "patch": patch_text}]},
        ]
        with patch.object(watch_repositories, "request_json", side_effect=pages) as request:
            comparison = watch_repositories.fetch_commit_comparison("acme/project", "token", "base", "head")
        self.assertEqual(comparison["url"], "https://example.test/compare/base...head")
        self.assertEqual(comparison["files_status"], "complete")
        self.assertEqual(comparison["files"][0]["filename"], "app.py")
        self.assertNotIn("ghp_", comparison["files"][0]["patch"])
        self.assertIn("[REDACTED]", comparison["files"][0]["patch"])
        self.assertIn("patch excerpt truncated", comparison["files"][0]["patch"])
        self.assertIn("base...head", request.call_args.args[0])

    def test_fetch_commit_comparison_preserves_commit_metadata(self):
        payload = {
            "status": "ahead", "html_url": "https://example.test/compare/base...head",
            "ahead_by": 1, "behind_by": 0, "total_commits": 1,
            "commits": [{
                "sha": "abc123", "html_url": "https://example.test/commit/abc123",
                "commit": {
                    "message": "Fix worker regression",
                    "author": {"name": "Contributor", "date": "2026-12-07T09:00:00Z"},
                    "committer": {"date": "2026-12-07T09:01:00Z"},
                },
            }],
            "files": [{"filename": "src/worker.py", "status": "modified",
                       "additions": 2, "deletions": 1, "changes": 3}],
        }
        with patch.object(watch_repositories, "request_json", return_value=payload):
            comparison = watch_repositories.fetch_commit_comparison("acme/project", "token", "base", "head")
        self.assertEqual(comparison["commits_status"], "complete")
        self.assertEqual(comparison["commits"][0]["sha"], "abc123")
        self.assertEqual(comparison["commits"][0]["message"], "Fix worker regression")
        self.assertEqual(comparison["commits"][0]["author_date"], "2026-12-07T09:00:00Z")

    def test_changed_file_candidates_rank_only_exact_failed_log_path_overlaps(self):
        logs = [{
            "job": "unit-tests", "step": "pytest",
            "excerpt": 'File "/home/runner/work/project/project/src/worker.py", line 27, in run\\n'
                       'File "/home/runner/work/project/project/src/worker.py", line 31, in run\\n',
        }]
        changed = [
            {"filename": "src/other.py"},
            {"filename": "src/worker.py"},
            {"filename": "src/unused.py"},
        ]
        result = watch_repositories.rank_changed_file_candidates(changed, logs, "acme/project")
        self.assertEqual(result["status"], "ranked_candidates_available")
        self.assertEqual([item["filename"] for item in result["ranked_candidates"]], ["src/worker.py"])
        self.assertEqual(result["ranked_candidates"][0]["matched_reference_count"], 2)
        self.assertEqual(
            [item["filename"] for item in result["unranked_changed_files"]],
            ["src/other.py", "src/unused.py"],
        )
        self.assertFalse(result["causality_established"])

    def test_extract_source_locations_normalizes_runner_paths_and_rejects_outside_paths(self):
        excerpts = [{
            "job": "tests", "step": "pytest",
            "excerpt": (
                'File "/home/runner/work/project/project/src/module.py", line 27, in run\n'
                '  at handler (/home/runner/work/project/project/web/app.ts:91:4)\n'
                'File "/etc/passwd", line 1, in open\n'
                'File "../../outside.py", line 8, in escape\n'
            ),
        }]
        locations = watch_repositories.extract_source_locations(excerpts, "acme/project")
        self.assertEqual([(item["path"], item["line"]) for item in locations], [
            ("src/module.py", 27), ("web/app.ts", 91),
        ])

    def test_fetch_source_contexts_reads_file_at_failed_sha_and_links_exact_line(self):
        import base64
        source = "\n".join(f"line {number}" for number in range(1, 31))
        payload = {
            "encoding": "base64", "size": len(source),
            "content": base64.b64encode(source.encode()).decode(),
            "html_url": "https://github.com/acme/project/blob/failed/src/module.py",
        }
        excerpts = [{"job": "tests", "step": "pytest",
                     "excerpt": 'File "/home/runner/work/project/project/src/module.py", line 15, in run'}]
        with patch.object(watch_repositories, "request_json", return_value=payload) as request:
            contexts = watch_repositories.fetch_source_contexts("acme/project", "token", "failed-sha", excerpts)
        self.assertEqual(request.call_args.args[0], "/repos/acme/project/contents/src/module.py")
        self.assertEqual(request.call_args.args[2], {"ref": "failed-sha"})
        self.assertEqual(contexts[0]["line"], 15)
        self.assertEqual(contexts[0]["start_line"], 7)
        self.assertEqual(contexts[0]["end_line"], 23)
        self.assertIn("#L15", contexts[0]["source_url"])
        self.assertIn("15: line 15", contexts[0]["excerpt"])
        self.assertEqual(contexts[0]["source_analysis"]["status"], "syntax_error")

    def test_fetch_test_candidates_matches_module_filename_conventions(self):
        tree = {"truncated": False, "tree": [
            {"type": "blob", "path": "src/worker.py"},
            {"type": "blob", "path": "tests/test_worker.py"},
            {"type": "blob", "path": "tests/worker_test.py"},
            {"type": "blob", "path": "tests/test_other.py"},
            {"type": "blob", "path": "tests/pkg/test_service.py"},
            {"type": "blob", "path": "README.md"},
        ]}
        with patch.object(watch_repositories, "request_json", return_value=tree) as request:
            result = watch_repositories.fetch_test_candidates(
                "acme/project", "token", "failed-sha", [{"filename": "src/worker.py"}],
            )
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["python_test_file_count"], 4)
        self.assertEqual({item["test_file"] for item in result["matches"]}, {
            "tests/test_worker.py", "tests/worker_test.py",
        })
        self.assertEqual(result["execution"], "not_executed")
        with patch.object(watch_repositories, "request_json", return_value=tree):
            nested = watch_repositories.fetch_test_candidates(
                "acme/project", "token", "failed-sha", [{"filename": "src/pkg/service.py"}],
            )
        self.assertIn("tests/pkg/test_service.py", {item["test_file"] for item in nested["matches"]})
        self.assertEqual(request.call_args.args[0], "/repos/acme/project/git/trees/failed-sha")

    def test_fetch_test_candidates_marks_truncated_repository_tree(self):
        tree = {"truncated": True, "tree": [{"type": "blob", "path": "tests/test_worker.py"}]}
        with patch.object(watch_repositories, "request_json", return_value=tree):
            result = watch_repositories.fetch_test_candidates(
                "acme/project", "token", "failed-sha", [{"filename": "worker.py"}],
            )
        self.assertEqual(result["status"], "partial_tree")
        self.assertTrue(result["tree_truncated"])

    def test_build_ci_incident_includes_diff_from_previous_success_to_failure(self):
        run = {"id": 42, "workflow_id": 5, "name": "CI", "head_branch": "main",
               "head_sha": "failed-sha", "created_at": "2026-12-07T10:00:00Z",
               "html_url": "https://example.test/run/42"}
        previous = {"run_id": 41, "head_sha": "good-sha", "url": "https://example.test/run/41"}
        comparison = {"url": "https://example.test/compare/good...failed", "files_status": "complete",
                      "files": [{"filename": "src/worker.py", "patch": None}]}
        with patch.object(watch_repositories, "fetch_workflow_jobs", return_value=[]), patch.object(
            watch_repositories, "fetch_previous_successful_run", return_value=previous
        ), patch.object(watch_repositories, "fetch_commit_comparison", return_value=comparison) as compare, patch.object(
            watch_repositories, "fetch_test_candidates", return_value={"status": "complete", "matches": []}
        ):
            incident = watch_repositories.build_ci_incident("acme/project", "token", run)
        compare.assert_called_once_with("acme/project", "token", "good-sha", "failed-sha")
        self.assertEqual(incident["commit_comparison"], comparison)
        self.assertEqual(incident["commit_comparison_status"], "complete")
        self.assertEqual(incident["test_candidate_status"], "complete")

    def test_build_ci_incident_reports_commit_diff_failure_without_losing_prior_run(self):
        run = {"id": 42, "workflow_id": 5, "head_sha": "failed-sha", "created_at": "2026-12-07T10:00:00Z"}
        previous = {"run_id": 41, "head_sha": "good-sha", "url": "https://example.test/run/41"}
        with patch.object(watch_repositories, "fetch_workflow_jobs", return_value=[]), patch.object(
            watch_repositories, "fetch_previous_successful_run", return_value=previous
        ), patch.object(
            watch_repositories, "fetch_commit_comparison",
            side_effect=watch_repositories.GitHubAPIError("compare unavailable"),
        ):
            incident = watch_repositories.build_ci_incident("acme/project", "token", run)
        self.assertEqual(incident["previous_successful_run"], previous)
        self.assertEqual(incident["commit_comparison_status"], "failed")
        self.assertTrue(any("commit diff since previous success" in error for error in incident["evidence_errors"]))

    def test_build_ci_incident_marks_partial_when_one_failed_job_log_is_unavailable(self):
        jobs = [
            {
                "id": 101, "name": "unit-tests", "conclusion": "failure",
                "steps": [{"name": "Run tests", "conclusion": "failure"}],
            },
            {
                "id": 102, "name": "lint", "conclusion": "failure",
                "steps": [{"name": "Run lint", "conclusion": "failure"}],
            },
        ]
        run = {
            "id": 42, "workflow_id": 5, "name": "CI", "head_branch": "main",
            "head_sha": "abc123", "created_at": "2026-12-07T10:00:00Z",
            "html_url": "https://example.test/run/42", "conclusion": "failure",
        }
        available_excerpt = {
            "job": "unit-tests", "step": "Run tests", "file": "unit-tests.log",
            "excerpt": "AssertionError", "status": "available", "redaction_status": "best_effort",
        }
        with patch.object(watch_repositories, "fetch_workflow_jobs", return_value=jobs), patch.object(
            watch_repositories, "request_bytes", side_effect=[b"archive", watch_repositories.GitHubAPIError("log unavailable")]
        ), patch.object(
            watch_repositories, "extract_failed_log_excerpts", return_value=[available_excerpt]
        ), patch.object(watch_repositories, "fetch_previous_successful_run", return_value=None):
            incident = watch_repositories.build_ci_incident("acme/project", "token", run)

        self.assertEqual(incident["logs_status"], "partial")
        self.assertEqual(len(incident["log_excerpts"]), 1)
        self.assertTrue(any("logs for job lint" in error for error in incident["evidence_errors"]))
        self.assertEqual(
            incident["regression_attribution_status"],
            "insufficient_history_no_prior_successful_run",
        )
        self.assertEqual(incident["regression_file_candidates"]["ranked_candidates"], [])

    def test_previous_successful_run_matches_same_workflow_and_branch_before_failure(self):
        failed = {"id": 9, "workflow_id": 4, "head_branch": "main", "created_at": "2026-12-07T12:00:00Z"}
        payload = {"workflow_runs": [
            {"id": 10, "conclusion": "success", "created_at": "2026-12-07T13:00:00Z", "html_url": "later"},
            {"id": 8, "conclusion": "success", "created_at": "2026-12-07T11:00:00Z", "head_sha": "abc", "head_branch": "main", "html_url": "prior"},
        ]}
        with patch.object(watch_repositories, "request_json", return_value=payload) as request:
            previous = watch_repositories.fetch_previous_successful_run("acme/project", "token", failed)
        self.assertEqual(previous["run_id"], 8)
        self.assertEqual(previous["url"], "prior")
        self.assertEqual(request.call_args.args[0], "/repos/acme/project/actions/workflows/4/runs")

    def test_ci_alert_targets_only_configured_recipient_and_contains_evidence_links(self):
        event = {
            "repository": "acme/project", "url": "https://example.test/run/7",
            "summary": {"workflow": "CI", "incident": {
                "run_id": 7, "workflow": "CI", "run_url": "https://example.test/run/7",
                "branch": "main", "head_sha": "abc123",
                "failed_jobs": [{"name": "tests", "url": "https://example.test/job/8",
                                  "failed_steps": [{"name": "unit tests"}]}],
                "previous_successful_run": {"url": "https://example.test/run/6"},
            }},
        }
        message = watch_repositories.format_ci_alert("1HazyOne707", event)
        self.assertIn("@1HazyOne707", message)
        self.assertIn("https://example.test/run/7", message)
        self.assertIn("https://example.test/run/6", message)

    def test_ci_alert_dry_run_previews_without_sending(self):
        events = [{"kind": "workflow_failure", "summary": {"incident": {"run_id": 42}}}]
        with patch.object(watch_repositories, "create_issue_comment") as send:
            deliveries = watch_repositories.deliver_ci_alerts(
                events, "token", "acme/project", 6, "acme", True
            )
        send.assert_not_called()
        self.assertEqual(deliveries[0]["status"], "dry_run")
        self.assertIn("@acme", deliveries[0]["preview"])

    def test_ci_alert_delivery_failure_is_reported_without_dropping_incident(self):
        events = [{"kind": "workflow_failure", "summary": {"incident": {"run_id": 42}}}]
        with patch.object(
            watch_repositories, "create_issue_comment",
            side_effect=watch_repositories.GitHubAPIError("HTTP 403: forbidden"),
        ):
            deliveries = watch_repositories.deliver_ci_alerts(
                events, "token", "acme/project", 6, "acme", False
            )
        self.assertEqual(len(events), 1)
        self.assertEqual(deliveries[0]["status"], "failed")
        self.assertIn("HTTP 403", deliveries[0]["error"])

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
        ), patch.object(watch_repositories, "build_ci_incident", return_value={"run_id": 40, "jobs_status": "retrieved"}):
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

    def test_incident_artifact_index_maps_run_to_report_artifact_and_expires_old_entries(self):
        now = watch_repositories.utc_now()
        old = (now - timedelta(days=31)).isoformat()
        state = {
            "incident_index": {
                "acme/old#1": {
                    "repository": "acme/old", "run_id": "1", "watcher_run_id": "10",
                    "artifact_name": "repository-activity-10", "observed_at": old,
                }
            }
        }
        events = [
            {
                "repository": "acme/project", "kind": "workflow_failure", "id": 42,
                "summary": {"incident": {"run_id": 42}},
            },
            {"repository": "acme/project", "kind": "issue", "id": 7, "summary": {}},
        ]

        watch_repositories.record_incident_artifact_index(state, events, "98765", now)

        self.assertNotIn("acme/old#1", state["incident_index"])
        self.assertEqual(
            state["incident_index"]["acme/project#42"],
            {
                "repository": "acme/project", "run_id": "42", "watcher_run_id": "98765",
                "artifact_name": "repository-activity-98765", "observed_at": now.isoformat(),
            },
        )
        self.assertEqual(len(state["incident_index"]), 1)

    def test_incident_artifact_index_does_not_write_without_a_workflow_run_id(self):
        state = {"incident_index": {}}
        events = [{
            "repository": "acme/project", "kind": "workflow_failure", "id": 42,
            "summary": {"incident": {"run_id": 42}},
        }]

        watch_repositories.record_incident_artifact_index(state, events, "", watch_repositories.utc_now())

        self.assertEqual(state["incident_index"], {})

    def test_main_persists_incident_index_and_watcher_identity_in_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_file = root / "watcher-state.json"
            output_dir = root / "watcher-report"
            args = SimpleNamespace(
                owner="acme", repositories=None, lookback_hours=24,
                state_file=state_file, output_dir=output_dir,
            )
            event = {
                "repository": "acme/project", "kind": "workflow_failure", "id": 42,
                "updated_at": "2026-12-07T10:02:00Z", "occurred_at": "2026-12-07T10:00:00Z",
                "url": "https://example.test/run/42",
                "summary": {
                    "name": "CI", "status": "completed", "conclusion": "failure",
                    "branch": "main", "event": "push",
                    "incident": {
                        "run_id": 42, "workflow_id": 5, "workflow": "CI",
                        "jobs_status": "retrieved", "logs_status": "retrieved",
                        "failed_jobs": [], "log_excerpts": [],
                        "previous_successful_run": None, "evidence_errors": [],
                    },
                },
            }
            with patch.dict(os.environ, {"GITHUB_TOKEN": "test-token", "GITHUB_RUN_ID": "98765"}), patch.object(
                watch_repositories, "parse_args", return_value=args
            ), patch.object(
                watch_repositories, "discover_repositories",
                return_value=([{"full_name": "acme/project"}], "public_owner_fallback"),
            ), patch.object(
                watch_repositories, "scan_repository", return_value=([event], [], [], True)
            ):
                result = watch_repositories.main()

            state = json.loads(state_file.read_text(encoding="utf-8"))
            report = json.loads((output_dir / "watch-report.json").read_text(encoding="utf-8"))
            self.assertEqual(result, 0)
            self.assertEqual(state["schema_version"], "1.1")
            self.assertEqual(
                state["incident_index"]["acme/project#42"]["artifact_name"],
                "repository-activity-98765",
            )
            self.assertEqual(report["schema_version"], "1.1")
            self.assertEqual(report["watcher_run_id"], "98765")
            self.assertEqual(report["artifact_retention_days"], 30)

    def test_fetch_source_contexts_adds_static_python_structure_analysis(self):
        import base64
        source = "import pathlib\n\nclass Worker:\n    def run(self):\n        return pathlib.Path('.')\n"
        payload = {"encoding": "base64", "size": len(source),
                   "content": base64.b64encode(source.encode()).decode()}
        excerpts = [{"job": "tests", "step": "pytest",
                     "excerpt": 'File "/home/runner/work/project/project/src/worker.py", line 5, in run'}]
        with patch.object(watch_repositories, "request_json", return_value=payload):
            contexts = watch_repositories.fetch_source_contexts("acme/project", "token", "failed-sha", excerpts)
        analysis = contexts[0]["source_analysis"]
        self.assertEqual(analysis["status"], "parsed")
        self.assertEqual([scope["name"] for scope in analysis["scope"]], ["Worker", "run"])
        self.assertEqual(analysis["execution"], "not_executed")

    def test_fetch_source_contexts_includes_complete_test_and_fixture_scopes(self):
        import base64
        source = (
            "def make_packet():\n"
            "    return {\"state\": \"open\"}\n\n"
            "def test_failure():\n"
            "    packet = make_packet()\n"
            "    assert packet[\"state\"] == \"closed\"\n"
        )
        payload = {"encoding": "base64", "size": len(source),
                   "content": base64.b64encode(source.encode()).decode()}
        excerpts = [{"job": "tests", "step": "pytest",
                     "excerpt": 'File "/home/runner/work/project/project/tests/test_sample.py", line 5, in test_failure'}]
        with patch.object(watch_repositories, "request_json", return_value=payload):
            contexts = watch_repositories.fetch_source_contexts(
                "acme/project", "token", "failed-sha", excerpts,
            )
        self.assertEqual(contexts[0]["context_role"], "test_fixture")
        self.assertEqual(
            [item["name"] for item in contexts[0]["scope_contexts"]["symbols"]],
            ["test_failure", "make_packet"],
        )
        self.assertIn("return {", contexts[0]["scope_contexts"]["symbols"][1]["excerpt"])

    def test_fetch_source_contexts_resolves_fixture_from_applicable_conftest(self):
        import base64
        test_source = "def test_failure(database):\n    assert database\n"
        conftest_source = "import pytest\n@pytest.fixture\ndef database():\n    return build_database()\n\ndef build_database():\n    return object()\n"
        def payload(source):
            return {
                "encoding": "base64", "size": len(source),
                "content": base64.b64encode(source.encode()).decode(),
            }
        def fake_request(path, token, params=None):
            if path.endswith("/tests/test_sample.py"):
                return payload(test_source)
            if path.endswith("/tests/conftest.py"):
                return payload(conftest_source)
            raise watch_repositories.GitHubAPIError("HTTP 404: Not Found")
        excerpts = [{"job": "tests", "step": "pytest",
                     "excerpt": 'File "/home/runner/work/project/project/tests/test_sample.py", line 2, in test_failure'}]
        with patch.object(watch_repositories, "request_json", side_effect=fake_request):
            contexts = watch_repositories.fetch_source_contexts(
                "acme/project", "token", "failed-sha", excerpts,
            )
        self.assertEqual(contexts[0]["fixture_context_status"], "retrieved")
        fixtures = contexts[0]["fixture_contexts"]["symbols"]
        self.assertEqual(
            [item["fixture_name"] for item in fixtures if item["symbol_role"] == "fixture"],
            ["database"],
        )
        self.assertIn("tests/conftest.py", [item["path"] for item in fixtures])
        self.assertIn("def build_database", "\n".join(item["excerpt"] for item in fixtures))

    def test_fetch_source_contexts_redacts_secrets_in_complete_scope_contexts(self):
        import base64
        secret_token = "ghp_" + "S" * 36
        source = (
            "def make_packet():\n"
            f"    return {{'token': '{secret_token}'}}\n\n"
            "def test_failure():\n"
            "    packet = make_packet()\n"
            "    assert packet['token']\n"
        )
        payload = {"encoding": "base64", "size": len(source),
                   "content": base64.b64encode(source.encode()).decode()}
        excerpts = [{"job": "tests", "step": "pytest",
                     "excerpt": 'File "/home/runner/work/project/project/tests/test_sample.py", line 5, in test_failure'}]
        with patch.object(watch_repositories, "request_json", return_value=payload):
            contexts = watch_repositories.fetch_source_contexts(
                "acme/project", "token", "failed-sha", excerpts,
            )
        scope_symbols = contexts[0]["scope_contexts"]["symbols"]
        combined_scope_excerpt = "\n".join(item["excerpt"] for item in scope_symbols)
        self.assertNotIn(secret_token, combined_scope_excerpt)
        self.assertIn("[REDACTED]", combined_scope_excerpt)
        self.assertIn("make_packet", [item["name"] for item in scope_symbols])

    def test_fetch_implementation_contexts_follows_test_calls_into_changed_module(self):
        import base64
        source = (
            "def build_record(packet):\n"
            "    return _classify(packet)\n\n"
            "def _classify(packet):\n"
            "    return _normalize(packet)\n\n"
            "def _normalize(packet):\n"
            "    return packet.get(\"state\")\n"
        )
        payload = {"encoding": "base64", "size": len(source),
                   "content": base64.b64encode(source.encode()).decode(),
                   "html_url": "https://github.com/acme/project/blob/failed/src/triage.py"}
        test_contexts = [{"source_analysis": {
            "scope": [{"name": "test_failure"}],
            "calls_in_innermost_scope": [{"name": "build_record"}],
        }}]
        with patch.object(watch_repositories, "request_json", return_value=payload) as request:
            contexts = watch_repositories.fetch_implementation_contexts(
                "acme/project", "token", "failed-sha",
                [{"filename": "src/triage.py", "status": "modified"}], test_contexts,
            )
        request.assert_called_once()
        self.assertEqual(contexts[0]["context_role"], "production_implementation")
        self.assertEqual(
            [item["name"] for item in contexts[0]["symbols"]],
            ["build_record", "_classify", "_normalize"],
        )

    def test_build_ci_incident_uses_pull_request_base_when_no_prior_success_exists(self):
        run = {"id": 42, "workflow_id": 5, "head_sha": "failed-sha",
               "head_branch": "feature", "created_at": "2026-12-07T10:00:00Z"}
        comparison = {"files_status": "complete", "files": [
            {"filename": "src/triage.py", "status": "modified"},
            {"filename": "tests/test_triage.py", "status": "modified"},
        ]}
        test_contexts = [{"path": "tests/test_triage.py", "context_role": "test_fixture",
                          "source_analysis": {"scope": [{"name": "test_failure"}],
                          "calls_in_innermost_scope": [{"name": "build_record"}]}}]
        implementation_contexts = [{"path": "src/triage.py", "symbols": [{"name": "build_record"}]}]
        failed_job = {"id": 7, "name": "tests", "conclusion": "failure",
                      "steps": [{"name": "pytest", "number": 2, "conclusion": "failure"}]}
        with patch.object(watch_repositories, "fetch_workflow_jobs", return_value=[failed_job]), patch.object(
            watch_repositories, "request_bytes", return_value=b"failed log"
        ), patch.object(
            watch_repositories, "extract_failed_log_excerpts",
            return_value=[{"job": "tests", "step": "pytest", "excerpt": "failed", "status": "available"}],
        ), patch.object(
            watch_repositories, "fetch_previous_successful_run", return_value=None
        ), patch.object(
            watch_repositories, "fetch_pull_request_base_for_commit",
            return_value={"number": 56, "url": "https://github.com/acme/project/pull/56", "base_sha": "base-sha"},
        ), patch.object(
            watch_repositories, "fetch_commit_comparison", return_value=comparison
        ) as compare, patch.object(
            watch_repositories, "fetch_test_candidates", return_value={"status": "complete", "matches": []}
        ), patch.object(
            watch_repositories, "fetch_source_contexts", return_value=test_contexts
        ), patch.object(
            watch_repositories, "fetch_implementation_contexts", return_value=implementation_contexts
        ):
            incident = watch_repositories.build_ci_incident("acme/project", "token", run)
        compare.assert_called_once_with("acme/project", "token", "base-sha", "failed-sha")
        self.assertEqual(incident["comparison_basis"], "pull_request_base_at_collection_time")
        self.assertEqual(incident["pull_request_context_status"], "retrieved")
        self.assertEqual(incident["source_contexts"][0]["context_role"], "test_fixture")
        self.assertEqual(incident["implementation_context_status"], "retrieved")
        self.assertEqual(incident["implementation_contexts"], implementation_contexts)

    def test_report_markdown_renders_commit_diff_and_source_context(self):
        report = {
            "owner": "acme", "generated_at": "2026-12-07T00:00:00Z", "repository_count": 1,
            "discovery_scope": "authenticated_owner_public_only", "repositories": ["acme/project"],
            "events": [{
                "repository": "acme/project", "kind": "workflow_failure", "url": "https://example.test/run/42",
                "summary": {"name": "CI", "incident": {
                    "run_url": "https://example.test/run/42", "jobs_status": "retrieved",
                    "logs_status": "retrieved", "previous_successful_run": {"url": "https://example.test/run/41"},
                    "commit_comparison_status": "complete",
                    "commit_comparison": {"url": "https://example.test/compare/good...failed", "files": [{
                        "filename": "src/module.py", "status": "modified", "additions": 2,
                        "deletions": 1, "patch": "@@ -1 +1 @@\n-old\n+new", "patch_status": "available",
                    }]},
                    "test_candidate_status": "complete", "test_candidates": {
                        "python_test_file_count": 1, "matches": [{
                            "source_file": "src/module.py", "test_file": "tests/test_module.py",
                        }],
                    },
                    "source_context_status": "retrieved", "source_contexts": [{
                        "path": "tests/test_module.py", "line": 12, "context_role": "test_fixture",
                        "source_url": "https://github.com/acme/project/blob/failed/tests/test_module.py#L12",
                        "excerpt": "12: build_record(packet)",
                        "scope_contexts": {"status": "parsed", "symbols": [{
                            "name": "test_failure", "kind": "FunctionDef", "line": 10,
                            "end_line": 14, "excerpt": "10: def test_failure():\n12: build_record(packet)",
                        }]},
                        "fixture_context_status": "retrieved",
                        "fixture_contexts": {"status": "parsed", "symbols": [{
                            "name": "database_fixture", "fixture_name": "database",
                            "symbol_role": "fixture", "fixture_autouse": False,
                            "path": "tests/conftest.py", "source_url": "https://github.com/acme/project/blob/failed/tests/conftest.py",
                            "excerpt": "2: def database_fixture():\\n3: return object()",
                        }]},
                    }],
                    "implementation_context_status": "retrieved", "implementation_contexts": [{
                        "path": "src/module.py", "status": "parsed", "context_role": "production_implementation",
                        "source_url": "https://github.com/acme/project/blob/failed/src/module.py",
                        "symbols": [{"name": "build_record", "kind": "FunctionDef", "line": 4,
                                     "end_line": 7, "excerpt": "4: def build_record(packet):\n5: return classify(packet)"}],
                    }],
                    "failed_jobs": [], "log_excerpts": [], "evidence_errors": [],
                }},
            }], "errors": [], "warnings": [],
        }
        markdown = watch_repositories.render_markdown(report)
        self.assertIn("Commit comparison: https://example.test/compare/good...failed", markdown)
        self.assertIn("`src/module.py` (modified; +2/-1)", markdown)
        self.assertIn("```diff", markdown)
        self.assertIn("Test candidate discovery: complete", markdown)
        self.assertIn("`src/module.py` → `tests/test_module.py`", markdown)
        self.assertIn("Source context: retrieved", markdown)
        self.assertIn("#L12", markdown)
        self.assertIn("12: build_record(packet)", markdown)
        self.assertIn("Complete local scope evidence: parsed", markdown)
        self.assertIn("Cross-file pytest fixture evidence: retrieved", markdown)
        self.assertIn("tests/conftest.py", markdown)
        self.assertIn("Pytest fixture: database", markdown)
        self.assertIn("3: return object()", markdown)
        self.assertIn("Production implementation context: retrieved", markdown)
        self.assertIn("Implementation scope: `build_record`", markdown)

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
