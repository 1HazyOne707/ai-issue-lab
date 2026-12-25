import unittest

from scripts.code_intelligence import analyze_python_source, changed_python_symbols, trace_test_to_source


class CodeIntelligenceTests(unittest.TestCase):
    def test_analyzes_python_scope_imports_and_calls_without_execution(self):
        source = '''import os\nfrom pathlib import Path\n\nclass Worker:\n    def run(self, value):\n        result = Path(value)\n        return os.fspath(result)\n'''
        result = analyze_python_source("src/worker.py", source, 7)
        self.assertEqual(result["status"], "parsed")
        self.assertEqual(result["execution"], "not_executed")
        self.assertEqual([item["name"] for item in result["scope"]], ["Worker", "run"])
        self.assertEqual([item["module"] for item in result["imports"]], ["os", "pathlib"])
        self.assertEqual([item["name"] for item in result["calls_in_innermost_scope"]], ["Path", "fspath"])

    def test_reports_syntax_error_without_executing_source(self):
        result = analyze_python_source("src/broken.py", "def broken(:\n    pass\n", 1)
        self.assertEqual(result["status"], "syntax_error")
        self.assertEqual(result["syntax_error"]["line"], 1)
        self.assertEqual(result["execution"], "not_executed")

    def test_rejects_paths_that_escape_repository(self):
        result = analyze_python_source("../outside.py", "pass\n", 1)
        self.assertEqual(result["status"], "rejected_unsafe_path")

    def test_rejects_invalid_line_and_oversized_source(self):
        self.assertEqual(analyze_python_source("src/a.py", "pass\n", 0)["status"], "invalid_line")
        huge = "#" + ("x" * (512 * 1024))
        self.assertEqual(analyze_python_source("src/a.py", huge, 1)["status"], "source_too_large_or_invalid")

    def test_reports_top_level_line_with_no_enclosing_scope(self):
        result = analyze_python_source("src/a.py", "import json\nvalue = json.loads('{}')\n", 2)
        self.assertEqual(result["status"], "parsed")
        self.assertEqual(result["scope"], [])
        self.assertEqual(result["calls_in_innermost_scope"][0]["name"], "loads")

    def test_maps_changed_diff_lines_to_python_symbols(self):
        source = "import re\nCLOSING_REFERENCE = re.compile(r'\\bCloses\\s+#(?P<number>\\d+)')\n\ndef _issue_triage(report):\n    return CLOSING_REFERENCE.search(report)\n"
        patch = "@@ -1,1 +1,2 @@\n import re\n+CLOSING_REFERENCE = re.compile(r'\\bCloses\\s+#(?P<number>\\d+)')\n"
        result = changed_python_symbols(source, patch)
        self.assertEqual(result["status"], "parsed")
        self.assertIn("CLOSING_REFERENCE", result["changed_symbols"])
        self.assertNotIn("_issue_triage", result["changed_symbols"])
        self.assertEqual(result["changed_lines"], [2])

    def test_traces_failed_test_assertion_to_reachable_source_global(self):
        test_source = """import unittest\nfrom scripts import build_triage\ndef issue_report():\n    return {\"issue\": {}, \"source\": {}}\nclass TestTriage(unittest.TestCase):\n    def test_linked_work_is_preserved(self):\n        record = build_triage.build_triage_record(issue_report())\n        self.assertEqual(record[\"linked_work\"][0][\"reference\"], \"acme/widget#9\")\n"""
        implementation_source = """import re\nCLOSING_REFERENCE = re.compile(r'\\bCloses\\s+#(?P<number>\\d+)')\ndef _issue_triage(report):\n    linked_work = []\n    for match in CLOSING_REFERENCE.finditer(report):\n        linked_work.append(match.group(\"number\"))\n    return {\"linked_work\": linked_work}\ndef build_triage_record(report):\n    return _issue_triage(report)\n"""
        result = trace_test_to_source(
            test_source, "test_linked_work_is_preserved", implementation_source, "build_triage",
        )
        self.assertEqual(result["status"], "traced")
        self.assertIn("linked_work", result["asserted_fields"])
        self.assertIn("build_triage_record", result["entrypoints"])
        self.assertIn("_issue_triage", result["output_functions"])
        self.assertEqual(result["selected_dispatch_branch"], "_issue_triage")
        self.assertNotIn("_pr_triage", result["output_functions"])
        self.assertIn("CLOSING_REFERENCE", result["source_symbols"])
        self.assertTrue(result["source_symbol_lines"]["CLOSING_REFERENCE"])
        self.assertNotIn("FAILURE_CONCLUSIONS", result["source_symbols"])
        self.assertEqual(result["execution"], "not_executed")

    def test_traces_pytest_assertions_and_monkeypatch_mismatch_to_failure_site(self):
        test_source = """from models import tesseract_hem_bridge

def test_forward_replay_batches(tmp_path, monkeypatch):
    batches = []
    singles = []
    def ingest_batch(events, *, core, persist):
        batches.append(events)
    def ingest_single(event, *, core, persist):
        singles.append(event)
    monkeypatch.setattr(tesseract_hem_bridge, "ingest_market_bar_batch_through_core", ingest_batch)
    monkeypatch.setattr(tesseract_hem_bridge, "ingest_event_through_core", ingest_single)
    result = tesseract_hem_bridge.ingest_chronological_event_log_through_core(
        tmp_path, core=object(), persist=False
    )
    assert batches == [["bar-a", "bar-b"]]
    assert singles == ["opportunity"]
    assert result["events_seen"] == 3
"""
        implementation_source = """def ingest_source_event_batch_through_core(events, *, core, persist=True):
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
"""
        result = trace_test_to_source(
            test_source, "test_forward_replay_batches", implementation_source,
            "tesseract_hem_bridge", failure_line=4,
        )
        self.assertEqual(result["status"], "partial_trace")
        self.assertIn("batches", result["asserted_names"])
        self.assertIn("singles", result["asserted_names"])
        self.assertIn("events_seen", result["asserted_fields"])
        self.assertEqual(
            result["monkeypatched_targets"],
            ["ingest_event_through_core", "ingest_market_bar_batch_through_core"],
        )
        self.assertEqual(
            result["unmatched_monkeypatch_targets"],
            ["ingest_event_through_core", "ingest_market_bar_batch_through_core"],
        )
        self.assertIn("ingest_source_event_batch_through_core", result["observed_calls"])
        self.assertEqual(result["failure_site"]["function"], "ingest_source_event_batch_through_core")
        self.assertEqual(result["failure_site"]["line"], 4)
        self.assertIn("core.space", result["failure_site"]["line_attributes"])
        self.assertIn("ingest_chronological_event_log_through_core", result["failure_site"]["reachable_callers"])
        self.assertIn(
            {"parameter": "core", "test_expression": "object()",
             "caller": "ingest_chronological_event_log_through_core",
             "binding_scope": "test_entrypoint_argument"},
            result["failure_site"]["argument_bindings"],
        )
        self.assertEqual(result["execution"], "not_executed")

    def test_test_to_source_trace_stays_unresolved_without_import_link(self):
        result = trace_test_to_source(
            "def test_x():\n    self.assertEqual(record[\"value\"], 1)\n",
            "test_x", "def unrelated():\n    return 1\n", "unrelated",
        )
        self.assertEqual(result["status"], "implementation_module_not_imported")

    def test_pr_test_helper_selects_pr_dispatch_branch(self):
        test_source = """from scripts import build_triage\ndef pr_packet():\n    packet = {\"packet_type\": \"github_pull_request_evidence\"}\n    return packet\nclass TestTriage:\n    def test_linked_issue_error(self):\n        packet = pr_packet()\n        packet[\"completeness\"][\"linked_issue_errors\"] = []\n        record = build_triage.build_triage_record(packet)\n        self.assertEqual(record[\"linked_work\"][0][\"target_state\"], \"unresolved\")\n"""
        implementation_source = """FAILURE_CONCLUSIONS = {\"failure\"}\nCLOSING_REFERENCE = None\ndef _issue_triage(report):\n    linked_work = []\n    CLOSING_REFERENCE.finditer(\"\")\n    return {\"linked_work\": linked_work}\ndef _pr_triage(packet):\n    completeness = packet.get(\"completeness\", {})\n    linked_errors = completeness.get(\"linked_issue_errors\") or []\n    linked_work = []\n    for item in linked_errors:\n        linked_work.append({\"target_state\": \"unresolved\"})\n    return {\"linked_work\": linked_work}\ndef build_triage_record(report):\n    if report.get(\"packet_type\"):\n        return _pr_triage(report)\n    return _issue_triage(report)\n"""
        result = trace_test_to_source(test_source, "test_linked_issue_error", implementation_source, "build_triage")
        self.assertEqual(result["selected_dispatch_branch"], "_pr_triage")
        self.assertNotIn("CLOSING_REFERENCE", result["source_symbols"])
        self.assertNotIn("FAILURE_CONCLUSIONS", result["source_symbols"])
        self.assertIn("linked_errors", result["source_symbols"])
        self.assertTrue(result["source_symbol_lines"]["linked_errors"])

    def test_changed_symbol_extraction_does_not_promote_every_name_in_enclosing_function(self):
        source = """def process(items):\n    linked_errors = items.get(\"linked_issue_errors\")\n    linked_work = []\n    for item in linked_errors:\n        linked_work.append(item)\n    unrelated = FAILURE_CONCLUSIONS\n    return linked_work\n"""
        patch = "@@ -5,0 +6,1 @@\n+    unrelated = FAILURE_CONCLUSIONS\n"
        result = changed_python_symbols(source, patch)
        self.assertIn("unrelated", result["changed_symbols"])
        self.assertIn("FAILURE_CONCLUSIONS", result["changed_symbols"])
        self.assertNotIn("linked_errors", result["changed_symbols"])
        self.assertNotIn("linked_work", result["changed_symbols"])


if __name__ == "__main__":
    unittest.main()
