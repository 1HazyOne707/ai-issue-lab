"""Deterministic, read-only Python control-flow and exception-path analysis.

Consumes repository-index symbol identities and parses indexed source with AST.
Target modules are never imported or executed. Potential exception edges are
explicitly marked as conservative possibilities, not proven runtime outcomes.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.1"
SUPPORTED_INDEX_SCHEMAS = {"1.0", "1.1", "1.2"}
FUNCTION_KINDS = {"function", "async_function"}
SIMPLE_STATEMENT_TYPES = (
    ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete,
    ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal,
)


def _stable_id(symbol_id: str, kind: str, line: int, column: int, ordinal: int) -> str:
    raw = f"{symbol_id}\0{kind}\0{line}\0{column}\0{ordinal}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


class _FunctionCFG:
    def __init__(self, symbol: dict[str, Any], source: str, path: str) -> None:
        self.symbol = symbol
        self.source = source
        self.path = path
        self.nodes: list[dict[str, Any]] = []
        self.node_by_id: dict[str, dict[str, Any]] = {}
        self.edges: list[dict[str, Any]] = []
        self.ordinal = 0
        self.unsupported: list[dict[str, Any]] = []
        self.exit_id = self._node("exit", symbol["end_line"], 0, "function exit")

    def _node(self, kind: str, line: int, column: int, label: str,
              end_line: int | None = None) -> str:
        self.ordinal += 1
        node_id = _stable_id(
            self.symbol["id"], kind, line, column, self.ordinal
        )
        record = {
            "id": node_id, "kind": kind, "label": label[:400],
            "source_location": {
                "path": self.path, "line": line, "column": column,
                "end_line": end_line or line,
            },
        }
        self.nodes.append(record)
        self.node_by_id[node_id] = record
        return node_id

    def _edge(self, source: str, target: str, kind: str,
              certainty: str = "structural") -> None:
        source_node = self.node_by_id[source]
        target_node = self.node_by_id[target]
        self.edges.append({
            "source": source, "target": target, "kind": kind,
            "certainty": certainty,
            "source_location": dict(source_node["source_location"]),
            "target_source_location": dict(target_node["source_location"]),
        })

    def _label(self, node: ast.AST) -> str:
        text = ast.get_source_segment(self.source, node)
        if text is None:
            try:
                text = ast.unparse(node)
            except Exception:
                text = type(node).__name__
        return " ".join(text.split())[:400]

    def _route(self, target: str, loop: dict[str, str] | None,
               exception_targets: tuple[str, ...], unhandled_exception: str,
               finalizers: tuple[list[ast.stmt], ...]) -> str:
        routed = target
        for index in range(len(finalizers)):
            body = finalizers[index]
            routed = self._block(
                body, routed, loop, exception_targets[:0],
                routed, finalizers[:index],
            )
            wrapper = self._node("finally_entry", body[0].lineno if body else 1, 0, "finally")
            self._edge(wrapper, routed, "finally_execute")
            routed = wrapper
        return routed

    def _potential_exceptions(self, node_id: str,
                              exception_targets: tuple[str, ...],
                              unhandled_exception: str) -> None:
        for target in exception_targets:
            self._edge(node_id, target, "potential_exception", "potential")
        if unhandled_exception:
            self._edge(node_id, unhandled_exception, "potential_unhandled_exception", "potential")

    def _block(self, statements: list[ast.stmt], successor: str,
               loop: dict[str, str] | None = None,
               exception_targets: tuple[str, ...] = (),
               unhandled_exception: str = "",
               finalizers: tuple[list[ast.stmt], ...] = ()) -> str:
        current = successor
        for statement in reversed(statements):
            current = self._statement(
                statement, current, loop, exception_targets,
                unhandled_exception, finalizers,
            )
        return current

    def _statement(self, statement: ast.stmt, successor: str,
                   loop: dict[str, str] | None,
                   exception_targets: tuple[str, ...],
                   unhandled_exception: str,
                   finalizers: tuple[list[ast.stmt], ...]) -> str:
        line = getattr(statement, "lineno", 1)
        column = getattr(statement, "col_offset", 0)
        end_line = getattr(statement, "end_lineno", line) or line

        if isinstance(statement, ast.If):
            branch = self._node("branch", line, column, self._label(statement.test), end_line)
            true_entry = self._block(statement.body, successor, loop, exception_targets, unhandled_exception, finalizers)
            false_entry = self._block(statement.orelse, successor, loop, exception_targets, unhandled_exception, finalizers)
            self._edge(branch, true_entry, "true")
            self._edge(branch, false_entry, "false")
            self._potential_exceptions(branch, exception_targets, unhandled_exception)
            return branch

        if isinstance(statement, (ast.For, ast.AsyncFor, ast.While)):
            test = (
                f"for {self._label(statement.target)} in {self._label(statement.iter)}"
                if isinstance(statement, (ast.For, ast.AsyncFor))
                else self._label(statement.test)
            )
            condition = self._node("loop_condition", line, column, test, end_line)
            loop_context = {"break": successor, "continue": condition}
            body_entry = self._block(
                statement.body, condition, loop_context, exception_targets,
                unhandled_exception, finalizers,
            )
            else_entry = self._block(
                statement.orelse, successor, loop, exception_targets,
                unhandled_exception, finalizers,
            )
            self._edge(condition, body_entry, "loop_body")
            self._edge(condition, else_entry, "loop_exhausted")
            self._potential_exceptions(condition, exception_targets, unhandled_exception)
            return condition

        if isinstance(statement, ast.Break):
            node = self._node("break", line, column, "break", end_line)
            target = loop["break"] if loop else successor
            self._edge(node, self._route(target, loop, exception_targets, unhandled_exception, finalizers), "break")
            return node

        if isinstance(statement, ast.Continue):
            node = self._node("continue", line, column, "continue", end_line)
            target = loop["continue"] if loop else successor
            self._edge(node, self._route(target, loop, exception_targets, unhandled_exception, finalizers), "continue")
            return node

        if isinstance(statement, ast.Return):
            node = self._node("return", line, column, self._label(statement), end_line)
            self._edge(node, self._route(self.exit_id, loop, exception_targets, unhandled_exception, finalizers), "return")
            self._potential_exceptions(node, exception_targets, unhandled_exception)
            return node

        if isinstance(statement, ast.Raise):
            node = self._node("raise", line, column, self._label(statement), end_line)
            if exception_targets:
                for target in exception_targets:
                    self._edge(node, target, "raise_to_handler")
            target = unhandled_exception or self.exit_id
            self._edge(node, target, "raise_unhandled")
            return node

        if isinstance(statement, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            if type(statement).__name__ == "TryStar":
                self.unsupported.append({"path": self.path, "line": line, "kind": "TryStar"})
            finalizers_with_current = finalizers + ((statement.finalbody,) if statement.finalbody else ())
            normal_successor = successor
            if statement.finalbody:
                final_body_entry = self._block(
                    statement.finalbody, successor, loop, exception_targets,
                    unhandled_exception, finalizers,
                )
                wrapper = self._node("finally_entry", line, column, "finally", end_line)
                self._edge(wrapper, final_body_entry, "finally_execute")
                normal_successor = wrapper

            unhandled_target = self._route(
                unhandled_exception or self.exit_id, loop, (), unhandled_exception or self.exit_id,
                finalizers_with_current,
            )
            handler_entries: list[str] = []
            for handler in statement.handlers:
                handler_line = getattr(handler, "lineno", line)
                handler_label = "except " + (self._label(handler.type) if handler.type else "*")
                handler_node = self._node("exception_handler", handler_line, column, handler_label)
                handler_body = self._block(
                    handler.body, normal_successor, loop, exception_targets,
                    unhandled_target, finalizers_with_current,
                )
                self._edge(handler_node, handler_body, "handler_body")
                handler_entries.append(handler_node)

            else_entry = self._block(
                statement.orelse, normal_successor, loop, exception_targets,
                unhandled_target, finalizers_with_current,
            )
            body_entry = self._block(
                statement.body, else_entry, loop, tuple(handler_entries),
                unhandled_target, finalizers_with_current,
            )
            try_node = self._node("try_entry", line, column, "try", end_line)
            self._edge(try_node, body_entry, "try_body")
            for handler_entry in handler_entries:
                self._edge(try_node, handler_entry, "potential_exception", "potential")
            return try_node

        if isinstance(statement, ast.Match):
            dispatch = self._node("match_dispatch", line, column, self._label(statement.subject), end_line)
            has_irrefutable = False
            for case in statement.cases:
                pattern = self._label(case.pattern)
                if case.guard:
                    pattern += " if " + self._label(case.guard)
                case_entry = self._block(
                    case.body, successor, loop, exception_targets,
                    unhandled_exception, finalizers,
                )
                self._edge(dispatch, case_entry, "match_case:" + pattern[:160])
                if isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None:
                    has_irrefutable = True
            if not has_irrefutable:
                self._edge(dispatch, successor, "match_no_case")
            self._potential_exceptions(dispatch, exception_targets, unhandled_exception)
            return dispatch

        if isinstance(statement, (ast.With, ast.AsyncWith)):
            node = self._node("with_entry", line, column, self._label(statement), end_line)
            body = self._block(
                statement.body, successor, loop, exception_targets,
                unhandled_exception, finalizers,
            )
            self._edge(node, body, "with_body")
            self._potential_exceptions(node, exception_targets, unhandled_exception)
            return node

        if isinstance(statement, ast.Assert):
            node = self._node("assert_condition", line, column, self._label(statement), end_line)
            self._edge(node, successor, "assert_pass")
            for target in exception_targets:
                self._edge(node, target, "assertion_error_to_handler", "potential")
            self._edge(
                node, unhandled_exception or self.exit_id,
                "assertion_error_unhandled", "potential",
            )
            return node

        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            kind = "definition"
        elif isinstance(statement, ast.Pass):
            kind = "pass"
        elif isinstance(statement, SIMPLE_STATEMENT_TYPES):
            kind = "statement"
        else:
            kind = "unsupported_statement"
            self.unsupported.append({
                "path": self.path, "line": line,
                "kind": "unsupported_statement",
                "node_type": type(statement).__name__,
            })
        node = self._node(kind, line, column, self._label(statement), end_line)
        self._edge(node, successor, "normal")
        self._potential_exceptions(node, exception_targets, unhandled_exception)
        return node

    def build(self, function_node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, Any]:
        entry = self._node("entry", function_node.lineno, function_node.col_offset, "function entry")
        body_entry = self._block(function_node.body, self.exit_id, unhandled_exception=self.exit_id)
        self._edge(entry, body_entry, "function_body")
        self.nodes.sort(key=lambda item: (
            item["source_location"]["line"], item["source_location"]["column"],
            item["kind"], item["id"],
        ))
        self.edges.sort(key=lambda item: (item["source"], item["kind"], item["target"]))
        return {
            "symbol_id": self.symbol["id"],
            "qualified_name": self.symbol["qualified_name"],
            "path": self.path,
            "line": self.symbol["line"],
            "end_line": self.symbol["end_line"],
            "nodes": self.nodes,
            "edges": self.edges,
            "coverage": {
                "status": "partial" if self.unsupported else "complete",
                "unsupported_constructs": self.unsupported,
                "potential_exception_edges_are_not_runtime_proof": True,
            },
        }


def build_control_flow(
    index_data: dict[str, Any],
    repository_root: str | Path,
    *,
    repository_id: str,
    revision: str,
) -> dict[str, Any]:
    if index_data.get("schema_version") not in SUPPORTED_INDEX_SCHEMAS:
        raise ValueError("unsupported repository-index schema_version")
    if not repository_id.strip() or not revision.strip():
        raise ValueError("repository_id and revision are required")
    root = Path(repository_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("repository_root must be a directory")

    source_cache: dict[str, tuple[str, ast.Module]] = {}
    file_errors: list[dict[str, Any]] = []
    for record in index_data.get("files", []):
        if record.get("status") != "parsed":
            continue
        relative = record.get("path", "")
        candidate = (root / relative).resolve(strict=False)
        try:
            candidate.relative_to(root)
        except ValueError:
            file_errors.append({"path": relative, "status": "outside_repository"})
            continue
        try:
            source = candidate.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=relative)
            source_cache[relative] = (source, tree)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            file_errors.append({"path": relative, "status": type(exc).__name__})

    functions: list[dict[str, Any]] = []
    for symbol in sorted(index_data.get("symbols", []), key=lambda item: (
        item.get("path", ""), item.get("line", 0), item.get("qualified_name", "")
    )):
        if symbol.get("kind") not in FUNCTION_KINDS:
            continue
        path = symbol.get("path", "")
        cached = source_cache.get(path)
        if cached is None:
            continue
        source, tree = cached
        candidates = [
            node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.lineno == symbol.get("line") and node.name == symbol.get("name")
        ]
        if len(candidates) != 1:
            file_errors.append({
                "path": path, "line": symbol.get("line"),
                "status": "function_identity_ambiguous" if candidates else "function_identity_missing",
            })
            continue
        functions.append(_FunctionCFG(symbol, source, path).build(candidates[0]))

    return {
        "schema_version": SCHEMA_VERSION,
        "repository": {"id": repository_id, "name": index_data.get("repository", {}).get("name"), "revision": revision},
        "source_index_schema_version": index_data["schema_version"],
        "analysis": "static_control_flow",
        "execution": "not_executed",
        "functions": functions,
        "coverage": {
            "status": "partial" if (
                file_errors or index_data.get("coverage", {}).get("status") != "complete"
                or any(f["coverage"]["status"] != "complete" for f in functions)
            ) else "complete",
            "source_index_status": index_data.get("coverage", {}).get("status", "unknown"),
            "file_errors": sorted(file_errors, key=lambda item: (item.get("path", ""), item.get("line", 0))),
            "potential_exception_edges_are_not_runtime_proof": True,
            "dynamic_dispatch_and_runtime_reachability_analyzed": False,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build deterministic Python control-flow graphs from a repository index.")
    parser.add_argument("index", type=Path, help="repository-index JSON file")
    parser.add_argument("repository_root", type=Path, help="source checkout matching the index revision")
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    index_data = json.loads(args.index.read_text(encoding="utf-8"))
    result = build_control_flow(
        index_data, args.repository_root,
        repository_id=args.repository_id, revision=args.revision,
    )
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
