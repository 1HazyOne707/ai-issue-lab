import tempfile
import unittest
from pathlib import Path

from scripts.language_adapters import (
    GitHubActionsWorkflowAdapter,
    build_multilanguage_index,
)


class LanguageAdapterTests(unittest.TestCase):
    def build(self, files):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        for relative, source in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        result = build_multilanguage_index(
            root, repository_id="fixture/repo", revision="fixture-sha"
        )
        temporary.cleanup()
        return result

    def test_workflow_jobs_needs_steps_and_actions_are_indexed(self):
        result = self.build({
            ".github/workflows/ci.yml": (
                "name: CI\n"
                "on:\n"
                "  push:\n"
                "  pull_request:\n"
                "jobs:\n"
                "  test:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - uses: actions/checkout@v4\n"
                "      - name: Run tests\n"
                "        run: |\n"
                "          python -m unittest discover -s tests\n"
                "  package:\n"
                "    needs: [test]\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - name: Build\n"
                "        run: echo package\n"
            ),
            "tests/test_sample.py": "def test_sample(): pass\n",
        })
        workflow = result["languages"]["github_actions_workflow_yaml"]
        self.assertEqual(workflow["coverage"]["status"], "complete")
        self.assertEqual(len(workflow["jobs"]), 2)
        self.assertEqual(workflow["workflows"][0]["triggers"], ["pull_request", "push"])
        self.assertEqual(workflow["job_dependencies"][0]["target_job_id"], "test")
        self.assertEqual(workflow["action_references"][0]["uses"], "actions/checkout@v4")
        self.assertEqual(result["coverage"]["language_status"]["python"], "complete")

    def test_workflow_run_block_links_to_local_python_script(self):
        result = self.build({
            ".github/workflows/run.yml": (
                "name: Run\n"
                "on:\n"
                "  workflow_dispatch:\n"
                "jobs:\n"
                "  analyze:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - name: Analyze\n"
                "        run: |\n"
                "          python scripts/analyze.py --check\n"
                "      - run: |\n"
                "          python scripts/analyze.py --direct\n"
            ),
            "scripts/analyze.py": "def main(): return 1\n",
        })
        workflow = result["languages"]["github_actions_workflow_yaml"]
        reference = workflow["local_python_script_references"][0]
        self.assertEqual(reference["target_path"], "scripts/analyze.py")
        self.assertEqual(reference["resolution"], "resolved")
        self.assertGreaterEqual(len(workflow["local_python_script_references"]), 2)
        self.assertEqual(result["cross_language_edges"][0]["kind"], "workflow_step_invokes_python_file")

    def test_unsupported_yaml_construct_is_explicit_and_isolated(self):
        result = self.build({
            ".github/workflows/unsupported.yml": (
                "name: Unsupported\n"
                "jobs:\n"
                "  test:\n"
                "    steps:\n"
                "      - name: Anchored env\n"
                "        env: &shared\n"
                "          KEY: value\n"
            ),
            "sample.py": "def valid(): return 1\n",
        })
        workflow = result["languages"]["github_actions_workflow_yaml"]
        self.assertEqual(workflow["coverage"]["status"], "partial")
        self.assertTrue(any(item["construct"] == "yaml_anchor_alias_tag_or_merge" for item in workflow["unsupported"]))
        self.assertEqual(result["languages"]["python"]["coverage"]["status"], "complete")
        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertTrue(result["coverage"]["adapters_are_isolated"])

    def test_unresolved_job_dependency_is_not_reported_as_resolved(self):
        result = self.build({
            ".github/workflows/needs.yml": (
                "name: Needs\n"
                "jobs:\n"
                "  build:\n"
                "    needs: missing\n"
                "    steps:\n"
                "      - run: echo build\n"
            ),
        })
        workflow = result["languages"]["github_actions_workflow_yaml"]
        self.assertEqual(workflow["job_dependencies"][0]["resolution"], "unresolved")
        self.assertTrue(any(item["construct"] == "unresolved_job_dependency" for item in workflow["unsupported"]))

    def test_no_workflow_commands_or_python_source_are_executed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / "executed.txt"
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "run.yml").write_text(
                "name: No execution\n"
                "jobs:\n"
                "  run:\n"
                "    steps:\n"
                "      - run: |\n"
                f"          python {marker}\n",
                encoding="utf-8",
            )
            (root / "sample.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n",
                encoding="utf-8",
            )
            first = build_multilanguage_index(root, repository_id="fixture/repo", revision="sha")
            second = build_multilanguage_index(root, repository_id="fixture/repo", revision="sha")
            self.assertEqual(first, second)
            self.assertFalse(marker.exists())
            self.assertTrue(first["languages"]["github_actions_workflow_yaml"]["coverage"]["run_commands_executed"] is False)

    def test_actual_repository_language_choice_is_evidence_based(self):
        root = Path(__file__).resolve().parents[1]
        result = build_multilanguage_index(root, repository_id="owner/repo", revision="fixture-revision")
        workflow = result["languages"]["github_actions_workflow_yaml"]
        self.assertGreaterEqual(len(workflow["workflows"]), 5)
        self.assertEqual(workflow["coverage"]["status"], "complete", workflow["unsupported"])
        self.assertIn("python", result["coverage"]["language_status"])
        self.assertIn("github_actions_workflow_yaml", result["coverage"]["language_status"])
        targets = {item["target_path"] for item in workflow["local_python_script_references"]}
        self.assertTrue({"scripts/analyze_issue.py", "scripts/build_pr_review_packet.py", "scripts/watch_repositories.py"}.issubset(targets))


if __name__ == "__main__":
    unittest.main()
