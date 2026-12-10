import unittest

from scripts.evidence_records import (
    build_evidence_bundle,
    build_evidence_record,
    build_finding,
    evaluate_finding,
)

STAMP = "2026-12-10T23:00:00Z"


class EvidenceRecordTests(unittest.TestCase):
    def evidence(self, status="available"):
        return build_evidence_record(
            kind="workflow_log_source_location",
            source={
                "repository": "owner/repo",
                "workflow_run_url": "https://example.test/run/1",
                "job": "tests",
                "step": "pytest",
                "path": "src/worker.py",
                "line": 27,
            },
            provenance="github_actions_failed_job_log",
            collected_at=STAMP,
            status=status,
        )

    def finding(self, finding_type="observation", evidence_refs=None, level="high"):
        return build_finding(
            finding_type=finding_type,
            claim="The failed-run log excerpt references src/worker.py at line 27.",
            evidence_refs=evidence_refs or [],
            confidence={"level": level, "basis": "source path and line parsed from the log excerpt"},
            created_at=STAMP,
            limitations=["A log reference does not establish causation."],
        )

    def test_evidence_identity_is_deterministic_and_provenance_is_retained(self):
        first = self.evidence()
        second = self.evidence()
        self.assertEqual(first["evidence_id"], second["evidence_id"])
        self.assertEqual(first["provenance"], "github_actions_failed_job_log")
        self.assertEqual(first["collected_at"], "2026-12-10T23:00:00+00:00")

    def test_observation_requires_resolvable_source_evidence(self):
        evidence = self.evidence()
        finding = self.finding(evidence_refs=[evidence["evidence_id"]])
        result = evaluate_finding(finding, [evidence])
        self.assertEqual(result["status"], "supported")
        self.assertFalse(result["causality_established"])

    def test_unsupported_verified_outcome_is_rejected(self):
        finding = self.finding("verified_outcome")
        result = evaluate_finding(finding, [])
        self.assertEqual(result["status"], "rejected")
        self.assertIn("missing_supporting_evidence", {item["code"] for item in result["issues"]})

    def test_verified_outcome_rejects_stale_or_conflicting_evidence(self):
        for status in ("stale", "conflicting", "truncated", "unavailable"):
            with self.subTest(status=status):
                evidence = self.evidence(status)
                finding = self.finding("verified_outcome", [evidence["evidence_id"]])
                self.assertEqual(evaluate_finding(finding, [evidence])["status"], "rejected")

    def test_interpretation_preserves_stale_evidence_as_qualified(self):
        evidence = self.evidence("stale")
        finding = self.finding("derived_result", [evidence["evidence_id"]])
        result = evaluate_finding(finding, [evidence])
        self.assertEqual(result["status"], "qualified")
        self.assertIn("evidence_stale", {item["code"] for item in result["issues"]})

    def test_conflicting_interpretation_is_qualified_not_promoted_to_fact(self):
        evidence = self.evidence("conflicting")
        finding = self.finding("hypothesis", [evidence["evidence_id"]], level="medium")
        result = evaluate_finding(finding, [evidence])
        self.assertEqual(result["status"], "qualified")
        self.assertIn("evidence_conflicting", {item["code"] for item in result["issues"]})

    def test_recommendations_are_separate_and_unsubstantiated_recommendations_are_qualified(self):
        recommendation = self.finding("recommendation")
        bundle = build_evidence_bundle(
            evidence=[],
            observations=[],
            interpretations=[],
            recommendations=[recommendation],
        )
        self.assertEqual(bundle["observations"], [])
        self.assertEqual(bundle["interpretations"], [])
        self.assertEqual(bundle["recommendations"], [recommendation])
        self.assertEqual(bundle["evaluations"][0]["status"], "qualified")

    def test_bundle_rejects_misclassified_finding_categories(self):
        recommendation = self.finding("recommendation")
        with self.assertRaises(ValueError):
            build_evidence_bundle(
                evidence=[],
                observations=[recommendation],
                interpretations=[],
                recommendations=[],
            )

    def test_missing_evidence_reference_is_not_silently_accepted(self):
        finding = self.finding("observation", ["ev_missing"])
        result = evaluate_finding(finding, [])
        self.assertEqual(result["status"], "rejected")
        self.assertIn("unresolved_evidence_reference", {item["code"] for item in result["issues"]})

    def test_timestamps_require_timezone_and_supported_status(self):
        with self.assertRaises(ValueError):
            build_evidence_record(
                kind="log",
                source={"url": "https://example.test/log"},
                provenance="github_actions",
                collected_at="2026-12-10T23:00:00",
            )
        with self.assertRaises(ValueError):
            self.evidence("mystery")

    def test_confidence_is_ordinal_not_a_probability(self):
        finding = self.finding(level="unknown")
        self.assertEqual(finding["confidence"]["level"], "unknown")
        self.assertNotIn("probability", finding["confidence"])


if __name__ == "__main__":
    unittest.main()
