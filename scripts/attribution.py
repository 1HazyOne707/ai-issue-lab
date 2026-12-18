"""Conservative, deterministic CI regression candidate ranking.

INTEGRATION_STATUS (2026-12-18): STATIC_OVERLAP_CORRELATION.
Ranks commit candidates using changed-file/symbol/line overlap; it is not
runtime tracing and does not establish causation. See
 docs/tracer-tree-integration-status.md.
"""
from __future__ import annotations

from typing import Any


def rank_regression_candidates(
    commits: list[dict[str, Any]],
    *,
    failing_source_paths: set[str],
    failing_test_paths: set[str],
    failing_source_symbols: dict[str, set[str]] | None = None,
    failing_source_symbol_lines: dict[str, dict[str, set[int]]] | None = None,
) -> dict[str, Any]:
    """Rank changed commits by file and AST-symbol overlap; never claim causal proof."""
    ranked = []
    unavailable_count = 0
    for commit in commits:
        if commit.get("files_status") == "failed":
            unavailable_count += 1
            continue
        changed = {
            item.get("filename") for item in commit.get("files", [])
            if isinstance(item, dict) and isinstance(item.get("filename"), str)
        }
        source_overlap = sorted(changed & failing_source_paths)
        test_overlap = sorted(changed & failing_test_paths)
        changed_symbols_by_path = {
            item.get("filename"): set(item.get("changed_symbols", []))
            for item in commit.get("files", [])
            if isinstance(item, dict) and isinstance(item.get("filename"), str)
        }
        changed_lines_by_path = {
            item.get("filename"): set(item.get("changed_lines", []))
            for item in commit.get("files", [])
            if isinstance(item, dict) and isinstance(item.get("filename"), str)
        }
        symbol_overlap: dict[str, list[str]] = {}
        symbol_line_overlap: dict[str, dict[str, list[int]]] = {}
        for path, symbols in (failing_source_symbols or {}).items():
            matched = changed_symbols_by_path.get(path, set()) & symbols
            line_map = (failing_source_symbol_lines or {}).get(path, {})
            if line_map:
                for symbol in list(matched):
                    line_hits = sorted(changed_lines_by_path.get(path, set()) & set(line_map.get(symbol, set())))
                    if not line_hits:
                        matched.remove(symbol)
                    else:
                        symbol_line_overlap.setdefault(path, {})[symbol] = line_hits
            if matched:
                symbol_overlap[path] = sorted(matched)
        symbol_overlap_count = sum(len(names) for names in symbol_overlap.values())
        score = (100 * len(source_overlap)) + (60 * len(test_overlap)) + (40 * symbol_overlap_count)
        candidate_class = (
            "direct_failure_path_overlap" if source_overlap or test_overlap
            else "indirect_regression_window"
        )
        overlap_type = (
            "source_and_test" if source_overlap and test_overlap else
            "source_only" if source_overlap else
            "test_only" if test_overlap else
            "none"
        )
        ranked.append({
            "sha": commit.get("sha"),
            "url": commit.get("url"),
            "message": commit.get("message"),
            "author_date": commit.get("author_date"),
            "changed_files": sorted(changed),
            "failing_source_overlap": source_overlap,
            "failing_test_overlap": test_overlap,
            "failing_symbol_overlap": symbol_overlap,
            "failing_symbol_line_overlap": symbol_line_overlap,
            "relevance_score": score,
            "candidate_class": candidate_class,
            "overlap_type": overlap_type,
            "basis": (
                "changed failing source file" if source_overlap else
                "changed associated failing test file" if test_overlap else
                "changed within the regression window; no direct failure-path overlap"
            ),
            "causality": "candidate_only_not_proven",
        })
    ranked.sort(key=lambda item: item.get("sha") or "")
    ranked.sort(key=lambda item: item.get("author_date") or "", reverse=True)
    ranked.sort(key=lambda item: item["relevance_score"], reverse=True)
    direct_candidates = [item for item in ranked if item["candidate_class"] == "direct_failure_path_overlap"]
    indirect_candidates = [item for item in ranked if item["candidate_class"] == "indirect_regression_window"]
    status = "partial_evidence" if ranked and unavailable_count else "ranked" if ranked else (
        "insufficient_commit_file_evidence" if unavailable_count else "no_commit_candidates"
    )
    return {
        "status": status,
        "method": "changed-file overlap with failure source/test paths; non-overlapping commits are separated as indirect window candidates",
        "causality": "correlation_only",
        "candidate_count": len(ranked),
        "direct_candidate_count": len(direct_candidates),
        "indirect_candidate_count": len(indirect_candidates),
        "commit_file_details_unavailable": unavailable_count,
        "direct_candidates": direct_candidates,
        "indirect_candidates": indirect_candidates,
        "candidates": ranked,
        "limitations": [
            "File and AST-symbol overlap are correlation, not proof that a commit caused the failure.",
            "AST symbol matching is limited to identifiers mapped from changed Python diff lines and test-derived producer lines; it does not establish runtime data-flow or causation.",
            "Producer line anchors come from the failed revision; substantial line movement across commits can cause missed symbol matches.",
            "When failure logs identify only a test assertion and no implementation source location, source-symbol attribution remains unavailable.",
            "Indirect regression-window candidates have no changed-file overlap with the identified failure source or test paths; temporal proximity alone does not establish relevance.",
            "A test-file overlap is direct path overlap, but it may reflect a flaky test or test-only change rather than a production-code regression.",
            "A prior successful run is a comparison boundary, not proof that every intervening commit was exercised successfully.",
        ],
    }
