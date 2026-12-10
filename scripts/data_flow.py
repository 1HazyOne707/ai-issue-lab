"""Deterministic, source-grounded Python data-flow graph and bounded slicing.

The analyzer consumes repository-index and control-flow identities. It parses AST
only; target code is never imported or executed. Interprocedural call edges remain
candidate relationships unless runtime behavior is independently established.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from scripts.control_flow import SCHEMA_VERSION as CONTROL_FLOW_SCHEMA_VERSION, build_control_flow

SCHEMA_VERSION = "1.0"
SUPPORTED_INDEX_SCHEMAS = {"1.0", "1.1", "1.2"}
FUNCTION_KINDS = {"function", "async_function"}


def _stable_id(symbol_id: str, kind: str, path: str, line: int,
               column: int, ordinal: int, name: str = "") -> str:
    raw = f"{symbol_id}\0{kind}\0{path}\0{line}\0{column}\0{ordinal}\0{name}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _always_terminates(statements: list[ast.stmt]) -> bool:
    if not statements:
        return False
    last = statements[-1]
    if isinstance(last, (ast.Return, ast.Raise)):
        return True
    if isinstance(last, ast.If):
        return bool(last.orelse) and _always_terminates(last.body) and _always_terminates(last.orelse)
    if isinstance(last, ast.Try):
        if last.finalbody and _always_terminates(last.finalbody):
            return True
        return bool(last.handlers) and _always_terminates(last.body) and all(
            _always_terminates(handler.body) for handler in last.handlers
        ) and (not last.orelse or _always_terminates(last.orelse))
    return False


class _FunctionFlow:
    def __init__(self, symbol: dict[str, Any], source: str, path: str,
                 call_index: dict[tuple[str, int], list[dict[str, Any]]],
                 closure_env: dict[str, set[str]] | None,
                 closure_nodes: dict[str, dict[str, Any]] | None,
                 max_nodes: int) -> None:
        self.symbol = symbol
        self.source = source
        self.path = path
        self.call_index = call_index
        self.closure_env = closure_env or {}
        self.closure_nodes = closure_nodes or {}
        self.max_nodes = max_nodes
        self.nodes: list[dict[str, Any]] = []
        self.node_by_id: dict[str, dict[str, Any]] = {}
        self.edges: list[dict[str, Any]] = []
        self.env: dict[str, set[str]] = {}
        self.parameter_nodes: list[dict[str, Any]] = []
        self.return_nodes: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.nested_closures: dict[str, dict[str, set[str]]] = {}
        self.unsupported: list[dict[str, Any]] = []
        self.ordinal = 0
        self.limited = False
        self.truncated_id: str | None = None

    def _location(self, node: ast.AST | None) -> dict[str, Any]:
        return {
            "path": self.path,
            "line": int(getattr(node, "lineno", self.symbol["line"])),
            "column": int(getattr(node, "col_offset", 0)),
            "end_line": int(getattr(node, "end_lineno", getattr(node, "lineno", self.symbol["line"])) or self.symbol["line"]),
        }

    def _node(self, kind: str, ast_node: ast.AST | None, name: str = "",
              expression: str = "") -> str:
        if len(self.nodes) >= self.max_nodes:
            self.limited = True
            if self.truncated_id is None:
                location = self._location(ast_node)
                self.ordinal += 1
                node_id = _stable_id(self.symbol["id"], "truncated", self.path,
                                     location["line"], location["column"], self.ordinal)
                record = {
                    "id": node_id, "kind": "truncated", "name": "",
                    "expression": "per-function node limit reached",
                    "symbol_id": self.symbol["id"], "source_location": location,
                }
                self.nodes.append(record)
                self.node_by_id[node_id] = record
                self.truncated_id = node_id
            return self.truncated_id
        location = self._location(ast_node)
        self.ordinal += 1
        node_id = _stable_id(
            self.symbol["id"], kind, self.path, location["line"],
            location["column"], self.ordinal, name,
        )
        record = {
            "id": node_id, "kind": kind, "name": name,
            "expression": expression[:400], "symbol_id": self.symbol["id"],
            "source_location": location,
        }
        self.nodes.append(record)
        self.node_by_id[node_id] = record
        return node_id

    def _edge(self, source: str, target: str, kind: str,
              certainty: str = "definite") -> None:
        source_node = self.node_by_id.get(source) or self.closure_nodes.get(source)
        target_node = self.node_by_id[target]
        if source_node is None:
            raise KeyError(f"data-flow source node is unavailable: {source}")
        self.edges.append({
            "source": source, "target": target, "kind": kind,
            "certainty": certainty,
            "source_location": dict(source_node["source_location"]),
            "target_source_location": dict(target_node["source_location"]),
        })

    def _text(self, node: ast.AST) -> str:
        text = ast.get_source_segment(self.source, node)
        if text is None:
            try:
                text = ast.unparse(node)
            except Exception:
                text = type(node).__name__
        return " ".join(text.split())[:400]

    def _read_name(self, name: str, node: ast.AST) -> list[str]:
        read = self._node("read", node, name, self._text(node))
        definitions = self.env.get(name, set())
        if definitions:
            for definition in sorted(definitions):
                self._edge(definition, read, "reads_from")
        elif name in self.closure_env:
            for definition in sorted(self.closure_env[name]):
                self._edge(definition, read, "closure_read", "candidate")
        else:
            unknown = self._node("unknown_input", node, name, f"unresolved input: {name}")
            self._edge(unknown, read, "unknown_source", "unknown")
            self.unsupported.append({
                "path": self.path, "line": self._location(node)["line"],
                "kind": "unbound_or_external_read", "name": name,
            })
        return [read]

    def _target_key(self, target: ast.AST) -> str | None:
        if isinstance(target, ast.Name):
            return target.id
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            return f"{target.value.id}.{target.attr}"
        return None

    def _assign(self, target: ast.AST, sources: list[str], origin: ast.AST,
                kind: str = "definition") -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(origin, (ast.Tuple, ast.List)) and len(target.elts) == len(origin.elts):
                for left, right in zip(target.elts, origin.elts):
                    self._assign(left, self._expr(right), right, kind)
                return
            unknown = self._node("unknown_unpack", origin, expression=self._text(origin))
            for item in target.elts:
                self._assign(item, [unknown], origin, "unpacked_definition")
            return
        key = self._target_key(target)
        if key is None:
            unknown = self._node("unknown_target", target, expression=self._text(target))
            self.unsupported.append({
                "path": self.path, "line": self._location(target)["line"],
                "kind": "unsupported_assignment_target",
            })
            for source in sources:
                self._edge(source, unknown, "unknown_assignment", "unknown")
            return
        definition_kind = "attribute_definition" if "." in key else kind
        definition = self._node(definition_kind, target, key, self._text(origin))
        if not sources:
            constant = self._node("unknown_value", origin, expression=self._text(origin))
            self._edge(constant, definition, "assignment", "unknown")
        else:
            for source in sorted(set(sources)):
                self._edge(source, definition, "assignment")
        if key in self.closure_env and key not in self.env:
            for outer in sorted(self.closure_env[key]):
                self._edge(outer, definition, "closure_assignment", "candidate")
        self.env[key] = {definition}

    def _call(self, expression: ast.Call) -> list[str]:
        argument_expressions = list(expression.args) + [keyword.value for keyword in expression.keywords]
        argument_names: list[str | None] = [None] * len(expression.args) + [keyword.arg for keyword in expression.keywords]
        arg_sources = [self._expr(argument) for argument in argument_expressions]
        call_text = self._text(expression.func)
        call_node = self._node("call", expression, expression=call_text)
        argument_nodes: list[str] = []
        for index, sources in enumerate(arg_sources):
            argument_name = argument_names[index]
            arg_node = self._node(
                "call_argument", argument_expressions[index],
                name=argument_name if argument_name else str(index),
                expression=f"argument {index}: {self._text(argument_expressions[index])}",
            )
            for source in sorted(set(sources)):
                self._edge(source, arg_node, "argument_value")
            self._edge(arg_node, call_node, "call_argument")
            argument_nodes.append(arg_node)

        records = self.call_index.get((self.path, expression.lineno), [])
        matching = [record for record in records if record.get("expression") == call_text]
        record = matching.pop(0) if matching else None
        resolution = record.get("resolution", "unresolved") if record else "unresolved"
        result_node = self._node("call_result", expression, expression=call_text)
        certainty = "candidate" if resolution in ("resolved", "ambiguous") else "unknown"
        self._edge(call_node, result_node, "call_produces_result", certainty)
        self.calls.append({
            "call_node": call_node, "result_node": result_node,
            "argument_nodes": argument_nodes,
            "argument_names": argument_names,
            "candidate_symbol_ids": sorted(record.get("candidate_symbol_ids", [])) if record else [],
            "resolution": resolution,
            "has_star_arguments": any(isinstance(arg, ast.Starred) for arg in expression.args)
                or any(keyword.arg is None for keyword in expression.keywords),
            "source_location": self._location(expression),
            "expression": call_text,
        })
        return [result_node]

    def _expr(self, expression: ast.AST | None) -> list[str]:
        if expression is None:
            return []
        if isinstance(expression, ast.Name):
            return self._read_name(expression.id, expression)
        if isinstance(expression, ast.Constant):
            return [self._node("constant", expression, expression=self._text(expression))]
        if isinstance(expression, ast.Call):
            return self._call(expression)
        if isinstance(expression, ast.Attribute):
            key = self._target_key(expression)
            if key and key in self.env:
                read = self._node("attribute_read", expression, key, self._text(expression))
                for definition in sorted(self.env[key]):
                    self._edge(definition, read, "reads_from")
                return [read]
            base_sources = self._expr(expression.value)
            read = self._node("unknown_attribute_read", expression, expression.attr, self._text(expression))
            for source in base_sources:
                self._edge(source, read, "attribute_base", "candidate")
            self.unsupported.append({
                "path": self.path, "line": self._location(expression)["line"],
                "kind": "dynamic_attribute_read", "attribute": expression.attr,
            })
            return [read]

        child_sources: list[str] = []
        for child in ast.iter_child_nodes(expression):
            if isinstance(child, ast.expr):
                child_sources.extend(self._expr(child))
        transform = self._node("transformation", expression, expression=type(expression).__name__ + ": " + self._text(expression))
        for source in sorted(set(child_sources)):
            self._edge(source, transform, "transforms")
        if not child_sources:
            unknown = self._node("unknown_expression_input", expression, expression_type := type(expression).__name__, self._text(expression))
            self._edge(unknown, transform, "unknown_expression_source", "unknown")
            self.unsupported.append({
                "path": self.path, "line": self._location(expression)["line"],
                "kind": "expression_without_resolved_inputs",
                "expression_type": expression_type,
            })
        return [transform]

    def _merge(self, environments: list[dict[str, set[str]]], node: ast.AST,
               kind: str) -> None:
        names = sorted(set().union(*(env.keys() for env in environments)))
        merged: dict[str, set[str]] = {}
        for name in names:
            definitions = set().union(*(env.get(name, set()) for env in environments))
            if not definitions:
                continue
            missing_path = any(name not in env for env in environments)
            if len(definitions) == 1 and not missing_path:
                merged[name] = definitions
                continue
            join = self._node(kind, node, name, f"join {name}")
            for definition in sorted(definitions):
                self._edge(definition, join, kind, "candidate")
            if missing_path:
                unknown = self._node("unknown_path_value", node, name, f"{name} may be undefined on another path")
                self._edge(unknown, join, kind, "unknown")
            merged[name] = {join}
        self.env = merged

    def _block(self, statements: list[ast.stmt]) -> None:
        for statement in statements:
            if self.limited:
                break
            self._stmt(statement)

    def _stmt(self, statement: ast.stmt) -> None:
        if isinstance(statement, ast.Assign):
            sources = self._expr(statement.value)
            for target in statement.targets:
                self._assign(target, sources, statement.value)
            return
        if isinstance(statement, ast.AnnAssign):
            sources = self._expr(statement.value)
            self._assign(statement.target, sources, statement.value or statement.target)
            return
        if isinstance(statement, ast.AugAssign):
            previous = self._expr(statement.target)
            value = self._expr(statement.value)
            transform = self._node("transformation", statement, expression=self._text(statement))
            for source in previous + value:
                self._edge(source, transform, "augmented_assignment")
            self._assign(statement.target, [transform], statement, "reassignment")
            return
        if isinstance(statement, ast.Expr):
            self._expr(statement.value)
            return
        if isinstance(statement, ast.Return):
            sources = self._expr(statement.value)
            returned = self._node("return_value", statement, expression=self._text(statement))
            for source in sources:
                self._edge(source, returned, "returned_value")
            if not sources:
                constant = self._node("constant", statement, expression="None")
                self._edge(constant, returned, "returned_value")
            self.return_nodes.append(returned)
            return
        if isinstance(statement, ast.If):
            test_sources = self._expr(statement.test)
            branch = self._node("branch_condition", statement, expression=self._text(statement.test))
            for source in test_sources:
                self._edge(source, branch, "controls_branch")
            before = {key: set(value) for key, value in self.env.items()}
            self.env = {key: set(value) for key, value in before.items()}
            self._block(statement.body)
            true_env = {key: set(value) for key, value in self.env.items()}
            self.env = {key: set(value) for key, value in before.items()}
            self._block(statement.orelse)
            false_env = {key: set(value) for key, value in self.env.items()}
            self._merge([true_env, false_env], statement, "branch_merge")
            return
        if isinstance(statement, (ast.For, ast.AsyncFor, ast.While)):
            loop_inputs = self._expr(statement.iter if isinstance(statement, (ast.For, ast.AsyncFor)) else statement.test)
            loop_node = self._node("loop_condition", statement, expression=self._text(statement))
            for source in loop_inputs:
                self._edge(source, loop_node, "controls_loop")
            before = {key: set(value) for key, value in self.env.items()}
            self.env = {key: set(value) for key, value in before.items()}
            if isinstance(statement, (ast.For, ast.AsyncFor)):
                self._assign(statement.target, loop_inputs, statement.iter, "loop_target")
            self._block(statement.body)
            body_env = {key: set(value) for key, value in self.env.items()}
            self.env = {key: set(value) for key, value in before.items()}
            self._block(statement.orelse)
            else_env = {key: set(value) for key, value in self.env.items()}
            self._merge([before, body_env, else_env], statement, "loop_merge")
            return
        if isinstance(statement, ast.Try):
            before = {key: set(value) for key, value in self.env.items()}
            branches: list[dict[str, set[str]]] = []
            self.env = {key: set(value) for key, value in before.items()}
            self._block(statement.body)
            body_env = {key: set(value) for key, value in self.env.items()}
            self._block(statement.orelse)
            branches.append({key: set(value) for key, value in self.env.items()})
            for handler in statement.handlers:
                self.env = {key: set(value) for key, value in before.items()}
                if handler.name:
                    handler_value = self._node("exception_input", handler, handler.name, self._text(handler.type) if handler.type else "exception")
                    self.env[handler.name] = {handler_value}
                self._block(handler.body)
                branches.append({key: set(value) for key, value in self.env.items()})
            self._merge([body_env, *branches], statement, "exception_merge")
            self._block(statement.finalbody)
            return
        if isinstance(statement, (ast.With, ast.AsyncWith)):
            for item in statement.items:
                sources = self._expr(item.context_expr)
                if item.optional_vars:
                    self._assign(item.optional_vars, sources, item.context_expr, "context_definition")
            self._block(statement.body)
            return
        if isinstance(statement, ast.Match):
            subject = self._expr(statement.subject)
            before = {key: set(value) for key, value in self.env.items()}
            branches = []
            for case in statement.cases:
                self.env = {key: set(value) for key, value in before.items()}
                case_node = self._node("match_case", case.pattern, expression=self._text(case.pattern))
                for source in subject:
                    self._edge(source, case_node, "controls_case", "candidate")
                if case.guard:
                    self._expr(case.guard)
                self._block(case.body)
                branches.append({key: set(value) for key, value in self.env.items()})
            self._merge([before, *branches], statement, "match_merge")
            return
        if isinstance(statement, ast.Raise):
            self._expr(statement.exc)
            self._expr(statement.cause)
            return
        if isinstance(statement, ast.Assert):
            self._expr(statement.test)
            self._expr(statement.msg)
            return
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            definition = self._node("scope_definition", statement, statement.name, self._text(statement))
            self.env[statement.name] = {definition}
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                nested_name = f"{self.symbol['qualified_name']}.{statement.name}"
                self.nested_closures[nested_name] = {
                    key: set(value) for key, value in self.env.items()
                }
            return
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                local = alias.asname or alias.name.split(".")[0]
                imported = self._node("import_input", statement, local, alias.name)
                self.env[local] = {imported}
            return
        if isinstance(statement, ast.ImportFrom):
            for alias in statement.names:
                local = alias.asname or alias.name
                imported = self._node("import_input", statement, local, f"{statement.module or ''}.{alias.name}".strip("."))
                self.env[local] = {imported}
            return
        if isinstance(statement, (ast.Pass, ast.Break, ast.Continue, ast.Global, ast.Nonlocal)):
            return
        self.unsupported.append({
            "path": self.path, "line": self._location(statement)["line"],
            "kind": "unsupported_statement", "node_type": type(statement).__name__,
        })
        unknown = self._node("unsupported_statement", statement, expression=self._text(statement))
        self._edge(unknown, unknown, "unknown_flow", "unknown")

    def build(self, function_node: ast.FunctionDef | ast.AsyncFunctionDef,
              control_flow: dict[str, Any] | None) -> dict[str, Any]:
        args = function_node.args
        parameters = (
            list(args.posonlyargs) + list(args.args)
            + ([args.vararg] if args.vararg else [])
            + list(args.kwonlyargs)
            + ([args.kwarg] if args.kwarg else [])
        )
        for position, argument in enumerate(parameters):
            parameter = self._node("parameter", argument, argument.arg, argument.arg)
            self.env[argument.arg] = {parameter}
            if argument is args.vararg:
                parameter_kind = "var_positional"
            elif argument is args.kwarg:
                parameter_kind = "var_keyword"
            elif argument in args.posonlyargs:
                parameter_kind = "positional_only"
            elif argument in args.kwonlyargs:
                parameter_kind = "keyword_only"
            else:
                parameter_kind = "positional_or_keyword"
            self.parameter_nodes.append({
                "name": argument.arg, "position": position, "node": parameter,
                "kind": parameter_kind,
            })
        self._block(function_node.body)
        if not _always_terminates(function_node.body):
            implicit = self._node("implicit_return", function_node, expression="implicit None")
            constant = self._node("constant", function_node, expression="None")
            self._edge(constant, implicit, "returned_value")
            self.return_nodes.append(implicit)
        for nested_name in list(self.nested_closures):
            self.nested_closures[nested_name] = {
                key: set(value) for key, value in self.env.items()
            }
        self.nodes.sort(key=lambda item: (
            item["source_location"]["line"], item["source_location"]["column"],
            item["kind"], item["id"],
        ))
        self.edges.sort(key=lambda item: (item["source"], item["kind"], item["target"], item["certainty"]))
        return {
            "symbol_id": self.symbol["id"],
            "qualified_name": self.symbol["qualified_name"],
            "path": self.path,
            "line": self.symbol["line"],
            "parameters": self.parameter_nodes,
            "return_nodes": sorted(self.return_nodes),
            "control_flow_symbol_id": self.symbol["id"] if control_flow else None,
            "control_flow_node_ids": sorted(n["id"] for n in control_flow.get("nodes", [])) if control_flow else [],
            "nodes": self.nodes,
            "edges": self.edges,
            "calls": self.calls,
            "nested_closures": {
                nested: {name: sorted(definitions) for name, definitions in environment.items()}
                for nested, environment in self.nested_closures.items()
            },
            "coverage": {
                "status": "partial" if self.unsupported or self.limited else "complete",
                "unsupported_flows": self.unsupported,
                "node_limit": self.max_nodes,
                "node_limit_reached": self.limited,
            },
        }


def build_data_flow(
    index_data: dict[str, Any],
    repository_root: str | Path,
    *,
    repository_id: str,
    revision: str,
    max_nodes_per_function: int = 5000,
    max_functions: int = 2000,
) -> dict[str, Any]:
    if index_data.get("schema_version") not in SUPPORTED_INDEX_SCHEMAS:
        raise ValueError("unsupported repository-index schema_version")
    if not repository_id.strip() or not revision.strip():
        raise ValueError("repository_id and revision are required")
    if max_nodes_per_function < 10 or max_functions < 1:
        raise ValueError("resource limits are too small")
    root = Path(repository_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("repository_root must be a directory")

    control = build_control_flow(
        index_data, root, repository_id=repository_id, revision=revision
    )
    control_by_symbol = {item["symbol_id"]: item for item in control["functions"]}
    call_index: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for record in index_data.get("call_edges", []):
        call_index[(record.get("path", ""), record.get("line", 0))].append(record)
    for records in call_index.values():
        records.sort(key=lambda item: (item.get("expression", ""), item.get("resolution", "")))

    source_cache: dict[str, tuple[str, ast.Module]] = {}
    file_errors: list[dict[str, Any]] = []
    for record in index_data.get("files", []):
        if record.get("status") != "parsed":
            continue
        relative = record.get("path", "")
        candidate = (root / relative).resolve(strict=False)
        try:
            candidate.relative_to(root)
            source = candidate.read_text(encoding="utf-8")
            source_cache[relative] = (source, ast.parse(source, filename=relative))
        except (ValueError, OSError, UnicodeDecodeError, SyntaxError) as exc:
            file_errors.append({"path": relative, "status": type(exc).__name__})

    symbols = sorted(
        (item for item in index_data.get("symbols", []) if item.get("kind") in FUNCTION_KINDS),
        key=lambda item: (item.get("path", ""), item.get("line", 0), item.get("qualified_name", "")),
    )
    function_results: list[dict[str, Any]] = []
    closure_contexts: dict[str, dict[str, set[str]]] = {}
    closure_node_contexts: dict[str, dict[str, dict[str, Any]]] = {}
    summaries: dict[str, dict[str, Any]] = {}
    for symbol in symbols[:max_functions]:
        cached = source_cache.get(symbol.get("path", ""))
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
                "path": symbol.get("path"), "line": symbol.get("line"),
                "status": "function_identity_ambiguous" if candidates else "function_identity_missing",
            })
            continue
        flow = _FunctionFlow(
            symbol, source, symbol["path"], call_index,
            closure_contexts.get(symbol["qualified_name"]),
            closure_node_contexts.get(symbol["qualified_name"]),
            max_nodes_per_function,
        )
        result = flow.build(candidates[0], control_by_symbol.get(symbol["id"]))
        function_results.append(result)
        closure_contexts.update(flow.nested_closures)
        parent_nodes = {node["id"]: node for node in result["nodes"]}
        for nested_name, environment in flow.nested_closures.items():
            closure_node_contexts[nested_name] = {
                node_id: parent_nodes[node_id]
                for definitions in environment.values()
                for node_id in definitions if node_id in parent_nodes
            }
        summaries[symbol["id"]] = {
            "parameters": result["parameters"],
            "return_nodes": result["return_nodes"],
            "function_index": len(function_results) - 1,
        }

    # Link call arguments and return values only to indexed static candidates.
    for caller in function_results:
        caller_nodes = {node["id"]: node for node in caller["nodes"]}
        for call in caller["calls"]:
            candidate_ids = call["candidate_symbol_ids"]
            if call["resolution"] not in ("resolved", "ambiguous") or not candidate_ids:
                for argument in call["argument_nodes"]:
                    caller["edges"].append({
                        "source": argument, "target": call["result_node"],
                        "kind": "unknown_call_flow", "certainty": "unknown",
                        "source_location": caller_nodes[argument]["source_location"],
                        "target_source_location": caller_nodes[call["result_node"]]["source_location"],
                    })
                continue
            for candidate_id in candidate_ids:
                callee = summaries.get(candidate_id)
                if callee is None:
                    for argument in call["argument_nodes"]:
                        caller["edges"].append({
                            "source": argument, "target": call["result_node"],
                            "kind": "unknown_candidate_flow", "certainty": "unknown",
                            "source_location": caller_nodes[argument]["source_location"],
                            "target_source_location": caller_nodes[call["result_node"]]["source_location"],
                        })
                    continue
                callee_result = function_results[callee["function_index"]]
                callee_nodes = {node["id"]: node for node in callee_result["nodes"]}
                params = callee["parameters"]
                positional_params = [
                    item for item in params
                    if item["kind"] in ("positional_only", "positional_or_keyword")
                ]
                var_positional = next((item for item in params if item["kind"] == "var_positional"), None)
                for position, argument in enumerate(call["argument_nodes"]):
                    if call["has_star_arguments"]:
                        caller["edges"].append({
                            "source": argument, "target": call["result_node"],
                            "kind": "star_argument_unknown_flow", "certainty": "unknown",
                            "source_location": caller_nodes[argument]["source_location"],
                            "target_source_location": caller_nodes[call["result_node"]]["source_location"],
                        })
                        continue
                    argument_name = call["argument_names"][position]
                    if argument_name:
                        parameter = next((item for item in params if item["name"] == argument_name), None)
                    else:
                        parameter = positional_params[position] if position < len(positional_params) else var_positional
                    if parameter:
                        caller["edges"].append({
                            "source": argument, "target": parameter["node"],
                            "kind": "argument_to_parameter", "certainty": "candidate",
                            "source_location": caller_nodes[argument]["source_location"],
                            "target_source_location": callee_nodes[parameter["node"]]["source_location"],
                        })
                    else:
                        caller["edges"].append({
                            "source": argument, "target": call["result_node"],
                            "kind": "unmatched_argument_flow", "certainty": "unknown",
                            "source_location": caller_nodes[argument]["source_location"],
                            "target_source_location": caller_nodes[call["result_node"]]["source_location"],
                        })
                for returned in callee["return_nodes"]:
                    return_node = callee_nodes.get(returned)
                    caller["edges"].append({
                        "source": returned, "target": call["result_node"],
                        "kind": "return_to_call_result", "certainty": "candidate",
                        "source_location": return_node["source_location"] if return_node else call["source_location"],
                        "target_source_location": caller_nodes[call["result_node"]]["source_location"],
                    })

    all_nodes = [node for function in function_results for node in function["nodes"]]
    all_edges = [edge for function in function_results for edge in function["edges"]]
    all_nodes.sort(key=lambda item: (item["source_location"]["path"], item["source_location"]["line"], item["id"]))
    all_edges.sort(key=lambda item: (item["source_location"]["path"], item["source_location"]["line"], item["kind"], item["source"], item["target"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": {"id": repository_id, "name": index_data.get("repository", {}).get("name"), "revision": revision},
        "source_index_schema_version": index_data["schema_version"],
        "control_flow_schema_version": CONTROL_FLOW_SCHEMA_VERSION,
        "analysis": "static_interprocedural_data_flow",
        "execution": "not_executed",
        "functions": function_results,
        "nodes": all_nodes,
        "edges": all_edges,
        "coverage": {
            "status": "partial" if (
                file_errors or len(symbols) > max_functions
                or index_data.get("coverage", {}).get("status") != "complete"
                or control.get("coverage", {}).get("status") != "complete"
                or any(function["coverage"]["status"] != "complete" for function in function_results)
            ) else "complete",
            "file_errors": sorted(file_errors, key=lambda item: (item.get("path", ""), item.get("line", 0))),
            "function_limit": max_functions,
            "functions_discovered": len(symbols),
            "functions_analyzed": len(function_results),
            "max_nodes_per_function": max_nodes_per_function,
            "control_flow_coverage": control.get("coverage", {}).get("status", "unknown"),
            "ambiguous_and_unresolved_calls_remain_non_definite": True,
        },
    }


def slice_data_flow(
    graph: dict[str, Any],
    *,
    direction: str = "both",
    node_id: str | None = None,
    symbol_id: str | None = None,
    path: str | None = None,
    line: int | None = None,
    max_depth: int = 8,
    max_nodes: int = 500,
) -> dict[str, Any]:
    if direction not in {"forward", "backward", "both"}:
        raise ValueError("direction must be forward, backward, or both")
    if max_depth < 0 or max_nodes < 1:
        raise ValueError("slice limits must be non-negative/positive")
    nodes = {item["id"]: item for item in graph.get("nodes", [])}
    starts = []
    for item in nodes.values():
        if node_id and item["id"] == node_id:
            starts.append(item["id"])
        elif symbol_id and item.get("symbol_id") == symbol_id:
            starts.append(item["id"])
        elif path and line is not None and item["source_location"]["path"] == path and item["source_location"]["line"] == line:
            starts.append(item["id"])
    if not starts:
        raise ValueError("no data-flow nodes match the supplied selector")
    forward: dict[str, set[str]] = defaultdict(set)
    backward: dict[str, set[str]] = defaultdict(set)
    for edge in graph.get("edges", []):
        forward[edge["source"]].add(edge["target"])
        backward[edge["target"]].add(edge["source"])
    selected_starts = sorted(set(starts))
    truncated = len(selected_starts) > max_nodes
    selected_starts = selected_starts[:max_nodes]
    pending = deque((item, 0) for item in selected_starts)
    seen = set(selected_starts)
    while pending:
        current, depth = pending.popleft()
        if depth >= max_depth:
            if (direction in ("forward", "both") and forward.get(current)) or (direction in ("backward", "both") and backward.get(current)):
                truncated = True
            continue
        neighbors: set[str] = set()
        if direction in ("forward", "both"):
            neighbors.update(forward.get(current, set()))
        if direction in ("backward", "both"):
            neighbors.update(backward.get(current, set()))
        for neighbor in sorted(neighbors):
            if neighbor in seen:
                continue
            if len(seen) >= max_nodes:
                truncated = True
                pending.clear()
                break
            seen.add(neighbor)
            pending.append((neighbor, depth + 1))
    selected_edges = [
        edge for edge in graph.get("edges", [])
        if edge["source"] in seen and edge["target"] in seen
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "direction": direction,
        "start_nodes": selected_starts,
        "nodes": [nodes[item] for item in sorted(seen)],
        "edges": selected_edges,
        "coverage": {
            "status": "partial" if truncated else "complete",
            "max_depth": max_depth, "max_nodes": max_nodes,
            "truncated": truncated,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build deterministic Python data-flow graphs and bounded slices.")
    parser.add_argument("index", type=Path, help="repository-index JSON file")
    parser.add_argument("repository_root", type=Path, help="source checkout matching the index revision")
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--max-nodes-per-function", type=int, default=5000)
    parser.add_argument("--max-functions", type=int, default=2000)
    parser.add_argument("--slice-node")
    parser.add_argument("--slice-symbol")
    parser.add_argument("--slice-path")
    parser.add_argument("--slice-line", type=int)
    parser.add_argument("--direction", choices=("forward", "backward", "both"), default="both")
    parser.add_argument("--max-depth", type=int, default=8)
    parser.add_argument("--max-slice-nodes", type=int, default=500)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    index_data = json.loads(args.index.read_text(encoding="utf-8"))
    result = build_data_flow(
        index_data, args.repository_root, repository_id=args.repository_id,
        revision=args.revision, max_nodes_per_function=args.max_nodes_per_function,
        max_functions=args.max_functions,
    )
    if args.slice_node or args.slice_symbol or (args.slice_path and args.slice_line is not None):
        result["slice"] = slice_data_flow(
            result, direction=args.direction, node_id=args.slice_node,
            symbol_id=args.slice_symbol, path=args.slice_path, line=args.slice_line,
            max_depth=args.max_depth, max_nodes=args.max_slice_nodes,
        )
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
