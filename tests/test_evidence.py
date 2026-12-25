"""INTEGRATION_STATUS: structured runtime evidence promotion tests."""

import unittest
from datetime import datetime, timedelta, timezone

from scripts.evidence import assess_claim, build_incident_findings, diagnose_ci_failure, make_claim, make_evidence


NOW = "2026-12-15T22:00:00Z"


class EvidenceContractTests(unittest.TestCase):
    def evidence(self, **overrides):
        values = {
            "source_kind": "github_actions_run",
            "source_url": "https://github.com/acme/repo/actions/runs/1",
            "repository": "acme/repo",
            "collected_at": NOW,
            "content": {"conclusion": "failure"},
        }
        values.update(overrides)
        return make_evidence(**values)

    def claim(self, evidence_ids, **overrides):
        values = {
            "claim_type": "observation",
            "statement": "Workflow run 1 concluded failure.",
            "evidence_ids": evidence_ids,
            "confidence_level": "high",
            "confidence_basis": "Direct source record.",
            "definitive": True,
            "created_at": NOW,
        }
        values.update(overrides)
        return make_claim(**values)

    def test_evidence_has_stable_provenance_and_collection_time(self):
        first = self.evidence()
        second = self.evidence()
        self.assertEqual(first["evidence_id"], second["evidence_id"])
        self.assertEqual(first["source_url"], "https://github.com/acme/repo/actions/runs/1")
        self.assertEqual(first["repository"], "acme/repo")
        self.assertEqual(first["collected_at"], NOW)
        self.assertEqual(len(first["content_hash"]), 64)

    def test_supported_observation_is_verified_and_definitive(self):
        record = self.evidence()
        assessed = assess_claim(self.claim([record["evidence_id"]]), [record], now=NOW)
        self.assertEqual(assessed["assessment"]["status"], "supported")
        self.assertEqual(assessed["assessment"]["disposition"], "verified_observation")
        self.assertTrue(assessed["assessment"]["accepted"])

    def test_unsupported_definitive_claim_is_rejected(self):
        assessed = assess_claim(self.claim([]), [], now=NOW)
        self.assertEqual(assessed["assessment"]["status"], "unsupported")
        self.assertEqual(assessed["assessment"]["disposition"], "rejected_unsupported_definitive_claim")
        self.assertFalse(assessed["assessment"]["accepted"])

    def test_missing_evidence_reference_rejects_definitive_claim(self):
        assessed = assess_claim(self.claim(["ev_does_not_exist"]), [], now=NOW)
        self.assertEqual(assessed["assessment"]["status"], "missing_evidence")
        self.assertFalse(assessed["assessment"]["accepted"])

    def test_unavailable_and_stale_evidence_are_not_verified(self):
        unavailable = self.evidence(availability="unavailable")
        stale = self.evidence(
            source_url="https://github.com/acme/repo/actions/runs/2",
            expires_at="2026-12-15T21:59:59Z",
        )
        for record, expected in ((unavailable, "unavailable_evidence"), (stale, "stale_evidence")):
            assessed = assess_claim(self.claim([record["evidence_id"]]), [record], now=NOW)
            self.assertEqual(assessed["assessment"]["status"], expected)
            self.assertFalse(assessed["assessment"]["accepted"])

    def test_explicit_conflicting_values_are_not_verified(self):
        left = self.evidence(conflict_key="workflow:1:conclusion", value="success")
        right = self.evidence(
            source_url="https://github.com/acme/repo/actions/runs/1?alternate=1",
            conflict_key="workflow:1:conclusion", value="failure",
        )
        assessed = assess_claim(
            self.claim([left["evidence_id"], right["evidence_id"]]), [left, right], now=NOW,
        )
        self.assertEqual(assessed["assessment"]["status"], "conflicting_evidence")
        self.assertEqual(assessed["assessment"]["conflicting_keys"], ["workflow:1:conclusion"])
        self.assertFalse(assessed["assessment"]["accepted"])

    def test_interpretations_and_recommendations_are_not_labeled_verified(self):
        record = self.evidence()
        for kind in ("interpretation", "hypothesis", "recommendation"):
            claim = self.claim(
                [record["evidence_id"]], claim_type=kind, definitive=False,
                confidence_level="moderate",
            )
            assessed = assess_claim(claim, [record], now=NOW)
            self.assertEqual(assessed["assessment"]["status"], "supported")
            self.assertEqual(assessed["assessment"]["disposition"], "evidence_supported_not_verified")

    def test_incident_builder_adds_verified_runtime_observations_without_claiming_causation(self):
        result = build_incident_findings("acme/repo", {
            "run_id": 7, "run_url": "https://github.com/acme/repo/actions/runs/7",
            "conclusion": "failure", "head_sha": "abc123",
            "runtime_evidence": {
                "status": "verified",
                "failed_tests": [{
                    "test_id": "tests/test_app.py::test_failure",
                    "outcome": "failed",
                    "tested_commit_sha": "b" * 40,
                    "base_sha": "c" * 40,
                    "call_count": 2,
                    "calls": [
                        {"file": "src/app.py", "line": 10, "function": "app.run"},
                        {"file": "src/db.py", "line": 24, "function": "db.load"},
                    ],
                    "jobs": ["tests"],
                }],
            },
        }, collected_at=NOW)

        runtime = [
            item for item in result["evidence"]
            if item["source_kind"] == "tracer_tree_runtime"
        ]
        self.assertEqual(len(runtime), 1)
        self.assertEqual(runtime[0]["source_kind"], "tracer_tree_runtime")
        self.assertEqual(len(runtime[0]["content_hash"]), 64)
        self.assertIn("tests/test_app.py::test_failure", next(
            item["statement"] for item in result["claims"]
            if runtime[0]["evidence_id"] in item["evidence_ids"]
        ))
        self.assertEqual(runtime[0]["commit_sha"], "b" * 40)
        claim = next(
            item for item in result["claims"]
            if runtime[0]["evidence_id"] in item["evidence_ids"]
        )
        self.assertIn("does not establish causation", claim["statement"])
        self.assertIn("failed pytest node ID matched", claim["confidence"]["basis"])
        self.assertEqual(claim["claim_type"], "observation")

    def test_incident_builder_does_not_promote_partial_runtime_artifacts(self):
        result = build_incident_findings("acme/repo", {
            "run_id": 8, "run_url": "https://github.com/acme/repo/actions/runs/8",
            "conclusion": "failure", "head_sha": "def456",
            "runtime_evidence": {
                "status": "partial",
                "failed_tests": [{
                    "test_id": "tests/test_app.py::test_failure",
                    "outcome": "failed",
                    "call_count": 1,
                    "calls": [{"file": "src/app.py", "line": 10, "function": "app.run"}],
                }],
            },
        }, collected_at=NOW)

        self.assertFalse(any(
            item["source_kind"] == "tracer_tree_runtime"
            for item in result["evidence"]
        ))

    def test_incident_builder_emits_only_direct_source_observations(self):
        result = build_incident_findings("acme/repo", {
            "run_id": 1, "run_url": "https://github.com/acme/repo/actions/runs/1",
            "conclusion": "failure", "head_sha": "abc123",
            "failed_jobs": [{"name": "tests", "conclusion": "failure",
                             "url": "https://github.com/acme/repo/actions/runs/1/jobs/2"}],
            "source_contexts": [{"path": "src/app.py", "line": 8,
                                 "source_url": "https://github.com/acme/repo/blob/abc123/src/app.py"}],
        }, collected_at=NOW)
        self.assertEqual(len(result["evidence"]), 3)
        self.assertEqual(len(result["claims"]), 3)
        self.assertTrue(all(item["claim_type"] == "observation" for item in result["claims"]))
        self.assertTrue(all(item["definitive"] for item in result["claims"]))

    def test_ci_diagnosis_prioritizes_explicit_missing_module_inside_assertion_output(self):
        result = diagnose_ci_failure([{
            "job": "test", "step": "Run analyzer tests", "status": "available",
            "excerpt": "AssertionError: expected test output not found in '\\\\n/opt/python/bin/python: No module named pytest\\\\n'",
        }])
        self.assertEqual(result["status"], "identified")
        self.assertEqual(result["classification"], "missing_python_dependency")
        self.assertEqual(result["dependency"], "pytest")
        self.assertEqual(result["confidence"], "high")
        self.assertIn("No module named pytest", result["evidence"][0]["excerpt"])
        self.assertIn("does not by itself establish why", result["limitations"][0])

    def test_ci_diagnosis_does_not_infer_root_cause_from_test_failure_alone(self):
        result = diagnose_ci_failure([{
            "job": "test", "step": "Run tests", "status": "available",
            "excerpt": "FAILED tests/test_app.py::test_expected_value\nAssertionError: 1 != 2",
        }])
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["classification"], "no_supported_log_diagnosis")

    def test_ci_diagnosis_reports_multiple_missing_modules_as_ambiguous(self):
        result = diagnose_ci_failure([{
            "status": "available", "excerpt": "ModuleNotFoundError: No module named 'alpha'\nNo module named beta",
        }])
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["dependencies"], ["alpha", "beta"])


    def test_ci_diagnosis_identifies_missing_fixture_module_from_real_ci_error_shape(self):
        result = diagnose_ci_failure([{
            "job": "test", "step": "Run analyzer tests", "status": "available",
            "excerpt": "ImportError: Failed to import test module: test_end_to_end_environment\n"
                       "ModuleNotFoundError: No module named 'fixtures'",
        }])
        self.assertEqual(result["status"], "identified")
        self.assertEqual(result["classification"], "missing_python_dependency")
        self.assertEqual(result["dependency"], "fixtures")
        self.assertIn("No module named 'fixtures'", result["evidence"][0]["excerpt"])

    def test_ci_diagnosis_does_not_claim_root_cause_for_functional_assertion_failures(self):
        result = diagnose_ci_failure([{
            "job": "test", "step": "Run repository test suite", "status": "available",
            "excerpt": "FAIL: test_unresolved_linked_issue_error_is_not_treated_as_closed\n"
                       "AssertionError: 'open' != 'unresolved'",
        }])
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["classification"], "no_supported_log_diagnosis")
        self.assertEqual(result["evidence"], [])


if __name__ == "__main__":
    unittest.main()
