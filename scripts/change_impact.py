"""Deterministic revision-paired symbol and dependency change-impact analysis."""
from __future__ import annotations

import argparse
import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
SUPPORTED_INDEX_SCHEMAS = {"1.0", "1.1", "1.2"}


def _symbol_key(item: dict[str, Any]) -> tuple[str, str]:
    return item.get("kind", ""), item.get("qualified_name", item.get("name", ""))


def _location(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "path": item.get("path"), "line": item.get("line"),
        "end_line": item.get("end_line"),
    }


def _location_key(location: dict[str, Any]) -> tuple[str, int, int]:
    return (location.get("path") or "", location.get("line") or 0,
            location.get("end_line") or 0)


def _locations(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Keep every candidate location; do not select a winning identity.
    return sorted((_location(item) for item in items), key=_location_key)


def _location_keys(value: dict[str, Any] | list[dict[str, Any]] | None):
    if isinstance(value, list):
        return tuple(_location_key(location) for location in value)
    return (_location_key(value),) if value is not None else ()


def _compare_symbols(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], set[str], set[str], bool]:
    before_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    after_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in before:
        before_groups[_symbol_key(item)].append(item)
    for item in after:
        after_groups[_symbol_key(item)].append(item)

    changes: list[dict[str, Any]] = []
    changed_before: set[str] = set()
    changed_after: set[str] = set()
    missing_fingerprints = False
    unmatched_before: list[dict[str, Any]] = []
    unmatched_after: list[dict[str, Any]] = []

    for key in sorted(set(before_groups) | set(after_groups)):
        left = before_groups.get(key, [])
        right = after_groups.get(key, [])
        if len(left) > 1 or len(right) > 1:
            changes.append({
                "classification": "ambiguous_symbol_identity",
                "kind": key[0], "qualified_name": key[1],
                "before": _locations(left),
                "after": _locations(right),
                "certainty": "unknown",
            })
            changed_before.update(item["id"] for item in left)
            changed_after.update(item["id"] for item in right)
            continue
        if left and right:
            old, new = left[0], right[0]
            old_fingerprint = old.get("definition_fingerprint")
            new_fingerprint = new.get("definition_fingerprint")
            if not old_fingerprint or not new_fingerprint:
                missing_fingerprints = True
                changes.append({
                    "classification": "content_change_unknown",
                    "kind": key[0], "qualified_name": key[1],
                    "before": {**_location(old), "symbol_id": old["id"]},
                    "after": {**_location(new), "symbol_id": new["id"]},
                    "certainty": "unknown",
                })
                changed_before.add(old["id"])
                changed_after.add(new["id"])
                continue
            signature_changed = (
                old.get("signature_fingerprint") != new.get("signature_fingerprint")
                if old.get("signature_fingerprint") and new.get("signature_fingerprint")
                else None
            )
            location_changed = (old.get("path"), old.get("line")) != (new.get("path"), new.get("line"))
            if old_fingerprint != new_fingerprint:
                changes.append({
                    "classification": "changed_symbol",
                    "kind": key[0], "qualified_name": key[1],
                    "before": {**_location(old), "symbol_id": old["id"], "signature": old.get("signature")},
                    "after": {**_location(new), "symbol_id": new["id"], "signature": new.get("signature")},
                    "signature_changed": signature_changed,
                    "location_changed": location_changed,
                    "certainty": "source_fingerprint",
                })
                changed_before.add(old["id"])
                changed_after.add(new["id"])
            elif location_changed:
                changes.append({
                    "classification": "relocated_symbol",
                    "kind": key[0], "qualified_name": key[1],
                    "before": {**_location(old), "symbol_id": old["id"]},
                    "after": {**_location(new), "symbol_id": new["id"]},
                    "certainty": "matching_definition_fingerprint",
                })
                changed_before.add(old["id"])
                changed_after.add(new["id"])
        elif left:
            unmatched_before.extend(left)
        elif right:
            unmatched_after.extend(right)

    removed_by_fingerprint: dict[str, list[dict[str, Any]]] = defaultdict(list)
    added_by_fingerprint: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in unmatched_before:
        if item.get("definition_fingerprint"):
            removed_by_fingerprint[item["definition_fingerprint"]].append(item)
    for item in unmatched_after:
        if item.get("definition_fingerprint"):
            added_by_fingerprint[item["definition_fingerprint"]].append(item)

    paired_before: set[str] = set()
    paired_after: set[str] = set()
    for fingerprint in sorted(set(removed_by_fingerprint) & set(added_by_fingerprint)):
        olds, news = removed_by_fingerprint[fingerprint], added_by_fingerprint[fingerprint]
        if len(olds) == 1 and len(news) == 1:
            old, new = olds[0], news[0]
            renamed = old.get("qualified_name") != new.get("qualified_name")
            relocated = old.get("path") != new.get("path")
            classification = (
                "renamed_and_relocated_candidate" if renamed and relocated
                else "renamed_candidate" if renamed
                else "relocated_candidate"
            )
            changes.append({
                "classification": classification,
                "kind": old.get("kind"),
                "before_name": old.get("qualified_name"),
                "after_name": new.get("qualified_name"),
                "before": {**_location(old), "symbol_id": old["id"]},
                "after": {**_location(new), "symbol_id": new["id"]},
                "certainty": "unique_matching_definition_fingerprint",
            })
            paired_before.add(old["id"])
            paired_after.add(new["id"])
            changed_before.add(old["id"])
            changed_after.add(new["id"])
        else:
            changes.append({
                "classification": "ambiguous_rename_or_relocation",
                "definition_fingerprint": fingerprint,
                "before": _locations(olds),
                "after": _locations(news),
                "certainty": "unknown",
            })
            changed_before.update(item["id"] for item in olds)
            changed_after.update(item["id"] for item in news)
            paired_before.update(item["id"] for item in olds)
            paired_after.update(item["id"] for item in news)

    for item in unmatched_before:
        if item["id"] not in paired_before:
            if not item.get("definition_fingerprint"):
                missing_fingerprints = True
            changes.append({
                "classification": "removed_symbol",
                "kind": item.get("kind"), "qualified_name": item.get("qualified_name"),
                "before": {**_location(item), "symbol_id": item["id"]},
                "certainty": "source_index_record",
            })
            changed_before.add(item["id"])
    for item in unmatched_after:
        if item["id"] not in paired_after:
            if not item.get("definition_fingerprint"):
                missing_fingerprints = True
            changes.append({
                "classification": "added_symbol",
                "kind": item.get("kind"), "qualified_name": item.get("qualified_name"),
                "after": {**_location(item), "symbol_id": item["id"]},
                "certainty": "source_index_record",
            })
            changed_after.add(item["id"])

    changes.sort(key=lambda item: (
        item["classification"], item.get("qualified_name", ""),
        item.get("before_name", ""), item.get("after_name", ""),
        _location_keys(item.get("before")),
        _location_keys(item.get("after")),
        item.get("definition_fingerprint", ""),
    ))
    return changes, changed_before, changed_after, missing_fingerprints


def _import_changes(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    def key(item: dict[str, Any]) -> tuple[Any, ...]:
        return (
            item.get("path"), item.get("kind"),
            item.get("local_name"), item.get("target_module"),
            item.get("target_symbol"), item.get("imported_name"),
        )
    left = {key(item): item for item in before}
    right = {key(item): item for item in after}
    return {
        "added": [right[item] for item in sorted(set(right) - set(left), key=str)],
        "removed": [left[item] for item in sorted(set(left) - set(right), key=str)],
    }


def _dependency_adjacency(index_data: dict[str, Any],
                          graph: dict[str, Any] | None) -> tuple[dict[str, set[str]], int, int]:
    adjacency: dict[str, set[str]] = defaultdict(set)
    unresolved = 0
    ambiguous = 0
    if graph is not None:
        for edge in graph.get("edges", []):
            if edge.get("resolution") == "resolved" and edge.get("source_module") and edge.get("target_name"):
                adjacency[edge["source_module"]].add(edge["target_name"])
            elif edge.get("resolution") == "ambiguous":
                ambiguous += 1
            elif edge.get("resolution", "").startswith("unresolved"):
                unresolved += 1
    else:
        for edge in index_data.get("imports", []):
            if edge.get("resolution") == "resolved" and edge.get("module") and edge.get("target_module"):
                adjacency[edge["module"]].add(edge["target_module"])
            elif edge.get("resolution") == "ambiguous":
                ambiguous += 1
            else:
                unresolved += 1
    return adjacency, unresolved, ambiguous


def _dependents(changed_modules: set[str], adjacency: dict[str, set[str]]) -> tuple[list[str], list[str]]:
    reverse: dict[str, set[str]] = defaultdict(set)
    for source, targets in adjacency.items():
        for target in targets:
            reverse[target].add(source)
    direct: set[str] = set()
    for module in changed_modules:
        direct.update(reverse.get(module, set()))
    direct -= changed_modules
    transitive: set[str] = set()
    pending = deque(sorted(direct))
    seen = set(changed_modules) | set(direct)
    while pending:
        current = pending.popleft()
        for dependent in sorted(reverse.get(current, set())):
            if dependent not in seen:
                seen.add(dependent)
                transitive.add(dependent)
                pending.append(dependent)
    return sorted(direct), sorted(transitive)


def build_change_impact(
    before_index: dict[str, Any],
    after_index: dict[str, Any],
    *,
    repository_id: str,
    before_revision: str,
    after_revision: str,
    before_module_graph: dict[str, Any] | None = None,
    after_module_graph: dict[str, Any] | None = None,
    test_relationships: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    for index in (before_index, after_index):
        if index.get("schema_version") not in SUPPORTED_INDEX_SCHEMAS:
            raise ValueError("unsupported repository-index schema_version")
    if not repository_id.strip() or not before_revision.strip() or not after_revision.strip():
        raise ValueError("repository_id and both exact revisions are required")
    if before_revision == after_revision:
        raise ValueError("before_revision and after_revision must differ")

    input_provenance = {}
    for label, index, expected_revision in (
        ("before", before_index, before_revision),
        ("after", after_index, after_revision),
    ):
        metadata = index.get("repository", {})
        if metadata.get("id") and metadata["id"] != repository_id:
            raise ValueError(f"{label} index repository identity mismatch")
        if metadata.get("revision") and metadata["revision"] != expected_revision:
            raise ValueError(f"{label} index revision mismatch")
        input_provenance[label] = {
            "repository_id": "verified" if metadata.get("id") else "missing",
            "revision": "verified" if metadata.get("revision") else "missing",
        }

    for graph, revision in ((before_module_graph, before_revision), (after_module_graph, after_revision)):
        if graph is not None:
            if graph.get("repository", {}).get("id") != repository_id:
                raise ValueError("module graph repository identity mismatch")
            if graph.get("repository", {}).get("revision") != revision:
                raise ValueError("module graph revision mismatch")

    symbol_changes, changed_before, changed_after, missing_fingerprints = _compare_symbols(
        before_index.get("symbols", []), after_index.get("symbols", [])
    )
    changed_modules = {
        item.get("module", "")
        for item in before_index.get("symbols", [])
        if item.get("id") in changed_before
    } | {
        item.get("module", "")
        for item in after_index.get("symbols", [])
        if item.get("id") in changed_after
    }
    changed_modules.discard("")

    import_changes = _import_changes(
        before_index.get("imports", []), after_index.get("imports", [])
    )
    for record in import_changes["added"] + import_changes["removed"]:
        if record.get("module"):
            changed_modules.add(record["module"])

    before_adjacency, before_unresolved, before_ambiguous = _dependency_adjacency(before_index, before_module_graph)
    after_adjacency, after_unresolved, after_ambiguous = _dependency_adjacency(after_index, after_module_graph)
    combined_adjacency: dict[str, set[str]] = defaultdict(set)
    for adjacency in (before_adjacency, after_adjacency):
        for source, targets in adjacency.items():
            combined_adjacency[source].update(targets)
    direct_modules, _initial_transitive = _dependents(changed_modules, combined_adjacency)

    changed_symbol_ids = changed_before | changed_after
    direct_callers = []
    unknown_calls = []
    for index, side in ((before_index, "before"), (after_index, "after")):
        for call in index.get("call_edges", []):
            candidates = set(call.get("candidate_symbol_ids", []))
            if candidates & changed_symbol_ids:
                direct_callers.append({
                    "side": side, "caller": call.get("caller"),
                    "module": call.get("module"), "path": call.get("path"),
                    "line": call.get("line"), "expression": call.get("expression"),
                    "resolution": call.get("resolution"),
                    "affected_candidate_symbol_ids": sorted(candidates & changed_symbol_ids),
                    "certainty": "candidate",
                })
            elif call.get("resolution") == "unresolved" and call.get("module") in changed_modules:
                unknown_calls.append({
                    "side": side, "module": call.get("module"),
                    "path": call.get("path"), "line": call.get("line"),
                    "expression": call.get("expression"), "reason": "unresolved_call_in_changed_module",
                })
    direct_callers.sort(key=lambda item: (item["module"] or "", item["path"] or "", item["line"] or 0, item["expression"] or "", item["side"]))
    direct_call_modules = {item["module"] for item in direct_callers if item.get("module")}
    direct_modules = sorted(set(direct_modules) | direct_call_modules)

    # Build a reverse symbol-call graph from statically indexed candidates.
    call_reverse: dict[str, set[str]] = defaultdict(set)
    symbol_records: dict[str, dict[str, Any]] = {}
    for index in (before_index, after_index):
        by_path_name: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for symbol in index.get("symbols", []):
            symbol_records[symbol["id"]] = symbol
            by_path_name[(symbol.get("path", ""), symbol.get("qualified_name", ""))].append(symbol)
        for call in index.get("call_edges", []):
            caller_name = call.get("caller")
            caller_matches = by_path_name.get((call.get("path", ""), caller_name), [])
            if len(caller_matches) != 1:
                continue
            caller_id = caller_matches[0]["id"]
            for candidate_id in call.get("candidate_symbol_ids", []):
                call_reverse[candidate_id].add(caller_id)
    direct_caller_ids: set[str] = set()
    for changed_id in changed_symbol_ids:
        direct_caller_ids.update(call_reverse.get(changed_id, set()))
    direct_caller_ids -= changed_symbol_ids
    transitive_caller_ids: set[str] = set()
    pending_callers = deque(sorted(direct_caller_ids))
    seen_callers = set(changed_symbol_ids) | direct_caller_ids
    while pending_callers:
        current = pending_callers.popleft()
        for caller_id in sorted(call_reverse.get(current, set())):
            if caller_id not in seen_callers:
                seen_callers.add(caller_id)
                transitive_caller_ids.add(caller_id)
                pending_callers.append(caller_id)
    transitive_candidate_callers = [
        {
            "symbol_id": symbol_id,
            "qualified_name": symbol_records[symbol_id].get("qualified_name"),
            "module": symbol_records[symbol_id].get("module"),
            "path": symbol_records[symbol_id].get("path"),
            "line": symbol_records[symbol_id].get("line"),
            "certainty": "candidate",
        }
        for symbol_id in sorted(transitive_caller_ids) if symbol_id in symbol_records
    ]
    transitive_call_modules = {
        item["module"] for item in transitive_candidate_callers if item.get("module")
    }

    reverse_dependencies: dict[str, set[str]] = defaultdict(set)
    for source, targets in combined_adjacency.items():
        for target in targets:
            reverse_dependencies[target].add(source)
    transitive_modules: set[str] = set()
    pending_modules = deque(direct_modules)
    seen_modules = set(changed_modules) | set(direct_modules)
    while pending_modules:
        current = pending_modules.popleft()
        for dependent in sorted(reverse_dependencies.get(current, set())):
            if dependent not in seen_modules:
                seen_modules.add(dependent)
                transitive_modules.add(dependent)
                pending_modules.append(dependent)

    tests = []
    if test_relationships is not None:
        for relation in test_relationships:
            if relation.get("symbol_id") in changed_symbol_ids:
                tests.append({
                    "symbol_id": relation["symbol_id"],
                    "test_path": relation.get("test_path"),
                    "test_symbol_id": relation.get("test_symbol_id"),
                    "certainty": relation.get("certainty", "candidate"),
                })
    tests.sort(key=lambda item: (item.get("test_path") or "", item["symbol_id"]))

    file_paths_before = {item.get("path") for item in before_index.get("files", [])}
    file_paths_after = {item.get("path") for item in after_index.get("files", [])}
    file_changes = {
        "added": sorted(item for item in file_paths_after - file_paths_before if item),
        "removed": sorted(item for item in file_paths_before - file_paths_after if item),
    }

    unresolved_count = before_unresolved + after_unresolved
    ambiguous_count = before_ambiguous + after_ambiguous
    unknown_impact = []
    ambiguous_symbols = sum(change["classification"] in {
        "ambiguous_symbol_identity", "ambiguous_rename_or_relocation",
    } for change in symbol_changes)
    if ambiguous_symbols:
        unknown_impact.append({"reason": "ambiguous_symbol_identity",
                               "count": ambiguous_symbols, "scope": "symbol_identity"})
    if missing_fingerprints:
        unknown_impact.append({"reason": "symbol_fingerprints_unavailable", "scope": "symbol_content"})
    if any(value != "verified" for record in input_provenance.values() for value in record.values()):
        unknown_impact.append({"reason": "index_revision_provenance_missing", "scope": "input_identity"})
    if unresolved_count:
        unknown_impact.append({"reason": "unresolved_dependencies", "count": unresolved_count, "scope": "repository"})
    if ambiguous_count:
        unknown_impact.append({"reason": "ambiguous_dependencies", "count": ambiguous_count, "scope": "repository"})
    if unknown_calls:
        unknown_impact.append({"reason": "unresolved_calls_in_changed_modules", "count": len(unknown_calls), "scope": "changed_modules"})
    if before_index.get("coverage", {}).get("status") != "complete" or after_index.get("coverage", {}).get("status") != "complete":
        unknown_impact.append({"reason": "partial_source_index", "scope": "repository"})

    return {
        "schema_version": SCHEMA_VERSION,
        "repository": {
            "id": repository_id,
            "before_revision": before_revision,
            "after_revision": after_revision,
        },
        "source_index_schema_versions": {
            "before": before_index["schema_version"],
            "after": after_index["schema_version"],
        },
        "input_provenance": input_provenance,
        "symbol_changes": symbol_changes,
        "import_changes": import_changes,
        "file_changes": file_changes,
        "impact": {
            "changed_modules": sorted(changed_modules),
            "direct_dependent_modules": direct_modules,
            "transitive_candidate_modules": sorted(set(transitive_modules) | transitive_call_modules),
            "direct_symbol_callers": direct_callers,
            "transitive_candidate_callers": transitive_candidate_callers,
            "unknown_call_sites": unknown_calls,
            "test_impact": {
                "status": "available" if test_relationships is not None else "not_available",
                "tests": tests,
            },
        },
        "unknown_impact": unknown_impact,
        "coverage": {
            "status": "partial" if unknown_impact else "complete",
            "before_index_status": before_index.get("coverage", {}).get("status", "unknown"),
            "after_index_status": after_index.get("coverage", {}).get("status", "unknown"),
            "before_unresolved_dependencies": before_unresolved,
            "after_unresolved_dependencies": after_unresolved,
            "before_ambiguous_dependencies": before_ambiguous,
            "after_ambiguous_dependencies": after_ambiguous,
            "test_relationships_used": test_relationships is not None,
            "input_provenance": input_provenance,
            "impact_is_candidate_not_proof": True,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare exact repository revisions and calculate candidate change impact.")
    parser.add_argument("before_index", type=Path)
    parser.add_argument("after_index", type=Path)
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--before-revision", required=True)
    parser.add_argument("--after-revision", required=True)
    parser.add_argument("--before-module-graph", type=Path)
    parser.add_argument("--after-module-graph", type=Path)
    parser.add_argument("--test-relationships", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    before = json.loads(args.before_index.read_text(encoding="utf-8"))
    after = json.loads(args.after_index.read_text(encoding="utf-8"))
    before_graph = json.loads(args.before_module_graph.read_text(encoding="utf-8")) if args.before_module_graph else None
    after_graph = json.loads(args.after_module_graph.read_text(encoding="utf-8")) if args.after_module_graph else None
    tests = json.loads(args.test_relationships.read_text(encoding="utf-8")) if args.test_relationships else None
    result = build_change_impact(
        before, after, repository_id=args.repository_id,
        before_revision=args.before_revision, after_revision=args.after_revision,
        before_module_graph=before_graph, after_module_graph=after_graph,
        test_relationships=tests,
    )
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
