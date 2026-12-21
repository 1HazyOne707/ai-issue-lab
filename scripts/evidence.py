"""Structured provenance and conservative claim assessment for engineering findings.

INTEGRATION_STATUS (2026-12-18): SOURCE_OBSERVATIONS_PLUS_VERIFIED_RUNTIME_CALLS.
Tracer Tree observations are promoted only after repository, commit, Actions
run/attempt and failed-test identity are verified. Claims describe observed
execution and explicitly do not assert causation.
See docs/tracer-tree-integration-status.md.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any


CLAIM_TYPES = {"observation", "interpretation", "hypothesis", "recommendation"}
CONFIDENCE_LEVELS = {"high", "moderate", "low", "unassessed"}


def _timestamp(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _identifier(prefix: str, payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"{prefix}_{hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:20]}"


def make_evidence(
    *,
    source_kind: str,
    source_url: str,
    repository: str,
    collected_at: str,
    content: Any,
    commit_sha: str | None = None,
    observed_at: str | None = None,
    expires_at: str | None = None,
    conflict_key: str | None = None,
    value: Any = None,
    availability: str = "available",
    limitations: list[str] | None = None,
) -> dict[str, Any]:
    """Create a provenance-bearing evidence record; content is hashed, not duplicated."""
    if not source_kind or not source_url or not repository or not _timestamp(collected_at):
        raise ValueError("evidence requires source kind, source URL, repository, and valid collection time")
    content_hash = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    identity = {
        "source_kind": source_kind, "source_url": source_url, "repository": repository,
        "commit_sha": commit_sha, "collected_at": collected_at, "content_hash": content_hash,
    }
    return {
        "evidence_id": _identifier("ev", identity),
        **identity,
        "observed_at": observed_at,
        "expires_at": expires_at,
        "availability": availability,
        "conflict_key": conflict_key,
        "value": value,
        "limitations": list(limitations or []),
    }


def make_claim(
    *,
    claim_type: str,
    statement: str,
    evidence_ids: list[str],
    confidence_level: str = "unassessed",
    confidence_basis: str = "",
    definitive: bool = False,
    created_at: str,
) -> dict[str, Any]:
    if claim_type not in CLAIM_TYPES:
        raise ValueError(f"unsupported claim type: {claim_type}")
    if confidence_level not in CONFIDENCE_LEVELS:
        raise ValueError(f"unsupported confidence level: {confidence_level}")
    if not statement.strip() or not _timestamp(created_at):
        raise ValueError("claim requires a statement and valid creation time")
    identity = {
        "claim_type": claim_type, "statement": statement,
        "evidence_ids": sorted(set(evidence_ids)), "created_at": created_at,
    }
    return {
        "claim_id": _identifier("cl", identity),
        **identity,
        "confidence": {"level": confidence_level, "basis": confidence_basis},
        "definitive": bool(definitive),
    }


def assess_claim(
    claim: dict[str, Any],
    evidence_records: list[dict[str, Any]],
    *,
    now: str,
) -> dict[str, Any]:
    """Assess traceability and explicit conflicts; never infer semantic contradiction."""
    now_dt = _timestamp(now)
    if now_dt is None:
        raise ValueError("assessment requires a valid current time")
    by_id = {item.get("evidence_id"): item for item in evidence_records}
    ids = claim.get("evidence_ids") or []
    missing = [item for item in ids if item not in by_id]
    selected = [by_id[item] for item in ids if item in by_id]
    unavailable = [item["evidence_id"] for item in selected if item.get("availability") != "available"]
    stale = []
    for item in selected:
        expiry = _timestamp(item.get("expires_at"))
        if expiry and expiry < now_dt:
            stale.append(item["evidence_id"])

    values_by_key: dict[str, set[str]] = {}
    for item in selected:
        key = item.get("conflict_key")
        if key is not None and item.get("value") is not None:
            values_by_key.setdefault(key, set()).add(json.dumps(item["value"], sort_keys=True, default=str))
    conflicts = sorted(key for key, values in values_by_key.items() if len(values) > 1)

    if not ids:
        status = "unsupported"
    elif missing:
        status = "missing_evidence"
    elif unavailable:
        status = "unavailable_evidence"
    elif stale:
        status = "stale_evidence"
    elif conflicts:
        status = "conflicting_evidence"
    else:
        status = "supported"

    accepted = not (claim.get("definitive") and status != "supported")
    if claim.get("definitive") and not accepted:
        disposition = "rejected_unsupported_definitive_claim"
    elif status == "supported" and claim.get("claim_type") == "observation":
        disposition = "verified_observation"
    elif status == "supported":
        disposition = "evidence_supported_not_verified"
    else:
        disposition = "unresolved"

    return {
        **claim,
        "assessment": {
            "status": status, "disposition": disposition, "accepted": accepted,
            "missing_evidence_ids": missing, "unavailable_evidence_ids": unavailable,
            "stale_evidence_ids": stale, "conflicting_keys": conflicts,
            "assessed_at": now,
        },
    }



def diagnose_ci_failure(log_excerpts: list[dict[str, Any]]) -> dict[str, Any]:
    """Identify explicit, deterministic failure causes stated in captured CI logs.

    This intentionally recognizes only direct runtime diagnostics. It does not
    infer a cause from a failed test name, traceback location, or changed file.
    """
    missing_modules: dict[str, list[dict[str, str]]] = {}
    for excerpt in log_excerpts:
        if not isinstance(excerpt, dict) or excerpt.get("status", "available") != "available":
            continue
        content = excerpt.get("excerpt")
        if not isinstance(content, str):
            continue
        # Assertion messages may embed subprocess output as escaped newlines.
        normalized = content.replace("\\n", "\n").replace("\\r", "\r")
        for match in re.finditer(r"No module named ['\"]?([A-Za-z_][A-Za-z0-9_.]*)['\"]?", normalized):
            module = match.group(1)
            line_start = normalized.rfind("\n", 0, match.start()) + 1
            line_end = normalized.find("\n", match.end())
            if line_end < 0:
                line_end = len(normalized)
            evidence_line = normalized[line_start:line_end].strip()
            missing_modules.setdefault(module, []).append({
                "job": str(excerpt.get("job") or ""),
                "step": str(excerpt.get("step") or ""),
                "excerpt": evidence_line[:1000],
            })

    if len(missing_modules) == 1:
        module, evidence = next(iter(missing_modules.items()))
        return {
            "status": "identified",
            "classification": "missing_python_dependency",
            "statement": f"The CI environment could not import Python module '{module}'.",
            "dependency": module,
            "confidence": "high",
            "basis": "The failed-job log contains an explicit Python 'No module named' runtime error.",
            "evidence": evidence[:10],
            "limitations": [
                "The log establishes that the module was unavailable to that interpreter; it does not by itself establish why the workflow environment lacked it."
            ],
        }
    if len(missing_modules) > 1:
        return {
            "status": "ambiguous", "classification": "multiple_missing_python_dependencies",
            "dependencies": sorted(missing_modules), "confidence": "moderate",
            "basis": "The failed-job logs contain explicit missing-module errors for multiple modules.",
            "evidence": [item for records in missing_modules.values() for item in records][:10],
            "limitations": ["Multiple missing modules were observed; no single dependency is selected as the sole cause."],
        }
    return {
        "status": "unresolved", "classification": "no_supported_log_diagnosis",
        "confidence": "unassessed", "basis": "No recognized direct runtime diagnostic was present in available log excerpts.",
        "evidence": [],
        "limitations": ["A failed workflow or test identity alone is insufficient to establish root cause."],
    }

def build_incident_findings(
    repository: str, incident: dict[str, Any], *, collected_at: str,
) -> dict[str, list[dict[str, Any]]]:
    """Convert directly observed CI incident fields into source-linked observations only."""
    evidence: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []

    def add_observation(
        statement: str, source_kind: str, source_url: str, content: Any,
        confidence_basis: str = "Directly retrieved GitHub source record.",
        commit_sha: str | None = None,
    ) -> None:
        if not source_url:
            return
        record = make_evidence(
            source_kind=source_kind, source_url=source_url, repository=repository,
            commit_sha=commit_sha or incident.get("head_sha"), collected_at=collected_at, content=content,
        )
        evidence.append(record)
        claims.append(make_claim(
            claim_type="observation", statement=statement, evidence_ids=[record["evidence_id"]],
            confidence_level="high", confidence_basis=confidence_basis,
            definitive=True, created_at=collected_at,
        ))

    run_url = incident.get("run_url")
    if run_url and incident.get("conclusion"):
        add_observation(
            f"Workflow run {incident.get('run_id')} concluded {incident['conclusion']}.",
            "github_actions_run", run_url,
            {"run_id": incident.get("run_id"), "conclusion": incident.get("conclusion"),
             "head_sha": incident.get("head_sha"), "created_at": incident.get("created_at")},
        )

    for job in incident.get("failed_jobs", []):
        if job.get("url") and job.get("conclusion"):
            add_observation(
                f"Job {job.get('name') or job.get('job_id')} concluded {job['conclusion']}.",
                "github_actions_job", job["url"], job,
            )

    for context in incident.get("source_contexts", []):
        if context.get("source_url"):
            add_observation(
                f"Source context for {context.get('path')} was retrieved at line {context.get('line')}.",
                "repository_source", context["source_url"],
                {"path": context.get("path"), "line": context.get("line"),
                 "commit_sha": incident.get("head_sha"), "excerpt": context.get("excerpt")},
            )

    runtime = incident.get("runtime_evidence") or {}
    if runtime.get("status") == "verified":
        for test in runtime.get("failed_tests", []):
            if not isinstance(test, dict) or test.get("outcome") != "failed":
                continue
            calls = test.get("calls", [])
            if not isinstance(calls, list) or not calls:
                continue
            test_id = test.get("test_id")
            if not isinstance(test_id, str) or not test_id:
                continue
            add_observation(
                f"Tracer Tree recorded {len(calls)} function-call observations while failed test {test_id} was executing; this does not establish causation.",
                "tracer_tree_runtime",
                run_url or "",
                {
                    "run_id": incident.get("run_id"),
                    "repository": repository,
                    "head_sha": incident.get("head_sha"),
                    "tested_commit_sha": test.get("tested_commit_sha"),
                    "base_sha": test.get("base_sha"),
                    "test_id": test_id,
                    "test_outcome": "failed",
                    "observed_call_count": test.get("call_count", len(calls)),
                    "recorded_call_count": len(calls),
                    "calls_truncated": test.get("call_count", len(calls)) > len(calls),
                    "calls": calls[:250],
                    "jobs": test.get("jobs", []),
                    "job_ids": test.get("job_ids", []),
                    "runtime_evidence_status": runtime.get("status"),
                },
                confidence_basis=(
                    "Tracer Tree artifact was attached to the exact GitHub Actions run; "
                    "repository, PR head SHA, run attempt, schema, and failed pytest node ID matched. "
                    "The failed job log independently corroborated its target checkout SHA and artifact upload ID."
                ),
                commit_sha=(
                    test.get("tested_commit_sha")
                    if isinstance(test.get("tested_commit_sha"), str) else incident.get("head_sha")
                ),
            )

    assessed_claims = [assess_claim(claim, evidence, now=collected_at) for claim in claims]
    return {"evidence": evidence, "claims": assessed_claims}
