"""Deterministic module/package dependency graph built from repository-index records.

This module consumes serialized output from scripts.repository_index. It never
imports or executes repository code. Static import relationships remain
explicitly qualified by their resolution and coverage status.
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
SUPPORTED_INDEX_SCHEMAS = {"1.0", "1.1", "1.2"}


def _stable_id(kind: str, name: str, path: str) -> str:
    raw = f"{kind}\0{name}\0{path}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _ancestors(path: str) -> list[str]:
    parts = path.split("/")[:-1]
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]


def _closure(start: str, adjacency: dict[str, set[str]]) -> list[str]:
    seen: set[str] = set()
    pending = list(sorted(adjacency.get(start, set()), reverse=True))
    while pending:
        current = pending.pop()
        if current == start or current in seen:
            continue
        seen.add(current)
        pending.extend(sorted(adjacency.get(current, set()), reverse=True))
    return sorted(seen)


def _strongly_connected_components(nodes: list[str], adjacency: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for target in sorted(adjacency.get(node, set())):
            if target not in indices:
                visit(target)
                lowlinks[node] = min(lowlinks[node], lowlinks[target])
            elif target in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[target])
        if lowlinks[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            components.append(sorted(component))

    for node in sorted(nodes):
        if node not in indices:
            visit(node)
    return sorted(components, key=lambda component: component[0])


def build_module_graph(
    index_data: dict[str, Any],
    *,
    repository_id: str,
    revision: str,
    known_third_party: set[str] | None = None,
) -> dict[str, Any]:
    """Build a versioned graph from a repository-index JSON object."""
    if index_data.get("schema_version") not in SUPPORTED_INDEX_SCHEMAS:
        raise ValueError("unsupported repository-index schema_version")
    if not repository_id.strip() or not revision.strip():
        raise ValueError("repository_id and revision are required")
    if not isinstance(index_data.get("modules"), list) or not isinstance(index_data.get("imports"), list):
        raise ValueError("index must contain modules and imports arrays")

    third_party = {name.split(".")[0] for name in (known_third_party or set())}
    module_records = index_data["modules"]
    nodes: list[dict[str, Any]] = []
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_path: dict[str, dict[str, Any]] = {}
    parsed_paths = {item["path"] for item in module_records if item.get("status") == "parsed"}

    for record in sorted(module_records, key=lambda item: (item.get("name", ""), item.get("path", ""))):
        name, path = record["name"], record["path"]
        is_package = path.endswith("/__init__.py") or path == "__init__.py"
        kind = "package" if is_package else "module"
        node = {
            "id": _stable_id(kind, name, path),
            "name": name,
            "kind": kind,
            "path": path,
            "status": record.get("status", "unknown"),
        }
        nodes.append(node)
        by_name[name].append(node)
        by_path[path] = node

    # Directories without __init__.py that contain indexed descendants are
    # namespace-package candidates. They are graph nodes, not executable modules.
    regular_package_paths = {
        node["path"].rsplit("/", 1)[0] if "/" in node["path"] else ""
        for node in nodes if node["kind"] == "package"
    }
    namespace_paths: set[str] = set()
    for path in sorted(parsed_paths):
        for directory in _ancestors(path):
            if directory not in regular_package_paths:
                namespace_paths.add(directory)
    for directory in sorted(namespace_paths):
        name = directory.replace("/", ".")
        node = {
            "id": _stable_id("namespace_package", name, directory),
            "name": name,
            "kind": "namespace_package",
            "path": directory,
            "status": "inferred_from_indexed_paths",
        }
        nodes.append(node)
        by_name[name].append(node)

    nodes.sort(key=lambda item: (item["name"], item["kind"], item["path"], item["id"]))
    by_name = defaultdict(list)
    for node in nodes:
        by_name[node["name"]].append(node)

    edges: list[dict[str, Any]] = []
    unresolved_count = 0
    unresolved_symbols = 0
    ambiguous_count = 0
    unsupported_count = 0
    reexports: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for imported in index_data["imports"]:
        package_source = by_path.get(imported.get("path", ""))
        if (
            package_source and package_source["kind"] == "package"
            and imported.get("kind") == "symbol"
            and imported.get("resolution") == "resolved"
            and imported.get("target_symbol")
        ):
            reexports[(package_source["name"], imported.get("local_name", ""))].append(
                (imported.get("target_module", ""), imported["target_symbol"])
            )

    for record in sorted(index_data["imports"], key=lambda item: (
        item.get("path", ""), item.get("line", 0), item.get("local_name", "")
    )):
        source = by_path.get(record.get("path", ""))
        if source is None:
            unresolved_count += 1
            edges.append({
                "id": _stable_id("unresolved_edge", record.get("path", ""), str(record.get("line", 0))),
                "source": None,
                "source_module": record.get("module"),
                "target": None,
                "target_name": record.get("target_module", ""),
                "kind": "import",
                "resolution": "unresolved_source_module",
                "source_location": {"path": record.get("path"), "line": record.get("line")},
                "imported_name": record.get("imported_name"),
                "target_symbol": record.get("target_symbol"),
            })
            continue

        raw_target = record.get("target_module") or ""
        target_symbol = record.get("target_symbol")
        imported_name = record.get("imported_name")
        target_name = raw_target
        edge_kind = "import_module" if record.get("kind") == "module" else (
            "import_star" if record.get("kind") == "star" else "import_symbol"
        )
        reexport_resolved = False
        reexport_ambiguous = False
        if record.get("kind") == "symbol" and target_symbol:
            exported = reexports.get((raw_target, record.get("local_name", "")), [])
            if len(exported) == 1:
                target_name, target_symbol = exported[0]
                edge_kind = "import_reexport"
                reexport_resolved = True
            elif len(exported) > 1:
                reexport_ambiguous = True

        # Python's "import a.b" depends on a.b even though the local binding
        # without "as" is named "a". Older index records lack imported_name.
        if record.get("kind") == "module" and imported_name:
            target_name = imported_name
        elif record.get("kind") == "symbol" and target_symbol:
            submodule_name = ".".join(part for part in (raw_target, target_symbol) if part)
            if submodule_name in by_name:
                target_name = submodule_name
                edge_kind = "import_submodule"
        candidates = by_name.get(target_name, [])
        resolution = "unresolved"
        target_id = None
        classification = "unresolved"
        symbol_resolution = None

        if reexport_ambiguous:
            resolution = "ambiguous"
            classification = "repository_local_ambiguous"
        elif len(candidates) == 1:
            target_id = candidates[0]["id"]
            if candidates[0].get("status") in ("parsed", "inferred_from_indexed_paths"):
                resolution = "resolved"
                classification = "repository_local"
                if record.get("kind") == "symbol":
                    symbol_resolution = (
                        "resolved" if reexport_resolved
                        or record.get("resolution") == "resolved"
                        or target_name != raw_target else "unresolved"
                    )
                    if symbol_resolution == "unresolved":
                        unresolved_symbols += 1
            else:
                resolution = "unresolved"
                classification = "repository_local_unavailable"
        elif len(candidates) > 1:
            resolution = "ambiguous"
            classification = "repository_local_ambiguous"
        else:
            root_name = target_name.split(".")[0] if target_name else ""
            if root_name in third_party:
                resolution, classification = "external", "third_party"
            elif root_name in sys.stdlib_module_names:
                resolution, classification = "external", "standard_library"
            elif record.get("kind") == "star" and raw_target in by_name:
                # Star export expansion is intentionally not inferred.
                candidates = by_name[raw_target]
                if len(candidates) == 1:
                    target_id = candidates[0]["id"]
                    resolution, classification = "resolved", "repository_local"
                else:
                    resolution, classification = "ambiguous", "repository_local_ambiguous"
            else:
                resolution, classification = "unresolved", "external_or_missing_unknown"

        if record.get("kind") == "star":
            unsupported_count += 1
        if resolution == "unresolved":
            unresolved_count += 1
        if resolution == "ambiguous":
            ambiguous_count += 1

        edges.append({
            "id": _stable_id("edge", source["id"], f'{record.get("line", 0)}:{target_name}:{edge_kind}'),
            "source": source["id"],
            "source_module": source["name"],
            "target": target_id,
            "target_name": target_name,
            "kind": edge_kind,
            "resolution": resolution,
            "classification": classification,
            "source_location": {"path": record.get("path"), "line": record.get("line")},
            "local_name": record.get("local_name"),
            "imported_name": imported_name,
            "target_symbol": target_symbol,
            "index_resolution": record.get("resolution"),
            "symbol_resolution": symbol_resolution,
        })

    edges.sort(key=lambda item: (
        item.get("source_module") or "", item["source_location"].get("path") or "",
        item["source_location"].get("line") or 0, item["target_name"], item["kind"]
    ))

    adjacency: dict[str, set[str]] = {node["id"]: set() for node in nodes}
    reverse: dict[str, set[str]] = {node["id"]: set() for node in nodes}
    for edge in edges:
        if edge["resolution"] == "resolved" and edge["source"] and edge["target"]:
            adjacency[edge["source"]].add(edge["target"])
            reverse[edge["target"]].add(edge["source"])

    queries = []
    for node in nodes:
        queries.append({
            "node": node["id"],
            "direct_dependencies": sorted(adjacency[node["id"]]),
            "transitive_dependencies": _closure(node["id"], adjacency),
            "direct_dependents": sorted(reverse[node["id"]]),
            "transitive_dependents": _closure(node["id"], reverse),
        })

    components = _strongly_connected_components([node["id"] for node in nodes], adjacency)
    cycles = [
        component for component in components
        if len(component) > 1 or (
            len(component) == 1 and component[0] in adjacency.get(component[0], set())
        )
    ]
    source_coverage = index_data.get("coverage", {})
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": {
            "id": repository_id,
            "name": index_data.get("repository", {}).get("name"),
            "revision": revision,
        },
        "source_index_schema_version": index_data["schema_version"],
        "analysis": "static_import_graph",
        "execution": "not_executed",
        "nodes": nodes,
        "edges": edges,
        "dependency_queries": queries,
        "strongly_connected_components": components,
        "cycles": cycles,
        "coverage": {
            "status": "partial" if (
                source_coverage.get("status") != "complete"
                or unresolved_count or unresolved_symbols or ambiguous_count or unsupported_count
            ) else "complete",
            "source_index_status": source_coverage.get("status", "unknown"),
            "unresolved_edges": unresolved_count,
            "unresolved_symbols": unresolved_symbols,
            "ambiguous_edges": ambiguous_count,
            "unsupported_star_imports": unsupported_count,
            "external_classification": "third_party requires explicit known_third_party input; other non-stdlib imports remain unknown",
            "dynamic_imports_analyzed": False,
        },
    }


def compare_module_graphs(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare two graph snapshots and conservatively calculate candidate impact."""
    if before.get("schema_version") != SCHEMA_VERSION or after.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("both inputs must use the supported module-graph schema")
    if before.get("repository", {}).get("id") != after.get("repository", {}).get("id"):
        raise ValueError("graphs must describe the same repository")
    before_edges = {
        (edge.get("source_module"), edge.get("target_name"), edge.get("kind"), edge.get("resolution"))
        for edge in before.get("edges", [])
    }
    after_edges = {
        (edge.get("source_module"), edge.get("target_name"), edge.get("kind"), edge.get("resolution"))
        for edge in after.get("edges", [])
    }
    removed = sorted(before_edges - after_edges)
    added = sorted(after_edges - before_edges)
    changed_targets = {item[1] for item in removed + added if item[1]}
    changed_sources = {item[0] for item in removed + added if item[0]}
    impact: set[str] = set(changed_sources)

    for graph in (before, after):
        node_by_id = {node["id"]: node for node in graph.get("nodes", [])}
        reverse: dict[str, set[str]] = defaultdict(set)
        for edge in graph.get("edges", []):
            if edge.get("resolution") == "resolved" and edge.get("source") and edge.get("target"):
                reverse[edge["target"]].add(edge["source"])
        target_ids = {
            node["id"] for node in graph.get("nodes", [])
            if node.get("name") in (changed_targets | changed_sources)
        }
        pending = list(sorted(target_ids))
        seen = set(pending)
        while pending:
            current = pending.pop()
            for dependent in sorted(reverse.get(current, set())):
                if dependent not in seen:
                    seen.add(dependent)
                    pending.append(dependent)
        impact.update(node_by_id[item]["name"] for item in seen if item in node_by_id)

    return {
        "schema_version": SCHEMA_VERSION,
        "repository_id": before["repository"]["id"],
        "before_revision": before["repository"]["revision"],
        "after_revision": after["repository"]["revision"],
        "added_dependencies": [list(item) for item in added],
        "removed_dependencies": [list(item) for item in removed],
        "candidate_impact_modules": sorted(impact),
        "coverage": {
            "status": "partial" if (
                before.get("coverage", {}).get("status") != "complete"
                or after.get("coverage", {}).get("status") != "complete"
            ) else "complete",
            "impact_is_candidate_not_proof": True,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or compare deterministic Python module dependency graphs.")
    parser.add_argument("index", type=Path, help="repository-index JSON file")
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--third-party", action="append", default=[], help="known third-party import root; repeatable")
    parser.add_argument("--compare-to", type=Path, help="prior module-graph JSON file")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    index_data = json.loads(args.index.read_text(encoding="utf-8"))
    graph = build_module_graph(
        index_data, repository_id=args.repository_id, revision=args.revision,
        known_third_party=set(args.third_party),
    )
    result: dict[str, Any] = graph
    if args.compare_to:
        previous = json.loads(args.compare_to.read_text(encoding="utf-8"))
        result = compare_module_graphs(previous, graph)
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
