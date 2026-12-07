import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import analyze_issue


class AnalyzeIssueTests(unittest.TestCase):
    def test_parse_body_sections_extracts_bullets(self):
        body = """## Summary
A reproducible issue summary.

## Proposed work
- Parse all comments.
- Publish a report.

## Acceptance criteria
1. Report contains source links.
"""
        sections = analyze_issue.parse_body_sections(body)
        self.assertEqual(
            [section["heading"] for section in sections],
            ["Summary", "Proposed work", "Acceptance criteria"],
        )
        self.assertEqual(
            sections[1]["bullets"], ["Parse all comments.", "Publish a report."]
        )
        self.assertEqual(sections[2]["bullets"], ["Report contains source links."])

    def test_build_report_preserves_traceable_issue_and_comment_evidence(self):
        issue = {
            "title": "Improve issue analysis",
            "state": "open",
            "html_url": "https://github.com/acme/project/issues/7",
            "body": "## Summary\nExtract evidence.\n\n## Proposed work\n- Parse comments.",
            "user": {"login": "maintainer"},
            "labels": [{"name": "enhancement"}],
            "assignees": [{"login": "contributor"}],
            "created_at": "2026-01-01T00:00:00Z",
        }
        comments = [
            {
                "id": 2,
                "created_at": "2026-01-03T00:00:00Z",
                "html_url": "https://github.com/acme/project/issues/7#issuecomment-2",
                "body": "Second comment",
                "user": {"login": "reviewer"},
            },
            {
                "id": 1,
                "created_at": "2026-01-02T00:00:00Z",
                "html_url": "https://github.com/acme/project/issues/7#issuecomment-1",
                "body": "First comment",
                "user": {"login": "contributor"},
            },
        ]

        report = analyze_issue.build_report("acme", "project", 7, issue, comments)

        self.assertEqual(report["analysis"]["summary"], "Extract evidence.")
        self.assertEqual(report["analysis"]["proposed_work_items"], ["Parse comments."])
        self.assertEqual(report["analysis"]["activity"]["comment_count"], 2)
        self.assertEqual(
            report["analysis"]["activity"]["distinct_commenters"],
            ["contributor", "reviewer"],
        )
        self.assertEqual([item["id"] for item in report["comments"]], [1, 2])
        self.assertEqual(report["evidence"][1]["url"], comments[1]["html_url"])
        self.assertEqual(report["issue"]["labels"], ["enhancement"])
        self.assertEqual(report["issue"]["assignees"], ["contributor"])

    def test_fetch_comments_retrieves_all_pages(self):
        first_page = [{"id": index} for index in range(analyze_issue.PAGE_SIZE)]
        second_page = [{"id": 101}]
        with patch.object(
            analyze_issue, "request_json", side_effect=[first_page, second_page]
        ) as request:
            comments = analyze_issue.fetch_comments("acme", "project", 7, "token")

        self.assertEqual(len(comments), 101)
        self.assertIn("page=1", request.call_args_list[0].args[0])
        self.assertIn("page=2", request.call_args_list[1].args[0])

    def test_request_json_surfaces_github_api_errors(self):
        error = HTTPError(
            "https://api.github.com/repos/acme/project/issues/7",
            404,
            "Not Found",
            {},
            io.BytesIO(b'{"message":"Not Found"}'),
        )
        with patch.object(analyze_issue, "urlopen", side_effect=error):
            with self.assertRaisesRegex(analyze_issue.GitHubAPIError, "HTTP 404: Not Found"):
                analyze_issue.request_json(
                    "https://api.github.com/repos/acme/project/issues/7", "token"
                )

    def test_fetch_comments_rejects_non_array_page(self):
        with patch.object(
            analyze_issue, "request_json", return_value={"message": "bad response"}
        ):
            with self.assertRaises(analyze_issue.GitHubAPIError):
                analyze_issue.fetch_comments("acme", "project", 7, "token")

    def test_target_validation_rejects_invalid_owner_and_issue(self):
        with self.assertRaises(ValueError):
            analyze_issue.validate_target("acme/other", "project", 7)
        with self.assertRaises(ValueError):
            analyze_issue.validate_target("acme", "project", 0)

    def test_write_report_creates_json_and_markdown(self):
        report = {
            "source": {"url": "https://github.com/acme/project/issues/7"},
            "issue": {
                "title": "Example",
                "state": "open",
                "author": "maintainer",
                "labels": [],
            },
            "analysis": {
                "summary": "A summary.",
                "activity": {"comment_count": 0},
                "proposed_work_items": [],
                "acceptance_criteria": [],
                "body_sections": [],
            },
            "comments": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            json_path, markdown_path = analyze_issue.write_report(report, Path(directory))
            self.assertEqual(json.loads(json_path.read_text())["issue"]["title"], "Example")
            self.assertIn("# Issue analysis: Example", markdown_path.read_text())


if __name__ == "__main__":
    unittest.main()
