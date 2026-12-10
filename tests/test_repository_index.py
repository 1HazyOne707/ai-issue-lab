import json
import tempfile
import unittest
from pathlib import Path

from scripts.repository_index import index_repository


class RepositoryIndexTests(unittest.TestCase):
    def write(self, root: Path, relative: str, source: str) -> None:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    def test_indexes_modules_symbols_and_cross_file_imported_calls(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, "pkg/__init__.py", "")
            self.write(root, "pkg/helpers.py", "def helper():\n    return 1\n")
            self.write(root, "pkg/client.py",
                       "from .helpers import helper as run_helper\n"
                       "def caller():\n    return run_helper()\n")
            result = index_repository(root)

        self.assertEqual(result["coverage"]["status"], "complete")
        self.assertEqual(result["execution"], "not_executed")
        self.assertIn("pkg.helpers", [item["name"] for item in result["modules"]])
        edge = next(item for item in result["call_edges"] if item["expression"] == "run_helper")
        self.assertEqual(edge["resolution"], "resolved")
        self.assertEqual(len(edge["candidate_symbol_ids"]), 1)

    def test_preserves_unresolved_and_ambiguous_calls(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, "a.py", "def work():\n    return 1\n")
            self.write(root, "b.py", "def work():\n    return 2\n"
                       "def run():\n    unknown()\n    work()\n")
            result = index_repository(root)

        unresolved = next(item for item in result["call_edges"] if item["expression"] == "unknown")
        resolved = next(item for item in result["call_edges"] if item["expression"] == "work")
        self.assertEqual(unresolved["resolution"], "unresolved")
        self.assertEqual(resolved["resolution"], "resolved")
        self.assertEqual(len(resolved["candidate_symbol_ids"]), 1)

    def test_reports_syntax_errors_and_partial_coverage(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, "good.py", "def ok():\n    pass\n")
            self.write(root, "broken.py", "def broken(:\n    pass\n")
            result = index_repository(root)

        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertEqual(next(x for x in result["files"] if x["path"] == "broken.py")["status"], "syntax_error")

    def test_ignores_virtualenv_and_symlink_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, "src/app.py", "def app():\n    pass\n")
            self.write(root, ".venv/lib/hidden.py", "def hidden():\n    pass\n")
            outside = root.parent / (root.name + "-outside.py")
            outside.write_text("def outside():\n    pass\n", encoding="utf-8")
            try:
                (root / "src" / "linked.py").symlink_to(outside)
            except OSError:
                pass
            result = index_repository(root)

        paths = [item["path"] for item in result["files"]]
        self.assertEqual(paths, ["src/app.py"])
        self.assertNotIn("hidden", [item["name"] for item in result["symbols"]])

    def test_resource_limits_are_explicit_and_output_is_repeatable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, "a.py", "def a():\n    pass\n")
            self.write(root, "b.py", "def b():\n    pass\n")
            first = index_repository(root, max_files=1)
            second = index_repository(root, max_files=1)

        self.assertEqual(first, second)
        self.assertEqual(first["coverage"]["status"], "partial")
        self.assertEqual(first["coverage"]["files_omitted_by_file_limit"], 1)
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(ValueError):
                index_repository(empty, max_total_bytes=0)


if __name__ == "__main__":
    unittest.main()
