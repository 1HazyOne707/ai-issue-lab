import tempfile
import unittest
from pathlib import Path

from scripts.control_flow import build_control_flow
from scripts.repository_index import index_repository


class ControlFlowTests(unittest.TestCase):
    def analyze(self, source: str):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        (root / "sample.py").write_text(source, encoding="utf-8")
        index = index_repository(root)
        result = build_control_flow(
            index, root, repository_id="fixture/repo", revision="fixture-sha"
        )
        temporary.cleanup()
        return result

    def function(self, result, name):
        return next(item for item in result["functions"] if item["qualified_name"] == name)

    def test_if_elif_else_and_early_returns_have_branch_edges(self):
        result = self.analyze(
            "def choose(value):\n"
            "    if value == 1:\n"
            "        return 'one'\n"
            "    elif value == 2:\n"
            "        return 'two'\n"
            "    else:\n"
            "        return 'other'\n"
        )
        cfg = self.function(result, "choose")
        self.assertEqual(sum(n["kind"] == "branch" for n in cfg["nodes"]), 2)
        self.assertEqual(sum(n["kind"] == "return" for n in cfg["nodes"]), 3)
        self.assertTrue(any(e["kind"] == "true" for e in cfg["edges"]))
        self.assertTrue(any(e["kind"] == "false" for e in cfg["edges"]))

    def test_loops_break_and_continue_have_distinct_targets(self):
        result = self.analyze(
            "def scan(items):\n"
            "    for item in items:\n"
            "        if item is None:\n"
            "            continue\n"
            "        if item == 0:\n"
            "            break\n"
            "    return item\n"
        )
        cfg = self.function(result, "scan")
        kinds = [n["kind"] for n in cfg["nodes"]]
        self.assertIn("loop_condition", kinds)
        self.assertIn("break", kinds)
        self.assertIn("continue", kinds)
        self.assertTrue(any(e["kind"] == "loop_body" for e in cfg["edges"]))
        self.assertTrue(any(e["kind"] == "loop_exhausted" for e in cfg["edges"]))

    def test_try_except_else_finally_paths_are_explicit(self):
        result = self.analyze(
            "def run():\n"
            "    try:\n"
            "        work()\n"
            "    except ValueError:\n"
            "        recover()\n"
            "    else:\n"
            "        finish()\n"
            "    finally:\n"
            "        cleanup()\n"
        )
        cfg = self.function(result, "run")
        kinds = [n["kind"] for n in cfg["nodes"]]
        self.assertIn("try_entry", kinds)
        self.assertIn("exception_handler", kinds)
        self.assertIn("finally_entry", kinds)
        self.assertTrue(any(e["kind"] == "potential_exception" for e in cfg["edges"]))
        self.assertTrue(any(e["kind"] == "handler_body" for e in cfg["edges"]))
        self.assertTrue(any(e["kind"] == "finally_execute" for e in cfg["edges"]))

    def test_return_inside_try_executes_finally_before_exit(self):
        result = self.analyze(
            "def value():\n"
            "    try:\n"
            "        return 7\n"
            "    finally:\n"
            "        cleanup()\n"
        )
        cfg = self.function(result, "value")
        return_node = next(n for n in cfg["nodes"] if n["kind"] == "return")
        edge = next(e for e in cfg["edges"] if e["source"] == return_node["id"] and e["kind"] == "return")
        target = next(n for n in cfg["nodes"] if n["id"] == edge["target"])
        self.assertEqual(target["kind"], "finally_entry")

    def test_raise_routes_to_handlers_and_preserves_unhandled_path(self):
        result = self.analyze(
            "def fail():\n"
            "    try:\n"
            "        raise ValueError('bad')\n"
            "    except ValueError:\n"
            "        recover()\n"
            "    finally:\n"
            "        cleanup()\n"
        )
        cfg = self.function(result, "fail")
        raise_node = next(n for n in cfg["nodes"] if n["kind"] == "raise")
        outgoing = [e["kind"] for e in cfg["edges"] if e["source"] == raise_node["id"]]
        self.assertIn("raise_to_handler", outgoing)
        self.assertIn("raise_unhandled", outgoing)

    def test_nested_functions_have_separate_graphs(self):
        result = self.analyze(
            "def outer():\n"
            "    def inner():\n"
            "        return 1\n"
            "    return inner()\n"
        )
        outer = self.function(result, "outer")
        inner = self.function(result, "outer.inner")
        self.assertEqual(sum(n["kind"] == "return" for n in outer["nodes"]), 1)
        self.assertEqual(sum(n["kind"] == "return" for n in inner["nodes"]), 1)
        self.assertTrue(any(n["kind"] == "definition" for n in outer["nodes"]))

    def test_async_functions_and_match_cases_are_indexed(self):
        result = self.analyze(
            "async def fetch(value):\n"
            "    match value:\n"
            "        case 1:\n"
            "            return await load_one()\n"
            "        case _:\n"
            "            return await load_other()\n"
        )
        cfg = self.function(result, "fetch")
        self.assertIn("match_dispatch", [n["kind"] for n in cfg["nodes"]])
        self.assertEqual(sum(e["kind"].startswith("match_case:") for e in cfg["edges"]), 2)
        self.assertFalse(any(e["kind"] == "match_no_case" for e in cfg["edges"]))

    def test_source_is_parsed_but_never_executed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / "executed.txt"
            source = (
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('executed')\n"
                "def safe():\n"
                "    return 1\n"
            )
            (root / "sample.py").write_text(source, encoding="utf-8")
            index = index_repository(root)
            build_control_flow(index, root, repository_id="fixture/repo", revision="sha")
            self.assertFalse(marker.exists())

    def test_syntax_error_and_partial_index_are_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "broken.py").write_text("def broken(:\n", encoding="utf-8")
            index = index_repository(root)
            result = build_control_flow(
                index, root, repository_id="fixture/repo", revision="sha"
            )
        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertEqual(result["coverage"]["source_index_status"], "partial")
        self.assertEqual(result["functions"], [])

    def test_every_edge_has_source_and_target_provenance(self):
        result = self.analyze(
            "def choose(flag):\n"
            "    if flag:\n"
            "        return 1\n"
            "    return 0\n"
        )
        cfg = self.function(result, "choose")
        for edge in cfg["edges"]:
            self.assertEqual(edge["source_location"]["path"], "sample.py")
            self.assertEqual(edge["target_source_location"]["path"], "sample.py")
            self.assertGreaterEqual(edge["source_location"]["line"], 1)
            self.assertGreaterEqual(edge["target_source_location"]["line"], 1)

    def test_assert_is_an_explicit_condition_with_failure_path(self):
        result = self.analyze(
            "def ensure(value):\n"
            "    assert value, 'missing'\n"
            "    return value\n"
        )
        cfg = self.function(result, "ensure")
        self.assertIn("assert_condition", [n["kind"] for n in cfg["nodes"]])
        self.assertTrue(any(e["kind"] == "assert_pass" for e in cfg["edges"]))
        self.assertTrue(any(e["kind"] == "assertion_error_unhandled" for e in cfg["edges"]))

    def test_exception_group_syntax_is_explicitly_unsupported(self):
        result = self.analyze(
            "def grouped():\n"
            "    try:\n"
            "        work()\n"
            "    except* ValueError:\n"
            "        recover()\n"
        )
        cfg = self.function(result, "grouped")
        self.assertEqual(cfg["coverage"]["status"], "partial")
        self.assertIn("TryStar", [item["kind"] for item in cfg["coverage"]["unsupported_constructs"]])

    def test_unrecognized_ast_statement_is_marked_unsupported(self):
        result = self.analyze(
            "def typed():\n"
            "    type Alias = int\n"
            "    return 1\n"
        )
        cfg = self.function(result, "typed")
        self.assertEqual(cfg["coverage"]["status"], "partial")
        self.assertIn("unsupported_statement", [n["kind"] for n in cfg["nodes"]])
        self.assertIn("TypeAlias", [item.get("node_type") for item in cfg["coverage"]["unsupported_constructs"]])

    def test_repository_and_revision_are_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "sample.py").write_text("def ok(): return 1\n", encoding="utf-8")
            index = index_repository(root)
            with self.assertRaises(ValueError):
                build_control_flow(index, root, repository_id="", revision="sha")


if __name__ == "__main__":
    unittest.main()
