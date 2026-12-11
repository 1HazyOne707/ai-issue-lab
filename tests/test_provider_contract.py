import copy
import unittest

from scripts.provider_contract import (
    CONTRACT_VERSION,
    ProviderContractError,
    adapt_result,
    discover_capabilities,
)


class ProviderContractTests(unittest.TestCase):
    def test_capability_discovery_is_versioned_and_read_only(self):
        manifest = discover_capabilities()
        self.assertEqual(manifest["contract_version"], CONTRACT_VERSION)
        self.assertTrue(manifest["deterministic"])
        self.assertFalse(manifest["model_reasoning"])
        self.assertEqual(manifest["default_access"], "read_only")
        self.assertEqual(manifest["write_capabilities"], [])
        self.assertEqual(len(manifest["providers"]), 5)

    def test_issue_analyzer_output_gets_stable_identity_and_preserves_payload(self):
        payload = {
            "schema_version": "1.1",
            "generated_at": "2026-12-10T10:00:00+00:00",
            "source": {"owner": "acme", "repository": "engine", "issue_number": 17,
                       "url": "https://github.com/acme/engine/issues/17"},
            "issue": {"title": "Example", "state": "open"},
            "comments": [],
            "collection": {"status": "partial", "comments_complete": False},
        }
        original = copy.deepcopy(payload)
        first = adapt_result(payload)
        second = adapt_result(payload)
        self.assertEqual(first, second)
        self.assertEqual(first["identity"]["repository"], "acme/engine")
        self.assertEqual(first["collection"]["status"], "partial")
        self.assertEqual(first["source_payload"], original)
        self.assertEqual(payload, original)
        self.assertFalse(first["evidence_semantics"]["interpretation_performed_by_adapter"])

    def test_pull_request_packet_keeps_base_and_head_revision_and_partial_coverage(self):
        payload = {
            "schema_version": "1.0",
            "packet_type": "github_pull_request_evidence",
            "generated_at": "2026-12-10T10:00:00+00:00",
            "source": {"repository": "acme/engine", "pull_request_number": 22,
                       "pull_request_url": "https://github.com/acme/engine/pull/22",
                       "base_sha": "a" * 40, "head_sha": "b" * 40},
            "completeness": {"complete": False, "files_complete": False},
        }
        result = adapt_result(payload)
        self.assertEqual(result["identity"]["revision"]["base_sha"], "a" * 40)
        self.assertEqual(result["identity"]["revision"]["head_sha"], "b" * 40)
        self.assertEqual(result["collection"]["status"], "partial")
        self.assertEqual(result["source_payload"], payload)

    def test_ci_packet_preserves_explicit_partial_status_and_run_identity(self):
        payload = {
            "schema_version": "1.0",
            "packet_type": "github_actions_failure_evidence",
            "source": {"repository": "acme/engine", "workflow_run_id": 91,
                       "workflow_run_url": "https://github.com/acme/engine/actions/runs/91",
                       "head_sha": "c" * 40},
            "completeness": {"partial": True, "errors": ["job log unavailable"]},
            "diagnosis": "not_performed",
            "cause_claims": [],
        }
        result = adapt_result(payload)
        self.assertEqual(result["identity"]["subject"]["id"], 91)
        self.assertEqual(result["identity"]["subject"]["url"], "https://github.com/acme/engine/actions/runs/91")
        self.assertEqual(result["collection"]["status"], "partial")
        self.assertEqual(result["source_payload"]["cause_claims"], [])

    def test_watcher_finding_bundle_does_not_claim_unreported_completeness(self):
        payload = {
            "schema_version": "1.0",
            "evidence": [],
            "observations": [],
            "interpretations": [],
            "recommendations": [],
            "evaluations": [],
        }
        result = adapt_result(payload)
        self.assertEqual(result["collection"]["status"], "not_reported")
        self.assertIsNone(result["identity"]["repository"])
        self.assertIsNone(result["identity"]["investigation_id"])
        self.assertEqual(result["source_payload"], payload)

    def test_triage_record_remains_recommendations_only(self):
        payload = {
            "schema_version": "1.0",
            "record_type": "github_work_item_triage",
            "triage_id": "abc123",
            "source": {"repository": "acme/engine", "url": "https://github.com/acme/engine/issues/17"},
            "coverage": {"issue": "complete"},
            "recommendations": [{"action": "investigate"}],
            "actions_applied": [],
            "action_status": "recommendations_only",
        }
        result = adapt_result(payload)
        self.assertEqual(result["identity"]["repository"], "acme/engine")
        self.assertEqual(result["identity"]["subject"]["id"], "abc123")
        self.assertEqual(result["source_payload"]["action_status"], "recommendations_only")

    def test_unknown_formats_fail_closed(self):
        with self.assertRaises(ProviderContractError):
            adapt_result({"schema_version": "99.0", "anything": []})

    def test_adapter_does_not_mutate_caller_payload(self):
        payload = {"packet_type": "github_pull_request_evidence", "source": {},
                   "completeness": {"complete": True}}
        before = copy.deepcopy(payload)
        adapt_result(payload)
        self.assertEqual(payload, before)


if __name__ == "__main__":
    unittest.main()
