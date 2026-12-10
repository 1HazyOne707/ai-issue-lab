"""Read-only Python configuration, type, and interface contract inventory.

Parses source and supported text configuration formats only. It never imports
application modules or executes configuration code. Contract mismatches are
static candidates, not confirmed defects.
"""
from __future__ import annotations

import argparse
import ast
import configparser
import hashlib
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
CONFIG_SUFFIXES = {".json", ".toml", ".ini", ".cfg", ".env", ".yaml", ".yml"}
MAX_CONFIG_BYTES = 1_000_000


def _stable_id(kind: str, path: str, line: int, name: str) -> str:
    raw = f"{kind}\0{path}\0{line}\0{name}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _dotted(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return type(node).__name__


def _fingerprint(value: Any) -> str:
    try:
        rendered = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        rendered = repr(value)
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def _flatten(value: Any, prefix: tuple[str, ...] = ()):
    if isinstance(value, dict):
        for key in sorted(value, key=lambda item: str(item)):
            yield from _flatten(value[key], prefix + (str(key),))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _flatten(item, prefix + (str(index),))
    else:
        yield ".".join(prefix), value


def _line_for_key(lines: list[str], key: str, start: int = 1) -> int:
    pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])")
    for number in range(max(start, 1), len(lines) + 1):
        if pattern.search(lines[number - 1]):
            return number
    return start


def _config_files(root: Path, max_bytes: int) -> tuple[list[dict[str, Any]], dict[tuple[str, str], dict[str, Any]], list[dict[str, Any]]]:
    inventory: list[dict[str, Any]] = []
    definitions: dict[tuple[str, str], dict[str, Any]] = {}
    errors: list[dict[str, Any]] = []
    paths: list[Path] = []
    for current, directories, filenames in os.walk(root, topdown=True, followlinks=False):
        directories[:] = sorted(
            name for name in directories
            if name not in {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", "dist", "build"}
            and not (Path(current) / name).is_symlink()
        )
        for filename in sorted(filenames):
            paths.append(Path(current) / filename)
    for path in sorted(paths):
        if not path.is_file() or path.is_symlink():
            continue
        suffix = ".env" if path.name == ".env" or path.name.startswith(".env.") else path.suffix.lower()
        if suffix not in CONFIG_SUFFIXES:
            continue
        relative = path.relative_to(root).as_posix()
        try:
            size = path.stat().st_size
            if size > max_bytes:
                inventory.append({"path": relative, "format": suffix[1:], "status": "skipped_size_limit", "size_bytes": size})
                errors.append({"path": relative, "reason": "size_limit"})
                continue
            text = path.read_text(encoding="utf-8")
            lines = text.splitlines()
            parsed: list[tuple[str, Any, int]] = []
            status = "parsed"
            if suffix == ".json":
                data = json.loads(text)
                for key, value in _flatten(data):
                    parsed.append((key, value, _line_for_key(lines, key.split(".")[-1])))
            elif suffix == ".toml":
                data = tomllib.loads(text)
                for key, value in _flatten(data):
                    parsed.append((key, value, _line_for_key(lines, key.split(".")[-1])))
            elif suffix in {".ini", ".cfg"}:
                parser = configparser.ConfigParser()
                parser.read_string(text)
                for section in parser.sections():
                    for key, value in sorted(parser.items(section)):
                        parsed.append((f"{section}.{key}", value, _line_for_key(lines, key)))
            elif suffix == ".env":
                for number, line in enumerate(lines, 1):
                    match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
                    if match:
                        parsed.append((match.group(1), None, number))
            if suffix in {".yaml", ".yml"}:
                status = "unsupported_format"
                errors.append({"path": relative, "reason": "yaml_parser_not_enabled"})
            for key, value, line in parsed:
                record = {
                    "id": _stable_id("config_definition", relative, line, key),
                    "source": "config_file", "path": relative, "key": key,
                    "line": line, "value_type": "redacted" if suffix == ".env" else type(value).__name__,
                    "value_fingerprint": None if suffix == ".env" else _fingerprint(value),
                    "value_exposed": False,
                }
                definitions[(relative, key)] = record
            inventory.append({"path": relative, "format": suffix[1:], "status": status, "size_bytes": size, "definition_count": len(parsed)})
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError, configparser.Error) as exc:
            inventory.append({"path": relative, "format": suffix[1:], "status": "parse_error", "size_bytes": path.stat().st_size})
            errors.append({"path": relative, "reason": type(exc).__name__})
    return inventory, definitions, errors


class _SourceContracts(ast.NodeVisitor):
    def __init__(self, path: str, source: str, symbol_ids: dict[tuple[str, int, str], str],
                 file_definitions: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.path = path
        self.source = source
        self.symbol_ids = symbol_ids
        self.file_definitions = file_definitions
        self.functions: list[dict[str, Any]] = []
        self.classes: list[dict[str, Any]] = []
        self.python_definitions: dict[tuple[str, str], dict[str, Any]] = {}
        self.config_reads: list[dict[str, Any]] = []
        self.call_sites: list[dict[str, Any]] = []
        self.scope: list[str] = []
        self.os_aliases = {"os"}
        self.getenv_aliases = {"getenv"}
        self.environ_aliases = {"environ"}
        self.config_variables: dict[str, str] = {}
        self.python_config_variables: dict[str, str] = {}
        self.configparser_variables: set[str] = set()

    def _location(self, node: ast.AST) -> dict[str, Any]:
        return {
            "path": self.path,
            "line": int(getattr(node, "lineno", 1)),
            "column": int(getattr(node, "col_offset", 0)),
            "end_line": int(getattr(node, "end_lineno", getattr(node, "lineno", 1)) or 1),
        }

    def _record_python_dict(self, name: str, value: ast.AST) -> None:
        try:
            literal = ast.literal_eval(value)
        except (ValueError, TypeError, SyntaxError):
            return
        for key, item in _flatten(literal):
            record = {
                "id": _stable_id("python_config_definition", self.path, value.lineno, f"{name}.{key}"),
                "source": "python_literal", "path": self.path,
                "key": f"{name}.{key}", "line": value.lineno,
                "value_type": type(item).__name__, "value_fingerprint": _fingerprint(item),
                "value_exposed": False,
            }
            self.python_definitions[(name, key)] = record
        self.python_config_variables[name] = name

    def _loader_path(self, value: ast.AST) -> str | None:
        if not isinstance(value, ast.Call):
            return None
        name = _dotted(value.func)
        if name not in {"json.load", "tomllib.load", "yaml.safe_load", "safe_load"}:
            return None
        if not value.args or not isinstance(value.args[0], ast.Call):
            return None
        opener = value.args[0]
        if _dotted(opener.func) != "open" or not opener.args:
            return None
        if isinstance(opener.args[0], ast.Constant) and isinstance(opener.args[0].value, str):
            return opener.args[0].value
        return None

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "os":
                self.os_aliases.add(alias.asname or "os")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "os":
            for alias in node.names:
                if alias.name == "getenv":
                    self.getenv_aliases.add(alias.asname or alias.name)
                if alias.name == "environ":
                    self.environ_aliases.add(alias.asname or alias.name)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qualified = ".".join(self.scope + [node.name])
        bases = [_dotted(base) for base in node.bases]
        decorators = [_dotted(item) for item in node.decorator_list]
        methods = [
            item.name for item in node.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        abstract_methods = [
            item.name for item in node.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(_dotted(decorator).endswith("abstractmethod") for decorator in item.decorator_list)
        ]
        fields = [
            {"name": item.target.id, "annotation": _dotted(item.annotation), "line": item.lineno}
            for item in node.body
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
        ]
        is_protocol = any(base.split(".")[-1] == "Protocol" for base in bases)
        is_typeddict = any(base.split(".")[-1] == "TypedDict" for base in bases)
        is_dataclass = any(decorator.split(".")[-1] == "dataclass" for decorator in decorators)
        is_abstract = bool(abstract_methods) or any(base.split(".")[-1] == "ABC" for base in bases)
        is_schema = is_typeddict or any(base.split(".")[-1] in {"BaseModel", "Schema"} for base in bases)
        record = {
            "id": _stable_id("class_contract", self.path, node.lineno, qualified),
            "symbol_id": self.symbol_ids.get((self.path, node.lineno, node.name)),
            "name": node.name, "qualified_name": qualified,
            "path": self.path, "line": node.lineno, "end_line": node.end_lineno,
            "bases": bases, "decorators": decorators, "methods": methods,
            "abstract_methods": abstract_methods, "fields": fields,
            "is_public": not node.name.startswith("_"),
            "kind": "protocol" if is_protocol else "typed_dict" if is_typeddict else "dataclass" if is_dataclass else "abstract_class" if is_abstract else "schema" if is_schema else "class",
        }
        self.classes.append(record)
        self.scope.append(node.name)
        for child in node.body:
            self.visit(child)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._function(node)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qualified = ".".join(self.scope + [node.name])
        positional = list(node.args.posonlyargs) + list(node.args.args)
        defaults_start = len(positional) - len(node.args.defaults)
        parameters = []
        for index, argument in enumerate(positional):
            parameters.append({
                "name": argument.arg, "kind": "positional_only" if argument in node.args.posonlyargs else "positional_or_keyword",
                "annotation": _dotted(argument.annotation),
                "required": index < defaults_start,
            })
        if node.args.vararg:
            parameters.append({"name": node.args.vararg.arg, "kind": "var_positional", "annotation": _dotted(node.args.vararg.annotation), "required": False})
        for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
            parameters.append({
                "name": argument.arg, "kind": "keyword_only",
                "annotation": _dotted(argument.annotation), "required": default is None,
            })
        if node.args.kwarg:
            parameters.append({"name": node.args.kwarg.arg, "kind": "var_keyword", "annotation": _dotted(node.args.kwarg.annotation), "required": False})
        symbol_id = self.symbol_ids.get((self.path, node.lineno, node.name))
        record = {
            "id": _stable_id("function_contract", self.path, node.lineno, qualified),
            "symbol_id": symbol_id, "name": node.name, "qualified_name": qualified,
            "path": self.path, "line": node.lineno, "end_line": node.end_lineno,
            "parameters": parameters, "return_annotation": _dotted(node.returns),
            "is_async": isinstance(node, ast.AsyncFunctionDef),
            "is_public": not node.name.startswith("_"),
            "is_abstract": any(_dotted(item).endswith("abstractmethod") for item in node.decorator_list),
        }
        self.functions.append(record)
        self.scope.append(node.name)
        for child in node.body:
            self.visit(child)
        self.scope.pop()

    def visit_Assign(self, node: ast.Assign) -> None:
        config_path = self._loader_path(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                if isinstance(node.value, ast.Dict):
                    self._record_python_dict(target.id, node.value)
                if config_path:
                    self.config_variables[target.id] = config_path
                if isinstance(node.value, ast.Call) and _dotted(node.value.func).endswith("ConfigParser"):
                    self.configparser_variables.add(target.id)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = _dotted(node.func)
        consumer = ".".join(self.scope) or "<module>"
        if func in self.getenv_aliases or func.endswith(".getenv") and func.split(".")[0] in self.os_aliases:
            key = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) else None
            self._config_read("environment", key, node, consumer, dynamic=key is None)
        elif (func.endswith(".environ.get") and func.split(".")[0] in self.os_aliases) or any(func == f"{alias}.get" for alias in self.environ_aliases):
            key = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) else None
            self._config_read("environment", key, node, consumer, dynamic=key is None)
        elif func.endswith(".read") and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id in self.configparser_variables:
            key = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) else None
            if key:
                self.config_variables[node.func.value.id] = key
        elif func.endswith(".get") and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id in self.configparser_variables:
            section = node.args[0].value if len(node.args) > 0 and isinstance(node.args[0], ast.Constant) else None
            key = node.args[1].value if len(node.args) > 1 and isinstance(node.args[1], ast.Constant) else None
            self._config_read("configparser", f"{section}.{key}" if section and key else None, node, consumer, dynamic=not (section and key), variable=node.func.value.id)
        self.call_sites.append({
            "path": self.path, "line": node.lineno, "expression": func,
            "positional_count": len(node.args),
            "keyword_names": [item.arg for item in node.keywords],
            "has_star_args": any(isinstance(item, ast.Starred) for item in node.args) or any(item.arg is None for item in node.keywords),
            "source_location": self._location(node),
        })
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if self._is_environ(node.value):
            key = node.slice.value if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str) else None
            self._config_read("environment", key, node, ".".join(self.scope) or "<module>", dynamic=key is None)
        else:
            variable, key_path, dynamic = self._subscript_path(node)
            if variable and variable in self.config_variables:
                file_path = self.config_variables[variable]
                self._config_read("config_file", key_path, node, ".".join(self.scope) or "<module>", dynamic=dynamic, variable=variable, file_path=file_path)
            elif variable and variable in self.python_config_variables:
                self._config_read("python_literal", key_path, node, ".".join(self.scope) or "<module>", dynamic=dynamic, variable=variable)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        variable, key_path = self._attribute_path(node)
        if variable and variable in self.config_variables:
            self._config_read("config_file", key_path, node, ".".join(self.scope) or "<module>", dynamic=False, variable=variable, file_path=self.config_variables[variable])
        elif variable and variable in self.python_config_variables:
            self._config_read("python_literal", key_path, node, ".".join(self.scope) or "<module>", dynamic=False, variable=variable)
        self.generic_visit(node)

    def _is_environ(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.environ_aliases
        return isinstance(node, ast.Attribute) and node.attr == "environ" and isinstance(node.value, ast.Name) and node.value.id in self.os_aliases

    def _subscript_path(self, node: ast.AST) -> tuple[str | None, str | None, bool]:
        parts: list[str] = []
        dynamic = False
        current = node
        while isinstance(current, ast.Subscript):
            if isinstance(current.slice, ast.Constant) and isinstance(current.slice.value, (str, int)):
                parts.append(str(current.slice.value))
            else:
                dynamic = True
            current = current.value
        if isinstance(current, ast.Name):
            return current.id, None if dynamic else ".".join(reversed(parts)), dynamic
        return None, None, True

    def _attribute_path(self, node: ast.AST) -> tuple[str | None, str | None]:
        parts: list[str] = []
        current = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            return current.id, ".".join(reversed(parts))
        return None, None

    def _config_read(self, source: str, key: str | None, node: ast.AST,
                     consumer: str, *, dynamic: bool, variable: str | None = None,
                     file_path: str | None = None) -> None:
        location = self._location(node)
        self.config_reads.append({
            "id": _stable_id("config_read", self.path, location["line"], f"{source}:{key or 'dynamic'}:{location['column']}"),
            "source": source, "key": key, "dynamic": dynamic,
            "variable": variable, "file_path": file_path,
            "consumer": consumer, "source_location": location,
        })


def _interface_implementations(classes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    results = []
    for interface in classes:
        if interface["kind"] not in {"protocol", "abstract_class"}:
            continue
        required = sorted(set(interface["methods"] if interface["kind"] == "protocol" else interface["abstract_methods"]))
        if not required:
            continue
        for implementation in classes:
            if implementation["id"] == interface["id"] or implementation["kind"] == "protocol":
                continue
            bases = {base.split(".")[-1] for base in implementation["bases"]}
            inherited = interface["name"] in bases
            available = set(implementation["methods"])
            if interface["kind"] == "protocol":
                structural = set(required).issubset(available)
                if structural:
                    results.append({
                        "interface_id": interface["id"], "implementation_id": implementation["id"],
                        "relationship": "structural_protocol_candidate",
                        "matched_methods": required, "missing_methods": [],
                        "certainty": "candidate",
                    })
            elif inherited:
                missing = sorted(set(required) - available)
                results.append({
                    "interface_id": interface["id"], "implementation_id": implementation["id"],
                    "relationship": "abstract_subclass_candidate",
                    "matched_methods": sorted(set(required) & available),
                    "missing_methods": missing, "certainty": "candidate",
                })
    return sorted(results, key=lambda item: (item["interface_id"], item["implementation_id"]))


def _compare_call_contracts(call_sites: list[dict[str, Any]], call_edges: list[dict[str, Any]],
                            functions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_symbol = {item["symbol_id"]: item for item in functions if item.get("symbol_id")}
    edge_by_site: dict[tuple[str, int, str], dict[str, Any]] = {}
    for edge in call_edges:
        edge_by_site[(edge["path"], edge["line"], edge["expression"])] = edge
    results = []
    for call in sorted(call_sites, key=lambda item: (item["path"], item["line"], item["expression"])):
        edge = edge_by_site.get((call["path"], call["line"], call["expression"]))
        if not edge or edge.get("resolution") not in {"resolved", "ambiguous"}:
            results.append({
                "call": call, "resolution": edge.get("resolution", "unresolved") if edge else "unresolved",
                "certainty": "unknown", "candidates": [],
            })
            continue
        candidates = []
        for symbol_id in edge.get("candidate_symbol_ids", []):
            function = by_symbol.get(symbol_id)
            if not function:
                continue
            params = function["parameters"]
            positional = [p for p in params if p["kind"] in {"positional_only", "positional_or_keyword"}]
            varargs = any(p["kind"] == "var_positional" for p in params)
            kwargs = any(p["kind"] == "var_keyword" for p in params)
            keyword_only = [p for p in params if p["kind"] == "keyword_only"]
            supplied_keywords = {name for name in call["keyword_names"] if name}
            mismatches = []
            if call["has_star_args"]:
                status = "unknown_star_arguments"
            else:
                if call["positional_count"] > len(positional) and not varargs:
                    mismatches.append("too_many_positional_arguments")
                positional_supplied = min(call["positional_count"], len(positional))
                for parameter in positional[:positional_supplied]:
                    supplied_keywords.discard(parameter["name"])
                for parameter in positional:
                    keyword_fills = parameter["kind"] != "positional_only" and parameter["name"] in supplied_keywords
                    if parameter["required"] and parameter not in positional[:positional_supplied] and not keyword_fills:
                        mismatches.append(f"missing_required_argument:{parameter['name']}")
                for parameter in keyword_only:
                    if parameter["required"] and parameter["name"] not in supplied_keywords:
                        mismatches.append(f"missing_required_keyword:{parameter['name']}")
                accepted = {p["name"] for p in params if p["kind"] != "positional_only"}
                if not kwargs:
                    for keyword in call["keyword_names"]:
                        if keyword and keyword not in accepted:
                            mismatches.append(f"unexpected_keyword:{keyword}")
                status = "candidate_mismatch" if mismatches else "no_static_mismatch_found"
            candidates.append({
                "symbol_id": symbol_id, "qualified_name": function["qualified_name"],
                "path": function["path"], "line": function["line"],
                "status": status, "mismatches": sorted(set(mismatches)),
                "certainty": "candidate",
            })
        results.append({
            "call": call, "resolution": edge["resolution"],
            "certainty": "candidate", "candidates": candidates,
        })
    return results


def analyze_contracts(
    index_data: dict[str, Any],
    repository_root: str | Path,
    *,
    repository_id: str,
    revision: str,
    max_config_bytes: int = MAX_CONFIG_BYTES,
) -> dict[str, Any]:
    if index_data.get("schema_version") not in {"1.0", "1.1", "1.2"}:
        raise ValueError("unsupported repository-index schema_version")
    if not repository_id.strip() or not revision.strip():
        raise ValueError("repository_id and revision are required")
    root = Path(repository_root).resolve(strict=True)
    inventory, file_definitions, config_errors = _config_files(root, max_config_bytes)

    symbol_ids = {
        (item["path"], item["line"], item["name"]): item["id"]
        for item in index_data.get("symbols", [])
    }
    source_contracts: list[_SourceContracts] = []
    source_errors = []
    for file_record in index_data.get("files", []):
        if file_record.get("status") != "parsed":
            continue
        relative = file_record["path"]
        path = (root / relative).resolve(strict=False)
        try:
            path.relative_to(root)
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=relative)
        except (ValueError, OSError, UnicodeDecodeError, SyntaxError) as exc:
            source_errors.append({"path": relative, "reason": type(exc).__name__})
            continue
        visitor = _SourceContracts(relative, source, symbol_ids, file_definitions)
        visitor.visit(tree)
        source_contracts.append(visitor)

    functions = [item for visitor in source_contracts for item in visitor.functions]
    classes = [item for visitor in source_contracts for item in visitor.classes]
    python_definitions = [item for visitor in source_contracts for item in visitor.python_definitions.values()]
    reads = [item for visitor in source_contracts for item in visitor.config_reads]
    call_sites = [item for visitor in source_contracts for item in visitor.call_sites]

    traces = []
    for read in reads:
        if read["dynamic"] or read["key"] is None:
            traces.append({
                "read_id": read["id"], "definition_ids": [],
                "status": "unresolved_dynamic_key", "certainty": "unknown",
            })
            continue
        matches = []
        if read["source"] == "config_file" and read.get("file_path"):
            normalized = Path(read["file_path"])
            config_path = normalized.as_posix()
            record = file_definitions.get((config_path, read["key"]))
            if record:
                matches.append(record)
        elif read["source"] == "python_literal" and read.get("variable"):
            record = next((item for item in python_definitions if item["key"] == f"{read['variable']}.{read['key']}"), None)
            if record:
                matches.append(record)
        elif read["source"] == "environment":
            matches.extend(
                record for (path, key), record in file_definitions.items()
                if (Path(path).name == ".env" or Path(path).name.startswith(".env.")) and key == read["key"]
            )
        elif read["source"] == "configparser" and read.get("variable"):
            config_path = next((visitor.config_variables.get(read["variable"]) for visitor in source_contracts if read["variable"] in visitor.config_variables), None)
            if config_path:
                matches.extend(record for (path, key), record in file_definitions.items() if path == config_path and key == read["key"])
        traces.append({
            "read_id": read["id"], "definition_ids": sorted(item["id"] for item in matches),
            "status": "matched" if matches else "unresolved_source_or_key",
            "certainty": "candidate" if matches else "unknown",
        })

    call_edges = index_data.get("call_edges", [])
    contract_comparisons = _compare_call_contracts(call_sites, call_edges, functions)
    interfaces = _interface_implementations(classes)
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": {"id": repository_id, "name": index_data.get("repository", {}).get("name"), "revision": revision},
        "source_index_schema_version": index_data["schema_version"],
        "analysis": "static_configuration_type_interface_contracts",
        "execution": "not_executed",
        "configuration": {
            "supported_formats": ["json", "toml", "ini", "cfg", "env", "python_literal_dict"],
            "inventory": inventory,
            "definitions": sorted(
                list(file_definitions.values()) + python_definitions,
                key=lambda item: (item["path"], item["line"], item["key"], item["id"]),
            ),
            "reads": sorted(reads, key=lambda item: (item["source_location"]["path"], item["source_location"]["line"], item["id"])),
            "traces": sorted(traces, key=lambda item: item["read_id"]),
        },
        "types_and_interfaces": {
            "functions": sorted(functions, key=lambda item: (item["path"], item["line"], item["qualified_name"])),
            "classes": sorted(classes, key=lambda item: (item["path"], item["line"], item["qualified_name"])),
            "implementation_candidates": interfaces,
            "call_contracts": contract_comparisons,
        },
        "coverage": {
            "status": "partial" if config_errors or source_errors or index_data.get("coverage", {}).get("status") != "complete"
                or any(read["dynamic"] for read in reads)
                or any(trace["status"] != "matched" for trace in traces)
                or any(item["certainty"] == "unknown" for item in contract_comparisons) else "complete",
            "config_errors": sorted(config_errors, key=lambda item: item["path"]),
            "source_errors": sorted(source_errors, key=lambda item: item["path"]),
            "dynamic_configuration_reads_remain_unresolved": True,
            "contract_mismatches_are_candidates_not_defects": True,
            "config_values_exposed": False,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inventory Python configuration and declared interface contracts.")
    parser.add_argument("index", type=Path, help="repository-index JSON file")
    parser.add_argument("repository_root", type=Path)
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--max-config-bytes", type=int, default=MAX_CONFIG_BYTES)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    index_data = json.loads(args.index.read_text(encoding="utf-8"))
    result = analyze_contracts(
        index_data, args.repository_root, repository_id=args.repository_id,
        revision=args.revision, max_config_bytes=args.max_config_bytes,
    )
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
