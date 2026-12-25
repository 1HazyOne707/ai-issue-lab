"""Independent source-backed current-producer controls; no external requests."""
import copy, hashlib, json, os, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from scripts import analyze_issue, build_pr_review_packet, build_triage, watch_repositories
from scripts.evidence import build_incident_findings
from scripts.provider_contract import adapt_result, ProviderContractError, discover_capabilities
from test_build_pr_review_packet import fixture

NOW="2026-12-25T10:00:00+00:00"
def issue():
    return analyze_issue.build_report("acme","widget",17,{"title":"fixture","state":"open","body":"Test","html_url":"https://github.com/acme/widget/issues/17"},[])
def ci(**source):
    return {"schema_version":"1.0","packet_type":"github_actions_failure_evidence","source":{"repository":"acme/widget","workflow_run_id":91,**source},"completeness":{"partial":True}}
class CurrentProducerControls(unittest.TestCase):
    def test_current_incident_findings_exact_payload(self):
        native=build_incident_findings("acme/widget",{"run_id":91,"run_url":"https://github.com/acme/widget/actions/runs/91","conclusion":"failure","head_sha":"a"*40},collected_at=NOW)
        wrapped=adapt_result(native)
        self.assertEqual(wrapped["source_payload"],native)
        self.assertEqual(wrapped["provider"]["skill_id"],"repository_watcher.finding_bundle")
        self.assertEqual(wrapped["collection"]["status"],"not_reported")
        self.assertEqual(wrapped["identity"]["repository"],"acme/widget")
        self.assertFalse(wrapped["evidence_semantics"]["causality_established_by_adapter"])
    def test_empty_current_findings_remain_unknown(self):
        native=build_incident_findings("acme/widget",{},collected_at=NOW)
        wrapped=adapt_result(native)
        self.assertIsNone(wrapped["identity"]["investigation_id"])
        self.assertEqual(wrapped["collection"]["status"],"not_reported")
    def test_current_watcher_actual_main_report(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);args=SimpleNamespace(owner="acme",repositories=None,lookback_hours=24,state_file=root/"state.json",output_dir=root/"report")
            event={"repository":"acme/widget","kind":"workflow_failure","id":91,"updated_at":NOW,"occurred_at":NOW,"url":"https://example.test/run/91","summary":{"name":"CI","status":"completed","conclusion":"failure","branch":"main","event":"push","incident":{"run_id":91,"run_attempt":2,"workflow_id":5,"workflow":"CI","jobs_status":"retrieved","logs_status":"retrieved","failed_jobs":[],"log_excerpts":[],"previous_successful_run":None,"evidence_errors":[]}}}
            with patch.dict(os.environ,{"GITHUB_TOKEN":"synthetic-token","GITHUB_RUN_ID":"65432"},clear=True),patch.object(watch_repositories,"parse_args",return_value=args),patch.object(watch_repositories,"discover_repositories",return_value=([{"full_name":"acme/widget"}],"public_owner_fallback")),patch.object(watch_repositories,"scan_repository",return_value=([event],[],[],True)):
                self.assertEqual(watch_repositories.main(),0)
            native=json.loads((root/"report/watch-report.json").read_text())
            wrapped=adapt_result(native)
            self.assertEqual(wrapped["source_payload"],native)
            self.assertEqual(wrapped["collection"]["status"],"not_reported")
            self.assertEqual(wrapped["identity"]["subject"]["id"],"65432")
            self.assertEqual(wrapped["identity"]["repository"],"acme/widget")
            self.assertEqual(wrapped["collection"]["collected_at"],native["generated_at"])
            self.assertIsNotNone(wrapped["identity"]["investigation_id"])
            self.assertEqual(wrapped["source_payload"]["events"][0]["summary"]["incident"]["run_attempt"],2)
    def test_actual_issue_report_and_triage_preserved(self):
        native=issue();wrapped=adapt_result(native)
        self.assertEqual(wrapped["source_payload"],native)
        self.assertEqual(wrapped["collection"]["status"],"not_reported")
        self.assertEqual(wrapped["identity"]["repository"],"acme/widget")
        record=build_triage.build_triage_record(native);wrapped=adapt_result(record)
        self.assertEqual(wrapped["source_payload"],record)
        self.assertEqual(record["actions_applied"],[])
        self.assertEqual(record["action_status"],"recommendations_only")
        self.assertEqual(wrapped["collection"]["status"],"not_reported")
    def test_actual_pr_packet(self):
        native=build_pr_review_packet.collect_packet(fixture(),"acme","widget",8)
        wrapped=adapt_result(native)
        self.assertEqual(wrapped["source_payload"],native)
        self.assertEqual(wrapped["collection"]["status"],"complete" if native["completeness"]["complete"] else "partial")
        self.assertEqual(wrapped["identity"]["revision"]["head_sha"],native["source"]["head_sha"])
    def test_mutation_after_adapter_does_not_change_snapshot_or_coverage(self):
        native=ci(run_attempt=1);wrapped=adapt_result(native);original=copy.deepcopy(native)
        native["source"]["workflow_run_id"]=99;native["completeness"]["partial"]=False
        self.assertEqual(wrapped["source_payload"],original)
        self.assertTrue(wrapped["collection"]["coverage"]["details"]["partial"])
        wrapped["collection"]["coverage"]["details"]["partial"]=False
        self.assertEqual(wrapped["source_payload"],original)
        digest=hashlib.sha256(json.dumps(original,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
        self.assertEqual(wrapped["identity"]["source_payload_digest"],digest)
    def test_explicit_run_attempt_and_artifact_identity_distinct(self):
        a=adapt_result(ci(run_attempt=1,artifact_id=10));b=adapt_result(ci(run_attempt=2,artifact_id=10));c=adapt_result(ci(run_attempt=2,artifact_id=11))
        self.assertNotEqual(a["identity"]["investigation_id"],b["identity"]["investigation_id"])
        self.assertNotEqual(b["identity"]["investigation_id"],c["identity"]["investigation_id"])
        self.assertEqual(b["identity"]["subject"]["run_attempt"],2)
        self.assertEqual(c["identity"]["subject"]["artifact_id"],11)
    def test_absent_attempt_not_invented(self):
        result=adapt_result(ci())
        self.assertNotIn("run_attempt",result["identity"]["subject"])
        self.assertNotIn("artifact_id",result["identity"]["subject"])
    def test_unknown_pr_completeness_not_partial(self):
        for native in ({},{ "complete":None},{"complete":"unknown"}):
            p={"schema_version":"1.0","packet_type":"github_pull_request_evidence","source":{},"completeness":native}
            with self.subTest(native=native):
                self.assertEqual(adapt_result(p)["collection"]["status"],"not_reported")
    def test_malformed_metadata_fails_closed(self):
        cases=[{**ci(),"source":[]},{**ci(),"source":None},{**ci(),"schema_version":99},{**ci(),"schema_version":"99.0"},{**ci(),"generated_at":"not-time"},{**ci(),"generated_at":"2026-01-01T00:00:00"},{**ci(),"generated_at":7},ci(run_attempt=0),ci(run_attempt=True),ci(artifact_id=[]),ci(workflow_run_id={})]
        for p in cases:
            with self.subTest(payload=p):
                with self.assertRaises(ProviderContractError):adapt_result(p)
    def test_non_json_payload_fails_closed(self):
        for v in (float("nan"),float("inf"),{1:"bad"},(1,2)):
            with self.subTest(value=v):
                with self.assertRaises(ProviderContractError):adapt_result({**ci(),"extra":v})
    def test_conflicting_markers_and_unknown_formats(self):
        for p in ({**ci(),"record_type":"github_work_item_triage"},{**ci(),"packet_type":"other"},{"schema_version":"1.0","evidence":[],"claims":"wrong"}):
            with self.subTest(payload=p):
                with self.assertRaises(ProviderContractError):adapt_result(p)
    def test_manifest_disclaims_legacy_standalone_producer(self):
        m=discover_capabilities()
        self.assertEqual(m["write_capabilities"],[])
        self.assertFalse(m["model_reasoning"])
        self.assertIn("legacy",m["providers"]["ci_failure_evidence.packet"]["description"].lower())
