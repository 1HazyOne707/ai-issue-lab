"""Versioned adapter boundary for deterministic AI Issue Lab evidence outputs.

Adapters preserve producer payloads verbatim. They do not reinterpret evidence,
upgrade producer schemas, infer completeness, or perform collection.
"""
from __future__ import annotations

import hashlib
import json
import math
from copy import deepcopy
from datetime import datetime
from typing import Any

CONTRACT_VERSION = "1.0"
PROVIDER_VERSION = "1.1"

PROVIDERS = {
    "repository_watcher.finding_bundle": {
        "input": "watcher_finding_bundle",
        "description": "Legacy finding bundles, current incident claims and complete native watcher report objects; collection coverage remains explicit or unreported.",
        "read_only": True,
    },
    "ci_failure_evidence.packet": {
        "input": "github_actions_failure_evidence",
        "description": "Legacy standalone GitHub Actions failure evidence packet adapter; current integration has no standalone producer.",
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


def _validate_json(value: Any) -> None:
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _validate_json(item)
        return
    if type(value) is dict and all(type(k) is str for k in value):
        for item in value.values():
            _validate_json(item)
        return
    raise ProviderContractError("provider payload must be strict JSON data")


def _canonical(value: Any) -> str:
    try:
        _validate_json(value)
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise ProviderContractError("provider payload cannot be represented as strict JSON") from exc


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


def _explicit_source(payload: dict[str, Any]) -> dict[str, Any]:
    source = payload.get("source", {})
    if type(source) is not dict:
        raise ProviderContractError("provider source identity must be an object")
    return source


def _identify(payload: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    packet = payload.get("packet_type")
    record = payload.get("record_type")
    if "packet_type" in payload and "record_type" in payload:
        raise ProviderContractError("conflicting native provider discriminators")
    if "packet_type" in payload:
        if packet == "github_actions_failure_evidence":
            return "ci_failure_evidence.packet", _explicit_source(payload), "ci_failure_evidence"
        if packet == "github_pull_request_evidence":
            return "pull_request_evidence.packet", _explicit_source(payload), "pull_request"
        raise ProviderContractError("unsupported native packet type")
    if "record_type" in payload:
        if record == "github_work_item_triage":
            return "structured_triage.record", _explicit_source(payload), "work_item"
        raise ProviderContractError("unsupported native record type")
    if isinstance(payload.get("issue"), dict) and "source" in payload:
        return "issue_analyzer.report", _explicit_source(payload), "issue"
    # Current watcher produces a report, not the old finding-bundle format.
    report_fields = ("events", "errors", "warnings", "discovery_errors", "repositories")
    if all(key in payload for key in report_fields) and "owner" in payload and "generated_at" in payload:
        if any(not isinstance(payload[key], list) for key in report_fields):
            raise ProviderContractError("malformed watcher collection records")
        if not isinstance(payload["owner"], str) or not payload["owner"].strip():
            raise ProviderContractError("malformed watcher owner")
        if any(not isinstance(r, str) or not r.strip() for r in payload["repositories"]):
            raise ProviderContractError("malformed watcher repository list")
        repos = set(payload["repositories"])
        source = {"repository": next(iter(repos))} if len(repos) == 1 else {}
        for key in ("watcher_run_id", "watcher_run_attempt", "artifact_id"):
            if key in payload and payload[key] is not None:
                source[key] = payload[key]
        return "repository_watcher.finding_bundle", source, "watcher_report"
    # Current build_incident_findings returns precisely evidence + claims,
    # with source identity on each evidence record rather than the envelope.
    if set(payload) == {"evidence", "claims"}:
        if not isinstance(payload["evidence"], list) or not isinstance(payload["claims"], list):
            raise ProviderContractError("malformed incident findings")
        if any(not isinstance(x, dict) or not isinstance(x.get("evidence_id"), str) or not isinstance(x.get("repository"), str) for x in payload["evidence"]):
            raise ProviderContractError("malformed incident evidence record")
        if any(not isinstance(x, dict) or not isinstance(x.get("claim_id"), str) for x in payload["claims"]):
            raise ProviderContractError("malformed incident claim")
        repos = {x["repository"] for x in payload["evidence"]}
        source = {"repository": next(iter(repos))} if len(repos) == 1 else {}
        return "repository_watcher.finding_bundle", source, "incident_findings"
    if (
        isinstance(payload.get("evidence"), list)
        and all(isinstance(payload.get(key), list) for key in ("observations", "interpretations", "recommendations"))
        and "schema_version" in payload
    ):
        return "repository_watcher.finding_bundle", {}, "finding_bundle"
    raise ProviderContractError("unsupported provider result format")


def _repository(source: dict[str, Any]) -> str | None:
    value = source.get("repository")
    owner = source.get("owner")
    name = source.get("repository_name")
    for key, field in (("repository", value), ("owner", owner), ("repository_name", name)):
        if field is not None and (not isinstance(field, str) or not field.strip()):
            raise ProviderContractError("invalid source " + key)
    if value is not None:
        value = value.strip()
        return f"{owner.strip()}/{value}" if owner and "/" not in value else value
    if owner and name:
        return f"{owner.strip()}/{name.strip()}"
    return None


def _positive_identity(value: Any, key: str) -> Any:
    if type(value) is int and value > 0:
        return value
    if type(value) is str and value.strip():
        if key in {"run_attempt", "workflow_run_attempt", "watcher_run_attempt"} and (not value.isdecimal() or int(value) <= 0):
            raise ProviderContractError("invalid source " + key)
        return value
    raise ProviderContractError("invalid source " + key)


def _subject(payload: dict[str, Any], source: dict[str, Any], subject_type: str) -> dict[str, Any]:
    ids = {}
    for key in ("workflow_run_id", "pull_request_number", "issue_number", "watcher_run_id", "run_attempt", "workflow_run_attempt", "watcher_run_attempt", "artifact_id"):
        if source.get(key) is not None:
            ids[key] = _positive_identity(source[key], key)
    for key in ("url", "pull_request_url", "workflow_run_url"):
        value = source.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ProviderContractError("invalid source " + key)
    triage = payload.get("triage_id")
    if triage is not None:
        triage = _positive_identity(triage, "triage_id")
    subject = {"type": subject_type,
        "id": next((ids[k] for k in ("workflow_run_id", "pull_request_number", "issue_number", "watcher_run_id") if k in ids), triage),
        "url": source.get("url") or source.get("pull_request_url") or source.get("workflow_run_url")}
    attempts = [ids[k] for k in ("run_attempt", "workflow_run_attempt", "watcher_run_attempt") if k in ids]
    if attempts:
        if len({str(v) for v in attempts}) != 1:
            raise ProviderContractError("conflicting run attempt identity")
        subject["run_attempt"] = int(attempts[0])
    if "artifact_id" in ids:
        subject["artifact_id"] = ids["artifact_id"]
    return subject


def _revision(source: dict[str, Any]) -> dict[str, str]:
    revision = {}
    for key in ("head_sha", "base_sha", "revision", "commit_sha"):
        value = source.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ProviderContractError("invalid source revision " + key)
            revision[key] = value
    return revision


def _native_coverage(payload: dict[str, Any], provider_id: str) -> dict[str, Any]:
    if provider_id == "pull_request_evidence.packet":
        native = payload.get("completeness")
        if isinstance(native, dict):
            return {
                "status": "complete" if native.get("complete") is True else "partial" if native.get("complete") is False else "not_reported",
                "native_status": native.get("complete"),
                "details": native,
            }
    if provider_id == "issue_analyzer.report":
        native = payload.get("collection")
        if isinstance(native, dict):
            status = native.get("status")
            normalized = status if isinstance(status, str) and status in {"complete", "partial", "unavailable"} else "not_reported"
            return {"status": normalized, "details": native}
    if provider_id == "ci_failure_evidence.packet":
        native = payload.get("completeness")
        if isinstance(native, dict):
            status = native.get("status")
            if not isinstance(status, str) or status not in {"complete", "partial", "unavailable"}:
                status = "partial" if native.get("partial") is True else "not_reported"
            return {"status": status, "details": native}
    if provider_id == "structured_triage.record":
        native = payload.get("coverage")
        return {"status": "not_reported", "details": native if isinstance(native, dict) else None}
    if provider_id == "repository_watcher.finding_bundle" and "events" in payload:
        return {"status": "not_reported", "details": {key: payload[key] for key in ("errors", "warnings", "discovery_errors")}}
    return {"status": "not_reported", "details": None}


def adapt_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Wrap one supported native output in the common provider-result envelope.

    The original payload is retained without transformation in source_payload.
    Missing identity, time, and coverage remain null or not_reported.
    """
    if not isinstance(payload, dict):
        raise ProviderContractError("provider result must be a JSON object")
    # Snapshot strict canonical JSON, not a reference to the caller's mutable object.
    canonical = _canonical(payload)
    try:
        raw_bytes = canonical.encode("utf-8")
    except UnicodeError as exc:
        raise ProviderContractError("provider payload contains invalid Unicode") from exc
    payload = json.loads(canonical)
    provider_id, source, subject_type = _identify(payload)
    version = payload.get("schema_version")
    allowed = {"1.0", "1.1"} if provider_id in {"repository_watcher.finding_bundle", "issue_analyzer.report"} else {"1.0"}
    if version is not None and (not isinstance(version, str) or version not in allowed):
        raise ProviderContractError("unsupported native schema version")
    repository = _repository(source)
    revision = _revision(source)
    native_subject = _subject(payload, source, subject_type)
    payload_digest = hashlib.sha256(raw_bytes).hexdigest()
    investigation_identity = {
        "provider_id": provider_id,
        "repository": repository,
        "revision": revision,
        "subject": native_subject,
        "native_schema_version": payload.get("schema_version"),
    }
    has_investigation_identity = bool(
        repository or revision or native_subject.get("id") or native_subject.get("url") or native_subject.get("artifact_id")
    )
    identity = {
        **investigation_identity,
        "source_payload_digest": payload_digest,
    }
    generated_at = payload.get("generated_at")
    if generated_at is not None:
        if not isinstance(generated_at, str) or "T" not in generated_at:
            raise ProviderContractError("invalid producer timestamp")
        try:
            parsed = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError("timezone required")
        except ValueError as exc:
            raise ProviderContractError("invalid producer timestamp") from exc
    coverage = deepcopy(_native_coverage(payload, provider_id))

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
            "status": coverage["status"],
            "collected_at": generated_at,
            "time_semantics": "producer_generated_at" if generated_at else "not_provided",
            "coverage": coverage,
        },
        "evidence_semantics": {
            "source_payload_preserved": True,
            "interpretation_performed_by_adapter": False,
            "causality_established_by_adapter": False,
            "source_payload_digest": identity["source_payload_digest"],
        },
        "source_payload": payload,
    }
