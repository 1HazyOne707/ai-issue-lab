import base64
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import watch_repositories


class PytestFixtureProducerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_root = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "ci_pytest_fixture_repo"
        )
        cls.repository = "acme/ci_pytest_fixture_repo"
        cls.ref_sha = "controlled-fixture-commit"

    def setUp(self):
        self.temporary_root = tempfile.TemporaryDirectory(
            prefix="ai-issue-lab-fixture-repo-",
        )
        self.repository_root = (
            Path(self.temporary_root.name) / "ci_pytest_fixture_repo"
        )
        shutil.copytree(self.fixture_root, self.repository_root)
        subprocess.run(
            ["git", "init", "-q"],
            cwd=self.repository_root,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "add", "."],
            cwd=self.repository_root,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                "git", "-c", "user.name=AI Issue Lab Integration",
                "-c", "user.email=integration@example.invalid",
                "commit", "-q", "-m", "Create controlled pytest fixture repository",
            ],
            cwd=self.repository_root,
            check=True,
            capture_output=True,
            text=True,
        )
        self.ref_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repository_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def tearDown(self):
        self.temporary_root.cleanup()

    def _run_real_pytest(self):
        with tempfile.TemporaryDirectory(prefix="ai-issue-lab-pytest-") as cache_root:
            environment = os.environ.copy()
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            environment["PYTHONPYCACHEPREFIX"] = str(Path(cache_root) / "pycache")
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "--tb=long",
                    "-p",
                    "no:cacheprovider",
                    "tests/unit/failure_case.py",
                    "tests/unit/failure_unresolved.py",
                ],
                cwd=self.repository_root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        output = result.stdout + "\n" + result.stderr
        self.assertIn("test_service_uses_unit_database_override", output)
        self.assertIn("test_unresolved_fixture_is_reported", output)
        return output

    def _local_git_contents_api(self, fail_paths=()):
        prefix = f"/repos/{self.repository}/contents/"

        def request_json(path, token, params=None):
            if not path.startswith(prefix):
                raise AssertionError(f"Unexpected producer request: {path}")
            relative_path = path[len(prefix):]
            if relative_path in fail_paths:
                raise watch_repositories.GitHubAPIError(
                    "HTTP 403: controlled fixture retrieval failure"
                )
            result = subprocess.run(
                ["git", "show", f"{self.ref_sha}:{relative_path}"],
                cwd=self.repository_root,
                capture_output=True,
                check=False,
            )
            if result.returncode:
                raise watch_repositories.GitHubAPIError("HTTP 404: Not Found")
            content = result.stdout
            return {
                "encoding": "base64",
                "size": len(content),
                "content": base64.b64encode(content).decode("ascii"),
                "html_url": (
                    f"https://github.com/{self.repository}/blob/"
                    f"{self.ref_sha}/{relative_path}"
                ),
            }

        return request_json

    def _collect_contexts(self, pytest_output, fail_paths=()):
        excerpts = [{
            "job": "pytest-integration",
            "step": "pytest",
            "excerpt": pytest_output,
            "status": "available",
        }]
        with patch.object(
            watch_repositories,
            "request_json",
            side_effect=self._local_git_contents_api(fail_paths),
        ):
            return watch_repositories.fetch_source_contexts(
                self.repository, "fixture-token", self.ref_sha, excerpts,
            )

    def test_real_pytest_failures_flow_through_producer_and_rendered_report(self):
        pytest_output = self._run_real_pytest()
        locations = watch_repositories.extract_source_locations(
            [{"excerpt": pytest_output}], self.repository,
        )
        self.assertTrue(
            { "tests/unit/failure_case.py", "tests/unit/failure_unresolved.py" }
            .issubset({item["path"] for item in locations}),
            f"pytest output did not expose both test source locations: {locations}",
        )

        contexts = self._collect_contexts(pytest_output)
        by_path = {item["path"]: item for item in contexts}
        self.assertIn("tests/unit/failure_case.py", by_path)
        self.assertIn("tests/unit/failure_unresolved.py", by_path)

        resolved = by_path["tests/unit/failure_case.py"]
        fixtures = resolved["fixture_contexts"]
        self.assertEqual(resolved["fixture_context_status"], "retrieved")
        self.assertEqual(fixtures["execution"], "not_executed")
        fixture_symbols = fixtures["symbols"]
        fixture_pairs = {
            (item["fixture_name"], item["path"])
            for item in fixture_symbols
            if item["symbol_role"] == "fixture"
        }
        self.assertTrue({
            ("service", "conftest.py"),
            ("database", "tests/unit/conftest.py"),
            ("engine", "tests/unit/conftest.py"),
            ("workspace", "tests/conftest.py"),
            ("settings", "tests/conftest.py"),
        }.issubset(fixture_pairs))
        self.assertIn(
            "unit-override",
            "\n".join(item["excerpt"] for item in fixture_symbols),
        )
        self.assertNotIn(
            "repository-root",
            "\n".join(item["excerpt"] for item in fixture_symbols),
        )
        self.assertTrue(all(
            item.get("source_url", "").startswith("https://github.com/")
            and f"/{self.ref_sha}/" in item["source_url"]
            for item in fixture_symbols
        ))

        unresolved = by_path["tests/unit/failure_unresolved.py"]
        self.assertEqual(unresolved["fixture_context_status"], "partial")
        self.assertEqual(unresolved["fixture_contexts"]["status"], "partial")
        self.assertEqual(
            unresolved["fixture_contexts"]["unresolved_fixtures"],
            ["missing_external_fixture"],
        )

        report = {
            "owner": "acme",
            "generated_at": "2026-12-14T00:00:00Z",
            "repository_count": 1,
            "discovery_scope": "controlled_integration_fixture",
            "repositories": [self.repository],
            "events": [{
                "repository": self.repository,
                "kind": "workflow_failure",
                "id": 1,
                "updated_at": "2026-12-14T00:00:00Z",
                "occurred_at": "2026-12-14T00:00:00Z",
                "url": "https://example.test/controlled-pytest-run",
                "summary": {
                    "incident": {
                        "run_url": "https://example.test/controlled-pytest-run",
                        "jobs_status": "retrieved",
                        "logs_status": "retrieved",
                        "log_excerpts": [{"excerpt": pytest_output}],
                        "source_context_status": "retrieved",
                        "source_contexts": contexts,
                        "implementation_context_status": "not_attempted",
                        "failed_jobs": [],
                        "evidence_errors": [],
                    },
                },
            }],
            "errors": [],
            "warnings": [],
        }
        markdown = watch_repositories.render_markdown(report)
        self.assertIn("Cross-file pytest fixture evidence: retrieved", markdown)
        self.assertIn("Pytest fixture: database", markdown)
        self.assertIn("tests/unit/conftest.py", markdown)
        self.assertIn(f"/{self.ref_sha}/tests/unit/conftest.py", markdown)
        self.assertIn(
            "Fixture references not resolved in inspected test/conftest sources: "
            "missing_external_fixture",
            markdown,
        )
        self.assertIn("controlled-pytest-run", markdown)

    def test_fixture_retrieval_failure_is_preserved_as_partial_evidence(self):
        pytest_output = self._run_real_pytest()
        contexts = self._collect_contexts(
            pytest_output, fail_paths={"tests/unit/conftest.py"},
        )
        resolved = next(
            item for item in contexts
            if item["path"] == "tests/unit/failure_case.py"
        )
        self.assertEqual(resolved["fixture_context_status"], "partial")
        self.assertEqual(resolved["fixture_contexts"]["status"], "parsed")
        failed_source = next(
            item for item in resolved["fixture_source_files"]
            if item["path"] == "tests/unit/conftest.py"
        )
        self.assertEqual(failed_source["status"], "failed")
        self.assertIn("controlled fixture retrieval failure", failed_source["error"])


if __name__ == "__main__":
    unittest.main()
