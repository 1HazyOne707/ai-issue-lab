import unittest

from scripts.code_intelligence import analyze_python_source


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


if __name__ == "__main__":
    unittest.main()
