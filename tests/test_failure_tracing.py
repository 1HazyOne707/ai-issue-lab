# INTEGRATION_STATUS (2026-12-18): These tests validate static AST/test-to-source
# tracing and failed-test source resolution. They do not test Tracer Tree,
# runtime event collection, or runtime-to-test attribution. See
# docs/tracer-tree-integration-status.md.

import base64
import unittest
from unittest.mock import patch

from scripts.code_intelligence import trace_test_to_source
from scripts.watch_repositories import extract_failed_test_nodeids, _pytest_nodeid_exists, trace_failed_tests


class FailureTracingTests(unittest.TestCase):
    def test_extracts_timestamped_pytest_nodeid_and_deduplicates(self):
        excerpts = [{
            "job": "market-data-coverage",
            "step": "pytest",
            "excerpt": (
                "2026-12-10T23:50:55.3920516Z FAILED "
                "tests/test_tesseract_market_history.py::test_forward_replay[case-a] - AssertionError\n"
                "FAILED tests/test_tesseract_market_history.py::test_forward_replay[case-a] - AssertionError\n"
                "FAILED ../outside.py::test_escape - AssertionError\n"
            ),
        }]
        result = extract_failed_test_nodeids(excerpts)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["test_file"], "tests/test_tesseract_market_history.py")
        self.assertEqual(result[0]["test_id"], "test_forward_replay[case-a]")

    def test_pytest_assertions_detect_unmatched_monkeypatch_and_failure_site_binding(self):
        test_source = '''from models import tesseract_hem_bridge

def test_forward_replay(tmp_path, monkeypatch):
    batches = []
    singles = []
    def ingest_batch(events, *, core, persist):
        batches.append(events)
    def ingest_single(event, *, core, persist):
        singles.append(event)
    monkeypatch.setattr(tesseract_hem_bridge, "ingest_market_bar_batch_through_core", ingest_batch)
    monkeypatch.setattr(tesseract_hem_bridge, "ingest_event_through_core", ingest_single)
    result = tesseract_hem_bridge.ingest_chronological_event_log_through_core(tmp_path, core=object(), persist=False)
    assert batches == [["bar-a", "bar-b"]]
    assert singles == ["opportunity"]
    assert result["events_seen"] == 3
'''
        implementation_source = '''def ingest_source_event_batch_through_core(events, *, core, persist=True):
    if not events:
        return {}
    processed = getattr(core.space, "_trading_ingested_event_ids", None)
    return {"events_seen": len(events)}

def ingest_market_bar_batch_through_core(events, *, core, persist=True):
    return {}

def ingest_event_through_core(event, *, core, persist=True):
    return {}

def ingest_chronological_event_log_through_core(path, *, core, persist=True):
    def flush_batch():
        return ingest_source_event_batch_through_core([], core=core, persist=persist)
    return flush_batch()
'''
        result = trace_test_to_source(
            test_source, "test_forward_replay", implementation_source,
            "tesseract_hem_bridge", failure_line=4,
        )
        self.assertEqual(result["status"], "partial_trace")
        self.assertIn("events_seen", result["asserted_fields"])
        self.assertEqual(
            result["unmatched_monkeypatch_targets"],
            ["ingest_event_through_core", "ingest_market_bar_batch_through_core"],
        )
        self.assertIn("ingest_source_event_batch_through_core", result["observed_calls"])
        self.assertEqual(result["failure_site"]["function"], "ingest_source_event_batch_through_core")
        self.assertIn("core.space", result["failure_site"]["line_attributes"])
        self.assertTrue(any(
            item.get("parameter") == "core" and item.get("test_expression") == "object()"
            and item.get("binding_scope") == "test_entrypoint_argument"
            for item in result["failure_site"]["argument_bindings"]
        ))
        self.assertEqual(result["execution"], "not_executed")

    def test_verifies_exact_pytest_nodeid_and_parameterized_method(self):
        source = "class TestReplay:\n    def test_batches(self):\n        pass\n"
        self.assertTrue(_pytest_nodeid_exists(source, "TestReplay::test_batches[case-a]"))
        self.assertFalse(_pytest_nodeid_exists(source, "TestReplay::test_missing"))

    def test_revision_bound_fetch_and_trace_connects_failed_test_to_traceback_source(self):
        test_source = "from pkg import sample\n\ndef test_behavior():\n    result = sample.run(core=object())\n    assert result[\"count\"] == 1\n"
        implementation_source = "def consume(*, core):\n    return getattr(core.space, \"items\", [])\n\ndef run(*, core):\n    return {\"count\": len(consume(core=core))}\n"
        def payload(source):
            return {"encoding": "base64", "size": len(source.encode()),
                    "content": base64.b64encode(source.encode()).decode()}
        def request(path, token, params):
            if path.endswith("/tests/test_sample.py"):
                return payload(test_source)
            if path.endswith("/pkg/sample.py"):
                return payload(implementation_source)
            raise AssertionError(path)
        logs = [{"excerpt": "FAILED tests/test_sample.py::test_behavior - AttributeError"}]
        contexts = [{"path": "pkg/sample.py", "line": 2, "status": "available"}]
        with patch("scripts.watch_repositories.request_json", side_effect=request):
            result = trace_failed_tests("owner/repo", "token", "deadbeef", logs, contexts)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "partial_trace")
        self.assertEqual(result[0]["implementation_path"], "pkg/sample.py")
        self.assertIn("core.space", result[0]["failure_site"]["line_attributes"])

    def test_missing_implementation_import_remains_unresolved(self):
        result = trace_test_to_source(
            'def test_x():\n    assert record["value"] == 1\n',
            "test_x", "def unrelated():\n    return 1\n", "unrelated",
        )
        self.assertEqual(result["status"], "implementation_module_not_imported")


if __name__ == "__main__":
    unittest.main()
