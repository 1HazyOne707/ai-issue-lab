import tempfile
import unittest
from pathlib import Path

from scripts.repository_index import index_repository
from scripts.module_graph import build_module_graph, compare_module_graphs


def module(name, path, status="parsed"):
    return {"name": name, "path": path, "status": status}


def imp(path, source_module, target, *, kind="module", local="target", symbol=None,
        imported_name=None, line=1, resolution="resolved"):
    return {
        "path": path, "module": source_module, "line": line, "kind": kind,
        "local_name": local, "target_module": target, "target_symbol": symbol,
        "imported_name": imported_name, "resolution": resolution,
    }


def index(modules, imports, *, schema="1.1", coverage="complete"):
    return {
        "schema_version": schema,
        "repository": {"name": "fixture"},
        "modules": modules,
        "imports": imports,
        "coverage": {"status": coverage},
    }


class ModuleGraphTests(unittest.TestCase):
    def build(self, data, revision="rev-a", third_party=None):
        return build_module_graph(
            data, repository_id="fixture/repo", revision=revision,
            known_third_party=set(third_party or ()),
        )

    def test_regular_and_namespace_packages_are_distinguished(self):
        data = index(
            [module("pkg", "pkg/__init__.py"), module("pkg.worker", "pkg/worker.py"),
             module("namespace.child", "namespace/child.py")],
            [],
        )
        graph = self.build(data)
        kinds = {(n["name"], n["kind"]) for n in graph["nodes"]}
        self.assertIn(("pkg", "package"), kinds)
        self.assertIn(("namespace", "namespace_package"), kinds)
        self.assertIn(("pkg.worker", "module"), kinds)

    def test_absolute_relative_and_aliased_imports_resolve_with_locations(self):
        data = index(
            [module("pkg", "pkg/__init__.py"), module("pkg.a", "pkg/a.py"),
             module("pkg.b", "pkg/b.py"), module("app", "app.py")],
            [imp("app.py", "app", "pkg.b", local="b", imported_name="pkg.b", line=4),
             imp("pkg/a.py", "pkg.a", "pkg", kind="symbol", local="helper",
                 symbol="b", line=7)],
        )
        graph = self.build(data)
        resolved = [e for e in graph["edges"] if e["resolution"] == "resolved"]
        self.assertEqual(len(resolved), 2)
        self.assertTrue(all(e["source_location"]["line"] in (4, 7) for e in resolved))
        self.assertTrue(any(e["target_name"] == "pkg.b" for e in resolved))

    def test_relative_import_is_resolved_from_repository_index_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "pkg").mkdir()
            (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            (root / "pkg" / "a.py").write_text("from . import b\\n", encoding="utf-8")
            (root / "pkg" / "b.py").write_text("VALUE = 1\\n", encoding="utf-8")
            indexed = index_repository(root)
        graph = self.build(indexed)
        edge = next(e for e in graph["edges"] if e["source_module"] == "pkg.a")
        self.assertEqual(edge["target_name"], "pkg.b")
        self.assertEqual(edge["resolution"], "resolved")

    def test_package_reexport_resolves_to_implementation_module(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "pkg").mkdir()
            (root / "pkg" / "__init__.py").write_text(
                "from .impl import helper\\n", encoding="utf-8"
            )
            (root / "pkg" / "impl.py").write_text(
                "def helper():\\n    return 1\\n", encoding="utf-8"
            )
            (root / "client.py").write_text(
                "from pkg import helper\\n", encoding="utf-8"
            )
            indexed = index_repository(root)
        graph = self.build(indexed)
        edge = next(e for e in graph["edges"] if e["source_module"] == "client")
        self.assertEqual(edge["kind"], "import_reexport")
        self.assertEqual(edge["target_name"], "pkg.impl")
        self.assertEqual(edge["symbol_resolution"], "resolved")

    def test_star_import_is_retained_but_marked_unsupported(self):
        data = index(
            [module("pkg", "pkg/__init__.py"), module("client", "client.py")],
            [imp("client.py", "client", "pkg", kind="star", local="*", line=3)],
        )
        graph = self.build(data)
        self.assertEqual(graph["edges"][0]["resolution"], "resolved")
        self.assertEqual(graph["coverage"]["unsupported_star_imports"], 1)
        self.assertEqual(graph["coverage"]["status"], "partial")

    def test_cycles_are_preserved_and_reported_as_sccs(self):
        data = index(
            [module("a", "a.py"), module("b", "b.py"), module("c", "c.py")],
            [imp("a.py", "a", "b", imported_name="b"),
             imp("b.py", "b", "a", imported_name="a"),
             imp("c.py", "c", "a", imported_name="a")],
        )
        graph = self.build(data)
        names = {n["id"]: n["name"] for n in graph["nodes"]}
        cycle_names = [{names[item] for item in component} for component in graph["cycles"]]
        self.assertIn({"a", "b"}, cycle_names)
        queries = {names[q["node"]]: q for q in graph["dependency_queries"]}
        self.assertEqual(len(queries["a"]["direct_dependencies"]), 1)
        self.assertIn(names[next(iter(queries["a"]["direct_dependencies"]))], {"b"})

    def test_stdlib_third_party_and_missing_imports_are_distinguished(self):
        data = index(
            [module("app", "app.py")],
            [imp("app.py", "app", "os", imported_name="os", line=1),
             imp("app.py", "app", "requests", imported_name="requests", line=2),
             imp("app.py", "app", "missing_pkg", kind="symbol", symbol="thing", line=3,
                 resolution="unresolved")],
        )
        graph = self.build(data, third_party={"requests"})
        classes = {e["target_name"]: e["classification"] for e in graph["edges"]}
        self.assertEqual(classes["os"], "standard_library")
        self.assertEqual(classes["requests"], "third_party")
        self.assertEqual(classes["missing_pkg"], "external_or_missing_unknown")
        self.assertEqual(graph["coverage"]["status"], "partial")

    def test_unresolved_imported_symbol_keeps_module_edge_and_partial_status(self):
        data = index(
            [module("pkg", "pkg/__init__.py"), module("client", "client.py")],
            [imp("client.py", "client", "pkg", kind="symbol", symbol="missing",
                 line=8, resolution="unresolved")],
        )
        graph = self.build(data)
        edge = graph["edges"][0]
        self.assertEqual(edge["resolution"], "resolved")
        self.assertEqual(edge["symbol_resolution"], "unresolved")
        self.assertEqual(graph["coverage"]["unresolved_symbols"], 1)
        self.assertEqual(graph["coverage"]["status"], "partial")

    def test_syntax_error_module_is_not_reported_as_resolved_dependency(self):
        data = index(
            [module("broken", "broken.py", status="syntax_error"),
             module("client", "client.py")],
            [imp("client.py", "client", "broken", imported_name="broken")],
        )
        graph = self.build(data)
        edge = graph["edges"][0]
        self.assertEqual(edge["resolution"], "unresolved")
        self.assertEqual(edge["classification"], "repository_local_unavailable")
        self.assertEqual(graph["coverage"]["status"], "partial")

    def test_duplicate_module_names_remain_ambiguous(self):
        data = index(
            [module("duplicate", "duplicate.py"), module("duplicate", "other/duplicate.py"),
             module("client", "client.py")],
            [imp("client.py", "client", "duplicate", imported_name="duplicate")],
        )
        graph = self.build(data)
        edge = next(e for e in graph["edges"] if e["source_module"] == "client")
        self.assertEqual(edge["resolution"], "ambiguous")
        self.assertEqual(edge["classification"], "repository_local_ambiguous")

    def test_old_index_schema_is_supported_but_import_name_precision_is_limited(self):
        data = index([module("app", "app.py")],
                     [imp("app.py", "app", "os", imported_name=None)], schema="1.0")
        graph = self.build(data)
        self.assertEqual(graph["source_index_schema_version"], "1.0")
        self.assertEqual(graph["edges"][0]["classification"], "standard_library")

    def test_deterministic_output_and_revision_metadata(self):
        data = index([module("app", "app.py"), module("lib", "lib.py")],
                     [imp("app.py", "app", "lib", imported_name="lib")])
        first = self.build(data, revision="abc")
        second = self.build(data, revision="abc")
        self.assertEqual(first, second)
        self.assertEqual(first["repository"]["revision"], "abc")
        self.assertEqual(first["execution"], "not_executed")

    def test_revision_comparison_reports_dependency_changes_and_impact(self):
        before_data = index(
            [module("consumer", "consumer.py"), module("app", "app.py"),
             module("oldlib", "oldlib.py"), module("newlib", "newlib.py")],
            [imp("consumer.py", "consumer", "app", imported_name="app"),
             imp("app.py", "app", "oldlib", imported_name="oldlib")],
        )
        after_data = index(
            [module("consumer", "consumer.py"), module("app", "app.py"),
             module("oldlib", "oldlib.py"), module("newlib", "newlib.py")],
            [imp("consumer.py", "consumer", "app", imported_name="app"),
             imp("app.py", "app", "newlib", imported_name="newlib")],
        )
        before = self.build(before_data, "before")
        after = self.build(after_data, "after")
        diff = compare_module_graphs(before, after)
        self.assertEqual(diff["before_revision"], "before")
        self.assertEqual(diff["after_revision"], "after")
        self.assertTrue(diff["added_dependencies"])
        self.assertTrue(diff["removed_dependencies"])
        self.assertIn("app", diff["candidate_impact_modules"])
        self.assertIn("consumer", diff["candidate_impact_modules"])

    def test_repository_identity_and_schema_are_validated(self):
        data = index([], [])
        with self.assertRaises(ValueError):
            build_module_graph(data, repository_id="", revision="rev")
        graph = self.build(data)
        other = dict(graph)
        other["repository"] = dict(graph["repository"], id="other/repo")
        with self.assertRaises(ValueError):
            compare_module_graphs(graph, other)


if __name__ == "__main__":
    unittest.main()
