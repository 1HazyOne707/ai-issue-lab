import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.repository_index import index_repository


class RepositoryIndexTests(unittest.TestCase):
    def write(self, root: Path, relative: str, source: str) -> None:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8')

    def test_symbol_records_include_revision_comparison_fingerprints(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, "sample.py", "def convert(value: int) -> str:\n    return str(value)\n")
            result = index_repository(root)
        symbol = next(item for item in result["symbols"] if item["name"] == "convert")
        self.assertEqual(result["schema_version"], "1.2")
        self.assertIn("value: int", symbol["signature"])
        self.assertTrue(symbol["signature_fingerprint"])
        self.assertEqual(len(symbol["definition_fingerprint"]), 64)
        self.assertIn("parent_qualified_name", symbol)

    def test_index_can_embed_exact_repository_revision_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, "sample.py", "def f(): return 1\n")
            result = index_repository(root, repository_id="owner/repo", revision="commit-sha")
            self.assertEqual(result["repository"]["id"], "owner/repo")
            self.assertEqual(result["repository"]["revision"], "commit-sha")
            with self.assertRaises(ValueError):
                index_repository(root, repository_id="owner/repo")

    def test_cross_file_relative_import_alias_resolves(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, 'pkg/__init__.py', '')
            self.write(root, 'pkg/helpers.py', 'def helper():\n    return 1\n')
            self.write(root, 'pkg/client.py', 'from .helpers import helper as run_helper\ndef caller():\n    return run_helper()\n')
            result = index_repository(root)
        edge = next(x for x in result['call_edges'] if x['expression'] == 'run_helper')
        self.assertEqual(edge['resolution'], 'resolved')
        self.assertEqual(len(edge['candidate_symbol_ids']), 1)
        imported = next(x for x in result['imports'] if x['local_name'] == 'run_helper')
        self.assertEqual(imported['target_module'], 'pkg.helpers')
        self.assertEqual(imported['resolution'], 'resolved')

    def test_dotted_import_preserves_full_module_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, 'pkg/__init__.py', '')
            self.write(root, 'pkg/sub.py', 'VALUE = 1\n')
            self.write(root, 'client.py', 'import pkg.sub\n')
            result = index_repository(root)
        record = next(x for x in result['imports'] if x['path'] == 'client.py')
        self.assertEqual(record['target_module'], 'pkg')
        self.assertEqual(record['imported_name'], 'pkg.sub')

    def test_duplicate_definitions_are_ambiguous(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, 'module.py', 'if condition:\n    def work(): pass\nelse:\n    def work(): pass\ndef run():\n    work()\n')
            result = index_repository(root)
        edge = next(x for x in result['call_edges'] if x['expression'] == 'work')
        self.assertEqual(edge['resolution'], 'ambiguous')
        self.assertEqual(len(edge['candidate_symbol_ids']), 2)

    def test_unknown_calls_remain_unresolved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, 'module.py', 'def run():\n    missing()\n')
            result = index_repository(root)
        edge = next(x for x in result['call_edges'] if x['expression'] == 'missing')
        self.assertEqual(edge['resolution'], 'unresolved')

    def test_syntax_errors_mark_coverage_partial(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, 'good.py', 'def ok(): pass\n')
            self.write(root, 'broken.py', 'def broken(:\n    pass\n')
            result = index_repository(root)
        self.assertEqual(result['coverage']['status'], 'partial')
        self.assertEqual(next(x for x in result['files'] if x['path'] == 'broken.py')['status'], 'syntax_error')

    def test_ignored_directories_and_symlink_files_are_excluded(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, 'src/app.py', 'def app(): pass\n')
            self.write(root, '.venv/lib/hidden.py', 'def hidden(): pass\n')
            outside = root.parent / (root.name + '-outside.py')
            outside.write_text('def outside(): pass\n', encoding='utf-8')
            try:
                (root / 'src' / 'linked.py').symlink_to(outside)
            except OSError:
                pass
            result = index_repository(root)
        self.assertEqual([x['path'] for x in result['files']], ['src/app.py'])

    def test_file_and_total_size_limits_are_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, 'large.py', 'x = 123456789\n')
            self.write(root, 'small.py', 'x = 1\n')
            per_file = index_repository(root, max_file_bytes=5)
            total = index_repository(root, max_total_bytes=8)
        self.assertEqual(next(x for x in per_file['files'] if x['path'] == 'large.py')['status'], 'skipped_file_too_large')
        self.assertEqual(per_file['coverage']['status'], 'partial')
        self.assertEqual(total['coverage']['status'], 'partial')
        self.assertGreater(total['coverage']['files_skipped_by_total_size_limit'], 0)

    def test_cli_json_is_valid_and_repeatable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write(root, 'module.py', 'def work(): return 1\n')
            first = index_repository(root)
            second = index_repository(root)
            completed = subprocess.run([sys.executable, '-m', 'scripts.repository_index', str(root)], capture_output=True, text=True, check=False)
        self.assertEqual(first, second)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), first)

    def test_target_source_is_not_executed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / 'executed.txt'
            self.write(root, 'danger.py', 'from pathlib import Path\nPath(' + repr(str(marker)) + ').write_text(\'executed\')\n')
            index_repository(root)
            self.assertFalse(marker.exists())


if __name__ == '__main__':
    unittest.main()
