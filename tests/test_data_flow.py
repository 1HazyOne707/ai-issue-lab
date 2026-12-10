import tempfile
import unittest
from pathlib import Path

from scripts.data_flow import build_data_flow, slice_data_flow
from scripts.repository_index import index_repository


class DataFlowTests(unittest.TestCase):
    def analyze(self, files, **limits):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        for relative, source in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        indexed = index_repository(root)
        result = build_data_flow(
            indexed, root, repository_id="fixture/repo", revision="fixture-sha",
            **limits,
        )
        temporary.cleanup()
        return result

    def function(self, result, qualified_name):
        return next(item for item in result["functions"] if item["qualified_name"] == qualified_name)

    def test_local_assignment_reassignment_and_reads(self):
        result = self.analyze({
            "sample.py": (
                "def calculate(initial):\n"
                "    value = initial\n"
                "    copy = value\n"
                "    value = 10\n"
                "    return copy + value\n"
            )
        })
        graph = self.function(result, "calculate")
        definitions = [n for n in graph["nodes"] if n["kind"] == "definition" and n["name"] == "value"]
        reads = [n for n in graph["nodes"] if n["kind"] == "read" and n["name"] == "value"]
        self.assertEqual(len(definitions), 2)
        self.assertGreaterEqual(len(reads), 2)
        self.assertTrue(any(e["kind"] == "reads_from" for e in graph["edges"]))
        self.assertTrue(any(e["kind"] == "assignment" for e in graph["edges"]))

    def test_tuple_unpacking_tracks_each_source(self):
        result = self.analyze({
            "sample.py": (
                "def unpack(left, right):\n"
                "    first, second = (left, right)\n"
                "    return first + second\n"
            )
        })
        graph = self.function(result, "unpack")
        names = {n["name"] for n in graph["nodes"] if n["kind"] == "definition"}
        self.assertIn("first", names)
        self.assertIn("second", names)
        self.assertGreaterEqual(sum(e["kind"] == "assignment" for e in graph["edges"]), 2)

    def test_parameters_and_return_values_have_provenance(self):
        result = self.analyze({
            "sample.py": (
                "def identity(value):\n"
                "    result = value\n"
                "    return result\n"
            )
        })
        graph = self.function(result, "identity")
        self.assertEqual(graph["parameters"][0]["name"], "value")
        self.assertTrue(any(n["kind"] == "return_value" for n in graph["nodes"]))
        self.assertTrue(any(e["kind"] == "returned_value" for e in graph["edges"]))

    def test_branch_join_preserves_both_reaching_definitions(self):
        result = self.analyze({
            "sample.py": (
                "def choose(flag, left, right):\n"
                "    if flag:\n"
                "        value = left\n"
                "    else:\n"
                "        value = right\n"
                "    return value\n"
            )
        })
        graph = self.function(result, "choose")
        joins = [n for n in graph["nodes"] if n["kind"] == "branch_merge" and n["name"] == "value"]
        self.assertEqual(len(joins), 1)
        incoming = [e for e in graph["edges"] if e["target"] == joins[0]["id"]]
        self.assertGreaterEqual(len(incoming), 2)

    def test_loop_join_marks_zero_iteration_path_unknown(self):
        result = self.analyze({
            "sample.py": (
                "def last_item(items):\n"
                "    for item in items:\n"
                "        last = item\n"
                "    return last\n"
            )
        })
        graph = self.function(result, "last_item")
        joins = [n for n in graph["nodes"] if n["kind"] == "loop_merge" and n["name"] == "last"]
        self.assertEqual(len(joins), 1)
        self.assertTrue(any(e["certainty"] == "unknown" and e["target"] == joins[0]["id"] for e in graph["edges"]))

    def test_mutable_attribute_assignment_and_read_are_linked(self):
        result = self.analyze({
            "sample.py": (
                "def update(self, value):\n"
                "    self.value = value\n"
                "    return self.value\n"
            )
        })
        graph = self.function(result, "update")
        self.assertTrue(any(n["kind"] == "attribute_definition" and n["name"] == "self.value" for n in graph["nodes"]))
        self.assertTrue(any(n["kind"] == "attribute_read" and n["name"] == "self.value" for n in graph["nodes"]))

    def test_imported_call_links_argument_and_return_as_candidates(self):
        result = self.analyze({
            "lib.py": (
                "def increment(value):\n"
                "    updated = value + 1\n"
                "    return updated\n"
            ),
            "app.py": (
                "from lib import increment as inc\n"
                "def main(source):\n"
                "    result = inc(source)\n"
                "    return result\n"
            ),
        })
        caller = self.function(result, "main")
        self.assertTrue(any(e["kind"] == "argument_to_parameter" and e["certainty"] == "candidate" for e in caller["edges"]))
        self.assertTrue(any(e["kind"] == "return_to_call_result" and e["certainty"] == "candidate" for e in caller["edges"]))

    def test_ambiguous_calls_remain_candidate_edges(self):
        result = self.analyze({
            "sample.py": (
                "if flag:\n"
                "    def work(value):\n"
                "        return value\n"
                "else:\n"
                "    def work(value):\n"
                "        return value\n"
                "def caller(argument):\n"
                "    return work(argument)\n"
            )
        })
        caller = self.function(result, "caller")
        candidates = [e for e in caller["edges"] if e["kind"] == "argument_to_parameter"]
        self.assertGreaterEqual(len(candidates), 2)
        self.assertTrue(all(e["certainty"] == "candidate" for e in candidates))

    def test_nested_function_closure_reads_are_candidates(self):
        result = self.analyze({
            "sample.py": (
                "def outer(seed):\n"
                "    captured = seed\n"
                "    def inner():\n"
                "        return captured\n"
                "    return inner()\n"
            )
        })
        inner = self.function(result, "outer.inner")
        self.assertTrue(any(e["kind"] == "closure_read" and e["certainty"] == "candidate" for e in inner["edges"]))

    def test_dynamic_dispatch_remains_unknown(self):
        result = self.analyze({
            "sample.py": (
                "def invoke(target, value):\n"
                "    return target.execute(value)\n"
            )
        })
        graph = self.function(result, "invoke")
        self.assertTrue(any(e["kind"] == "unknown_call_flow" and e["certainty"] == "unknown" for e in graph["edges"]))
        self.assertTrue(any(call["resolution"] == "unresolved" for call in graph["calls"]))

    def test_forward_and_backward_slices_are_bounded(self):
        result = self.analyze({
            "sample.py": (
                "def pipeline(source):\n"
                "    first = source\n"
                "    second = first\n"
                "    third = second\n"
                "    return third\n"
            )
        })
        graph = self.function(result, "pipeline")
        parameter = next(p for p in graph["parameters"] if p["name"] == "source")
        forward = slice_data_flow(result, node_id=parameter["node"], direction="forward", max_depth=2)
        backward = slice_data_flow(result, symbol_id=graph["symbol_id"], direction="backward", max_nodes=5)
        self.assertIn(forward["coverage"]["status"], ("complete", "partial"))
        self.assertLessEqual(len(backward["nodes"]), 5)

    def test_resource_limit_marks_partial_coverage(self):
        result = self.analyze({
            "sample.py": (
                "def large(value):\n"
                "    a = value\n"
                "    b = a + 1\n"
                "    c = b + 2\n"
                "    d = c + 3\n"
                "    return d\n"
            )
        }, max_nodes_per_function=10)
        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertTrue(any(f["coverage"]["node_limit_reached"] for f in result["functions"]))

    def test_source_is_never_executed_and_output_is_deterministic(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / "executed.txt"
            source = (
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('executed')\n"
                "def safe(value):\n"
                "    return value\n"
            )
            (root / "sample.py").write_text(source, encoding="utf-8")
            indexed = index_repository(root)
            first = build_data_flow(indexed, root, repository_id="fixture/repo", revision="sha")
            second = build_data_flow(indexed, root, repository_id="fixture/repo", revision="sha")
            self.assertEqual(first, second)
            self.assertFalse(marker.exists())

    def test_repository_and_revision_are_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "sample.py").write_text("def f(): return 1\n", encoding="utf-8")
            indexed = index_repository(root)
            with self.assertRaises(ValueError):
                build_data_flow(indexed, root, repository_id="", revision="sha")


if __name__ == "__main__":
    unittest.main()
