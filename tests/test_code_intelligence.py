import unittest

from scripts.code_intelligence import analyze_python_source, extract_python_fixture_contexts, extract_python_symbol_contexts


class CodeIntelligenceTests(unittest.TestCase):
    def test_analyzes_python_scope_imports_and_calls_without_execution(self):
        source = '''import os\nfrom pathlib import Path\n\nclass Worker:\n    def run(self, value):\n        result = Path(value)\n        return os.fspath(result)\n'''
        result = analyze_python_source("src/worker.py", source, 7)
        self.assertEqual(result["status"], "parsed")
        self.assertEqual(result["execution"], "not_executed")
        self.assertEqual([item["name"] for item in result["scope"]], ["Worker", "run"])
        self.assertEqual([item["module"] for item in result["imports"]], ["os", "pathlib"])
        self.assertEqual([item["name"] for item in result["calls_in_innermost_scope"]], ["Path", "fspath"])

    def test_extracts_complete_test_scope_and_transitive_local_helpers(self):
        source = '''def build_record(packet):
    return classify(packet)

def classify(packet):
    return normalize(packet)

def normalize(packet):
    return packet.get("state")

def make_fixture():
    return {"state": "open"}

def test_behavior():
    packet = make_fixture()
    return build_record(packet)
'''
        result = extract_python_symbol_contexts(
            "tests/test_behavior.py", source, ["test_behavior"],
        )
        self.assertEqual(result["status"], "parsed")
        self.assertEqual(
            [item["name"] for item in result["symbols"]],
            ["test_behavior", "make_fixture", "build_record", "classify", "normalize"],
        )
        self.assertIn("packet = make_fixture()", result["symbols"][0]["excerpt"])
        self.assertIn("return packet.get", result["symbols"][-1]["excerpt"])
        self.assertEqual(result["execution"], "not_executed")

    def test_symbol_context_extraction_follows_injected_fixture_parameters(self):
        source = "def database_fixture():\n    return object()\n\ndef test_query(database_fixture):\n    return database_fixture\n"
        result = extract_python_symbol_contexts("tests/test_query.py", source, ["test_query"])
        self.assertEqual([item["name"] for item in result["symbols"]], ["test_query", "database_fixture"])

    def test_symbol_context_extraction_includes_referenced_module_constants(self):
        source = "PATTERN = compile(\"x\")\n\ndef classify(value):\n    return PATTERN.search(value)\n"
        result = extract_python_symbol_contexts("src/triage.py", source, ["classify"])
        self.assertEqual([item["name"] for item in result["symbols"]], ["classify", "PATTERN"])
        self.assertIn("PATTERN = compile", result["symbols"][1]["excerpt"])

    def test_symbol_context_extraction_rejects_unsafe_paths(self):
        result = extract_python_symbol_contexts("../outside.py", "def f(): pass", ["f"])
        self.assertEqual(result["status"], "rejected_unsafe_path")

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


    def test_resolves_cross_file_fixture_and_transitive_fixture_dependencies(self):
        test_source = "def test_query(database):\n    assert database.status == 'ready'\n"
        conftest = """from pytest import fixture as fx

@fx
def engine():
    return build_engine()

def build_engine():
    return object()

@fx
def database(engine):
    return engine
"""
        result = extract_python_fixture_contexts(
            "tests/test_query.py", test_source, "test_query",
            [{"path": "tests/conftest.py", "source": conftest}],
        )
        self.assertEqual(result["status"], "parsed")
        self.assertEqual(result["requested_fixtures"], ["database"])
        self.assertEqual(
            [item["fixture_name"] for item in result["symbols"] if item["symbol_role"] == "fixture"],
            ["database", "engine"],
        )
        self.assertEqual(result["symbols"][0]["path"], "tests/conftest.py")
        self.assertIn("def build_engine", "\n".join(item["excerpt"] for item in result["symbols"]))

    def test_nearer_conftest_fixture_overrides_repository_root_fixture(self):
        test_source = "def test_config(config):\n    assert config\n"
        root = "import pytest\n@pytest.fixture\ndef config():\n    return 'root'\n"
        nested = "import pytest\n@pytest.fixture()\ndef config():\n    return 'nested'\n"
        result = extract_python_fixture_contexts(
            "tests/unit/test_config.py", test_source, "test_config",
            [
                {"path": "tests/unit/conftest.py", "source": nested},
                {"path": "conftest.py", "source": root},
            ],
        )
        self.assertEqual(len(result["symbols"]), 1)
        self.assertEqual(result["symbols"][0]["path"], "tests/unit/conftest.py")
        self.assertIn("nested", result["symbols"][0]["excerpt"])
        self.assertNotIn("root", result["symbols"][0]["excerpt"])

    def test_nested_fixture_override_wins_for_dependency_of_outer_fixture(self):
        test_source = "def test_database(database):\n    assert database\n"
        root = """import pytest

@pytest.fixture
def database(engine):
    return engine

@pytest.fixture
def engine():
    return "root engine"
"""
        nested = """import pytest

@pytest.fixture
def engine():
    return "nested engine"
"""
        result = extract_python_fixture_contexts(
            "tests/unit/test_database.py", test_source, "test_database",
            [
                {"path": "tests/unit/conftest.py", "source": nested},
                {"path": "conftest.py", "source": root},
            ],
        )
        fixture_symbols = [item for item in result["symbols"] if item["symbol_role"] == "fixture"]
        self.assertEqual(
            [(item["fixture_name"], item["path"]) for item in fixture_symbols],
            [("database", "conftest.py"), ("engine", "tests/unit/conftest.py")],
        )
        self.assertNotIn("root engine", "\n".join(item["excerpt"] for item in result["symbols"]))

    def test_discovers_autouse_fixture_and_its_dependencies(self):
        test_source = "def test_state():\n    assert True\n"
        conftest = """import pytest as pt

@pt.fixture(autouse=True)
def prepare_state(database):
    return database

@pt.fixture(name="database")
def database_fixture():
    return create_database()

def create_database():
    return object()
"""
        result = extract_python_fixture_contexts(
            "tests/test_state.py", test_source, "test_state",
            [{"path": "tests/conftest.py", "source": conftest}],
        )
        self.assertEqual(result["autouse_fixtures"], ["prepare_state"])
        self.assertEqual(
            [item["fixture_name"] for item in result["symbols"] if item["symbol_role"] == "fixture"],
            ["prepare_state", "database"],
        )
        self.assertTrue(result["symbols"][0]["fixture_autouse"])

    def test_reports_fixture_names_without_definitions_as_unresolved(self):
        result = extract_python_fixture_contexts(
            "tests/test_state.py", "def test_state(database):\n    assert database\n",
            "test_state", [],
        )
        self.assertEqual(result["status"], "unresolved_fixtures")
        self.assertEqual(result["unresolved_fixtures"], ["database"])


if __name__ == "__main__":
    unittest.main()
