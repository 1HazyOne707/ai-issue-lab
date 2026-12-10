from __future__ import annotations

import json
import unittest
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import patch

from scripts import engineering_dashboard as dashboard
from scripts.github_api import ScanBudget


class EngineeringDashboardTests(unittest.TestCase):
    def test_repository_allowlist_is_explicit_and_deduplicated(self):
        self.assertEqual(
            dashboard.parse_repositories("acme/one, acme/two, ACME/ONE"),
            ["acme/one", "acme/two"],
        )

    def test_repository_allowlist_rejects_missing_or_malformed_targets(self):
        for value in ("", "acme", "acme/one/extra", "https://github.com/acme/one"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dashboard.parse_repositories(value)

    def test_live_collection_freshness_is_not_confused_with_old_record_updates(self):
        record = dashboard.coverage_record(
            status="complete",
            source_mode="live",
            collected_at="2026-12-10T00:00:00Z",
            source_timestamp="2026-12-01T00:00:00Z",
            item_count=1,
            now=datetime(2026, 12, 10, tzinfo=timezone.utc),
        )
        self.assertEqual(record["freshness"]["status"], "live")
        self.assertEqual(record["freshness"]["source_age_hours"], 216)

    def test_cached_artifact_freshness_is_marked_stale_after_threshold(self):
        record = dashboard.coverage_record(
            status="complete",
            source_mode="cached_artifact",
            collected_at="2026-12-10T00:00:00Z",
            source_timestamp="2026-12-08T00:00:00Z",
            item_count=1,
            stale_after_hours=24,
            now=datetime(2026, 12, 10, tzinfo=timezone.utc),
        )
        self.assertEqual(record["freshness"]["status"], "stale")
        self.assertEqual(record["freshness"]["source_age_hours"], 48)

    def test_cached_artifact_without_timestamp_is_not_marked_fresh(self):
        record = dashboard.coverage_record(
            status="complete",
            source_mode="cached_artifact",
            collected_at="2026-12-10T00:00:00Z",
            source_timestamp=None,
            item_count=1,
            now=datetime(2026, 12, 10, tzinfo=timezone.utc),
        )
        self.assertEqual(record["freshness"]["status"], "unknown")
        self.assertIsNone(record["freshness"]["source_age_hours"])

    def test_live_issue_collection_filters_pull_requests_and_reports_coverage(self):
        payload = [
            {
                "number": 1, "title": "Bug report", "state": "open",
                "html_url": "https://github.com/acme/one/issues/1",
                "updated_at": "2026-12-09T00:00:00Z", "user": {"login": "contributor"},
            },
            {
                "number": 2, "title": "Pull request item", "state": "open",
                "pull_request": {"url": "https://api.github.com/repos/acme/one/pulls/2"},
                "html_url": "https://github.com/acme/one/pull/2",
            },
        ]
        with patch.object(dashboard, "collection", return_value=(payload, 1)):
            result = dashboard.collect_live_category("acme/one", "token", "issues", 24)
        self.assertEqual(result["coverage"]["status"], "complete")
        self.assertEqual(result["coverage"]["item_count"], 1)
        self.assertEqual(result["freshness"]["source_mode"], "live")
        self.assertEqual(result["items"][0]["number"], 1)

    def test_live_collection_preserves_partial_pages_after_api_error(self):
        error = dashboard.GitHubAPIError("HTTP 502: upstream unavailable")
        error.partial_items = [{"number": 1, "title": "Known issue", "state": "open"}]
        error.pages_collected = 1
        error.next_page = 2
        with patch.object(dashboard, "collection", side_effect=error):
            result = dashboard.collect_live_category("acme/one", "token", "issues", 24)
        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertEqual(result["coverage"]["next_page"], 2)
        self.assertEqual(result["coverage"]["item_count"], 1)

    def test_ci_category_is_explicitly_a_live_recent_runs_snapshot(self):
        payload = {
            "total_count": 240,
            "workflow_runs": [{
                "id": 9, "name": "CI", "status": "completed", "conclusion": "success",
                "head_branch": "main", "event": "push",
                "created_at": "2026-12-09T00:00:00Z",
                "updated_at": "2026-12-09T00:10:00Z",
                "html_url": "https://github.com/acme/one/actions/runs/9",
            }],
        }
        with patch.object(dashboard, "request_json", return_value=payload):
            result = dashboard.collect_ci_snapshot("acme/one", "token", 24)
        self.assertEqual(result["coverage"]["status"], "snapshot")
        self.assertEqual(result["freshness"]["source_mode"], "live")
        self.assertEqual(result["scope"], "latest_20_workflow_runs")
        self.assertEqual(result["total_count_reported"], 240)

    def test_artifact_download_rejects_declared_oversized_archive_before_reading(self):
        class FakeResponse:
            headers = {"Content-Length": "100"}
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, _size):
                raise AssertionError("oversized response must not be read")

        with patch.object(dashboard, "open_response_with_rate_limit_retry", return_value=FakeResponse()):
            with self.assertRaises(dashboard.GitHubAPIError):
                dashboard.request_bytes("/repos/acme/one/actions/artifacts/1/zip", "token", 10)

    def test_artifact_download_enforces_streamed_size_without_content_length(self):
        class FakeResponse:
            headers = {}
            def __init__(self):
                self.chunks = iter([b"123456", b"789"])
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, _size):
                return next(self.chunks, b"")

        with patch.object(dashboard, "open_response_with_rate_limit_retry", return_value=FakeResponse()):
            with self.assertRaises(dashboard.GitHubAPIError):
                dashboard.request_bytes("/repos/acme/one/actions/artifacts/1/zip", "token", 8)

    def test_watcher_artifact_zip_is_read_without_extracting_to_disk(self):
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("watch-report.json", json.dumps({
                "schema_version": "1.2", "scan_status": "complete", "events": [],
            }))
        report = dashboard.read_watcher_report(buffer.getvalue())
        self.assertEqual(report["scan_status"], "complete")
        self.assertEqual(report["events"], [])

    def test_typed_findings_keep_source_links_validation_and_stale_artifact_state(self):
        finding = {
            "finding_id": "finding_abc",
            "finding_type": "hypothesis",
            "claim": "Changed file paths overlap failed log source locations.",
            "confidence": {"level": "medium", "basis": "exact path overlap"},
            "evidence_refs": ["ev_123"],
            "limitations": ["Path overlap is not causal proof."],
        }
        bundle = {
            "schema_version": "1.0",
            "evidence": [{
                "evidence_id": "ev_123",
                "kind": "failed_workflow_log_source_location",
                "source": {
                    "workflow_run_url": "https://github.com/acme/one/actions/runs/42",
                    "path": "src/worker.py",
                    "line": 17,
                },
                "status": "available",
            }],
            "observations": [],
            "interpretations": [finding],
            "recommendations": [],
            "evaluations": [{
                "finding_id": "finding_abc",
                "status": "qualified",
                "causality_established": "false",
            }],
        }
        report = {
            "schema_version": "1.2",
            "scan_status": "complete",
            "events": [{
                "repository": "acme/one",
                "url": "https://github.com/acme/one/actions/runs/42",
                "summary": {"incident": {
                    "finding_bundle": bundle,
                    "head_sha": "a" * 40,
                    "run_url": "https://github.com/acme/one/actions/runs/42",
                }},
            }],
        }
        artifact = {
            "name": "repository-activity-77",
            "created_at": "2026-12-08T00:00:00Z",
            "workflow_run": {"id": 77},
        }
        findings, metadata = dashboard.extract_typed_findings(
            report,
            "acme/one",
            artifact,
            stale_after_hours=24,
            now=datetime(2026, 12, 10, tzinfo=timezone.utc),
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["source_mode"], "cached_artifact")
        self.assertEqual(findings[0]["freshness_status"], "stale")
        self.assertEqual(findings[0]["validation_status"], "qualified")
        self.assertFalse(findings[0]["causality_established"])
        self.assertEqual(findings[0]["source_url"], "https://github.com/acme/one/actions/runs/42")
        self.assertEqual(findings[0]["evidence_links"][0]["path"], "src/worker.py")
        self.assertEqual(findings[0]["evidence_links"][0]["line"], 17)
        self.assertEqual(
            findings[0]["evidence_links"][0]["url"],
            f"https://github.com/acme/one/blob/{'a' * 40}/src/worker.py#L17",
        )
        self.assertEqual(
            findings[0]["artifact_run_url"],
            "https://github.com/acme/one/actions/runs/77",
        )
        self.assertEqual(metadata["coverage_status"], "complete")
        self.assertEqual(metadata["freshness_status"], "stale")

    def test_malformed_individual_finding_downgrades_bundle_coverage(self):
        report = {
            "schema_version": "1.2",
            "scan_status": "complete",
            "events": [{
                "repository": "acme/one",
                "summary": {"incident": {"finding_bundle": {
                    "schema_version": "1.0",
                    "evidence": [],
                    "observations": [{
                        "finding_id": "bad",
                        "finding_type": "observation",
                        "claim": "Malformed reference.",
                        "confidence": {"level": "low"},
                        "evidence_refs": ["missing-evidence"],
                        "limitations": [],
                    }],
                    "interpretations": [],
                    "recommendations": [],
                    "evaluations": [],
                }}},
            }],
        }
        findings, metadata = dashboard.extract_typed_findings(
            report,
            "acme/one",
            {"name": "repository-activity-1", "created_at": "2026-12-10T00:00:00Z"},
            stale_after_hours=24,
        )
        self.assertEqual(findings, [])
        self.assertEqual(metadata["coverage_status"], "invalid_bundle")
        self.assertEqual(metadata["invalid_finding_count"], 1)

    def test_malformed_finding_bundle_is_reported_not_interpreted(self):
        report = {
            "schema_version": "1.2",
            "scan_status": "complete",
            "events": [{
                "repository": "acme/one",
                "summary": {"incident": {"finding_bundle": {
                    "schema_version": "1.0",
                    "evidence": None,
                    "observations": [],
                    "interpretations": [],
                    "recommendations": [],
                    "evaluations": [],
                }}},
            }],
        }
        findings, metadata = dashboard.extract_typed_findings(
            report,
            "acme/one",
            {"name": "repository-activity-1", "created_at": "2026-12-10T00:00:00Z"},
            stale_after_hours=24,
        )
        self.assertEqual(findings, [])
        self.assertEqual(metadata["coverage_status"], "invalid_bundle")
        self.assertEqual(metadata["invalid_bundle_count"], 1)

    def test_agent_findings_category_reads_latest_watcher_artifact_as_cached_data(self):
        bundle = {
            "schema_version": "1.0",
            "evidence": [{
                "evidence_id": "ev_1",
                "kind": "failed_workflow_log_source_location",
                "source": {"workflow_run_url": "https://github.com/acme/one/actions/runs/10"},
                "status": "available",
            }],
            "observations": [{
                "finding_id": "finding_1",
                "finding_type": "observation",
                "claim": "A failed workflow run was observed.",
                "confidence": {"level": "high", "basis": "workflow run metadata"},
                "evidence_refs": ["ev_1"],
                "limitations": [],
            }],
            "interpretations": [],
            "recommendations": [],
            "evaluations": [{
                "finding_id": "finding_1",
                "status": "supported",
                "causality_established": False,
            }],
        }
        report = {
            "schema_version": "1.2",
            "scan_status": "complete",
            "events": [{
                "repository": "acme/one",
                "url": "https://github.com/acme/one/actions/runs/10",
                "summary": {"incident": {"finding_bundle": bundle}},
            }],
        }
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("watch-report.json", json.dumps(report))
        artifact = {
            "id": 5,
            "name": "repository-activity-5",
            "created_at": dashboard.utc_now().isoformat(),
            "workflow_run": {"id": 5},
        }
        with patch.object(dashboard, "find_latest_watcher_artifact", return_value=artifact), patch.object(
            dashboard, "request_bytes", return_value=buffer.getvalue(),
        ):
            result = dashboard.collect_agent_findings("acme/one", "token", 24)
        self.assertEqual(result["coverage"]["status"], "complete")
        self.assertEqual(result["freshness"]["source_mode"], "cached_artifact")
        self.assertEqual(result["freshness"]["status"], "cached_fresh")
        self.assertEqual(result["items"][0]["finding_id"], "finding_1")

    def test_unsupported_finding_bundle_schema_is_not_silently_interpreted(self):
        report = {
            "schema_version": "1.2",
            "scan_status": "complete",
            "events": [{
                "repository": "acme/one",
                "summary": {"incident": {"finding_bundle": {"schema_version": "2.0"}}},
            }],
        }
        findings, metadata = dashboard.extract_typed_findings(
            report,
            "acme/one",
            {"name": "repository-activity-1", "created_at": "2026-12-10T00:00:00Z"},
            stale_after_hours=24,
        )
        self.assertEqual(findings, [])
        self.assertEqual(metadata["coverage_status"], "unsupported_schema")

    def test_private_repository_is_never_included_in_public_dashboard(self):
        with patch.object(
            dashboard, "request_json",
            return_value={"full_name": "acme/private", "private": True},
        ) as request, patch.object(dashboard, "collect_live_category") as live:
            result = dashboard.collect_repository("acme/private", "token", 24)
        self.assertIsNone(result["repository"])
        self.assertEqual(result["status"], "skipped_private_or_visibility_unknown")
        self.assertEqual(result["categories"], {})
        request.assert_called_once()
        live.assert_not_called()
        self.assertNotIn("acme/private", json.dumps(result))

    def test_dashboard_processes_only_explicit_targets_and_reports_deferred_inputs(self):
        budget = ScanBudget(
            max_requests=20, max_pages=20, max_repositories=1, max_elapsed_seconds=30,
        )
        public_record = {
            "repository": {"full_name": "acme/one", "url": "https://github.com/acme/one"},
            "status": "complete",
            "categories": {},
        }
        with patch.object(dashboard, "collect_repository", return_value=public_record) as collect:
            result = dashboard.collect_dashboard(
                ["acme/one", "acme/two"], "token", 24, budget,
            )
        collect.assert_called_once_with("acme/one", "token", 24)
        self.assertEqual(result["authorized_repository_count"], 2)
        self.assertEqual(result["processed_repository_count"], 1)
        self.assertEqual(result["deferred_input_positions"], [2])
        self.assertEqual(result["scope"]["repository_selection"], "explicit_allowlist_only")

    def test_html_escapes_untrusted_titles_and_rejects_non_github_links(self):
        category = {
            "items": [{
                "number": 7,
                "title": "<script>alert(1)</script>",
                "url": "javascript:alert(1)",
                "state": "open",
            }],
            "coverage": {"status": "complete", "item_count": 1},
            "freshness": {
                "source_mode": "live", "status": "live", "source_age_hours": 0,
            },
            "source_url": "https://github.com/acme/one/issues",
        }
        dashboard_data = {
            "generated_at": "2026-12-10T00:00:00Z",
            "authorized_repository_count": 1,
            "processed_repository_count": 1,
            "deferred_input_positions": [],
            "budget": {"used": {}},
            "repositories": [{
                "repository": {
                    "full_name": "acme/one",
                    "url": "https://github.com/acme/one",
                },
                "status": "complete",
                "categories": {"issues": category},
            }],
        }
        rendered = dashboard.render_html(dashboard_data)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
        self.assertNotIn("javascript:alert(1)", rendered)

    def test_markdown_report_includes_coverage_and_source_modes(self):
        category = {
            "items": [],
            "coverage": {"status": "partial", "item_count": 0, "next_page": 2, "error": "budget"},
            "freshness": {
                "source_mode": "live", "status": "live", "source_age_hours": 0,
            },
            "source_url": "https://github.com/acme/one/issues",
        }
        data = {
            "generated_at": "2026-12-10T00:00:00Z",
            "authorized_repository_count": 1,
            "processed_repository_count": 1,
            "deferred_input_positions": [],
            "budget": {"used": {"requests": 2}},
            "repositories": [{
                "repository": {"full_name": "acme/one", "url": "https://github.com/acme/one"},
                "status": "partial",
                "categories": {"issues": category},
            }],
        }
        rendered = dashboard.render_markdown(data)
        self.assertIn("Coverage: partial", rendered)
        self.assertIn("Source mode: live", rendered)
        self.assertIn("Next page deferred: 2", rendered)


if __name__ == "__main__":
    unittest.main()
