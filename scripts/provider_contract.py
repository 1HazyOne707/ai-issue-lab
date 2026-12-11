"""Versioned adapter boundary for deterministic AI Issue Lab evidence outputs.

Adapters preserve producer payloads verbatim. They do not reinterpret evidence,
upgrade producer schemas, infer completeness, or perform collection.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

CONTRACT_VERSION = "1.0"
PROVIDER_VERSION = "1.0"

PROVIDERS = {
    "repository_watcher.finding_bundle": {
        "input": "watcher_finding_bundle",
        "description": "Typed evidence and findings emitted by Repository Watcher.",
        "read_only": True,
    },
    "ci_failure_evidence.packet": {
        "input": "github_actions_failure_evidence",
        "description": "Bounded GitHub Actions failure evidence packet.",
        "read_only": True,
    },
    "issue_analyzer.report": {
        "input": "issue_analyzer_report",
        "description": "Source-linked issue and discussion extraction report.",
        "read_only": True,
    },
    "pull_request_evidence.packet": {
        "input": "github_pull_request_evidence",
        "description": "Source-linked pull-request evidence packet.",
        "read_only": True,
    },
    "structured_triage.record": {
        "input": "github_work_item_triage",
        "description": "Deterministic work-item triage recommendations and evidence.",
        "read_only": True,
    },
}


class ProviderContractError(ValueError):
    """Raised when an input cannot be identified as a supported provider result."""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _stable_id(prefix: str, value: Any) -> str:
    return prefix + "_" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()[:24]


def discover_capabilities() -> dict[str, Any]:
    """Return the static, versioned provider capability manifest."""
    return {
        "contract_version": CONTRACT_VERSION,
        "provider_version": PROVIDER_VERSION,
        "provider_id": "ai_issue_lab",
        "deterministic": True,
        "model_reasoning": False,
        "default_access": "read_only",
        "write_capabilities": [],
        "providers": {key: dict(value) for key, value in PROVIDERS.items()},
    }


def _identify(payload: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    if payload.get("packet_type") == "github_actions_failure_evidence":
        source = payload.get("source") or {}
        return "ci_failure_evidence.packet", source, "ci_failure_evidence"
    if payload.get("packet_type") == "github_pull_request_evidence":
        source = payload.get("source") or {}
        return "pull_request_evidence.packet", source, "pull_request"
    if payload.get("record_type") == "github_work_item_triage":
        return "structured_triage.record", payload.get("source") or {}, "work_item"
    if isinstance(payload.get("issue"), dict) and isinstance(payload.get("source"), dict):
        return "issue_analyzer.report", payload["source"], "issue"
    if (
        isinstance(payload.get("evidence"), list)
        and all(key in payload for key in ("observations", "interpretations", "recommendations"))
        and "schema_version" in payload
    ):
        return "repository_watcher.finding_bundle", {}, "finding_bundle"
    raise ProviderContractError("unsupported provider result format")


def _repository(source: dict[str, Any]) -> str | None:
    value = source.get("repository")
    owner = source.get("owner")
    if isinstance(value, str) and value.strip():
        return f"{owner}/{value.strip()}" if isinstance(owner, str) and owner else value.strip()
    name = source.get("repository_name")
    if isinstance(owner, str) and isinstance(name, str):
        return f"{owner}/{name}"
    return None


def _revision(source: dict[str, Any]) -> dict[str, str]:
    revision = {}
    for key in ("head_sha", "base_sha", "revision", "commit_sha"):
        value = source.get(key)
        if isinstance(value, str) and value:
            revision[key] = value
    return revision


def _native_coverage(payload: dict[str, Any], provider_id: str) -> dict[str, Any]:
    if provider_id == "pull_request_evidence.packet":
        native = payload.get("completeness")
        if isinstance(native, dict):
            return {
                "status": "complete" if native.get("complete") is True else "partial",
                "native_status": native.get("complete"),
                "details": native,
            }
    if provider_id == "issue_analyzer.report":
        native = payload.get("collection")
        if isinstance(native, dict):
            status = native.get("status")
            normalized = status if status in {"complete", "partial", "unavailable"} else "not_reported"
            return {"status": normalized, "details": native}
    if provider_id == "ci_failure_evidence.packet":
        native = payload.get("completeness")
        if isinstance(native, dict):
            status = native.get("status")
            if status not in {"complete", "partial", "unavailable"}:
                status = "partial" if native.get("partial") is True else "not_reported"
            return {"status": status, "details": native}
    if provider_id == "structured_triage.record":
        native = payload.get("coverage")
        return {"status": "not_reported", "details": native if isinstance(native, dict) else None}
    return {"status": "not_reported", "details": None}


def adapt_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Wrap one supported native output in the common provider-result envelope.

    The original payload is retained without transformation in source_payload.
    Missing identity, time, and coverage remain null or not_reported.
    """
    if not isinstance(payload, dict):
        raise ProviderContractError("provider result must be a JSON object")
    provider_id, source, subject_type = _identify(payload)
    if not isinstance(source, dict):
        raise ProviderContractError("provider source identity must be an object")

    repository = _repository(source)
    revision = _revision(source)
    native_subject = {
        "type": subject_type,
        "id": source.get("workflow_run_id")
        or source.get("pull_request_number")
        or source.get("issue_number")
        or payload.get("triage_id"),
        "url": source.get("url") or source.get("pull_request_url") or source.get("workflow_run_url"),
    }
    payload_digest = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    investigation_identity = {
        "provider_id": provider_id,
        "repository": repository,
        "revision": revision,
        "subject": native_subject,
        "native_schema_version": payload.get("schema_version"),
    }
    has_investigation_identity = bool(
        repository or revision or native_subject.get("id") or native_subject.get("url")
    )
    identity = {
        **investigation_identity,
        "source_payload_digest": payload_digest,
    }
    generated_at = payload.get("generated_at")
    if not isinstance(generated_at, str):
        generated_at = None

    return {
        "contract_version": CONTRACT_VERSION,
        "provider": {
            "provider_id": "ai_issue_lab",
            "provider_version": PROVIDER_VERSION,
            "skill_id": provider_id,
            "skill_version": str(payload.get("schema_version") or "unknown"),
            "deterministic": True,
            "model_reasoning": False,
        },
        "identity": {
            **identity,
            "investigation_id": _stable_id("investigation", investigation_identity) if has_investigation_identity else None,
            "result_id": _stable_id("result", {"identity": investigation_identity, "payload_digest": payload_digest}),
        },
        "collection": {
            "status": _native_coverage(payload, provider_id)["status"],
            "collected_at": generated_at,
            "time_semantics": "producer_generated_at" if generated_at else "not_provided",
            "coverage": _native_coverage(payload, provider_id),
        },
        "evidence_semantics": {
            "source_payload_preserved": True,
            "interpretation_performed_by_adapter": False,
            "causality_established_by_adapter": False,
            "source_payload_digest": identity["source_payload_digest"],
        },
        "source_payload": payload,
    }
