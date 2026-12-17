import re
import unittest
from pathlib import Path


WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "issue-analyzer.yml"


class IssueAnalyzerWorkflowSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW.read_text()

    def test_pull_request_activity_uses_trusted_target_event(self):
        self.assertRegex(self.source, r"(?m)^  pull_request_target:\s*$")
        self.assertNotRegex(self.source, r"(?m)^  pull_request:\s*$")
        self.assertIn("github.event_name == 'pull_request_target'", self.source)

    def test_every_checkout_disables_persisted_credentials_and_uses_trusted_ref(self):
        checkouts = re.findall(
            r"(?ms)^      - uses: actions/checkout@v4\n(.*?)(?=^      - |^  [a-zA-Z_-]+:|\Z)",
            self.source,
        )
        self.assertEqual(len(checkouts), 2, "expected test and analyzer checkout steps")
        for checkout in checkouts:
            self.assertIn("persist-credentials: false", checkout)
            self.assertIn(
                "ref: ${{ github.event.pull_request.base.ref || github.event.repository.default_branch }}",
                checkout,
            )

    def test_analyzer_token_is_scoped_to_trusted_analysis_step(self):
        self.assertIn("GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}", self.source)
        analyze_job = self.source.split("\n  analyze:\n", 1)[1]
        self.assertIn("needs: test", analyze_job)
        self.assertIn("pull_request_target", analyze_job)


if __name__ == "__main__":
    unittest.main()
