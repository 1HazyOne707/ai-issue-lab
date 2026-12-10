import unittest

from scripts.change_impact import build_change_impact


def symbol(symbol_id, module, path, name, *, kind="function", qualified=None,
           line=1, fingerprint="fp", signature_fingerprint="sig", signature="f()"):
    return {
        "id": symbol_id, "module": module, "path": path, "kind": kind,
        "name": name, "qualified_name": qualified or name,
        "line": line, "end_line": line + 1,
        "definition_fingerprint": fingerprint,
        "signature_fingerprint": signature_fingerprint,
        "signature": signature,
    }


def index(symbols, *, imports=None, calls=None, files=None, coverage="complete", schema="1.2"):
    return {
        "schema_version": schema,
        "repository": {"name": "fixture"},
        "symbols": symbols,
        "imports": imports or [],
        "call_edges": calls or [],
        "files": files or [],
        "coverage": {"status": coverage},
    }


def graph(revision, edges):
    return {
        "schema_version": "1.0",
        "repository": {"id": "owner/repo", "revision": revision},
        "nodes": [],
        "edges": edges,
        "coverage": {"status": "complete"},
    }


class ChangeImpactTests(unittest.TestCase):
    def build(self, before, after, **kwargs):
        before.setdefault("repository", {}).update({"id": "owner/repo", "revision": "rev-before"})
        after.setdefault("repository", {}).update({"id": "owner/repo", "revision": "rev-after"})
        return build_change_impact(
            before, after, repository_id="owner/repo",
            before_revision="rev-before", after_revision="rev-after", **kwargs,
        )

    def test_changed_signature_additions_and_removals_are_classified(self):
        before = index([
            symbol("old-update", "core", "core.py", "update", fingerprint="old-body", signature_fingerprint="sig-old"),
            symbol("removed", "core", "core.py", "removed", fingerprint="removed-fp"),
        ])
        after = index([
            symbol("new-update", "core", "core.py", "update", fingerprint="new-body", signature_fingerprint="sig-new"),
            symbol("added", "core", "core.py", "added", fingerprint="added-fp"),
        ])
        result = self.build(before, after)
        by_kind = {item["classification"]: item for item in result["symbol_changes"]}
        changed = next(item for item in result["symbol_changes"] if item["classification"] == "changed_symbol")
        self.assertTrue(changed["signature_changed"])
        self.assertIn("added_symbol", by_kind)
        self.assertIn("removed_symbol", by_kind)

    def test_unique_fingerprint_matches_rename_and_relocation_candidates(self):
        before = index([
            symbol("old-name", "pkg", "pkg/old.py", "old_name", qualified="old_name", fingerprint="same"),
            symbol("move", "pkg", "pkg/legacy.py", "move", qualified="pkg.move", fingerprint="same-move"),
        ])
        after = index([
            symbol("new-name", "pkg", "pkg/new.py", "new_name", qualified="new_name", fingerprint="same"),
            symbol("move", "pkg", "pkg/newer.py", "move", qualified="pkg.move", line=12, fingerprint="same-move"),
        ])
        result = self.build(before, after)
        kinds = {item["classification"] for item in result["symbol_changes"]}
        self.assertIn("renamed_and_relocated_candidate", kinds)
        self.assertIn("relocated_symbol", kinds)

    def test_direct_and_transitive_impact_handles_dependency_cycles(self):
        old = symbol("old-core", "core", "core.py", "transform", fingerprint="old")
        new = symbol("new-core", "core", "core.py", "transform", fingerprint="new")
        app_run = symbol("app-run", "app", "app.py", "run", fingerprint="app-stable")
        service_serve = symbol("service-serve", "service", "service.py", "serve", fingerprint="service-stable")
        before = index(
            [old, app_run, service_serve],
            calls=[
                {
                    "path": "app.py", "module": "app", "caller": "run",
                    "line": 8, "expression": "transform", "resolution": "resolved",
                    "candidate_symbol_ids": ["old-core"],
                },
                {
                    "path": "service.py", "module": "service", "caller": "serve",
                    "line": 5, "expression": "run", "resolution": "resolved",
                    "candidate_symbol_ids": ["app-run"],
                },
            ],
            files=[{"path": "core.py"}, {"path": "app.py"}, {"path": "service.py"}],
        )
        after = index(
            [new, app_run, service_serve],
            calls=[
                {
                    "path": "app.py", "module": "app", "caller": "run",
                    "line": 8, "expression": "transform", "resolution": "ambiguous",
                    "candidate_symbol_ids": ["new-core", "other-candidate"],
                },
                {
                    "path": "service.py", "module": "service", "caller": "serve",
                    "line": 5, "expression": "run", "resolution": "resolved",
                    "candidate_symbol_ids": ["app-run"],
                },
            ],
            files=[{"path": "core.py"}, {"path": "app.py"}, {"path": "service.py"}],
        )
        edges = [
            {"source_module": "app", "target_name": "core", "resolution": "resolved"},
            {"source_module": "service", "target_name": "app", "resolution": "resolved"},
            {"source_module": "app", "target_name": "service", "resolution": "resolved"},
            {"source_module": "unrelated", "target_name": "outside", "resolution": "resolved"},
        ]
        result = self.build(
            before, after,
            before_module_graph=graph("rev-before", edges),
            after_module_graph=graph("rev-after", edges),
            test_relationships=[{"symbol_id": "old-core", "test_path": "tests/test_core.py", "certainty": "candidate"}],
        )
        self.assertEqual(result["impact"]["direct_dependent_modules"], ["app"])
        self.assertEqual(result["impact"]["transitive_candidate_modules"], ["service"])
        self.assertEqual(len(result["impact"]["direct_symbol_callers"]), 2)
        self.assertEqual(
            [item["qualified_name"] for item in result["impact"]["transitive_candidate_callers"]],
            ["serve"],
        )
        self.assertEqual(result["impact"]["test_impact"]["tests"][0]["test_path"], "tests/test_core.py")
        self.assertTrue(result["coverage"]["impact_is_candidate_not_proof"])

    def test_ambiguous_and_unresolved_dependencies_remain_unknown(self):
        before = index(
            [symbol("old", "core", "core.py", "f", fingerprint="old")],
            calls=[{"path": "core.py", "module": "core", "caller": "f", "line": 4,
                    "expression": "dynamic", "resolution": "unresolved", "candidate_symbol_ids": []}],
            coverage="partial",
        )
        after = index([symbol("new", "core", "core.py", "f", fingerprint="new")])
        edges = [
            {"source_module": "client", "target_name": "core", "resolution": "ambiguous"},
            {"source_module": "core", "target_name": "missing", "resolution": "unresolved"},
        ]
        result = self.build(
            before, after,
            before_module_graph=graph("rev-before", edges),
            after_module_graph=graph("rev-after", edges),
        )
        reasons = {item["reason"] for item in result["unknown_impact"]}
        self.assertIn("ambiguous_dependencies", reasons)
        self.assertIn("unresolved_calls_in_changed_modules", reasons)
        self.assertEqual(result["coverage"]["status"], "partial")

    def test_incomplete_old_indexes_do_not_invent_content_changes(self):
        before = index([symbol("old", "core", "core.py", "f", fingerprint=None, signature_fingerprint=None)], schema="1.1")
        after = index([symbol("new", "core", "core.py", "f", fingerprint=None, signature_fingerprint=None)], schema="1.1")
        result = self.build(before, after)
        self.assertTrue(any(item["classification"] == "content_change_unknown" for item in result["symbol_changes"]))
        self.assertIn("symbol_fingerprints_unavailable", {item["reason"] for item in result["unknown_impact"]})
        self.assertEqual(result["coverage"]["status"], "partial")

    def test_unrelated_file_addition_does_not_invent_symbol_impact(self):
        same = symbol("same", "core", "core.py", "stable", fingerprint="stable-fp")
        before = index([same], files=[{"path": "core.py"}])
        after = index([same], files=[{"path": "core.py"}, {"path": "tests/new_test.py"}])
        result = self.build(before, after)
        self.assertEqual(result["symbol_changes"], [])
        self.assertEqual(result["impact"]["changed_modules"], [])
        self.assertEqual(result["impact"]["direct_dependent_modules"], [])
        self.assertEqual(result["file_changes"]["added"], ["tests/new_test.py"])
        self.assertEqual(result["impact"]["test_impact"]["status"], "not_available")
        self.assertEqual(result["impact"]["test_impact"]["tests"], [])

    def test_import_changes_are_detected_without_treating_line_shifts_as_changes(self):
        before = index([], imports=[
            {"path": "app.py", "line": 2, "kind": "module", "local_name": "core", "target_module": "core", "resolution": "resolved", "module": "app"}
        ])
        after = index([], imports=[
            {"path": "app.py", "line": 8, "kind": "module", "local_name": "core", "target_module": "core", "resolution": "resolved", "module": "app"}
        ])
        result = self.build(before, after)
        self.assertEqual(result["import_changes"]["added"], [])
        self.assertEqual(result["import_changes"]["removed"], [])

    def test_missing_index_revision_metadata_is_explicit_unknown(self):
        before = index([])
        after = index([])
        result = build_change_impact(
            before, after, repository_id="owner/repo",
            before_revision="rev-before", after_revision="rev-after",
        )
        self.assertEqual(result["input_provenance"]["before"]["revision"], "missing")
        self.assertIn("index_revision_provenance_missing", {item["reason"] for item in result["unknown_impact"]})
        self.assertEqual(result["coverage"]["status"], "partial")

    def test_mismatched_index_revision_is_rejected(self):
        before = index([])
        after = index([])
        before["repository"].update({"id": "owner/repo", "revision": "wrong"})
        after["repository"].update({"id": "owner/repo", "revision": "rev-after"})
        with self.assertRaises(ValueError):
            build_change_impact(
                before, after, repository_id="owner/repo",
                before_revision="rev-before", after_revision="rev-after",
            )

    def test_revision_and_graph_identity_are_validated(self):
        before = index([])
        after = index([])
        with self.assertRaises(ValueError):
            build_change_impact(before, after, repository_id="owner/repo", before_revision="same", after_revision="same")
        with self.assertRaises(ValueError):
            self.build(
                before, after,
                before_module_graph=graph("wrong-revision", []),
                after_module_graph=graph("rev-after", []),
            )


if __name__ == "__main__":
    unittest.main()
