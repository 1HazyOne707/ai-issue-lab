"""Immutable diagnosis snapshots and conservative automatic repair candidate discovery."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any


def freeze_diagnosis(attribution: dict[str, Any], *, failed_sha: str,
                     frozen_at: str | None = None) -> dict[str, Any]:
    """Capture exactly what the investigator knew before looking for later repairs."""
    snapshot = json.loads(json.dumps(attribution, sort_keys=True))
    payload = {"failed_sha": failed_sha, "attribution": snapshot}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "schema_version": "1.0", "frozen_at": frozen_at or datetime.now(timezone.utc).isoformat(),
        "failed_sha": failed_sha, "sha256": digest, "candidates": snapshot.get("candidates", []),
        "attribution": snapshot,
    }


def discover_repair_candidate(failed_run: dict[str, Any], later_runs: list[dict[str, Any]],
                              comparison: dict[str, Any] | None) -> dict[str, Any]:
    """Discover a subsequent successful workflow run, never assert that it repaired the defect."""
    created = failed_run.get("created_at") or ""
    candidates = sorted(
        (r for r in later_runs if isinstance(r, dict)
         and r.get("conclusion") == "success"
         and r.get("workflow_id") == failed_run.get("workflow_id")
         and r.get("head_branch") == failed_run.get("head_branch")
         and r.get("created_at", "") > created
         and r.get("head_sha") and r.get("head_sha") != failed_run.get("head_sha")),
        key=lambda r: (r["created_at"], str(r.get("id", ""))),
    )
    if not candidates:
        return {"status": "not_found", "reason": "no_later_successful_run_same_workflow_branch"}
    run = candidates[0]
    if not isinstance(comparison, dict) or comparison.get("base_sha") != failed_run.get("head_sha") or comparison.get("head_sha") != run["head_sha"]:
        return {"status": "comparison_unavailable", "candidate_run_id": run.get("id"),
                "candidate_sha": run["head_sha"]}
    return {
        "status": "candidate_only", "candidate_run_id": run.get("id"),
        "candidate_sha": run["head_sha"], "candidate_url": run.get("html_url"),
        "failing_sha": failed_run.get("head_sha"),
        "changed_files": comparison.get("files", []),
        "files_status": comparison.get("files_status"),
        "reproduced_failure": False, "repaired_tests_passed": False,
        "causal_repair_verified": False,
        "reason": "subsequent_green_run_is_not_proof_of_repair",
    }
