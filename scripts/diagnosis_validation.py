"""Post-diagnosis, evidence-gated validation against an independently verified repair.

A diagnosis must be frozen before repair evidence is made available. This module
does not infer causation from file overlap or a passing test alone.
"""
from __future__ import annotations

from typing import Any
import hashlib
import json

SCHEMA_VERSION = "1.0"


def validate_diagnosis(diagnosis: dict[str, Any], repair: dict[str, Any] | None) -> dict[str, Any]:
    """Score frozen suspect locations against a verified failure/repair pair.

    Repair contract: failing_sha, repaired_sha, failing_test_ids,
    reproduced_failure, repaired_tests_passed, and changed_files (each with
    filename and optional changed_symbols). A caller must independently establish
    that the repair is causally relevant; otherwise results remain unverified.
    """
    base: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "unverified",
        "accuracy": None,
        "precision": None,
        "recall": None,
        "reason": None,
        "matches": [],
        "limitations": ["Location overlap is not a causal explanation or proof of root cause."],
    }
    if not isinstance(diagnosis, dict) or not diagnosis.get("frozen_at") or not diagnosis.get("candidates"):
        base["reason"] = "frozen_diagnosis_unavailable"
        return base
    if diagnosis.get("sha256"):
        payload = {"failed_sha": diagnosis.get("failed_sha"),
                   "attribution": diagnosis.get("attribution")}
        expected = hashlib.sha256(json.dumps(
            payload, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        if expected != diagnosis["sha256"] or diagnosis.get("candidates") != (
            diagnosis.get("attribution") or {}).get("candidates"):
            base["reason"] = "frozen_diagnosis_integrity_failed"
            return base
    if not isinstance(repair, dict):
        base["reason"] = "verified_repair_unavailable"
        return base
    required = ("failing_sha", "repaired_sha", "failing_test_ids")
    if any(not repair.get(key) for key in required) or repair.get("failing_sha") == repair.get("repaired_sha"):
        base["reason"] = "repair_provenance_incomplete"
        return base
    failed_sha = diagnosis.get("failed_sha")
    if not isinstance(failed_sha, str) or not failed_sha.strip():
        base["reason"] = "frozen_failure_identity_unavailable"
        return base
    if repair["failing_sha"] != failed_sha:
        base["reason"] = "repair_failure_identity_mismatch"
        return base
    if not (repair.get("reproduced_failure") is True and repair.get("repaired_tests_passed") is True
            and repair.get("causal_repair_verified") is True):
        base["reason"] = "repair_causality_not_verified"
        return base
    files = repair.get("changed_files")
    if not isinstance(files, list) or not files or any(
        not isinstance(f, dict) or not isinstance(f.get("filename"), str) or not f["filename"]
        for f in files
    ):
        base["reason"] = "repair_file_evidence_unavailable"
        return base
    repaired_paths = {f["filename"] for f in files}
    repaired_symbols = {
        (f["filename"], symbol) for f in files
        for symbol in f.get("changed_symbols", [])
        if isinstance(symbol, str)
    }
    candidates = diagnosis["candidates"]
    if not isinstance(candidates, list) or not candidates or any(not isinstance(c, dict) for c in candidates):
        base["reason"] = "suspect_evidence_invalid"
        return base
    matches = []
    matched_paths: set[str] = set()
    for candidate in candidates:
        paths = {p for p in candidate.get("failing_source_overlap", [])
                 if isinstance(p, str)}
        paths.update(p for p in candidate.get("changed_files", []) if isinstance(p, str)
                     and not p.startswith("tests/"))
        symbols = {
            (path, symbol)
            for path, names in candidate.get("failing_symbol_overlap", {}).items()
            if isinstance(names, list)
            for symbol in names if isinstance(symbol, str)
        }
        hit = paths & repaired_paths
        matched_paths.update(hit)
        matches.append({
            "suspect_sha": candidate.get("sha"),
            "matched_files": sorted(hit),
            "matched_symbols": sorted([{"file": p, "symbol": s} for p, s in symbols & repaired_symbols],
                                      key=lambda item: (item["file"], item["symbol"])),
            "location_match": bool(hit),
            "causality": "not_scored",
        })
    true_positive = sum(bool(m["location_match"]) for m in matches)
    precision = true_positive / len(matches)
    recall = len(matched_paths) / len(repaired_paths)
    base.update({
        "status": "location_evaluated",
        "accuracy": None,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "reason": "causal_explanation_requires_separate_ground_truth",
        "matches": matches,
        "repair_sha": repair["repaired_sha"],
        "failing_sha": repair["failing_sha"],
    })
    return base
