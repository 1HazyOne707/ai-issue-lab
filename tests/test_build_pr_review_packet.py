import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from scripts import build_pr_review_packet as packet


class FakeClient:
    def __init__(self, values):
        self.values = values
    def get(self, path, params=None):
        key = (path, (params or {}).get("page")) if path.endswith(("check-runs", "/status")) else path
        value = self.values[key]
        if isinstance(value, Exception):
            raise value
        return value
    def collection(self, path):
        value = self.values[path]
        if isinstance(value, Exception):
            raise value
        return value


def fixture():
    root = "/repos/acme/widget"
    pr = {"html_url":"https://github.com/acme/widget/pull/8", "url":"api/pr/8",
          "title":"Implement widget", "body":"Closes #7 and fixes tools/specs#4",
          "state":"open", "draft":False, "merged":False, "changed_files":1, "commits":1,
          "user":{"login":"author"}, "base":{"sha":"base","ref":"main"},
          "head":{"sha":"head","ref":"feature"}}
    file = {"filename":"src/widget.py","status":"modified","additions":2,"deletions":1,
            "blob_url":"https://github.com/acme/widget/blob/head/src/widget.py","patch":"@@ -1 +1 @@"}
    issue = {"title":"Requirements","state":"open","html_url":"https://github.com/acme/widget/issues/7",
             "body":"## Acceptance Criteria\n- preserves API\n- handles None"}
    external = {"title":"Spec","state":"closed","html_url":"https://github.com/tools/specs/issues/4",
                "body":"## Definition of Done\n1. docs updated"}
    checks = {"total_count":1,"check_runs":[{"id":1,"name":"tests","status":"completed","conclusion":"success"}]}
    statuses = {"total_count":1,"state":"success","statuses":[{"context":"ci","state":"success"}]}
    return FakeClient({
        f"{root}/pulls/8":pr, f"{root}/pulls/8/files":[file],
        f"{root}/pulls/8/commits":[{"sha":"abc123","html_url":"https://github.com/acme/widget/commit/abc123","commit":{"message":"change"}}],
        f"{root}/pulls/8/reviews":[{"id":1,"state":"APPROVED","body":"looks good","user":{"login":"reviewer"}}],
        f"{root}/pulls/8/comments":[{"id":2,"body":"inline note","path":"src/widget.py","line":12,"diff_hunk":"@@ -10,2 +10,3 @@","user":{"login":"reviewer"}}],
        f"{root}/issues/8/comments":[{"id":3,"body":"discussion","user":{"login":"author"}}],
        (f"{root}/commits/head/check-runs",1):checks,
        (f"{root}/commits/head/status",1):statuses,
        f"{root}/commits/head/status":statuses,
        f"{root}/issues/7":issue, "/repos/tools/specs/issues/4":external,
    })


class PRPacketTests(unittest.TestCase):
    def test_target_validation(self):
        packet.validate_target("acme","widget",1)
        for args in [("bad/owner","widget",1),("acme","bad/repo",1),("acme","widget",0)]:
            with self.assertRaises(ValueError): packet.validate_target(*args)

    def test_only_explicit_closing_keywords_resolve(self):
        refs = packet.linked_issue_refs("See #9; closes #7; fixes tools/specs#4", "acme", "widget")
        self.assertEqual([x["reference"] for x in refs], ["acme/widget#7","tools/specs#4"])

    def test_acceptance_criteria_heading_extraction(self):
        got = packet.acceptance_criteria("## Context\n- ignore\n### Acceptance Criteria\n- one\n## Definition of Done\n1. two")
        self.assertEqual(got["acceptance_criteria"], ["one","two"])

    def test_collects_all_evidence_categories(self):
        result = packet.collect_packet(fixture(), "acme", "widget", 8)
        self.assertEqual(result["source"]["head_sha"], "head")
        self.assertEqual(result["changed_files"][0]["filename"], "src/widget.py")
        self.assertIn("patch", result["changed_files"][0])
        self.assertEqual(result["commits"][0]["sha"], "abc123")
        self.assertEqual(result["ci"]["check_runs"]["items"][0]["conclusion"], "success")
        self.assertEqual(result["ci"]["combined_status"]["state"], "success")
        self.assertEqual(len(result["discussion"]["reviews"]), 1)
        self.assertEqual(len(result["discussion"]["inline_review_comments"]), 1)
        self.assertEqual(result["discussion"]["inline_review_comments"][0]["path"], "src/widget.py")
        self.assertEqual(len(result["discussion"]["pr_discussion_comments"]), 1)
        self.assertEqual([x["criterion"] for x in result["requirements"]["acceptance_criteria"]],
                         ["preserves API","handles None","docs updated"])
        self.assertTrue(result["completeness"]["complete"])
        self.assertEqual(result["assessment"]["status"], "not_performed")

    def test_missing_patch_and_file_count_mismatch_are_incomplete(self):
        client = fixture()
        client.values["/repos/acme/widget/pulls/8"]["changed_files"] = 2
        client.values["/repos/acme/widget/pulls/8/files"][0].pop("patch")
        result = packet.collect_packet(client,"acme","widget",8)
        self.assertFalse(result["completeness"]["complete"])
        self.assertFalse(result["completeness"]["changed_file_list"])
        self.assertFalse(result["completeness"]["patches"])

    def test_markdown_and_output_files(self):
        result = packet.collect_packet(fixture(),"acme","widget",8)
        markdown = packet.render_markdown(result)
        self.assertIn("## Changed files",markdown)
        self.assertIn("## CI evidence",markdown)
        self.assertIn("src/widget.py:12",markdown)
        self.assertIn("no correctness, security, or quality verdict",markdown)
        with tempfile.TemporaryDirectory() as directory:
            jp, mp = packet.write_packet(result,Path(directory))
            self.assertEqual(json.loads(jp.read_text())["source"]["pull_request_number"],8)
            self.assertIn("# PR evidence packet",mp.read_text())

    def test_collection_paginates(self):
        client = packet.GitHubClient("token")
        pages = [[{"id":i} for i in range(100)],[{"id":100}]]
        seen = []
        def fake_get(path, params=None):
            seen.append(params["page"])
            return pages[len(seen)-1]
        with patch.object(client,"get",side_effect=fake_get):
            result = client.collection("/repos/acme/widget/issues")
        self.assertEqual(len(result),101)
        self.assertEqual(seen,[1,2])

    def test_main_reports_missing_token_without_traceback(self):
        stderr = io.StringIO()
        with patch.dict(packet.os.environ, {}, clear=True), patch(
            "sys.argv", ["build_pr_review_packet", "--owner", "acme", "--repo", "widget", "--pr", "8"]
        ), contextlib.redirect_stderr(stderr):
            result = packet.main()
        self.assertEqual(result, 1)
        self.assertIn("PR review packet collection failed: GITHUB_TOKEN is required", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_api_path_rejects_absolute_url(self):
        client = packet.GitHubClient("token")
        with self.assertRaises(ValueError):
            client.get("https://evil.example/path")


if __name__ == "__main__":
    unittest.main()
