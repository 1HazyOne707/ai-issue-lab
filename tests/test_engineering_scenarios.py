"""End-to-end, no-network investigations against disposable fixture repositories."""
from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import watch_repositories
from tests.engineering_scenarios import create_regression_repository, github_content


class EngineeringScenarioTests(unittest.TestCase):
    def _run_incident(self, fixture, *, logs_available=True, artifact_access_error=False, repo_state=None, updated_at=None):
        now = watch_repositories.utc_now()
        updated = updated_at or (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        failed_run = {
            "id": 770, "run_attempt": 1, "workflow_id": 9, "updated_at": updated,
            "created_at": updated, "html_url": "https://github.com/acme/fixture/actions/runs/770",
            "name": "Fixture CI", "status": "completed", "conclusion": "failure",
            "head_branch": "main", "head_sha": fixture["failed_sha"], "event": "push",
        }
        previous_run = {
            "id": 769, "run_attempt": 1, "workflow_id": 9, "created_at": (now - timedelta(hours=1)).isoformat(),
            "updated_at": (now - timedelta(hours=1)).isoformat(), "html_url": "https://github.com/acme/fixture/actions/runs/769",
            "conclusion": "success", "head_branch": "main", "head_sha": fixture["good_sha"],
        }
        job = {
            "id": 7700, "run_attempt": 1, "name": "unit tests", "conclusion": "failure",
            "html_url": "https://github.com/acme/fixture/actions/runs/770/job/7700",
            "steps": [{"name": "Run unit tests", "number": 3, "conclusion": "failure"}],
        }
        calls = []

        def request_json(path, token, params=None):
            calls.append((path, params or {}))
            if path.endswith("/actions/runs"):
                return {"total_count": 1, "workflow_runs": [failed_run]}
            if path.endswith(("/actions/runs/770/jobs", "/actions/runs/770/attempts/1/jobs")):
                return {"total_count": 1, "jobs": [job]}
            if path.endswith("/actions/runs/770/artifacts"):
                if artifact_access_error:
                    raise watch_repositories.GitHubAPIError("HTTP 403: runtime artifacts unavailable")
                return {"total_count": 0, "artifacts": []}
            if path.endswith("/actions/workflows/9/runs"):
                return {"total_count": 1, "workflow_runs": [previous_run]}
            if "/compare/" in path:
                return {"status": "ahead", "html_url": "https://github.com/acme/fixture/compare/good...failed",
                        "ahead_by": 1, "behind_by": 0, "total_commits": 1,
                        "commits": [{"sha": fixture["failed_sha"],
                                     "html_url": "https://github.com/acme/fixture/commit/" + fixture["failed_sha"],
                                     "commit": {"message": "introduce deterministic regression",
                                                "author": {"date": updated}}}],
                        "files": [{"filename": "src/calculator.py", "status": "modified",
                                   "additions": 3, "deletions": 1,
                                   "patch": "@@ -1,2 +1,4 @@\n def divide(a, b):\n+    if a > b:\n+        raise RuntimeError('regression introduced')\n     return a / b"}]}
            if path.endswith("/commits/" + fixture["failed_sha"]):
                return {"files": [{"filename": "src/calculator.py", "status": "modified"}]}
            if "/git/trees/" in path:
                return {"truncated": False, "tree": [{"path": item, "type": "blob"} for item in fixture["tree_paths"]]}
            if path.endswith("/contents/src/calculator.py"):
                return github_content(fixture["source_at_failed_sha"], "src/calculator.py")
            if path.endswith("/contents/tests/test_calculator.py"):
                return github_content(fixture["test_at_failed_sha"], "tests/test_calculator.py")
            if path.endswith("/contents/tests/conftest.py") or path.endswith("/contents/conftest.py"):
                raise watch_repositories.GitHubAPIError("HTTP 404: Not Found")
            raise AssertionError(f"Unexpected API request: {path} {params}")

        def request_bytes(path, token):
            calls.append((path, {}))
            if not logs_available:
                raise watch_repositories.GitHubAPIError("HTTP 403: logs unavailable to fixture token")
            # Preserve the actual failing test output and add the runner's repository-relative
            # source location, as a GitHub Actions traceback would provide.
            return (
                fixture["failure_output"]
                + f'\nFile "/home/runner/work/fixture/fixture/src/calculator.py", line 3, in divide\n'
                + "FAILED tests/test_calculator.py::CalculatorTests::test_divide\n"
            ).encode("utf-8")

        with patch.object(watch_repositories, "collection", return_value=[]), patch.object(
            watch_repositories, "request_json", side_effect=request_json
        ), patch.object(watch_repositories, "request_bytes", side_effect=request_bytes), patch.object(
            watch_repositories, "create_issue_comment"
        ) as github_mutation:
            state = repo_state if repo_state is not None else {
                "last_successful_scan": (now - timedelta(hours=2)).isoformat(), "seen": {},
            }
            events, errors, warnings, complete = watch_repositories.scan_repository(
                "acme/fixture", "fixture-token", state, 24,
            )
        self.assertFalse(github_mutation.called, "read-only investigation must not create GitHub comments")
        return events, errors, warnings, complete, calls, state

    def test_optional_runtime_artifact_failure_does_not_block_static_investigation(self):
        with tempfile.TemporaryDirectory(prefix="ai-issue-lab-runtime-optional-") as directory:
            fixture = create_regression_repository(Path(directory))
            events, errors, warnings, complete, _, _ = self._run_incident(
                fixture, artifact_access_error=True,
            )

        self.assertTrue(complete, errors)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        incident = events[0]["summary"]["incident"]
        self.assertEqual(incident["runtime_evidence"]["status"], "unavailable")
        self.assertTrue(incident.get("test_source_traces"))

    def test_known_regression_is_detected_and_evidence_is_traced_end_to_end(self):
        with tempfile.TemporaryDirectory(prefix="ai-issue-lab-fixture-") as directory:
            fixture = create_regression_repository(Path(directory))
            events, errors, warnings, complete, calls, _ = self._run_incident(fixture)

        self.assertTrue(complete, errors)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["kind"], "workflow_failure")
        incident = event["summary"]["incident"]
        self.assertEqual(incident["jobs_status"], "retrieved")
        self.assertEqual(incident["logs_status"], "retrieved")
        self.assertEqual(incident["failure_diagnosis"]["status"], "unresolved")
        self.assertEqual(incident["previous_successful_run"]["head_sha"], fixture["good_sha"])
        self.assertEqual(incident["commit_comparison"]["files"][0]["filename"], "src/calculator.py")
        self.assertEqual(incident["source_context_status"], "retrieved")
        source_context = next(item for item in incident["source_contexts"] if item["path"] == "src/calculator.py")
        self.assertIn("raise RuntimeError", source_context["excerpt"])
        self.assertEqual(source_context["source_analysis"]["status"], "parsed")
        self.assertEqual(incident["test_candidate_status"], "complete")
        self.assertEqual(incident["test_candidates"]["matches"][0]["test_file"], "tests/test_calculator.py")
        self.assertEqual(incident["test_candidates"]["failed_tests_status"], "verified")
        attribution = incident["regression_attribution"]
        self.assertEqual(attribution["status"], "ranked")
        self.assertEqual(attribution["causality"], "correlation_only")
        self.assertEqual(attribution["direct_candidate_count"], 1)
        self.assertEqual(attribution["indirect_candidate_count"], 0)
        self.assertEqual(attribution["candidates"][0]["candidate_class"], "direct_failure_path_overlap")
        self.assertEqual(attribution["candidates"][0]["sha"], fixture["failed_sha"])
        self.assertEqual(attribution["candidates"][0]["failing_source_overlap"], ["src/calculator.py"])
        self.assertEqual(attribution["candidates"][0]["relevance_score"], 100)
        self.assertEqual(attribution["candidates"][0]["causality"], "candidate_only_not_proven")
        self.assertEqual(incident["evidence_errors"], [])
        self.assertTrue(incident["findings"]["evidence"])
        self.assertTrue(incident["findings"]["claims"])
        self.assertTrue(all(item["claim_type"] == "observation" for item in incident["findings"]["claims"]))
        self.assertTrue(all(item["assessment"]["disposition"] == "verified_observation"
                            for item in incident["findings"]["claims"]))
        self.assertTrue(any("/actions/jobs/7700/logs" in path for path, _ in calls))

    def test_explicit_missing_dependency_is_diagnosed_and_rendered(self):
        with tempfile.TemporaryDirectory(prefix="ai-issue-lab-missing-dependency-") as directory:
            fixture = create_regression_repository(Path(directory))
            fixture["failure_output"] = (
                "AssertionError: expected pytest output not found in "
                "'\\n/opt/hostedtoolcache/Python/3.12.16/x64/bin/python: "
                "No module named pytest\\n'"
            )
            events, errors, warnings, complete, _, _ = self._run_incident(fixture)

        self.assertTrue(complete, errors)
        self.assertEqual(warnings, [])
        incident = events[0]["summary"]["incident"]
        diagnosis = incident["failure_diagnosis"]
        self.assertEqual(diagnosis["status"], "identified")
        self.assertEqual(diagnosis["classification"], "missing_python_dependency")
        self.assertEqual(diagnosis["dependency"], "pytest")
        self.assertIn("No module named pytest", diagnosis["evidence"][0]["excerpt"])
        markdown = watch_repositories.render_markdown({
            "owner": "acme", "generated_at": watch_repositories.utc_now().isoformat(),
            "repository_count": 1, "discovery_scope": "test", "repositories": ["acme/fixture"],
            "events": events, "errors": [], "warnings": [],
        })
        self.assertIn("#### CI failure diagnosis", markdown)
        self.assertIn("missing_python_dependency", markdown)
        self.assertIn("Missing dependency: `pytest`", markdown)
        self.assertIn("No module named pytest", markdown)

    def test_incomplete_evidence_is_not_reported_as_a_complete_investigation(self):
        with tempfile.TemporaryDirectory(prefix="ai-issue-lab-partial-") as directory:
            fixture = create_regression_repository(Path(directory))
            events, errors, _, complete, _, _ = self._run_incident(fixture, logs_available=False)
        self.assertFalse(complete)
        self.assertTrue(any("incomplete incident evidence" in error for error in errors))
        incident = events[0]["summary"]["incident"]
        self.assertEqual(incident["logs_status"], "unavailable")
        self.assertTrue(incident["evidence_errors"])

    def test_partial_incident_is_retried_and_checkpoint_advances_only_after_completion(self):
        with tempfile.TemporaryDirectory(prefix="ai-issue-lab-retry-") as directory:
            fixture = create_regression_repository(Path(directory))
            now = watch_repositories.utc_now()
            updated = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
            state = {"last_successful_scan": (now - timedelta(hours=2)).isoformat(), "seen": {}}
            first, first_errors, _, first_complete, _, state = self._run_incident(
                fixture, logs_available=False, repo_state=state, updated_at=updated,
            )
            failure_key = f"acme/fixture:workflow_failure:770:{updated}"
            self.assertFalse(first_complete)
            self.assertEqual(state["incident_evidence"][failure_key]["status"], "pending")
            self.assertNotIn(failure_key, state["seen"])
            self.assertTrue(first_errors)

            second, second_errors, _, second_complete, _, state = self._run_incident(
                fixture, logs_available=True, repo_state=state, updated_at=updated,
            )

        self.assertTrue(second_complete)
        self.assertEqual(second_errors, [])
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(state["incident_evidence"][failure_key]["status"], "complete")
        self.assertIn(failure_key, state["seen"])

    def test_repository_discovery_and_permission_denial_are_explicit(self):
        repo = {"full_name": "acme/fixture", "owner": {"login": "acme"}, "private": False, "archived": False}
        with patch.object(watch_repositories, "request_json", return_value={"login": "acme"}), patch.object(
            watch_repositories, "collection", return_value=[repo]
        ):
            discovered, scope = watch_repositories.discover_repositories("acme", "fixture-token")
        self.assertEqual([item["full_name"] for item in discovered], ["acme/fixture"])
        self.assertEqual(scope, "authenticated_owner_public_only")

        with patch.object(
            watch_repositories, "request_json",
            side_effect=watch_repositories.GitHubAPIError("HTTP 403: Resource not accessible"),
        ):
            selected, _, errors = watch_repositories.select_repositories("acme", "fixture-token", ["fixture"])
        self.assertEqual(selected, [])
        self.assertTrue(errors)
        self.assertIn("inaccessible or unauthorized", errors[0])

        private_repo = {"full_name": "acme/private-fixture", "private": True, "archived": False}
        with patch.object(watch_repositories, "request_json", return_value=private_repo):
            public_selection, _, public_errors = watch_repositories.select_repositories(
                "acme", "fixture-token", ["private-fixture"], allow_private=False,
            )
            local_selection, _, local_errors = watch_repositories.select_repositories(
                "acme", "fixture-token", ["private-fixture"], allow_private=True,
            )
        self.assertEqual(public_selection, [])
        self.assertTrue(public_errors)
        self.assertEqual(local_selection, [private_repo])
        self.assertEqual(local_errors, [])


if __name__ == "__main__":
    unittest.main()
