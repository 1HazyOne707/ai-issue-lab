"""Versioned, deterministic evidence and finding records.

This module validates provenance and keeps observations, interpretations, and
recommendations as distinct finding types. Confidence is ordinal and scoped;
it is not a probability or a causal score.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

SCHEMA_VERSION = "1.0"
EVIDENCE_STATUSES = {
    "available", "unavailable", "redacted", "truncated",
    "stale", "conflicting", "incomplete",
}
FINDING_TYPES = {
    "observation", "derived_result", "hypothesis",
    "recommendation", "verified_outcome",
}
CONFIDENCE_LEVELS = {"high", "medium", "low", "unknown"}
DEFINITIVE_TYPES = {"verified_outcome"}


def _timestamp(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp is required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("timestamp must be ISO-8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.isoformat()


def _stable_id(prefix: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:24]}"


def build_evidence_record(
    *,
    kind: str,
    source: dict[str, Any],
    provenance: str,
    collected_at: str,
    status: str = "available",
    observed_at: str | None = None,
    content_digest: str | None = None,
) -> dict[str, Any]:
    """Create a source-linked evidence record without embedding source content."""
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("evidence kind is required")
    if not isinstance(source, dict) or not source:
        raise ValueError("evidence source reference is required")
    if not isinstance(provenance, str) or not provenance.strip():
        raise ValueError("evidence provenance is required")
    if status not in EVIDENCE_STATUSES:
        raise ValueError("unsupported evidence status")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "source": source,
        "provenance": provenance,
        "collected_at": _timestamp(collected_at),
        "observed_at": _timestamp(observed_at) if observed_at else None,
        "status": status,
        "content_digest": content_digest,
    }
    payload["evidence_id"] = _stable_id("ev", payload)
    return payload


def build_finding(
    *,
    finding_type: str,
    claim: str,
    evidence_refs: list[str],
    confidence: dict[str, Any],
    created_at: str,
    limitations: list[str] | None = None,
) -> dict[str, Any]:
    """Create a typed finding; evaluation is separate from record construction."""
    if finding_type not in FINDING_TYPES:
        raise ValueError("unsupported finding_type")
    if not isinstance(claim, str) or not claim.strip():
        raise ValueError("claim is required")
    if not isinstance(evidence_refs, list) or any(
        not isinstance(item, str) or not item.strip() for item in evidence_refs
    ):
        raise ValueError("evidence_refs must contain non-empty evidence IDs")
    if len(set(evidence_refs)) != len(evidence_refs):
        raise ValueError("evidence_refs must be unique")
    if not isinstance(confidence, dict) or confidence.get("level") not in CONFIDENCE_LEVELS:
        raise ValueError("confidence.level must be high, medium, low, or unknown")
    if not isinstance(confidence.get("basis"), str) or not confidence["basis"].strip():
        raise ValueError("confidence.basis is required")
    if limitations is None:
        limitations = []
    if not isinstance(limitations, list) or any(not isinstance(item, str) for item in limitations):
        raise ValueError("limitations must be a list of strings")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "finding_type": finding_type,
        "claim": claim.strip(),
        "evidence_refs": list(evidence_refs),
        "confidence": confidence,
        "created_at": _timestamp(created_at),
        "limitations": list(limitations),
    }
    payload["finding_id"] = _stable_id("finding", payload)
    return payload


def evaluate_finding(
    finding: dict[str, Any],
    evidence_records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate reference integrity and evidence quality without inferring causation."""
    evidence_by_id = {
        item.get("evidence_id"): item
        for item in evidence_records if isinstance(item, dict)
    }
    issues: list[dict[str, str]] = []
    refs = finding.get("evidence_refs", [])
    if not refs and finding.get("finding_type") in {"observation", "derived_result", "verified_outcome"}:
        issues.append({"code": "missing_supporting_evidence", "detail": "finding has no evidence references"})

    resolved = []
    for evidence_id in refs:
        record = evidence_by_id.get(evidence_id)
        if record is None:
            issues.append({"code": "unresolved_evidence_reference", "detail": evidence_id})
            continue
        resolved.append(record)
        if not record.get("provenance") or not record.get("collected_at"):
            issues.append({"code": "missing_evidence_provenance", "detail": evidence_id})
        status = record.get("status")
        if status != "available":
            issues.append({"code": f"evidence_{status or 'status_unknown'}", "detail": evidence_id})

    finding_type = finding.get("finding_type")
    if finding_type in DEFINITIVE_TYPES:
        if not refs or len(resolved) != len(refs):
            status = "rejected"
        elif any(
            item.get("status") != "available"
            or not item.get("provenance")
            or not item.get("collected_at")
            for item in resolved
        ):
            status = "rejected"
        elif finding.get("confidence", {}).get("level") != "high":
            issues.append({"code": "definitive_claim_requires_high_confidence", "detail": finding_type})
            status = "rejected"
        else:
            status = "supported"
    elif issues:
        status = "qualified" if resolved or finding_type in {"hypothesis", "recommendation"} else "rejected"
    elif finding_type in {"hypothesis", "recommendation"} and not refs:
        status = "qualified"
        issues.append({"code": "no_evidence_attached", "detail": finding_type})
    else:
        status = "supported"

    return {
        "finding_id": finding.get("finding_id"),
        "status": status,
        "resolved_evidence_count": len(resolved),
        "issues": issues,
        "causality_established": False,
    }


def build_evidence_bundle(
    *,
    evidence: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    interpretations: list[dict[str, Any]],
    recommendations: list[dict[str, Any]],
) -> dict[str, Any]:
    """Keep direct observations, interpretations, and recommendations separate."""
    evidence_ids = [item.get("evidence_id") for item in evidence]
    if len(evidence_ids) != len(set(evidence_ids)):
        raise ValueError("evidence IDs must be unique")

    categories = (
        ("observations", observations, {"observation", "verified_outcome"}),
        ("interpretations", interpretations, {"derived_result", "hypothesis"}),
        ("recommendations", recommendations, {"recommendation"}),
    )
    for category, findings, allowed_types in categories:
        if not isinstance(findings, list):
            raise ValueError(f"{category} must be a list")
        if any(item.get("finding_type") not in allowed_types for item in findings):
            raise ValueError(f"{category} contains a finding of the wrong type")

    all_findings = observations + interpretations + recommendations
    finding_ids = [item.get("finding_id") for item in all_findings]
    if len(finding_ids) != len(set(finding_ids)):
        raise ValueError("finding IDs must be unique")
    return {
        "schema_version": SCHEMA_VERSION,
        "evidence": evidence,
        "observations": observations,
        "interpretations": interpretations,
        "recommendations": recommendations,
        "evaluations": [evaluate_finding(item, evidence) for item in all_findings],
    }
