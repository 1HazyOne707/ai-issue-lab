import io
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts import watch_repositories


class PersonalIntelligenceWatcherTests(unittest.TestCase):
        def test_explicit_allowlist_allows_private_repository_only_with_local_opt_in(self):
            record = {"full_name": "acme/private-project", "private": True, "archived": False}
            with patch.object(watch_repositories, "request_json", return_value=record):
                default_repositories, _, default_errors = watch_repositories.select_repositories(
                    "acme", "token", ["private-project"]
                )
                local_repositories, _, local_errors = watch_repositories.select_repositories(
                    "acme", "token", ["private-project"], allow_private=True
                )
            self.assertEqual(default_repositories, [])
            self.assertTrue(default_errors)
            self.assertEqual([item["full_name"] for item in local_repositories], ["acme/private-project"])
            self.assertEqual(local_errors, [])

        def test_extract_failed_test_nodeids_reads_pytest_failure_summary_only(self):
            excerpts = [{
                "job": "tests", "step": "pytest",
                "excerpt": (
                    "2026-12-10T17:49:14.0056847Z FAILED tests/test_execution_costs.py::test_cost_model - TypeError: bad call\n"
                    "2026-12-10T17:49:14.0057000Z ERROR tests/test_imports.py::TestImports::test_models - ImportError: missing\n"
                    "random text tests/test_not_a_failure.py::test_noise\n"
                    "FAILED ../../outside.py::test_escape - unsafe path\n"
                ),
            }]
            found = watch_repositories.extract_failed_test_nodeids(excerpts)
            self.assertEqual([item["nodeid"] for item in found], [
                "tests/test_execution_costs.py::test_cost_model",
                "tests/test_imports.py::TestImports::test_models",
            ])
            self.assertEqual(found[0]["job"], "tests")

        def test_extract_failed_test_nodeids_reads_unittest_error_and_failure_records(self):
            excerpts = [{"job": "test", "step": "Run analyzer tests", "excerpt": (
                "2026-12-11T00:43:36.0131363Z ERROR: test_issue_closing_reference_is_preserved_but_not_resolved (test_build_triage.BuildTriageTests.test_issue_closing_reference_is_preserved_but_not_resolved)\n"
                "2026-12-11T00:43:36.0140000Z FAIL: test_unresolved_linked_issue_error_is_not_treated_as_closed (test_build_triage.BuildTriageTests.test_unresolved_linked_issue_error_is_not_treated_as_closed)\n"
                "random text test_noise (test_noise.TestNoise.test_noise)\n"
            )}]
            found = watch_repositories.extract_failed_test_nodeids(excerpts)
            self.assertEqual([item["framework"] for item in found], ["unittest", "unittest"])
            self.assertEqual(found[0]["test_file"], "test_build_triage.py")
            self.assertEqual(found[0]["test_id"], "BuildTriageTests::test_issue_closing_reference_is_preserved_but_not_resolved")
            self.assertEqual(found[1]["test_id"], "BuildTriageTests::test_unresolved_linked_issue_error_is_not_treated_as_closed")

        def test_fetch_test_candidates_resolves_unittest_module_to_repository_path_and_retains_source(self):
            import base64
            source = "class BuildTriageTests:\n    def test_example(self):\n        pass\n"
            tree = {"truncated": False, "tree": [{"type": "blob", "path": "tests/test_build_triage.py"}]}
            logs = [{"job": "test", "step": "unittest", "excerpt": (
                "ERROR: test_example (test_build_triage.BuildTriageTests.test_example)\n"
            )}]
            def fake_request(path, token, params=None):
                if "/git/trees/" in path:
                    return tree
                if "/contents/tests/test_build_triage.py" in path:
                    return {"encoding": "base64", "content": base64.b64encode(source.encode()).decode(), "size": len(source)}
                raise AssertionError(path)
            with patch.object(watch_repositories, "request_json", side_effect=fake_request):
                result = watch_repositories.fetch_test_candidates("acme/project", "token", "failed-sha", [], logs)
            failure = result["failed_tests"][0]
            self.assertEqual(failure["status"], "verified_in_failed_commit_source")
            self.assertEqual(failure["test_file"], "tests/test_build_triage.py")
            self.assertEqual(failure["nodeid"], "tests/test_build_triage.py::BuildTriageTests::test_example")
            self.assertEqual(failure["_source_text"], source)

        def test_fetch_test_candidates_verifies_exact_pytest_nodeids_in_failed_commit_source(self):
            tree = {"truncated": False, "tree": [
                {"type": "blob", "path": "tests/test_execution_costs.py"},
                {"type": "blob", "path": "tests/test_other.py"},
            ]}
            logs = [{"job": "test-and-compile", "step": "pytest", "excerpt": (
                "2026-12-10T17:49:14.0056847Z FAILED tests/test_execution_costs.py::test_historical_simulator_passes_cost_model_to_order_execution - TypeError: progress\n"
                "2026-12-10T17:49:14.0057000Z FAILED tests/test_execution_costs.py::test_does_not_exist - AssertionError: absent\n"
                "2026-12-10T17:49:14.0057100Z FAILED tests/test_missing.py::test_not_committed - AssertionError: absent\n"
            )}]
            source = (
                "def test_historical_simulator_passes_cost_model_to_order_execution():\n"
                "    pass\n"
            )
            import base64
            def fake_request(path, token, params=None):
                if "/git/trees/" in path:
                    return tree
                if "/contents/tests/test_execution_costs.py" in path:
                    return {"encoding": "base64", "content": base64.b64encode(source.encode()).decode(), "size": len(source)}
                raise AssertionError(path)
            with patch.object(watch_repositories, "request_json", side_effect=fake_request):
                result = watch_repositories.fetch_test_candidates(
                    "acme/project", "token", "failed-sha", [], logs,
                )
            self.assertEqual(result["failed_tests_status"], "verified")
            self.assertEqual(result["failed_tests"][0]["status"], "verified_in_failed_commit_source")
            self.assertEqual(result["failed_tests"][0]["test_file"], "tests/test_execution_costs.py")
            self.assertEqual(result["failed_tests"][0]["test_id"], "test_historical_simulator_passes_cost_model_to_order_execution")
            self.assertEqual(result["failed_tests"][1]["status"], "test_not_found_in_failed_commit_source")
            self.assertEqual(result["failed_tests"][2]["status"], "not_present_in_failed_commit_tree")
            self.assertEqual(result["matches"], [])

        def test_pytest_nodeid_verification_checks_class_method_and_parameterized_name(self):
            source = (
                "import unittest\n"
                "class TestWorker(unittest.TestCase):\n"
                "    def test_runs(self, value):\n"
                "        pass\n"
            )
            self.assertTrue(watch_repositories._pytest_nodeid_exists(source, "TestWorker::test_runs[value-1]"))
            self.assertFalse(watch_repositories._pytest_nodeid_exists(source, "TestWorker::test_missing"))
            self.assertFalse(watch_repositories._pytest_nodeid_exists(source, "MissingClass::test_runs"))

        def test_fetch_test_candidates_does_not_claim_absence_from_truncated_tree(self):
            tree = {"truncated": True, "tree": [{"type": "blob", "path": "tests/test_present.py"}]}
            logs = [{"excerpt": "FAILED tests/test_omitted.py::test_example - AssertionError"}]
            with patch.object(watch_repositories, "request_json", return_value=tree):
                result = watch_repositories.fetch_test_candidates("acme/project", "token", "sha", [], logs)
            self.assertEqual(result["failed_tests"][0]["status"], "unresolved_tree_truncated")
            self.assertEqual(result["failed_tests_status"], "unresolved")

        def test_incomplete_workflow_failure_evidence_is_retried_until_complete(self):
            now = watch_repositories.utc_now()
            previous = (now - timedelta(hours=1)).isoformat()
            updated = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
            repo_state = {"last_successful_scan": previous, "seen": {}}
            run = {
                "id": 77, "updated_at": updated, "created_at": updated,
                "html_url": "https://example.test/run/77", "name": "CI",
                "status": "completed", "conclusion": "failure", "head_branch": "main",
                "event": "push",
            }
            partial_incident = {
                "run_id": 77, "evidence_errors": ["logs for job tests: temporarily unavailable"],
            }
            complete_incident = {"run_id": 77, "evidence_errors": []}

            def fake_collection(path, token, params=None):
                return []

            def fake_request(path, token, params=None):
                if path.endswith("/actions/runs"):
                    return {"workflow_runs": [run]}
                raise AssertionError(path)

            with patch.object(watch_repositories, "collection", side_effect=fake_collection), patch.object(
                watch_repositories, "request_json", side_effect=fake_request
            ), patch.object(
                watch_repositories, "build_ci_incident", side_effect=[partial_incident, complete_incident]
            ) as build:
                first_events, first_errors, _, first_complete = watch_repositories.scan_repository(
                    "acme/project", "token", repo_state, 24
                )
                self.assertFalse(first_complete)
                self.assertEqual(len(first_events), 1)
                self.assertTrue(any("evidence will be retried" in error for error in first_errors))
                self.assertEqual(repo_state["last_successful_scan"], previous)
                failure_key = "acme/project:workflow_failure:77:" + updated
                self.assertNotIn(failure_key, repo_state["seen"])
                self.assertEqual(repo_state["incident_evidence"][failure_key]["status"], "pending")

                second_events, second_errors, _, second_complete = watch_repositories.scan_repository(
                    "acme/project", "token", repo_state, 24
                )

            self.assertTrue(second_complete)
            self.assertEqual(second_errors, [])
            self.assertEqual(len(second_events), 1)
            self.assertEqual(second_events[0]["summary"]["incident"]["evidence_errors"], [])
            failure_key = "acme/project:workflow_failure:77:" + updated
            self.assertIn(failure_key, repo_state["seen"])
            self.assertEqual(repo_state["incident_evidence"][failure_key]["status"], "complete")
            self.assertEqual(build.call_count, 2)

        def test_legacy_seen_failure_is_retried_once_for_evidence_migration(self):
            now = watch_repositories.utc_now()
            previous = (now - timedelta(minutes=5)).isoformat()
            updated = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
            failure_key = "acme/project:workflow_failure:88:" + updated
            repo_state = {
                "last_successful_scan": previous,
                "seen": {failure_key: now.isoformat()},
            }
            run = {
                "id": 88, "updated_at": updated, "created_at": updated,
                "html_url": "https://example.test/run/88", "name": "CI",
                "status": "completed", "conclusion": "failure", "head_branch": "main",
                "event": "push",
            }
            def fake_collection(path, token, params=None):
                return []

            def fake_request(path, token, params=None):
                if path.endswith("/actions/runs"):
                    return {"workflow_runs": [run]}
                raise AssertionError(path)

            with patch.object(watch_repositories, "collection", side_effect=fake_collection), patch.object(
                watch_repositories, "request_json", side_effect=fake_request
            ), patch.object(
                watch_repositories, "fetch_workflow_runs", wraps=watch_repositories.fetch_workflow_runs
            ) as fetch_runs, patch.object(
                watch_repositories, "build_ci_incident", return_value={"run_id": 88, "evidence_errors": []}
            ) as build:
                events, errors, _, complete = watch_repositories.scan_repository(
                    "acme/project", "token", repo_state, 24
                )

            self.assertTrue(complete)
            self.assertEqual(errors, [])
            self.assertEqual(len(events), 1)
            build.assert_called_once()
            self.assertEqual(repo_state["incident_evidence"][failure_key]["status"], "complete")
            replay_since = fetch_runs.call_args.args[2]
            self.assertLess(replay_since, now - timedelta(hours=1))

        def test_actions_permission_errors_mark_scan_incomplete_and_withhold_checkpoint(self):
            for status_code in (403, 404):
                with self.subTest(status_code=status_code):
                    previous = "2026-12-07T08:00:00+00:00"
                    repo_state = {"last_successful_scan": previous, "seen": {}}
                    def fake_collection(path, token, params=None):
                        return []
                    def fake_request(path, token, params=None):
                        raise watch_repositories.GitHubAPIError(f"HTTP {status_code}: Resource not accessible")
                    with patch.object(watch_repositories, "collection", side_effect=fake_collection), patch.object(
                        watch_repositories, "request_json", side_effect=fake_request
                    ):
                        _, errors, warnings, complete = watch_repositories.scan_repository(
                            "acme/project", "token", repo_state, 24
                        )
                    self.assertFalse(complete)
                    self.assertEqual(len(errors), 1)
                    self.assertEqual(warnings, [])
                    self.assertIn("checkpoint withheld", errors[0])
                    self.assertEqual(repo_state["last_successful_scan"], previous)

        def test_private_local_main_writes_only_permission_restricted_local_reports(self):
            with tempfile.TemporaryDirectory() as directory:
                private_root = Path(directory) / "private-ai-issue-lab"
                state_file = private_root / "watcher-state.json"
                output_dir = private_root / "reports"
                args = SimpleNamespace(
                    owner="acme", repositories="acme/private-project", lookback_hours=24,
                    state_file=state_file, output_dir=output_dir, private_local=True,
                )
                private_repo = {"full_name": "acme/private-project", "private": True}
                with patch.dict(os.environ, {"GITHUB_TOKEN": "local-token", "GITHUB_ACTIONS": ""}), patch.object(
                    watch_repositories, "parse_args", return_value=args
                ), patch.object(
                    watch_repositories, "select_repositories",
                    return_value=([private_repo], "explicit_private_local_allowlist", []),
                ) as select, patch.object(
                    watch_repositories, "scan_repository", return_value=([], [], [], True)
                ):
                    result = watch_repositories.main()

                self.assertEqual(result, 0)
                self.assertTrue(state_file.is_file())
                self.assertTrue((output_dir / "watch-report.json").is_file())
                self.assertTrue((output_dir / "watch-report.md").is_file())
                self.assertTrue(select.call_args.kwargs["allow_private"])
                self.assertEqual(private_root.stat().st_mode & 0o777, 0o700)
                self.assertEqual(output_dir.stat().st_mode & 0o777, 0o700)
                self.assertEqual(state_file.stat().st_mode & 0o777, 0o600)
                self.assertEqual((output_dir / "watch-report.json").stat().st_mode & 0o777, 0o600)
                report = json.loads((output_dir / "watch-report.json").read_text(encoding="utf-8"))
                self.assertEqual(report["discovery_scope"], "explicit_private_local_allowlist")
                self.assertEqual(report["repositories"], ["acme/private-project"])
                self.assertEqual(report["alert_deliveries"], [])

        def test_private_local_mode_refuses_github_actions(self):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                args = SimpleNamespace(
                    owner="acme", repositories="acme/private-project", lookback_hours=24,
                    state_file=root / "watcher-state.json", output_dir=root / "reports",
                    private_local=True,
                )
                with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), patch.object(
                    watch_repositories, "parse_args", return_value=args
                ):
                    result = watch_repositories.main()
                self.assertEqual(result, 1)
                self.assertFalse(args.state_file.exists())
                self.assertFalse(args.output_dir.exists())

        def test_private_local_mode_requires_explicit_allowlist_and_external_paths(self):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                missing_allowlist = SimpleNamespace(
                    owner="acme", repositories=None, lookback_hours=24,
                    state_file=root / "watcher-state.json", output_dir=root / "reports",
                    private_local=True,
                )
                with patch.dict(os.environ, {"GITHUB_ACTIONS": ""}), patch.object(
                    watch_repositories, "parse_args", return_value=missing_allowlist
                ):
                    self.assertEqual(watch_repositories.main(), 1)
                self.assertFalse((root / "watcher-state.json").exists())
                self.assertFalse((root / "reports").exists())

            repository_root = Path(watch_repositories.__file__).resolve().parents[1]
            inside_repo = SimpleNamespace(
                state_file=repository_root / "private-state.json",
                output_dir=repository_root / "private-reports",
                repositories="acme/private-project",
            )
            with self.assertRaisesRegex(ValueError, "outside the AI Issue Lab repository"):
                watch_repositories._prepare_private_local_paths(inside_repo)
        def test_hosted_watcher_prefers_optional_cross_repository_read_token(self):
            workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/repository-watcher.yml").read_text()
            self.assertIn("secrets.WATCHER_GITHUB_TOKEN || secrets.GITHUB_TOKEN", workflow)
            self.assertIn("python -m scripts.watch_repositories", workflow)
            self.assertIn("cron: '*/5 * * * *'", workflow)
