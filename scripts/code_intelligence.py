"""Deterministic, read-only source intelligence for CI incident evidence."""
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
