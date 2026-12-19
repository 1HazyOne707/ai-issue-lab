"""Create a reviewable replay plan from a frozen CI incident.

Planning never executes repository code or changes a checkout. A candidate repair
is not verified until an isolated replay actually reproduces and fixes the tests.
"""
from __future__ import annotations

from typing import Any

try:
    from .causal_replay import SHA, TEST
except ImportError:
    from causal_replay import SHA, TEST


def plan_replay(incident: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    base = {"status": "not_ready", "execution": "not_performed",
            "causality": "unverified", "reason": None}
    frozen = incident.get("frozen_diagnosis")
    if not isinstance(frozen, dict) or not frozen.get("sha256"):
        return {**base, "reason": "frozen_diagnosis_unavailable"}
    failed_sha = frozen.get("failed_sha")
    if not isinstance(failed_sha, str) or not SHA.fullmatch(failed_sha):
        return {**base, "reason": "failing_commit_unavailable"}
    if candidate.get("status") != "candidate_only" or candidate.get("failing_sha") != failed_sha:
        return {**base, "reason": "matching_repair_candidate_unavailable"}
    repaired_sha = candidate.get("candidate_sha")
    if not isinstance(repaired_sha, str) or not SHA.fullmatch(repaired_sha):
        return {**base, "reason": "repair_commit_unavailable"}
    failed_tests = (incident.get("test_candidates") or {}).get("failed_tests", [])
    ids = sorted({item["nodeid"] for item in failed_tests
                  if isinstance(item, dict) and isinstance(item.get("nodeid"), str)
                  and TEST.fullmatch(item["nodeid"])})
    if not ids:
        return {**base, "reason": "pytest_test_ids_unavailable"}
    if candidate.get("source") != "merged_pr_ancestry":
        return {**base, "reason": "repair_commit_sequence_unavailable",
                "failing_sha": failed_sha, "candidate_sha": repaired_sha,
                "test_ids": ids}
    return {**base, "status": "needs_commit_sequence_and_execution_approval",
            "reason": "candidate_head_is_not_an_ordered_repair_commit_sequence",
            "failing_sha": failed_sha, "candidate_sha": repaired_sha,
            "test_ids": ids}
