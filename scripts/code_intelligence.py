"""Deterministic, read-only source intelligence for CI incident evidence.

INTEGRATION_STATUS (2026-12-18): STATIC_TEST_TO_SOURCE_ONLY.
This module traces supported AST/call relationships; it does not execute tests,
collect runtime events, or integrate Tracer Tree. See
 docs/tracer-tree-integration-status.md for the verified boundary.
"""
from __future__ import annotations

import ast
from pathlib import PurePosixPath
from typing import Any


MAX_SOURCE_BYTES = 512 * 1024
MAX_SYMBOLS = 100
MAX_IMPORTS = 80
MAX_CALLS = 80


def _safe_relative_path(path: str) -> bool:
    candidate = PurePosixPath(path)
    return bool(path) and not candidate.is_absolute() and all(
        part not in {"", ".", ".."} for part in candidate.parts
    )


def analyze_python_source(path: str, source: str, line: int) -> dict[str, Any]:
    """Summarize Python structure and the scope containing a reported line.

    This parses source as syntax only. It never imports, evaluates, or executes it.
    """
    result: dict[str, Any] = {
        "language": "python", "path": path, "line": line,
        "status": "unavailable", "execution": "not_executed",
    }
    if not _safe_relative_path(path):
        return {**result, "status": "rejected_unsafe_path"}
    if not isinstance(source, str) or len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
        return {**result, "status": "source_too_large_or_invalid"}
    if not isinstance(line, int) or line < 1:
        return {**result, "status": "invalid_line"}
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return {
            **result, "status": "syntax_error",
            "syntax_error": {"message": exc.msg, "line": exc.lineno, "offset": exc.offset},
        }

    scopes: list[dict[str, Any]] = []
    symbols: list[dict[str, Any]] = []
    imports: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []

    class StructureVisitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            symbols.append({"kind": "class", "name": node.name, "line": node.lineno, "end_line": node.end_lineno})
            scopes.append({"kind": "class", "name": node.name, "line": node.lineno, "end_line": node.end_lineno})
            self.generic_visit(node)

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            symbols.append({"kind": "function", "name": node.name, "line": node.lineno, "end_line": node.end_lineno,
                            "async": isinstance(node, ast.AsyncFunctionDef)})
            scopes.append({"kind": "function", "name": node.name, "line": node.lineno, "end_line": node.end_lineno})
            self.generic_visit(node)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Import(self, node: ast.Import) -> None:
            for alias in node.names:
                imports.append({"module": alias.name, "name": None, "alias": alias.asname, "line": node.lineno})

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            for alias in node.names:
                imports.append({"module": node.module or "", "name": alias.name, "alias": alias.asname,
                                "level": node.level, "line": node.lineno})

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            else:
                name = "<dynamic>"
            calls.append({"name": name, "line": node.lineno})
            self.generic_visit(node)

    StructureVisitor().visit(tree)
    enclosing = [scope for scope in scopes if scope["line"] <= line <= scope["end_line"]]
    enclosing.sort(key=lambda scope: (scope["line"], -scope["end_line"]))
    enclosing = enclosing[-8:]
    relevant_calls = [
        call for call in calls
        if not enclosing or enclosing[-1]["line"] <= call["line"] <= enclosing[-1]["end_line"]
    ]
    return {
        **result,
        "status": "parsed",
        "module": PurePosixPath(path).stem,
        "line_count": len(source.splitlines()),
        "scope": enclosing,
        "symbols": symbols[:MAX_SYMBOLS],
        "symbols_truncated": len(symbols) > MAX_SYMBOLS,
        "imports": imports[:MAX_IMPORTS],
        "imports_truncated": len(imports) > MAX_IMPORTS,
        "calls_in_innermost_scope": relevant_calls[:MAX_CALLS],
        "calls_truncated": len(relevant_calls) > MAX_CALLS,
    }


def extract_python_symbol_contexts(
    path: str,
    source: str,
    symbol_names: list[str],
    *,
    max_symbols: int = 20,
    max_context_chars: int = 24000,
) -> dict[str, Any]:
    """Return bounded full definitions reachable from named local Python symbols.

    This is syntax-only evidence collection. It does not import, evaluate, or execute
    repository code. Only definitions in the supplied file are followed.
    """
    result: dict[str, Any] = {
        "language": "python", "path": path, "status": "unavailable",
        "execution": "not_executed", "symbols": [], "symbols_truncated": False,
    }
    if not _safe_relative_path(path):
        return {**result, "status": "rejected_unsafe_path"}
    if not isinstance(source, str) or len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
        return {**result, "status": "source_too_large_or_invalid"}
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        return {**result, "status": "syntax_error",
                "syntax_error": {"message": exc.msg, "line": exc.lineno, "offset": exc.offset}}

    lines = source.splitlines()
    definitions: dict[str, list[ast.AST]] = {}

    class DefinitionCollector(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            definitions.setdefault(node.name, []).append(node)
            self.generic_visit(node)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            definitions.setdefault(node.name, []).append(node)
            self.generic_visit(node)

    DefinitionCollector().visit(tree)
    for statement in tree.body:
        targets: list[ast.AST] = []
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        for target in targets:
            if isinstance(target, ast.Name):
                definitions.setdefault(target.id, []).append(statement)

    def local_calls(node: ast.AST) -> list[str]:
        names: list[str] = []

        class CallCollector(ast.NodeVisitor):
            def visit_FunctionDef(self, child: ast.FunctionDef) -> None:
                if child is node:
                    for statement in child.body:
                        self.visit(statement)

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Lambda(self, child: ast.Lambda) -> None:
                self.visit(child.body)

            def visit_ClassDef(self, child: ast.ClassDef) -> None:
                if child is node:
                    for statement in child.body:
                        self.visit(statement)

            def visit_Call(self, child: ast.Call) -> None:
                if isinstance(child.func, ast.Name):
                    names.append(child.func.id)
                elif isinstance(child.func, ast.Attribute):
                    names.append(child.func.attr)
                self.generic_visit(child)

        collector = CallCollector()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for statement in node.body:
                collector.visit(statement)
        return list(dict.fromkeys(names))

    def local_references(node: ast.AST) -> list[str]:
        names: list[str] = []

        class ReferenceCollector(ast.NodeVisitor):
            def visit_FunctionDef(self, child: ast.FunctionDef) -> None:
                if child is node:
                    for statement in child.body:
                        self.visit(statement)

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, child: ast.ClassDef) -> None:
                if child is node:
                    for statement in child.body:
                        self.visit(statement)

            def visit_Name(self, child: ast.Name) -> None:
                if isinstance(child.ctx, ast.Load):
                    names.append(child.id)

        collector = ReferenceCollector()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = (
                list(node.args.posonlyargs) + list(node.args.args)
                + list(node.args.kwonlyargs)
            )
            if node.args.vararg is not None:
                arguments.append(node.args.vararg)
            if node.args.kwarg is not None:
                arguments.append(node.args.kwarg)
            names.extend(argument.arg for argument in arguments)
            for statement in node.body:
                collector.visit(statement)
        elif isinstance(node, ast.ClassDef):
            for statement in node.body:
                collector.visit(statement)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            collector.visit(node.value)
        return list(dict.fromkeys(names))

    pending = list(dict.fromkeys(name for name in symbol_names if isinstance(name, str) and name))
    visited: set[tuple[str, int]] = set()
    contexts: list[dict[str, Any]] = []
    total_chars = 0
    while pending and len(contexts) < max_symbols:
        name = pending.pop(0)
        for node in definitions.get(name, []):
            identity = (name, getattr(node, "lineno", 0))
            if identity in visited:
                continue
            visited.add(identity)
            start = max(1, int(getattr(node, "lineno", 1)))
            end = min(len(lines), int(getattr(node, "end_lineno", start)))
            excerpt = "\n".join(f"{number}: {lines[number - 1]}" for number in range(start, end + 1))
            remaining = max_context_chars - total_chars
            if remaining <= 0:
                return {**result, "status": "partial_limit", "symbols": contexts,
                        "symbols_truncated": True}
            if len(excerpt) > remaining:
                excerpt = excerpt[:remaining] + "\n[definition excerpt truncated]"
            total_chars += len(excerpt)
            calls = local_calls(node)
            contexts.append({
                "name": name, "kind": type(node).__name__, "line": start,
                "end_line": end, "calls": calls, "excerpt": excerpt,
            })
            dependencies = calls + local_references(node)
            pending.extend(name for name in dependencies if name in definitions and name not in pending)
            if total_chars >= max_context_chars:
                break
    truncated = bool(pending) or len(contexts) >= max_symbols
    return {
        **result, "status": "parsed" if contexts else "no_matching_symbols",
        "symbols": contexts, "symbols_truncated": truncated,
        "requested_symbols": list(dict.fromkeys(symbol_names)),
    }


def extract_python_fixture_contexts(
    test_path: str,
    test_source: str,
    test_function: str,
    fixture_sources: list[dict[str, str]],
    *,
    max_symbols: int = 30,
    max_context_chars: int = 24000,
) -> dict[str, Any]:
    """Resolve pytest fixtures from applicable conftest files without executing code.

    fixture_sources must be ordered from the test's nearest directory toward
    the repository root. The first definition of a fixture name wins.
    """
    result: dict[str, Any] = {
        "status": "unavailable", "execution": "not_executed",
        "symbols": [], "symbols_truncated": False,
        "requested_fixtures": [], "autouse_fixtures": [],
    }
    if not _safe_relative_path(test_path):
        return {**result, "status": "rejected_unsafe_path"}
    try:
        test_tree = ast.parse(test_source, filename=test_path)
    except (SyntaxError, TypeError) as exc:
        return {**result, "status": "syntax_error",
                "syntax_error": {"message": str(exc)}}

    test_node = next((node for node in ast.walk(test_tree)
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and node.name == test_function), None)
    if test_node is None:
        return {**result, "status": "test_scope_not_found"}
    requested = [arg.arg for arg in (
        list(test_node.args.posonlyargs) + list(test_node.args.args)
        + list(test_node.args.kwonlyargs)
    ) if arg.arg not in {"self", "cls", "request"}]

    definitions: dict[str, dict[str, Any]] = {}
    all_fixture_functions: dict[tuple[str, str], tuple[str, bool]] = {}
    source_errors: list[dict[str, str]] = []
    ordered_sources = [{"path": test_path, "source": test_source}, *fixture_sources]
    for item in ordered_sources:
        path, source = item.get("path"), item.get("source")
        if not isinstance(path, str) or not _safe_relative_path(path) or not isinstance(source, str):
            continue
        try:
            tree = ast.parse(source, filename=path)
        except SyntaxError as exc:
            source_errors.append({"path": path, "status": "syntax_error", "message": exc.msg})
            continue
        pytest_aliases: set[str] = set()
        fixture_aliases = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "pytest":
                        pytest_aliases.add(alias.asname or "pytest")
            elif isinstance(node, ast.ImportFrom) and node.module == "pytest":
                for alias in node.names:
                    if alias.name == "fixture":
                        fixture_aliases.add(alias.asname or alias.name)
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            fixture_options = None
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                is_fixture = False
                if isinstance(target, ast.Name) and target.id in fixture_aliases:
                    is_fixture = True
                elif (isinstance(target, ast.Attribute) and target.attr == "fixture"
                      and isinstance(target.value, ast.Name) and target.value.id in pytest_aliases):
                    is_fixture = True
                if is_fixture:
                    fixture_options = decorator.keywords if isinstance(decorator, ast.Call) else []
                    break
            if fixture_options is None:
                continue
            fixture_name = node.name
            autouse = False
            for keyword in fixture_options:
                if keyword.arg == "name" and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                    fixture_name = keyword.value.value
                elif keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant):
                    autouse = keyword.value.value is True
            arguments = [arg.arg for arg in (
                list(node.args.posonlyargs) + list(node.args.args)
                + list(node.args.kwonlyargs)
            ) if arg.arg not in {"self", "cls", "request"}]
            all_fixture_functions[(path, node.name)] = (fixture_name, autouse)
            definitions.setdefault(fixture_name, {
                "path": path, "source": source, "function": node.name,
                "dependencies": arguments, "autouse": autouse,
            })

    autouse_names = [name for name, definition in definitions.items() if definition["autouse"]]
    pending = list(dict.fromkeys(requested + autouse_names))
    visited: set[str] = set()
    seen_symbols: set[tuple[str, str, int]] = set()
    function_fixtures = all_fixture_functions
    contexts: list[dict[str, Any]] = []
    total_chars = 0
    while pending and len(contexts) < max_symbols:
        fixture_name = pending.pop(0)
        if fixture_name in visited:
            continue
        visited.add(fixture_name)
        definition = definitions.get(fixture_name)
        if definition is None:
            continue
        extracted = extract_python_symbol_contexts(
            definition["path"], definition["source"], [definition["function"]],
            max_symbols=max_symbols, max_context_chars=max_context_chars,
        )
        for symbol in extracted.get("symbols", []):
            identity = (definition["path"], symbol.get("name", ""), symbol.get("line", 0))
            if identity in seen_symbols:
                continue
            fixture_identity = function_fixtures.get((definition["path"], symbol.get("name", "")))
            if fixture_identity and fixture_identity[0] != fixture_name:
                continue
            excerpt = symbol.get("excerpt", "")
            remaining = max_context_chars - total_chars
            if remaining <= 0:
                break
            if len(excerpt) > remaining:
                excerpt = excerpt[:remaining] + "\\n[definition excerpt truncated]"
            seen_symbols.add(identity)
            total_chars += len(excerpt)
            contexts.append({
                **symbol, "excerpt": excerpt, "path": definition["path"],
                "fixture_name": fixture_identity[0] if fixture_identity else None,
                "fixture_autouse": fixture_identity[1] if fixture_identity else False,
                "symbol_role": "fixture" if fixture_identity else "fixture_helper",
            })
        pending.extend(name for name in definition["dependencies"] if name not in visited and name not in pending)
        if total_chars >= max_context_chars:
            break
    unresolved = [name for name in requested if name not in definitions]
    truncated = bool(pending) or len(contexts) >= max_symbols or total_chars >= max_context_chars
    status = "parsed" if contexts else ("no_matching_fixtures" if not unresolved else "unresolved_fixtures")
    if contexts and unresolved:
        status = "partial"
    if source_errors and not contexts:
        status = "partial_source_errors"
    return {
        **result, "status": status, "symbols": contexts,
        "symbols_truncated": truncated, "requested_fixtures": requested,
        "autouse_fixtures": autouse_names, "unresolved_fixtures": unresolved,
        "source_errors": source_errors,
    }


def changed_python_symbols(source: str, patch: str) -> dict[str, Any]:
    """Map added/modified unified-diff lines to Python identifiers in that revision.

    This is static syntax analysis only: it does not import or execute source.
    Deleted-only changes are reported separately because they have no new-side line.
    """
    import re

    changed_lines: set[int] = set()
    deleted_line_count = 0
    new_line = 0
    for raw in patch.splitlines():
        header = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
        if header:
            new_line = int(header.group(2)) - 1
            continue
        if raw.startswith(("+++", "---", "\\")):
            continue
        if raw.startswith("+"):
            new_line += 1
            changed_lines.add(new_line)
        elif raw.startswith("-"):
            deleted_line_count += 1
        else:
            new_line += 1
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return {"status": "source_parse_error", "changed_lines": sorted(changed_lines),
                "changed_symbols": [], "deleted_line_count": deleted_line_count,
                "error": exc.msg}

    symbols: set[str] = set()
    for node in ast.walk(tree):
        start = getattr(node, "lineno", None)
        end = getattr(node, "end_lineno", start)
        if not isinstance(start, int) or not isinstance(end, int):
            continue
        if start not in changed_lines:
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for child in ast.walk(target):
                    if isinstance(child, ast.Name):
                        symbols.add(child.id)
        elif isinstance(node, ast.Name):
            symbols.add(node.id)
    return {"status": "parsed", "changed_lines": sorted(changed_lines),
            "changed_symbols": sorted(symbols), "deleted_line_count": deleted_line_count}


def trace_test_to_source(
    test_source: str, test_name: str, implementation_source: str, module_name: str,
    failure_line: int | None = None,
) -> dict[str, Any]:
    """Trace a test assertion through imported module calls to source dependencies.

    The trace is conservative static evidence: it follows direct named calls in one
    module and links asserted output fields to reachable producer loops and their
    input dependencies. It does not execute tests or infer arbitrary runtime data flow.
    """
    result: dict[str, Any] = {
        "status": "unresolved", "test_name": test_name, "module_name": module_name,
        "execution": "not_executed", "asserted_fields": [],
        "entrypoints": [], "reachable_functions": [],
        "output_functions": [], "source_symbols": [],
        "asserted_names": [], "monkeypatched_targets": [],
        "observed_calls": [], "unmatched_monkeypatch_targets": [],
        "failure_site": None,
    }
    if any(not isinstance(value, str) or not value or len(value) > 512 * 1024
           for value in (test_source, implementation_source, test_name, module_name)):
        return {**result, "status": "invalid_or_oversized_input"}
    try:
        test_tree = ast.parse(test_source)
        implementation_tree = ast.parse(implementation_source)
    except SyntaxError as exc:
        return {**result, "status": "source_parse_error", "error": exc.msg}

    test_function = next((node for node in ast.walk(test_tree)
                          if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                          and node.name == test_name), None)
    if test_function is None:
        return {**result, "status": "test_function_not_found"}

    module_aliases: set[str] = set()
    for node in ast.walk(test_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module_name:
                    module_aliases.add(alias.asname or alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom):
            if (node.module == module_name or (node.module and node.module.endswith("." + module_name))
                    or (module_name.isidentifier() and any(alias.name == module_name for alias in node.names))):
                for alias in node.names:
                    if alias.name == module_name or node.module == module_name or (node.module and node.module.endswith("." + module_name)):
                        module_aliases.add(alias.asname or alias.name)
    if not module_aliases:
        return {**result, "status": "implementation_module_not_imported"}

    asserted_fields: set[str] = set()
    asserted_names: set[str] = set()
    input_fields: set[str] = set()
    monkeypatched_targets: set[str] = set()
    for node in ast.walk(test_function):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == "setattr" and len(node.args) >= 2:
            target_object, target_name = node.args[:2]
            if (isinstance(target_object, ast.Name) and target_object.id in module_aliases
                    and isinstance(target_name, ast.Constant) and isinstance(target_name.value, str)):
                monkeypatched_targets.add(target_name.value)
    for node in ast.walk(test_function):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for child in ast.walk(target):
                    if isinstance(child, ast.Subscript) and isinstance(child.slice, ast.Constant) and isinstance(child.slice.value, str):
                        input_fields.add(child.slice.value)
    def collect_assertion_targets(expression: ast.AST) -> None:
        for child in ast.walk(expression):
            if isinstance(child, ast.Name):
                asserted_names.add(child.id)
            elif isinstance(child, ast.Subscript) and isinstance(child.slice, ast.Constant):
                if isinstance(child.slice.value, str):
                    asserted_fields.add(child.slice.value)

    for node in ast.walk(test_function):
        if isinstance(node, ast.Assert):
            collect_assertion_targets(node.test)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"assertEqual", "assertIs", "assertTrue", "assertFalse", "assertIn", "assertIsNone", "assertIsNotNone"}:
                for argument in node.args[:2]:
                    collect_assertion_targets(argument)

    entrypoints: set[str] = set()
    for node in ast.walk(test_function):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if isinstance(node.func.value, ast.Name) and node.func.value.id in module_aliases:
            entrypoints.add(node.func.attr)
    functions = {node.name: node for node in ast.walk(implementation_tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    entrypoints &= set(functions)
    if not entrypoints:
        return {**result, "status": "implementation_entrypoint_not_found",
                "asserted_fields": sorted(asserted_fields)}

    # Infer simple dispatcher branches from helper functions called by the test
    # (for example issue_report() versus pr_packet()). This avoids treating both
    # branches of a dispatcher as equally relevant when the test input identifies one.
    helper_shapes: set[str] = set()
    test_helpers = {node.name: node for node in test_tree.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for child in ast.walk(test_function):
        if not isinstance(child, ast.Call) or not isinstance(child.func, ast.Name):
            continue
        helper = test_helpers.get(child.func.id)
        if helper is None:
            continue
        helper_dicts: dict[str, ast.Dict] = {}
        for statement in ast.walk(helper):
            if isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Dict):
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        helper_dicts[target.id] = statement.value
            elif isinstance(statement, ast.Return) and isinstance(statement.value, ast.Dict):
                helper_dicts["<return>"] = statement.value
        for returned in (item for item in ast.walk(helper) if isinstance(item, ast.Return)):
            value = returned.value
            mapping = value if isinstance(value, ast.Dict) else helper_dicts.get(value.id) if isinstance(value, ast.Name) else None
            if isinstance(mapping, ast.Dict):
                helper_shapes.update(key.value for key in mapping.keys
                                     if isinstance(key, ast.Constant) and isinstance(key.value, str))
    selected_branch = "_issue_triage" if "issue" in helper_shapes else (
        "_pr_triage" if "packet_type" in helper_shapes else None
    )

    call_edges: dict[str, set[str]] = {}
    for name, node in functions.items():
        call_edges[name] = {
            child.func.id for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
            and child.func.id in functions
        }
    reachable: set[str] = set()
    pending = list(entrypoints)
    while pending and len(reachable) < 100:
        name = pending.pop()
        if name in reachable:
            continue
        reachable.add(name)
        pending.extend(call_edges.get(name, set()) - reachable)
    if selected_branch and selected_branch in reachable:
        reachable = (reachable - {"_issue_triage", "_pr_triage"}) | {selected_branch}
        # Retain only helpers reachable from the selected branch, plus entrypoints.
        branch_reachable: set[str] = set(entrypoints)
        branch_pending = [selected_branch]
        while branch_pending and len(branch_reachable) < 100:
            name = branch_pending.pop()
            if name in branch_reachable:
                continue
            branch_reachable.add(name)
            branch_pending.extend(call_edges.get(name, set()) - branch_reachable)
        reachable = branch_reachable

    output_functions: set[str] = set()
    source_symbols: set[str] = set()
    source_symbol_lines: dict[str, set[int]] = {}
    global_constants: set[str] = set()
    global_constant_lines: dict[str, set[int]] = {}
    for node in implementation_tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for child in ast.walk(target):
                    if isinstance(child, ast.Name) and child.id.isupper():
                        global_constants.add(child.id)
                        global_constant_lines.setdefault(child.id, set()).update(
                            range(node.lineno, (node.end_lineno or node.lineno) + 1)
                        )

    for name in reachable:
        node = functions[name]
        identifiers = {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
        local_bindings = {child.id for child in ast.walk(node)
                          if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Param))}
        parameter_names = {argument.arg for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
        string_fields = {child.value for child in ast.walk(node)
                         if isinstance(child, ast.Constant) and isinstance(child.value, str)}
        produced_fields = asserted_fields & (local_bindings | string_fields)
        if not produced_fields or produced_fields & parameter_names:
            continue
        output_functions.add(name)
        # Link test-mutated input fields to local variables, then retain only
        # those variables used by loops that append/assign the asserted output.
        input_dependencies: set[str] = set()
        for statement in ast.walk(node):
            if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
                continue
            value_fields = {child.value for child in ast.walk(statement.value)
                            if isinstance(child, ast.Constant) and isinstance(child.value, str)}
            if not (input_fields & value_fields):
                continue
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            input_dependencies.update(child.id for target in targets for child in ast.walk(target)
                                      if isinstance(child, ast.Name))
        output_loop_names: set[str] = set()
        for statement in ast.walk(node):
            if not isinstance(statement, (ast.For, ast.AsyncFor)):
                continue
            writes_output = any(
                isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                and child.func.attr in {"append", "extend", "update"}
                and isinstance(child.func.value, ast.Name) and child.func.value.id in produced_fields
                for child in ast.walk(statement)
            ) or any(
                isinstance(child, ast.Subscript) and isinstance(child.ctx, ast.Store)
                and isinstance(child.value, ast.Name) and child.value.id in produced_fields
                for child in ast.walk(statement)
            )
            if writes_output:
                output_loop_names.update(child.id for child in ast.walk(statement.iter) if isinstance(child, ast.Name))
        relevant_globals = identifiers & global_constants & output_loop_names
        relevant_inputs = input_dependencies & output_loop_names
        source_symbols.update(relevant_globals | relevant_inputs)
        for symbol in relevant_globals:
            source_symbol_lines.setdefault(symbol, set()).update(global_constant_lines.get(symbol, set()))
        for statement in ast.walk(node):
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                assigned = {child.id for target in targets for child in ast.walk(target) if isinstance(child, ast.Name)}
                if assigned & relevant_inputs:
                    source_fields = {child.value for child in ast.walk(statement.value)
                                     if isinstance(child, ast.Constant) and isinstance(child.value, str)}
                    if input_fields & source_fields:
                        for symbol in assigned & relevant_inputs:
                            source_symbol_lines.setdefault(symbol, set()).update(
                                range(statement.lineno, (statement.end_lineno or statement.lineno) + 1)
                            )
            elif isinstance(statement, (ast.For, ast.AsyncFor)):
                writes_output = any(
                    isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and child.func.attr in {"append", "extend", "update"}
                    and isinstance(child.func.value, ast.Name) and child.func.value.id in produced_fields
                    for child in ast.walk(statement)
                ) or any(
                    isinstance(child, ast.Subscript) and isinstance(child.ctx, ast.Store)
                    and isinstance(child.value, ast.Name) and child.value.id in produced_fields
                    for child in ast.walk(statement)
                )
                if writes_output:
                    iterator_names = {child.id for child in ast.walk(statement.iter) if isinstance(child, ast.Name)}
                    for symbol in iterator_names & (relevant_globals | relevant_inputs):
                        source_symbol_lines.setdefault(symbol, set()).update(
                            range(statement.lineno, (statement.end_lineno or statement.lineno) + 1)
                        )

    observed_calls = {
        child.func.id if isinstance(child.func, ast.Name) else child.func.attr
        for name in reachable for child in ast.walk(functions[name])
        if isinstance(child, ast.Call) and isinstance(child.func, (ast.Name, ast.Attribute))
    }
    unmatched_monkeypatch_targets = monkeypatched_targets - observed_calls
    failure_site = None
    if isinstance(failure_line, int) and failure_line > 0:
        containing = [node for node in ast.walk(implementation_tree)
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and node.lineno <= failure_line <= (node.end_lineno or node.lineno)]
        containing.sort(key=lambda node: (node.lineno, -(node.end_lineno or node.lineno)))
        if containing:
            scope = containing[-1]
            line_names = sorted({child.id for child in ast.walk(scope)
                                 if isinstance(child, ast.Name) and child.lineno == failure_line})
            line_attributes = sorted({
                ast.unparse(child) for child in ast.walk(scope)
                if isinstance(child, ast.Attribute) and child.lineno == failure_line
            })
            callers = sorted({name for name in reachable
                              if any(isinstance(child, ast.Call)
                                     and isinstance(child.func, ast.Name)
                                     and child.func.id == scope.name
                                     for child in ast.walk(functions[name]))})
            argument_bindings = []
            for caller_name in callers:
                for call in (child for child in ast.walk(functions[caller_name])
                             if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                             and child.func.id == scope.name):
                    parameters = [arg.arg for arg in (*scope.args.posonlyargs, *scope.args.args)]
                    for keyword in call.keywords:
                        if keyword.arg in parameters:
                            argument_bindings.append({"parameter": keyword.arg,
                                                      "test_expression": ast.unparse(keyword.value),
                                                      "caller": caller_name})
                    positional = parameters[-len(call.args):] if call.args else []
                    for parameter, value in zip(positional, call.args):
                        argument_bindings.append({"parameter": parameter,
                                                  "test_expression": ast.unparse(value),
                                                  "caller": caller_name})
            for call in (child for child in ast.walk(test_function)
                         if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                         and isinstance(child.func.value, ast.Name)
                         and child.func.value.id in module_aliases
                         and child.func.attr in entrypoints):
                for keyword in call.keywords:
                    if keyword.arg in line_names and not any(
                        item["parameter"] == keyword.arg for item in argument_bindings
                    ):
                        argument_bindings.append({"parameter": keyword.arg,
                                                  "test_expression": ast.unparse(keyword.value),
                                                  "caller": call.func.attr,
                                                  "binding_scope": "test_entrypoint_argument"})
            failure_site = {"function": scope.name, "line": failure_line,
                            "line_symbols": line_names, "line_attributes": line_attributes,
                            "reachable_callers": callers,
                            "argument_bindings": argument_bindings}
    status = "traced" if output_functions and source_symbols else (
        "partial_trace" if output_functions or failure_site or unmatched_monkeypatch_targets
        else "output_field_not_found_in_reachable_functions"
    )
    return {
        **result, "status": status, "asserted_fields": sorted(asserted_fields),
        "asserted_names": sorted(asserted_names),
        "monkeypatched_targets": sorted(monkeypatched_targets),
        "observed_calls": sorted(observed_calls),
        "unmatched_monkeypatch_targets": sorted(unmatched_monkeypatch_targets),
        "failure_site": failure_site,
        "entrypoints": sorted(entrypoints), "reachable_functions": sorted(reachable),
        "output_functions": sorted(output_functions), "source_symbols": sorted(source_symbols),
        "input_shape_hints": sorted(helper_shapes), "input_fields": sorted(input_fields),
        "source_symbol_lines": {key: sorted(value) for key, value in sorted(source_symbol_lines.items())},
        "selected_dispatch_branch": selected_branch,
        "basis": "test assertion field -> directly imported implementation entrypoint -> optional test-helper input shape -> bounded same-module call graph -> reachable function identifiers/global bindings",
        "limitations": [
            "Static name/call analysis only; no test or application code is executed.",
            "Only direct named calls within the implementation module are followed.",
            "A reachable function mentioning an asserted field is a candidate data producer, not proven runtime data flow.",
            "Dynamic dispatch, reflection, callbacks, cross-module calls, and alias-heavy data flow are not resolved.",
            "Monkeypatch target mismatches are static call-name comparisons, not proof that a callback would execute.",
        ],
    }
