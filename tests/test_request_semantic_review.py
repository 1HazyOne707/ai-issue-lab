from __future__ import annotations

import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

from scripts.request_semantic_review import (
    AgentAPIError,
    normalize_api_url,
    render_markdown,
    request_semantic_review,
    validate_response,
    write_review,
)


API_KEY = "test-agent-key-0123456789-abcdef"


def packet() -> dict:
    return {
        "schema_version": "1.0",
        "packet_type": "github_pull_request_evidence",
        "source": {
            "repository": "owner/repo",
            "pull_request_number": 17,
            "pull_request_url": "https://github.com/owner/repo/pull/17",
            "base_sha": "base-sha",
            "head_sha": "head-sha",
        },
    }


def response() -> dict:
    return {
        "taskId": "task-17",
        "operation": "pr.review",
        "status": "completed",
        "evidence": {
            "repository": "owner/repo",
            "pullRequestNumber": 17,
            "pullRequestUrl": "https://github.com/owner/repo/pull/17",
            "headSha": "head-sha",
            "limitations": [],
            "references": [
                {
                    "id": "file:src/parser.py:patch",
                    "label": "Diff patch: src/parser.py",
                    "url": "https://github.com/owner/repo/blob/head-sha/src/parser.py",
                }
            ],
        },
        "review": {
            "status": "completed",
            "modelId": "moonshotai/kimi-k2.5",
            "assessment": {
                "assessmentStatus": "completed",
                "overallRecommendation": "changes_recommended",
                "summary": "One issue needs verification.",
                "findings": [
                    {
                        "id": "F-001",
                        "title": "Input edge case",
                        "category": "correctness",
                        "severity": "medium",
                        "confidence": "medium",
                        "supportStatus": "needs_verification",
                        "observedFact": "The patch trims input.",
                        "interpretation": "Empty input behavior is unclear.",
                        "recommendation": "Check caller contract.",
                        "evidenceRefs": ["file:src/parser.py:patch"],
                    }
                ],
                "requirementAssessments": [],
                "verificationGaps": ["Caller not included."],
                "positiveObservations": [],
            },
            "referenceValidation": {
                "invalidReferences": [],
                "unsupportedFindingIds": [],
                "unsupportedRequirementCount": 0,
                "unassessedRequirementRefs": [],
            },
        },
    }


class FakeResponse(BytesIO):
    pass


class SemanticReviewClientTests(unittest.TestCase):
    def test_normalizes_base_url_and_rejects_non_https_or_query(self):
        self.assertEqual(
            normalize_api_url("https://agent.example/preview/"),
            "https://agent.example/preview/api/agent/v1",
        )
        self.assertEqual(
            normalize_api_url("https://agent.example/api/agent/v1"),
            "https://agent.example/api/agent/v1",
        )
        with self.assertRaises(ValueError):
            normalize_api_url("http://agent.example")
        with self.assertRaises(ValueError):
            normalize_api_url("https://agent.example?token=secret")
        with self.assertRaises(ValueError):
            normalize_api_url("https://user:password@agent.example")

    def test_posts_packet_with_bearer_auth_and_validates_result(self):
        expected = response()
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["method"] = request.get_method()
            seen["authorization"] = request.get_header("Authorization")
            seen["timeout"] = timeout
            seen["body"] = json.loads(request.data)
            return FakeResponse(json.dumps(expected).encode("utf-8"))

        result = request_semantic_review(
            packet(), "https://agent.example", API_KEY, opener=opener
        )
        self.assertEqual(result, expected)
        self.assertEqual(seen["url"], "https://agent.example/api/agent/v1")
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["authorization"], f"Bearer {API_KEY}")
        self.assertEqual(seen["timeout"], 90)
        self.assertEqual(seen["body"]["operation"], "pr.review")
        self.assertEqual(seen["body"]["repository"], "owner/repo")
        self.assertEqual(seen["body"]["packet"], packet())

    def test_sends_vercel_protection_bypass_header_when_configured(self):
        expected = response()

        def opener(request, timeout):
            self.assertEqual(
                request.get_header("X-vercel-protection-bypass"), "vercel-bypass-secret"
            )
            return FakeResponse(json.dumps(expected).encode("utf-8"))

        result = request_semantic_review(
            packet(),
            "https://agent.example",
            API_KEY,
            opener=opener,
            bypass_secret="vercel-bypass-secret",
        )
        self.assertEqual(result["status"], "completed")

    def test_reports_vercel_sso_redirect_as_a_protection_configuration_error(self):
        class SSOResponse(FakeResponse):
            def geturl(self):
                return "https://vercel.com/sso-api?url=https%3A%2F%2Fagent.example"

        def opener(_request, timeout):
            return SSOResponse(b"Vercel sign-in")

        with self.assertRaisesRegex(AgentAPIError, "VERCEL_AUTOMATION_BYPASS_SECRET"):
            request_semantic_review(
                packet(), "https://agent.example", API_KEY, opener=opener
            )

    def test_rejects_missing_key_or_non_packet_input_before_network_call(self):
        with self.assertRaises(ValueError):
            request_semantic_review(packet(), "https://agent.example", "short")
        with self.assertRaises(ValueError):
            request_semantic_review({"packet_type": "other"}, "https://agent.example", API_KEY)

    def test_rejects_response_for_a_different_pull_request(self):
        wrong = response()
        wrong["evidence"]["headSha"] = "different-head"

        def opener(_request, timeout):
            return FakeResponse(json.dumps(wrong).encode("utf-8"))

        with self.assertRaisesRegex(AgentAPIError, "does not match"):
            request_semantic_review(packet(), "https://agent.example", API_KEY, opener=opener)

    def test_rejects_model_citations_missing_from_the_evidence_index(self):
        wrong = response()
        wrong["review"]["assessment"]["findings"][0]["evidenceRefs"] = ["made-up-ref"]

        def opener(_request, timeout):
            return FakeResponse(json.dumps(wrong).encode("utf-8"))

        with self.assertRaisesRegex(AgentAPIError, "unresolved evidence citation"):
            request_semantic_review(packet(), "https://agent.example", API_KEY, opener=opener)

    def test_rejects_unexpected_api_response(self):
        with self.assertRaises(AgentAPIError):
            validate_response({"operation": "ci.investigate"})
        invalid = response()
        invalid["review"]["status"] = "unknown"
        with self.assertRaises(AgentAPIError):
            validate_response(invalid)

    def test_reports_http_errors_without_echoing_response_body(self):
        def opener(_request, timeout):
            raise HTTPError(
                "https://agent.example/api/agent/v1",
                403,
                "Forbidden",
                None,
                BytesIO(b'{"error":"repository_not_allowed","secret":"do-not-print"}'),
            )

        with self.assertRaisesRegex(AgentAPIError, "HTTP 403") as caught:
            request_semantic_review(packet(), "https://agent.example", API_KEY, opener=opener)
        self.assertIn("repository_not_allowed", str(caught.exception))
        self.assertNotIn("do-not-print", str(caught.exception))

    def test_renders_and_writes_review_artifacts(self):
        result = response()
        markdown = render_markdown(result)
        self.assertIn("# Semantic pull-request review", markdown)
        self.assertIn("F-001 — Input edge case", markdown)
        self.assertIn("file:src/parser.py:patch", markdown)
        self.assertIn("This is an advisory report", markdown)

        with tempfile.TemporaryDirectory() as directory:
            json_path, markdown_path = write_review(result, Path(directory))
            self.assertTrue(json_path.is_file())
            self.assertTrue(markdown_path.is_file())
            self.assertEqual(json.loads(json_path.read_text()), result)
            self.assertEqual(markdown_path.read_text(), markdown)

    def test_partial_response_without_model_assessment_is_still_valid(self):
        partial = response()
        partial["status"] = "partial"
        partial["review"]["status"] = "unavailable"
        partial["review"]["assessment"] = None
        self.assertEqual(validate_response(partial)["status"], "partial")


if __name__ == "__main__":
    unittest.main()
