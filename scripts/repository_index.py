"""Deterministic, read-only repository-wide Python structure index.

Target files are parsed with ast.parse only. They are never imported or executed.
Static call links are candidates, not proof of runtime dispatch.
"""
from __future__ import annotations

import ast
import copy
import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.2"
IGNORED_DIRECTORIES = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "__pycache__",
    ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".nox",
    "build", "dist", "node_modules", "site-packages",
}
DEFAULT_MAX_FILES = 1000
DEFAULT_MAX_FILE_BYTES = 512 * 1024
DEFAULT_MAX_TOTAL_BYTES = 20 * 1024 * 1024


def _module_name(relative: Path) -> str:
    parts = list(relative.parts)
    if parts[-1] == "__init__.py":
        parts.pop()
    else:
        parts[-1] = Path(parts[-1]).stem
    return ".".join(part for part in parts if part)


def _call_parts(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return list(reversed(parts))


def _stable_id(path: str, qualified_name: str, kind: str, line: int) -> str:
    raw = f"{path}\0{qualified_name}\0{kind}\0{line}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _relative_import_base(module: str, is_package: bool, level: int) -> str | None:
    package_parts = module.split(".") if module else []
    if not is_package and package_parts:
        package_parts = package_parts[:-1]
    remove = max(level - 1, 0)
    if remove > len(package_parts):
        return None
    if remove:
        package_parts = package_parts[:-remove]
    return ".".join(package_parts)


class _FileVisitor(ast.NodeVisitor):
    def __init__(self, path: str, module: str, is_package: bool) -> None:
        self.path = path
        self.module = module
        self.is_package = is_package
        self.scopes: list[tuple[str, str, int, int]] = []
        self.symbols: list[dict[str, Any]] = []
        self.imports: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    def _definition(self, node: ast.AST, kind: str, name: str) -> None:
        line = int(getattr(node, "lineno", 1))
        end_line = int(getattr(node, "end_lineno", line) or line)
        qualified = ".".join([scope[1] for scope in self.scopes] + [name])
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            signature_shape = f"({ast.unparse(node.args)})"
            if node.returns is not None:
                signature_shape += f" -> {ast.unparse(node.returns)}"
            signature = f"{name}{signature_shape}"
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(base) for base in node.bases)
            signature_shape = f"({bases})" if bases else "()"
            signature = f"class {name}{signature_shape}"
        else:
            signature_shape = kind
            signature = name
        normalized = copy.deepcopy(node)
        if hasattr(normalized, "name"):
            normalized.name = "<symbol>"
        definition_fingerprint = hashlib.sha256(
            ast.dump(normalized, include_attributes=False).encode("utf-8")
        ).hexdigest()
        signature_fingerprint = hashlib.sha256(signature_shape.encode("utf-8")).hexdigest()
        record = {
            "id": _stable_id(self.path, qualified, kind, line),
            "module": self.module,
            "path": self.path,
            "kind": kind,
            "name": name,
            "qualified_name": qualified,
            "parent_qualified_name": ".".join(scope[1] for scope in self.scopes),
            "line": line,
            "end_line": end_line,
            "signature": signature,
            "signature_fingerprint": signature_fingerprint,
            "definition_fingerprint": definition_fingerprint,
        }
        self.symbols.append(record)
        self.scopes.append((kind, name, line, end_line))
        self.generic_visit(node)
        self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._definition(node, "class", node.name)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._definition(node, "function", node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._definition(node, "async_function", node.name)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            target = alias.name if alias.asname else alias.name.split(".")[0]
            self.imports.append({
                "path": self.path, "module": self.module, "line": node.lineno,
                "kind": "module", "local_name": local,
                "target_module": target, "target_symbol": None,
                "imported_name": alias.name,
            })

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            base = _relative_import_base(
                self.module, self.is_package, node.level
            )
            target_module = ".".join(
                part for part in (base, node.module or "") if part
            ) if base is not None else ""
        else:
            target_module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                self.imports.append({
                    "path": self.path, "module": self.module, "line": node.lineno,
                    "kind": "star", "local_name": "*",
                    "target_module": target_module, "target_symbol": None,
                })
                continue
            self.imports.append({
                "path": self.path, "module": self.module, "line": node.lineno,
                "kind": "symbol", "local_name": alias.asname or alias.name,
                "target_module": target_module, "target_symbol": alias.name,
            })

    def visit_Call(self, node: ast.Call) -> None:
        parts = _call_parts(node.func)
        caller = self.scopes[-1][1] if self.scopes else "<module>"
        self.calls.append({
            "path": self.path, "module": self.module,
            "caller": caller, "line": node.lineno,
            "expression": ".".join(parts) if parts else "<dynamic>",
            "parts": parts,
        })
        self.generic_visit(node)


def _walk_python_files(root: Path, max_files: int) -> tuple[list[Path], int]:
    found: list[Path] = []
    omitted = 0
    for current, directories, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        directories[:] = sorted(
            name for name in directories
            if name not in IGNORED_DIRECTORIES
            and not (base / name).is_symlink()
        )
        for filename in sorted(filenames):
            candidate = base / filename
            if candidate.suffix != ".py" or candidate.is_symlink():
                continue
            if len(found) < max_files:
                found.append(candidate)
            else:
                omitted += 1
    return found, omitted


def index_repository(
    repository_root: str | Path,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    repository_id: str | None = None,
    revision: str | None = None,
) -> dict[str, Any]:
    """Return a deterministic index; no target code is imported or executed."""
    root = Path(repository_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("repository_root must be a directory")
    if min(max_files, max_file_bytes, max_total_bytes) < 1:
        raise ValueError("all resource limits must be positive")
    if bool(repository_id) != bool(revision):
        raise ValueError("repository_id and revision must be supplied together")

    paths, omitted_files = _walk_python_files(root, max_files)
    modules: list[dict[str, Any]] = []
    symbols: list[dict[str, Any]] = []
    imports: list[dict[str, Any]] = []
    raw_calls: list[dict[str, Any]] = []
    file_results: list[dict[str, Any]] = []
    total_bytes = 0
    skipped_for_total = 0

    for path in paths:
        relative = path.relative_to(root).as_posix()
        module = _module_name(path.relative_to(root))
        is_package = path.name == "__init__.py"
        try:
            size = path.stat().st_size
            if size > max_file_bytes:
                file_results.append({"path": relative, "status": "skipped_file_too_large", "bytes": size})
                continue
            if total_bytes + size > max_total_bytes:
                skipped_for_total += 1
                file_results.append({"path": relative, "status": "skipped_total_size_limit", "bytes": size})
                continue
            content = path.read_bytes()
            total_bytes += len(content)
            source = content.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            file_results.append({
                "path": relative, "status": "unavailable",
                "error_type": type(exc).__name__,
            })
            continue

        try:
            tree = ast.parse(source, filename=relative)
        except SyntaxError as exc:
            file_results.append({
                "path": relative, "status": "syntax_error",
                "line": exc.lineno, "offset": exc.offset, "message": exc.msg,
            })
            modules.append({"name": module, "path": relative, "status": "syntax_error"})
            continue

        visitor = _FileVisitor(relative, module, is_package)
        visitor.visit(tree)
        modules.append({"name": module, "path": relative, "status": "parsed"})
        symbols.extend(visitor.symbols)
        imports.extend(visitor.imports)
        raw_calls.extend(visitor.calls)
        file_results.append({"path": relative, "status": "parsed", "bytes": len(content)})

    module_names = {item["name"] for item in modules if item["status"] == "parsed"}
    symbols_by_module_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    symbols_by_module_qualified: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for symbol in symbols:
        symbols_by_module_name.setdefault((symbol["module"], symbol["name"]), []).append(symbol)
        symbols_by_module_qualified.setdefault(
            (symbol["module"], symbol["qualified_name"]), []
        ).append(symbol)

    imports_by_file: dict[str, list[dict[str, Any]]] = {}
    for record in imports:
        if record["kind"] == "module":
            record["resolution"] = "resolved" if record["target_module"] in module_names else "unresolved"
        elif record["kind"] == "symbol":
            candidates = symbols_by_module_name.get(
                (record["target_module"], record["target_symbol"]), []
            )
            submodule = ".".join((record["target_module"], record["target_symbol"])).strip(".")
            record["resolution"] = (
                "resolved" if candidates or submodule in module_names else "unresolved"
            )
        else:
            record["resolution"] = "unresolved"
        imports_by_file.setdefault(record["path"], []).append(record)

    call_edges: list[dict[str, Any]] = []
    for call in raw_calls:
        parts = call.pop("parts")
        candidates: list[dict[str, Any]] = []
        resolution = "unresolved"
        if parts:
            bindings = [
                item for item in imports_by_file.get(call["path"], [])
                if item["local_name"] == parts[0] and item["line"] <= call["line"]
            ]
            binding = bindings[-1] if bindings else None
            if binding and binding["kind"] == "symbol" and len(parts) == 1:
                candidates = symbols_by_module_name.get(
                    (binding["target_module"], binding["target_symbol"]), []
                )
            elif binding and binding["kind"] == "module":
                target_module = ".".join([binding["target_module"], *parts[1:]]).strip(".")
                if len(parts) > 1 and target_module in module_names:
                    resolution = "resolved_module_reference"
                elif len(parts) > 1:
                    candidates = symbols_by_module_name.get(
                        (binding["target_module"], parts[-1]), []
                    )
            elif len(parts) == 1:
                candidates = symbols_by_module_name.get((call["module"], parts[0]), [])
            elif parts[0] in {"self", "cls"}:
                class_scope = next(
                    (item["name"] for item in reversed([
                        {"kind": "class" if s["kind"] == "class" else "scope", "name": s["name"]}
                        for s in symbols
                        if s["path"] == call["path"] and s["line"] <= call["line"] <= s["end_line"]
                    ]) if item["kind"] == "class"),
                    None,
                )
                if class_scope:
                    candidates = symbols_by_module_qualified.get(
                        (call["module"], f"{class_scope}.{parts[-1]}"), []
                    )
        if candidates:
            resolution = "resolved" if len(candidates) == 1 else "ambiguous"
        call_edges.append({
            **call,
            "resolution": resolution,
            "candidate_symbol_ids": sorted(item["id"] for item in candidates),
            "execution": "not_executed",
        })

    modules.sort(key=lambda item: (item["name"], item["path"]))
    symbols.sort(key=lambda item: (item["path"], item["line"], item["qualified_name"], item["id"]))
    imports.sort(key=lambda item: (item["path"], item["line"], item["local_name"]))
    call_edges.sort(key=lambda item: (item["path"], item["line"], item["expression"]))
    file_results.sort(key=lambda item: item["path"])
    partial = bool(
        omitted_files or skipped_for_total
        or any(item["status"] != "parsed" for item in file_results)
    )
    repository_record = {"name": root.name}
    if repository_id and revision:
        repository_record.update({"id": repository_id, "revision": revision})
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": repository_record,
        "language": "python",
        "execution": "not_executed",
        "modules": modules,
        "symbols": symbols,
        "imports": imports,
        "call_edges": call_edges,
        "files": file_results,
        "coverage": {
            "status": "partial" if partial else "complete",
            "files_discovered_within_limit": len(paths),
            "files_omitted_by_file_limit": omitted_files,
            "files_skipped_by_total_size_limit": skipped_for_total,
            "bytes_read": total_bytes,
            "max_files": max_files,
            "max_file_bytes": max_file_bytes,
            "max_total_bytes": max_total_bytes,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Build a deterministic, read-only Python repository index.')
    parser.add_argument('repository_root', type=Path)
    parser.add_argument('--max-files', type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument('--max-file-bytes', type=int, default=DEFAULT_MAX_FILE_BYTES)
    parser.add_argument('--max-total-bytes', type=int, default=DEFAULT_MAX_TOTAL_BYTES)
    parser.add_argument('--repository-id')
    parser.add_argument('--revision')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    try:
        result = index_repository(
            args.repository_root, max_files=args.max_files,
            max_file_bytes=args.max_file_bytes, max_total_bytes=args.max_total_bytes,
            repository_id=args.repository_id, revision=args.revision,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    rendered = json.dumps(result, indent=2, sort_keys=True) + '\n'
    if args.output:
        args.output.write_text(rendered, encoding='utf-8')
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())