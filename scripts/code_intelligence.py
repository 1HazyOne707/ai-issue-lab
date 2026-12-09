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
